"""Builds muster.pyz, everything under src/ and the licence in one executable archive. The same
source gives the same bytes on every system and Python version."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import os
import posixpath
import secrets
import shutil
import stat
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LICENSE = "LICENSE"
SHEBANG = b"#!/usr/bin/env python3\n"
SIZE_LIMIT = 20 * 1024 * 1024


class BuildError(Exception):
    pass


@contextlib.contextmanager
def naming(action: str, path: str) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise BuildError(f"cannot {action} {path!a}: {exc.strerror or exc}") from exc


def is_link(info: os.stat_result) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    junction = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)  # os.path.isjunction needs Python 3.12
    return junction is not None and getattr(info, "st_reparse_tag", 0) == junction


def collect(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    pending = [LICENSE, "src"]
    while pending:
        path = pending.pop()
        if not path.isascii():
            raise BuildError(f"{path!a} is not an ASCII name")
        with naming("read", path):
            info = os.lstat(root / path)
            if is_link(info):
                raise BuildError(f"{path!a} is a link")
            if stat.S_ISDIR(info.st_mode) and path != LICENSE:
                if posixpath.basename(path) != "__pycache__":
                    pending += [f"{path}/{name}" for name in os.listdir(root / path)]
                continue
            if not stat.S_ISREG(info.st_mode) or not (path == LICENSE or path.endswith(".py")):
                raise BuildError(f"{path!a} is not a regular {'' if path == LICENSE else '.py '}file")
            data = (root / path).read_bytes()
        if b"\r" in data:
            raise BuildError(f"{path!a} has a CR byte")
        files[path.removeprefix("src/")] = data
    return files


def pack(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    buffer.write(SHEBANG)
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in sorted(files):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_STORED
            entry.create_system = 3
            entry.create_version = entry.extract_version = 20
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, files[name])
    return buffer.getvalue()


def write(out: Path, data: bytes) -> str:
    """Write the archive and its checksum file, both or neither; returns the digest."""
    digest = hashlib.sha256(data).hexdigest()
    if out.is_dir():
        raise BuildError(f"{out.as_posix()!a} is a folder")
    checksum = out.with_name(out.name + ".sha256")
    if checksum.is_dir():
        raise BuildError(f"{checksum.as_posix()!a} is a folder")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Not mkdtemp(): on Windows its owner-only access stays on the files that move out of it.
    folder = out.parent / f"build-pyz-{secrets.token_hex(8)}"
    folder.mkdir()
    new_out, new_checksum, old_checksum = (folder / kind for kind in ("archive", "checksum", "old"))
    try:
        new_out.write_bytes(data)
        new_checksum.write_bytes(f"{digest}  ".encode() + os.fsencode(out.name) + b"\n")
        if os.path.lexists(checksum):
            os.replace(checksum, old_checksum)
        try:
            os.replace(new_checksum, checksum)
            os.replace(new_out, out)  # fails on Windows while the old archive runs
        except BaseException:
            checksum.unlink(missing_ok=True)
            if os.path.lexists(old_checksum):
                os.replace(old_checksum, checksum)
            raise
    except BaseException:
        if not os.path.lexists(old_checksum):  # there only when it could not be put back
            shutil.rmtree(folder, ignore_errors=True)
        raise
    shutil.rmtree(folder, ignore_errors=True)
    return digest


def build(root: Path, out: Path) -> str:
    data = pack(collect(root))
    if len(data) > SIZE_LIMIT:
        raise BuildError(f"the archive has {len(data)} bytes, more than {SIZE_LIMIT}")
    with naming("write", out.as_posix()):
        return write(out, data)


def file_name(text: str) -> Path:
    if os.path.basename(text) in ("", ".", "..") or any(char < " " for char in text):
        raise argparse.ArgumentTypeError("not a file name")
    return Path(text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="build_pyz.py", description="Build the reproducible archive of muster.")
    ap.add_argument("--out", metavar="FILE", type=file_name, help="the archive (default: dist/muster.pyz)")
    args = ap.parse_args(argv)
    try:
        digest = build(ROOT, args.out or ROOT / "dist" / "muster.pyz")
    except BuildError as exc:
        print(f"build_pyz.py: {exc}", file=sys.stderr)
        return 1
    print(digest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
