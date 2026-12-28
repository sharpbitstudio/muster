"""Report output: workflow annotations, the verdict state of a check, the Markdown summary and the
JSON envelope.

Annotations use the GitHub workflow command syntax; the summary is capped in bytes so that it fits
the step summary. A write can keep a reserve free under the cap, for a line that must come after it
whole: `check` keeps FINAL_LINE_RESERVE for its final line. A summary that is already above the cap
less the reserve when a run starts still gets that line whole, past the cap (a known limitation).
The envelope has the same shape for every command and every exit code.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TextIO

from muster import __version__
from muster.flags import Flag, with_ids

SUMMARY_CAP_BYTES = 900 * 1024
# Kept free under the cap for the final line of `check`: room for that line and one truncation notice.
FINAL_LINE_RESERVE = 1024
ENVELOPE_SCHEMA_VERSION = 1
# Worst last: the top-level verdict of several sections is the one with the highest rank.
VERDICT_RANK = {"pass": 0, "not-evaluated": 1, "warn": 2, "fail": 3, "error": 4}


class ReportError(Exception):
    """An input problem that is reported as a finding, not as a crash."""


class FatalError(Exception):
    """A usage, configuration or policy error: exit 2 whatever the strict mode. `kind` names it in
    the envelope."""

    kind = "usage"


def escape_data(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def to_null_device(stream: TextIO | None) -> None:
    """Point the file descriptor of a broken stream, if it has one, at the null device: otherwise the
    flush at interpreter exit fails again and the process exits 120."""
    with contextlib.suppress(Exception):
        descriptor = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY)
        if null != descriptor:  # equal when the descriptor itself was closed
            try:
                os.dup2(null, descriptor)
            finally:
                os.close(null)


def print_error(text: str) -> None:
    """Best effort: a stderr that is missing or cannot be written changes no exit code and no other
    output. Without the check for None, print() would write to stdout."""
    if sys.stderr is None:
        return
    try:
        print(text, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - a diagnostic must never raise
        to_null_device(sys.stderr)


def message_of(exc: BaseException) -> str:
    try:
        return str(exc.code if isinstance(exc, SystemExit) else exc)
    except Exception:  # noqa: BLE001 - a bug in the exception must not hide the failure it reports
        return "(no message: str() failed)"


@dataclass
class Report:
    name: str
    strict: bool = False
    md: list[str] = field(default_factory=list)
    annotations: list[str] = field(default_factory=list)
    verdict: str = ""
    violation: bool = False
    fail_on_error: bool = False
    error: bool = False
    data: dict = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    evaluated: bool = True  # False when the section could not judge (a missing base, no measurement)
    warned: bool = False  # an annotation of level warning or error was made
    flags: list[Flag] = field(default_factory=list)
    code: int | None = None  # the section's own exit code in a check run; None: the code of the run

    def annotate(self, level: str, title: str, message: str) -> None:
        self.warned = self.warned or level in ("warning", "error")
        self.annotations.append(f"::{level} title={escape_property(title)}::{escape_data(message)}")

    def flag(self, kind: str, severity: str, path: str | None, subject: Sequence[str], detail: str) -> None:
        """A flag of this section. It changes no exit code, no violation and no verdict, and makes no
        annotation: a section that flags a weakening makes its own warning. `subject` is a non-empty
        sequence of str, kept as a tuple; an empty one, or a str, which would split into its
        characters, is a TypeError."""
        if isinstance(subject, str):  # a bug of the section, as Flag's own checks
            raise TypeError(f"flag subject {subject!r} is a str, not a sequence of its parts")
        self.flags.append(Flag(kind, severity, self.name, path, tuple(subject), detail))

    def violated(self, title: str, message: str) -> None:
        """A gate violation: a warning without --strict, an error (and exit 1) under --strict."""
        self.violation = True
        self.violations.append(message)
        self.annotate("error" if self.strict else "warning", title, message)

    def errored(self, title: str, message: str) -> None:
        """The report's own error (bad input): a warning, an error (and exit 1) under --strict or --fail-on-error."""
        self.error = True
        self.errors.append(message)
        self.violation = self.violation or self.strict
        self.annotate("error" if self.strict or self.fail_on_error else "warning", title, message)

    def section_verdict(self, exit_code: int = 0) -> str:
        """The section's verdict from its state, never from its text. The first rule that holds wins:
        errors or exit 2/3, not evaluated, a strict violation, a violation or a warning, else pass."""
        if self.errors or exit_code in (2, 3):
            return "error"
        if not self.evaluated:
            return "not-evaluated"
        if self.violation and self.strict:
            return "fail"
        if self.violation or self.warned:
            return "warn"
        return "pass"

    def section(self, exit_code: int = 0) -> dict:
        """The section as the envelope carries it; its verdict comes from its own code when it has
        one, else from `exit_code`, the code of the run."""
        return {
            "name": self.name,
            "strict": self.strict,
            "violation": self.violation,
            "verdict": self.section_verdict(exit_code if self.code is None else self.code),
            "verdict_text": self.verdict,
            "violations": list(self.violations),
            "errors": list(self.errors),
            "data": self.data,
        }


