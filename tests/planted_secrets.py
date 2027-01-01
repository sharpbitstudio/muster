"""The self-test of the secret scan, run from the root of the repository as
`python3 -m tests.planted_secrets` with `make FOLDER` or `verify REPORT EXIT_CODE`."""

import hashlib
import json
import runpy
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from tests.test_check import IDENTITY
from tests.test_cli import git_init

SLICE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "object_streams.py"))["SLICE"]


class Case(NamedTuple):
    name: str
    rule: str
    stream: str
    path: str
    token: bytes
    data: bytes


def digits(word: str, size: int) -> bytes:
    return hashlib.sha256(word.encode()).hexdigest()[:size].encode()


LINE = b"harmless line\n"
GITHUB = b"ghp_" + digits("across a slice end", 36)
GITLAB = b"glpat-" + digits("application file", 20)
KUBERNETES = digits("routed stream", 32)
CASES = (
    Case(
        "across a slice end",
        "github-pat",
        "objects.txt",
        "notes/long.txt",
        GITHUB,
        (LINE * SLICE)[len(GITHUB) // 2 - SLICE:] + GITHUB + b"\n",
    ),
    Case(
        "in an object that looks like an application file",
        "gitlab-pat",
        "objects.txt",
        "notes/application.txt",
        GITLAB,
        b"%PDF-1.7\n" + LINE + GITLAB + b"\n",
    ),
    Case(
        "in a routed stream",
        "kubernetes-secret-yaml",
        "objects.yaml",
        "node_modules/app.yaml",
        KUBERNETES,
        b"apiVersion: v1\nkind: Secret\nmetadata:\n  name: app\ndata:\n  entry: " + KUBERNETES + b"\n",
    ),
)


def make(folder):
    root = Path(folder)
    root.mkdir(parents=True)
    git_init(root)
    for case in CASES:
        file = root / case.path
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(case.data)
    for argv in (["add", "--force", "."], ["commit", "-q", "-m", "Plant"]):
        subprocess.run(["git", *IDENTITY, "-c", "core.autocrlf=false", *argv], cwd=root, check=True)


def verify(report, exit_code):
    errors = [] if exit_code == "9" else [f"the scan ended with exit code {exit_code}, not 9"]
    if exit_code in ("0", "9"):
        try:
            findings = json.loads(Path(report).read_bytes())
            found = {(item["RuleID"], PurePosixPath(item["File"]).name) for item in findings}
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(f"no usable report: {exc!r}")
        else:
            for case in CASES:
                if (case.rule, case.stream) not in found:
                    errors.append(f"planted token not found: {case.name}, {case.rule} in {case.stream}")
    for error in errors:
        print(f"::error::{error}")
    if errors:
        raise SystemExit(1)
    print(f"all {len(CASES)} planted tokens found")


if __name__ == "__main__":
    {"make": make, "verify": verify}[sys.argv[1]](*sys.argv[2:])
