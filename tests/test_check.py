"""Tests of the check command, end to end through cli.main on a synthetic git repository: the
selection of the sections, the one check of the policy, the isolation of a section that fails on
its own, the exit code and the error of the envelope, each section against its own command, the
final line and the room the summary keeps for it, and a check envelope as the baseline of the tests.

Every run happens in temporary folders, with git's global and system configuration switched off.
The repository is on branch `feature`, cut from `main` with nothing committed since. Each test
starts after a "test run": the snapshot from `policy --snapshot`, then the JaCoCo, JUnit and PIT
reports, timed from the snapshot. The exemption ends ten days after the day the test runs, so that
no fixture expires.
"""

import argparse
import contextlib
import errno
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from muster import check, cli, policy, report
from muster.config import SECTIONS
from muster.report import FINAL_LINE_RESERVE, FatalError, Report

IDENTITY = (
    "-c", "user.name=Test",
    "-c", "user.email=test@users.noreply.github.com",
    "-c", "commit.gpgsign=false",
)  # fmt: skip
SRC = Path(__file__).resolve().parents[1] / "src"
APP = "src/main/java/org/example/app"
TESTS = "src/test/java/org/example/app"
ENGINE = f"{APP}/billing/Engine.java"  # zone 1, the mutation target
TOKEN = f"{APP}/auth/Token.java"  # zone 2, exempt
PARSER = f"{APP}/codec/Parser.java"  # standard
SNAPSHOT = "build/muster/snapshot.json"
JACOCO = "build/jacoco/report.xml"
PIT = "build/mutation/mutations.xml"
RESULTS = "build/test-results"
SUITES = ("org.example.app.billing.EngineTest", "org.example.app.codec.ParserTest")
ALL = '["policy", "coverage", "duration", "loc", "tests", "mutation"]'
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
exemptions = "policy/exemptions.txt"

[policy]
snapshot = "{SNAPSHOT}"

[coverage]
report = "{JACOCO}"

[tests]
results = "{RESULTS}/TEST-*.xml"

[duration]
source = "junit-span"

[mutation]
report = "{PIT}"
targets = "policy/targets.txt"
own_test = "{{stem}}Test{{ext}}"

[check]
sections = {ALL}

[output]
dir = "build/muster"
"""
CRITICAL = "# Zone 1: money.\nbilling/**\n# Zone 2: access.\nauth/**\n"
INVALID = "policy: the policy is invalid: 1 violation"
FAILED_LINE = "muster check: error: {}\n\nmuster: FAILED\n"
NOTICE = "_Report truncated"


def stamp(epoch_ms: int) -> str:
    """A JUnit timestamp in UTC without a zone, to the millisecond."""
    moment = datetime.fromtimestamp(epoch_ms // 1000, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{epoch_ms % 1000:03d}"


def junit_xml(suite: str, start_ms: int, passed: int = 1, skipped: int = 0) -> str:
    cases = [f'<testcase name="passes{nr}" classname="{suite}" time="0.5"/>' for nr in range(passed)]
    cases += [f'<testcase name="skips{nr}" classname="{suite}"><skipped/></testcase>' for nr in range(skipped)]
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n<testsuite name="{suite}" tests="{passed + skipped}" failures="0"'
        f' errors="0" skipped="{skipped}" timestamp="{stamp(start_ms)}" hostname="localhost" time="2.0">'
        f"{''.join(cases)}</testsuite>\n"
    )


def jacoco_xml(start_ms: int, dump_ms: int) -> str:
    """A JaCoCo report with one covered line in each of the three source files."""
    files = (("billing", "Engine.java"), ("auth", "Token.java"), ("codec", "Parser.java"))
    body = "".join(
        f'<package name="org/example/app/{folder}"><sourcefile name="{name}">'
        '<line nr="1" mi="0" ci="3" mb="0" cb="0"/><counter type="LINE" missed="0" covered="1"/>'
        "</sourcefile></package>"
        for folder, name in files
    )
    session = f'<sessioninfo id="localhost-c0de" start="{start_ms}" dump="{dump_ms}"/>'
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<report name="app">{session}{body}</report>\n'


MUTATION_REPORT = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<mutations partial="true">\n'
    "<mutation detected='true' status='KILLED' numberOfTestsRun='1'><sourceFile>Engine.java</sourceFile>"
    "<mutatedClass>org.example.app.billing.Engine</mutatedClass><mutatedMethod>apply</mutatedMethod>"
    "<methodDescription>(I)I</methodDescription><lineNumber>1</lineNumber>"
    "<mutator>org.pitest.mutationtest.engine.gregor.mutators.MathMutator</mutator>"
    "<indexes><index>5</index></indexes><blocks><block>0</block></blocks><killingTest/>"
    "<description>replaced addition with subtraction</description></mutation>\n</mutations>\n"
)


@dataclass
class Run:
    code: int
    out: str
    err: str
    env: dict | None
    summary: str

    @property
    def names(self) -> list[str]:
        return [item["name"] for item in self.env["sections"]]

    def section(self, name: str) -> dict:
        return next(item for item in self.env["sections"] if item["name"] == name)

    @property
    def verdicts(self) -> dict[str, str]:
        return {item["name"]: item["verdict"] for item in self.env["sections"]}

    @property
    def last_line(self) -> str:
        return self.out.splitlines()[-1]


def stand_in(outcome: str):
    """The `run` of a section that ends as `outcome` says: pass, violation, input (an input error),
    fatal (a FatalError) or bug (an exception)."""

    def run(args, cfg, rep):
        rep.verdict = f"{rep.name}: {outcome}"
        rep.md = [f"## {rep.name}", "", outcome]
        if outcome == "violation":
            rep.violated("Gate", f"{rep.name} below the gate")
        elif outcome == "input":
            rep.errored("Input", f"{rep.name} input missing")
        elif outcome == "fatal":
            raise FatalError(f"{rep.name} cannot run")
        elif outcome == "bug":
            raise RuntimeError(f"{rep.name} broke")

    return cli.Analysis(run, "stand-in section")


def passing_but(change):
    """The `run` of a section that passes, then has `change` applied to its Report."""

    def run(args, cfg, rep):
        rep.verdict = f"{rep.name}: PASS"
        rep.md = [f"## {rep.name}", "", "pass"]
        change(rep)

    return cli.Analysis(run, "stand-in section")


class ClosedPipe(io.StringIO):
    """A stream whose reader is gone: every write fails."""

    def write(self, text):
        raise BrokenPipeError(errno.EPIPE, "Broken pipe")


class FullDevice(io.StringIO):
    """A stdout that takes every write and fails to flush it."""

    def flush(self):
        raise OSError(errno.ENOSPC, "No space left on device")


class FinalLineRefused(io.StringIO):
    """A stdout that takes every write but that of the final line."""

    def write(self, text):
        if text.startswith("muster: "):
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")
        return super().write(text)


class LastFlushRefused(io.StringIO):
    """A stdout that fails to flush only once the final line is in it."""

    def flush(self):
        if self.getvalue().endswith("muster: PASSED\n"):
            raise OSError(errno.ENOSPC, "No space left on device")


class ClosedStream(io.TextIOWrapper):
    """A real text stream that is closed, or detached from its buffer, already."""

    def __init__(self, end="close"):
        super().__init__(io.BytesIO())
        getattr(self, end)()

    def getvalue(self):
        return ""


class Unprintable(Exception):
    def __str__(self):
        raise ValueError("no text")


def replaced(name: str, stream: io.StringIO | None):
    """Runs of cli.main inside this context have `stream` as sys.stdout or sys.stderr."""
    return mock.patch.object(cli, "_reconfigure_utf8", lambda: setattr(sys, name, stream))


class CheckCase(unittest.TestCase):
    """A git repository whose profile lists every section, on branch `feature` with nothing
    committed since `main`, after a test run; a separate working directory."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        for key in [key for key in os.environ if key.startswith("GIT_") or key == "GITHUB_STEP_SUMMARY"]:
            del os.environ[key]
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)
        self.repo = self.root / "repo"
        self.work = self.root / "work"
        self.work.mkdir()
        self.enterContext(contextlib.chdir(self.work))
        self.json_out = self.work / "out.json"
        self.summary = self.work / "summary.md"
        self.default = self.repo / "build" / "muster" / "check.md"
        until = (policy.utc_today() + timedelta(days=10)).isoformat()
        self.write(".gitignore", "build/\n")
        self.write("muster.toml", PROFILE)
        self.write("policy/critical.txt", CRITICAL)
        self.write("policy/standard.txt", "codec/*\n")
        self.write("policy/exemptions.txt", f"auth/Token.java | rename only | {until}\n")
        self.write("policy/targets.txt", "billing/Engine.java\n")
        for path in (ENGINE, TOKEN, PARSER):
            self.write(path, f"class {Path(path).stem} {{\n    int field;\n}}\n")
        for name in ("billing/EngineTest.java", "codec/ParserTest.java"):
            self.write(f"{TESTS}/{name}", f"class {Path(name).stem} {{}}\n")
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")
        self.git("checkout", "-q", "-b", "feature")
        self.measure()

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", *IDENTITY, *args], cwd=self.repo, check=True, capture_output=True)
        return proc.stdout.decode("utf-8").strip()

    def write(self, path: str, content) -> Path:
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return file

    def edit(self, path: str, old: str, new: str) -> None:
        text = (self.repo / path).read_bytes().decode("utf-8")
        self.assertIn(old, text)
        self.write(path, text.replace(old, new, 1))

    def sections(self, value: str) -> None:
        """Set check.sections of the profile to the TOML `value`."""
        self.edit("muster.toml", f"sections = {ALL}", f"sections = {value}")

    def measure(self) -> None:
        """`policy --snapshot`, then the reports of a test run that starts right after it."""
        code, out, err = self.main("policy", "--snapshot")
        self.assertEqual(code, 0, out + err)
        created = json.loads((self.repo / SNAPSHOT).read_bytes())["created_epoch_ms"]
        self.write(JACOCO, jacoco_xml(created + 100, created + 60_000))
        self.write(f"{RESULTS}/TEST-{SUITES[0]}.xml", junit_xml(SUITES[0], created + 1000, passed=2, skipped=1))
        self.write(f"{RESULTS}/TEST-{SUITES[1]}.xml", junit_xml(SUITES[1], created + 2000))
        self.write(PIT, MUTATION_REPORT)

    def main(self, *argv: str, stdout=None, stderr=None) -> tuple[int, str, str]:
        out, err = stdout or io.StringIO(), stderr or io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--repo", str(self.repo), *argv])
        return code, out.getvalue(), err.getvalue()

    def command(self, *argv: str, summary: bool = True, **streams) -> Run:
        """Run argv with --json-out and, with `summary`, --summary-file, both removed first."""
        self.json_out.unlink(missing_ok=True)
        self.summary.unlink(missing_ok=True)
        files = ["--json-out", str(self.json_out)] + (["--summary-file", str(self.summary)] if summary else [])
        code, out, err = self.main(*argv[:1], *files, *argv[1:], **streams)
        env = json.loads(self.json_out.read_bytes().decode("ascii")) if self.json_out.exists() else None
        text = self.summary.read_bytes().decode("utf-8") if self.summary.exists() else ""
        return Run(code, out, err, env, text)

    def check(self, *options: str, summary: bool = True, **streams) -> Run:
        return self.command("check", *options, summary=summary, **streams)

    def assert_usage(self, run: Run, kind: str, message: str | None = None) -> None:
        """Exit 2 before any section, with an error of `kind` (and `message`)."""
        self.assertEqual((run.code, run.env["error"]["kind"], run.env["sections"]), (2, kind, []), run.err)
        if message is not None:
            self.assertEqual(run.env["error"]["message"], message)


