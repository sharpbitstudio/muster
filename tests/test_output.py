"""Tests of muster.report and muster.flags: annotations, the verdict state, the Markdown summary,
the JSON envelope and its flags.

Non-ASCII and control characters are written as escapes.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from muster import __version__, changes, report
from muster.config import ConfigError, validate
from muster.flags import KINDS, Flag, encode, identity, with_ids
from muster.report import (
    Report,
    cap_markdown,
    cell_span,
    code_span,
    envelope,
    escape_data,
    escape_property,
    has_control,
    json_text,
    md_path,
    one_line,
    percent_digits,
    shown_names,
    write_json,
    write_markdown,
)

NOTICE = "\n\n_Report truncated: the step summary is capped at ~900 KiB._\n"
NOTICE_BYTES = len(NOTICE.encode("utf-8"))
E_ACUTE = "\u00e9"  # two bytes in UTF-8
LONG_LINE = "z" * 100 + "\n"  # longer than the notice, so a small budget truncates


class EscapeDataTest(unittest.TestCase):
    def test_plain_text_unchanged(self):
        self.assertEqual(escape_data("all tests passed: 3, skipped 0"), "all tests passed: 3, skipped 0")

    def test_percent_and_line_breaks(self):
        self.assertEqual(escape_data("100%\r\nnext\n"), "100%25%0D%0Anext%0A")

    def test_percent_escaped_first(self):
        self.assertEqual(escape_data("%0A"), "%250A")


class EscapePropertyTest(unittest.TestCase):
    def test_colon_and_comma(self):
        self.assertEqual(escape_property("coverage: line, branch"), "coverage%3A line%2C branch")

    def test_data_escapes_included(self):
        self.assertEqual(escape_property("50%\n:"), "50%25%0A%3A")


class OneLineTest(unittest.TestCase):
    def test_whitespace_runs_collapse(self):
        self.assertEqual(one_line("  first \t second\n\nthird\r\n"), "first second third")

    def test_empty(self):
        self.assertEqual(one_line(" \n "), "")


class MdPathTest(unittest.TestCase):
    def test_wraps_in_code_span(self):
        self.assertEqual(md_path("org/example/app/Main.java"), "`org/example/app/Main.java`")

    def test_backtick_becomes_quote(self):
        self.assertEqual(md_path("a`b``c"), "`a'b''c`")


class CodeSpanTest(unittest.TestCase):
    def test_blank_text_is_a_span_of_one_space(self):
        for text in ("", " ", "\t\r\n "):
            with self.subTest(text=text):
                self.assertEqual(code_span(text), "` `")

    def test_backtick_and_line_break_as_md_path_and_one_line(self):
        text = " run `all`\n  tests\r\n"
        self.assertEqual(code_span(text), "`run 'all' tests`")
        self.assertEqual(code_span(text), md_path(one_line(text)))


class CellSpanTest(unittest.TestCase):
    def test_pipe_is_escaped(self):
        self.assertEqual(cell_span("left|right\n|"), "`left\\|right \\|`")
        self.assertEqual(cell_span(" "), "` `")


class ShownNamesTest(unittest.TestCase):
    NAMES = [f"name{i}" for i in range(11)]

    def test_more_only_past_the_cap(self):
        self.assertEqual(shown_names(self.NAMES[:10]), ", ".join(self.NAMES[:10]))
        self.assertEqual(shown_names(self.NAMES), ", ".join(self.NAMES[:10]) + " (+1 more)")
        self.assertEqual(shown_names([]), "")

    def test_custom_cap_and_separator(self):
        self.assertEqual(shown_names(self.NAMES[:3], cap=3, sep="; "), "name0; name1; name2")
        self.assertEqual(shown_names(self.NAMES[:5], cap=2, sep="; "), "name0; name1 (+3 more)")


class HasControlTest(unittest.TestCase):
    def test_c0_del_and_c1(self):
        for code in (0x00, 0x09, 0x0A, 0x1F, 0x7F, 0x80, 0x85, 0x9F):
            with self.subTest(code=hex(code)):
                self.assertTrue(has_control("text" + chr(code) + "more"))

    def test_other_characters(self):
        for text in ("", "plain text", chr(0xA0), chr(0xE9), chr(0x200B)):
            with self.subTest(text=text):
                self.assertFalse(has_control(text))

    def test_line_separator_is_a_control_only_for_the_profile(self):
        self.assertFalse(has_control(chr(0x2028)))
        with self.assertRaises(ConfigError) as ctx:
            validate({"zones": {"base": "app/" + chr(0x2028)}})
        self.assertIn("has a control character", str(ctx.exception))


class PercentDigitsTest(unittest.TestCase):
    def test_number_as_the_profile_gives_it(self):
        cases = ((0.8, "80"), (0.07, "7"), (0.825, "82.5"), (1, "100"), (1.0, "100"), (0, "0"), (-0.0, "0"))
        for fraction, text in cases:
            with self.subTest(fraction=fraction):
                self.assertEqual(percent_digits(fraction), text)

    def test_never_rounded(self):
        self.assertEqual(percent_digits(0.800000000001), "80.0000000001")
        self.assertEqual(percent_digits(0.123456789012345), "12.3456789012345")


class CapMarkdownTest(unittest.TestCase):
    def test_under_budget_unchanged(self):
        self.assertEqual(cap_markdown("one\ntwo\n", 100), "one\ntwo\n")

    def test_exactly_at_budget_unchanged(self):
        text = "x" * 10 + "\n"
        self.assertEqual(cap_markdown(text, len(text)), text)

    def test_over_budget_cut_at_line_end(self):
        text = "first\nsecond\n" + LONG_LINE
        budget = NOTICE_BYTES + len("first\nsec")
        out = cap_markdown(text, budget)
        self.assertEqual(out, "first\n" + NOTICE)
        self.assertLessEqual(len(out.encode("utf-8")), budget)

    def test_no_line_end_in_kept_part(self):
        self.assertEqual(cap_markdown("x" * 200, NOTICE_BYTES + 5), NOTICE)

    def test_budget_below_notice(self):
        self.assertEqual(cap_markdown("x" * 200, 3), NOTICE)

    def test_cut_inside_multi_byte_character(self):
        text = "ab\n" + E_ACUTE * 4 + "\n" + "z" * 100
        keep = len("ab\n".encode("utf-8")) + 1  # one byte into the first two-byte character
        out = cap_markdown(text, NOTICE_BYTES + keep)
        self.assertEqual(out, "ab\n" + NOTICE)

    def test_multi_byte_line_kept_whole(self):
        line = E_ACUTE * 4 + "\n"
        text = line + "z" * 100
        out = cap_markdown(text, NOTICE_BYTES + len(line.encode("utf-8")))
        self.assertEqual(out, line + NOTICE)

    def test_budget_counts_bytes_not_characters(self):
        text = E_ACUTE * 10 + "\n"
        self.assertEqual(cap_markdown(text, 21), text)  # 11 characters, 21 bytes
        self.assertEqual(cap_markdown(text, 20), NOTICE)


class WriteMarkdownTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_creates_parent_folders(self):
        path = self.root / "nested" / "deeper" / "summary.md"
        write_markdown(path, "# Title\n")
        self.assertEqual(path.read_bytes(), b"# Title\n")

    def test_appends_by_default(self):
        path = self.root / "summary.md"
        write_markdown(path, "one\n")
        write_markdown(path, "two\n")
        self.assertEqual(path.read_bytes(), b"one\ntwo\n")

    def test_overwrite(self):
        path = self.root / "summary.md"
        path.write_bytes(b"old content\n")
        write_markdown(path, "new\n", append=False)
        self.assertEqual(path.read_bytes(), b"new\n")

    def test_writes_lf_line_ends(self):
        path = self.root / "summary.md"
        write_markdown(path, "one\ntwo\n")
        self.assertNotIn(b"\r", path.read_bytes())

    def test_cap_counts_bytes_already_in_file(self):
        path = self.root / "summary.md"
        existing = b"y" * 50 + b"\n"
        path.write_bytes(existing)
        text = "first\nsecond\n" + LONG_LINE
        cap = len(existing) + NOTICE_BYTES + len("first\nsec")
        with mock.patch.object(report, "SUMMARY_CAP_BYTES", cap):
            write_markdown(path, text)
        self.assertEqual(path.read_bytes(), existing + ("first\n" + NOTICE).encode("utf-8"))

    def test_overwrite_ignores_existing_size(self):
        path = self.root / "summary.md"
        path.write_bytes(b"y" * 500)
        text = "first\nsecond\n"
        with mock.patch.object(report, "SUMMARY_CAP_BYTES", NOTICE_BYTES + len(text)):
            write_markdown(path, text, append=False)
        self.assertEqual(path.read_bytes(), text.encode("utf-8"))

    def test_reserve_is_kept_free_under_the_cap(self):
        path = self.root / "summary.md"
        existing = b"y" * 50 + b"\n"
        text = "first\nsecond\n" + LONG_LINE
        for reserve in (0, 30):
            with self.subTest(reserve=reserve):
                path.write_bytes(existing)
                cap = len(existing) + reserve + NOTICE_BYTES + len("first\nsec")
                with mock.patch.object(report, "SUMMARY_CAP_BYTES", cap):
                    self.assertTrue(write_markdown(path, text, reserve=reserve))
                self.assertEqual(path.read_bytes(), existing + ("first\n" + NOTICE).encode("utf-8"))
                self.assertLessEqual(len(path.read_bytes()), cap - reserve)
        with mock.patch.object(report, "SUMMARY_CAP_BYTES", len(existing) + 30 + len(text)):
            self.assertFalse(write_markdown(path, text, append=False, reserve=30))
        self.assertEqual(path.read_bytes(), text.encode("utf-8"))

    def test_uncapped_text_is_written_whole(self):
        path = self.root / "summary.md"
        path.write_bytes(b"y" * 500)
        with mock.patch.object(report, "SUMMARY_CAP_BYTES", 100):
            self.assertFalse(write_markdown(path, "muster: PASSED\n", reserve=50, capped=False))
        self.assertEqual(path.read_bytes(), b"y" * 500 + b"muster: PASSED\n")
        self.assertGreater(report.FINAL_LINE_RESERVE, NOTICE_BYTES + len("\nmuster: PASSED\n"))


class ReportAnnotateTest(unittest.TestCase):
    def test_format_and_escapes(self):
        rep = Report("coverage")
        rep.annotate("notice", "zone: core, delta", "50%\nmore")
        self.assertEqual(rep.annotations, ["::notice title=zone%3A core%2C delta::50%25%0Amore"])

    def test_keeps_order(self):
        rep = Report("coverage")
        rep.annotate("notice", "first", "one")
        rep.annotate("warning", "second", "two")
        self.assertEqual(rep.annotations, ["::notice title=first::one", "::warning title=second::two"])


class ReportViolatedTest(unittest.TestCase):
    def test_warning_without_strict(self):
        rep = Report("coverage")
        rep.violated("Floor", "below")
        self.assertTrue(rep.violation)
        self.assertFalse(rep.error)
        self.assertEqual(rep.annotations, ["::warning title=Floor::below"])

    def test_error_under_strict(self):
        rep = Report("coverage", strict=True)
        rep.violated("Floor", "below")
        self.assertTrue(rep.violation)
        self.assertEqual(rep.annotations, ["::error title=Floor::below"])

    def test_fail_on_error_does_not_raise_level(self):
        rep = Report("coverage", fail_on_error=True)
        rep.violated("Floor", "below")
        self.assertEqual(rep.annotations, ["::warning title=Floor::below"])


class ReportErroredTest(unittest.TestCase):
    def test_warning_and_no_violation_without_strict(self):
        rep = Report("coverage")
        rep.errored("Input", "missing")
        self.assertTrue(rep.error)
        self.assertFalse(rep.violation)
        self.assertEqual(rep.annotations, ["::warning title=Input::missing"])

    def test_error_and_violation_under_strict(self):
        rep = Report("coverage", strict=True)
        rep.errored("Input", "missing")
        self.assertTrue(rep.error)
        self.assertTrue(rep.violation)
        self.assertEqual(rep.annotations, ["::error title=Input::missing"])

    def test_fail_on_error_gives_error_without_violation(self):
        rep = Report("coverage", fail_on_error=True)
        rep.errored("Input", "missing")
        self.assertTrue(rep.error)
        self.assertFalse(rep.violation)
        self.assertEqual(rep.annotations, ["::error title=Input::missing"])

    def test_keeps_earlier_violation(self):
        rep = Report("coverage")
        rep.violated("Floor", "below")
        rep.errored("Input", "missing")
        self.assertTrue(rep.violation)


class ReportListsTest(unittest.TestCase):
    def test_violated_keeps_messages(self):
        rep = Report("coverage")
        rep.violated("Floor", "line below")
        rep.violated("Delta", "branch below")
        self.assertEqual(rep.violations, ["line below", "branch below"])
        self.assertEqual(rep.errors, [])

    def test_errored_keeps_messages(self):
        rep = Report("coverage", strict=True)
        rep.errored("Input", "missing report")
        self.assertEqual(rep.errors, ["missing report"])
        self.assertEqual(rep.violations, [])

    def test_warned_only_by_warning_or_error_annotations(self):
        rep = Report("coverage")
        rep.annotate("notice", "Info", "fine")
        self.assertFalse(rep.warned)
        rep.annotate("warning", "Slow", "close to the budget")
        self.assertTrue(rep.warned)

    def test_evaluated_by_default(self):
        self.assertTrue(Report("coverage").evaluated)


class SectionVerdictTest(unittest.TestCase):
    def test_errors_give_error(self):
        rep = Report("coverage")
        rep.errored("Input", "missing")
        self.assertEqual(rep.section_verdict(), "error")

    def test_exit_two_or_three_gives_error(self):
        for code in (2, 3):
            with self.subTest(code=code):
                self.assertEqual(Report("coverage").section_verdict(code), "error")

    def test_errors_win_over_not_evaluated(self):
        rep = Report("coverage", evaluated=False)
        rep.errored("Input", "missing")
        self.assertEqual(rep.section_verdict(), "error")

    def test_not_evaluated(self):
        self.assertEqual(Report("coverage", evaluated=False).section_verdict(), "not-evaluated")

    def test_not_evaluated_wins_over_a_strict_violation(self):
        rep = Report("coverage", strict=True, evaluated=False)
        rep.violated("Delta", "no merge base")
        self.assertEqual(rep.section_verdict(), "not-evaluated")
        self.assertTrue(rep.violation)

    def test_strict_violation_fails(self):
        rep = Report("coverage", strict=True)
        rep.violated("Floor", "below")
        self.assertEqual(rep.section_verdict(), "fail")

    def test_violation_without_strict_warns(self):
        rep = Report("coverage")
        rep.violated("Floor", "below")
        self.assertEqual(rep.section_verdict(), "warn")

    def test_warning_annotation_warns(self):
        rep = Report("duration", strict=True)
        rep.annotate("warning", "Duration", "above the warning threshold")
        self.assertFalse(rep.violation)
        self.assertEqual(rep.section_verdict(), "warn")

    def test_error_annotation_warns(self):
        rep = Report("duration")
        rep.annotate("error", "Duration", "above the error threshold")
        self.assertEqual(rep.section_verdict(), "warn")

    def test_notice_annotation_passes(self):
        rep = Report("loc")
        rep.annotate("notice", "Budget", "within budget")
        self.assertEqual(rep.section_verdict(), "pass")

    def test_pass(self):
        self.assertEqual(Report("coverage").section_verdict(0), "pass")
        self.assertEqual(Report("coverage").section_verdict(1), "pass")


class SectionTest(unittest.TestCase):
    def test_shape(self):
        rep = Report("coverage", strict=True, verdict="coverage: FAIL", data={"line": 0.5})
        rep.violated("Floor", "line 50% below 80%")
        self.assertEqual(
            rep.section(),
            {
                "name": "coverage",
                "strict": True,
                "violation": True,
                "verdict": "fail",
                "verdict_text": "coverage: FAIL",
                "violations": ["line 50% below 80%"],
                "errors": [],
                "data": {"line": 0.5},
            },
        )

    def test_exit_code_reaches_the_verdict(self):
        self.assertEqual(Report("coverage").section(3)["verdict"], "error")

    def test_own_code_wins_over_the_code_of_the_run(self):
        self.assertEqual(Report("loc", code=0).section(2)["verdict"], "pass")
        self.assertEqual(Report("loc", code=3).section(0)["verdict"], "error")


def section(name: str, verdict: str) -> Report:
    """A Report whose state gives the wanted verdict."""
    rep = Report(name, strict=verdict == "fail", evaluated=verdict != "not-evaluated")
    if verdict in ("fail", "warn"):
        rep.violated("Gate", "below")
    elif verdict == "error":
        rep.errored("Input", "missing")
    return rep


class EnvelopeTest(unittest.TestCase):
    def test_shape_without_sections(self):
        self.assertEqual(
            envelope("version", exit_code=0),
            {
                "schema_version": 1,
                "tool": {"name": "muster", "version": __version__},
                "command": "version",
                "commit": None,
                "base": None,
                "verdict": "pass",
                "exit_code": 0,
                "error": None,
                "sections": [],
                "flags": [],
            },
        )

    def test_commit_sections_and_error(self):
        rep = section("coverage", "warn")
        env = envelope("coverage", exit_code=2, commit="ab" * 20, sections=[rep], error=("config", "bad key"))
        self.assertEqual(env["commit"], "ab" * 20)
        self.assertEqual(env["error"], {"kind": "config", "message": "bad key"})
        self.assertEqual(env["verdict"], "error")
        self.assertEqual(env["sections"], [rep.section(2)])
        self.assertEqual(env["sections"][0]["verdict"], "error")

    def test_single_section_verdict(self):
        for verdict in ("pass", "warn", "fail", "not-evaluated", "error"):
            with self.subTest(verdict=verdict):
                env = envelope("coverage", exit_code=0, sections=[section("coverage", verdict)])
                self.assertEqual(env["verdict"], verdict)

    def test_worst_of_several_sections(self):
        order = ["pass", "not-evaluated", "warn", "fail", "error"]
        for i, worse in enumerate(order):
            for better in order[:i]:
                with self.subTest(worse=worse, better=better):
                    sections = [section("loc", better), section("coverage", worse), section("tests", better)]
                    self.assertEqual(envelope("check", exit_code=0, sections=sections)["verdict"], worse)

    def test_exit_two_or_three_is_error(self):
        for code in (2, 3):
            with self.subTest(code=code):
                self.assertEqual(envelope("version", exit_code=code)["verdict"], "error")

    def test_own_code_of_each_section(self):
        ran, failed = section("loc", "warn"), Report("tests", code=2)
        ran.code = 0
        env = envelope("check", exit_code=2, sections=[ran, failed], error=("config", "tests: missing key"))
        self.assertEqual([item["verdict"] for item in env["sections"]], ["warn", "error"])
        self.assertEqual(env["verdict"], "error")
        single = envelope("loc", exit_code=2, sections=[section("loc", "warn")])
        self.assertEqual(single["sections"][0]["verdict"], "error")

    def test_error_set_is_error(self):
        env = envelope("coverage", exit_code=0, sections=[section("coverage", "pass")], error=("usage", "x"))
        self.assertEqual(env["verdict"], "error")


def flagged(section: str, kind: str, path: str | None, *subject: str) -> Flag:
    return Flag(kind, KINDS[kind], section, path, subject, f"{kind} in {section}")


class FlagRecordTest(unittest.TestCase):
    def test_kinds_of_every_section(self):
        others = {"skip-marker": "weakening", "test-count-drop": "weakening", "skipped-rise": "weakening"}
        self.assertEqual(KINDS, changes.SEVERITY | others | {"budget": "info", "tool-version-skew": "info"})

    def test_kind_and_severity_are_those_of_the_list(self):
        for kind, severity in (("budget", "weakening"), ("skip-marker", "info"), ("budget", ""), ("Budget", "info")):
            with self.subTest(kind=kind, severity=severity), self.assertRaises(ValueError):
                Flag(kind, severity, "loc", None, ("abc",), "a flag")

    def test_subject_is_a_non_empty_tuple_of_str(self):
        self.assertEqual(Flag("budget", "info", "loc", None, ("abc",), "one").subject, ("abc",))
        for subject in ("abc", ["abc"], ("abc", 7), (None,), ()):
            with self.subTest(subject=subject), self.assertRaises(TypeError):
                Flag("budget", "info", "loc", None, subject, "a flag")

    def test_detail_is_one_line(self):
        self.assertEqual(Flag("budget", "info", "loc", None, ("abc",), "one plain line").detail, "one plain line")
        for detail in ("first\nsecond", "a\r", "first" + chr(0x2028) + "second"):
            with self.subTest(detail=detail), self.assertRaises(ValueError):
                Flag("budget", "info", "loc", None, ("abc",), detail)

    def test_encode(self):
        cases = {"%": "%25", ":": "%3A", "#": "%23", "%3A": "%253A", "a:b#c%d": "a%3Ab%23c%25d", "src/app": "src/app"}
        for part, expected in cases.items():
            with self.subTest(part=part):
                self.assertEqual(encode(part), expected)

    def test_identity_keeps_compound_subjects_apart(self):
        one = flagged("policy", "skip-pattern-removed", "muster.toml", "java:aux", "marker")
        two = flagged("policy", "skip-pattern-removed", "muster.toml", "java", "aux:marker")
        self.assertEqual(identity(one), "skip-pattern-removed:muster.toml:java%3Aaux:marker")
        self.assertEqual(identity(two), "skip-pattern-removed:muster.toml:java:aux%3Amarker")
        odd = flagged("tests", "skip-marker", "src/odd:name#1.py", "abc")
        self.assertEqual(identity(odd), "skip-marker:src/odd%3Aname%231.py:abc")
        self.assertEqual(identity(flagged("tests", "test-count-drop", None, "9->7")), "test-count-drop::9->7")

    def test_ids_count_each_identity_in_the_list(self):
        flags = [
            flagged("tests", "skip-marker", "src/app.py", "abc"),
            flagged("tests", "skip-marker", "src/app.py", "def"),
            flagged("tests", "skip-marker", "src/app.py", "abc"),
            flagged("policy", "skip-marker", "src/app.py", "abc"),
        ]
        items = with_ids(flags)
        ids = [item["id"] for item in items]
        self.assertEqual(
            ids,
            [
                "skip-marker:src/app.py:abc#1",
                "skip-marker:src/app.py:def#1",
                "skip-marker:src/app.py:abc#2",
                "skip-marker:src/app.py:abc#3",
            ],
        )
        self.assertEqual(
            items[3],
            {
                "id": "skip-marker:src/app.py:abc#3",
                "kind": "skip-marker",
                "severity": "weakening",
                "section": "policy",
                "path": "src/app.py",
                "detail": "skip-marker in policy",
            },
        )
        self.assertIsNone(with_ids([flagged("loc", "budget", None, "1/2")])[0]["path"])
        self.assertEqual(with_ids([]), [])


class ReportFlagTest(unittest.TestCase):
    def test_flag_changes_no_state(self):
        for strict in (False, True):
            for kind, severity in (("skip-marker", "weakening"), ("budget", "info")):
                with self.subTest(strict=strict, kind=kind):
                    rep = Report("tests", strict=strict)
                    rep.flag(kind, severity, "src/app.py", ["abc", "def"], "a flag")
                    expected = Flag(kind, severity, "tests", "src/app.py", ("abc", "def"), "a flag")
                    self.assertEqual(rep.flags, [expected])
                    self.assertEqual((rep.violation, rep.warned, rep.annotations), (False, False, []))
                    self.assertEqual((rep.violations, rep.errors), ([], []))
                    self.assertEqual(rep.section_verdict(), "pass")

    def test_no_flags_by_default(self):
        self.assertEqual(Report("tests").flags, [])

    def test_subject_is_a_sequence_of_str(self):
        rep = Report("loc")
        rep.flag("budget", "info", None, ("abc",), "a tuple")
        rep.flag("budget", "info", None, ["def", "ghi"], "a list")
        self.assertEqual([flag.subject for flag in rep.flags], [("abc",), ("def", "ghi")])
        for subject in ("abc", ["abc", 7]):
            with self.subTest(subject=subject), self.assertRaises(TypeError):
                rep.flag("budget", "info", None, subject, "a flag")
        self.assertEqual(len(rep.flags), 2)


class EnvelopeFlagsTest(unittest.TestCase):
    def test_no_flags_keeps_the_envelope(self):
        env = envelope("coverage", exit_code=0, sections=[section("coverage", "warn")])
        self.assertEqual(env["flags"], [])
        self.assertTrue(json_text(env).endswith('\n  "flags": []\n}\n'))

    def test_flags_in_section_order_with_ids(self):
        tests, loc = Report("tests"), Report("loc")
        tests.flag("skip-marker", "weakening", "src/app.py", ["abc"], "first")
        loc.flag("budget", "info", None, ["1/2"], "budget")
        tests.flag("skip-marker", "weakening", "src/app.py", ["abc"], "second")
        policy = Report("policy")
        policy.flag("skip-marker", "weakening", "src/app.py", ["abc"], "third")
        env = envelope("check", exit_code=0, sections=[tests, loc, policy])
        ids = [(item["section"], item["id"]) for item in env["flags"]]
        expected = [
            ("tests", "skip-marker:src/app.py:abc#1"),
            ("tests", "skip-marker:src/app.py:abc#2"),
            ("loc", "budget::1/2#1"),
            ("policy", "skip-marker:src/app.py:abc#3"),
        ]
        self.assertEqual(ids, expected)
        self.assertEqual([item["detail"] for item in env["flags"]], ["first", "second", "budget", "third"])
        self.assertEqual(env["verdict"], "pass")

    def test_flags_stay_on_an_error_exit(self):
        rep = Report("tests")
        rep.flag("test-count-drop", "weakening", None, ["9->7"], "fewer tests ran")
        for code in (2, 3):
            with self.subTest(code=code):
                env = envelope("tests", exit_code=code, sections=[rep], error=("config", "bad key"))
                self.assertEqual([item["id"] for item in env["flags"]], ["test-count-drop::9->7#1"])
                self.assertEqual(env["verdict"], "error")
        self.assertEqual(envelope("tests", exit_code=2, error=("usage", "bad option"))["flags"], [])


class JsonTextTest(unittest.TestCase):
    def test_indent_ascii_and_final_newline(self):
        text = json_text({"name": "caf" + E_ACUTE, "list": [1]})
        self.assertEqual(text, '{\n  "name": "caf\\u00e9",\n  "list": [\n    1\n  ]\n}\n')
        self.assertEqual(json.loads(text), {"name": "caf" + E_ACUTE, "list": [1]})


class WriteJsonTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_replaces_file_with_lf_text(self):
        path = self.root / "out.json"
        path.write_bytes(b"old content that is longer\r\n")
        write_json(path, '{\n  "a": 1\n}\n')
        self.assertEqual(path.read_bytes(), b'{\n  "a": 1\n}\n')

    def test_creates_parent_folders(self):
        path = self.root / "nested" / "out.json"
        write_json(path, "{}\n")
        self.assertEqual(path.read_bytes(), b"{}\n")


if __name__ == "__main__":
    unittest.main()
