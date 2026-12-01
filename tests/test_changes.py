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
from muster.config import Config, ConfigError, load, validate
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
        self.git("init", "-q", "-b", "main")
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

    def run_policy(self, ref: str = "main", config: str | None = None) -> Outcome:
        json_out, summary = self.work / "out.json", self.work / "summary.md"
        json_out.unlink(missing_ok=True)
        summary.unlink(missing_ok=True)
        argv = ["--repo", str(self.repo), *(["--config", config] if config else []), "policy", "--base", ref]
        argv += ["--json-out", str(json_out), "--summary-file", str(summary)]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        env = json.loads(json_out.read_bytes().decode("ascii"))
        return Outcome(code, out.getvalue(), err.getvalue(), env, summary.read_bytes().decode("utf-8"))


class KindTest(ChangesCase):
    def test_each_kind_with_its_id_and_severity(self):
        profile, critical, standard = "muster.toml", "policy/critical.txt", "policy/standard.txt"
        exemptions, targets = "policy/exemptions.txt", "policy/targets.txt"
        generated = INCLUDE + 'generated = ["**/queue/**"]\n'
        rows = [
            ("critical-file-left-zone", "weakening", LEDGER, ("Z1->standard",), lambda: (
                self.edit(critical, "billing/**", "billing/Rates.java"), self.append(standard, "billing/*\n"))),
            ("measurement-excluded", "weakening", WORKER, ("classification+loc",), lambda: (
                self.edit(profile, INCLUDE, generated), self.edit(standard, "queue/*\n", ""))),
            ("exemption-added", "weakening", RATES, (UNTIL,), lambda: (
                self.append(exemptions, f"billing/Rates.java | new rates | {UNTIL}\n"))),
            ("exemption-extended", "weakening", TOKEN, (f"{UNTIL}->{LATER}",), lambda: (
                self.edit(exemptions, UNTIL, LATER))),
            ("zone-removed", "weakening", critical, ("Z3",), lambda: (
                self.edit(critical, "# Zone 3: audit.\naudit/**\n", ""), self.append(standard, "audit/*\n"))),
            ("mutation-target-removed", "weakening", PARSER, ("target",), lambda: (
                self.edit(targets, "codec/Parser.java\n", ""))),
            ("threshold-lowered", "weakening", profile, ("coverage.floor.line", "0.8->0.5"), lambda: (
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
            ("tool-version-changed", "info", profile, ("1.2.0->1.3.0",), lambda: (
                self.edit(profile, 'version = "1.2.0"', 'version = "1.3.0"'))),
        ]  # fmt: skip
        self.assertEqual([row[:2] for row in rows], list(changes.KINDS))
        for kind, severity, path, subject, change in rows:
            with self.subTest(kind=kind):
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
            fid("threshold-lowered", "muster.toml", "coverage.floor.line", "0.8->0.5"),
            fid("policy-file-changed", "muster.toml", "+3/-0"),
            fid("policy-file-changed", "policy/critical.txt", "+1/-1"),
            fid("policy-file-changed", "policy/exemptions.txt", "+1/-0"),
            fid("zone-changed", TOKEN, "Z2->Z1"),
        ]
        self.assertEqual([flag_id for flag_id, _ in outcome.flags()], ids)
        commit = self.first
        expected = {"ref": "main", "commit": commit, "evaluated": True, "reason": None, "weakening": 2, "info": 4}
        self.assertEqual(outcome.changes, expected)
        warning = "::warning title=Policy changes::2 weakening change(s): exemption-added 1, threshold-lowered 1"
        self.assertEqual([line for line in outcome.out.splitlines() if line.startswith("::")], [warning])
        self.assertEqual(outcome.section["verdict"], "warn")
        self.assertTrue(outcome.section["verdict_text"].endswith("; policy changes: 2 weakening, 4 info"))
        subsection = (
            f"### Policy changes\n\nAgainst `main` (merge-base {commit[:10]}): 2 weakening, 4 info.\n\n"
            f"- **exemption-added** `{RATES}`: exempt until {UNTIL}\n"
            "- **threshold-lowered** `muster.toml`: coverage.floor.line lowered from 0.8 to 0.5\n"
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
        self.assertIn(items[-1] + "\n(+2 more)\n", outcome.summary)
        first = "- **known-variation-added** `muster.toml`: known variation `Ledger.post:1:MathMutator` added"
        self.assertEqual(items[0], first)

    def test_verdict_suffix(self):
        evaluated = "; policy changes: 0 weakening, 0 info"
        plain = self.run_policy().section["verdict_text"]
        self.assertTrue(plain.endswith(evaluated), plain)
        reason = "no merge-base with no-such-ref"
        outcome = self.run_policy(ref="no-such-ref")
        verdict = plain.replace(evaluated, f"; policy changes not evaluated ({reason})")
        self.assertEqual((outcome.section["verdict_text"], outcome.out), (verdict, verdict + "\n"))
        self.assertIn(f"### Policy changes\n\nAgainst `no-such-ref`: not evaluated (`{reason}`).\n", outcome.summary)
        expected = {"ref": "no-such-ref", "commit": None, "evaluated": False, "reason": reason}
        state = (outcome.changes, outcome.env["flags"], outcome.section["verdict"])
        self.assertEqual(state, ({**expected, "weakening": 0, "info": 0}, [], "pass"))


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
        profile, standard = self.put("muster.toml", PROFILE), self.put("policy/standard.txt", STANDARD)
        rows = [
            ("the profile at the merge base is not valid UTF-8", "muster.toml",
             self.put("muster.toml", PROFILE.encode("ascii") + b"# \xff\n"), profile),
            ("the profile at the merge base is not TOML", "muster.toml", self.put("muster.toml", PROFILE + "[source\n"),
             profile),
            (invalid(schema_two), "muster.toml", self.put("muster.toml", schema_two), profile),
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
                self.assertEqual(outcome.section["verdict"], "pass")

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
        lowered = fid("threshold-lowered", "muster.toml", "coverage.floor.line", "0.8->0.5")
        self.assertEqual(outcome.flags("threshold-lowered"), [(lowered, "weakening")])
        changed = [(fid("policy-file-changed", "muster.toml", "+3/-0"), "info")]
        self.assertEqual(outcome.flags("policy-file-changed"), changed)

    def test_tool_table_added_and_removed(self):
        self.write("muster.toml", PROFILE.replace(TOOL, ""))
        removed = self.run_policy()
        self.as_base()
        self.write("muster.toml", PROFILE.replace(TOOL, '[tool]\nversion = "2.0.0"\n\n'))
        added = self.run_policy()
        for outcome, change in ((removed, "1.2.0->none"), (added, "none->2.0.0")):
            flag = (fid("tool-version-changed", "muster.toml", change), "info")
            self.assertEqual((outcome.flags("tool-version-changed"), outcome.changes["weakening"]), ([flag], 0))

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
        if tracked:
            self.git("mv", posix_join(self.SUBFOLDER, old), posix_join(self.SUBFOLDER, new))
        else:
            (self.repo / new).parent.mkdir(parents=True, exist_ok=True)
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

    def test_zones_base_changed_without_moving_files(self):
        self.edit("muster.toml", f'base = "{APP}"', 'base = "src/main/java/org/example"')
        for name in ("critical", "standard", "exemptions", "targets"):
            lines = self.read(f"policy/{name}.txt").splitlines(keepends=True)
            self.write(f"policy/{name}.txt", "".join(line if line.startswith("#") else "app/" + line for line in lines))
        self.assertEqual(self.run_policy().kinds(), {"policy-file-changed"})


def posix_join(folder: str, path: str) -> str:
    return f"{folder}/{path}" if folder else path


class SubfolderTest(MovedFileTest):
    """The profile in a subfolder of the git work tree: git's paths are taken relative to it."""

    SUBFOLDER = "service"

    def test_threshold_and_moves(self):
        self.append("muster.toml", FLOOR.format("0.5"))
        self.move(False, RATES, f"{APP}/codec/Rates.java")
        outcome = self.run_policy()
        self.assertEqual(outcome.kinds(), {"critical-file-left-zone", "threshold-lowered", "policy-file-changed"})
        self.assertEqual(outcome.detail("critical-file-left-zone"), [LEFT_RATES])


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
        for name, member in changes.SETS:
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