class SelectionTest(CheckCase):
    def test_skip_and_only(self):
        cases = (
            ((), list(SECTIONS)),
            (("--only", "tests,loc"), ["loc", "tests"]),
            (("--only", "policy"), ["policy"]),
            (("--skip", "coverage, mutation"), ["policy", "duration", "loc", "tests"]),
        )
        for options, names in cases:
            with self.subTest(options=options):
                run = self.check(*options)
                self.assertEqual((run.code, run.names), (0, names), run.out + run.err)

    def test_rules_of_the_selection(self):
        self.sections('["loc", "tests"]')
        cases = (
            (("--only", "loc,coverage"), "--only: coverage is not in check.sections"),
            (("--skip", "tests,loc"), "no section left to run"),
            (("--skip", "tests", "--baseline", "5"), "--baseline needs the tests section"),
            (("--only", "loc", "--baseline", "base.json"), "--baseline needs the tests section"),
        )
        for options, message in cases:
            with self.subTest(options=options):
                self.assert_usage(self.check(*options), "usage", message)

    def test_skip_of_a_section_that_is_not_listed_has_no_effect(self):
        self.sections('["loc", "tests"]')
        run = self.check("--skip", "coverage,mutation")
        self.assertEqual((run.code, run.names), (0, ["loc", "tests"]))

    def test_sections_run_in_the_canonical_order(self):
        self.sections('["tests", "loc", "policy"]')
        self.assertEqual(self.check().names, ["policy", "loc", "tests"])

    def test_unknown_name(self):
        expected = "unknown section 'bogus' (choose from policy, coverage, duration, loc, tests, mutation)"
        for options in (("--skip", "bogus"), ("--only", "loc,bogus")):
            with self.subTest(options=options):
                run = self.check(*options)
                self.assert_usage(run, "usage")
                self.assertIn(expected, run.env["error"]["message"])
        with self.assertRaises(argparse.ArgumentTypeError) as caught:
            check.section_names("policy,Policy")
        self.assertIn("unknown section 'Policy'", str(caught.exception))

    def test_skip_and_only_together(self):
        self.assert_usage(self.check("--skip", "loc", "--only", "tests"), "usage")

    def test_missing_key(self):
        self.edit("muster.toml", f"[check]\nsections = {ALL}\n", "")
        self.assert_usage(self.check(), "config", "muster.toml: missing key check.sections")

    def test_name_twice(self):
        self.sections('["loc", "tests", "loc"]')
        self.assert_usage(self.check(), "config")


