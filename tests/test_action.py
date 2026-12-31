import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import muster
from muster import cli
from tests import smoke_repo

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "action" / "main.py"
_spec = importlib.util.spec_from_file_location("action_under_test", SCRIPT)
action = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(action)

HEAD, RUN = (REPO_ROOT / "action.yml").read_text(encoding="ascii").split("      run: |\n")
EARLIER = json.dumps({"schema_version": 1, "tool": {"name": "muster"}, "verdict": "pass"}).encode("ascii")


def variable(name: str) -> str:
    return "INPUT_" + name.upper().replace("-", "_")


class ActionCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        for key in [key for key in os.environ if key.startswith(("GIT_", "INPUT_")) or key == "GITHUB_STEP_SUMMARY"]:
            del os.environ[key]
        self.root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        os.environ.update(
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(self.root)
        )
        self.enterContext(contextlib.chdir(self.root))
        self.enterContext(mock.patch.object(sys, "path", sys.path[:]))

    def run_action(self, inputs: dict[str, str], code: int = 0) -> tuple[int, list[str] | None, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, {variable(name): value for name, value in inputs.items()}),
            mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code)) as run,
            contextlib.chdir("."),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            actual = action.main()
        if not run.called:
            return actual, None, out.getvalue(), err.getvalue()
        command = run.call_args.args[0]
        self.assertEqual(command[:4], [sys.executable, "-I", "-B", str(REPO_ROOT / "src")])
        return actual, command[4:], out.getvalue(), err.getvalue()

    def tree(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}


class MetadataTest(unittest.TestCase):
    def test_inputs(self):
        inputs = HEAD.split("\ninputs:\n")[1].split("\nruns:\n")[0]
        self.assertEqual(tuple(re.findall(r"^  (\S+):$", inputs, re.M)), action.INPUTS)
        self.assertEqual(re.findall(r"^    (?!description: \S)(.*)$", inputs, re.M), ["default: check"])
        passed = re.findall(r"^        (\S+): (.*)$", HEAD.split("      env:\n")[1], re.M)
        self.assertEqual(passed, [(variable(name), "${{ inputs.%s }}" % name) for name in action.INPUTS])

    def test_script_has_no_expression(self):
        self.assertNotIn("${{", RUN)


class ArgumentsTest(ActionCase):
    def test_table(self):
        every = {
            "command": "check", "base": "origin/main", "skip": "loc", "only": "policy,tests", "strict": "true",
            "fail-on-error": "true", "baseline": "base.json", "snapshot": "true", "config": "conf.toml",
            "json-out": "out.json",
        }  # fmt: skip
        values = ["--base=origin/main", "--skip=loc", "--only=policy,tests", "--baseline=base.json"]
        flags = ["--strict", "--fail-on-error", "--snapshot", "--github"]
        rows = (
            ({}, ["check", "--github"]),
            ({name: " " for name in action.INPUTS}, ["check", "--github"]),
            (every, ["--config=conf.toml", "check", *values, "--json-out=out.json", *flags]),
            ({"strict": "false", "fail-on-error": "false", "snapshot": "false"}, ["check", "--github"]),
            ({"strict": "policy, loc"}, ["check", "--strict-only=policy, loc", "--github"]),
            ({"command": "version"}, ["version"]),
            ({"command": "version", "strict": "true"}, ["version", "--strict"]),
            ({"base": "--snapshot"}, ["check", "--base=--snapshot", "--github"]),
            ({"base": "it's \"main\""}, ["check", "--base=it's \"main\"", "--github"]),
            ({"base": "$(id)`id`"}, ["check", "--base=$(id)`id`", "--github"]),
            ({"command": " loc\n", "base": "\t two words "}, ["loc", "--base=two words", "--github"]),
        )
        for inputs, expected in rows:
            with self.subTest(inputs=inputs):
                self.assertEqual(self.run_action(inputs), (0, expected, "", ""))

    def test_input_of_another_command_is_refused_beside_the_snapshot(self):
        argv = self.run_action({"command": "policy", "snapshot": "true", "skip": "loc, tests"})[1]
        with self.assertRaises(cli.UsageError):
            cli.build_parser().parse_args(argv)


class ErrorTest(ActionCase):
    def test_envelope(self):
        rows = (
            *(({name: "one\ntwo"}, name) for name in action.INPUTS if name not in ("working-directory", "json-out")),
            ({"base": "one" + chr(0x85) + "two"}, "base"),
            ({"command": "coverage-diff"}, "command"),
            ({"snapshot": "maybe"}, "snapshot"),
            ({"fail-on-error": "yes"}, "fail-on-error"),
        )
        Path("inner").mkdir()
        for inputs, name in rows:
            with self.subTest(inputs=inputs):
                given = {"command": "tests", "working-directory": "inner", "json-out": "out.json", **inputs}
                code, argv, out, err = self.run_action(given)
                document = json.loads(Path("inner/out.json").read_bytes())
                message = document["error"]["message"]
                self.assertTrue(message.startswith(f"input {name}: "), message)
                self.assertEqual((code, argv, document["error"]["kind"]), (2, None, "usage"))
                self.assertEqual(document["command"], None if name == "command" else "tests")
                self.assertEqual(document["tool"], {"name": "muster", "version": muster.__version__})
                self.assertEqual((out, err), (f"::error title=muster::{message}\n", f"muster: error: {message}\n"))

    def test_json_out_over_an_input(self):
        rows = (
            ("muster.toml", b"", {}),
            ("conf.toml", b"", {"config": "conf.toml"}),
            ("base.json", EARLIER, {"baseline": "base.json"}),
        )
        for name, content, inputs in rows:
            with self.subTest(name=name):
                Path(name).write_bytes(content)
                before = self.tree()
                code, _, _, err = self.run_action({**inputs, "snapshot": "maybe", "json-out": "./" + name})
                self.assertEqual((code, self.tree()), (2, before))
                self.assertIn(f"cannot write --json-out ./{name}: ", err)

    def test_no_working_directory(self):
        Path("file").write_bytes(b"")
        for folder in ("missing", "file", "one\ntwo"):
            with self.subTest(folder=folder):
                before = self.tree()
                code, argv, out, err = self.run_action({"working-directory": folder, "json-out": "out.json"})
                self.assertEqual((code, argv, self.tree()), (2, None, before))
                self.assertTrue(out.startswith("::error title=muster::input working-directory: "), out)
                self.assertEqual(err.count("\n"), 1, err)


