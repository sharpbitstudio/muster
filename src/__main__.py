"""Entry point for `python -I src` and for the zipapp: the folder, or the archive, is sys.path[0].

The version check comes before any import that needs Python 3.11, so this file must stay valid
syntax for older versions (3.8 and newer). When the command line cannot run, this file still keeps
its contract: the JSON envelope goes to --json-out, unless that would replace a file that is no
earlier envelope, and, with --format json, to stdout; text mode prints an error annotation, and for
`check` then its final line, `muster: FAILED`. On an older Python the exit code is 2; when the
command line cannot be imported (a broken install, say), it is 3 and the traceback goes to stderr.
"""

import json
import os
import re
import stat
import sys
import traceback

MINIMUM = (3, 11)
JSON_OUT_LIMIT = 16 * 1024 * 1024  # bytes: a larger file is taken for no envelope
# What argparse takes as a negative number, and so as a value rather than an option (with .match()):
# from Python 3.14 any word that starts with -, an optional . and a digit; before, only a whole
# integer or decimal such as -1 or -.5.
NEGATIVE_NUMBER = re.compile(r"-\.?\d" if sys.version_info >= (3, 14) else r"-\d+$|-\d*\.\d+$")
# The commands and every option string of the command line, at every level (tests keep them equal
# to those of muster.cli).
COMMANDS = (
    "version", "policy", "coverage", "duration", "loc", "tests", "mutation", "coverage-diff", "mutation-diff",
    "check",
)
OPTIONS = (
    "-h", "--help", "--repo", "--config", "--format", "--json-out", "--strict", "--strict-only",
    "--fail-on-error", "--summary-file", "--github", "--snapshot", "--zones-out", "--base", "--diff-file",
    "--no-freshness", "--today", "--before", "--after", "--junit-before", "--junit-after", "--baseline",
    "--skip", "--only",
)
# The options before the command word; each takes a value.
GLOBAL_OPTIONS = ("--repo", "--config")


def _is_value(arg):
    """Whether argparse takes `arg`, after an option that needs a value, as that value, or else as a
    positional argument. An option string, alone or with `=VALUE`, never is."""
    if arg in OPTIONS or ("=" in arg and arg.split("=", 1)[0] in OPTIONS):
        return False
    return not arg.startswith("-") or arg == "-" or bool(NEGATIVE_NUMBER.match(arg)) or " " in arg


def _scan_values(words, option):
    """The value of each `option VALUE` or `option=VALUE`, as argparse would take it, or None."""
    values = []
    for i, arg in enumerate(words):
        if arg == option:
            following = words[i + 1] if i + 1 < len(words) else None
            values.append(following if following is not None and _is_value(following) else None)
        elif arg.startswith(option + "="):
            values.append(arg.split("=", 1)[1])
    return values


def _scan_option(words, option):
    """The value of the last `option VALUE` or `option=VALUE`, as argparse would take it."""
    values = _scan_values(words, option)
    return values[-1] if values else None


def _command_index(words):
    """Where the first positional argument after the global options and their values is, or None."""
    skip = False
    for i, arg in enumerate(words):
        if skip:
            skip = False
        elif arg in GLOBAL_OPTIONS:
            skip = i + 1 < len(words) and _is_value(words[i + 1])
        elif _is_value(arg):
            return i
    return None


def _scan_command(words):
    """The command named in words, when it is a known one."""
    index = _command_index(words)
    return words[index] if index is not None and words[index] in COMMANDS else None


def _scan_inputs(words):
    """The profile and the file of each --baseline named in words, as (label, path)."""
    before = words[: _command_index(words)]
    profile = os.path.join(_scan_option(before, "--repo") or "", _scan_option(before, "--config") or "muster.toml")
    names = [name for name in _scan_values(words, "--baseline") if name and not re.match(r"[0-9]+\Z", name)]
    return [("the profile", profile)] + [("the file of --baseline", name) for name in names]


def json_out_problem(path, inputs, limit):
    """Why an envelope may not be written to `path`, or None. Allowed are a new file, an empty one and
    an earlier envelope of at most `limit` bytes, but none of `inputs`, (label, path) pairs."""
    try:
        for label, other in inputs:
            if os.path.exists(path) and os.path.exists(other):
                same = os.path.samefile(path, other)
            else:
                same = os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(other))
            if same:
                return "it is " + label
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return "it is not a regular file"
        if info.st_size == 0:
            return None
        if info.st_size > limit:
            return "it is larger than %d bytes" % limit
        with open(path, "rb") as handle:
            raw = handle.read()
    except (OSError, ValueError) as exc:  # ValueError: a name that no file can have
        return getattr(exc, "strerror", None) or str(exc)
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        document = None
    if isinstance(document, dict) and type(document.get("schema_version")) is int:  # a bool is no version
        tool = document.get("tool")
        if isinstance(tool, dict) and tool.get("name") in ("muster", "muster-bootstrap"):
            return None
    return "it holds no earlier envelope"


def _print_error(message):
    sys.stderr.write("muster: error: %s\n" % " ".join(message.split()))


def report_error(argv, code, kind, message):
    """Report an error the way the command line reports one, without the command line; returns the
    exit code."""
    words = argv[: argv.index("--")] if "--" in argv else argv
    try:
        from muster import __version__  # muster/__init__.py imports nothing
    except Exception:  # noqa: BLE001 - the version is only for the envelope
        __version__ = None
    document = {
        "schema_version": 1,
        "tool": {"name": "muster", "version": __version__},
        "command": _scan_command(words),
        "commit": None,
        "base": None,
        "verdict": "error",
        "exit_code": code,
        "error": {"kind": kind, "message": message},
        "sections": [],
        "flags": [],
    }
    text = json.dumps(document, indent=2, ensure_ascii=True) + "\n"
    json_out = _scan_option(words, "--json-out")
    if json_out not in (None, "", "-"):
        problem = json_out_problem(json_out, _scan_inputs(words), JSON_OUT_LIMIT)
        if problem is None:
            try:
                folder = os.path.dirname(json_out)
                if folder:
                    os.makedirs(folder, exist_ok=True)
                with open(json_out, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(text)
            except OSError as exc:
                problem = exc.strerror or str(exc)
        if problem is not None:
            _print_error("cannot write --json-out %s: %s" % (json_out, problem))
    if _scan_option(words, "--format") == "json":
        sys.stdout.write(text)
    else:
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        sys.stdout.write("::error title=muster::%s\n" % escaped)
        if document["command"] == "check":
            sys.stdout.write("muster: FAILED\n")
    _print_error(message)
    return code


def refuse_old_python(argv, version):
    """Report that this Python is too old, the way the command line reports a usage error; returns
    the exit code, 2."""
    message = "Python %d.%d or newer is needed, this is %d.%d" % (MINIMUM + tuple(version[:2]))
    return report_error(argv, 2, "usage", message)


def run(argv):
    """Run the command line; returns the exit code."""
    if sys.version_info < MINIMUM:
        return refuse_old_python(argv, sys.version_info)
    try:
        from muster.cli import main  # only after the version check
    except Exception as exc:  # noqa: BLE001 - a broken install still ends with an envelope and exit 3
        traceback.print_exc()
        return report_error(argv, 3, "internal", "%s: %s" % (type(exc).__name__, exc))
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1:]))