class ValidationTest(CheckCase):
    def test_invalid_policy_is_the_policy_section_whatever_runs(self):
        self.write("policy/critical.txt", CRITICAL + "gone/**\n")
        alone = self.command("policy")
        self.assertEqual((alone.code, alone.env["error"]["message"]), (2, "the policy is invalid: 1 violation"))
        for options in ((), ("--skip", "policy"), ("--only", "loc")):
            with self.subTest(options=options):
                run = self.check(*options)
                self.assertEqual((run.code, run.names), (2, ["policy"]), run.err)
                self.assertEqual(run.env["error"], {"kind": "policy", "message": INVALID})
                self.assertEqual(run.section("policy"), alone.section("policy"))
                self.assertEqual(run.section("policy")["verdict_text"], "policy: INVALID (1 violation)")
                self.assertTrue(run.summary.startswith("## Policy\n\n**INVALID**: 1 violation.\n"), run.summary)
                self.assertTrue(run.summary.endswith(FAILED_LINE.format(INVALID)), run.summary)
        self.sections('["loc", "tests"]')
        self.assertEqual(self.check().names, ["policy"])

    def test_invalid_policy_with_a_summary_that_cannot_be_written(self):
        self.write("policy/critical.txt", CRITICAL + "gone/**\n")
        taken = self.work / "taken"
        taken.mkdir()
        for command, message in (("check", INVALID), ("policy", "the policy is invalid: 1 violation")):
            with self.subTest(command=command):
                code, _, err = self.main(command, "--json-out", str(self.json_out), "--summary-file", str(taken))
                env = json.loads(self.json_out.read_bytes().decode("ascii"))
                self.assertEqual((code, env["error"]), (2, {"kind": "policy", "message": message}))
                self.assertEqual(err.count("cannot write the summary"), 1, err)

    def test_invalid_policy_with_a_summary_that_fails_once(self):
        self.write("policy/critical.txt", CRITICAL + "gone/**\n")
        alone = "the policy is invalid: 1 violation"
        rows = (("policy", alone, f"muster policy: error: {alone}\n\n"), ("check", INVALID, ""))
        for command, message, summary in rows:
            writes = itertools.chain([PermissionError(errno.EACCES, "denied")], itertools.repeat(mock.DEFAULT))
            patch = mock.patch.object(cli, "write_markdown", wraps=report.write_markdown, side_effect=writes)
            with self.subTest(command=command), patch:
                run = self.command(command)
                self.assertEqual((run.code, run.env["error"]), (2, {"kind": "policy", "message": message}))
                self.assertEqual(run.summary, summary)

    def test_missing_key_exits_two_without_a_section(self):
        self.edit("muster.toml", f'base = "{APP}"\n', "")
        self.assert_usage(self.check("--skip", "policy"), "config", "muster.toml: missing key zones.base")

    def test_profile_without_zones(self):
        self.edit("muster.toml", f'[zones]\nbase = "{APP}"\n', "[zones]\n")
        for key in ("critical", "standard", "exemptions"):
            self.edit("muster.toml", f'{key} = "policy/{key}.txt"\n', "")
        self.edit("muster.toml", "[zones]\n", "")
        self.sections('["loc", "tests"]')
        self.assert_usage(self.check(), "config", "muster.toml: missing key zones.base")
        for name in ("loc", "tests"):
            with self.subTest(command=name):
                self.assertEqual(self.command(name).code, 0)

    def test_policy_is_checked_once(self):
        with mock.patch("muster.policy.check_policy", wraps=policy.check_policy) as spy:
            run = self.check("--skip", "policy")
        self.assertEqual((run.code, spy.call_count), (0, 1), run.out + run.err)
        self.assertEqual(run.names, ["coverage", "duration", "loc", "tests", "mutation"])
        self.assertEqual((run.section("coverage")["verdict"], run.section("mutation")["verdict"]), ("pass", "pass"))

    def test_every_section_judges_by_the_first_day(self):
        first = policy.utc_today()
        self.write("policy/exemptions.txt", f"auth/Token.java | rename only | {first.isoformat()}\n")
        with mock.patch("muster.policy.utc_today", return_value=first):
            self.measure()
        days = []

        def clock():  # the next day from the second call on: the exemption would have expired
            days.append(first if not days else first + timedelta(days=1))
            return days[-1]

        with mock.patch("muster.policy.utc_today", side_effect=clock):
            run = self.check()
        self.assertEqual((run.code, len(days)), (0, 1), run.out + run.err)
        exemption = [{"path": TOKEN, "until": first.isoformat()}]
        self.assertEqual(run.section("policy")["data"]["exemptions"], exemption)
        self.assertEqual(run.section("coverage")["data"]["exemptions"]["expiring"], [TOKEN])
        self.assertEqual(run.section("mutation")["verdict"], "pass")


class PolicyChangesTest(CheckCase):
    def test_policy_dropped_from_the_list_runs_from_the_profile_at_the_merge_base(self):
        self.sections('["loc", "tests"]')
        self.git("commit", "-q", "-a", "-m", "second")
        run = self.check("--base", "main")
        self.assertEqual((run.code, run.names), (0, ["policy", "loc", "tests"]), run.out + run.err)
        self.assertEqual(run.env["command"], "check")
        self.assertEqual(run.env["base"], {"ref": "main", "commit": self.git("merge-base", "main", "HEAD")})
        removed = [flag["id"] for flag in run.env["flags"] if flag["kind"] == "section-removed"]
        names = ("policy", "coverage", "duration", "mutation")
        self.assertEqual(sorted(removed), sorted(f"section-removed:muster.toml:{name}#1" for name in names))
        self.assertEqual({flag["section"] for flag in run.env["flags"]}, {"policy"})
        for options in (("--skip", "policy"), ("--only", "loc")):
            with self.subTest(options=options):
                run = self.check("--base", "main", *options)
                self.assertNotIn("policy", run.names)
                self.assertEqual(run.env["flags"], [])
        run = self.check("--base", "main", "--only", "policy")
        self.assertEqual((run.code, run.names), (0, ["policy"]), run.out + run.err)

    def test_profile_at_the_merge_base_that_fails_the_schema_adds_no_section(self):
        self.sections('"policy"')
        self.git("commit", "-q", "-a", "-m", "second")
        self.git("branch", "-f", "main", "HEAD")
        self.edit("muster.toml", 'sections = "policy"', 'sections = ["loc", "tests"]')
        run = self.check("--base", "main")
        self.assertEqual((run.code, run.names), (0, ["loc", "tests"]), run.out + run.err)
        self.assertIsNotNone(run.env["base"]["commit"])

    def test_without_a_merge_base_only_the_current_list_counts(self):
        self.sections('["loc", "tests"]')
        run = self.check("--base", "no-such-ref")
        self.assertEqual((run.code, run.names), (0, ["loc", "tests"]))

    def test_version_skew_shows_only_with_the_policy_section(self):
        self.edit("muster.toml", "schema = 1\n", 'schema = 1\n\n[tool]\nversion = "1.2.0"\n')
        rows = (((), ["tool-version-skew"], "warn"), (("--skip", "policy"), [], "pass"))
        for options, kinds, verdict in rows:
            with self.subTest(options=options), mock.patch("muster.policy.__version__", "1.3.0"):
                run = self.check(*options)
                found = (run.code, [flag["kind"] for flag in run.env["flags"]], run.env["verdict"])
                self.assertEqual(found, (0, kinds, verdict), run.out + run.err)
                self.assertEqual("title=muster version::" in run.out, bool(kinds))


