"""Turns the inputs of action.yml into a command line of muster and runs it.
It must stay Python 3.8 syntax, so that an older Python still gets a clear error."""

import contextlib
import os
import runpy
import subprocess
import sys
import unicodedata

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
COMMANDS = ("check", "policy", "coverage", "duration", "loc", "tests", "mutation", "version")
INPUTS = (
    "command", "base", "skip", "only", "strict", "fail-on-error", "baseline", "snapshot", "config",
    "working-directory", "json-out",
)


def read_inputs(environ):
    """The inputs that are given, and the problem of each one that cannot be used."""
    values, problems = {}, {}
    for name in INPUTS:
        value = environ.get("INPUT_" + name.upper().replace("-", "_"), "").strip()
        if any(unicodedata.category(char) == "Cc" for char in value):
            problems[name] = "has a control character"
        elif value:
            values[name] = value
    if "command" not in problems:
        values.setdefault("command", "check")
    for name, allowed in (("command", COMMANDS), ("fail-on-error", ("true", "false")), ("snapshot", ("true", "false"))):
        if name in values and values[name] not in allowed:
            problems[name] = "must be one of %s, not %s" % (", ".join(allowed), values.pop(name))
    return values, problems


def build_argv(values):
    argv = ["--config=" + values["config"]] if "config" in values else []
    if "command" in values:
        argv.append(values["command"])
    for name in ("base", "skip", "only", "baseline", "json-out"):
        if name in values:
            argv.append("--%s=%s" % (name, values[name]))
    strict = values.get("strict", "false")
    if strict != "false":
        argv.append("--strict" if strict == "true" else "--strict-only=" + strict)
    if values.get("fail-on-error") == "true":
        argv.append("--fail-on-error")
    # After every value: argparse takes `--skip=a, b`, where the command has no --skip, as the file of --snapshot.
    if values.get("snapshot") == "true":
        argv.append("--snapshot")
    if values.get("command") != "version":
        argv.append("--github")
    return argv


def fail(argv, code, kind, message):
    sys.path.insert(0, SRC)  # report_error() imports the version
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    entry_point = runpy.run_path(os.path.join(SRC, "__main__.py"), run_name="entry_point")
    return entry_point["report_error"](argv, code, kind, message)


def main():
    values, problems = read_inputs(os.environ)
    folder = values.get("working-directory")
    if folder is not None:
        try:
            os.chdir(folder)
        except OSError as exc:
            problems["working-directory"] = "%s: %s" % (folder, exc.strerror or exc)
    if "working-directory" in problems:
        values.pop("json-out", None)  # it is relative to that folder
    argv = build_argv(values)
    if problems:
        return fail(argv, 2, "usage", "; ".join("input %s: %s" % item for item in problems.items()))
    try:
        code = subprocess.run([sys.executable, "-I", "-B", SRC] + argv).returncode
    except OSError as exc:
        return fail(argv, 3, "internal", "cannot run muster: %s" % (exc.strerror or exc))
    if code in (0, 1, 2, 3):
        return code
    end = "signal %d" % -code if code < 0 else "exit code %d" % code
    return fail(argv, 3, "internal", "muster ended with %s" % end)


if __name__ == "__main__":
    raise SystemExit(main())
