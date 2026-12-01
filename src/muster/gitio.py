"""Git helpers: running git, finding the repository and the merge base, reading git output, and
the changes since a base: the added lines of a diff, the added and deleted line counts of each file,
the untracked files, the renamed files and the line count of a file; the values of a commit trailer
since a base; and the files of a commit: the bytes of one file, the object ids of the files under
folders, and the object ids that work-tree files would get."""

from __future__ import annotations

import argparse
import os
import posixpath
import re
import subprocess
from pathlib import Path

from muster.report import ReportError


def git(repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, env=env)
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ReportError(f"git {' '.join(args[:3])} failed: {err[-1] if err else proc.returncode}")
    return proc.stdout.decode("utf-8", "replace")


def find_repo_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True)
    if proc.returncode == 0:
        return Path(proc.stdout.decode("utf-8", "replace").strip())
    return Path.cwd().resolve()


def merge_base(repo: Path, base: str) -> str | None:
    """The merge base of `base` and HEAD, or None when git finds none. A ref that git could read as
    an option never reaches git: it raises ValueError."""
    problem = ref_problem(base)
    if problem:
        raise ValueError(f"base ref {base!r} {problem}")
    proc = subprocess.run(["git", "merge-base", base, "HEAD"], cwd=repo, capture_output=True)
    return proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else None


def unquote_git_path(path: str) -> str:
    """Undo git's C-style quoting (kept for `"`, `\\` and control characters under quotePath=false)."""
    if not (len(path) >= 2 and path.startswith('"') and path.endswith('"')):
        return path
    body, out, i = path[1:-1], bytearray(), 0
    simple = {"n": b"\n", "t": b"\t", "r": b"\r", "a": b"\a", "b": b"\b", "f": b"\f", "v": b"\v"}
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            octal = body[i + 1 : i + 4]
            if re.fullmatch(r"[0-7]{3}", octal):
                out.append(int(octal, 8))
                i += 4
                continue
            out += simple.get(body[i + 1], body[i + 1].encode("utf-8"))
            i += 2
            continue
        out += ch.encode("utf-8")
        i += 1
    return out.decode("utf-8", "replace")


def records(text: str) -> list[str]:
    """The lines of `text` as git counts them: each ends at `\\n` (one trailing `\\r` is dropped), a
    last line without `\\n` is one more, and an empty text has none. str.splitlines() would also split
    on `\\f`, `\\v`, `\\x1c`-`\\x1e`, `\\x85`, U+2028, U+2029 and a lone `\\r` inside a line, and text-mode
    file iteration on a lone `\\r`.
    """
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()  # the terminator of the last line, not an empty line
    return [line[:-1] if line.endswith("\r") else line for line in lines]


DIFF_ARGS = (
    "-c", "core.quotePath=false", "diff", "-U0", "--inter-hunk-context=0", "--no-renames", "--no-ext-diff",
    "--no-color", "--no-textconv", "--text", "--src-prefix=a/", "--dst-prefix=b/",
)  # fmt: skip


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def added_lines(text: str, prefix: str) -> dict[str, list[tuple[int, str]]]:
    """{path relative to `prefix`: [(new-side number, text after the `+`)] of the ADDED lines, in
    diff order} from a unified diff.

    Only `+` lines count: context lines inside a hunk (git merges nearby hunks under a user
    `diff.interHunkContext`, even with -U0) are unchanged. Inside a hunk the old/new line counts of
    its header decide where it ends, so an added `++ x` (patch line `+++ x`) or a removed `-- x`
    is a hunk line, not a file header; a `diff --git ` line still starts the next file. Records
    come from `records()`, never from str.splitlines(), so one trailing CR of a line is gone.
    """
    changed: dict[str, list[tuple[int, str]]] = {}
    current = None
    old_left = new_left = 0
    new_nr = 0
    for line in records(text):
        if line.startswith("diff --git "):
            old_left = new_left = 0
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "+":
                if current is not None:
                    changed.setdefault(current, []).append((new_nr, line[1:]))
                new_nr += 1
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            elif tag == " " or line == "":
                new_nr += 1
                old_left -= 1
                new_left -= 1
            # "\ No newline at end of file" changes no count
            continue
        if line.startswith("diff --git "):
            current = None
        elif line.startswith("+++ "):
            target = unquote_git_path(line[4:].rstrip("\t").rstrip())
            target = target[2:] if target.startswith("b/") else None  # /dev/null: deleted file
            current = target[len(prefix) :] if target and target.startswith(prefix) else None
        elif line.startswith("@@"):
            match = HUNK_RE.match(line)
            if match:
                old_left = 1 if match.group(2) is None else int(match.group(2))
                new_nr = int(match.group(3))
                new_left = 1 if match.group(4) is None else int(match.group(4))
    return changed


