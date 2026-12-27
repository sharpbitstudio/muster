"""Tests of the policy changes of `policy --base`, end to end through cli.main on a synthetic git
repository: each kind of flag, their order and the cut of the Markdown, the reasons of a model that
is not evaluated, the files found under another path, the keys a profile at the merge base leaves
out, and the sets of measurement of the current side.

Every run happens in temporary folders, with git's global and system configuration switched off. The
repository is on branch `feature`, cut from `main`; a test that needs another merge base commits it
and moves `main` there. Today is a stand-in, so that no exemption of a fixture expires.
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from muster import changes, cli
from muster.config import Config, ConfigError, load, load_unchecked, validate
from muster.flags import encode
from muster.paths import in_loc_set, loc_set
from muster.policy import check_policy
from muster.report import ReportError
from muster.zones import Names, malformed_header

IDENTITY = (
    "-c", "user.name=Test",
    "-c", "user.email=test@users.noreply.github.com",
    "-c", "commit.gpgsign=false",
)  # fmt: skip
TODAY = date(2026, 5, 19)
UNTIL = (TODAY + timedelta(days=10)).isoformat()
LATER = (TODAY + timedelta(days=20)).isoformat()
APP = "src/main/java/org/example/app"
TESTS = "src/test/java/org/example/app"
SOURCES = (
    "billing/Ledger.java",
    "billing/Rates.java",
    "auth/Token.java",
    "codec/Parser.java",
    "codec/Format.java",
    "queue/Worker.java",
    "audit/Trail.java",
)
TEST_FILES = ("billing/LedgerTest.java", "codec/ParserTest.java", "auth/TokenTest.java")
LEDGER, RATES, TOKEN, PARSER = (f"{APP}/{name}" for name in SOURCES[:4])
WORKER = f"{APP}/queue/Worker.java"
SPOOL, CIPHER = f"{APP}/queue/Spool.java", f"{APP}/codec/Cipher.java"  # never at the merge base
LEFT_RATES = f"left zone Z1 for standard; moved from {RATES}"  # the detail of Rates.java moved to codec
CRITICAL = "# Zone 1: money.\nbilling/**\n# Zone 2: access.\nauth/**\n# Zone 3: audit.\naudit/**\n"
STANDARD = "codec/*\nqueue/*\n"
EXEMPTIONS = f"auth/Token.java | migration | {UNTIL}\n"
TARGETS = "billing/Ledger.java\ncodec/Parser.java\n"
# The critical file with auth/** moved from zone 2 to zone 1, which keeps its header.
AUTH_IN_ZONE_ONE = ("billing/**\n# Zone 2: access.\nauth/**\n", "billing/**\nauth/**\n# Zone 2: access.\n")
SHA = "a" * 64  # a [tool] sha256, built at run time
TOOL = f'[tool]\nversion = "1.2.0"\nsha256 = "{SHA}"\n\n'
INCLUDE = 'include = ["**/*.java"]\n'
SUITE = f'full_run_suites = [{{ name = "nightly", file = "{TESTS}/billing/LedgerTest.java" }}]\n'
ZONES = f"""
[zones]
base = "{APP}"
critical = "policy/critical.txt"
standard = "policy/standard.txt"
exemptions = "policy/exemptions.txt"
"""
PROFILE = f"""schema = 1

{TOOL}[source]
roots = ["src/main/java"]
tests = ["src/test/java"]
{INCLUDE}{ZONES}
[coverage]
{SUITE}
[mutation]
targets = "policy/targets.txt"
own_test = "{{stem}}Test{{ext}}"

[check]
sections = ["policy", "loc"]