def one_line(text: str) -> str:
    """Collapse whitespace runs (incl. newlines) to one space: the verdict stays one stdout line."""
    return " ".join(text.split())


def cap_markdown(text: str, budget: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text
    notice = "\n\n_Report truncated: the step summary is capped at ~900 KiB._\n"
    keep = max(0, budget - len(notice.encode("utf-8")))
    cut = raw[:keep].decode("utf-8", "ignore")
    cut = cut[: cut.rfind("\n") + 1] if "\n" in cut else ""
    return cut + notice


def write_markdown(path: Path, text: str, append: bool = True, reserve: int = 0, *, capped: bool = True) -> bool:
    """Append `text` to the summary, or overwrite it; returns whether the text was truncated. A
    capped write keeps `reserve` bytes, less what a truncation notice may take, free under
    SUMMARY_CAP_BYTES, counting what the file appended to holds; an uncapped one writes it whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    used = path.stat().st_size if append and path.exists() else 0
    shown = cap_markdown(text, max(0, SUMMARY_CAP_BYTES - reserve - used)) if capped else text
    with open(path, "a" if append else "w", encoding="utf-8", newline="\n") as fh:
        fh.write(shown)
    return shown != text


def md_path(text: str) -> str:
    """An inline code span (a path, a class or a mutant description); a backtick becomes a quote."""
    return "`" + text.replace("`", "'") + "`"


def code_span(text: str) -> str:
    """Text of a report as an inline code span, on one line; text that collapses to nothing is a
    span of one space, since an empty span shows as two backticks."""
    return md_path(one_line(text) or " ")


def cell_span(text: str) -> str:
    """Text of a report as an inline code span in a table cell, where a | would end the cell."""
    return code_span(text).replace("|", "\\|")


def shown_names(names: Sequence[str], cap: int = 10, sep: str = ", ") -> str:
    """At most `cap` of the names joined with `sep`, then how many more there are."""
    more = len(names) - cap
    return sep.join(names[:cap]) + (f" (+{more} more)" if more > 0 else "")


def has_control(text: str) -> bool:
    """Whether the text has a control character: Unicode category Cc, which is C0, DEL and C1."""
    return any(unicodedata.category(ch) == "Cc" for ch in text)


def percent_digits(fraction: float) -> str:
    """A threshold as the number of a percentage, exactly as the profile gives it: 0.8 is 80, 0.825
    is 82.5 and 0.800000000001 is 80.0000000001. The decimal point of the value's shortest form is
    moved, so no float error of a product shows and no digit is rounded away; -0.0 is 0."""
    digits = (Decimal(repr(fraction)) * 100).normalize()
    return f"{digits.copy_abs() if digits.is_zero() else digits:f}"


def envelope(
    command: str | None,
    *,
    exit_code: int,
    commit: str | None = None,
    sections: Sequence[Report] = (),
    error: tuple[str, str] | None = None,
    base: dict | None = None,
) -> dict:
    """The JSON envelope of one run. `error` is (kind, message) on exit 2 or 3; `base` is the
    {"ref", "commit"} of --base, or None without it. The flags of the sections follow, in the order
    of the sections, with their ids, on every exit code."""
    items = [rep.section(exit_code) for rep in sections]
    if exit_code in (2, 3) or error is not None:
        verdict = "error"
    else:
        verdict = max((item["verdict"] for item in items), key=VERDICT_RANK.__getitem__, default="pass")
    return {
        "schema_version": ENVELOPE_SCHEMA_VERSION,
        "tool": {"name": "muster", "version": __version__},
        "command": command,
        "commit": commit,
        "base": base,
        "verdict": verdict,
        "exit_code": exit_code,
        "error": None if error is None else {"kind": error[0], "message": error[1]},
        "sections": items,
        "flags": with_ids([flag for rep in sections for flag in rep.flags]),
    }


def json_text(document: dict) -> str:
    """Indented ASCII JSON with a final line feed. A NaN or an infinity is a ValueError: JSON has no
    such numbers."""
    return json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False) + "\n"


def write_json(path: Path, text: str) -> None:
    """Replace the file with `text`, UTF-8 with LF line ends; missing parent folders are created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
