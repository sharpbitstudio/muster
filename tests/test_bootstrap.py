import contextlib
import gc
import hashlib
import http.server
import importlib.util
import io
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest import mock

import muster
from muster import cli, config
from tests.test_cli import git_init
from tests.test_config import TOOL_VERSION_ROWS

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "bootstrap" / "muster.py"
_spec = importlib.util.spec_from_file_location("bootstrap_under_test", SCRIPT)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)

RUNNER = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("bootstrap_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.RELEASES = sys.argv[2]
raise SystemExit(module.main(sys.argv[3:]))
"""
STAND_IN = """
import json, os, sys
with open(os.path.join(os.environ["STAND_IN_LOG"], os.urandom(8).hex()), "w") as log:
    json.dump(sys.argv[1:], log)
exec(os.environ.get("STAND_IN_END", ""))
"""
EARLIER = json.dumps({"schema_version": 1, "tool": {"name": "muster"}, "verdict": "pass"}).encode("ascii")
KILLED = "os.kill(os.getpid(), 9)"
LEAVE = "open('out.json', 'w').write(%r); "


def zipped(source: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("__main__.py", source)
    return buffer.getvalue()


ARCHIVE, OTHER = zipped(STAND_IN), zipped(STAND_IN + "# other\n")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def send(handler, body: bytes = ARCHIVE, status: int = 200, length: int | None = None, **headers: str) -> None:
    handler.send_response(status)
    for name, value in {"Content-Length": str(len(body) if length is None else length), **headers}.items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(body)


class Server(http.server.ThreadingHTTPServer):
    block_on_close = False

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # HTTPServer also looks up the name of the host
        self.server_name, self.server_port = self.server_address


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append(self.path)
        with contextlib.suppress(OSError):  # the client may be gone
            self.server.answer(self)

    def log_message(self, *args):
        pass


class BootstrapCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(warnings.catch_warnings())
        warnings.filterwarnings("ignore", category=UserWarning, module="ssl")  # the certificate store of the machine
        self.enterContext(mock.patch.dict(os.environ))
        for key in [key for key in os.environ if key.startswith("GIT_")]:
            del os.environ[key]
        self.root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        self.log, self.cache, self.repo = (self.root / name for name in ("log", "cache", "repo"))
        os.environ.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CEILING_DIRECTORIES=str(self.root),
            MUSTER_CACHE=str(self.cache),
            STAND_IN_LOG=str(self.log),
            no_proxy="*",
        )
        self.repo.mkdir()
        self.log.mkdir()
        self.enterContext(contextlib.chdir(self.repo))
        self.pin()
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.asked, self.server.answer = [], send
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.stop_server)
        self.address = "http://127.0.0.1:%d" % self.server.server_port
        self.enterContext(mock.patch.object(bootstrap, "RELEASES", self.address))

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def pin(self, archive: bytes = ARCHIVE, version: str = "1.2.3", file: str = "muster.toml") -> None:
        Path(file).write_text(f'[tool]\nversion = "{version}"\nsha256 = "{sha256(archive)}"\n', encoding="ascii")

    def entry(self, archive: bytes = ARCHIVE, version: str = "1.2.3") -> Path:
        return self.cache / "muster" / version / sha256(archive)[:16] / "muster.pyz"

    def store(self, content: bytes = ARCHIVE) -> None:
        self.entry().parent.mkdir(parents=True, exist_ok=True)
        self.entry().write_bytes(content)

    def cached(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.cache.rglob("*") if path.is_file()}

    def runs(self) -> list[list[str]]:
        return [json.loads(file.read_bytes()) for file in self.log.iterdir()]

    def run_script(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bootstrap.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def command(self, *argv: str) -> list[str]:
        return [sys.executable, "-I", "-c", RUNNER, str(SCRIPT), self.address, *argv]

    def failure(self, *argv: str, code: int = 2, kind: str = "bootstrap") -> str:
        actual, _, err = self.run_script(*argv, "--json-out", "out.json")
        document = json.loads(Path("out.json").read_bytes())
        self.assertEqual((actual, document["exit_code"], document["error"]["kind"]), (code, code, kind), err)
        self.assertEqual(document["tool"], {"name": "muster-bootstrap", "version": bootstrap.VERSION})
        return document["error"]["message"]


class DownloadTest(BootstrapCase):
    def test_downloaded_once(self):
        argv = ("check", "--base", "origin/main", "--", "--json-out", "two words")
        self.assertEqual(self.run_script(*argv), (0, "", ""))
        self.assertEqual(self.cached(), {self.entry(): ARCHIVE})
        self.stop_server()
        self.assertEqual(self.run_script(*argv)[0], 0)
        self.assertEqual((self.runs(), self.server.asked), ([list(argv)] * 2, ["/v1.2.3/muster.pyz"]))

    def test_redirect(self):
        def answer(handler):
            if handler.path == "/moved":
                send(handler)
            else:
                # One byte short, so that a client that reads the whole body fails.
                send(handler, body, 302, len(body) + 1, Location="/moved")

        body = bytes(100 * len(ARCHIVE))
        self.server.answer = answer
        with mock.patch.object(bootstrap, "SIZE_LIMIT", len(ARCHIVE)):
            self.assertEqual(self.run_script("loc")[0], 0)
        self.assertEqual((len(self.runs()), self.server.asked), (1, ["/v1.2.3/muster.pyz", "/moved"]))

    def test_failed_download(self):
        def slow(handler):
            send(handler, b"", length=len(ARCHIVE))
            for i in range(len(ARCHIVE)):
                handler.wfile.write(ARCHIVE[i : i + 1])
                time.sleep(0.02)

        def late(handler):
            time.sleep(0.4)
            send(handler)

        rows = (
            ("HTTP 404", lambda handler: send(handler, status=404), {}),
            (f"larger than {len(ARCHIVE) - 1} bytes", send, {"SIZE_LIMIT": len(ARCHIVE) - 1}),
            (f"after 3 of {len(ARCHIVE)} bytes", lambda handler: send(handler, ARCHIVE[:3], length=len(ARCHIVE)), {}),
            ("not complete after 0.2 seconds", slow, {"TOTAL_SECONDS": 0.2}),
            ("cannot download", late, {"OPERATION_SECONDS": 0.1}),
            ("cannot download", lambda handler: handler.wfile.write(b"no status line\r\n\r\n"), {}),
            ("cannot download", lambda handler: send(handler, b"", 302, Location="http://[x"), {}),
            ("checksum mismatch: ", lambda handler: send(handler, OTHER), {}),
        )
        # Two of the answers are never closed; collected in a later test, they would warn in its stderr.
        warnings.simplefilter("ignore", ResourceWarning)
        self.addCleanup(gc.collect)
        for expected, answer, limits in rows:
            with self.subTest(expected=expected), mock.patch.dict(vars(bootstrap), limits):
                self.server.answer = answer
                message = self.failure("check")
                self.assertIn(expected, message)
                self.assertIn(f"{self.address}/v1.2.3/muster.pyz", message)
                self.assertEqual((self.runs(), self.cached()), ([], {}))
        self.assertIn(sha256(ARCHIVE), message)
        self.assertIn(sha256(OTHER), message)
        self.stop_server()
        with mock.patch.object(bootstrap, "OPERATION_SECONDS", 0.1):  # Windows refuses only after two seconds
            self.assertIn("cannot download", self.failure("check"))

    def test_damaged_entry(self):
        for damaged in (OTHER, b"", ARCHIVE + b"\n"):
            with self.subTest(damaged=damaged[-10:]), mock.patch.object(bootstrap, "SIZE_LIMIT", len(ARCHIVE)):
                self.server.asked.clear()
                self.store(damaged)
                self.assertEqual(self.run_script("loc")[0], 0)
                self.assertEqual((self.cached(), len(self.server.asked)), ({self.entry(): ARCHIVE}, 1))

    def test_damaged_entry_and_damaged_download(self):
        self.store(OTHER)
        self.server.answer = lambda handler: send(handler, b"damaged")
        self.assertTrue(self.failure("loc").startswith("checksum mismatch: "))
        self.assertEqual((self.runs(), self.cached(), len(self.server.asked)), ([], {self.entry(): OTHER}, 1))

    def test_replace_that_fails(self):
        for left, code in ((ARCHIVE, 0), (OTHER, 2), (None, 2)):

            def refused(source, target, left=left):
                if left is not None:
                    Path(target).write_bytes(left)
                raise PermissionError(13, "refused")

            with self.subTest(code=code), mock.patch.object(os, "replace", refused):
                self.entry().unlink(missing_ok=True)
                before = len(self.runs())
                self.assertEqual(self.run_script("loc")[0], code)
                self.assertEqual(self.cached(), {} if left is None else {self.entry(): left})
                self.assertEqual(len(self.runs()) - before, 1 if code == 0 else 0)

    def test_entry_that_another_process_is_replacing(self):
        self.store()
        for refusals, code in ((1, 0), (99, 2)):
            answers = [PermissionError(13, "in use")] * refusals

            def busy(file, *args, answers=answers, **kwargs):
                if file == self.entry() and answers:
                    raise answers.pop()
                return open(file, *args, **kwargs)

            with self.subTest(code=code), mock.patch.object(bootstrap, "open", busy, create=True):
                with mock.patch.object(time, "sleep"):
                    self.assertEqual(self.run_script("loc")[0], code)
        self.assertEqual((len(self.runs()), self.server.asked), (1, []))

    def test_file_that_cannot_be_written(self):
        rows = ((tempfile, "mkstemp", OSError(28, "disk full")), (Path, "mkdir", RecursionError("too many folders")))
        for owner, name, error in rows:
            with self.subTest(name=name), mock.patch.object(owner, name, side_effect=error):
                self.assertIn(f"{self.entry()}: {error.args[-1]}", self.failure("loc"))

    def test_two_processes(self):
        together = threading.Barrier(2, timeout=30)

        def answer(handler):
            together.wait()
            send(handler, OTHER if "/v2.0.0/" in handler.path else ARCHIVE)

        self.server.answer = answer
        self.pin(OTHER, "2.0.0", "other.toml")
        rows = (
            (("muster.toml", "other.toml"), {self.entry(): ARCHIVE, self.entry(OTHER, "2.0.0"): OTHER}),
            (("muster.toml", "muster.toml"), {self.entry(): ARCHIVE}),
        )
        for profiles, expected in rows:
            with self.subTest(profiles=profiles):
                for path in self.cached():
                    path.unlink()
                processes = [subprocess.Popen(self.command("--config", name, "loc")) for name in profiles]
                self.assertEqual([process.wait() for process in processes], [0, 0])
                self.assertEqual(self.cached(), expected)
        self.assertEqual((len(self.runs()), len(self.server.asked)), (4, 4))

    def test_real_archive(self):
        out = self.root / "real.pyz"
        build = [sys.executable, REPO_ROOT / "tools" / "build_pyz.py", "--out", out]
        subprocess.run(build, check=True, capture_output=True)
        archive = out.read_bytes()
        self.pin(archive)
        self.server.answer = lambda handler: send(handler, archive)
        proc = subprocess.run(self.command("version"), capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout), (0, f"muster {muster.__version__}\n"), proc.stderr)


class ProfileTest(BootstrapCase):
    def read_pin(self, text: str) -> tuple[str, str]:
        Path("muster.toml").write_text(text, encoding="ascii")
        return bootstrap.read_pin(*bootstrap.find_profile([]))

    def test_version(self):
        digest = sha256(ARCHIVE)
        for version, accepted in TOOL_VERSION_ROWS:
            with self.subTest(version=version):
                text = f'[tool]\nversion = {json.dumps(version)}\nsha256 = "{digest}"\n'
                if accepted:
                    self.assertEqual(self.read_pin(text), (version, digest))
                else:
                    with self.assertRaisesRegex(bootstrap.BootstrapError, r"^muster\.toml: tool\.version: must be "):
                        self.read_pin(text)

    def test_other_bad_pins(self):
        digest = sha256(ARCHIVE)
        version, good = 'version = "1.2.3"\n', f'sha256 = "{digest}"\n'
        rows = (
            ("", "missing key tool.version"),
            ("[tool]\n" + good, "missing key tool.version"),
            ("[tool]\nversion = 1.2\n" + good, "tool.version: "),
            ("tool = 3\n", "tool: "),
            ("[[tool]]\n" + version + good, "tool: "),
            ("[tool]\n" + version, "missing key tool.sha256"),
            ("[tool]\nsha256 = 7\n" + version, "tool.sha256: "),
            *(
                (f'[tool]\n{version}sha256 = "{bad}"\n', "tool.sha256: ")
                for bad in ("", digest[1:], digest + "0", digest[1:] + "A", digest[1:] + "g", digest + "\\n")
            ),
        )
        for text, expected in rows:
            with self.subTest(text=text), self.assertRaises(bootstrap.BootstrapError) as raised:
                self.read_pin(text)
            self.assertTrue(str(raised.exception).startswith(f"muster.toml: {expected}"), raised.exception)

    def test_same_profile_as_the_tool(self):
        inner = self.repo / "docs" / "guide"
        inner.mkdir(parents=True)
        away = str(self.root / "away.toml")
        rows = (
            (self.repo, (), "repo/muster.toml"),
            (inner, (), "repo/docs/guide/muster.toml"),
            (inner, ("--repo", "../.."), "repo/muster.toml"),
            (self.root, ("--repo=repo",), "repo/muster.toml"),
            (inner, ("--repo", str(self.repo), "--config", "docs/other.toml"), "repo/docs/other.toml"),
            (self.repo, ("--config", "docs/../other.toml"), "repo/docs/../other.toml"),
            (self.repo, ("--repo", "docs", "--config", away), "away.toml"),
            (self.repo, ("--config", "first.toml", "--config=last.toml"), "repo/last.toml"),
            (self.repo, ("--repo=", "--config="), "repo"),
        )
        git_rows = ((inner, (), "repo/muster.toml"), (inner, ("--config", "other.toml"), "repo/other.toml"))
        for git, group in ((False, rows), (True, git_rows)):
            if git:
                git_init(self.repo)
            for folder, given, expected in group:
                with self.subTest(git=git, folder=folder.name, given=given), contextlib.chdir(folder):
                    argv = [*given, "check", "--repo", "elsewhere", "--config", "after.toml"]
                    root, file = bootstrap.find_profile(argv)
                    args = cli.build_parser().parse_args([*given, "check"])
                    tool_root = cli._repo_root(args.repo)
                    self.assertEqual((root, file), (tool_root, config.config_path(tool_root, args.config)))
                    self.assertEqual(file, self.root / expected)

    def test_unreadable_profile_is_named_as_the_tool_names_it(self):
        accented = "caf" + chr(0xE9) + ".toml"
        Path(accented).write_bytes(b"schema = \n")
        Path("latin.toml").write_bytes(b'note = "caf\xe9"\n')
        Path("deep.toml").write_bytes(b"list = " + b"[" * 100_000)
        away = self.root / "away.toml"
        for name in ("missing.toml", "MUSTER.toml", accented, "latin.toml", "deep.toml", ".", str(away)):
            with self.subTest(name=ascii(name)):
                with self.assertRaises(config.ConfigError) as raised:
                    config.load(self.repo, name)
                self.assertEqual(self.failure("--config", name, "loc"), str(raised.exception))

    def test_folder_that_cannot_be_resolved(self):
        for given in ((), ("--repo", "docs")):
            with self.subTest(given=given), mock.patch.object(Path, "resolve", side_effect=OSError(13, "denied")):
                with self.assertRaises(cli.UsageError) as raised:
                    cli._repo_root(given[-1] if given else None)
                self.assertEqual(self.failure(*given, "loc"), str(raised.exception))

    def test_json_out_is_never_the_profile_of_the_git_top_level(self):
        git_init(self.repo)
        (self.repo / "docs").mkdir()
        for content in (None, b""):
            with self.subTest(content=content), contextlib.chdir("docs"):
                profile = self.repo / "muster.toml"
                profile.unlink(missing_ok=True)
                if content is not None:
                    profile.write_bytes(content)
                code, _, err = self.run_script("loc", "--json-out", "../muster.toml")
                self.assertEqual((code, profile.read_bytes() if profile.exists() else None), (2, content))
                self.assertIn("cannot write --json-out ../muster.toml: it is the profile", err)


class CacheTest(BootstrapCase):
    def test_base(self):
        first, second, home = (self.root / name for name in ("first", "second", "home"))
        rows = (
            ({"MUSTER_CACHE": str(first), "XDG_CACHE_HOME": str(second)}, first),
            ({"MUSTER_CACHE": "", "XDG_CACHE_HOME": str(second)}, second),
            ({"XDG_CACHE_HOME": str(second)}, second),
            ({"XDG_CACHE_HOME": ""}, home / ".cache"),
            ({}, home / ".cache"),
            ({"MUSTER_CACHE": "first", "XDG_CACHE_HOME": str(second)}, "MUSTER_CACHE"),
            ({"XDG_CACHE_HOME": "~/second"}, "XDG_CACHE_HOME"),
        )
        for variables, expected in rows:
            with self.subTest(variables=variables), mock.patch.dict(os.environ):
                for name in ("MUSTER_CACHE", "XDG_CACHE_HOME"):
                    os.environ.pop(name, None)
                os.environ.update(variables, HOME=str(home), USERPROFILE=str(home))
                if isinstance(expected, Path):
                    self.assertEqual(bootstrap.cache_base(), expected)
                else:
                    self.assertTrue(self.failure("loc").startswith(f"{expected}: must be an absolute path"))

    def test_no_base(self):
        for name in ("MUSTER_CACHE", "XDG_CACHE_HOME"):
            os.environ.pop(name, None)
        with mock.patch.object(os.path, "expanduser", lambda path: path):
            self.assertIn("MUSTER_CACHE", self.failure("loc"))

    def test_no_regular_file_at_the_place(self):
        target = self.root / "right.pyz"
        target.write_bytes(ARCHIVE)

        def link():
            try:
                os.symlink(target, self.entry())
            except OSError:
                raise unittest.SkipTest("cannot create a symbolic link here") from None

        self.entry().parent.mkdir(parents=True)
        for kind, make, remove in (("folder", self.entry().mkdir, os.rmdir), ("link", link, os.unlink)):
            with self.subTest(kind=kind):
                make()
                self.assertIn("is not a regular file", self.failure("loc"))
                remove(self.entry())
        self.assertEqual((self.runs(), self.server.asked), ([], []))

    def test_base_under_a_file(self):
        self.cache.write_bytes(b"")
        self.assertIn(str(self.entry()), self.failure("loc"))
        self.assertEqual((self.cache.read_bytes(), self.server.asked), (b"", []))

    def test_wrong_pin_after_a_good_run(self):
        wrong = f'[tool]\nversion = "1.2.3"\nsha256 = "{sha256(OTHER)}"\n'
        Path("muster.toml").write_text(wrong, encoding="ascii")
        for filled in (False, True):
            with self.subTest(filled=filled):
                if filled:
                    self.store()
                Path("out.json").write_bytes(EARLIER)
                self.assertTrue(self.failure("check").startswith("checksum mismatch: "))
                self.assertEqual((self.runs(), self.cached()), ([], {self.entry(): ARCHIVE} if filled else {}))


class EndTest(BootstrapCase):
    def setUp(self):
        super().setUp()
        self.store()

    def test_exit_codes_that_are_passed_on(self):
        for code in range(4):
            with self.subTest(code=code):
                os.environ["STAND_IN_END"] = LEAVE % f"run {code}" + f"sys.exit({code})"
                self.assertEqual(self.run_script("check", "--json-out", "out.json"), (code, "", ""))
                self.assertEqual(Path("out.json").read_text(encoding="ascii"), f"run {code}")

    def test_abnormal_end(self):
        killed = "exit code 9" if os.name == "nt" else "signal 9"
        for end, expected in (("sys.exit(120)", "exit code 120"), (KILLED, killed)):
            for before in (None, EARLIER):
                for left in (None, EARLIER.decode("ascii"), '{"schema_version": 1, "to'):
                    with self.subTest(end=end, before=before, left=left):
                        Path("out.json").unlink(missing_ok=True)
                        if before is not None:
                            Path("out.json").write_bytes(before)
                        # os.kill() gives no time to flush a file.
                        os.environ["STAND_IN_END"] = ("" if left is None else f"exec({LEAVE % left!r}); ") + end
                        self.assertIn(expected, self.failure("check", code=3, kind="internal"))

    def test_refused_json_out_after_an_abnormal_end(self):
        notes = b'{"notes": []}\n'
        Path("notes.json").write_bytes(notes)
        for name in ("notes.json", "missing/../notes.json"):
            with self.subTest(name=name):
                os.environ["STAND_IN_END"] = f"os.makedirs('missing', exist_ok=True); {KILLED}"
                code, _, err = self.run_script("check", "--json-out", name)
                self.assertEqual((code, Path("notes.json").read_bytes()), (3, notes))
                self.assertIn(f"muster: error: cannot write --json-out {name}: ", err)
                os.rmdir("missing")

    def test_refused_json_out_does_not_change_a_normal_end(self):
        Path("notes.json").write_bytes(b"[]")
        self.assertEqual(self.run_script("check", "--json-out", "notes.json"), (0, "", ""))

    def test_interrupt(self):
        rows = (
            ("git", (), {}),
            ("git, on an old Python", (), {"MINIMUM": (9, 9)}),
            ("archive", ("--repo", "."), {}),
        )
        for during, given, changes in rows:
            Path("out.json").write_bytes(EARLIER)
            with self.subTest(during=during), mock.patch.dict(vars(bootstrap), changes):
                with mock.patch.object(subprocess, "run", side_effect=KeyboardInterrupt):
                    self.assertEqual(self.failure(*given, "check", code=3, kind="internal"), "interrupted")
        Path("out.json").write_bytes(EARLIER)
        with mock.patch.object(bootstrap.JsonOut, "_judge", side_effect=KeyboardInterrupt):
            code, _, err = self.run_script("check", "--json-out", "out.json")
        self.assertEqual((code, err, Path("out.json").read_bytes()), (3, "muster: error: interrupted\n", EARLIER))

    def test_bug(self):
        with mock.patch.object(bootstrap, "read_pin", side_effect=ArithmeticError("odd")):
            self.assertEqual(self.failure("check", code=3, kind="internal"), "ArithmeticError: odd")
            self.assertIn("Traceback", self.run_script("check")[2])
            with mock.patch.object(sys, "stderr", None), contextlib.redirect_stdout(io.StringIO()) as out:
                bootstrap.main(["check", "--format", "json"])
        self.assertEqual(json.loads(out.getvalue())["exit_code"], 3)


class ReportTest(BootstrapCase):
    def test_stdout_and_stderr(self):
        Path("muster.toml").write_bytes(b"")
        message = "muster.toml: missing key tool.version"
        annotation = f"::error title=muster::{message}\n"
        for command, expected in (("loc", annotation), ("check", annotation + "muster: FAILED\n")):
            with self.subTest(command=command):
                self.assertEqual(self.run_script(command), (2, expected, f"muster: error: {message}\n"))
                self.failure(command, "--format", "json")
                out = self.run_script(command, "--format", "json")[1]
                self.assertEqual(out, Path("out.json").read_text(encoding="ascii"))

    def test_streams_that_cannot_take_the_message(self):
        name = "caf" + chr(0x0663) + ".toml"
        command = [sys.executable, "-I", "-X", "utf8=0", str(SCRIPT), "--config", name, "loc"]
        proc = subprocess.run(command, capture_output=True, encoding="utf-8")
        self.assertEqual((proc.returncode, proc.stdout), (2, f"::error title=muster::{name}: not found\n"))
        with mock.patch.object(sys, "stdout", None), mock.patch.object(sys, "stderr", None):
            self.assertEqual(bootstrap.main(["--config", name, "loc"]), 2)
        for broken in ("stdout", "stderr"):
            reader, writer = os.pipe()
            os.close(reader)
            with self.subTest(broken=broken), open(writer, "wb") as pipe:
                streams = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, broken: pipe}
                self.assertEqual(subprocess.run(command, **streams).returncode, 2)


if __name__ == "__main__":
    unittest.main()
