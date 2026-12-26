"""The check command: the sections that [check] sections lists, in one run, with one envelope and one
summary.

The command line checks the outputs once for the whole run (muster.cli). Then the sections are
selected: those of check.sections and, with --base, also `policy` when the profile at the merge base
lists it there, so that a change that drops it from the list still has its policy changes reported.
--only keeps some of them, each of which must be listed; --skip leaves some out, and a name that is
not listed has no effect. Nothing left to run is a usage error, and so is --baseline without the
tests section. The sections run in the order of config.SECTIONS, whatever the order of the list.

The policy is checked once, whether or not the policy section runs, on one UTC day that every
section judges by (args.checked_policy and args.policy_day, which policy.checked() returns). A
profile or a policy file that cannot be used exits 2 before any section; an invalid policy is
reported as the policy section, INVALID, also when that section is skipped or not listed, and exits
2: nothing can be judged against it, so no other section runs.

Each section runs as its own command would, with the same options and inputs, into its own Report.
A section that fails on its own is isolated: a fatal error, such as a key it needs that the profile
does not set, gives it its own code 2, and a bug (an exception, or data that the envelope, the
summary or the verdict line cannot carry) its own code 3; either one leaves only the error in the
section, and the other sections still run. The run exits 3 when a section has code 3, else 2 when
one has code 2, else 1 when a section has a strict violation or an input error under
--fail-on-error, else 0. On exit 2 or 3 the error of the envelope is that of the first section, in
run order, with that code.
"""

from __future__ import annotations

import argparse
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from muster import coverage, duration, loc, mutation, policy, tests
from muster.config import SECTIONS, Config, require
from muster.gitio import ref_argument
from muster.policy import PolicyError
from muster.report import FatalError, Report, code_span, envelope, json_text, message_of, one_line, print_error

HELP = "run the sections of [check] sections: one envelope, one summary"
HEADINGS = {
    "policy": policy.HEADING,
    "coverage": coverage.HEADING,
    "duration": duration.HEADING,
    "loc": loc.HEADING,
    "tests": tests.HEADING,
    "mutation": mutation.HEADING,
}
# The options that only the command of a section has, off in a check run; the day comes from
# args.policy_day.
_SECTION_DEFAULTS = (
    ("snapshot", None),
    ("zones_out", None),
    ("diff_file", None),
    ("no_freshness", False),
    ("today", None),
)

Run = Callable[[argparse.Namespace, Config, Report], None]


def section_names(text: str) -> tuple[str, ...]:
    """The argparse type of --skip and --only: names of config.SECTIONS, separated by commas."""
    names = tuple(name.strip() for name in text.split(","))
    for name in names:
        if name not in SECTIONS:
            raise argparse.ArgumentTypeError(f"unknown section '{name}' (choose from {', '.join(SECTIONS)})")
    return names


def arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--base",
        metavar="REF",
        type=ref_argument,
        help="ref for every section that compares with a base (git diff against the merge-base)",
    )
    parser.add_argument(
        "--baseline",
        metavar="FILE|N",
        type=tests.baseline_argument,
        help="the JSON envelope of an earlier run, or a count N of executed tests, to compare with"
        " (relative to the working directory; a file whose name is a number is given as ./123)",
    )
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--skip", metavar="A,B", type=section_names, help="leave these sections out")
    choice.add_argument(
        "--only", metavar="A,B", type=section_names, help="run only these sections, each of check.sections"
    )


def selected(args: argparse.Namespace, cfg: Config) -> list[str]:
    """The sections to run, in the order of config.SECTIONS. Those that can run are check.sections
    and, when the merge base of --base was found and its profile passed the schema
    (args.base_side, which changes.base_inputs() has read), `policy` when that profile lists it.
    A missing key is a ConfigError; any other problem a usage error."""
    require(cfg, "check.sections")
    listed = set(cfg.get("check.sections"))
    side = getattr(args, "base_side", None)
    base = None if side is None else side.cfg
    if base is not None and "policy" in base.get("check.sections", []):
        listed.add("policy")
    if args.only is not None:
        for name in args.only:
            if name not in listed:
                raise FatalError(f"--only: {name} is not in check.sections")
        chosen = set(args.only)
    else:
        chosen = listed.difference(args.skip or ())
    if not chosen:
        raise FatalError("no section left to run")
    if args.baseline is not None and "tests" not in chosen:
        raise FatalError("--baseline needs the tests section")
    return [name for name in SECTIONS if name in chosen]