class IsolationTest(CheckCase):
    def test_input_error_of_one_section(self):
        (self.repo / PIT).unlink()
        run = self.check()
        self.assertEqual((run.code, run.env["error"]), (0, None), run.err)
        self.assertEqual(run.section("mutation")["errors"], [f"no PIT report at {PIT}"])
        verdicts = {name: "pass" for name in SECTIONS} | {"mutation": "error"}
        self.assertEqual(run.verdicts, verdicts)
        self.assertEqual(self.check("--fail-on-error").code, 1)

    def test_fatal_error_of_one_section(self):
        rows = (("coverage", JACOCO, "Coverage"), ("mutation", PIT, "Mutation testing"))
        for name, path, title in rows:
            with self.subTest(section=name):
                self.git("checkout", "-q", "--", "muster.toml")
                self.edit("muster.toml", f'report = "{path}"\n', "")
                run = self.check()
                key = f"{name}.report"
                message = f"muster.toml: missing key {key}"
                self.assertEqual(run.code, 2, run.out + run.err)
                self.assertEqual(run.env["error"], {"kind": "config", "message": f"{name}: {message}"})
                self.assertEqual(run.verdicts, {other: "pass" for other in SECTIONS} | {name: "error"})
                failed = run.section(name)
                state = (failed["data"], failed["errors"], failed["violation"], failed["verdict_text"])
                self.assertEqual(state, ({}, [message], False, f"{name}: ERROR ({message})"))
                block = f"## {title}\n\n**ERROR**: the section could not run:\n\n- `{message}`\n\n"
                self.assertIn(block, run.summary)
                self.assertIn(f"::error title={title}::{message}\n{name}: ERROR ({message})\n", run.out)
                self.assertTrue(run.summary.endswith(FAILED_LINE.format(f"{name}: {message}")), run.summary)

    def test_bug_of_one_section(self):
        clean = self.check()
        rows = (
            (RuntimeError("loc broke"), "RuntimeError: loc broke"),
            (SystemExit(0), "SystemExit: 0"),
            (SystemExit(2), "SystemExit: 2"),
            (Unprintable(), "Unprintable: (no message: str() failed)"),
        )
        for error, text in rows:
            table = {"loc": passing_but(mock.Mock(side_effect=error))}
            with self.subTest(error=text), mock.patch.dict(cli.ANALYSES, table):
                run = self.check()
                message = f"internal error: {text}"
                self.assertEqual((run.code, run.last_line), (3, "muster: FAILED"), run.err)
                self.assertEqual(run.env["error"], {"kind": "internal", "message": f"loc: {message}"})
                self.assertIn(f"\n{type(error).__name__}: ", run.err.replace(f"{__name__}.", ""))
                self.assertEqual(run.verdicts, clean.verdicts | {"loc": "error"})
                others = [[item for item in env["sections"] if item["name"] != "loc"] for env in (run.env, clean.env)]
                self.assertEqual(*others)
                self.assertNotIn("## loc\n", run.summary)
                block = f"## Lines of code\n\n**ERROR**: the section could not run:\n\n- `{message}`\n"
                self.assertIn(block, run.summary)
                self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)
                self.assertEqual(run.section("loc")["errors"], [message])

    def test_data_that_json_cannot_carry(self):
        def run(args, cfg, rep):
            rep.data["seconds"] = float("nan")
            rep.flag("budget", "info", None, ("1/1",), "a flag of the section")
            rep.annotate("warning", "Duration", "partial")
            rep.verdict = "duration: PASS"

        with mock.patch.dict(cli.ANALYSES, {"duration": cli.Analysis(run, "stand-in section")}):
            result = self.check()
        self.assertEqual(result.code, 3)
        self.assertEqual(result.verdicts, {name: "pass" for name in SECTIONS} | {"duration": "error"})
        self.assertTrue(result.env["error"]["message"].startswith("duration: internal error: ValueError: "))
        self.assertEqual((result.section("duration")["data"], result.env["flags"]), ({}, []))
        self.assertNotIn("partial", result.out)

    def assert_isolated_bug(self, change) -> None:
        """A section that passes, then has `change` applied, is isolated with code 3; every section is
        still reported, in the envelope, the summary and on stdout."""
        with mock.patch.dict(cli.ANALYSES, {"duration": passing_but(change)}):
            run = self.check()
        self.assertEqual(run.code, 3, run.out + run.err)
        self.assertEqual(run.verdicts, {name: "pass" for name in SECTIONS} | {"duration": "error"})
        self.assertEqual((run.env["error"]["kind"], run.env["flags"]), ("internal", []))
        self.assertTrue(run.env["error"]["message"].startswith("duration: internal error: "), run.env["error"])
        self.assertIn("## Duration\n\n**ERROR**: the section could not run:", run.summary)
        self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)
        self.assertEqual(run.last_line, "muster: FAILED")

    def test_flag_with_a_path_object(self):
        self.assert_isolated_bug(lambda rep: rep.flag("budget", "info", Path("src/app.py"), ("1/1",), "a flag"))

    def test_flag_with_a_number_as_its_path(self):
        self.assert_isolated_bug(lambda rep: rep.flag("budget", "info", 7, ("1/1",), "a flag"))

    def test_markdown_that_is_not_text(self):
        self.assert_isolated_bug(lambda rep: rep.md.append(5))

    def test_no_verdict_line(self):
        self.assert_isolated_bug(lambda rep: setattr(rep, "verdict", None))

    def test_report_field_that_the_envelope_cannot_carry(self):
        rows = (("strict", ()), ("strict", ("--strict-only", "duration")), ("name", ("--strict",)))
        for key, options in rows:
            table = {"duration": passing_but(lambda rep: setattr(rep, key, object()))}
            with self.subTest(key=key, options=options), mock.patch.dict(cli.ANALYSES, table):
                run = self.check(*options)
                self.assertEqual(run.code, 3, run.out + run.err)
                self.assertEqual(run.names, list(SECTIONS))
                self.assertEqual(run.verdicts, {name: "pass" for name in SECTIONS} | {"duration": "error"})
                self.assertEqual(run.section("duration")["strict"], bool(options))
                self.assertTrue(run.env["error"]["message"].startswith("duration: internal error: "), run.env)
                self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)

    def test_every_section_has_a_heading(self):
        self.assertEqual(set(check.HEADINGS), set(SECTIONS))

    def test_mixed_outcomes(self):
        bug = {"kind": "internal", "message": "tests: internal error: RuntimeError: tests broke"}
        fatal = {"kind": "usage", "message": "coverage: coverage cannot run"}
        # (outcome of each section that does not pass, options, exit, error, verdict of each such section)
        cases = (
            ({"duration": "fatal", "tests": "bug", "mutation": "bug"}, (), 3, bug, "error error error"),
            ({"coverage": "fatal", "loc": "violation", "mutation": "fatal"}, ("--strict",), 2, fatal,
             "error fail error"),  # fmt: skip
            ({"loc": "violation", "tests": "input"}, ("--strict-only", "loc"), 1, None, "fail error"),
            ({"loc": "violation"}, ("--strict-only", "tests"), 0, None, "warn"),
            ({"tests": "input"}, ("--fail-on-error",), 1, None, "error"),
            ({"loc": "violation", "tests": "input"}, (), 0, None, "warn error"),
            ({"loc": "violation"}, ("--strict",), 1, None, "fail"),
            ({"loc": "violation"}, (), 0, None, "warn"),
        )
        for outcomes, options, code, error, verdicts in cases:
            table = {name: stand_in(outcomes.get(name, "pass")) for name in SECTIONS}
            with self.subTest(outcomes=outcomes, options=options), mock.patch.dict(cli.ANALYSES, table):
                run = self.check(*options)
                self.assertEqual((run.code, run.env["error"]), (code, error), run.out + run.err)
                expected = {name: "pass" for name in SECTIONS}
                expected |= dict(zip([name for name in SECTIONS if name in outcomes], verdicts.split()))
                self.assertEqual(run.verdicts, expected)
                worst = max(expected.values(), key=report.VERDICT_RANK.__getitem__)
                self.assertEqual(run.env["verdict"], "error" if code in (2, 3) else worst)
                strict = SECTIONS if "--strict" in options else options[1:] if "--strict-only" in options else ()
                strictness = [item["strict"] for item in run.env["sections"]]
                self.assertEqual(strictness, [name in strict for name in SECTIONS])

    def test_first_error_of_the_winning_class(self):
        rows = (
            ("loc", 2, ("config", "loc: first")),
            ("tests", 3, ("internal", "tests: second")),
            ("mutation", 3, ("internal", "mutation: third")),
        )
        outcomes = [check.Outcome(Report(name, code=code), error) for name, code, error in rows]
        self.assertEqual(check.result(outcomes), (3, ("internal", "tests: second")))
        self.assertEqual(check.result(outcomes[:1]), (2, ("config", "loc: first")))


