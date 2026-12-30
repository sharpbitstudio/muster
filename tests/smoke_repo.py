"""What the CI job `smoke` needs, run from the root of the repository as `python -m tests.smoke_repo`
with `make FOLDER`, `reports FOLDER` or `verify CASE FILE OUTCOME`."""

import json
import subprocess
import sys
from pathlib import Path

from tests.test_check import (
    APP,
    CRITICAL,
    ENGINE,
    IDENTITY,
    JACOCO,
    PARSER,
    RESULTS,
    SNAPSHOT,
    SUITES,
    TESTS,
    TOKEN,
    jacoco_xml,
    junit_xml,
)
from tests.test_cli import git_init

PROFILE = f"""\
schema = 1

[source]
roots = ["src/main/java"]
tests = ["src/test/java"]
include = ["**/*.java"]

[zones]
base = "{APP}"
critical = "policy/critical.txt"
standard = "policy/standard.txt"

[policy]
snapshot = "{SNAPSHOT}"

[coverage]
report = "{JACOCO}"

[tests]
results = "{RESULTS}/TEST-*.xml"

[check]
sections = ["policy", "coverage", "tests", "loc"]
"""
FILES = {
    ".gitignore": "build/\n",
    "muster.toml": PROFILE,
    "policy/critical.txt": CRITICAL,
    "policy/standard.txt": "codec/*\n",
    **{path: f"class {Path(path).stem} {{}}\n" for path in (ENGINE, TOKEN, PARSER)},
    f"{TESTS}/billing/EngineTest.java": "class EngineTest {}\n",
}
CASES = {
    "clean": {"outcome": "success", "exit_code": 0, "verdict": "pass"},
    "no-base": {"outcome": "failure", "exit_code": 1, "coverage": "not-evaluated", "delta evaluated": False},
    "bad-input": {"outcome": "failure", "exit_code": 2},
}


def write(root, files):
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="ascii", newline="\n")


def commit(root):
    for argv in (["add", "-A"], ["commit", "-q", "-m", "change"]):
        subprocess.run(["git", *IDENTITY, *argv], cwd=root, check=True)


def make(folder):
    """A repository on branch `feature`, one commit after `main`."""
    root = Path(folder)
    root.mkdir(parents=True)
    git_init(root)
    write(root, FILES)
    commit(root)
    subprocess.run(["git", "checkout", "-q", "-b", "feature"], cwd=root, check=True)
    write(root, {ENGINE: "class Engine { int rate; }\n"})
    commit(root)


def reports(folder):
    """The reports of a test run that started right after the snapshot."""
    root = Path(folder)
    created = json.loads((root / SNAPSHOT).read_bytes())["created_epoch_ms"]
    write(root, {JACOCO: jacoco_xml(created + 100, created + 60_000)})
    write(root, {f"{RESULTS}/TEST-{suite}.xml": junit_xml(suite, created + 1000) for suite in SUITES})


def verify(case, file, outcome):
    try:
        document = json.loads(Path(file).read_bytes())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{case}: {file}: {exc}") from None
    coverage = next((item for item in document["sections"] if item["name"] == "coverage"), {})
    found = {
        "outcome": outcome,
        "exit_code": document["exit_code"],
        "verdict": document["verdict"],
        "coverage": coverage.get("verdict"),
        "delta evaluated": coverage.get("data", {}).get("delta", {}).get("evaluated"),
    }
    for name, expected in CASES[case].items():
        if found[name] != expected:
            raise SystemExit(f"{case}: {name} is {found[name]!r}, expected {expected!r}")
    print(f"{case}: as expected: {found}")


if __name__ == "__main__":
    {"make": make, "reports": reports, "verify": verify}[sys.argv[1]](*sys.argv[2:])
