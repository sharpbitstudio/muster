"""Checks the version and the SHA-256 that a release is asked for against the source, the
changelog and the archive in dist/."""

from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import muster  # noqa: E402
from muster.config import SHA256, TOOL_VERSION, TOOL_VERSION_SHAPE  # noqa: E402


def is_date(text: str) -> bool:
    try:
        # fromisoformat() takes other forms of a date too, such as 20270102.
        return datetime.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def find_problems(root: Path, version: str, sha256: str) -> list[str]:
    problems: list[str] = []

    def read(name: str) -> bytes | None:
        try:
            return (root / name).read_bytes()
        except OSError as exc:
            problems.append(f"{name}: cannot read: {exc.strerror or exc}")
            return None

    # The arguments are never printed: a line feed in one would start a workflow command.
    if not TOOL_VERSION.fullmatch(version):
        problems.append(f"VERSION: must be {TOOL_VERSION_SHAPE}")
    if version != muster.__version__:
        problems.append(f"VERSION: the version of the source is {muster.__version__}")
    changelog = read("CHANGELOG.md")
    if changelog is not None:
        text = changelog.decode("utf-8", "replace")
        dates = re.findall(rf"^## {re.escape(version)} - (.*)$", text, re.MULTILINE)
        if len(dates) != 1 or not is_date(dates[0]):
            problems.append("CHANGELOG.md: must have exactly one line '## VERSION - YYYY-MM-DD', with a real date")
    if not SHA256.fullmatch(sha256):
        problems.append("SHA256: must be 64 lower-case hex digits")
    archive = read("dist/muster.pyz")
    if archive is not None:
        digest = hashlib.sha256(archive).hexdigest()
        if digest != sha256:
            problems.append(f"dist/muster.pyz: has another SHA-256, {digest}")
    checksum = read("dist/muster.pyz.sha256")
    if checksum is not None and checksum != os.fsencode(f"{sha256}  muster.pyz\n"):
        problems.append("dist/muster.pyz.sha256: must be SHA256, two spaces, muster.pyz and a line feed")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="check_release.py", description="Check what a release is made of.")
    ap.add_argument("version", metavar="VERSION", help="the version to release")
    ap.add_argument("sha256", metavar="SHA256", help="the SHA-256 of dist/muster.pyz")
    args = ap.parse_args(argv)
    problems = find_problems(ROOT, args.version, args.sha256)
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