[[language]]
name = "java"
skip_patterns = ['@Flaky\\b']
"""
FLOOR = "\n[coverage.floor]\nline = {}\n"
VARIATION = '\n[[mutation.known_variation]]\nclass = "Ledger"\nmethod = "post"\nline = {}\nmutator = "MathMutator"\n'


def fid(kind: str, path: str, *subject: str) -> str:
    """The id of the first flag of an identity."""
    return f"{kind}:{encode(path)}:{':'.join(encode(part) for part in subject)}#1"


def with_key(profile: str, key: str, value: str) -> str:
    """The profile with the dotted `key` set to the TOML `value`: under the header of its table when
    the profile has one, else in a new table at the end."""
    table, name = key.rsplit(".", 1)
    header = f"[{table}]\n"
    if header in profile:
        return profile.replace(header, f"{header}{name} = {value}\n", 1)
    return f"{profile}\n{header}{name} = {value}\n"


@dataclass
class Outcome:
    code: int
    out: str
    err: str
    env: dict
    summary: str

    @property
    def section(self) -> dict:
        return self.env["sections"][0]

    @property
    def changes(self) -> dict:
        return self.section["data"]["changes"]

    def flags(self, kind: str | None = None) -> list[tuple[str, str]]:
        """(id, severity) of the flags, of one kind or of all."""
        return [(flag["id"], flag["severity"]) for flag in self.env["flags"] if kind in (None, flag["kind"])]

    def kinds(self) -> set[str]:
        return {flag["kind"] for flag in self.env["flags"]}

    def detail(self, kind: str) -> list[str]:
        return [flag["detail"] for flag in self.env["flags"] if flag["kind"] == kind]


class ChangesCase(unittest.TestCase):
    """A git repository with a valid policy committed on `main`, the branch `feature` checked out,
    and a separate working directory."""

    SUBFOLDER = ""  # the folder of the profile inside the git work tree

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        self.enterContext(mock.patch("muster.policy.utc_today", return_value=TODAY))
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
        self.write("muster.toml", PROFILE)
        policy = {"critical": CRITICAL, "standard": STANDARD, "exemptions": EXEMPTIONS, "targets": TARGETS}
        for name, text in policy.items():
            self.write(f"policy/{name}.txt", text)
        for name in SOURCES:
            self.write(f"{APP}/{name}", f"class {Path(name).stem} {{}}\n")
        for name in TEST_FILES:
            self.write(f"{TESTS}/{name}", f"class {Path(name).stem} {{}}\n")
        self.git("init", "-q")
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")
        self.git("checkout", "-q", "-b", "feature")
        self.first = self.git("rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        proc = subprocess.run(["git", *IDENTITY, *args], cwd=self.top, check=True, capture_output=True)
        return proc.stdout.decode("utf-8").strip()

    def write(self, path: str, content) -> Path:
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return file

    def read(self, path: str) -> str:
        return (self.repo / path).read_bytes().decode("utf-8")

    def edit(self, path: str, old: str, new: str) -> None:
        text = self.read(path)
        self.assertIn(old, text)
        self.write(path, text.replace(old, new))

    def append(self, path: str, text: str) -> None:
        self.write(path, self.read(path) + text)

    def reset(self) -> None:
        """Back to the first commit, with `main` there too."""
        self.git("reset", "-q", "--hard", self.first)
        self.git("clean", "-fdq")
        self.git("branch", "-f", "main", self.first)

    def as_base(self) -> str:
        """Commit the work tree and make it the merge base: `main` moves to the commit."""
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.git("branch", "-f", "main")
        return self.git("rev-parse", "HEAD")

    def run_policy(
        self, *options: str, ref: str = "main", config: str | None = None, running: str | None = None
    ) -> Outcome:
        """`running` stands in for the version of muster; by default it is the one the profile pins."""
        running = running or load_unchecked(self.repo, config or "muster.toml").get("tool.version", "1.2.0")
        json_out, summary = self.work / "out.json", self.work / "summary.md"
        json_out.unlink(missing_ok=True)
        summary.unlink(missing_ok=True)
        argv = ["--repo", str(self.repo), *(["--config", config] if config else []), "policy", "--base", ref]
        argv += ["--json-out", str(json_out), "--summary-file", str(summary), *options]
        out, err = io.StringIO(), io.StringIO()
        version = mock.patch("muster.policy.__version__", running)
        with version, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        env = json.loads(json_out.read_bytes().decode("ascii"))
        return Outcome(code, out.getvalue(), err.getvalue(), env, summary.read_bytes().decode("utf-8"))


class KindTest(ChangesCase):
    def test_each_kind_with_its_id_and_severity(self):
        profile, critical, standard = "muster.toml", "policy/critical.txt", "policy/standard.txt"
        exemptions, targets = "policy/exemptions.txt", "policy/targets.txt"
        generated = INCLUDE + 'generated = ["**/queue/**"]\n'
        excluded = 'exclude = ["**/queue/Spool.java"]\n'
        cipher_in_zone_one = ("billing/**\n", "billing/**\ncodec/Cipher.java\n")
        rows = [
            ("critical-file-left-zone", "weakening", LEDGER, ("Z1->standard",), lambda: (
                self.edit(critical, "billing/**", "billing/Rates.java"), self.append(standard, "billing/*\n"))),
            ("measurement-excluded", "weakening", WORKER, ("classification+loc",), lambda: (
                self.edit(profile, INCLUDE, generated), self.edit(standard, "queue/*\n", ""))),
            ("measurement-excluded", "weakening", f"{TESTS}/auth/TokenTest.java", ("tests+loc",), lambda: (
                self.edit(profile, INCLUDE, INCLUDE + 'generated = ["**/auth/TokenTest.java"]\n'))),
            ("measurement-excluded", "weakening", SPOOL, ("classification",), lambda: (  # [source].exclude, not loc
                self.write(SPOOL, "class Spool {}\n"), self.edit(profile, INCLUDE, INCLUDE + excluded))),
            ("exemption-added", "weakening", RATES, (UNTIL,), lambda: (
                self.append(exemptions, f"billing/Rates.java | new rates | {UNTIL}\n"))),
            ("exemption-extended", "weakening", TOKEN, (f"{UNTIL}->{LATER}",), lambda: (
                self.edit(exemptions, UNTIL, LATER))),
            ("zone-removed", "weakening", critical, ("Z3",), lambda: (
                self.edit(critical, "# Zone 3: audit.\naudit/**\n", ""), self.append(standard, "audit/*\n"))),
            ("mutation-target-removed", "weakening", PARSER, ("target",), lambda: (
                self.edit(targets, "codec/Parser.java\n", ""))),
            ("threshold-loosened", "weakening", profile, ("coverage.floor.line", "0.8->0.5"), lambda: (
                self.append(profile, FLOOR.format("0.5")))),
            ("full-run-suite-removed", "weakening", profile, ("nightly",), lambda: self.edit(profile, SUITE, "")),
            ("skip-pattern-removed", "weakening", profile, ("java", "@Flaky\\b"), lambda: (
                self.edit(profile, "skip_patterns = ['@Flaky\\b']\n", ""))),
            ("section-removed", "weakening", profile, ("loc",), lambda: (
                self.edit(profile, 'sections = ["policy", "loc"]', 'sections = ["policy"]'))),
            ("known-variation-added", "weakening", profile, ("Ledger.post", "12", "MathMutator"), lambda: (
                self.append(profile, VARIATION.format(12)))),
            ("tool-checksum-changed", "weakening", profile, (f"{SHA}->none",), lambda: (
                self.edit(profile, f'sha256 = "{SHA}"\n', ""))),
            ("policy-file-changed", "info", standard, ("+1/-0",), lambda: self.append(standard, "# a note\n")),
            ("mutation-target-added", "info", TOKEN, ("target",), lambda: self.append(targets, "auth/Token.java\n")),
            ("threshold-tightened", "info", profile, ("coverage.floor.line", "0.8->0.9"), lambda: (
                self.append(profile, FLOOR.format("0.9")))),
            ("zone-changed", "info", TOKEN, ("Z2->Z1",), lambda: self.edit(critical, *AUTH_IN_ZONE_ONE)),
            ("zone-changed", "info", CIPHER, ("standard->Z1",), lambda: (
                self.write(CIPHER, "class Cipher {}\n"), self.edit(critical, *cipher_in_zone_one))),
            ("tool-version-changed", "info", profile, ("1.2.0->1.3.0",), lambda: (
                self.edit(profile, 'version = "1.2.0"', 'version = "1.3.0"'))),
        ]  # fmt: skip
        self.assertEqual(list(dict.fromkeys(row[0] for row in rows)), list(changes.KINDS))
        for kind, severity, path, subject, change in rows:
            with self.subTest(kind=kind, path=path):
                self.reset()
                change()
                outcome = self.run_policy()
                self.assertEqual(outcome.flags(kind), [(fid(kind, path, *subject), severity)], outcome.env["flags"])
                self.assertTrue(outcome.changes["evaluated"], outcome.changes)

    def test_order_markdown_annotation_and_data(self):
        self.append("policy/exemptions.txt", f"billing/Rates.java | new rates | {UNTIL}\n")
        self.append("muster.toml", FLOOR.format("0.5"))
        self.edit("policy/critical.txt", *AUTH_IN_ZONE_ONE)
        outcome = self.run_policy()
        ids = [
            fid("exemption-added", RATES, UNTIL),
            fid("threshold-loosened", "muster.toml", "coverage.floor.line", "0.8->0.5"),
            fid("policy-file-changed", "muster.toml", "+3/-0"),
            fid("policy-file-changed", "policy/critical.txt", "+1/-1"),
            fid("policy-file-changed", "policy/exemptions.txt", "+1/-0"),
            fid("zone-changed", TOKEN, "Z2->Z1"),
        ]
        self.assertEqual([flag_id for flag_id, _ in outcome.flags()], ids)
        commit = self.first
        expected = {"ref": "main", "commit": commit, "evaluated": True, "reason": None, "weakening": 2, "info": 4}
        self.assertEqual(outcome.changes, expected)
        warning = "::warning title=Policy changes::2 weakening change(s): exemption-added 1, threshold-loosened 1"
        self.assertEqual([line for line in outcome.out.splitlines() if line.startswith("::")], [warning])
        self.assertEqual(outcome.section["verdict"], "warn")
        self.assertTrue(outcome.section["verdict_text"].endswith("; policy changes: 2 weakening, 4 info"))
        subsection = (
            f"### Policy changes\n\nAgainst `main` (merge-base {commit[:10]}): 2 weakening, 4 info.\n\n"
            f"- **exemption-added** `{RATES}`: exempt until `{UNTIL}`\n"
            "- **threshold-loosened** `muster.toml`: coverage.floor.line lowered from `0.8` to `0.5`\n"
            "- **policy-file-changed** `muster.toml`: +3/-0 lines\n"
            "- **policy-file-changed** `policy/critical.txt`: +1/-1 lines\n"
            "- **policy-file-changed** `policy/exemptions.txt`: +1/-0 lines\n"
            f"- **zone-changed** `{TOKEN}`: zone Z2 -> Z1\n\n"
        )
        self.assertTrue(outcome.summary.startswith("## Policy\n"), outcome.summary)
        self.assertTrue(outcome.summary.endswith("\n\n" + subsection), outcome.summary)

    def test_markdown_shows_forty_items_of_a_kind(self):
        self.append("muster.toml", "".join(VARIATION.format(line) for line in range(1, 43)))
        outcome = self.run_policy()
        self.assertEqual(len(outcome.flags("known-variation-added")), 42)
        items = [line for line in outcome.summary.splitlines() if line.startswith("- **known-variation-added**")]
        self.assertEqual(len(items), changes.ITEMS_SHOWN)
        self.assertIn(items[-1] + "\n- ... (+2 more)\n", outcome.summary)
        first = "- **known-variation-added** `muster.toml`: known variation `Ledger.post:1:MathMutator` added"
        self.assertEqual(items[0], first)

    def test_verdict_suffix(self):
        evaluated = "; policy changes: 0 weakening, 0 info"
        plain = self.run_policy().section["verdict_text"]
        self.assertTrue(plain.endswith(evaluated), plain)
        reason = "no merge-base with no-such-ref"
        for strict in ((), ("--strict",)):
            with self.subTest(strict=strict):
                outcome = self.run_policy(*strict, ref="no-such-ref")
                verdict = plain.replace(evaluated, f"; policy changes not evaluated ({reason})")
                warning = f"::warning title=Policy changes::policy changes not evaluated: {reason}"
                self.assertEqual((outcome.section["verdict_text"], outcome.out), (verdict, f"{warning}\n{verdict}\n"))
                head = f"### Policy changes\n\nAgainst `no-such-ref`: not evaluated (`{reason}`).\n"
                self.assertIn(head, outcome.summary)
                expected = {"ref": "no-such-ref", "commit": None, "evaluated": False, "reason": reason}
                state = (outcome.changes, outcome.env["flags"], outcome.section["verdict"])
                self.assertEqual(state, ({**expected, "weakening": 0, "info": 0}, [], "warn"))

    def test_strict_with_a_weakening_exits_zero(self):
        self.append("muster.toml", FLOOR.format("0.5"))
        outcome = self.run_policy("--strict")
        self.assertEqual((outcome.code, outcome.changes["weakening"], outcome.section["verdict"]), (0, 1, "warn"))

    def test_markdown_code_spans_of_profile_values(self):
        tick = chr(96)
        suite = SUITE.replace('"nightly"', f'"night{chr(92)}nly{tick}run"')  # TOML: a line break and a backtick
        self.edit("muster.toml", SUITE, suite)
        self.as_base()
        self.edit("muster.toml", suite, "")
        self.edit("policy/exemptions.txt", UNTIL, LATER)
        self.edit("muster.toml", 'sections = ["policy", "loc"]', 'sections = ["policy"]')
        self.edit("muster.toml", f'sha256 = "{SHA}"\n', "")
        self.edit("muster.toml", 'version = "1.2.0"', 'version = "1.3.0"')
        outcome = self.run_policy()
        expected = [
            f"- **exemption-extended** `{TOKEN}`: exemption extended from `{UNTIL}` to `{LATER}`",
            "- **full-run-suite-removed** `muster.toml`: full-run suite `night ly'run` removed",
            "- **section-removed** `muster.toml`: section `loc` removed from check.sections",
            f"- **tool-checksum-changed** `muster.toml`: tool sha256 of version `1.2.0` changed: `{SHA}`->none",
            "- **tool-version-changed** `muster.toml`: tool version `1.2.0` -> `1.3.0`",
        ]
        for line in expected:
            self.assertIn("\n" + line + "\n", outcome.summary)
        kinds = ("exemption-extended", "full-run-suite-removed", "section-removed")
        details = [outcome.detail(kind)[0] for kind in kinds]
        plain = [
            f"exemption extended from {UNTIL} to {LATER}",
            f"full-run suite night ly{tick}run removed",
            "section loc removed from check.sections",
        ]
        self.assertEqual(details, plain)


class NotEvaluatedTest(ChangesCase):
    def put(self, path: str, content):
        return lambda: self.write(path, content)

    def test_reasons(self):
        def invalid(text: str) -> str:
            with self.assertRaises(ConfigError) as caught:
                validate(tomllib.loads(text))
            return f"the profile at the merge base is invalid: {caught.exception}"

        def folder() -> None:
            (self.repo / "policy/standard.txt").unlink()
            self.write("policy/standard.txt/inner.txt", STANDARD)

        def restore_folder() -> None:
            shutil.rmtree(self.repo / "policy/standard.txt")
            self.write("policy/standard.txt", STANDARD)

        names = Names("policy/critical.txt", "policy/standard.txt", "policy/exemptions.txt")
        header = malformed_header(names, "# zone four")
        schema_two = PROFILE.replace("schema = 1", "schema = 2")
        free_version = PROFILE.replace('version = "1.2.0"', 'version = "v1.2 (nightly)"')
        profile, standard = self.put("muster.toml", PROFILE), self.put("policy/standard.txt", STANDARD)
        rows = [
            ("the profile at the merge base is not valid UTF-8", "muster.toml",
             self.put("muster.toml", PROFILE.encode("ascii") + b"# \xff\n"), profile),
            ("the profile at the merge base is not TOML", "muster.toml", self.put("muster.toml", PROFILE + "[source\n"),
             profile),
            (invalid(schema_two), "muster.toml", self.put("muster.toml", schema_two), profile),
            (invalid(free_version), "muster.toml", self.put("muster.toml", free_version), profile),
            ("policy/targets.txt is missing at the merge base", "policy/targets.txt",
             lambda: (self.repo / "policy/targets.txt").unlink(), self.put("policy/targets.txt", TARGETS)),
            ("policy/standard.txt at the merge base is not valid UTF-8", "policy/standard.txt",
             self.put("policy/standard.txt", b"codec/*\n# \xff\nqueue/*\n"), standard),
            ("policy/standard.txt is not a regular file at the merge base", "policy/standard.txt",
             folder, restore_folder),
            (f"policy/critical.txt at the merge base breaks the zone grammar: {header}", "policy/critical.txt",
             self.put("policy/critical.txt", CRITICAL + "# zone four\n"), self.put("policy/critical.txt", CRITICAL)),
        ]  # fmt: skip
        for reason, changed, at_base, now in rows:
            with self.subTest(reason=reason):
                self.reset()
                at_base()
                commit = self.as_base()
                now()
                outcome = self.run_policy()
                found = outcome.flags()
                self.assertEqual(outcome.kinds(), {"policy-file-changed"})
                self.assertIn(changed, [flag["path"] for flag in outcome.env["flags"]])
                expected = {"ref": "main", "commit": commit, "evaluated": False, "reason": reason}
                self.assertEqual(outcome.changes, {**expected, "weakening": 0, "info": len(found)})
                self.assertTrue(outcome.section["verdict_text"].endswith(f"; policy changes not evaluated ({reason})"))
                head = f"Against `main` (merge-base {commit[:10]}): not evaluated (`{reason}`).\n\n"
                self.assertIn(head, outcome.summary)
                self.assertIn(f"- **policy-file-changed** `{changed}`: ", outcome.summary)
                self.assertEqual(outcome.section["verdict"], "warn")
                warnings = [line for line in outcome.out.splitlines() if line.startswith("::")]
                self.assertEqual(warnings, [f"::warning title=Policy changes::policy changes not evaluated: {reason}"])

    def test_no_profile_at_the_merge_base(self):
        self.git("rm", "-q", "--cached", "muster.toml")  # the file stays, untracked
        self.git("commit", "-q", "-m", "without a profile")
        self.git("branch", "-f", "main")
        self.append("policy/standard.txt", "# a note\n")
        outcome = self.run_policy()
        ids = [
            (fid("policy-file-changed", "muster.toml", f"+{PROFILE.count(chr(10))}/-0"), "info"),
            (fid("policy-file-changed", "policy/standard.txt", "+1/-0"), "info"),
        ]
        self.assertEqual(outcome.flags(), ids)
        reason = "no profile at the merge base"
        self.assertEqual((outcome.changes["evaluated"], outcome.changes["reason"]), (False, reason))

    def test_profile_outside_the_repository(self):
        outside = self.work / "outside.toml"
        outside.write_bytes(PROFILE.encode("ascii"))
        self.append("policy/standard.txt", "# a note\n")
        outcome = self.run_policy(config=str(outside))
        self.assertEqual(outcome.changes["reason"], "the profile is outside the repository")
        self.assertEqual(outcome.flags(), [(fid("policy-file-changed", "policy/standard.txt", "+1/-0"), "info")])

    def test_git_failure_keeps_its_message(self):
        with mock.patch.object(changes, "renames_since", side_effect=ReportError("git diff failed: boom")):
            outcome = self.run_policy()
        self.assertEqual((outcome.changes["evaluated"], outcome.changes["reason"]), (False, "git diff failed: boom"))

    def test_profile_at_the_merge_base_against_the_schema_still_names_its_files(self):
        legacy = "policy/legacy.txt"
        at_base = PROFILE.replace('sections = ["policy", "loc"]', "sections = []")
        at_base = at_base.replace('"policy/exemptions.txt"', f'"{legacy}"')
        at_base = at_base.replace('roots = ["src/main/java"]', 'roots = ["src/main/java", "lib/src"]')
        self.write("muster.toml", at_base)
        self.write(legacy, EXEMPTIONS)
        self.write("lib/src/org/example/Util.java", "class Util {}\n")
        self.as_base()
        self.write("muster.toml", PROFILE)
        whose = "of the profile at the merge base"
        refused = [
            (self.repo / legacy, f"is the policy file {legacy} {whose}"),
            (self.repo / "lib/src/out.json", f"is under the source folder lib/src {whose}"),
        ]
        for target, message in refused:
            with self.subTest(target=target.name):
                before = target.read_bytes() if target.exists() else None
                argv = ["--repo", str(self.repo), "policy", "--base", "main", "--json-out", str(target)]
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    code = cli.main(argv)
                self.assertEqual(code, 2, err.getvalue())
                self.assertIn(f"--json-out {target} {message}\n", err.getvalue())
                self.assertEqual(target.read_bytes() if target.exists() else None, before)
        self.append(legacy, "# a note\n")
        outcome = self.run_policy()
        self.assertTrue(outcome.changes["reason"].startswith("the profile at the merge base is invalid: "))
        self.assertIn((fid("policy-file-changed", legacy, "+1/-0"), "info"), outcome.flags())
        self.assertEqual(outcome.kinds(), {"policy-file-changed"})

    def test_untracked_policy_file_that_cannot_be_read_keeps_the_other_items(self):
        self.edit("muster.toml", '"policy/exemptions.txt"', '"policy/exempt-new.txt"')
        self.write("policy/exempt-new.txt", EXEMPTIONS)
        real = changes.count_file_lines

        def count(path):
            if Path(path).name == "exempt-new.txt":
                raise PermissionError(13, "no access")
            return real(path)

        with mock.patch.object(changes, "count_file_lines", side_effect=count):
            outcome = self.run_policy()
        reason = "policy/exempt-new.txt: cannot read: no access"
        self.assertEqual((outcome.changes["evaluated"], outcome.changes["reason"]), (False, reason))
        self.assertEqual(outcome.flags(), [(fid("policy-file-changed", "muster.toml", "+1/-1"), "info")])

    def test_dangling_link_as_an_untracked_policy_file(self):
        legacy = "policy/legacy.txt"  # named by the profile at the merge base, never committed
        self.edit("muster.toml", '"policy/exemptions.txt"', f'"{legacy}"')
        self.as_base()
        self.write("muster.toml", PROFILE)
        try:
            os.symlink("no-such-file.txt", self.repo / legacy)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        outcome = self.run_policy()
        reason = f"{legacy} is missing at the merge base"
        self.assertEqual((outcome.changes["evaluated"], outcome.changes["reason"]), (False, reason))
        self.assertIn((fid("policy-file-changed", legacy, "+1/-0"), "info"), outcome.flags())

    def test_unreadable_folder_only_the_merge_base_lists(self):
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions that bind the user")
        self.edit("muster.toml", 'roots = ["src/main/java"]', 'roots = ["src/main/java", "lib/src"]')
        self.write("lib/src/org/example/Util.java", "class Util {}\n")
        self.as_base()
        self.write("muster.toml", PROFILE)
        folder = self.repo / "lib/src"
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o755)
        outcome = self.run_policy()
        self.assertFalse(outcome.changes["evaluated"])
        self.assertTrue(outcome.changes["reason"].startswith(f"{changes.BASE_FOLDER}: cannot read lib/src: "))

    def test_folder_only_the_merge_base_lists_behind_a_folder_that_cannot_be_listed(self):
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions that bind the user")
        self.edit("muster.toml", 'roots = ["src/main/java"]', 'roots = ["src/main/java", "lib/src"]')
        self.write("lib/src/org/example/Util.java", "class Util {}\n")
        self.as_base()
        self.write("muster.toml", PROFILE)
        parent = self.repo / "lib"
        parent.chmod(0)
        self.addCleanup(parent.chmod, 0o755)
        outcome = self.run_policy()
        reason = outcome.changes["reason"]
        self.assertFalse(outcome.changes["evaluated"])
        self.assertTrue(reason.startswith(f"{changes.BASE_FOLDER}: cannot read lib: "), reason)
        warnings = [line for line in outcome.out.splitlines() if line.startswith("::")]
        self.assertEqual(warnings, [f"::warning title=Policy changes::policy changes not evaluated: {reason}"])

    def test_folder_only_the_merge_base_lists_as_a_link_that_cannot_be_followed(self):
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions that bind the user")
        self.edit("muster.toml", 'roots = ["src/main/java"]', 'roots = ["src/main/java", "lib/src"]')
        self.write("lib/src/org/example/Util.java", "class Util {}\n")
        self.as_base()
        self.write("muster.toml", PROFILE)
        locked = self.root / "locked"
        (locked / "inner/org/example").mkdir(parents=True)
        shutil.rmtree(self.repo / "lib/src")
        os.symlink(locked / "inner", self.repo / "lib/src", target_is_directory=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        outcome = self.run_policy()
        reason = outcome.changes["reason"]
        self.assertFalse(outcome.changes["evaluated"])
        self.assertTrue(reason.startswith(f"{changes.BASE_FOLDER}: cannot read lib/src: "), reason)
        warnings = [line for line in outcome.out.splitlines() if line.startswith("::")]
        self.assertEqual(warnings, [f"::warning title=Policy changes::policy changes not evaluated: {reason}"])

    def test_git_failure_for_one_binary_policy_file_keeps_the_other_items(self):
        self.append("policy/critical.txt", "# a note" + chr(0) + "\n")
        self.append("policy/standard.txt", "# a note\n")
        real = changes.binary_counts_since

        def count(repo, commit, path):
            if path == "policy/critical.txt":
                raise ReportError("git diff failed: synthetic")
            return real(repo, commit, path)

        with mock.patch.object(changes, "binary_counts_since", side_effect=count):
            outcome = self.run_policy()
        reason = "git diff failed: synthetic"
        self.assertEqual((outcome.changes["evaluated"], outcome.changes["reason"]), (False, reason))
        self.assertEqual(outcome.flags(), [(fid("policy-file-changed", "policy/standard.txt", "+1/-0"), "info")])

    def test_policy_file_only_the_merge_base_names_behind_a_folder_that_cannot_be_listed(self):
        if os.name == "nt" or os.geteuid() == 0:
            self.skipTest("needs POSIX permissions that bind the user")
        legacy = "legacy/exemptions.txt"
        self.edit("muster.toml", '"policy/exemptions.txt"', f'"{legacy}"')
        self.write(legacy, EXEMPTIONS)
        self.as_base()
        self.write("muster.toml", PROFILE)
        folder = self.repo / "legacy"
        folder.chmod(0o300)  # its files can be opened by name, but it cannot be listed
        self.addCleanup(folder.chmod, 0o755)
        target = self.repo / legacy
        argv = ["--repo", str(self.repo), "policy", "--base", "main", "--json-out", str(target)]
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        self.assertEqual(code, 2, err.getvalue())
        message = f"is the policy file {legacy} of the profile at the merge base"
        self.assertIn(f"--json-out {target} {message}\n", err.getvalue())
        self.assertEqual(target.read_bytes(), EXEMPTIONS.encode("ascii"))


class BaseProfileTest(ChangesCase):
    def test_profile_at_the_merge_base_without_zones(self):
        self.write("muster.toml", PROFILE.replace(ZONES, ""))
        self.as_base()
        self.write("muster.toml", PROFILE)
        self.append("policy/exemptions.txt", f"billing/Rates.java | new rates | {UNTIL}\n")
        outcome = self.run_policy()
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        self.assertEqual(outcome.kinds(), {"policy-file-changed"})

    def test_profile_named_through_a_dotted_folder(self):
        (self.repo / "sub").mkdir()
        self.append("muster.toml", FLOOR.format("0.5"))
        outcome = self.run_policy(config="sub/../muster.toml")
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        lowered = fid("threshold-loosened", "muster.toml", "coverage.floor.line", "0.8->0.5")
        self.assertEqual(outcome.flags("threshold-loosened"), [(lowered, "weakening")])
        changed = [(fid("policy-file-changed", "muster.toml", "+3/-0"), "info")]
        self.assertEqual(outcome.flags("policy-file-changed"), changed)

    def test_tool_table_added_and_removed(self):
        bare, only_sum = PROFILE.replace(TOOL, ""), PROFILE.replace(TOOL, f'[tool]\nsha256 = "{SHA}"\n\n')
        checksum = [(fid("tool-checksum-changed", "muster.toml", f"{SHA}->none"), "weakening")]
        # at the merge base, today, the subject, the checksum flags, and the detail in the Markdown
        rows = [
            ("removed", PROFILE, bare, "1.2.0->none", checksum, "tool version `1.2.0` -> none"),
            ("added", bare, PROFILE.replace(TOOL, '[tool]\nversion = "2.0.0"\n\n'), "none->2.0.0", [],
             "tool version none -> `2.0.0`"),
            ("removed without a version", only_sum, bare, "none->none", checksum, "`[tool]` removed"),
            ("added without a version", bare, only_sum, "none->none", [], "`[tool]` added"),
        ]  # fmt: skip
        for name, at_base, now, change, checksums, markdown in rows:
            with self.subTest(name=name):
                self.reset()
                self.write("muster.toml", at_base)
                self.as_base()
                self.write("muster.toml", now)
                outcome = self.run_policy()
                flag = (fid("tool-version-changed", "muster.toml", change), "info")
                found = (outcome.flags("tool-version-changed"), outcome.flags("tool-checksum-changed"))
                self.assertEqual(found, ([flag], checksums))
                self.assertEqual(outcome.changes["weakening"], len(checksums))
                self.assertIn(f"- **tool-version-changed** `muster.toml`: {markdown}\n", outcome.summary)
                self.assertEqual(outcome.detail("tool-version-changed"), [markdown.replace("`", "")])

    def test_checksum_against_the_version(self):
        other = "b" * 64

        def unversioned() -> None:  # [tool] with only its sha256 at the merge base
            self.edit("muster.toml", 'version = "1.2.0"\n', "")
            self.as_base()

        rows = [
            ("changed, same version", [(f"{SHA}->{other}", f"version 1.2.0 changed: {SHA}->{other}")], lambda: (
                self.edit("muster.toml", SHA, other))),
            ("changed with the version", [], lambda: (
                self.edit("muster.toml", SHA, other), self.edit("muster.toml", '"1.2.0"', '"1.3.0"'))),
            ("removed with the version", [(f"{SHA}->none", f"version 1.2.0 changed: {SHA}->none")], lambda: (
                self.edit("muster.toml", f'sha256 = "{SHA}"\n', ""), self.edit("muster.toml", '"1.2.0"', '"1.3.0"'))),
            ("changed, version removed", [(f"{SHA}->{other}", f"version 1.2.0 changed: {SHA}->{other}")], lambda: (
                self.edit("muster.toml", SHA, other), self.edit("muster.toml", 'version = "1.2.0"\n', ""))),
            ("changed, no version at both sides", [(f"{SHA}->{other}", f"version none changed: {SHA}->{other}")],
             lambda: (unversioned(), self.edit("muster.toml", SHA, other))),
            ("unchanged, no version at both sides", [], unversioned),
        ]  # fmt: skip
        for name, expected, change in rows:
            with self.subTest(name=name):
                self.reset()
                change()
                outcome = self.run_policy()
                flags = [(fid("tool-checksum-changed", "muster.toml", subject), "weakening") for subject, _ in expected]
                self.assertEqual(outcome.flags("tool-checksum-changed"), flags)
                details = [f"tool sha256 of {detail}" for _, detail in expected]
                self.assertEqual(outcome.detail("tool-checksum-changed"), details)

    def test_each_threshold_lowered_and_raised(self):
        # key, a lower and a higher value as TOML writes them, the default as the subject shows it,
        # and whether a lower value weakens the policy
        rows = [
            ("coverage.floor.line", "0.75", "0.85", "0.8", True),
            ("coverage.floor.branch", "0.6", "0.7", "0.65", True),
            ("coverage.delta.line", "0.75", "0.85", "0.8", True),
            ("coverage.delta.branch", "0.75", "0.85", "0.8", True),
            ("mutation.threshold", "0.55", "0.65", "0.6", True),
            ("duration.warn_s", "200", "260", "240", False),
            ("duration.error_s", "280", "320", "300", False),
            ("loc.budget_ratio", "0.5", "2", "1.0", False),
            ("loc.budget_grace_lines", "40", "60", "50", False),
            ("zones.exemption_max_days", "20", "40", "30", False),
        ]
        self.assertEqual([row[0] for row in rows], [key for key, _, _ in changes.THRESHOLDS])
        for key, low, high, default, lower_weakens in rows:
            for value, lowered in ((low, True), (high, False)):
                with self.subTest(key=key, value=value):
                    self.reset()
                    self.write("muster.toml", with_key(PROFILE, key, value))
                    outcome = self.run_policy()
                    weakening = lowered == lower_weakens
                    kind = "threshold-loosened" if weakening else "threshold-tightened"
                    flag = (fid(kind, "muster.toml", key, f"{default}->{value}"), "weakening" if weakening else "info")
                    found = [*outcome.flags("threshold-loosened"), *outcome.flags("threshold-tightened")]
                    self.assertEqual(found, [flag])
                    detail = f"{key} {'lowered' if lowered else 'raised'} from {default} to {value}"
                    self.assertEqual(outcome.detail(kind), [detail])

    def test_profile_at_the_merge_base_without_some_zone_keys(self):
        rows = [
            ("zones.critical", 'critical = "policy/critical.txt"\n', ("zone-removed",), lambda: (
                self.edit("policy/critical.txt", "# Zone 3: audit.\naudit/**\n", ""),
                self.append("policy/standard.txt", "audit/*\n"))),
            ("zones.base", f'base = "{APP}"\n', ("exemption-added", "mutation-target-added"), lambda: (
                self.append("policy/exemptions.txt", f"billing/Rates.java | new rates | {UNTIL}\n"),
                self.append("policy/targets.txt", "auth/Token.java\n"))),
        ]  # fmt: skip
        for key, line, kinds, change in rows:
            with self.subTest(key=key):
                self.reset()
                self.edit("muster.toml", line, "")
                self.as_base()
                self.write("muster.toml", PROFILE)
                change()
                outcome = self.run_policy()
                self.assertTrue(outcome.changes["evaluated"], outcome.changes)
                self.assertEqual([outcome.flags(kind) for kind in kinds], [[] for _ in kinds])

    def test_profile_named_through_a_linked_folder_and_dots(self):
        if os.name == "nt":
            self.skipTest("Windows takes the .. away before it follows a link")
        (self.repo / "configs/child").mkdir(parents=True)
        self.write("configs/muster.toml", PROFILE)
        self.as_base()
        self.append("configs/muster.toml", FLOOR.format("0.5"))
        try:
            os.symlink(self.repo / "configs/child", self.repo / "alias", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        outcome = self.run_policy(config="alias/../muster.toml")  # the system opens configs/muster.toml
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        lowered = fid("threshold-loosened", "configs/muster.toml", "coverage.floor.line", "0.8->0.5")
        self.assertEqual(outcome.flags("threshold-loosened"), [(lowered, "weakening")])
        changed = [(fid("policy-file-changed", "configs/muster.toml", "+3/-0"), "info")]
        self.assertEqual(outcome.flags("policy-file-changed"), changed)

    def test_ref_that_moved_on_after_the_fork(self):
        self.append("muster.toml", FLOOR.format("0.8"))
        fork = self.as_base()
        self.git("checkout", "-q", "-b", "upstream")
        self.edit("muster.toml", "line = 0.8", "line = 0.7")
        self.git("commit", "-q", "-am", "lower on the ref")
        self.git("checkout", "-q", "feature")
        self.edit("muster.toml", "line = 0.8", "line = 0.75")
        outcome = self.run_policy(ref="upstream")
        lowered = fid("threshold-loosened", "muster.toml", "coverage.floor.line", "0.8->0.75")
        found = (outcome.flags("threshold-loosened"), outcome.flags("threshold-tightened"))
        self.assertEqual(found, ([(lowered, "weakening")], []))
        self.assertEqual(outcome.changes["commit"], fork)
        self.assertNotEqual(self.git("rev-parse", "upstream"), fork)

    def test_profile_named_from_outside_through_the_folder_of_the_repository(self):
        self.append("muster.toml", FLOOR.format("0.5"))
        outcome = self.run_policy(config=f"../{self.top.name}/muster.toml")
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        lowered = fid("threshold-loosened", "muster.toml", "coverage.floor.line", "0.8->0.5")
        self.assertEqual(outcome.flags("threshold-loosened"), [(lowered, "weakening")])

    def test_profile_named_with_a_byte_that_is_not_utf8(self):
        if os.name == "nt":
            self.skipTest("a Windows file name is Unicode")
        name = os.fsdecode(b"muster-" + bytes([0xFF]) + b".toml")
        try:
            self.write(name, PROFILE)
        except OSError:  # a file system that takes only UTF-8 names (APFS, say)
            self.skipTest("the file system refuses the name")
        self.as_base()
        self.append(name, FLOOR.format("0.5"))
        outcome = self.run_policy(config=name)
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        lowered = fid("threshold-loosened", name, "coverage.floor.line", "0.8->0.5")
        self.assertEqual(outcome.flags("threshold-loosened"), [(lowered, "weakening")])

    def test_new_and_binary_policy_files_count_their_lines(self):
        rows = [
            ("policy/exempt-new.txt", "+1/-0", lambda: (
                self.write("policy/exempt-new.txt", EXEMPTIONS),
                self.edit("muster.toml", '"policy/exemptions.txt"', '"policy/exempt-new.txt"'))),
            ("policy/critical.txt", "+1/-0", lambda: self.append("policy/critical.txt", "# a note" + chr(0) + "\n")),
        ]  # fmt: skip
        for path, subject, change in rows:
            with self.subTest(path=path):
                self.reset()
                change()
                outcome = self.run_policy()
                self.assertIn((fid("policy-file-changed", path, subject), "info"), outcome.flags())
                self.assertEqual(outcome.kinds(), {"policy-file-changed"})


class MovedFileTest(ChangesCase):
    def move(self, tracked: bool, old: str, new: str) -> None:
        (self.repo / new).parent.mkdir(parents=True, exist_ok=True)
        if tracked:
            self.git("mv", posix_join(self.SUBFOLDER, old), posix_join(self.SUBFOLDER, new))
        else:
            os.replace(self.repo / old, self.repo / new)

    def test_critical_file_moved_into_a_standard_package(self):
        moved = f"{APP}/codec/Rates.java"
        for tracked in (True, False):
            with self.subTest(tracked=tracked):
                self.reset()
                self.move(tracked, RATES, moved)
                outcome = self.run_policy()
                left = [(fid("critical-file-left-zone", moved, "Z1->standard"), "weakening")]
                self.assertEqual(outcome.flags("critical-file-left-zone"), left)
                self.assertEqual(outcome.detail("critical-file-left-zone"), [LEFT_RATES])
                self.assertEqual(outcome.kinds(), {"critical-file-left-zone"})

    def test_renamed_exempt_file_with_the_same_date(self):
        self.move(True, TOKEN, f"{APP}/auth/Session.java")
        self.edit("policy/exemptions.txt", "auth/Token.java", "auth/Session.java")
        self.assertEqual(self.run_policy().kinds(), {"policy-file-changed"})

    def test_renamed_target_dropped_or_kept(self):
        journal = f"{APP}/billing/Journal.java"
        dropped = [(fid("mutation-target-removed", journal, "target"), "weakening")]
        rows = (("billing/Journal.java\ncodec/Parser.java\n", []), ("codec/Parser.java\n", dropped))
        for targets, expected in rows:
            with self.subTest(targets=targets):
                self.reset()
                self.move(True, LEDGER, journal)
                self.move(True, f"{TESTS}/billing/LedgerTest.java", f"{TESTS}/billing/JournalTest.java")
                self.edit("muster.toml", "billing/LedgerTest.java", "billing/JournalTest.java")
                self.write("policy/targets.txt", targets)
                outcome = self.run_policy()
                self.assertEqual((outcome.flags("mutation-target-removed"), outcome.flags("mutation-target-added")),
                                 (expected, []))  # fmt: skip
                details = [f"no longer a mutation target; moved from {LEDGER}"] if expected else []
                self.assertEqual(outcome.detail("mutation-target-removed"), details)

    def test_new_package_the_base_does_not_classify(self):
        self.write(f"{APP}/report/Summary.java", "class Summary {}\n")
        self.append("policy/standard.txt", "report/*\n")
        self.assertEqual(self.run_policy().kinds(), {"policy-file-changed"})

    def test_target_of_a_deleted_file(self):
        (self.repo / PARSER).unlink()
        (self.repo / f"{TESTS}/codec/ParserTest.java").unlink()
        self.edit("policy/targets.txt", "codec/Parser.java\n", "")
        self.assertEqual(self.run_policy().kinds(), {"policy-file-changed"})

    def test_critical_file_moved_out_of_every_folder(self):
        attic = "attic/Rates.java"  # a folder that no profile lists
        self.move(True, RATES, attic)
        outcome = self.run_policy()
        excluded = [(fid("measurement-excluded", attic, "classification+loc"), "weakening")]
        self.assertEqual(outcome.flags("measurement-excluded"), excluded)
        detail = f"left the classification, loc sets; moved from {RATES}"
        self.assertEqual(outcome.detail("measurement-excluded"), [detail])
        self.assertEqual(outcome.flags("critical-file-left-zone"), [])

    def test_renamed_file_added_to_the_targets(self):
        session = f"{APP}/auth/Session.java"
        self.move(True, TOKEN, session)
        self.move(True, f"{TESTS}/auth/TokenTest.java", f"{TESTS}/auth/SessionTest.java")
        self.edit("policy/exemptions.txt", "auth/Token.java", "auth/Session.java")
        self.append("policy/targets.txt", "auth/Session.java\n")
        outcome = self.run_policy()
        added = [(fid("mutation-target-added", session, "target"), "info")]
        self.assertEqual(outcome.flags("mutation-target-added"), added)
        self.assertEqual(outcome.detail("mutation-target-added"), [f"a new mutation target; moved from {TOKEN}"])

    def test_one_gone_file_pairs_once(self):
        codec, queue = f"{APP}/codec/Rates.java", f"{APP}/queue/Rates.java"
        left = [(fid("critical-file-left-zone", codec, "Z1->standard"), "weakening")]
        for tracked in (False, True):  # two untracked copies; a git rename and an untracked copy
            with self.subTest(tracked=tracked):
                self.reset()
                content = self.read(RATES)
                self.move(tracked, RATES, codec)
                self.write(queue, content)
                outcome = self.run_policy()
                self.assertEqual(outcome.flags("critical-file-left-zone"), left)
                self.assertEqual(outcome.detail("critical-file-left-zone"), [LEFT_RATES])

    def test_untracked_link_is_not_paired(self):
        copy = self.root / "Rates.java"
        copy.write_bytes((self.repo / RATES).read_bytes())
        (self.repo / RATES).unlink()
        try:
            os.symlink(copy, self.repo / f"{APP}/codec/Rates.java")
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        outcome = self.run_policy()
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        self.assertEqual(outcome.flags("critical-file-left-zone"), [])

    def test_test_file_moved_into_a_standard_package(self):
        # zones.base holds both trees, so that a critical glob takes the tests of a critical package as well
        tree = "*/java/org/example/app"
        self.edit("muster.toml", f'base = "{APP}"', 'base = "src"')
        critical = "".join(f"# Zone {i}: {name}.\n{tree}/{name}/**\n" for i, name in enumerate(("billing", "auth"), 1))
        self.write("policy/critical.txt", critical + f"# Zone 3: audit.\n{tree}/audit/**\n")
        main = APP.removeprefix("src/")
        self.write("policy/standard.txt", f"{main}/codec/*\n{main}/queue/*\n")
        self.write("policy/exemptions.txt", f"{main}/auth/Token.java | migration | {UNTIL}\n")
        self.write("policy/targets.txt", f"{main}/billing/Ledger.java\n{main}/codec/Parser.java\n")
        self.as_base()
        moved = f"{APP}/codec/TokenTest.java"
        self.move(True, f"{TESTS}/auth/TokenTest.java", moved)
        outcome = self.run_policy()
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        self.assertEqual((outcome.flags("critical-file-left-zone"), outcome.flags("zone-changed")), ([], []))

    def test_new_file_at_the_old_path_of_a_moved_exempt_file(self):
        session = f"{APP}/auth/Session.java"
        self.move(True, TOKEN, session)
        self.write(TOKEN, "class Token { int next; }\n")
        self.write("policy/exemptions.txt", f"auth/Token.java | new | {UNTIL}\nauth/Session.java | moved | {UNTIL}\n")
        outcome = self.run_policy()
        added = [(fid("exemption-added", TOKEN, UNTIL), "weakening")]
        self.assertEqual((outcome.flags("exemption-added"), outcome.flags("exemption-extended")), (added, []))
        self.assertEqual(outcome.detail("exemption-added"), [f"exempt until {UNTIL}"])

    def test_new_file_at_the_old_path_of_a_moved_target(self):
        journal = f"{APP}/billing/Journal.java"
        self.move(True, LEDGER, journal)
        self.write(LEDGER, "class Ledger { int next; }\n")
        self.write(f"{TESTS}/billing/JournalTest.java", "class JournalTest {}\n")
        self.write("policy/targets.txt", "billing/Journal.java\nbilling/Ledger.java\ncodec/Parser.java\n")
        outcome = self.run_policy()
        added = [(fid("mutation-target-added", LEDGER, "target"), "info")]
        found = (outcome.flags("mutation-target-added"), outcome.flags("mutation-target-removed"))
        self.assertEqual(found, (added, []))
        self.assertEqual(outcome.detail("mutation-target-added"), ["a new mutation target"])

    def test_target_path_taken_by_another_moved_file(self):
        self.git("rm", "-q", "--cached", posix_join(self.SUBFOLDER, LEDGER))
        form = f"{APP}/codec/Format.java"
        os.replace(self.repo / form, self.repo / LEDGER)  # paired by its content with its own old path
        self.write("policy/targets.txt", "codec/Parser.java\n")
        outcome = self.run_policy()
        self.assertEqual(outcome.detail("zone-changed"), [f"zone standard -> Z1; moved from {form}"])
        self.assertEqual(outcome.flags("mutation-target-removed"), [])

    def test_untracked_file_unchanged_at_its_own_path_is_not_paired(self):
        copy = f"{APP}/queue/Copy.java"  # standard, with the bytes of Rates.java
        self.write(copy, self.read(RATES))
        self.as_base()
        self.git("rm", "-q", "--cached", posix_join(self.SUBFOLDER, RATES))  # the file stays, untracked
        (self.repo / copy).unlink()
        self.edit("policy/critical.txt", "billing/**", "billing/Ledger.java")
        self.append("policy/standard.txt", "billing/*\n")
        outcome = self.run_policy()
        left = [(fid("critical-file-left-zone", RATES, "Z1->standard"), "weakening")]
        self.assertEqual(outcome.flags("critical-file-left-zone"), left)
        self.assertEqual(outcome.detail("critical-file-left-zone"), ["left zone Z1 for standard"])

    def test_zones_base_changed_without_moving_files(self):
        self.edit("muster.toml", f'base = "{APP}"', 'base = "src/main/java/org/example"')
        for name in ("critical", "standard", "exemptions", "targets"):
            lines = self.read(f"policy/{name}.txt").splitlines(keepends=True)
            self.write(f"policy/{name}.txt", "".join(line if line.startswith("#") else "app/" + line for line in lines))
        self.assertEqual(self.run_policy().kinds(), {"policy-file-changed"})


class RuleTest(ChangesCase):
    def test_file_excluded_at_the_base_now_standard_under_a_former_critical_glob(self):
        self.edit("muster.toml", INCLUDE, INCLUDE + 'exclude = ["**/billing/Rates.java"]\n')
        self.as_base()
        self.write("muster.toml", PROFILE)
        self.edit("policy/critical.txt", "billing/**", "billing/Ledger.java")
        self.append("policy/standard.txt", "billing/*\n")
        outcome = self.run_policy()
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        self.assertEqual(outcome.kinds(), {"policy-file-changed"})

    def test_folder_dropped_from_the_source_roots(self):
        util = "lib/src/org/example/Util.java"
        self.edit("muster.toml", 'roots = ["src/main/java"]', 'roots = ["src/main/java", "lib/src"]')
        self.write(util, "class Util {}\n")
        self.as_base()
        self.write("muster.toml", PROFILE)
        kept = self.run_policy()
        excluded = [(fid("measurement-excluded", util, "classification+loc"), "weakening")]
        self.assertEqual(kept.flags("measurement-excluded"), excluded)
        shutil.rmtree(self.repo / "lib")
        gone = self.run_policy()
        self.assertTrue(gone.changes["evaluated"], gone.changes)
        self.assertEqual(gone.flags("measurement-excluded"), [])

    def test_linked_test_folder_dropped_from_the_list(self):
        linked = f"{TESTS}/shared"  # listed beside its parent at the merge base, which does not follow it
        self.edit("muster.toml", 'tests = ["src/test/java"]', f'tests = ["src/test/java", "{linked}"]')
        self.as_base()
        self.write("muster.toml", PROFILE)
        target = self.root / "elsewhere"
        target.mkdir()
        (target / "CheckTest.java").write_bytes(b"class CheckTest {}\n")
        try:
            os.symlink(target, self.repo / linked, target_is_directory=True)
        except (OSError, NotImplementedError):
            if os.name != "nt":
                self.skipTest("cannot create a symbolic link here")
            __import__("_winapi").CreateJunction(str(target), str(self.repo / linked))  # needs no privilege
        outcome = self.run_policy()
        excluded = [(fid("measurement-excluded", f"{linked}/CheckTest.java", "tests+loc"), "weakening")]
        self.assertEqual(outcome.flags("measurement-excluded"), excluded)
        self.assertEqual(outcome.detail("measurement-excluded"), ["left the tests, loc sets"])

    def test_policy_file_removed_from_the_index_but_kept_on_disk(self):
        self.git("rm", "-q", "--cached", "policy/standard.txt")
        outcome = self.run_policy()
        self.assertTrue(outcome.changes["evaluated"], outcome.changes)
        self.assertEqual(outcome.flags(), [(fid("policy-file-changed", "policy/standard.txt", "+2/-2"), "info")])

    def test_skip_patterns_of_a_custom_language(self):
        language = '\n[[language]]\nname = "kotlin"\nextensions = [".kt"]\nskip_patterns = [{}]\n'
        skip, later = "@Skip\\b", "@Later\\b"
        rows = [
            ("a repeated pattern removed", f"'{skip}', '{skip}', '{later}'", PROFILE + language.format(f"'{later}'"),
             [skip]),
            ("the language removed", f"'{skip}', '{later}'", PROFILE, [later, skip]),
        ]  # fmt: skip
        for name, at_base, now, removed in rows:
            with self.subTest(name=name):
                self.reset()
                self.write("muster.toml", PROFILE + language.format(at_base))
                self.as_base()
                self.write("muster.toml", now)
                outcome = self.run_policy()
                flags = [fid("skip-pattern-removed", "muster.toml", "kotlin", pattern) for pattern in removed]
                self.assertEqual(outcome.flags("skip-pattern-removed"), [(flag, "weakening") for flag in flags])


def posix_join(folder: str, path: str) -> str:
    return f"{folder}/{path}" if folder else path


class SubfolderTest(MovedFileTest):
    """The profile in a subfolder of the git work tree: git's paths are taken relative to it."""

    SUBFOLDER = "service"

    def test_threshold_and_moves(self):
        self.append("muster.toml", FLOOR.format("0.5"))
        self.move(False, RATES, f"{APP}/codec/Rates.java")
        outcome = self.run_policy()
        self.assertEqual(outcome.kinds(), {"critical-file-left-zone", "threshold-loosened", "policy-file-changed"})
        self.assertEqual(outcome.detail("critical-file-left-zone"), [LEFT_RATES])