def parse_diff(text: str, prefix: str) -> dict[str, set[int]]:
    """{path relative to `prefix`: new-side numbers of ADDED lines} from a unified diff, by the
    rules of added_lines()."""
    return {path: {number for number, _ in lines} for path, lines in added_lines(text, prefix).items()}


def untracked_files(repo: Path, pathspec: str) -> list[str]:
    out = git(repo, "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard", "-z", "--", pathspec)
    return sorted(p for p in out.split("\0") if p)


def count_file_lines(path: Path) -> int:
    with open(path, "rb") as fh:
        return len(records(fh.read().decode("utf-8", "replace")))


def ref_problem(ref: str) -> str | None:
    """What makes `ref` unfit to pass to git as a revision, or None: an empty ref, one that git
    would read as an option, or one with a NUL that no command line can carry."""
    if not ref:
        return "is empty"
    if ref.startswith("-"):
        return "starts with -"
    if "\0" in ref:
        return "has a NUL"
    return None


def ref_argument(text: str) -> str:
    """The argparse type of --base: a ref git could read as an option, or an empty one, is a usage error."""
    problem = ref_problem(text)
    if problem:
        raise argparse.ArgumentTypeError(f"the ref {text!r} {problem}")
    return text


# The pathspec variables beside GIT_LITERAL_PATHSPECS, which --literal-pathspecs sets: git refuses
# the glob and the icase one together with it, and the noglob one is redundant.
_PATHSPEC_VARIABLES = ("GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")


def _literal_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _PATHSPEC_VARIABLES}


def _literal_git(repo: Path, *args: str) -> str:
    """git with every pathspec literal, whatever pathspec variables the environment carries: the
    option --literal-pathspecs, and the other pathspec variables left out of git's environment."""
    return git(repo, "--literal-pathspecs", *args, env=_literal_env())


