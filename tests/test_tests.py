"""Tests of the tests command, end to end through cli.main on a synthetic git repository: the JUnit
totals and the state table, the baseline file or count and its errors, the flags and annotations of
a weakening, the skip markers added since a base, the keys it needs and the output channels.

Every run happens in temporary folders, with git's global and system configuration switched off. The
repository is on branch `feature`, cut from `main` with nothing committed since. Non-ASCII and
control characters are built at run time with chr().
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from muster import cli, policy, tests
from muster.config import Config
from muster.report import Report, ReportError, code_span

IDENTITY = (
    "-c", "user.name=Test",
    "-c", "user.email=test@users.noreply.github.com",
    "-c", "commit.gpgsign=false",
)  # fmt: skip
MAIN = "src/main/java/org/example/app"
TESTS = "src/test/java/org/example/app"
ENGINE = f"{MAIN}/Engine.java"
ENGINE_TEST = f"{TESTS}/EngineTest.java"
LEDGER_TEST = f"{TESTS}/LedgerTest.java"
GONE_TEST = f"{TESTS}/GoneTest.java"
GLOB = "build/test-results/TEST-*.xml"
ENGINE_XML = "build/test-results/TEST-org.example.app.EngineTest.xml"
LEDGER_XML = "build/test-results/TEST-org.example.app.LedgerTest.xml"
PROFILE = """\
schema = 1

[source]
roots = ["src/main/java"]
tests = ["src/test/java"]
include = ["**/*.java"]
generated = ["**/gen/**"]