class VersionSkewTest(ChangesCase):
    def test_after_the_policy_changes_and_not_one_of_them(self):
        self.append("muster.toml", FLOOR.format("0.5"))
        skew = (fid("tool-version-skew", "muster.toml", "1.2.0->1.3.0"), "info")
        for ref in ("main", "no-such-ref"):
            with self.subTest(ref=ref):
                same, other = self.run_policy(ref=ref), self.run_policy(ref=ref, running="1.3.0")
                self.assertEqual(other.flags(), [*same.flags(), skew])
                self.assertEqual(other.section, same.section)
                line = "**Version**: muster `1.3.0` runs, but the profile pins `1.2.0`."
                self.assertEqual(other.summary, f"{same.summary}{line}\n\n")

    def test_profile_outside_the_repository_has_no_path(self):
        outside = self.work / "outside.toml"
        outside.write_bytes(PROFILE.encode("ascii"))
        flag = self.run_policy(config=str(outside), running="1.3.0").env["flags"][-1]
        self.assertEqual((flag["id"], flag["path"]), ("tool-version-skew::1.2.0->1.3.0#1", None))


class SideSetsTest(ChangesCase):
    def test_current_side_matches_the_walked_sets(self):
        extra = 'exclude = ["**/codec/Format.java"]\ngenerated = ["**/gen/**"]\n'
        self.edit("muster.toml", INCLUDE, 'include = ["**/*.java", "**/*.txt"]\n' + extra)
        self.append("muster.toml", '\n[loc]\nexclude = ["**/queue/**"]\n')
        self.write(f"{APP}/gen/Made.java", "class Made {}\n")
        self.write(f"{TESTS}/gen/MadeTest.java", "class MadeTest {}\n")
        self.write(f"{TESTS}/notes.md", "notes\n")
        self.write(f"{APP}/codec/notes.txt", "notes\n")
        cfg = load(self.repo)
        checked = check_policy(argparse.Namespace(), cfg, TODAY)
        walked = sorted({*checked.sets.walked_sources, *checked.sets.walked_tests})
        self.assertEqual([path for path in walked if changes.in_classification(cfg, path)], checked.sets.sources)
        self.assertEqual({path for path in walked if changes.in_tests(cfg, path)}, checked.sets.tests)
        self.assertEqual([path for path in walked if in_loc_set(cfg, path)], loc_set(cfg).files)
        self.assertNotIn(f"{APP}/codec/Format.java", checked.sets.sources)

    def test_profile_without_a_source_table_has_empty_sets(self):
        cfg = Config(self.repo, self.repo / "muster.toml", {"schema": 1})
        for name, member, _ in changes.SETS:
            with self.subTest(name=name):
                self.assertFalse(member(cfg, LEDGER))

    def test_base_inputs_read_nothing_without_a_merge_base(self):
        cfg = load(self.repo)
        with mock.patch.object(changes, "blob_at") as blob_at:
            for args in (argparse.Namespace(base=None), argparse.Namespace(base="main", base_commit=None)):
                self.assertEqual(changes.base_inputs(args, cfg), ([], []))
        blob_at.assert_not_called()


if __name__ == "__main__":
    unittest.main()
