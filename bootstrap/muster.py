"""Runs the muster release that the profile pins; a repository keeps a copy of this file as tools/muster.py.
It must stay Python 3.8 syntax, so that an older Python still gets a clear error."""

import contextlib
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "1"
MINIMUM = (3, 11)
RELEASES = "https://github.com/sharpbitstudio/muster/releases/download"
OPERATION_SECONDS = 30
TOTAL_SECONDS = 120
SIZE_LIMIT = 20 * 1024 * 1024
JSON_OUT_LIMIT = 16 * 1024 * 1024
TOOL_VERSION = re.compile(
    r"(?!.{65})(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}(?:-[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)
SHA256 = re.compile(r"[0-9a-f]{64}")
# argparse of Python 3.14 takes more words as negative numbers, and so as values.
NEGATIVE_NUMBER = re.compile(r"-\.?\d" if sys.version_info >= (3, 14) else r"-\d+$|-\d*\.\d+$")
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
GLOBAL_OPTIONS = ("--repo", "--config")


class BootstrapError(Exception):
    pass


def _is_value(arg):
    if arg in OPTIONS or ("=" in arg and arg.split("=", 1)[0] in OPTIONS):
        return False
    return not arg.startswith("-") or arg == "-" or bool(NEGATIVE_NUMBER.match(arg)) or " " in arg


def _scan_values(words, option):
    values = []
    for i, arg in enumerate(words):
        if arg == option:
            following = words[i + 1] if i + 1 < len(words) else None
            values.append(following if following is not None and _is_value(following) else None)
        elif arg.startswith(option + "="):
            values.append(arg.split("=", 1)[1])
    return values


def _scan_option(words, option):
    values = _scan_values(words, option)
    return values[-1] if values else None


def _command_index(words):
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
    index = _command_index(words)
    return words[index] if index is not None and words[index] in COMMANDS else None


def _scan_inputs(words):
    before = words[: _command_index(words)]
    profile = os.path.join(_scan_option(before, "--repo") or "", _scan_option(before, "--config") or "muster.toml")
    names = [name for name in _scan_values(words, "--baseline") if name and not re.match(r"[0-9]+\Z", name)]
    return [("the profile", profile)] + [("the file of --baseline", name) for name in names]


def _reason(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTP %d" % exc.code
    if isinstance(getattr(exc, "reason", None), Exception):
        return _reason(exc.reason)
    return getattr(exc, "strerror", None) or str(exc) or type(exc).__name__


def _is_envelope(raw):
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return False
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int:  # a bool is no version
        return False
    tool = document.get("tool")
    return isinstance(tool, dict) and tool.get("name") in ("muster", "muster-bootstrap")


class JsonOut:
    """The file of --json-out. Whether it may be written is decided here, before the archive can touch it."""

    def __init__(self, path, inputs):
        self.path = None if path in (None, "", "-") else path
        self.new = self.hidden = self.archive_ran = False
        self.problem = None
        if self.path is not None:
            try:
                self.problem = self._judge(inputs)
            except (OSError, RuntimeError, ValueError) as exc:
                self.problem = _reason(exc)

    def _judge(self, inputs):
        for label, other in inputs:
            if os.path.exists(self.path) and os.path.exists(other):
                same = os.path.samefile(self.path, other)
            else:
                same = os.path.normcase(os.path.realpath(self.path)) == os.path.normcase(os.path.realpath(other))
            if same:
                return "it is " + label
        try:
            info = os.lstat(self.path)
        except FileNotFoundError:
            self.new = True
            # `missing/../name` leads to an existing file once the folder is there.
            self.hidden = os.path.lexists(os.path.realpath(self.path))
            return None
        if not stat.S_ISREG(info.st_mode):
            return "it is not a regular file"
        if info.st_size > JSON_OUT_LIMIT:
            return "it is larger than %d bytes" % JSON_OUT_LIMIT
        if info.st_size > 0:
            with open(self.path, "rb") as handle:
                raw = handle.read()
            if not _is_envelope(raw):
                return "it holds no earlier envelope"
        return None

    def write(self, text):
        if self.path is None or self.problem is not None:
            return self.problem
        mode = "x" if self.new else "w"
        try:
            if self.new and self.archive_ran and not self.hidden and os.path.lexists(self.path):
                if not stat.S_ISREG(os.lstat(self.path).st_mode):
                    return "it is not a regular file"
                mode = "w"
            folder = os.path.dirname(self.path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with open(self.path, mode, encoding="utf-8", newline="\n") as handle:
                handle.write(text)
        except (OSError, RuntimeError, ValueError) as exc:
            return _reason(exc)
        return None


def _print(stream, text):
    try:
        stream.write(text)
        stream.flush()
    except (AttributeError, OSError, ValueError):  # no stream, a closed one or no reader
        _to_null_device(stream)


def _to_null_device(stream):
    # Otherwise the flush at interpreter exit fails again and the process exits 120.
    with contextlib.suppress(Exception):
        descriptor = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY)
        if null != descriptor:  # equal when the descriptor itself was closed
            try:
                os.dup2(null, descriptor)
            finally:
                os.close(null)


def _print_error(message):
    _print(sys.stderr, "muster: error: %s\n" % " ".join(message.split()))


def report(words, json_out, code, kind, message):
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")
    document = {
        "schema_version": 1,
        "tool": {"name": "muster-bootstrap", "version": VERSION},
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
    problem = json_out.write(text)
    if problem is not None:
        _print_error("cannot write --json-out %s: %s" % (json_out.path, problem))
    if _scan_option(words, "--format") == "json":
        _print(sys.stdout, text)
    else:
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        last_line = "muster: FAILED\n" if document["command"] == "check" else ""
        _print(sys.stdout, "::error title=muster::%s\n%s" % (escaped, last_line))
    _print_error(message)
    return code


def find_profile(words):
    before = words[: _command_index(words)]
    repo, config = _scan_option(before, "--repo"), _scan_option(before, "--config")
    root = None
    if not repo:
        with contextlib.suppress(OSError):  # no git on PATH
            proc = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
            if proc.returncode == 0:
                root = Path(proc.stdout.decode("utf-8", "replace").strip())
    if root is None:
        try:
            root = Path(repo or ".").resolve()
        except (OSError, RuntimeError) as exc:  # RuntimeError: a link loop, before Python 3.13
            name = "--repo " + repo if repo else "the working directory"
            raise BootstrapError("%s: cannot resolve the folder: %s" % (name, _reason(exc)))
    return root, root / ("muster.toml" if config is None else config)


def _exact_case(root, file):
    try:
        current, parts = root, file.relative_to(root).parts
    except ValueError:
        current, parts = file.parent, (file.name,)
    for part in parts:
        if part not in ("", ".", ".."):
            try:
                if part not in os.listdir(str(current)):
                    return False
            except OSError:
                return True  # reading the file says what is wrong
        current = current / part
    return True


def read_pin(root, file):
    import tomllib  # needs Python 3.11

    try:
        name = file.relative_to(root).as_posix()
    except ValueError:
        name = str(file)
    try:
        if not _exact_case(root, file):
            raise FileNotFoundError
        tool = tomllib.loads(file.read_bytes().decode("utf-8")).get("tool", {})
    except FileNotFoundError:
        raise BootstrapError("%s: not found" % name)
    except OSError as exc:
        raise BootstrapError("%s: cannot read: %s" % (name, _reason(exc)))
    except UnicodeDecodeError as exc:
        raise BootstrapError("%s: not valid UTF-8 (byte %d)" % (name, exc.start))
    except ValueError as exc:
        raise BootstrapError("%s: invalid TOML: %s" % (name, exc))
    except RecursionError:
        raise BootstrapError("%s: invalid TOML: nested too deeply" % name)
    if not isinstance(tool, dict):
        raise BootstrapError("%s: tool: must be a table with the keys version and sha256" % name)
    for key, pattern, shape in (
        ("version", TOOL_VERSION, "X.Y.Z or X.Y.Z-<label>, at most 64 characters"),
        ("sha256", SHA256, "64 lower-case hex digits"),
    ):
        if key not in tool:
            raise BootstrapError("%s: missing key tool.%s" % (name, key))
        if not isinstance(tool[key], str) or not pattern.fullmatch(tool[key]):
            raise BootstrapError("%s: tool.%s: must be a string, %s" % (name, key, shape))
    return tool["version"], tool["sha256"]


def cache_base():
    for name in ("MUSTER_CACHE", "XDG_CACHE_HOME"):
        value = os.environ.get(name)
        if value:
            if not Path(value).is_absolute():
                raise BootstrapError("%s: must be an absolute path, got %s" % (name, value))
            return Path(value)
    base = Path(os.path.expanduser("~/.cache"))
    if not base.is_absolute():
        raise BootstrapError("no folder for the cache: set MUSTER_CACHE to an absolute path")
    return base


def _cached_digest(path):
    for pause in (0.05, 0.1, 0.2, 0.4, None):
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                raise BootstrapError("the cache file %s is not a regular file" % path)
            if info.st_size > SIZE_LIMIT:
                return None
            with open(path, "rb") as handle:
                return hashlib.sha256(handle.read()).hexdigest()
        except FileNotFoundError:
            return None
        except PermissionError:  # on Windows also for a moment while another process replaces the file
            if pause is None:
                raise
            time.sleep(pause)


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()  # the caller reads an open answer whole into memory
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url):
    body, failures = bytearray(), []

    def receive():
        try:
            opener = urllib.request.build_opener(_RedirectHandler)
            with opener.open(url, timeout=OPERATION_SECONDS) as response:
                block = response.read1(65536)
                while block:
                    body.extend(block)
                    if len(body) > SIZE_LIMIT:
                        raise ValueError("it is larger than %d bytes" % SIZE_LIMIT)
                    block = response.read1(65536)
                length = response.headers.get("Content-Length", "")
                if length.isdigit() and int(length) != len(body):
                    raise ValueError("it ended after %d of %s bytes" % (len(body), length))
        except Exception as exc:  # noqa: BLE001 - raised again below
            failures.append(exc)

    # A thread, since no socket timeout bounds a name lookup or an answer that comes byte by byte.
    worker = threading.Thread(target=receive, daemon=True)
    worker.start()
    deadline = time.monotonic() + TOTAL_SECONDS
    while worker.is_alive() and time.monotonic() < deadline:
        worker.join(0.1)  # in short steps: on Windows Ctrl-C does not end a join()
    try:
        if worker.is_alive():
            raise TimeoutError("not complete after %s seconds" % TOTAL_SECONDS)
        if failures:
            raise failures[0]
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise BootstrapError("cannot download %s: %s" % (url, _reason(exc)))
    return bytes(body)


def get_archive(version, sha256):
    path = cache_base() / "muster" / version / sha256[:16] / "muster.pyz"
    try:
        if _cached_digest(path) == sha256:
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        url = "%s/v%s/muster.pyz" % (RELEASES, version)
        body = _download(url)
        digest = hashlib.sha256(body).hexdigest()
        if digest != sha256:
            raise BootstrapError(
                "checksum mismatch: %s has the SHA-256 %s, the profile pins %s" % (url, digest, sha256)
            )
        handle, temporary = tempfile.mkstemp(prefix="download-", dir=str(path.parent))
        try:
            with open(handle, "wb") as file:
                file.write(body)
            try:
                os.replace(temporary, path)
            except OSError:  # on Windows also when another process has just put it there and runs it
                if _cached_digest(path) != sha256:
                    raise
        finally:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
    except (OSError, RecursionError) as exc:  # mkdir() calls itself once for each missing folder
        raise BootstrapError("the cache file %s: %s" % (path, _reason(exc)))
    return path


def main(argv):
    words = argv[: argv.index("--")] if "--" in argv else argv
    inputs, found, failure = _scan_inputs(words), None, None
    try:
        found = find_profile(words)
        inputs.append(("the profile", found[1]))
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - raised again below, once --json-out is decided
        failure = exc
    json_out = JsonOut(None, inputs)
    try:
        json_out = JsonOut(_scan_option(words, "--json-out"), inputs)
        if sys.version_info < MINIMUM and not isinstance(failure, KeyboardInterrupt):
            raise BootstrapError("Python %d.%d or newer is needed, this is %d.%d" % (MINIMUM + sys.version_info[:2]))
        if failure is not None:
            raise failure
        archive = get_archive(*read_pin(*found))
        json_out.archive_ran = True
        code = subprocess.run([sys.executable, "-I", str(archive)] + argv).returncode
        if code in (0, 1, 2, 3):
            return code
        end = "signal %d" % -code if code < 0 else "exit code %d" % code
        return report(words, json_out, 3, "internal", "muster ended with %s" % end)
    except BootstrapError as exc:
        return report(words, json_out, 2, "bootstrap", str(exc))
    except KeyboardInterrupt:
        return report(words, json_out, 3, "internal", "interrupted")
    except Exception as exc:  # noqa: BLE001 - a bug still ends with an envelope and exit 3
        _print(sys.stderr, traceback.format_exc())
        return report(words, json_out, 3, "internal", "%s: %s" % (type(exc).__name__, exc))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