[tests]
results = "build/test-results/TEST-*.xml"
"""
TESTS_LINE = 'tests = ["src/test/java"]\n'
INCLUDE_LINE = 'include = ["**/*.java"]\n'
ENGINE_TEST_TEXT = "class EngineTest {\n    @Test\n    void runs() {}\n}\n"
# The totals of the two JUnit files of the setup: 5 test cases, 1 skipped, 1 failed, 2 suites.
TOTALS = {"executed": 4, "skipped": 1, "failed": 1, "suites": 2}
TOTALS_TEXT = "4 executed, 1 skipped, 1 failed (2 suite(s))"
NOT_EVALUATED = f"tests: NOT EVALUATED (no JUnit XML matches {GLOB})"


def junit_xml(suite: str, passed: int = 1, skipped: int = 0, failed: int = 0) -> str:
    cases = [f'<testcase name="passes{nr}" classname="{suite}"/>' for nr in range(passed)]
    cases += [f'<testcase name="skips{nr}" classname="{suite}"><skipped/></testcase>' for nr in range(skipped)]
    cases += [
        f'<testcase name="fails{nr}" classname="{suite}"><failure message="no"/></testcase>' for nr in range(failed)
    ]
    body = "".join(cases)
    head = '<?xml version="1.0" encoding="UTF-8"?>\n'
    return f'{head}<testsuite name="{suite}" hostname="localhost">{body}</testsuite>\n'


def envelope_doc(executed: int = 6, skipped: int = 0, commit: str | None = "c0ffee") -> dict:
    """A muster envelope of schema 1 with one clean tests section."""
    section = {"name": "tests", "verdict": "pass", "errors": [], "data": {"executed": executed, "skipped": skipped}}
    return {
        "schema_version": 1,
        "tool": {"name": "muster", "version": "0.0.1"},
        "command": "tests",
        "commit": commit,
        "verdict": "pass",
        "exit_code": 0,
        "sections": [section],
        "flags": [],
    }


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()


@dataclass
class Outcome:
    code: int
    out: str
    err: str
    env: dict | None
    summary: str

    @property
    def section(self) -> dict:
        return self.env["sections"][0]

    @property
    def data(self) -> dict:
        return self.section["data"]

    @property
    def totals(self) -> dict:
        return {key: self.data[key] for key in ("executed", "skipped", "failed", "suites")}

    @property
    def annotations(self) -> list[str]:
        return [line for line in self.out.splitlines() if line.startswith("::")]

    @property
    def verdict(self) -> str:
        return self.section["verdict_text"]

    @property
    def flag_ids(self) -> list[str]:
        return [flag["id"] for flag in self.env["flags"]]


class TestsCase(unittest.TestCase):
    """A git repository with a main and a test file, two JUnit files, a profile and a separate
    working directory."""

    SUBFOLDER = ""  # the folder of the profile inside the git work tree

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        for key in [key for key in os.environ if key.startswith("GIT_") or key == "GITHUB_STEP_SUMMARY"]:
            del os.environ[key]
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)
        self.top = self.root / "repo"
        self.repo = self.top / self.SUBFOLDER if self.SUBFOLDER else self.top
        self.work = self.root / "work"
        self.work.mkdir()
        self.enterContext(contextlib.chdir(self.work))
        self.json_out = self.work / "out.json"
        self.summary = self.work / "summary.md"
        self.write(".gitignore", "build/\n")
        self.write("muster.toml", PROFILE)
        self.write(ENGINE, "class Engine {}\n")
        self.write(ENGINE_TEST, ENGINE_TEST_TEXT)
        self.write(GONE_TEST, "class GoneTest {\n    @Disabled\n    void old() {}\n}\n")
        self.write(ENGINE_XML, junit_xml("org.example.app.EngineTest", passed=2, skipped=1, failed=1))
        self.write(LEDGER_XML, junit_xml("org.example.app.LedgerTest"))
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")
        self.git("checkout", "-q", "-b", "feature")

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", *IDENTITY, *args], cwd=self.top, check=True, capture_output=True)
        return proc.stdout.decode("utf-8").strip()

    def write(self, path: str, content) -> Path:
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return file

    def baseline(self, document, name: str = "base.json") -> Path:
        """A baseline file in the working directory: a dict as JSON, or bytes as they are."""
        file = self.work / name
        file.write_bytes(document if isinstance(document, bytes) else json.dumps(document).encode("ascii"))
        return file

    def main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def run_tests(self, *options: str) -> Outcome:
        self.json_out.unlink(missing_ok=True)
        self.summary.unlink(missing_ok=True)
        code, out, err = self.main(
            "tests", "--json-out", str(self.json_out), "--summary-file", str(self.summary), *options
        )
        env = json.loads(self.json_out.read_bytes().decode("ascii")) if self.json_out.exists() else None
        summary = self.summary.read_bytes().decode("utf-8") if self.summary.exists() else ""
        return Outcome(code, out, err, env, summary)

    def no_results(self) -> None:
        for name in (ENGINE_XML, LEDGER_XML):
            (self.repo / name).unlink()

    def broken_results(self) -> None:
        self.write(LEDGER_XML, "<testsuite")


class StateTableTest(TestsCase):
    def test_each_state_of_the_junit_files_and_the_baseline(self):
        valid = {"executed": 6, "skipped": 0, "commit": "c0ffee", "source": "file"}
        drop = {"executed": 2, "skipped_rise": 1}
        missing = "no baseline at missing.json"
        rows = [
            # (JUnit state, baseline option, totals, baseline, drop, flag ids, section verdict)
            ("read", None, TOTALS, None, None, [], "pass"),
            ("read", "base.json", TOTALS, valid, drop, ["test-count-drop::6->4#1", "skipped-rise::0->1#1"], "warn"),
            ("read", "missing.json", TOTALS, None, None, [], "error"),
            ("broken", None, None, None, None, [], "error"),
            ("broken", "base.json", None, valid, None, [], "error"),
            ("broken", "missing.json", None, None, None, [], "error"),
            ("none", None, None, None, None, [], "not-evaluated"),
            ("none", "missing.json", None, None, None, [], "error"),
            ("none", "base.json", None, valid, {"executed": 6, "skipped_rise": None}, ["test-count-drop::6->0#1"],
             "not-evaluated"),
        ]  # fmt: skip
        self.baseline(envelope_doc())
        nothing = dict.fromkeys(TOTALS)
        for state, option, totals, baseline, dropped, ids, verdict in rows:
            with self.subTest(junit=state, baseline=option):
                self.write(ENGINE_XML, junit_xml("org.example.app.EngineTest", passed=2, skipped=1, failed=1))
                self.write(LEDGER_XML, junit_xml("org.example.app.LedgerTest"))
                if state == "broken":
                    self.broken_results()
                elif state == "none":
                    self.no_results()
                outcome = self.run_tests(*(["--baseline", option] if option else []))
                self.assertEqual(outcome.code, 0, outcome.out + outcome.err)
                self.assertEqual(outcome.totals, totals or nothing)
                self.assertEqual((outcome.data["baseline"], outcome.data["drop"]), (baseline, dropped))
                self.assertEqual(outcome.flag_ids, ids)
                self.assertEqual((outcome.section["verdict"], outcome.section["violation"]), (verdict, False))
                self.assertIsNone(outcome.data["skip_markers_added"])
                if option == "missing.json":
                    self.assertIn(missing, outcome.section["errors"])

    def test_read_without_a_baseline_passes_with_failed_tests(self):
        outcome = self.run_tests("--strict")
        self.assertEqual((outcome.code, outcome.section["verdict"], outcome.annotations), (0, "pass", []))
        self.assertEqual(outcome.verdict, f"tests: {TOTALS_TEXT}; no baseline: drop not evaluated")
        self.assertEqual(outcome.out, f"tests: {TOTALS_TEXT}; no baseline: drop not evaluated\n")
        self.assertEqual(
            outcome.summary,
            f"## Tests\n\n{TOTALS_TEXT}.\n\nNo baseline: drop not evaluated.\n\n"
            "No base: skip markers not evaluated.\n\n",
        )

    def test_drop_and_rise_against_a_baseline_file(self):
        self.baseline(envelope_doc())
        outcome = self.run_tests("--baseline", "base.json", "--strict")
        self.assertEqual((outcome.code, outcome.section["violation"]), (0, False))
        drop = "executed tests dropped by 2 against the baseline (6 -> 4)"
        rise = "skipped tests rose by 1 against the baseline (0 -> 1)"
        self.assertEqual(outcome.annotations, [f"::warning title=Tests::{drop}", f"::warning title=Tests::{rise}"])
        self.assertEqual([(flag["kind"], flag["path"], flag["detail"]) for flag in outcome.env["flags"]],
                         [("test-count-drop", None, drop), ("skipped-rise", None, rise)])  # fmt: skip
        self.assertEqual({flag["severity"] for flag in outcome.env["flags"]}, {"weakening"})
        pad = "executed -2 against the baseline, skipped +1"
        self.assertEqual(outcome.verdict, f"tests: {TOTALS_TEXT}; {pad}")
        table = (
            "| | this run | baseline | change |\n|---|---:|---:|---:|\n"
            "| executed | 4 | 6 | -2 |\n| skipped | 1 | 0 | +1 |\n"
        )
        self.assertEqual(
            outcome.summary,
            f"## Tests\n\n{TOTALS_TEXT}.\n\nBaseline: `base.json`, commit `c0ffee`.\n\n{table}\n"
            f"- Executed tests dropped by 2 against the baseline (6 -> 4).\n"
            f"- Skipped tests rose by 1 against the baseline (0 -> 1).\n\n"
            "No base: skip markers not evaluated.\n\n",
        )

    def test_no_drop_against_the_baseline(self):
        self.baseline(envelope_doc(executed=3, skipped=1, commit=None))
        outcome = self.run_tests("--baseline", "base.json")
        self.assertEqual(outcome.data["drop"], {"executed": 0, "skipped_rise": 0})
        self.assertEqual((outcome.env["flags"], outcome.annotations), ([], []))
        self.assertEqual(outcome.verdict, f"tests: {TOTALS_TEXT}; no drop against the baseline")
        self.assertIn("Baseline: `base.json`.\n", outcome.summary)
        self.assertIn("| executed | 4 | 3 | +1 |\n| skipped | 1 | 1 | 0 |\n", outcome.summary)

    def test_no_junit_file_is_not_evaluated_also_under_strict(self):
        self.no_results()
        for options in ([], ["--strict"], ["--fail-on-error"]):
            with self.subTest(options=options):
                outcome = self.run_tests(*options)
                self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "not-evaluated"))
                self.assertEqual(outcome.section["violation"], False)
                self.assertEqual(outcome.annotations, [f"::warning title=Tests::no JUnit XML matches {GLOB}"])
                self.assertEqual(outcome.verdict, NOT_EVALUATED)
                self.assertIn(f"**NOT EVALUATED**: no JUnit XML matches `{GLOB}`.\n", outcome.summary)

    def test_no_junit_file_against_a_baseline(self):
        self.no_results()
        self.baseline(envelope_doc(executed=6))
        outcome = self.run_tests("--baseline", "base.json", "--strict")
        self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "not-evaluated"))
        self.assertEqual(outcome.verdict, f"{NOT_EVALUATED}; executed -6 against the baseline")
        drop = "executed tests dropped by 6 against the baseline (6 -> 0)"
        self.assertEqual(outcome.annotations[1:], [f"::warning title=Tests::{drop}"])
        self.assertIn("| executed | n/a | 6 | n/a |\n| skipped | n/a | 0 | n/a |\n", outcome.summary)
        # a baseline without executed tests gives no drop
        self.baseline(envelope_doc(executed=0))
        outcome = self.run_tests("--baseline", "base.json")
        self.assertEqual((outcome.data["drop"], outcome.env["flags"]), ({"executed": 0, "skipped_rise": None}, []))
        self.assertEqual(outcome.verdict, NOT_EVALUATED)

    def test_unreadable_junit_file_is_an_input_error(self):
        self.broken_results()
        for options, code, violation in (([], 0, False), (["--fail-on-error"], 1, False), (["--strict"], 1, True)):
            with self.subTest(options=options):
                outcome = self.run_tests(*options)
                self.assertEqual((outcome.code, outcome.section["verdict"]), (code, "error"))
                self.assertEqual(outcome.section["violation"], violation)
                (error,) = outcome.section["errors"]
                self.assertTrue(error.startswith(f"{LEDGER_XML}: not well-formed XML: "), error)
                self.assertEqual(outcome.verdict, f"tests: ERROR ({error})")
                self.assertIn(f"**ERROR**: some inputs could not be read:\n\n- {code_span(error)}\n", outcome.summary)
                self.assertIn("The totals are left out: a JUnit file could not be read.\n", outcome.summary)

    def test_junit_file_that_cannot_be_read_leaves_the_totals_out(self):
        read_bytes = Path.read_bytes

        def denied(path: Path) -> bytes:
            if path.name == Path(LEDGER_XML).name:
                raise PermissionError(13, "Permission denied")
            return read_bytes(path)

        for options, code in (([], 0), (["--fail-on-error"], 1)):
            with self.subTest(options=options):
                with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=denied):
                    outcome = self.run_tests(*options)
                self.assertEqual((outcome.code, outcome.section["verdict"]), (code, "error"), outcome.err)
                (error,) = outcome.section["errors"]
                self.assertTrue(error.startswith(f"{LEDGER_XML}: "), error)
                self.assertEqual(outcome.totals, dict.fromkeys(TOTALS))
                self.assertEqual(outcome.verdict, f"tests: ERROR ({error})")

    def test_baseline_error_keeps_the_totals(self):
        self.baseline(b"[]")
        outcome = self.run_tests("--baseline", "base.json", "--fail-on-error")
        self.assertEqual((outcome.code, outcome.totals), (1, TOTALS))
        error = "base.json: not a muster envelope of schema 1"
        self.assertEqual((outcome.section["errors"], outcome.verdict), ([error], f"tests: ERROR ({error})"))
        self.assertEqual(outcome.annotations, [f"::error title=Tests::{error}"])
        self.assertIn(f"{TOTALS_TEXT}.\n\n**ERROR**: some inputs could not be read:\n\n- `{error}`\n", outcome.summary)

    def test_round_trip_through_the_envelope(self):
        first = self.work / "first.json"
        code, _, err = self.main("tests", "--json-out", str(first))
        self.assertEqual(code, 0, err)
        outcome = self.run_tests("--baseline", "first.json")
        commit = self.git("rev-parse", "HEAD")
        self.assertEqual(outcome.data["baseline"], {"executed": 4, "skipped": 1, "commit": commit, "source": "file"})
        self.assertEqual(outcome.data["drop"], {"executed": 0, "skipped_rise": 0})
        self.assertEqual((outcome.env["flags"], outcome.section["verdict"]), ([], "pass"))

    def test_skipped_tests_without_a_baseline_give_no_flag(self):
        self.write(LEDGER_XML, junit_xml("org.example.app.LedgerTest", passed=0, skipped=3))
        outcome = self.run_tests()
        self.assertEqual((outcome.data["skipped"], outcome.env["flags"]), (4, []))


class BaselineOptionTest(TestsCase):
    def test_count_against_a_file_whose_name_is_a_number(self):
        self.baseline(envelope_doc(executed=1), name="123")
        for value, baseline in (
            ("123", {"executed": 123, "skipped": None, "commit": None, "source": "count"}),
            ("./123", {"executed": 1, "skipped": 0, "commit": "c0ffee", "source": "file"}),
        ):
            with self.subTest(value=value):
                outcome = self.run_tests("--baseline", value)
                self.assertEqual((outcome.code, outcome.data["baseline"]), (0, baseline), outcome.err)
        outcome = self.run_tests("--baseline", "0007")
        self.assertEqual(outcome.data["drop"], {"executed": 3, "skipped_rise": None})
        self.assertEqual(outcome.flag_ids, ["test-count-drop::7->4#1"])
        self.assertIn("Baseline: the count 7 of executed tests.\n", outcome.summary)
        self.assertIn("| skipped | 1 | n/a | n/a |\n", outcome.summary)

    def test_bad_values_are_usage_errors(self):
        out_of_range = "a count must be from 0 to 9223372036854775807"
        hint = "(a file whose name is a number is given as ./{})"
        cases = (
            (["--baseline", ""], "the value is empty"),
            (["--baseline="], "the value is empty"),
            (["--baseline", "base" + chr(0)], "the value has a NUL"),
            (["--baseline", "9" * 19], out_of_range),
            (["--baseline", "1" * 20], f"{out_of_range} {hint.format('1' * 20)}"),  # short: repeated
            (["--baseline", "1" * 21], f"{out_of_range} {hint.format('N')}"),
            (["--baseline", "1" * 5000], f"{out_of_range} {hint.format('N')}"),  # more digits than int() converts
            (["--baseline", str(2**63)], out_of_range),
        )
        for argv, message in cases:
            with self.subTest(argv=argv):
                outcome = self.run_tests(*argv)
                self.assertEqual((outcome.code, outcome.env["error"]["kind"]), (2, "usage"))
                self.assertIn(message, outcome.env["error"]["message"])
                self.assertLess(len(outcome.env["error"]["message"]), 200)
        self.assertEqual(self.run_tests("--baseline", str(2**63 - 1)).code, 0)

    def test_baseline_is_read_after_the_clash_check_and_the_removal(self):
        base = self.baseline(envelope_doc())
        read_baseline = tests.read_baseline
        stale_seen = []

        def reading(value: str) -> tests.Baseline:
            stale_seen.append(self.json_out.exists())
            return read_baseline(value)

        with mock.patch("muster.tests.read_baseline", side_effect=reading) as spy:
            code, _, err = self.main("tests", "--baseline", "base.json", "--json-out", "base.json")
            self.assertEqual((code, spy.call_count), (2, 0), err)
            self.assertIn("error: --json-out base.json is --baseline base.json\n", err)
            self.assertEqual(json.loads(base.read_bytes()), envelope_doc())
            self.json_out.write_bytes(b"stale\n")
            code, _, err = self.main("tests", "--baseline", "base.json", "--json-out", str(self.json_out))
        self.assertEqual((code, stale_seen), (0, [False]), err)
        env = json.loads(self.json_out.read_bytes().decode("ascii"))
        self.assertEqual(env["sections"][0]["data"]["baseline"]["executed"], 6)

    def test_each_run_is_the_baseline_of_the_next_after_a_missing_one(self):
        code, _, err = self.main("tests", "--baseline", "prev.json", "--json-out", "cur.json")
        self.assertEqual(code, 0, err)
        first = json.loads((self.work / "cur.json").read_bytes().decode("ascii"))["sections"][0]
        self.assertEqual(first["errors"], ["no baseline at prev.json"])
        self.assertEqual({key: first["data"][key] for key in TOTALS}, TOTALS)
        self.write(LEDGER_XML, junit_xml("org.example.app.LedgerTest", passed=0))  # one executed test fewer
        outcome = self.run_tests("--baseline", "cur.json")
        self.assertEqual((outcome.code, outcome.section["errors"]), (0, []), outcome.err)
        commit = self.git("rev-parse", "HEAD")
        self.assertEqual(outcome.data["baseline"], {"executed": 4, "skipped": 1, "commit": commit, "source": "file"})
        self.assertEqual(outcome.data["drop"], {"executed": 1, "skipped_rise": 0})
        self.assertEqual(outcome.flag_ids, ["test-count-drop::4->3#1"])

    def test_type_of_the_value(self):
        self.assertEqual(tests.baseline_argument("42"), 42)
        self.assertEqual(tests.baseline_argument("./42"), "./42")
        self.assertEqual(tests.baseline_argument("builds/base.json"), "builds/base.json")
        self.assertEqual(tests.baseline_argument("-1"), "-1")  # no count: only ASCII digits are
        self.assertEqual(tests.baseline_argument(chr(0x0663)), chr(0x0663))
        for text in ("", "x" + chr(0), "9" * 19):
            with self.subTest(text=text), self.assertRaises(argparse.ArgumentTypeError):
                tests.baseline_argument(text)

    def test_wiring(self):
        analysis = cli.ANALYSES["tests"]
        self.assertIs(analysis.protected, policy.protected)
        self.assertEqual(analysis.option_inputs(argparse.Namespace(baseline="base.json")),
                         [("--baseline base.json", Path("base.json"))])  # fmt: skip
        self.assertEqual(analysis.option_inputs(argparse.Namespace(baseline=12)), [])
        self.assertEqual(analysis.option_inputs(argparse.Namespace(baseline=None)), [])
        self.assertEqual(list(cli.ANALYSES)[3:6], ["loc", "tests", "mutation"])


class ReadBaselineTest(unittest.TestCase):
    """tests.read_baseline() over the files of a temporary working directory."""

    def setUp(self):
        self.folder = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(contextlib.chdir(self.folder))

    def read(self, document) -> str:
        """The message of the ReportError for this content of base.json."""
        data = document if isinstance(document, bytes) else json.dumps(document).encode("ascii")
        (self.folder / "base.json").write_bytes(data)
        with self.assertRaises(ReportError) as caught:
            tests.read_baseline("base.json")
        return str(caught.exception)

    def changed(self, **keys) -> dict:
        document = envelope_doc()
        for key, value in keys.items():
            if value is KeyError:
                del document[key]
            else:
                document[key] = value
        return document

    def section(self, **keys) -> dict:
        section = envelope_doc()["sections"][0]
        for key, value in keys.items():
            if value is KeyError:
                del section[key]
            else:
                section[key] = value
        return self.changed(sections=[section])

    def test_valid_document(self):
        (self.folder / "base.json").write_bytes(json.dumps(self.changed(exit_code=2, verdict="error")).encode("ascii"))
        self.assertEqual(tests.read_baseline("base.json"), tests.Baseline(6, 0, "c0ffee", "file"))
        for executed in (0, 2**63 - 1):
            (self.folder / "base.json").write_bytes(json.dumps(envelope_doc(executed=executed)).encode("ascii"))
            self.assertEqual(tests.read_baseline("base.json").executed, executed)

    def test_errors_of_the_section_do_not_matter_when_it_has_counts(self):
        data = {"executed": 3, "skipped": 2}
        cases = (("errors", ["no baseline at older.json"]), ("no errors key", KeyError), ("errors null", None))
        for case, errors in cases:
            with self.subTest(case):
                document = self.section(errors=errors, data=data)
                (self.folder / "base.json").write_bytes(json.dumps(document).encode("ascii"))
                self.assertEqual(tests.read_baseline("base.json"), tests.Baseline(3, 2, "c0ffee", "file"))

    def test_file_that_cannot_be_read(self):
        (self.folder / "folder.json").mkdir()
        (self.folder / "plain").write_bytes(b"")
        cases = {
            "missing.json": "no baseline at missing.json",
            "gone/base.json": "no baseline at gone/base.json",
            "plain/base.json": "no baseline at plain/base.json",
            "folder.json": "folder.json: not a file",
        }
        for value, message in cases.items():
            with self.subTest(value=value), self.assertRaises(ReportError) as caught:
                tests.read_baseline(value)
            self.assertEqual(str(caught.exception), message)
        denied = PermissionError(13, "Permission denied")
        with mock.patch("muster.tests.os.stat", side_effect=denied), self.assertRaises(ReportError) as caught:
            tests.read_baseline("base.json")
        self.assertEqual(str(caught.exception), "base.json: cannot read: Permission denied")

    def test_read_failure_after_a_good_stat(self):
        (self.folder / "base.json").write_bytes(json.dumps(envelope_doc()).encode("ascii"))
        denied = PermissionError(13, "Permission denied")
        with mock.patch.object(Path, "read_bytes", side_effect=denied), self.assertRaises(ReportError) as caught:
            tests.read_baseline("base.json")
        self.assertTrue(str(caught.exception).startswith("base.json: cannot read: "), caught.exception)

    def test_every_error_of_the_content(self):
        no_json = "base.json: not a JSON document"
        no_envelope = "base.json: not a muster envelope of schema 1"
        no_counts = "base.json: the tests section has no counts"
        loc = {"name": "loc", "errors": [], "data": {}}
        tests_section = envelope_doc()["sections"][0]
        cases = [
            ("not UTF-8", b'{"a": "' + bytes([0xFF]) + b'"}', no_json),
            ("not JSON", b"{", no_json),
            ("NaN", b'{"a": NaN}', no_json),
            ("an infinity", b'{"a": 1e400}', no_json),
            ("not an object", b"[]", no_envelope),
            ("no schema_version", self.changed(schema_version=KeyError), no_envelope),
            ("schema_version true", self.changed(schema_version=True), no_envelope),
            ("schema_version 1.0", self.changed(schema_version=1.0), no_envelope),
            ("schema_version 2", self.changed(schema_version=2), no_envelope),
            ("tool a string", self.changed(tool="muster"), no_envelope),
            ("tool of another name", self.changed(tool={"name": "other"}), no_envelope),
            ("sections an object", self.changed(sections={"tests": tests_section}), no_envelope),
            ("no section", self.changed(sections=[]), "base.json: no tests section"),
            ("only other sections", self.changed(sections=[loc, "tests"]), "base.json: no tests section"),
            ("two tests sections", self.changed(sections=[tests_section, loc, tests_section]),
             "base.json: 2 tests sections"),
            ("errors and null counts", self.section(errors=["build/test-results/TEST-a.xml: not a file"],
                                                    data=dict.fromkeys(("executed", "skipped", "failed", "suites"))),
             no_counts),
            ("data a list", self.section(data=[4, 1]), no_counts),
            ("no data", self.section(data=None), no_counts),
            ("executed null", self.section(data={"executed": None, "skipped": 1}), no_counts),
            ("skipped missing", self.section(data={"executed": 4}), no_counts),
            ("executed true", self.section(data={"executed": True, "skipped": 1}), no_counts),
            ("executed 4.0", self.section(data={"executed": 4.0, "skipped": 1}), no_counts),
            ("executed -1", self.section(data={"executed": -1, "skipped": 1}), no_counts),
            ("skipped above LONG_MAX", self.section(data={"executed": 4, "skipped": 2**63}), no_counts),
            ("commit a number", self.changed(commit=5), "base.json: the commit is not a string"),
            ("no commit", self.changed(commit=KeyError), "base.json: the commit is not a string"),
        ]  # fmt: skip
        for case, document, message in cases:
            with self.subTest(case):
                self.assertEqual(self.read(document), message)

    def test_document_nested_too_deeply(self):
        # Python 3.14 and later bound the nesting of the JSON reader by the C stack, so on some
        # systems a deep document is read and is then no envelope; either way it is an input error.
        deep = b"[" * 100_000 + b"]" * 100_000
        no_json = "base.json: not a JSON document"
        self.assertIn(self.read(deep), (no_json, "base.json: not a muster envelope of schema 1"))
        with mock.patch("muster.tests.strict_json", side_effect=RecursionError):
            self.assertEqual(self.read(b"[]"), no_json)


class SkipMarkerTest(TestsCase):
    """--base main: the lines added to the test set since the merge base."""

    def test_added_untracked_deleted_and_files_outside_the_test_set(self):
        self.write(ENGINE_TEST, "class EngineTest {\n    @Disabled\n    @Test\n    void runs() {}\n}\n")
        (self.repo / GONE_TEST).unlink()
        self.write(LEDGER_TEST, "class LedgerTest {\n    @Ignore\n    void old() {}\n    @DisabledOnOs(MAC)\n}\n")
        self.write(f"{TESTS}/gen/GeneratedTest.java", "@Disabled\n")  # generated
        self.write(ENGINE, "class Engine {\n    @Disabled\n}\n")  # only under source.roots
        self.write(f"{TESTS}/notes.txt", "@Disabled\n")  # no include glob takes it
        outcome = self.run_tests("--base", "main", "--strict")
        self.assertEqual((outcome.code, outcome.section["verdict"], outcome.section["violation"]), (0, "warn", False))
        expected = [
            {"path": ENGINE_TEST, "line": 2, "text": "    @Disabled"},
            {"path": LEDGER_TEST, "line": 2, "text": "    @Ignore"},
        ]
        self.assertEqual(outcome.data["skip_markers_added"], expected)
        self.assertEqual(outcome.flag_ids, [f"skip-marker:{ENGINE_TEST}:{sha1('    @Disabled')}#1",
                                            f"skip-marker:{LEDGER_TEST}:{sha1('    @Ignore')}#1"])  # fmt: skip
        details = [flag["detail"] for flag in outcome.env["flags"]]
        self.assertEqual(details, ["skip marker added at line 2: @Disabled", "skip marker added at line 2: @Ignore"])
        annotation = f"::warning title=Tests::2 skip marker(s) added: {ENGINE_TEST}:2, {LEDGER_TEST}:2"
        self.assertEqual(outcome.annotations, [annotation])
        verdict = f"tests: {TOTALS_TEXT}; no baseline: drop not evaluated; 2 skip marker(s) added"
        self.assertEqual(outcome.verdict, verdict)
        markers = f"### Skip markers added (2)\n\n- `{ENGINE_TEST}`:2 `@Disabled`\n- `{LEDGER_TEST}`:2 `@Ignore`\n"
        self.assertTrue(outcome.summary.endswith(markers + "\n"), outcome.summary)
        self.assertEqual(outcome.env["base"]["commit"], self.git("merge-base", "main", "HEAD"))

    def test_skip_patterns_of_the_profile(self):
        languages = (
            '\n[[language]]\nname = "specs"\nextensions = [".spec"]\nline_comment = "#"\n'
            "skip_patterns = ['@skip\\b']\n"
            '\n[[language]]\nname = "java"\n'
            "skip_patterns = ['@Skipped\\b']\n"
        )
        include = 'include = ["**/*.java", "**/*.spec"]\n'
        self.write("muster.toml", PROFILE.replace(INCLUDE_LINE, include) + languages)
        spec = f"{TESTS}/flow.spec"
        self.write(spec, "# a flow\n@skip slow\ncase one\n")
        self.write(LEDGER_TEST, "class LedgerTest {\n    @Skipped\n    @Disabled\n    void old() {}\n}\n")
        outcome = self.run_tests("--base", "main")
        self.assertEqual(outcome.code, 0, outcome.out + outcome.err)
        found = [(LEDGER_TEST, 2, "    @Skipped"), (LEDGER_TEST, 3, "    @Disabled"), (spec, 2, "@skip slow")]
        expected = [{"path": path, "line": line, "text": text} for path, line, text in found]
        self.assertEqual(outcome.data["skip_markers_added"], expected)
        self.assertEqual(outcome.flag_ids, [f"skip-marker:{path}:{sha1(text)}#1" for path, _, text in found])

    def test_two_identical_lines_get_two_ids(self):
        twice = "    @Disabled\n    void a() {}\n    @Disabled\n    void b() {}\n"
        self.write(ENGINE_TEST, "class EngineTest {\n" + twice + "}\n")
        outcome = self.run_tests("--base", "main")
        identity = f"skip-marker:{ENGINE_TEST}:{sha1('    @Disabled')}"
        self.assertEqual(outcome.flag_ids, [f"{identity}#1", f"{identity}#2"])
        self.assertEqual([item["line"] for item in outcome.data["skip_markers_added"]], [2, 4])

    def test_crlf_line(self):
        self.write(ENGINE_TEST, ENGINE_TEST_TEXT.replace("\n", "\r\n"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "crlf")
        self.git("branch", "-f", "main")
        crlf = ENGINE_TEST_TEXT.replace("\n", "\r\n")
        self.write(ENGINE_TEST, crlf.replace("    @Test", "    @Disabled\r\n    @Test"))
        self.write(LEDGER_TEST, "class LedgerTest {\r\n    @Ignore\r\n}\r\n")  # untracked
        outcome = self.run_tests("--base", "main")
        texts = [(item["path"], item["line"], item["text"]) for item in outcome.data["skip_markers_added"]]
        self.assertEqual(texts, [(ENGINE_TEST, 2, "    @Disabled"), (LEDGER_TEST, 2, "    @Ignore")])
        self.assertEqual(outcome.flag_ids[0], f"skip-marker:{ENGINE_TEST}:{sha1('    @Disabled')}#1")

    def test_no_merge_base(self):
        note = "no merge-base with no-such-ref: skip markers not evaluated"
        for options in ([], ["--strict"]):
            with self.subTest(options=options):
                outcome = self.run_tests("--base", "no-such-ref", *options)
                self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "warn"))
                self.assertEqual((outcome.section["violation"], outcome.section["errors"]), (False, []))
                self.assertEqual((outcome.data["skip_markers_added"], outcome.env["flags"]), (None, []))
                self.assertEqual(outcome.annotations, [f"::warning title=Tests::{note}"])
                self.assertEqual(outcome.verdict, f"tests: {TOTALS_TEXT}; no baseline: drop not evaluated; {note}")
                self.assertIn("No merge-base with `no-such-ref`: skip markers not evaluated.\n", outcome.summary)

    def test_git_failure_is_a_note(self):
        self.write(LEDGER_TEST, "@Ignore\n")
        failure = ReportError("git diff failed: a `quoted`\nsecond line")
        reason = "skip markers not evaluated: git diff failed: a `quoted`\nsecond line"
        for options in ([], ["--strict"]):
            with self.subTest(options=options):
                with mock.patch("muster.tests.diff_since", side_effect=failure):
                    outcome = self.run_tests("--base", "main", *options)
                self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "warn"))
                self.assertEqual((outcome.section["violation"], outcome.section["errors"]), (False, []))
                self.assertEqual((outcome.data["skip_markers_added"], outcome.env["flags"]), (None, []))
                self.assertEqual(outcome.annotations, [f"::warning title=Tests::{reason.replace(chr(10), '%0A')}"])
                self.assertEqual(outcome.verdict, f"tests: {TOTALS_TEXT}; no baseline: drop not evaluated; {reason}")
                summary = "Skip markers not evaluated: `git diff failed: a 'quoted' second line`\n"
                self.assertIn(summary, outcome.summary)

    def test_untracked_file_that_cannot_be_read_is_a_note(self):
        self.write(LEDGER_TEST, "@Ignore\n")
        read_bytes = Path.read_bytes

        def denied(path: Path) -> bytes:
            if path.name == "LedgerTest.java":
                raise PermissionError(13, "Permission denied")
            return read_bytes(path)

        with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=denied):
            outcome = self.run_tests("--base", "main")
        self.assertEqual((outcome.code, outcome.data["skip_markers_added"]), (0, None))
        self.assertIn(f"Skip markers not evaluated: `{LEDGER_TEST}: cannot read: Permission denied`\n", outcome.summary)
        self.assertEqual(outcome.section["errors"], [])

    def test_untracked_file_without_a_language_is_never_opened(self):
        self.write("muster.toml", PROFILE.replace(INCLUDE_LINE, 'include = ["**/*.java", "**/*.md"]\n'))
        self.write(LEDGER_TEST, "@Ignore\n")
        self.write(f"{TESTS}/README.md", "@Disabled\n")
        read_bytes, lstat = Path.read_bytes, os.lstat

        def denied(call):
            def stand_in(path, *args, **kwargs):
                if os.fspath(path).endswith("README.md"):
                    raise PermissionError(13, "Permission denied")
                return call(path, *args, **kwargs)

            return stand_in

        with (
            mock.patch.object(Path, "read_bytes", autospec=True, side_effect=denied(read_bytes)),
            mock.patch("muster.tests.os.lstat", side_effect=denied(lstat)),
        ):
            outcome = self.run_tests("--base", "main")
        self.assertEqual((outcome.code, outcome.section["errors"]), (0, []), outcome.err)
        self.assertEqual(outcome.data["skip_markers_added"], [{"path": LEDGER_TEST, "line": 1, "text": "@Ignore"}])
        self.assertNotIn("Skip markers not evaluated", outcome.summary)
        self.assertNotIn("README.md", outcome.summary)

    def test_tracked_file_without_skip_patterns_is_not_scanned(self):
        scenarios = '\n[[language]]\nname = "scenarios"\nextensions = [".feature"]\nline_comment = "#"\n'
        cases = (
            # (case, include globs, languages of the profile, the tracked file of the test set)
            ("no language", '"**/*.java", "**/*.md"', "", f"{TESTS}/README.md"),
            ("a language without skip patterns", '"**/*.java", "**/*.feature"', scenarios, f"{TESTS}/flow.feature"),
        )
        for case, include, languages, other in cases:
            with self.subTest(case):
                self.write("muster.toml", PROFILE.replace(INCLUDE_LINE, f"include = [{include}]\n") + languages)
                self.write(other, "first line\n")
                self.write(ENGINE_TEST, ENGINE_TEST_TEXT)
                self.git("add", "-A")
                self.git("commit", "-q", "-m", case)
                self.git("branch", "-f", "main")
                self.write(other, "first line\n    @Disabled\n")
                self.write(ENGINE_TEST, ENGINE_TEST_TEXT.replace("    @Test", "    @Disabled\n    @Test"))
                with mock.patch("muster.tests.language_of", wraps=tests.language_of) as spy:
                    outcome = self.run_tests("--base", "main")
                self.assertIn(other, [call.args[0] for call in spy.call_args_list])  # in the test set, its lines added
                self.assertEqual((outcome.code, outcome.section["errors"]), (0, []), outcome.out + outcome.err)
                expected = [{"path": ENGINE_TEST, "line": 2, "text": "    @Disabled"}]
                self.assertEqual(outcome.data["skip_markers_added"], expected)
                self.assertEqual(outcome.flag_ids, [f"skip-marker:{ENGINE_TEST}:{sha1('    @Disabled')}#1"])

    def test_test_folder_under_the_source_roots_is_scanned(self):
        self.write("muster.toml", PROFILE.replace('roots = ["src/main/java"]\n', 'roots = ["src"]\n'))
        self.write(ENGINE_TEST, "class EngineTest {\n    @Disabled\n}\n")
        outcome = self.run_tests("--base", "main")
        self.assertEqual(outcome.code, 0, outcome.out + outcome.err)
        expected = [{"path": ENGINE_TEST, "line": 2, "text": "    @Disabled"}]
        self.assertEqual(outcome.data["skip_markers_added"], expected)

    def test_no_test_folders_runs_no_git_without_a_pathspec(self):
        self.write("muster.toml", PROFILE.replace(TESTS_LINE, "tests = []\n"))
        self.write(ENGINE, "class Engine {\n    @Disabled\n}\n")
        with mock.patch("muster.gitio.subprocess.run", wraps=subprocess.run) as spy:
            outcome = self.run_tests("--base", "main")
        commands = [call.args[0] for call in spy.call_args_list]
        self.assertFalse([command for command in commands if "diff" in command or "ls-files" in command], commands)
        self.assertEqual((outcome.data["skip_markers_added"], outcome.env["flags"]), ([], []))
        self.assertTrue(outcome.verdict.endswith("; 0 skip marker(s) added"), outcome.verdict)
        self.assertNotIn("### Skip markers added", outcome.summary)

    def link(self, target: Path, path: Path, folder: bool = False) -> None:
        """A link at `path` to `target`: a junction for a folder on Windows, else a symbolic link."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if folder and os.name == "nt":
            __import__("_winapi").CreateJunction(str(target), str(path))  # a junction needs no privilege
            return
        try:
            os.symlink(target, path, target_is_directory=folder)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")

    def test_untracked_link_is_skipped_with_a_note(self):
        self.write(LEDGER_TEST, "@Ignore\n")
        self.link(Path("LedgerTest.java"), self.repo / TESTS / "AliasTest.java")
        outcome = self.run_tests("--base", "main")
        self.assertEqual([item["path"] for item in outcome.data["skip_markers_added"]], [LEDGER_TEST])
        note = "Untracked files not scanned for skip markers (not a regular file inside the repository):\n\n"
        self.assertIn(f"{note}- `{TESTS}/AliasTest.java`\n", outcome.summary)

    def test_untracked_link_without_a_language_is_not_noted(self):
        self.write("muster.toml", PROFILE.replace(INCLUDE_LINE, 'include = ["**/*.java", "**/*.md"]\n'))
        self.write(LEDGER_TEST, "@Ignore\n")
        self.link(Path("LedgerTest.java"), self.repo / TESTS / "alias.md")
        outcome = self.run_tests("--base", "main")
        self.assertEqual([item["path"] for item in outcome.data["skip_markers_added"]], [LEDGER_TEST])
        self.assertNotIn("Untracked files not scanned", outcome.summary)
        self.assertNotIn("alias.md", outcome.summary)

    def test_file_outside_the_root_is_skipped_with_a_note(self):
        outside = self.root / "outside"
        (outside / "org").mkdir(parents=True)
        (outside / "org" / "EscapedTest.java").write_bytes(b"@Disabled\n")
        self.link(outside, self.repo / "linked", folder=True)
        self.write("muster.toml", PROFILE.replace(TESTS_LINE, 'tests = ["src/test/java", "linked"]\n'))
        escaped = "linked/org/EscapedTest.java"
        real = tests.untracked_under  # git lists no file beyond a link; the walk of a linked folder does
        with mock.patch("muster.tests.untracked_under", side_effect=lambda root, folders: sorted(
                {*real(root, folders), escaped})):  # fmt: skip
            outcome = self.run_tests("--base", "main")
        self.assertEqual((outcome.code, outcome.data["skip_markers_added"]), (0, []), outcome.err)
        self.assertIn(f"- `{escaped}`\n", outcome.summary)

    def test_markdown_and_detail_of_an_odd_line(self):
        text = "    @Disabled(`x`)\rnext" + chr(0x2028) + "tail " + "y" * 250
        self.write(LEDGER_TEST, text + "\n")
        outcome = self.run_tests("--base", "main")
        self.assertEqual(outcome.data["skip_markers_added"], [{"path": LEDGER_TEST, "line": 1, "text": text}])
        shown = ("@Disabled(`x`) next tail " + "y" * 250)[:200] + "..."
        self.assertEqual(outcome.env["flags"][0]["detail"], f"skip marker added at line 1: {shown}")
        self.assertIn(f"- `{LEDGER_TEST}`:1 `{shown.replace('`', chr(39))}`\n", outcome.summary)
        self.assertEqual(outcome.flag_ids, [f"skip-marker:{LEDGER_TEST}:{sha1(text)}#1"])

    def test_caps_of_the_annotation_and_the_markdown(self):
        for count, listed, more in ((11, 10, "(+1 more)"), (101, 10, "(+91 more)")):
            with self.subTest(count=count):
                self.write(LEDGER_TEST, "@Disabled\n" * count)
                outcome = self.run_tests("--base", "main")
                names = ", ".join(f"{LEDGER_TEST}:{nr}" for nr in range(1, listed + 1))
                self.assertEqual(outcome.annotations,
                                 [f"::warning title=Tests::{count} skip marker(s) added: {names} {more}"])  # fmt: skip
                items = [line for line in outcome.summary.splitlines() if line.startswith(f"- `{LEDGER_TEST}`")]
                self.assertEqual(len(items), min(count, tests.MARKERS_SHOWN))
                self.assertEqual(len(outcome.env["flags"]), count)
                self.assertEqual("(+1 more)" in outcome.summary.splitlines(), count > tests.MARKERS_SHOWN)