def _report(args: argparse.Namespace, name: str) -> Report:
    strict = args.strict or (args.strict_only is not None and name in args.strict_only)
    return Report(name, strict=strict, fail_on_error=args.fail_on_error)


def validate(args: argparse.Namespace, cfg: Config) -> tuple[Report, PolicyError] | None:
    """Check the policy once, on today's UTC day, and keep both in args.checked_policy and
    args.policy_day for the sections. A ConfigError or a PolicyError is raised; an invalid policy
    gives the policy section, INVALID with its own code 2, and the error to report; None when the
    policy is valid."""
    day = policy.utc_today()
    found = policy.check_policy(args, cfg, day)
    args.checked_policy, args.policy_day = found, day
    if not found.violations:
        return None
    rep = _report(args, "policy")
    rep.data["changes"] = None  # as the policy command reports an invalid policy
    rep.code = 2
    return rep, policy.invalid(rep, found.violations)


@dataclass(frozen=True)
class Outcome:
    """A section that ran: its Report, whose own code is set, and the error of the envelope when it
    failed on its own, (kind, "<section>: <message>")."""

    rep: Report
    error: tuple[str, str] | None = None


def _isolated(args: argparse.Namespace, name: str, code: int, kind: str, message: str) -> Outcome:
    """The section anew, with only the error: its data, flags, annotations and Markdown so far are
    dropped."""
    heading = HEADINGS[name]
    failed = _report(args, name)
    failed.code = code
    failed.errors = [message]
    failed.verdict = f"{name}: ERROR ({message})"
    failed.md = [heading, "", "**ERROR**: the section could not run:", "", f"- {code_span(message)}"]
    failed.annotate("error", heading.removeprefix("## "), message)
    return Outcome(failed, (kind, f"{name}: {message}"))


def _run_one(args: argparse.Namespace, cfg: Config, name: str, run: Run) -> Outcome:
    rep = _report(args, name)
    try:
        run(args, cfg, rep)
        # Rendered here only so that a bug in them fails inside the isolation: the command line renders
        # the envelope, the summary and the verdict line again once every section has run.
        json_text(envelope("check", exit_code=0, sections=[rep]))
        "\n".join([*rep.md, *rep.annotations, one_line(rep.verdict)])
    except FatalError as exc:
        return _isolated(args, name, 2, exc.kind, message_of(exc))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 - a bug of one section is isolated, with its traceback
        print_error(traceback.format_exc().removesuffix("\n"))
        return _isolated(args, name, 3, "internal", f"internal error: {type(exc).__name__}: {message_of(exc)}")
    rep.code = 0
    return Outcome(rep)


def run_sections(
    args: argparse.Namespace, cfg: Config, names: Sequence[str], runs: Mapping[str, Run]
) -> list[Outcome]:
    """Run each of `names` in turn with its function of `runs`, isolated from the others. The
    sections see the options of the run; those that only their own command has are off."""
    for key, value in _SECTION_DEFAULTS:
        setattr(args, key, value)
    args.base_commit = getattr(args, "base_commit", None)
    return [_run_one(args, cfg, name, runs[name]) for name in names]


def result(outcomes: Sequence[Outcome]) -> tuple[int, tuple[str, str] | None]:
    """The exit code of the run and the error of the envelope: 3 when a section has its own code 3,
    else 2 when one has 2, with the error of the first such section; else 1 when a section has a
    strict violation or an input error under --fail-on-error, else 0, without an error."""
    for code in (3, 2):
        failed = next((outcome for outcome in outcomes if outcome.rep.code == code), None)
        if failed is not None:
            return code, failed.error
    reps = [outcome.rep for outcome in outcomes]
    if any((rep.violation and rep.strict) or (rep.error and rep.fail_on_error) for rep in reps):
        return 1, None
    return 0, None