class BugAroundTheOutputChecksTest(CheckCase):
    """A bug before every clash check of the outputs has passed writes neither file, which may be a
    protected one; a later bug writes both."""

    def test_before_they_have_passed(self):
        json_out, junit = (self.repo / RESULTS / f"TEST-{suite}.xml" for suite in SUITES)
        # A summary under a source folder is refused before the search for the protected files.
        rows = (
            ("muster.policy.source_sets", RuntimeError("broke"), "RuntimeError: broke", junit),
            ("muster.policy.source_sets", SystemExit(5), "SystemExit: 5", junit),
            ("muster.cli.build_parser", SystemExit(0), "SystemExit: 0", junit),
            ("muster.cli.load", RuntimeError("broke"), "RuntimeError: broke", self.repo / ENGINE),
        )
        for command, (name, error, message, summary) in itertools.product(("check", "loc"), rows):
            before = (json_out.read_bytes(), summary.read_bytes())
            with self.subTest(command=command, name=name, error=error), mock.patch(name, side_effect=error):
                code, out, err = self.main(command, "--json-out", str(json_out), "--summary-file", str(summary))
                self.assertEqual((json_out.read_bytes(), summary.read_bytes()), before)
                self.assertEqual(code, 3, err)
                self.assertTrue(out.startswith(f"::error title=muster {command}::{message}\n"), out)
                self.assertTrue(err.endswith(f"\nmuster {command}: error: {message}\n"), err)
                self.assertEqual(out.endswith("\nmuster: FAILED\n"), command == "check", out)

    def test_after_they_have_passed(self):
        unprintable = passing_but(mock.Mock(side_effect=Unprintable()))
        rows = (
            ("check", mock.patch.object(check, "selected", side_effect=RuntimeError("broke")), "RuntimeError: broke"),
            ("loc", mock.patch.dict(cli.ANALYSES, {"loc": stand_in("bug")}), "RuntimeError: loc broke"),
            ("loc", mock.patch.dict(cli.ANALYSES, {"loc": unprintable}), "Unprintable: (no message: str() failed)"),
        )
        for command, patch, message in rows:
            with self.subTest(command=command, message=message), patch:
                run = self.command(command)
                self.assertEqual((run.code, run.env["error"]), (3, {"kind": "internal", "message": message}), run.err)
                self.assertTrue(run.summary.startswith(f"muster {command}: error: {message}\n\n"), run.summary)


class SameAsCommandTest(CheckCase):
    """With a valid profile, a section of check is the section of its own command, with the same
    options and inputs: its dict in the envelope, its flags and its Markdown."""

    def assert_same(self, name: str, *options: str) -> None:
        alone = self.command(name, *options)
        run = self.check("--only", name, *options)
        self.assertEqual((alone.code, run.code), (0, 0), alone.out + alone.err + run.out + run.err)
        self.assertEqual(run.env["sections"], alone.env["sections"])
        self.assertEqual(run.env["flags"], alone.env["flags"])
        self.assertEqual(run.summary, alone.summary + "muster: PASSED\n")
        self.assertEqual(run.out, alone.out + "muster: PASSED\n")

    def test_policy(self):
        self.write("policy/standard.txt", "codec/*\nqueue/*\n")
        self.write(f"{APP}/queue/Worker.java", "class Worker {}\n")
        self.assert_same("policy", "--base", "main")

    def test_coverage(self):
        self.assert_same("coverage", "--base", "main")

    def test_duration(self):
        self.assert_same("duration")

    def test_loc(self):
        self.write(f"{TESTS}/billing/LedgerTest.java", "class LedgerTest {\n    int count;\n}\n")
        self.assert_same("loc", "--base", "main")

    def test_tests(self):
        self.write(f"{TESTS}/billing/LedgerTest.java", "class LedgerTest {\n    @Disabled\n    void old() {}\n}\n")
        self.edit("muster.toml", "[output]", "[[language]]\nname = \"java\"\nskip_patterns = ['@Disabled']\n\n[output]")
        self.assert_same("tests", "--base", "main", "--baseline", "9")

    def test_mutation(self):
        self.assert_same("mutation")

    def test_full_run(self):
        self.write("policy/standard.txt", "codec/*\nqueue/*\n")
        self.write(f"{APP}/queue/Worker.java", "class Worker {}\n")
        self.write(f"{TESTS}/billing/LedgerTest.java", "class LedgerTest {\n    @Disabled\n    void old() {}\n}\n")
        self.edit("muster.toml", "[output]", "[[language]]\nname = \"java\"\nskip_patterns = ['@Disabled']\n\n[output]")
        base, baseline = ("--base", "main"), ("--baseline", "9")
        options = {"policy": base, "coverage": base, "loc": base, "tests": base + baseline}
        alone = [self.command(name, *options.get(name, ())) for name in SECTIONS]
        run = self.check(*base, *baseline)
        self.assertEqual([one.code for one in (*alone, run)], [0] * 7, run.out + run.err)
        for key in ("sections", "flags"):
            self.assertEqual(run.env[key], [item for one in alone for item in one.env[key]])
        self.assertLessEqual({"policy", "tests"}, {flag["section"] for flag in run.env["flags"]})
        self.assertEqual(run.summary, "".join(one.summary for one in alone) + "muster: PASSED\n")
        self.assertEqual(run.out, "".join(one.out for one in alone) + "muster: PASSED\n")