class CombinedOptionsTest(TestsCase):
    """--base main and --baseline in one run: the flags of the counts come before the markers."""

    def marker_ids(self, *paths_and_texts: tuple[str, str]) -> list[str]:
        return [f"skip-marker:{path}:{sha1(text)}#1" for path, text in paths_and_texts]

    def test_baseline_and_base(self):
        self.write(ENGINE_TEST, "class EngineTest {\n    @Disabled\n    @Test\n    void runs() {}\n}\n")
        self.write(LEDGER_TEST, "@Ignore\n")  # untracked
        markers = self.marker_ids((ENGINE_TEST, "    @Disabled"), (LEDGER_TEST, "@Ignore"))
        rows = [
            # (baseline executed, flag ids of the counts, verdict part of the counts)
            (6, ["test-count-drop::6->4#1", "skipped-rise::0->1#1"], "executed -2 against the baseline, skipped +1"),
            (3, ["skipped-rise::0->1#1"], "no drop against the baseline, skipped +1"),
        ]  # fmt: skip
        for executed, ids, part in rows:
            with self.subTest(executed=executed):
                self.baseline(envelope_doc(executed=executed))
                outcome = self.run_tests("--base", "main", "--baseline", "base.json", "--strict")
                self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "warn"), outcome.err)
                self.assertEqual(outcome.flag_ids, ids + markers)
                self.assertEqual(outcome.verdict, f"tests: {TOTALS_TEXT}; {part}; 2 skip marker(s) added")

    def test_baseline_and_base_without_usable_results(self):
        self.write(LEDGER_TEST, "@Ignore\n")
        markers = self.marker_ids((LEDGER_TEST, "@Ignore"))
        self.no_results()
        self.baseline(envelope_doc(executed=6))
        outcome = self.run_tests("--base", "main", "--baseline", "base.json")
        self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "not-evaluated"), outcome.err)
        self.assertEqual(outcome.flag_ids, ["test-count-drop::6->0#1"] + markers)
        verdict = f"{NOT_EVALUATED}; executed -6 against the baseline; 1 skip marker(s) added"
        self.assertEqual(outcome.verdict, verdict)
        # a JUnit file that cannot be read and a missing baseline file: both errors, in that order
        self.broken_results()
        outcome = self.run_tests("--base", "main", "--baseline", "missing.json")
        self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "error"), outcome.err)
        junit_error, baseline_error = outcome.section["errors"]
        self.assertTrue(junit_error.startswith(f"{LEDGER_XML}: not well-formed XML: "), junit_error)
        self.assertEqual(baseline_error, "no baseline at missing.json")
        self.assertEqual(outcome.verdict, f"tests: ERROR ({junit_error})")
        self.assertEqual(outcome.flag_ids, markers)


