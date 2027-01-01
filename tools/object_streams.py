"""Writes every object that any ref of a git repository reaches, and every name in its trees, into the
streams that the job gitleaks of CI scans. docs/ci-secret-scan.md describes them."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import BinaryIO

# These values follow from how gitleaks 8.30.1 reads and matches a file; with a wrong one the scan
# passes and misses secrets. Before changing any, read docs/ci-secret-scan.md.
BLOCK = 100000
SEP = b"\n" * 1024 + b"\"'KEY-----\n---\n"
HEADER = len(b"commit ") + 65 + len(b" offset ") + 20
SLICE = BLOCK - len(SEP) - HEADER - 2 - 2
STEP = SLICE // 2
ROUTES = (
    ("objects.yaml", rb"(?i)\.ya?ml\Z"),
    ("objects.tf", rb"(?i)\.(?:tf|hcl)\Z"),
    ("objects.php", rb"(?i)\.php\Z"),
    ("nuget.config", rb"(?i)nuget\.config\Z"),
)
PATH_ONLY = (("pkcs12-file", rb"(?i)[^/]+\.p(?:12|fx)"),)
OID = rb"[0-9a-f]{40}|[0-9a-f]{64}"
LISTED = re.compile(rb"(blob|tree|commit|tag) (" + OID + rb")")
ID_LINE = re.compile(rb"((?: ?(?:tree|parent|object)|mergetag object) )(" + OID + rb")")

Entry = tuple[bytes, bytes, bool]


class StreamError(Exception):
    pass


class Stream:
    def __init__(self, out: BinaryIO) -> None:
        self.name = os.path.basename(out.name)
        self.out = out
        self.out.write(b"\n" * BLOCK)
        self.blocks, self.used, self.records = 1, BLOCK, 0

    def put(self, header: bytes, data: bytes) -> None:
        off = 0
        while True:
            head = header if len(data) <= SLICE else b"%s offset %d" % (header, off)
            rec = SEP + head + b"\n" + data[off:off + SLICE] + b"\n"
            if len(rec) > BLOCK - 2:
                raise StreamError("record longer than a block")
            if self.used + len(rec) > BLOCK - 2:
                self.out.write(b"\n" * (BLOCK - self.used))
                self.blocks += 1
                self.used = 0
            self.out.write(rec)
            self.used += len(rec)
            self.records += 1
            if off + SLICE >= len(data):
                return
            off += STEP

    def close(self) -> int:
        """Fill the last block; returns the size of the file."""
        self.out.write(b"\n" * (BLOCK - self.used))
        self.out.close()
        size = os.path.getsize(self.out.name)
        if size != self.blocks * BLOCK:
            raise StreamError("stream size is not a whole number of blocks")
        return size


def broken(oid: bytes) -> bytes:
    half = len(oid) // 2
    return oid[:half] + b"." + oid[half:]


def unbare(raw: bytes, known: set[bytes]) -> bytes:
    """A raw commit or tag whose header lines hold no id of known unbroken."""
    lines = raw.split(b"\n")
    for i, line in enumerate(lines):
        if not line:
            break
        m = ID_LINE.fullmatch(line)
        if m and m.group(2) in known:
            lines[i] = m.group(1) + broken(m.group(2))
    return b"\n".join(lines)


def run_git(repo: str, *args: str, stdin: bytes = b"") -> bytes:
    proc = subprocess.run(["git", "-C", repo, *args], input=stdin, stdout=subprocess.PIPE)
    if proc.returncode:
        raise StreamError(f"git {args[0]} failed")
    return proc.stdout


def list_objects(repo: str) -> list[tuple[bytes, bytes]]:
    """(type, id) of every object that a ref reaches."""
    ids = run_git(repo, "rev-list", "--objects", "--all", "--no-object-names")
    listing = run_git(repo, "cat-file", "--batch-check=%(objecttype) %(objectname)", stdin=ids)
    objects = []
    for line in listing.removesuffix(b"\n").split(b"\n") if listing else ():
        m = LISTED.fullmatch(line)
        if not m:
            raise StreamError("unexpected line in the object list")
        objects.append((m.group(1), m.group(2)))
    return objects


def listed_paths(repo: str) -> set[bytes]:
    """The path that git rev-list gives for each object, one even when the object has several."""
    paths = set()
    for line in run_git(repo, "rev-list", "--objects", "--all").split(b"\n"):
        oid, _, path = line.partition(b" ")
        if line and not re.fullmatch(OID, oid):
            raise StreamError("unexpected output of git rev-list")
        if path:
            paths.add(path)
    return paths


def read_object(git: subprocess.Popen[bytes], kind: bytes, oid: bytes) -> bytes:
    git.stdin.write(oid + b"\n")
    git.stdin.flush()
    head = git.stdout.readline()
    prefix = oid + b" " + kind + b" "
    size = head[len(prefix):-1]
    if not head.startswith(prefix) or not head.endswith(b"\n") or not size.isdigit():
        raise StreamError("unexpected output of git cat-file")
    data = git.stdout.read(int(size))
    if len(data) != int(size) or git.stdout.read(1) != b"\n":
        raise StreamError("short output of git cat-file")
    return data


def entries(raw: bytes, id_len: int) -> list[Entry]:
    """(name, hex id, is a folder) of each entry of a raw tree object."""
    out, pos = [], 0
    while pos < len(raw):
        space = raw.index(b" ", pos)
        nul = raw.index(b"\0", space)
        end = nul + 1 + id_len
        if not re.fullmatch(rb"[0-7]+", raw[pos:space]) or nul == space + 1 or end > len(raw):
            raise StreamError("unexpected tree entry")
        folder = int(raw[pos:space], 8) & 0o170000 == 0o040000
        out.append((raw[space + 1:nul], raw[nul + 1:end].hex().encode(), folder))
        pos = end
    return out


def root_tree(kind: bytes, data: bytes, trees: dict[bytes, list[Entry]]) -> bytes | None:
    """The tree of a commit, or the tree that a tag points at."""
    if kind == b"commit":
        m = re.match(rb"tree (" + OID + rb")\n", data)
        if not m or m.group(1) not in trees:
            raise StreamError("unexpected tree line in a commit")
        return m.group(1)
    m = re.match(rb"object (" + OID + rb")\ntype ([a-z]+)\n", data)
    if not m or (m.group(2) == b"tree" and m.group(1) not in trees):
        raise StreamError("unexpected object line in a tag")
    return m.group(1) if m.group(2) == b"tree" else None


def complete_paths(roots: list[bytes], trees: dict[bytes, list[Entry]]) -> set[bytes]:
    paths = set()
    walked = set()
    todo = [(root, b"") for root in roots]
    while todo:
        tree, prefix = todo.pop()
        if (tree, prefix) in walked:
            continue
        walked.add((tree, prefix))
        for name, entry, folder in trees[tree]:
            paths.add(prefix + name)
            if folder:
                if entry not in trees:
                    raise StreamError("a folder of a tree is not in the object list")
                todo.append((entry, prefix + name + b"/"))
    return paths


def build(repo: str, out: Path) -> tuple[int, str]:
    """Write the streams into out; returns their size and a summary."""
    objects = list_objects(repo)
    known = {oid for _, oid in objects}
    batch = ["git", "-C", repo, "cat-file", "--batch"]
    with (
        subprocess.Popen(batch, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git,
        contextlib.ExitStack() as files,
    ):
        trees: dict[bytes, list[Entry]] = {}
        names_of: dict[bytes, set[bytes]] = {}
        for kind, oid in objects:
            if kind == b"tree":
                trees[oid] = entries(read_object(git, kind, oid), len(oid) // 2)
                for name, entry, _ in trees[oid]:
                    names_of.setdefault(entry, set()).add(name)
        blob_names = {name for kind, oid in objects if kind == b"blob" for name in names_of.get(oid, ())}
        for rule, rx in PATH_ONLY:
            if any(re.fullmatch(rx, name) for name in blob_names):
                raise StreamError(f"a blob has a name that matches the path-only rule {rule}")

        everything = Stream(files.enter_context(open(out / "objects.txt", "wb")))
        routes = [(Stream(files.enter_context(open(out / name, "wb"))), re.compile(rx)) for name, rx in ROUTES]
        roots = []
        for kind, oid in objects:
            if kind == b"tree":
                continue
            data = read_object(git, kind, oid)
            if kind != b"blob":
                root = root_tree(kind, data, trees)
                if root:
                    roots.append(root)
                data = unbare(data, known)
            header = kind + b" " + broken(oid)
            everything.put(header, data)
            if kind == b"blob":
                for stream, rx in routes:
                    if any(rx.search(name) for name in names_of.get(oid, ())):
                        stream.put(header, data)
        git.stdin.close()
        if git.stdout.read() or git.wait():
            raise StreamError("git cat-file failed")

        entry_names = {name for found in names_of.values() for name in found}
        before = everything.records
        for name in sorted(entry_names | listed_paths(repo) | complete_paths(roots, trees)):
            everything.put(b"name", name)
        name_records = everything.records - before
        streams = [everything, *(stream for stream, _ in routes)]
        size = sum(stream.close() for stream in streams)
    parts = "; ".join(f"{stream.name}: records {stream.records}, blocks {stream.blocks}" for stream in streams)
    return size, (
        f"objects: {len(objects)}; {parts}; bytes in all: {size}; blob names checked: {len(blob_names)}; "
        f"name records: {name_records}"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="object_streams.py", description="Write the streams of the secret scan.")
    ap.add_argument("repo", metavar="REPO", help="the repository to read")
    ap.add_argument("out", metavar="OUT", type=Path, help="an empty folder that gets the streams")
    ap.add_argument("total", metavar="TOTAL", type=Path, help="the file that gets the number of bytes of all streams")
    args = ap.parse_args(argv)
    try:
        size, summary = build(args.repo, args.out)
    except StreamError as exc:
        print(f"::error::{exc}")
        return 1
    args.total.write_text(f"{size}\n")
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
