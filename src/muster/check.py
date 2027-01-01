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
    """`policy` also counts as listed when only the profile at the merge base lists it, so that a change cannot
    hide by dropping it. changes.base_inputs() must have set args.base_side before."""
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
    """Must run before the sections: they read args.checked_policy and args.policy_day through policy.checked(),
    which without them checks the policy again, maybe on another day."""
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
    for code in (3, 2):
        failed = next((outcome for outcome in outcomes if outcome.rep.code == code), None)
        if failed is not None:
            return code, failed.error
    reps = [outcome.rep for outcome in outcomes]
    if any((rep.violation and rep.strict) or (rep.error and rep.fail_on_error) for rep in reps):
        return 1, None
    return 0, None
