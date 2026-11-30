"""The tests command: the totals of the JUnit results, their drop against a baseline and the skip
markers that a change adds to the test files; flags for review, never a gate.

The totals are counted over the JUnit files of tests.results (muster.adapters.junit.counts): the
test cases, the skipped ones, the failed ones that are not skipped and the suites; executed is the
test cases less the skipped ones. They are data, never a violation: a failed test fails the build
on its own. No JUnit file at all leaves the section not evaluated; a file that cannot be read is an
input error, and the totals are then left out, as a partial sum would mislead.

--baseline FILE compares the totals with the tests section of an envelope that muster wrote, and
--baseline N with a count of executed tests: a drop of the executed tests and a rise of the skipped
ones are flagged as weakening. A baseline file that cannot be used is an input error; the totals are
still reported. With --base, every line that the change adds to a file of the test set (the diff
against the merge base, and every line of an untracked file) is matched against the skip patterns
of the language of the file, and each line that one of them matches is a skip marker, flagged as
weakening; an untracked file is looked at only when its language has skip patterns. A base without
a merge base, or a git failure, leaves the markers out with a note and a warning annotation.

Each kind of weakening found gets one warning annotation. No finding sets a violation, so none
changes the exit code: only an input error does, as in every section.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from muster.adapters import LONG_MAX, junit, long_number, strict_json
from muster.config import Config, ConfigError, require
from muster.coverage import ref_argument
from muster.gitio import added_lines, diff_since, records, untracked_under
from muster.lang import Language, language_of
from muster.paths import SourceSets, path_key, resolve_glob, source_sets
from muster.report import ENVELOPE_SCHEMA_VERSION, Report, ReportError, code_span, md_path, one_line, shown_names

HELP = "test totals, their drop against a baseline and the skip markers added (flags, never a gate)"
TITLE = "Tests"
TEXT_CHARS = 200  # of a marker line in the Markdown and in a flag detail; the data keeps it whole
MARKERS_SHOWN = 100  # skip markers listed in the Markdown
_COUNT_RE = re.compile(r"[0-9]+")
_HINT_CHARS = 20  # of a count out of range that the usage hint repeats


def is_count(text: str) -> bool:
    """Whether a --baseline value is a count N: only ASCII digits; any other value names a file."""
    return _COUNT_RE.fullmatch(text) is not None


def baseline_argument(text: str) -> int | str:
    """The argparse type of --baseline: a count N, from 0 to LONG_MAX, as an int; any other value as
    the name of a file, relative to the working directory. An empty value, one with a NUL and a
    count out of range are a usage error."""
    if not text:
        raise argparse.ArgumentTypeError("the value is empty")
    if "\0" in text:
        raise argparse.ArgumentTypeError("the value has a NUL")
    if not is_count(text):
        return text
    try:
        return long_number(text, 0)
    except ValueError as exc:  # the hint repeats only a short value
        hint = f"a file whose name is a number is given as ./{text if len(text) <= _HINT_CHARS else 'N'}"
        raise argparse.ArgumentTypeError(f"a count {exc} ({hint})") from None


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--base",
        metavar="REF",
        type=ref_argument,
        help="ref for the skip markers added by the change (git diff against the merge-base)",
    )
    parser.add_argument(
        "--baseline",
        metavar="FILE|N",
        type=baseline_argument,
        help="the JSON envelope of an earlier run, or a count N of executed tests, to compare with"
        " (relative to the working directory; a file whose name is a number is given as ./123)",
    )


def option_inputs(args: argparse.Namespace) -> list[tuple[str, Path]]:
    """The input files the command line names: the --baseline file, not a count. It never raises;
    the command line checks it with the profile, before the profile is read."""
    value = getattr(args, "baseline", None)
    return [(f"--baseline {value}", Path(value))] if isinstance(value, str) else []


@dataclass(frozen=True)
class Baseline:
    executed: int
    skipped: int | None  # None for a count
    commit: str | None  # the commit of the envelope; None for a count
    source: str  # "file" or "count"

    def data(self) -> dict:
        return {"executed": self.executed, "skipped": self.skipped, "commit": self.commit, "source": self.source}


@dataclass(frozen=True)
class Marker:
    path: str  # the repository-relative test file
    line: int  # from 1, on the new side
    text: str  # the line as added, without its line end


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def read_baseline(value: str) -> Baseline:
    """The counts of the tests section of the muster envelope in the file `value`, relative to the
    working directory. The section must be the only one named tests, have no errors and give
    executed and skipped as integers from 0 to LONG_MAX; the exit code and the verdict of the
    envelope do not matter. Any other file is a ReportError that names it as typed."""
    path = Path(value)
    try:
        mode = os.stat(path).st_mode
    except (FileNotFoundError, NotADirectoryError):
        raise ReportError(f"no baseline at {value}") from None
    except OSError as exc:
        raise ReportError(f"{value}: cannot read: {exc.strerror or exc}") from None
    if not stat.S_ISREG(mode):
        raise ReportError(f"{value}: not a file")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ReportError(f"{value}: cannot read: {exc.strerror or exc}") from None
    try:
        document = strict_json(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # not UTF-8, not JSON, a number that is not finite, too deep
        raise ReportError(f"{value}: not a JSON document") from None
    if not (
        isinstance(document, dict)
        and _integer(document.get("schema_version"))
        and document["schema_version"] == ENVELOPE_SCHEMA_VERSION
        and isinstance(document.get("tool"), dict)
        and document["tool"].get("name") == "muster"
        and isinstance(document.get("sections"), list)
    ):
        raise ReportError(f"{value}: not a muster envelope of schema {ENVELOPE_SCHEMA_VERSION}")
    found = [item for item in document["sections"] if isinstance(item, dict) and item.get("name") == "tests"]
    if not found:
        raise ReportError(f"{value}: no tests section")
    if len(found) > 1:
        raise ReportError(f"{value}: {len(found)} tests sections")
    errors = found[0].get("errors")
    if not isinstance(errors, list) or errors:
        raise ReportError(f"{value}: the tests section has errors")
    data = found[0].get("data")
    numbers = (data.get("executed"), data.get("skipped")) if isinstance(data, dict) else (None, None)
    if not all(_integer(number) and 0 <= number <= LONG_MAX for number in numbers):
        raise ReportError(f"{value}: the tests section has no counts")
    if "commit" not in document or not (document["commit"] is None or isinstance(document["commit"], str)):
        raise ReportError(f"{value}: the commit is not a string")
    return Baseline(numbers[0], numbers[1], document["commit"], "file")


def _inside(root: Path, file: Path) -> bool:
    """Whether the resolved `file` is under the resolved `root`, by their path_key()."""
    top = path_key(os.path.realpath(root))
    return path_key(os.path.realpath(file)).startswith(top.rstrip(os.sep) + os.sep)


def _untracked_text(root: Path, path: str, skipped: list[str]) -> str | None:
    """The text of an untracked file of the test set whose language has skip patterns, decoded as
    UTF-8 with every bad byte replaced. Only a regular file that is no link, and whose resolved path
    is under the resolved root, is read, as text from outside the repository would else reach the
    summary; any other is added to `skipped`, and None is returned. A file that cannot be looked at
    or read raises ReportError."""
    file = root / path
    try:
        if not stat.S_ISREG(os.lstat(file).st_mode) or not _inside(root, file):
            skipped.append(path)
            return None
        return file.read_bytes().decode("utf-8", "replace")
    except OSError as exc:
        raise ReportError(f"{path}: cannot read: {exc.strerror or exc}") from None


def _has_patterns(path: str, langs: list[Language]) -> bool:
    """Whether the file at `path` has a language with skip patterns."""
    lang = language_of(path, langs)
    return lang is not None and bool(lang.skip_patterns)


def _added(cfg: Config, sets: SourceSets, commit: str, skipped: list[str]) -> dict[str, list[tuple[int, str]]]:
    """{path: [(line, text)]} of the files of the test set: the added lines of the diff from `commit`
    to the work tree under source.tests, and every line of an untracked file (_untracked_text())
    whose language has skip patterns; any other untracked file is never opened. A git failure, or
    an untracked file that cannot be read, raises ReportError."""
    folders = cfg.get("source.tests")
    diff = added_lines(diff_since(cfg.root, commit, folders), "")
    lines = {path: found for path, found in diff.items() if path in sets.tests}
    langs = cfg.languages
    for path in untracked_under(cfg.root, folders):
        if path in sets.tests and _has_patterns(path, langs):
            text = _untracked_text(cfg.root, path, skipped)
            if text is not None:
                lines[path] = list(enumerate(records(text), 1))
    return lines


def skip_markers(cfg: Config, sets: SourceSets, commit: str, skipped: list[str]) -> list[Marker]:
    """The skip markers added since `commit`, by path and then by line: each added line of a file of
    the test set that a skip pattern of the file's language matches (re.search). A file without a
    language, or whose language has no pattern, is not scanned, and is never opened when it is
    untracked. Untracked files with patterns that are not read are added to `skipped`; a git
    failure, or an untracked file that cannot be read, raises ReportError."""
    langs = cfg.languages
    compiled: dict[str, re.Pattern[str]] = {}
    markers: list[Marker] = []
    for path, found in sorted(_added(cfg, sets, commit, skipped).items()):
        lang = language_of(path, langs)
        if lang is None or not lang.skip_patterns:
            continue
        for pattern in lang.skip_patterns:
            if pattern not in compiled:
                compiled[pattern] = re.compile(pattern)
        patterns = [compiled[pattern] for pattern in lang.skip_patterns]
        markers += [Marker(path, nr, text) for nr, text in sorted(found) if any(p.search(text) for p in patterns)]
    return markers


def short_text(text: str) -> str:
    """A marker line on one line, at most TEXT_CHARS characters, then `...`."""
    text = one_line(text)
    return text[:TEXT_CHARS] + "..." if len(text) > TEXT_CHARS else text


def _baseline(value: int | str | None, errors: list[str]) -> Baseline | None:
    """The baseline of --baseline; None without one, and None with its error added to `errors` for
    a file that cannot be used."""
    if value is None:
        return None
    if isinstance(value, int):
        return Baseline(value, None, None, "count")
    try:
        return read_baseline(value)
    except ReportError as exc:
        errors.append(str(exc))
        return None


def _executed(totals: junit.Counts) -> int:
    return totals.tests - totals.skipped


def _drop(baseline: Baseline | None, totals: junit.Counts | None, readable: bool) -> dict | None:
    """data.drop against a valid baseline, when no JUnit file failed to be read (`readable`). A run
    without any JUnit file counts as 0 executed tests, with no rise of the skipped ones known; for
    a count N that rise is not known either."""
    if baseline is None or not readable:
        return None
    executed = 0 if totals is None else _executed(totals)
    rise = None if baseline.skipped is None or totals is None else max(0, totals.skipped - baseline.skipped)
    return {"executed": max(0, baseline.executed - executed), "skipped_rise": rise}


def _count_findings(
    baseline: Baseline | None, drop: dict | None, totals: junit.Counts | None
) -> list[tuple[str, str, str]]:
    """(kind, subject, message) of each weakening of the counts against the baseline, in flag order."""
    if drop is None:
        return []
    findings = []
    if drop["executed"] > 0:
        after = 0 if totals is None else _executed(totals)
        message = (
            f"executed tests dropped by {drop['executed']} against the baseline ({baseline.executed} -> {after})"
        )
        findings.append(("test-count-drop", f"{baseline.executed}->{after}", message))
    if drop["skipped_rise"]:
        message = (
            f"skipped tests rose by {drop['skipped_rise']} against the baseline"
            f" ({baseline.skipped} -> {totals.skipped})"
        )
        findings.append(("skipped-rise", f"{baseline.skipped}->{totals.skipped}", message))
    return findings


def _totals_text(totals: junit.Counts) -> str:
    return (
        f"{_executed(totals)} executed, {totals.skipped} skipped, {totals.failed} failed ({totals.suites} suite(s))"
    )


def _change(this: int | None, other: int | None) -> str:
    """this - other with its sign, 0, or n/a when either is not known."""
    if this is None or other is None:
        return "n/a"
    return f"{this - other:+d}" if this != other else "0"


def _shown(number: int | None) -> str:
    return "n/a" if number is None else str(number)


def _baseline_md(baseline: Baseline, value: int | str, totals: junit.Counts | None) -> list[str]:
    """The baseline and the table of this run against it."""
    if baseline.source == "count":
        lines = [f"Baseline: the count {baseline.executed} of executed tests.", ""]
    else:
        commit = "" if baseline.commit is None else f", commit {code_span(baseline.commit)}"
        lines = [f"Baseline: {code_span(str(value))}{commit}.", ""]
    executed = None if totals is None else _executed(totals)
    skipped = None if totals is None else totals.skipped
    lines += ["| | this run | baseline | change |", "|---|---:|---:|---:|"]
    lines.append(f"| executed | {_shown(executed)} | {baseline.executed} | {_change(executed, baseline.executed)} |")
    lines.append(f"| skipped | {_shown(skipped)} | {_shown(baseline.skipped)} | {_change(skipped, baseline.skipped)} |")
    return lines + [""]


def _markers_part(
    args: argparse.Namespace, cfg: Config, sets: SourceSets, md: list[str]
) -> tuple[list[Marker] | None, str]:
    """With --base: the skip markers, None when they are not evaluated, and the part of the verdict;
    their notes go to `md`. No merge base and a git failure are notes, with a warning annotation
    that run() makes, never an input error."""
    commit = getattr(args, "base_commit", None)
    if commit is None:
        md += [f"No merge-base with {md_path(args.base)}: skip markers not evaluated.", ""]
        return None, f"no merge-base with {args.base}: skip markers not evaluated"
    skipped: list[str] = []
    try:
        markers = skip_markers(cfg, sets, commit, skipped)
    except ReportError as exc:
        md += [f"Skip markers not evaluated: {code_span(str(exc))}", ""]
        return None, f"skip markers not evaluated: {exc}"
    if skipped:
        md += ["Untracked files not scanned for skip markers (not a regular file inside the repository):", ""]
        md += [f"- {code_span(path)}" for path in skipped] + [""]
    return markers, f"{len(markers)} skip marker(s) added"


def _markers_md(markers: list[Marker] | None) -> list[str]:
    """The skip markers added, at most MARKERS_SHOWN of them; nothing when there are none."""
    if not markers:
        return []
    lines = [f"### Skip markers added ({len(markers)})", ""]
    lines += [f"- {code_span(m.path)}:{m.line} {code_span(short_text(m.text))}" for m in markers[:MARKERS_SHOWN]]
    if len(markers) > MARKERS_SHOWN:
        lines.append(f"(+{len(markers) - MARKERS_SHOWN} more)")
    return lines + [""]


def _verdict(
    totals: junit.Counts | None, errors: list[str], drop: dict | None, glob: str, markers_part: str | None
) -> str:
    if errors:
        return f"tests: ERROR ({errors[0]})"
    if totals is None:  # no JUnit file at all
        verdict = f"tests: NOT EVALUATED (no JUnit XML matches {glob})"
        if drop is not None and drop["executed"] > 0:
            verdict += f"; executed -{drop['executed']} against the baseline"
    else:
        if drop is None:
            pad = "no baseline: drop not evaluated"
        elif drop["executed"] > 0:
            pad = f"executed -{drop['executed']} against the baseline"
        else:
            pad = "no drop against the baseline"
        if drop is not None and drop["skipped_rise"]:
            pad += f", skipped +{drop['skipped_rise']}"
        verdict = f"tests: {_totals_text(totals)}; {pad}"
    return verdict if markers_part is None else f"{verdict}; {markers_part}"


def run(args: argparse.Namespace, cfg: Config, rep: Report) -> None:
    """Count the JUnit results, compare them with --baseline and, with --base, find the skip markers
    added. policy.protected() has resolved args.junit_files and walked args.source_sets; the command
    line has set args.base_commit when --base was given."""
    require(cfg, "tests.results")
    base = getattr(args, "base", None)
    sets = None
    if base is not None:  # only then is [source] read
        require(cfg, "source.tests", "source.include")
        sets = getattr(args, "source_sets", None) or source_sets(cfg, defer=True)
        if sets.error is not None:
            raise ConfigError(f"{cfg.name}: {sets.error}")
    glob = cfg.get("tests.results")
    files = getattr(args, "junit_files", None)
    files = resolve_glob(cfg.root, glob) if files is None else files
    errors: list[str] = []
    totals = junit.counts(cfg.root, files, errors) if files else None
    readable = not errors
    if not readable:
        totals = None  # a partial sum would mislead
    value = getattr(args, "baseline", None)
    baseline = _baseline(value, errors)
    drop = _drop(baseline, totals, readable)
    findings = _count_findings(baseline, drop, totals)

    rep.md = ["## Tests", ""]
    if totals is not None:
        rep.md += [f"{_totals_text(totals)}.", ""]
    elif not files:
        rep.md += [f"**NOT EVALUATED**: no JUnit XML matches {code_span(glob)}.", ""]
    else:
        rep.md += ["The totals are left out: a JUnit file could not be read.", ""]
    if errors:
        rep.md += ["**ERROR**: some inputs could not be read:", ""]
        rep.md += [f"- {code_span(error)}" for error in errors] + [""]
    if baseline is not None:
        rep.md += _baseline_md(baseline, value, totals)
    elif value is None:
        rep.md += ["No baseline: drop not evaluated.", ""]
    if findings:
        rep.md += [f"- {message[0].upper()}{message[1:]}." for _, _, message in findings] + [""]
    markers, markers_part = None, None
    if base is not None:
        markers, markers_part = _markers_part(args, cfg, sets, rep.md)
    else:
        rep.md += ["No base: skip markers not evaluated.", ""]
    rep.md += _markers_md(markers)

    for error in errors:
        rep.errored(TITLE, error)
    if not files:
        rep.evaluated = False
        rep.annotate("warning", TITLE, f"no JUnit XML matches {glob}")
    for kind, subject, message in findings:
        rep.flag(kind, "weakening", None, (subject,), message)
        rep.annotate("warning", TITLE, message)
    for marker in markers or []:
        digest = hashlib.sha1(marker.text.encode("utf-8"), usedforsecurity=False).hexdigest()
        detail = f"skip marker added at line {marker.line}: {short_text(marker.text)}"
        rep.flag("skip-marker", "weakening", marker.path, (digest,), detail)
    if markers:
        shown = shown_names([f"{m.path}:{m.line}" for m in markers])
        rep.annotate("warning", TITLE, f"{len(markers)} skip marker(s) added: {shown}")
    if base is not None and markers is None:  # not evaluated: the same text as the verdict part
        rep.annotate("warning", TITLE, markers_part)
    rep.verdict = _verdict(totals, errors, drop, glob, markers_part)
    rep.data = {
        "executed": None if totals is None else _executed(totals),
        "skipped": None if totals is None else totals.skipped,
        "failed": None if totals is None else totals.failed,
        "suites": None if totals is None else totals.suites,
        "baseline": None if baseline is None else baseline.data(),
        "drop": drop,
        "skip_markers_added": None
        if markers is None
        else [{"path": m.path, "line": m.line, "text": m.text} for m in markers],
    }