def _literal_git_bytes(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """git as _literal_git() runs it, with `stdin` as its input, and its output as bytes, never
    decoded. A failure raises ReportError as git() does."""
    proc = subprocess.run(
        ["git", "--literal-pathspecs", *args], cwd=repo, input=stdin, capture_output=True, env=_literal_env()
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ReportError(f"git {' '.join(args[:3])} failed: {err[-1] if err else proc.returncode}")
    return proc.stdout


def diff_since(repo: Path, commit: str, folders: list[str]) -> str:
    """The diff from `commit` to the work tree under `folders`, run in `repo`. `repo` may be a
    subfolder of the work tree: `--relative` makes the paths start at `repo`, as the folders do.
    Every folder is a literal pathspec, so glob characters in its name match only themselves.
    Without folders it is empty, and git does not run: with no pathspec it would take the whole
    repository."""
    if not folders:
        return ""
    try:
        return _literal_git(repo, *DIFF_ARGS, "--relative", commit, "--", *folders)
    except OSError as exc:
        raise ReportError(f"git diff could not run: {exc.strerror or exc}") from exc


def untracked_under(repo: Path, folders: list[str]) -> list[str]:
    """The untracked files under `folders` that no ignore rule covers, relative to `repo`, sorted.
    Every folder is a literal pathspec. Without folders there are none, and git does not run."""
    if not folders:
        return []
    try:
        out = _literal_git(
            repo, "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard", "-z", "--", *folders
        )
    except OSError as exc:
        raise ReportError(f"git ls-files could not run: {exc.strerror or exc}") from exc
    return sorted({path for path in out.split("\0") if path})


# A record of `git diff --numstat -z` without renames: added, deleted (ASCII digits, or `-` for a
# file git takes as binary) and a path that is not empty (tabs and line feeds included). A count
# has at most 18 digits, far below the digits int() refuses to convert.
_NUMSTAT_RECORD = re.compile(r"([0-9]{1,18}|-)\t([0-9]{1,18}|-)\t(.+)", re.S)


def numstat_since(repo: Path, commit: str, folders: list[str]) -> list[tuple[int | None, int | None, str]]:
    """(added, deleted, path) of every file changed from `commit` to the work tree under `folders`,
    in git's order, run in `repo` with paths relative to it (`--relative`). A count is None where
    git shows `-`, for a file it takes as binary (binary_counts_since() counts its lines). A rename
    is a deletion and an addition (`--no-renames`). Every folder is a literal pathspec. A record
    that is not `added<TAB>deleted<TAB>path` raises ReportError. Without folders there are none,
    and git does not run."""
    if not folders:
        return []
    try:
        out = _literal_git(
            repo, "-c", "core.quotePath=false", "diff", "--numstat", "-z", "--no-renames", "--no-ext-diff",
            "--no-textconv", "--relative", commit, "--", *folders,
        )  # fmt: skip
    except OSError as exc:
        raise ReportError(f"git diff could not run: {exc.strerror or exc}") from exc
    changes: list[tuple[int | None, int | None, str]] = []
    for record in out.split("\0"):
        if record:
            match = _NUMSTAT_RECORD.fullmatch(record)
            if match is None:
                raise ReportError(f"git diff --numstat gave an unexpected record: {record!r}")
            added, deleted, path = match.groups()
            changes.append((None if added == "-" else int(added), None if deleted == "-" else int(deleted), path))
    return changes


def binary_counts_since(repo: Path, commit: str, path: str) -> tuple[int, int]:
    """(added, deleted) lines of the one file `path` that git takes as binary, from `commit` to the
    work tree: the `+` and the `-` lines of its patches with `--text`. `--numstat` shows `-` for
    such a file even with `--text`. `path` is relative to `repo` and a literal pathspec.

    Only a patch whose `--- a/` or `+++ b/` path is exactly `path` counts: the pathspec also takes
    the files under a folder of that name, and a type change (a symbolic link replaced by a file)
    gives two patches of the path, both counted. Inside a hunk the old/new line counts of its header
    decide where it ends, as in parse_diff(): a `+++ x` or `--- x` there is a changed line, and a
    context line, which GIT_DIFF_OPTS=--unified=N adds in spite of -U0, is not counted."""
    try:
        out = _literal_git(repo, *DIFF_ARGS, "--relative", commit, "--", path)
    except OSError as exc:
        raise ReportError(f"git diff could not run: {exc.strerror or exc}") from exc
    added = deleted = 0
    ours = False
    old_left = new_left = 0
    for line in records(out):
        if line.startswith("diff --git "):
            ours = False
            old_left = new_left = 0
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "+":
                added += ours
                new_left -= 1
            elif tag == "-":
                deleted += ours
                old_left -= 1
            elif tag == " " or line == "":
                old_left -= 1
                new_left -= 1
            # "\ No newline at end of file" changes no count
            continue
        if line.startswith(("--- ", "+++ ")):
            name = unquote_git_path(line[4:].removesuffix("\t"))  # git adds a tab to a name with a space
            side = "a/" if line.startswith("-") else "b/"
            ours = ours or (name.startswith(side) and name[2:] == path)  # /dev/null is no path
        elif line.startswith("@@"):
            match = HUNK_RE.match(line)
            if match:
                old_left = 1 if match.group(2) is None else int(match.group(2))
                new_left = 1 if match.group(4) is None else int(match.group(4))
    return added, deleted


def trailer_values(repo: Path, base: str, head: str, key: str) -> list[str]:
    """The values of the trailers named `key` in the commits from `base` (left out) to `head`, run
    in `repo`: oldest commit first, and in a commit in the order of its trailers. Git's own parser
    decides what a trailer is (the last paragraph of the message, the key without regard to case)
    and joins a folded value into one line; each value is stripped, and an empty one dropped. The
    record of each commit starts with a NUL, and each of its lines is one value; the messages are
    asked for in UTF-8, whatever i18n.logOutputEncoding the repository sets. A git failure, or
    a git older than 2.22, which has no `key=` and `valueonly` and writes the placeholder itself as
    the record of a commit, raises ReportError; a value that only contains `%(trailers` is a value."""
    placeholder = f"%(trailers:key={key},valueonly,unfold)"
    try:
        out = git(
            repo, "-c", "log.showSignature=false", "log", "--no-show-signature", "--reverse", "--encoding=UTF-8",
            f"--format=%x00{placeholder}", f"{base}..{head}",
        )  # fmt: skip
    except OSError as exc:
        raise ReportError(f"git log could not run: {exc.strerror or exc}") from exc
    commits = out.split("\0")[1:]
    if any(record.strip() == placeholder for record in commits):  # an older git writes it as it is
        raise ReportError("git log does not support trailer keys (git 2.22 or newer is needed)")
    values: list[str] = []
    for record in commits:
        values += [value for value in (line.strip() for line in record.split("\n")) if value]
    return values


# The modes of a regular file in a tree: a plain and an executable one.
_REGULAR_MODES = (b"100644", b"100755")
# A record of `git ls-tree -z`: mode, type, object id, then a path that is not empty.
_TREE_RECORD = re.compile(rb"([0-7]{6}) ([a-z]+) ([0-9a-f]+)\t(.+)", re.S)


def _tree_entries(out: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """(mode, object id, path) of every record of `git ls-tree -z`; a record of another shape
    raises ReportError."""
    entries: list[tuple[bytes, bytes, bytes]] = []
    for record in out.split(b"\0"):
        if record:
            match = _TREE_RECORD.fullmatch(record)
            if match is None:
                raise ReportError(f"git ls-tree gave an unexpected record: {record!r}")
            mode, _, oid, path = match.groups()
            entries.append((mode, oid, path))
    return entries


def blob_at(repo: Path, commit: str, path: str) -> bytes | None:
    """The content of the regular file `path` at `commit` as git stores it, or None when the commit
    has no entry of exactly that path, compared as the bytes os.fsencode() gives (an entry under a
    folder of another spelling is none). `path` is relative to `repo`, which may be a subfolder of
    the work tree, and a literal pathspec. A link, a folder or a submodule at `path` raises
    ReportError."""
    try:
        listed = _literal_git_bytes(repo, "ls-tree", "-z", commit, "--", path)
    except OSError as exc:
        raise ReportError(f"git ls-tree could not run: {exc.strerror or exc}") from exc
    wanted = os.fsencode(path)  # the bytes git got: a name that is not UTF-8 keeps its own bytes
    found = [(mode, oid) for mode, oid, name in _tree_entries(listed) if name == wanted]
    if not found:
        return None
    mode, oid = found[0]
    if mode not in _REGULAR_MODES:
        raise ReportError(f"{path} is not a regular file at the merge base")
    try:
        return _literal_git_bytes(repo, "cat-file", "blob", oid.decode("ascii"))
    except OSError as exc:
        raise ReportError(f"git cat-file could not run: {exc.strerror or exc}") from exc


def tree_files(repo: Path, commit: str, folders: list[str]) -> dict[str, str]:
    """Path -> object id of every regular file under `folders` at `commit`, relative to `repo`, which
    may be a subfolder of the work tree; links and submodules are left out. Every folder is a
    literal pathspec, and only what is below it counts: a file at the path of a folder itself is
    left out, and a folder of "" or "." (the root) takes every file. Without folders there are none,
    and git does not run."""
    if not folders:
        return {}
    try:
        listed = _literal_git_bytes(repo, "ls-tree", "-r", "-z", commit, "--", *folders)
    except OSError as exc:
        raise ReportError(f"git ls-tree could not run: {exc.strerror or exc}") from exc
    prefixes = [os.fsencode(posixpath.normpath(folder)) + b"/" for folder in folders]  # "" becomes "."
    every = b"./" in prefixes
    return {
        path.decode("utf-8", "replace"): oid.decode("ascii")
        for mode, oid, path in _tree_entries(listed)
        if mode in _REGULAR_MODES and (every or path.startswith(tuple(prefixes)))
    }


# The status of a `git diff --name-status` record with two paths (a rename or a copy, with its
# similarity) and with one path.
_TWO_PATHS = re.compile(r"[RC][0-9]{1,3}")
_ONE_PATH = re.compile(r"[ADMTUX]")


def renames_since(repo: Path, commit: str, folders: list[str]) -> dict[str, str]:
    """New path -> old path of every file that git takes as renamed from `commit` to the work tree
    under `folders` (at least 50 % similar; a copy is no rename), run in `repo` with paths relative
    to it (`--relative`). Every folder is a literal pathspec. A record that is not a status with its
    paths raises ReportError. Without folders there are none, and git does not run."""
    if not folders:
        return {}
    try:
        out = _literal_git(
            repo, "-c", "diff.renames=true", "-c", "core.quotePath=false", "diff", "--name-status", "-z", "-M50%",
            "-l1000", "--no-ext-diff", "--relative", commit, "--", *folders,
        )  # fmt: skip
    except OSError as exc:
        raise ReportError(f"git diff could not run: {exc.strerror or exc}") from exc
    fields = out.split("\0")
    if fields[-1] == "":
        fields.pop()  # the terminator of the last record
    renames: dict[str, str] = {}
    i = 0
    while i < len(fields):
        status = fields[i]
        count = 2 if _TWO_PATHS.fullmatch(status) else 1 if _ONE_PATH.fullmatch(status) else 0
        paths = fields[i + 1 : i + 1 + count]
        if count == 0 or len(paths) < count or "" in paths:
            record = "\0".join(fields[i : i + 1 + count])
            raise ReportError(f"git diff --name-status gave an unexpected record: {record!r}")
        if status.startswith("R"):
            renames[paths[1]] = paths[0]
        i += 1 + count
    return renames


def _c_quote(path: str) -> bytes:
    """`path` as one line that git reads back whole: in double quotes, its bytes on the file system
    (os.fsencode(), so a name that is not UTF-8 keeps its own bytes) with `\\`, `"` and every byte
    below 0x20 or equal to 0x7f as a three-digit octal escape."""
    out = bytearray(b'"')
    for byte in os.fsencode(path):
        out += b"\\%03o" % byte if byte < 0x20 or byte == 0x7F or byte in b'\\"' else bytes((byte,))
    return bytes(out + b'"')


def blob_ids(repo: Path, paths: list[str]) -> dict[str, str]:
    """Path -> the object id git would store for the work-tree file `path`, relative to `repo`,
    which may be a subfolder of the work tree: `git hash-object --stdin-paths` with the checkout
    filters, so a CRLF copy of an LF file under `text=auto` gets the id of the LF blob. git reads
    those paths from the top of the work tree, so it runs there, each path behind the prefix of
    `repo`: the prefix keeps its bytes on the file system (os.fsdecode()), and the top is reached
    from the real path of `repo`, so that `..` never climbs out of a link. One id per path, in
    order; another count raises ReportError. Without paths there are none, and git does not run."""
    if not paths:
        return {}
    try:
        prefix = os.fsdecode(_literal_git_bytes(repo, "rev-parse", "--show-prefix").removesuffix(b"\n"))
        top = Path(os.path.realpath(repo)).joinpath(*[".."] * prefix.count("/"))
        lines = b"".join(_c_quote(prefix + path) + b"\n" for path in paths)
        out = _literal_git_bytes(top, "hash-object", "--stdin-paths", stdin=lines).decode("ascii", "replace")
    except OSError as exc:
        raise ReportError(f"git hash-object could not run: {exc.strerror or exc}") from exc
    ids = records(out)
    if len(ids) != len(paths):
        raise ReportError(f"git hash-object gave {len(ids)} object ids for {len(paths)} paths")
    return dict(zip(paths, ids))