class EndTest(ActionCase):
    def test_exit_codes(self):
        for code in range(4):
            with self.subTest(code=code):
                self.assertEqual(self.run_action({"json-out": "out.json"}, code)[0], code)
                self.assertEqual(self.tree(), {})
        for end, expected in ((120, "exit code 120"), (-9, "signal 9")):
            with self.subTest(end=end):
                self.assertEqual(self.run_action({"json-out": "out.json"}, end)[0], 3)
                error = json.loads(Path("out.json").read_bytes())["error"]
                self.assertEqual(error, {"kind": "internal", "message": f"muster ended with {expected}"})

    def test_smoke_cases(self):
        def step(**inputs):
            environ = {variable(name.replace("_", "-")): value for name, value in inputs.items()}
            environ.update(INPUT_WORKING_DIRECTORY="repo", GITHUB_STEP_SUMMARY=str(self.root / "summary.md"))
            Path("summary.md").unlink(missing_ok=True)
            command = [sys.executable, "-I", "-B", str(SCRIPT)]
            proc = subprocess.run(command, env={**os.environ, **environ}, capture_output=True)
            self.err = proc.stderr
            return "failure" if proc.returncode else "success"

        smoke_repo.make("repo")
        self.assertEqual(step(command="policy", snapshot="true"), "success")
        smoke_repo.reports("repo")
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        cases = {
            "clean": {"base": "main"},
            "no-base": {"base": "no-such-ref", "strict": "true"},
            "bad-input": {"snapshot": "caf" + chr(0xE9)},
        }
        outcomes = {}
        for case, inputs in cases.items():
            with self.subTest(case=case):
                outcomes[case] = step(**inputs, json_out=f"build/{case}.json")
                smoke_repo.verify(case, f"repo/build/{case}.json", outcomes[case])
                if case == "clean":
                    self.assertTrue(Path("summary.md").read_text(encoding="utf-8").endswith("\nmuster: PASSED\n"))
                if case == "bad-input":
                    self.assertIn(inputs["snapshot"], self.err.decode("utf-8"))
        for case, other in (("clean", "no-base"), ("no-base", "bad-input"), ("bad-input", "clean")):
            with self.subTest(case=case, other=other), self.assertRaises(SystemExit):
                smoke_repo.verify(case, f"repo/build/{other}.json", outcomes[case])


@unittest.skipIf(os.name == "nt", "bash may be that of another system")
@unittest.skipUnless(shutil.which("bash"), "no bash here")
class PythonChoiceTest(ActionCase):
    OLD = 'case "$2" in -c) echo False ;; *) echo "${0##*/} $*" ;; esac'
    NEW = OLD.replace("False", "True")
    HINT = "echo Python was not found"

    def choose(self, programs: dict[str, str], system: str = "Linux", **inputs: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as folder:
            for name, body in programs.items():
                program = Path(folder, name)
                program.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8", newline="\n")
                program.chmod(0o755)
            Path("step.sh").write_text(textwrap.dedent(RUN), encoding="ascii", newline="\n")
            environ = {"PATH": folder, "RUNNER_OS": system, "GITHUB_ACTION_PATH": "two words", **inputs}
            command = [shutil.which("bash"), "--noprofile", "--norc", "-eo", "pipefail", "step.sh"]
            proc = subprocess.run(command, env=environ, capture_output=True, text=True)
        return proc.returncode, proc.stdout

    def test_choice(self):
        old, new, hint = self.OLD, self.NEW, self.HINT
        rows = (
            ("Linux", {"python3": new, "python": new}, "python3"),
            ("Windows", {"python3": new, "python": new}, "python"),
            ("Linux", {"python3": old, "python": new}, "python"),
            ("Windows", {"python3": new, "python": hint}, "python3"),
            ("Linux", {"python3": old, "python": old}, "python3"),
            ("Linux", {"python": old}, "python"),
            ("Linux", {"python3": hint, "python": old}, "python"),
        )
        for system, programs, chosen in rows:
            with self.subTest(system=system, programs=programs):
                expected = (0, f"{chosen} -I -B two words/action/main.py\n")
                self.assertEqual(self.choose(programs, system), expected)

    def test_none(self):
        for programs in ({}, {"python3": self.HINT, "python": "exit 1"}):
            with self.subTest(programs=programs):
                code, out = self.choose(programs)
                self.assertEqual((code, out.count("\n")), (2, 1), out)
                self.assertTrue(out.startswith("::error title=muster::"), out)

    def test_real_python(self):
        programs = {"python3": f'exec "{sys.executable}" "$@"'}
        found = self.choose(programs, GITHUB_ACTION_PATH=str(REPO_ROOT), INPUT_COMMAND="version")
        self.assertEqual(found, (0, f"muster {muster.__version__}\n"))


if __name__ == "__main__":
    unittest.main()