class FinalLineTest(CheckCase):
    def test_passed_and_failed(self):
        run = self.check()
        self.assertEqual((run.code, run.last_line), (0, "muster: PASSED"))
        self.assertTrue(run.summary.endswith("\n\nmuster: PASSED\n"), run.summary)
        (self.repo / PIT).unlink()
        run = self.check()
        self.assertEqual((run.code, run.last_line), (0, "muster: PASSED"))
        run = self.check("--fail-on-error")
        self.assertEqual((run.code, run.last_line), (1, "muster: FAILED"))
        self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)

    def test_json_format_puts_it_only_in_the_summary(self):
        run = self.check("--format", "json")
        self.assertEqual(json.loads(run.out)["exit_code"], 0)
        self.assertNotIn("muster: PASSED", run.out)
        self.assertTrue(run.summary.endswith("\n\nmuster: PASSED\n"), run.summary)

    def test_json_out_that_cannot_be_written(self):
        with mock.patch.object(cli, "write_json", side_effect=PermissionError(errno.EACCES, "denied")):
            run = self.check()
        self.assertEqual((run.code, run.env), (2, None), run.err)
        lines = run.out.splitlines()
        for name in SECTIONS:
            self.assertTrue(any(line.startswith(f"{name}: ") for line in lines), run.out)
        error = "::error title=muster check::cannot write --json-out "
        self.assertTrue(any(line.startswith(error) for line in lines), run.out)
        self.assertEqual(lines[-1], "muster: FAILED")
        self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)
        self.assertNotIn("PASSED", run.out + run.summary)

    def test_failure_before_the_sections(self):
        missing = "muster.toml: missing key zones.base"
        cases = (
            ("argv", PROFILE, ("--bogus",), None),
            ("profile", "bogus = 1\n" + PROFILE, (), "muster.toml: unknown key bogus"),
            ("validation", PROFILE.replace(f'base = "{APP}"\n', ""), (), missing),
        )
        for name, profile, options, message in cases:
            with self.subTest(failure=name):
                self.write("muster.toml", profile)
                run = self.check(*options)
                self.assertEqual((run.code, run.last_line), (2, "muster: FAILED"))
                self.assertTrue(run.summary.startswith("muster check: error: "), run.summary)
                self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)
                self.assertEqual(run.summary.count("\n\n"), 1)
                if message is not None:
                    self.assertEqual(run.summary, FAILED_LINE.format(message))
        self.default.parent.mkdir(parents=True, exist_ok=True)
        self.default.write_bytes(b"old\n")
        run = self.check(summary=False)  # the validation fails: check.md is known by then
        self.assertEqual(self.default.read_bytes().decode("ascii"), FAILED_LINE.format(missing))
        self.assertEqual(run.last_line, "muster: FAILED")

    def test_default_summary(self):
        self.default.parent.mkdir(parents=True, exist_ok=True)
        self.default.write_bytes(b"old\n")
        run = self.check(summary=False)
        text = self.default.read_bytes().decode("utf-8")
        self.assertEqual(run.code, 0)
        self.assertTrue(text.startswith("## Policy\n"), text)
        self.assertTrue(text.endswith("\n\nmuster: PASSED\n"), text)

    def test_step_summary_is_appended_to(self):
        self.summary.write_bytes(b"earlier step\n\n")
        os.environ["GITHUB_STEP_SUMMARY"] = str(self.summary)
        code, out, err = self.main("check", "--github")
        text = self.summary.read_bytes().decode("utf-8")
        self.assertEqual(code, 0, out + err)
        self.assertTrue(text.startswith("earlier step\n\n## Policy\n"), text)
        self.assertTrue(text.endswith("\n\nmuster: PASSED\n"), text)

    def test_summary_that_cannot_be_written(self):
        taken = self.work / "taken"
        taken.mkdir()
        code, out, err = self.main("check", "--summary-file", str(taken))
        self.assertEqual(code, 2)
        self.assertIn(f"cannot write the summary {taken}", err)
        verdicts = [line for line in out.splitlines() if not line.startswith("::")]
        self.assertEqual(len(verdicts), len(SECTIONS) + 1)
        self.assertEqual(verdicts[-1], "muster: FAILED")

    def test_section_error_and_a_summary_that_cannot_be_written(self):
        taken = self.work / "taken"
        taken.mkdir()
        rows = (
            ("fatal", 2, "usage", "loc: loc cannot run"),
            ("bug", 3, "internal", "loc: internal error: RuntimeError: loc broke"),
        )
        for outcome, exit_code, kind, message in rows:
            with self.subTest(outcome=outcome), mock.patch.dict(cli.ANALYSES, {"loc": stand_in(outcome)}):
                code, out, err = self.main("check", "--json-out", str(self.json_out), "--summary-file", str(taken))
                env = json.loads(self.json_out.read_bytes().decode("ascii"))
                self.assertEqual((code, env["error"]), (exit_code, {"kind": kind, "message": message}))
                self.assertIn(f"cannot write the summary {taken}", err)
                self.assertEqual(out.splitlines()[-1], "muster: FAILED")

    def test_final_line_that_cannot_be_written(self):
        def write_markdown(path, text, append=True, reserve=0, *, capped=True):
            if not capped:
                raise PermissionError(errno.EACCES, "denied")
            return report.write_markdown(path, text, append, reserve, capped=capped)

        with mock.patch.object(cli, "write_markdown", side_effect=write_markdown):
            run = self.check()
        self.assertEqual((run.code, run.env["exit_code"], run.last_line), (0, 0, "muster: PASSED"), run.err)
        self.assertIn(f"muster: error: cannot write the summary {self.summary}: denied\n", run.err)
        self.assertTrue(run.summary.startswith("## Policy\n"), run.summary)
        self.assertNotIn("muster: PASSED", run.summary)