class SubfolderSkipMarkerTest(TestsCase):
    """The profile in a subfolder of the git work tree: git's paths are taken relative to it."""

    SUBFOLDER = "service"

    def test_added_and_untracked_markers(self):
        self.write(ENGINE_TEST, "class EngineTest {\n    @Disabled\n}\n")
        self.write(LEDGER_TEST, "@Ignore\n")
        self.write(f"../{ENGINE_TEST}", "@Disabled\n")  # outside the profile root
        outcome = self.run_tests("--base", "main")
        found = [(item["path"], item["line"]) for item in outcome.data["skip_markers_added"]]
        self.assertEqual(found, [(ENGINE_TEST, 2), (LEDGER_TEST, 1)])


class ProfileTest(TestsCase):
    def assert_config_error(self, message: str, *options: str) -> None:
        outcome = self.run_tests(*options)
        self.assertEqual((outcome.code, outcome.env["error"]), (2, {"kind": "config", "message": message}))

    def test_required_keys(self):
        self.write("muster.toml", PROFILE.split("[tests]")[0])
        self.assert_config_error("muster.toml: missing key tests.results")
        self.write("muster.toml", PROFILE.replace(TESTS_LINE, ""))
        self.assertEqual(self.run_tests().code, 0)
        self.assert_config_error("muster.toml: missing key source.tests", "--base", "main")
        self.write("muster.toml", PROFILE.replace(INCLUDE_LINE, ""))
        self.assert_config_error("muster.toml: missing key source.include", "--base", "main")

    def test_missing_source_folder(self):
        self.write("muster.toml", PROFILE.replace(TESTS_LINE, 'tests = ["src/test/kotlin"]\n'))
        missing = "muster.toml: source.tests[0]: folder src/test/kotlin does not exist"
        self.assert_config_error(missing, "--base", "main")
        outcome = self.run_tests()
        self.assertEqual((outcome.code, outcome.section["verdict"]), (0, "pass"))

    def test_no_source_table_without_a_base(self):
        self.write("muster.toml", "schema = 1\n\n[tests]\nresults = " + json.dumps(GLOB) + "\n")
        outcome = self.run_tests()
        self.assertEqual((outcome.code, outcome.totals), (0, TOTALS))

    def test_default_summary_in_the_output_folder(self):
        self.write("muster.toml", PROFILE + '\n[output]\ndir = "build/muster"\n')
        code, out, _ = self.main("tests")
        self.assertEqual((code, out), (0, f"tests: {TOTALS_TEXT}; no baseline: drop not evaluated\n"))
        text = (self.repo / "build/muster/tests.md").read_bytes().decode("utf-8")
        self.assertTrue(text.startswith(f"## Tests\n\n{TOTALS_TEXT}.\n"), text)

    def test_run_resolves_the_files_itself_without_the_command_line(self):
        cfg = Config(self.repo, self.repo / "muster.toml", {"tests": {"results": GLOB}})
        rep = Report("tests")
        tests.run(argparse.Namespace(), cfg, rep)
        self.assertEqual({key: rep.data[key] for key in TOTALS}, TOTALS)


if __name__ == "__main__":
    unittest.main()