class FinalLineRoomTest(CheckCase):
    """The summary keeps room for the final line: a check run that starts below the cap less the
    reserve never ends above the cap, however many sections are cut."""

    CAP = 4 * FINAL_LINE_RESERVE

    def run_near_the_cap(self, size: int, code: int = 0) -> str:
        self.summary.write_bytes(b"x" * (size - 1) + b"\n" if size else b"")
        with mock.patch.object(report, "SUMMARY_CAP_BYTES", self.CAP):
            got, out, err = self.main("check", "--summary-file", str(self.summary))
        final = "muster: PASSED" if code == 0 else "muster: FAILED"
        self.assertEqual((got, out.splitlines()[-1]), (code, final), out + err)
        self.assertEqual(len([line for line in out.splitlines() if not line.startswith("::")]), len(SECTIONS) + 1)
        return self.summary.read_bytes().decode("utf-8")

    def test_below_the_cap_less_the_reserve(self):
        for size in range(0, self.CAP - FINAL_LINE_RESERVE, 500):
            with self.subTest(size=size):
                text = self.run_near_the_cap(size)
                self.assertLessEqual(len(text.encode("utf-8")), self.CAP)
                self.assertTrue(text.endswith("\n\nmuster: PASSED\n"), text[-200:])
                self.assertLessEqual(text.count(NOTICE), 1)
        self.assertEqual(self.run_near_the_cap(self.CAP - FINAL_LINE_RESERVE - 1).count(NOTICE), 1)

    def test_above_it_the_final_line_is_still_whole(self):
        text = self.run_near_the_cap(self.CAP + 10)
        self.assertTrue(text.endswith("muster: PASSED\n"), text[-200:])
        self.assertEqual(text.count(NOTICE), 1)

    def test_failure_line_keeps_the_reserve(self):
        table = {name: stand_in("pass") for name in SECTIONS} | {"loc": stand_in("fatal")}
        self.enterContext(mock.patch.dict(cli.ANALYSES, table))
        ending = FAILED_LINE.format("loc: loc cannot run")
        whole = self.run_near_the_cap(0, code=2)
        self.assertTrue(whole.endswith(ending), whole)
        sections = len(whole) - len(ending)
        line = len(ending) - len("muster: FAILED\n")
        free = self.CAP - FINAL_LINE_RESERVE
        rows = (
            ("the failure line reaches into the reserve", free - sections - line // 2, ending),
            ("a section is cut", free - sections // 2, "muster check: error"),
        )
        for name, size, missing in rows:
            with self.subTest(case=name):
                text = self.run_near_the_cap(size, code=2)
                self.assertFalse(missing in text, text[-300:])
                self.assertEqual(text.count(NOTICE), 1)
                self.assertLessEqual(len(text.encode("utf-8")), self.CAP)
                self.assertTrue(text.endswith("\n\nmuster: FAILED\n"), text[-200:])


class StdoutFailureTest(CheckCase):
    """A stdout that cannot be written fails every command with exit 3, and the summary and the
    envelope still say so."""

    def assert_failed(self, run: Run, reason: str) -> None:
        message = f"cannot write stdout: {reason}"
        self.assertEqual(run.code, 3, run.err)
        self.assertEqual((run.env["exit_code"], run.env["error"]["kind"]), (3, "internal"))
        self.assertTrue(run.env["error"]["message"].startswith("cannot write stdout"), run.env["error"])
        self.assertEqual(run.verdicts, {name: "pass" for name in SECTIONS})
        for heading in check.HEADINGS.values():
            self.assertIn(heading + "\n", run.summary)
        self.assertTrue(run.summary.endswith(FAILED_LINE.format(message)), run.summary)
        self.assertNotIn("PASSED", run.summary)
        self.assertIn(f"muster check: error: {message}\n", run.err)

    def test_closed_pipe_at_the_first_section_line(self):
        self.assert_failed(self.check(stdout=ClosedPipe()), "Broken pipe")

    def test_flush_that_fails(self):
        run = self.check(stdout=FullDevice())
        self.assert_failed(run, "No space left on device")
        lines = run.out.splitlines()
        self.assertEqual(len([line for line in lines if not line.startswith("::")]), len(SECTIONS), run.out)
        self.assertFalse([line for line in lines if line.startswith(("muster", "::error title=muster"))], run.out)

    def test_failure_of_another_command(self):
        # outcome of the section, options, the exit code with a stdout that can be written
        rows = (("pass", (), 0), ("violation", ("--strict",), 1), ("fatal", (), 2), ("pass", ("--bogus",), 2))
        streams = ((ClosedPipe, "Broken pipe"), (FullDevice, "No space left on device"))
        for outcome, options, code in rows:
            with mock.patch.dict(cli.ANALYSES, {"loc": stand_in(outcome)}):
                self.assertEqual(self.command("loc", *options).code, code)
                for stream, reason in streams:
                    with self.subTest(outcome=outcome, options=options, stream=stream.__name__):
                        run = self.command("loc", *options, stdout=stream())
                        message = f"cannot write stdout: {reason}"
                        error = {"kind": "internal", "message": message}
                        self.assertEqual((run.code, run.env["exit_code"], run.env["error"]), (3, 3, error), run.err)
                        self.assertTrue(run.summary.endswith(f"muster loc: error: {message}\n\n"), run.summary)

    def test_two_failure_lines_of_another_command(self):
        self.edit("muster.toml", 'include = ["**/*.java"]\n', "")
        default = self.default.with_name("loc.md")
        default.write_bytes(b"old\n")
        run = self.command("loc", "--format", "json", summary=False, stdout=ClosedPipe())
        self.assertEqual((run.code, run.env["error"]["kind"]), (3, "internal"), run.err)
        messages = ("muster.toml: missing key source.include", "cannot write stdout: Broken pipe")
        lines = "".join(f"muster loc: error: {message}\n\n" for message in messages)
        self.assertEqual(default.read_bytes().decode("ascii"), lines)

    def test_closed_stdout(self):
        for end in ("close", "detach"):
            with self.subTest(end=end):
                self.assert_failed(self.check(stdout=ClosedStream(end)), "stdout is closed")

    def test_no_stdout_at_all(self):
        for options in ((), ("--format", "json")):
            with self.subTest(options=options):
                with replaced("stdout", None):
                    run = self.check(*options)
                self.assert_failed(run, "stdout is closed")
                self.assertEqual(run.out, "")

    def test_no_stdout_for_another_command(self):
        error = {"kind": "internal", "message": "cannot write stdout: stdout is closed"}
        for command, options in itertools.product(("loc", "version"), ((), ("--format", "json"), ("--bogus",))):
            with self.subTest(command=command, options=options), replaced("stdout", None):
                run = self.command(command, *options, summary=False)
                self.assertEqual((run.code, run.env["exit_code"], run.env["error"]), (3, 3, error), run.err)

    def test_failure_only_at_the_final_line(self):
        for stdout in (FinalLineRefused(), LastFlushRefused()):
            with self.subTest(stdout=type(stdout).__name__):
                run = self.check(stdout=stdout)
                self.assertEqual((run.code, run.env["exit_code"], run.env["error"]), (0, 0, None), run.err)
                self.assertTrue(run.summary.endswith("\n\nmuster: PASSED\n"), run.summary)
                verdicts = [line for line in run.out.splitlines() if not line.startswith("::")]
                self.assertEqual(len(verdicts), len(SECTIONS) + isinstance(stdout, LastFlushRefused), run.out)

    def test_broken_stdout_after_an_error_of_a_section(self):
        ending = "muster check: error: {}\n\nmuster check: error: cannot write stdout: Broken pipe\n\nmuster: FAILED\n"
        for summary in (True, False):
            self.default.unlink(missing_ok=True)
            with self.subTest(summary=summary), mock.patch.dict(cli.ANALYSES, {"loc": stand_in("fatal")}):
                run = self.check(summary=summary, stdout=ClosedPipe())
                text = run.summary if summary else self.default.read_bytes().decode("utf-8")
                self.assertEqual((run.code, run.env["exit_code"], run.env["error"]["kind"]), (3, 3, "internal"))
                self.assertTrue(run.env["error"]["message"].startswith("cannot write stdout"), run.env["error"])
                self.assertEqual(run.verdicts, {name: "pass" for name in SECTIONS} | {"loc": "error"})
                self.assertEqual(run.section("loc")["errors"], ["loc cannot run"])
                self.assertTrue(text.endswith(ending.format("loc: loc cannot run")), text)


class DeadPipeTest(CheckCase):
    """A child process whose stdout, stderr or both write into one pipe without a reader, or that
    closed its own stderr: its exit code also covers the flush at interpreter exit."""

    CLOSES_STDERR = (
        f"import os, sys\nsys.path.insert(0, {str(SRC)!r})\nfrom muster.cli import main\n"
        "os.close(2)\nraise SystemExit(main())\n"
    )

    def child(self, dead: tuple[str, ...], command: str, *options: str, start: tuple[str, ...] = (str(SRC),)) -> Run:
        self.json_out.unlink(missing_ok=True)
        self.summary.unlink(missing_ok=True)
        files = ("--json-out", str(self.json_out))
        if command != "version":
            files += ("--summary-file", str(self.summary))
        reader, writer = os.pipe()
        os.close(reader)
        try:
            proc = subprocess.run(
                [sys.executable, "-I", *start, "--repo", str(self.repo), command, *files, *options],
                cwd=self.work,
                stdin=subprocess.DEVNULL,
                **{name: writer if name in dead else subprocess.PIPE for name in ("stdout", "stderr")},
            )
        finally:
            os.close(writer)
        out, err = ((raw or b"").decode("utf-8") for raw in (proc.stdout, proc.stderr))
        env = json.loads(self.json_out.read_bytes().decode("ascii"))
        summary = self.summary.read_bytes().decode("utf-8") if self.summary.exists() else ""
        return Run(proc.returncode, out, err, env, summary)

    def test_stdout(self):
        check_runs = itertools.product((("stdout",), ("stdout", "stderr")), ((), ("--format", "json")))
        rows = [("check", dead, options, FAILED_LINE) for dead, options in check_runs]
        lines = {"version": "", "lint": "muster: error: {}\n\n"}  # lint is no command
        lines |= {name: f"muster {name}: error: {{}}\n\n" for name in ("policy", "loc")}
        rows += [(command, ("stdout",), (), line) for command, line in lines.items()]
        for command, dead, options, ending in rows:
            with self.subTest(command=command, dead=dead, options=options):
                run = self.child(dead, command, *options)
                error = run.env["error"]
                self.assertEqual((run.code, run.env["exit_code"], error["kind"]), (3, 3, "internal"), run.err)
                self.assertTrue(error["message"].startswith("cannot write stdout"), error)
                self.assertTrue(run.summary.endswith(ending.format(error["message"])), run.summary)

    def test_stderr_only(self):
        starts = ((("stderr",), (str(SRC),)), ((), ("-c", self.CLOSES_STDERR)))
        commands = (("check", "--skip=bogus", "\n\nmuster: FAILED\n"), ("loc", "--bogus", "\n\n"))
        for (dead, start), (command, option, final) in itertools.product(starts, commands):
            with self.subTest(dead=dead, command=command):
                run = self.child(dead, command, option, start=start)
                self.assertEqual((run.code, run.env["exit_code"], run.env["error"]["kind"]), (2, 2, "usage"))
                self.assertTrue(run.summary.startswith(f"muster {command}: error: "), run.summary)
                self.assertTrue(run.summary.endswith(final), run.summary)


class StderrFailureTest(CheckCase):
    """A stderr that is missing or cannot be written loses only the diagnostics."""

    def test_bug_of_one_section(self):
        clean = self.check().verdicts
        with mock.patch.dict(cli.ANALYSES, {"loc": stand_in("bug")}), replaced("stderr", ClosedPipe()):
            run = self.check()
        self.assertEqual((run.code, run.env["exit_code"]), (3, 3))
        self.assertEqual(run.verdicts, clean | {"loc": "error"})
        self.assertTrue(run.summary.endswith("\n\nmuster: FAILED\n"), run.summary)

    def test_closed_stderr(self):
        for (options, code), end in itertools.product((((), 0), (("--skip", "bogus"), 2)), ("close", "detach")):
            with self.subTest(options=options, end=end):
                runs = [self.check(*options), self.check(*options, stderr=ClosedStream(end))]
                self.assertEqual([run.code for run in runs], [code, code])
                self.assertEqual(*((run.out, run.env, run.summary) for run in runs))

    def test_no_stderr_keeps_stdout_one_document(self):
        with mock.patch.dict(cli.ANALYSES, {"loc": stand_in("bug")}), replaced("stderr", None):
            for options, code in ((("--skip", "bogus"), 2), ((), 3)):
                with self.subTest(options=options):
                    run = self.check("--format", "json", *options)
                    self.assertEqual((run.code, json.loads(run.out)), (code, run.env))
                    self.assertEqual(run.env["exit_code"], code)


class BaselineRoundTripTest(CheckCase):
    def baseline_section(self, *argv: str) -> dict:
        """The tests section of a run of argv against the baseline a.json."""
        code, out, err = self.main(*argv, "--baseline", "a.json", "--format", "json")
        self.assertEqual(code, 0, err)
        return next(item for item in json.loads(out)["sections"] if item["name"] == "tests")

    def assert_round_trip(self) -> None:
        for argv in (("tests",), ("check", "--only", "tests")):
            with self.subTest(argv=argv):
                section = self.baseline_section(*argv)
                self.assertEqual(section["errors"], [])
                self.assertEqual(section["data"]["drop"], {"executed": 0, "skipped_rise": 0})
                self.assertEqual(section["data"]["baseline"]["executed"], 3)

    def test_check_envelope(self):
        self.assertEqual(self.main("check", "--json-out", "a.json")[0], 0)
        self.assert_round_trip()

    def test_check_envelope_of_exit_two_with_a_finished_tests_section(self):
        self.edit("muster.toml", f'report = "{JACOCO}"\n', "")
        self.assertEqual(self.main("check", "--json-out", "a.json")[0], 2)
        self.git("checkout", "-q", "--", "muster.toml")
        self.assert_round_trip()

    def test_check_envelope_with_an_isolated_tests_section(self):
        with mock.patch.dict(cli.ANALYSES, {"tests": stand_in("fatal")}):
            self.assertEqual(self.main("check", "--json-out", "a.json")[0], 2)
        section = self.baseline_section("tests")
        self.assertEqual(section["errors"], ["a.json: the tests section has no counts"])


if __name__ == "__main__":
    unittest.main()
