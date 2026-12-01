"""Policy changes: the policy at the merge base of --base against the working tree, for `policy`.

The profile and its policy files are read at the merge base through git (gitio.blob_at), at the
path of the profile relative to the repository root. That side is compared with the current one
over the current source tree: the files walked under the source and test folders of both profiles
and the files git sees as renamed to a path outside all of them, each known at the merge base by its
old path when git sees a rename, or when an untracked file under those folders has the object id of
a base file that is gone from the tree, and else by the same path. Each side judges a file by its
own profile: the classification set, the test set and the LOC set, and the zone that the globs and
zones.base of that side give it, only to a file that side classifies.

Each change found is a flag of the `policy` section, weakening or info, in the order of KINDS, then
by path and subject; a flag never changes the exit code. Without a merge base nothing is compared.
A profile at the merge base that cannot be used (outside the repository, missing, not UTF-8, not
TOML, against the schema), a policy file it names that is missing or not UTF-8, a broken line shape
of one of them, an untracked policy file that cannot be read, a folder only that profile lists that
cannot be walked, or a git failure leave the model not evaluated, with the reason and a warning; the
changed policy files are still reported then, also those named by a profile at the merge base that
fails the schema, as far as its names are canonical paths. A rule that needs a key the profile at
the merge base does not set gives nothing: without [zones] no zone, exemption or target is compared,
and without [source] the sets of that side are empty.
"""

from __future__ import annotations

import argparse
import os
import posixpath
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from muster.config import POLICY_FILES, Config, ConfigError, listed_folders, validate
from muster.config import path as path_check
from muster.gitio import (
    binary_counts_since,
    blob_at,
    blob_ids,
    count_file_lines,
    numstat_since,
    records,
    renames_since,
    tree_files,
    untracked_under,
)
from muster.globs import matches_any
from muster.paths import exists_exact, in_loc_set, is_link, normalize, present_exact, root_of, walk
from muster.report import Report, ReportError, code_span, one_line
from muster.zones import STANDARD_ZONE, ZONE_NAME, Names, classify, exemption_entries, grammar, target_files, zone_names

if TYPE_CHECKING:
    from muster.policy import CheckedPolicy

# Every kind of flag of this section with its severity, in the order of the flags.
KINDS = (
    ("critical-file-left-zone", "weakening"),
    ("measurement-excluded", "weakening"),
    ("exemption-added", "weakening"),
    ("exemption-extended", "weakening"),
    ("zone-removed", "weakening"),
    ("mutation-target-removed", "weakening"),
    ("threshold-lowered", "weakening"),
    ("full-run-suite-removed", "weakening"),
    ("skip-pattern-removed", "weakening"),
    ("section-removed", "weakening"),
    ("known-variation-added", "weakening"),
    ("tool-checksum-changed", "weakening"),
    ("policy-file-changed", "info"),
    ("mutation-target-added", "info"),
    ("threshold-tightened", "info"),
    ("zone-changed", "info"),
    ("tool-version-changed", "info"),
)
SEVERITY = dict(KINDS)
_ORDER = {kind: i for i, (kind, _) in enumerate(KINDS)}
ITEMS_SHOWN = 40  # of each kind in the Markdown
TITLE = "Policy changes"
BASE_PROFILE = "the profile at the merge base"
BASE_FOLDER = f"a folder of {BASE_PROFILE}"  # the key of a walk error of a folder only that profile lists
_PATH = path_check()
# The thresholds: key, the effective value of a profile, and whether a lower value weakens the policy.
THRESHOLDS: tuple[tuple[str, Callable[[Config], int | float], bool], ...] = (
    ("coverage.floor.line", lambda cfg: cfg.coverage_floor["line"], True),
    ("coverage.floor.branch", lambda cfg: cfg.coverage_floor["branch"], True),
    ("coverage.delta.line", lambda cfg: cfg.coverage_delta["line"], True),
    ("coverage.delta.branch", lambda cfg: cfg.coverage_delta["branch"], True),
    ("mutation.threshold", lambda cfg: cfg.mutation_threshold, True),
    ("duration.warn_s", lambda cfg: cfg.duration_warn_s, False),
    ("duration.error_s", lambda cfg: cfg.duration_error_s, False),
    ("loc.budget_ratio", lambda cfg: cfg.budget_ratio, False),
    ("loc.budget_grace_lines", lambda cfg: cfg.budget_grace_lines, False),
    ("zones.exemption_max_days", lambda cfg: cfg.exemption_max_days, False),
)

Detail = tuple[tuple[str, bool], ...]


@dataclass(frozen=True)
class BaseSide:
    """The profile at the merge base and its policy files, as far as they could be read."""

    profile: str | None  # the repository-relative path of the profile; None outside the repository
    found: bool = False  # the merge base has a regular file at that path
    cfg: Config | None = None  # the profile at the merge base, when it passed the schema
    lines: dict[str, list[str]] = field(default_factory=dict)  # the lines of each policy file read, by key
    reason: str | None = None  # why the model is not evaluated; None when it can be
    parsed: Config | None = None  # the profile at the merge base as TOML gives it, also when it failed the schema

    def policy_files(self) -> list[str]:
        """The policy files the profile at the merge base names, in the order of POLICY_FILES: on a
        profile that failed the schema only the values that are canonical repository-relative paths."""
        if self.parsed is None:
            return []
        return [name for key in POLICY_FILES if _is_path(key, name := self.parsed.get(key))]

    def folders(self) -> list[tuple[str, str]]:
        """The source and test folders (kind, folder) the profile at the merge base lists: on a
        profile that failed the schema only those that listed_folders() keeps."""
        if self.parsed is None:
            return []
        pairs = (("source", "source.roots"), ("test", "source.tests"))
        return [(kind, folder) for kind, key in pairs for folder in listed_folders(self.parsed, key)]


def _is_path(key: str, value: object) -> bool:
    """Whether `value` is a string that the schema takes as a path."""
    if value is None:
        return False
    try:
        _PATH(key, value)
    except ConfigError:
        return False
    return True


@dataclass(frozen=True)
class Item:
    """One change: its kind, the path of its flag, the parts of its subject and its detail as
    (text, whether the text comes from the profile or is a path) pieces."""

    kind: str
    path: str
    subject: tuple[str, ...]
    detail: Detail

    def text(self) -> str:
        """The detail of the flag, on one line."""
        return one_line("".join(text for text, _ in self.detail))

    def markdown(self) -> str:
        """The item of the Markdown list; every text from the profile and every path a code span."""
        detail = "".join(code_span(text) if code else text for text, code in self.detail)
        return f"- **{self.kind}** {code_span(self.path)}: {detail}"


def _plain(text: str) -> Detail:
    return ((text, False),)


def _moved(old: str | None) -> Detail:
    return () if old is None else (("; moved from ", False), (old, True))


def _number(value: int | float) -> str:
    """A threshold as the profile gives it: an int as it is, a float through repr()."""
    return repr(value) if isinstance(value, float) else str(value)


def _profile_path(cfg: Config) -> str | None:
    """The path of the profile relative to the repository root, normalized; None when it is outside.
    The folder of the profile is resolved as the system opens it (os.path.realpath(), so that
    `alias/../muster.toml` goes through the folder the link `alias` leads to, and
    `../repo/muster.toml` from a root named `repo` is inside), and the root is resolved the same
    way; the profile itself, when it is a link, is not followed."""
    path = Path(cfg.path)
    try:
        folder = Path(os.path.realpath(path.parent))
        rel = posixpath.normpath((folder / path.name).relative_to(os.path.realpath(cfg.root)).as_posix())
    except (OSError, ValueError):  # a folder that cannot be resolved, or one outside the root
        return None
    return None if rel in (".", "..") or rel.startswith("../") else rel


def _decode(raw: bytes) -> str | None:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _grammar_problem(base: Config, lines: dict[str, list[str]]) -> str | None:
    """The first broken line shape of the policy files at the merge base, named by the file that
    breaks it; None when every shape holds."""
    names = Names(base.get("zones.critical", ""), base.get("zones.standard", ""), base.get("zones.exemptions", ""))
    critical, standard = lines.get("zones.critical", []), lines.get("zones.standard", [])
    exemptions, targets = lines.get("zones.exemptions", []), lines.get("mutation.targets")
    # Each file in turn, after the files before it: a glob of the standard file may repeat a critical one.
    steps = (
        ("zones.critical", (critical, [], [], None)),
        ("zones.standard", (critical, standard, [], None)),
        ("zones.exemptions", (critical, standard, exemptions, None)),
        ("mutation.targets", (critical, standard, exemptions, targets)),
    )
    for key, parts in steps:
        found = grammar(*parts, names=names, target_name=base.get("mutation.targets", ""))
        if found:
            return f"{base.get(key)} at the merge base breaks the zone grammar: {found[0]}"
    return None


def _read_base(cfg: Config, commit: str) -> BaseSide:
    """The profile at `commit` and the policy files it names, read through git. It never raises: a
    problem is the reason of the side."""
    profile = _profile_path(cfg)
    if profile is None:
        return BaseSide(None, reason="the profile is outside the repository")
    try:
        raw = blob_at(cfg.root, commit, profile)
    except ReportError as exc:
        return BaseSide(profile, reason=str(exc))
    if raw is None:
        return BaseSide(profile, reason="no profile at the merge base")
    text = _decode(raw)
    if text is None:
        return BaseSide(profile, True, reason=f"{BASE_PROFILE} is not valid UTF-8")
    try:
        data = tomllib.loads(text)
    except (ValueError, RecursionError):  # no stdlib text: it differs between versions
        return BaseSide(profile, True, reason=f"{BASE_PROFILE} is not TOML")
    base = Config(cfg.root, cfg.path, data)
    try:
        validate(data)
    except ConfigError as exc:
        return BaseSide(profile, True, reason=f"{BASE_PROFILE} is invalid: {exc}", parsed=base)
    lines: dict[str, list[str]] = {}
    for key in POLICY_FILES:
        name = base.get(key)
        if name is None:
            continue
        try:
            blob = blob_at(cfg.root, commit, name)
        except ReportError as exc:
            return BaseSide(profile, True, base, lines, str(exc), base)
        if blob is None:
            return BaseSide(profile, True, base, lines, f"{name} is missing at the merge base", base)
        text = _decode(blob)
        if text is None:
            return BaseSide(profile, True, base, lines, f"{name} at the merge base is not valid UTF-8", base)
        lines[key] = records(text)
    return BaseSide(profile, True, base, lines, _grammar_problem(base, lines), base)


def _side(args: argparse.Namespace, cfg: Config) -> BaseSide | None:
    """The side of the merge base, read once and kept in args.base_side; None without --base or
    without a merge base."""
    commit = getattr(args, "base_commit", None)
    if getattr(args, "base", None) is None or commit is None:
        return None
    side = getattr(args, "base_side", None)
    if side is None:
        side = args.base_side = _read_base(cfg, commit)
    return side


def base_inputs(args: argparse.Namespace, cfg: Config) -> tuple[list[tuple[str, Path]], list[tuple[str, str]]]:
    """What the profile at the merge base names and the disk has: the profile and its policy files
    (label, path), and its source and test folders (kind, folder); no output may be one of those
    files or be under one of those folders. A profile there that fails the schema still names the
    files and folders of BaseSide.policy_files() and BaseSide.folders(). Without --base or without a
    merge base there are none, and nothing is read. A file or a folder behind a folder that cannot be
    listed cannot be ruled out, so it is kept. It never raises: a problem is kept for report()."""
    side = _side(args, cfg)
    if side is None:
        return [], []
    files: list[tuple[str, Path]] = []
    if side.found and _kept(cfg.root, side.profile):
        files.append((BASE_PROFILE, cfg.root / side.profile))
    for name in side.policy_files():
        if _kept(cfg.root, name):
            files.append((f"the policy file {name} of {BASE_PROFILE}", cfg.root / name))
    folders = [(kind, folder) for kind, folder in side.folders() if _kept(cfg.root, folder, folder=True)]
    return files, folders


def _kept(root: Path, path: str, *, folder: bool = False) -> bool:
    """Whether an input of the profile at the merge base is kept: anything at `path` with exactly
    its name, or a folder there; also when a folder on the way cannot be listed. One that the exact
    lookup does not find is kept when the system still finds it under any spelling (another case on
    Windows): anything there (os.path.lexists()), or a folder (os.path.isdir())."""
    try:
        present = present_exact(root, path, strict=True)
    except OSError:
        return True
    if not present:
        return os.path.isdir(root / path) if folder else os.path.lexists(root / path)
    return not folder or exists_exact(root, path, folder=True)


def in_classification(cfg: Config, path: str) -> bool:
    """Whether the repository-relative `path` is in the classification set of the profile by its
    name: under a folder of source.roots, matched by an include glob and by no exclude or generated
    glob."""
    return (
        root_of(path, cfg.get("source.roots", [])) is not None
        and matches_any(cfg.get("source.include", []), path)
        and not matches_any(cfg.get("source.exclude", []), path)
        and not matches_any(cfg.get("source.generated", []), path)
    )


def in_tests(cfg: Config, path: str) -> bool:
    """Whether the repository-relative `path` is in the test set of the profile by its name: under a
    folder of source.tests, matched by an include glob and by no generated glob."""
    return (
        root_of(path, cfg.get("source.tests", [])) is not None
        and matches_any(cfg.get("source.include", []), path)
        and not matches_any(cfg.get("source.generated", []), path)
    )


def _current_loc(cfg: Config, checked: CheckedPolicy) -> set[str]:
    """The LOC set of today, as `loc` takes it from the walk of the source and test folders."""
    return {path for path in {*checked.sets.walked_sources, *checked.sets.walked_tests} if in_loc_set(cfg, path)}


# The sets of measurement, in the order a subject names them: whether a path is in each by the
# profile at the merge base, and the current set as today's walk gives it.
SETS: tuple[tuple[str, Callable[[Config, str], bool], Callable[[Config, CheckedPolicy], set[str]]], ...] = (
    ("classification", in_classification, lambda cfg, checked: set(checked.sets.sources)),
    ("tests", in_tests, lambda cfg, checked: set(checked.sets.tests)),
    ("loc", in_loc_set, _current_loc),
)


def _folders(cfg: Config) -> list[str]:
    return [*cfg.get("source.roots", []), *cfg.get("source.tests", [])]


def _moves(root: Path, commit: str, folders: list[str], universe: set[str], renames: dict[str, str]) -> dict[str, str]:
    """Current path -> path at `commit` of each file found under another path: the `renames` git
    sees, then each untracked regular file of `universe` under `folders`, in sorted order, that has
    the object id of a file at `commit` under `folders` that `universe` no longer has and that is
    not the old side of a rename; each such file pairs once. An untracked file with the object id
    of the file at its own path at `commit` did not move, and never pairs."""
    moves = dict(renames)
    loose = [
        path
        for path in untracked_under(root, folders)
        if path in universe and path not in moves and not is_link(os.path.join(root, path))
    ]
    if not loose:
        return moves
    renamed = set(moves.values())
    at_commit = tree_files(root, commit, folders)
    pool: dict[str, list[str]] = {}
    for path, oid in sorted(at_commit.items()):
        if path not in universe and path not in renamed:
            pool.setdefault(oid, []).append(path)
    if not pool:
        return moves
    ids = blob_ids(root, loose)
    for path in loose:
        if at_commit.get(path) == ids[path]:  # unchanged at its own path
            continue
        candidates = pool.get(ids[path])
        if candidates:
            moves[path] = candidates.pop(0)
    return moves


def _has(cfg: Config, *keys: str) -> bool:
    return all(cfg.get(key) is not None for key in keys)


def _current_lines(checked: CheckedPolicy, key: str) -> list[str]:
    """The lines of a current policy file; the checked policy has read it as UTF-8."""
    return records(checked.raw[key].decode("utf-8")) if key in checked.raw else []


def _zone_items(
    base: Config, lines: dict[str, list[str]], checked: CheckedPolicy, moves: dict[str, str], today: date
) -> list[Item]:
    """The zone of each file of the classification set at both sides: a file has a zone at the merge
    base only when that side classified it, by the path it had there."""
    if not _has(base, "zones.base", "zones.critical", "zones.standard"):
        return []
    sources = [path for path in checked.sets.sources if in_classification(base, moves.get(path, path))]
    if not sources:
        return []
    names = Names(base.get("zones.critical"), base.get("zones.standard"), base.get("zones.exemptions", ""))
    old = classify(
        lines["zones.critical"],
        lines["zones.standard"],
        [],
        [moves.get(path, path) for path in sources],
        base=base.get("zones.base"),
        names=names,
        today=today,
        max_days=base.exemption_max_days,
    ).zones
    items = []
    for path in sources:
        was, now = old.get(moves.get(path, path)), checked.classification.zones.get(path)
        if was is None or now is None or was == now:
            continue
        subject, moved = (f"{was}->{now}",), _moved(moves.get(path))
        if ZONE_NAME.fullmatch(was) and now == STANDARD_ZONE:
            items.append(Item("critical-file-left-zone", path, subject, _plain(f"left zone {was} for {now}") + moved))
        else:
            items.append(Item("zone-changed", path, subject, _plain(f"zone {was} -> {now}") + moved))
    return items


def _policy_items(
    cfg: Config, base: Config, lines: dict[str, list[str]], checked: CheckedPolicy, moves: dict[str, str]
) -> list[Item]:
    """The zone headers, the exemptions and the mutation targets at both sides. A current file is
    known at the merge base by the path it moved from; a file that did not move, at the old path of
    another file's move, is new: it has no path there."""
    items: list[Item] = []
    if "zones.critical" in lines:
        open_zones = set(zone_names(_current_lines(checked, "zones.critical")))
        critical = cfg.get("zones.critical")
        for zone in zone_names(lines["zones.critical"]):
            if zone not in open_zones:
                items.append(Item("zone-removed", critical, (zone,), _plain(f"zone {zone} removed")))
    if not _has(base, "zones.base"):
        return items
    old_base, new_base = base.get("zones.base"), cfg.get("zones.base")
    forward = {old: new for new, old in moves.items()}

    def base_path(path: str) -> str | None:
        if path in moves:
            return moves[path]
        return None if path in forward else path

    before = exemption_entries(lines.get("zones.exemptions", []), old_base)
    for path, until in exemption_entries(_current_lines(checked, "zones.exemptions"), new_base).items():
        old, at_base = moves.get(path), base_path(path)
        was = None if at_base is None else before.get(at_base)
        if was is None:
            detail = _plain("exempt until ") + ((until.isoformat(), True),) + _moved(old)
            items.append(Item("exemption-added", path, (until.isoformat(),), detail))
        elif until > was:
            change = f"{was.isoformat()}->{until.isoformat()}"
            dates = ((was.isoformat(), True), (" to ", False), (until.isoformat(), True))
            detail = _plain("exemption extended from ") + dates + _moved(old)
            items.append(Item("exemption-extended", path, (change,), detail))
    targets = target_files(lines["mutation.targets"], old_base) if "mutation.targets" in lines else []
    current_targets = list(checked.target_files or ())
    # The current classified file of each merge-base path; one at most, as base_path() never repeats one.
    holders = {at_base: path for path in checked.sets.sources if (at_base := base_path(path)) is not None}
    listed = set(current_targets)
    for target in dict.fromkeys(targets):
        path = holders.get(target)
        if path is not None and path not in listed:
            detail = _plain("no longer a mutation target") + _moved(target if path != target else None)
            items.append(Item("mutation-target-removed", path, ("target",), detail))
    known = set(targets)
    for path in current_targets:
        if base_path(path) not in known:
            detail = _plain("a new mutation target") + _moved(moves.get(path))
            items.append(Item("mutation-target-added", path, ("target",), detail))
    return items


def _profile_items(cfg: Config, base: Config, profile: str) -> list[Item]:
    """The keys of the profile at both sides: thresholds, full-run suites, skip patterns, check
    sections, known variation and the tool."""
    items: list[Item] = []
    for key, value, lower_weakens in THRESHOLDS:
        was, now = value(base), value(cfg)
        if was == now:
            continue
        lowered = now < was
        kind = "threshold-lowered" if lowered == lower_weakens else "threshold-tightened"
        detail = _plain(f"{key} {'lowered' if lowered else 'raised'} from ")
        detail += ((_number(was), True), (" to ", False), (_number(now), True))
        items.append(Item(kind, profile, (key, f"{_number(was)}->{_number(now)}"), detail))
    suites = {suite["name"] for suite in cfg.get("coverage.full_run_suites", [])}
    for name in dict.fromkeys(suite["name"] for suite in base.get("coverage.full_run_suites", [])):
        if name not in suites:
            detail = (("full-run suite ", False), (name, True), (" removed", False))
            items.append(Item("full-run-suite-removed", profile, (name,), detail))
    languages = {lang.name: lang for lang in cfg.languages}
    for lang in base.languages:
        now = languages.get(lang.name)
        for pattern in dict.fromkeys(lang.skip_patterns):
            if now is None or pattern not in now.skip_patterns:
                detail = _plain("skip pattern ") + ((pattern, True),) + _plain(" of ") + ((lang.name, True),)
                items.append(Item("skip-pattern-removed", profile, (lang.name, pattern), detail + _plain(" removed")))
    sections = cfg.get("check.sections", [])
    for name in base.get("check.sections", []):
        if name not in sections:
            detail = _plain("section ") + ((name, True),) + _plain(" removed from check.sections")
            items.append(Item("section-removed", profile, (name,), detail))
    for cls, method, line, mutator in _known_variation(cfg):
        if (cls, method, line, mutator) not in base.known_variation:
            mutant = f"{cls}.{method}:{line}:{mutator}"
            detail = (("known variation ", False), (mutant, True), (" added", False))
            items.append(Item("known-variation-added", profile, (f"{cls}.{method}", str(line), mutator), detail))
    items += _tool_items(cfg, base, profile)
    return items


def _known_variation(cfg: Config) -> list[tuple[str, str, int, str]]:
    """The [[mutation.known_variation]] entries of the profile, in file order."""
    entries = cfg.get("mutation.known_variation", [])
    return [(entry["class"], entry["method"], entry["line"], entry["mutator"]) for entry in entries]


def _shown_value(value: str | None) -> Detail:
    """A value of the profile as a code span piece, or `none` as plain text when it is not set."""
    return (("none", False),) if value is None else ((value, True),)


def _tool_items(cfg: Config, base: Config, profile: str) -> list[Item]:
    """The [tool] table at both sides: a checksum removed (whatever the version, also with [tool]
    gone) or changed, unless today names another version (a version unset at both sides or removed
    today included), and a version changed, added or removed, or the table added or removed without
    a version."""
    items: list[Item] = []
    was, now = base.get("tool.version"), cfg.get("tool.version")
    old_sum, new_sum = base.get("tool.sha256"), cfg.get("tool.sha256")
    same_version = was == now
    if old_sum is not None and (new_sum is None or (new_sum != old_sum and (same_version or now is None))):
        change = f"{old_sum}->{new_sum or 'none'}"
        detail = _plain("tool sha256 of version ") + _shown_value(was) + _plain(" changed: ")
        detail += _shown_value(old_sum) + _plain("->") + _shown_value(new_sum)
        items.append(Item("tool-checksum-changed", profile, (change,), detail))
    if not same_version or (base.get("tool") is None) != (cfg.get("tool") is None):
        change = f"{'none' if was is None else was}->{'none' if now is None else now}"
        if same_version:  # the table alone came or went
            detail = (("[tool]", True), (" removed" if cfg.get("tool") is None else " added", False))
        else:
            detail = _plain("tool version ") + _shown_value(was) + _plain(" -> ") + _shown_value(now)
        items.append(Item("tool-version-changed", profile, (change,), detail))
    return items


def _measured_items(
    cfg: Config, base: Config, checked: CheckedPolicy, universe: set[str], moves: dict[str, str]
) -> list[Item]:
    """Each file of the current tree that a set of measurement had at the merge base and has no more:
    the merge base judges it by its path there, today it is in a set only when today's walk has it."""
    sets = [(name, member, current(cfg, checked)) for name, member, current in SETS]
    items = []
    for path in sorted(universe):
        old = moves.get(path)
        left = [name for name, member, now in sets if member(base, path if old is None else old) and path not in now]
        if left:
            detail = _plain(f"left the {', '.join(left)} set{'s' if len(left) > 1 else ''}") + _moved(old)
            items.append(Item("measurement-excluded", path, ("+".join(left),), detail))
    return items


def _unreadable(root: Path, exc: OSError) -> str:
    """The reason of a folder that cannot be listed, as walk() words it for a folder it cannot read."""
    try:
        folder = Path(exc.filename).relative_to(root).as_posix()
    except (TypeError, ValueError):  # no file name, or one outside the root
        folder = exc.filename
    return f"{BASE_FOLDER}: cannot read {folder}: {exc.strerror or exc}"


def _model(cfg: Config, commit: str, side: BaseSide, checked: CheckedPolicy, today: date) -> list[Item]:
    """The weakening and the info items of the policy model. The universe is every file walked under
    the folders of both sides (a folder only the merge base lists and that is gone from disk is left
    out, as is a dangling link or a file there) and every file git sees as renamed to a path outside
    all of them. A git failure, or a folder only the merge base lists that cannot be walked, that a
    folder on its way hides or that is a link that cannot be followed, raises ReportError."""
    base = side.cfg
    listed = {normalize(folder) for folder in _folders(cfg)}
    extra = [folder for folder in _folders(base) if normalize(folder) not in listed]
    present = []
    for folder in extra:
        try:
            if not present_exact(cfg.root, folder, strict=True):
                continue
            if exists_exact(cfg.root, folder, folder=True):
                present.append(folder)
                continue
            os.stat(cfg.root / folder)  # no folder: only a link that cannot be followed raises here
        except (FileNotFoundError, NotADirectoryError):  # a dangling link, or a link through a file
            continue
        except OSError as exc:
            raise ReportError(_unreadable(cfg.root, exc)) from None
    try:
        walked = walk(cfg.root, BASE_FOLDER, present)
    except ConfigError as exc:
        raise ReportError(str(exc)) from None
    universe = {*checked.sets.walked_sources, *checked.sets.walked_tests, *walked}
    folders = list(dict.fromkeys([*_folders(cfg), *_folders(base)]))
    renames = renames_since(cfg.root, commit, ["."])
    universe |= {
        path
        for path in renames
        if path not in universe and root_of(path, folders) is None and exists_exact(cfg.root, path)
    }
    moves = _moves(cfg.root, commit, folders, universe, renames)
    items = _zone_items(base, side.lines, checked, moves, today)
    items += _measured_items(cfg, base, checked, universe, moves)
    items += _policy_items(cfg, base, side.lines, checked, moves)
    items += _profile_items(cfg, base, side.profile)
    return items


def _file_items(cfg: Config, commit: str, side: BaseSide) -> tuple[list[Item], str | None]:
    """The policy files that changed since `commit`: the profile, the current policy files and the
    names of the policy files at the merge base, as git counts their lines; the lines of an
    untracked file are added to what git counts for its path (a file removed from the index but kept
    on disk is +N/-N). An untracked link is one added line and is never followed, and an untracked
    entry that is no regular file is left out. Returns the items and, when an untracked file cannot
    be read or git fails to count the lines of a binary file, the first such problem, which keeps the
    other items; that path gets none. A failure of `git diff --numstat` raises ReportError."""
    names = [side.profile] if side.profile is not None else []
    names += [cfg.get(key) for key in POLICY_FILES if cfg.get(key) is not None]
    names += side.policy_files()
    wanted = list(dict.fromkeys(names))
    rows = [row for row in numstat_since(cfg.root, commit, wanted) if row[2] in wanted]
    binary = {path for added, deleted, path in rows if added is None or deleted is None}
    counts: dict[str, list[int]] = {}
    for added, deleted, path in rows:
        if path not in binary:
            total = counts.setdefault(path, [0, 0])
            total[0] += added
            total[1] += deleted
    problem = None
    failed: set[str] = set()
    for path in sorted(binary):
        try:
            counts[path] = list(binary_counts_since(cfg.root, commit, path))
        except ReportError as exc:
            problem = problem or str(exc)
            failed.add(path)
    for path in untracked_under(cfg.root, wanted):
        file = cfg.root / path
        if path not in wanted or path in failed:
            continue
        if is_link(str(file)):
            added = 1
        elif not os.path.isfile(file):
            continue
        else:
            try:
                added = count_file_lines(file)
            except OSError as exc:
                problem = problem or f"{path}: cannot read: {exc.strerror or exc}"
                continue
        counts.setdefault(path, [0, 0])[0] += added
    items = []
    for path, (added, deleted) in counts.items():
        change = f"+{added}/-{deleted}"
        items.append(Item("policy-file-changed", path, (change,), _plain(f"{change} lines")))
    return items, problem


def _markdown(ref: str, commit: str | None, reason: str | None, items: list[Item], counts: dict[str, int]) -> list[str]:
    """The subsection: the line of the comparison, then at most ITEMS_SHOWN items of each kind."""
    head = f"Against {code_span(ref)}" + ("" if commit is None else f" (merge-base {commit[:10]})")
    if reason is None:
        head += f": {counts['weakening']} weakening, {counts['info']} info."
    else:
        head += f": not evaluated ({code_span(reason)})."
    lines = ["", f"### {TITLE}", "", head]
    if items:
        lines.append("")
    for kind, _ in KINDS:
        found = [item for item in items if item.kind == kind]
        lines += [item.markdown() for item in found[:ITEMS_SHOWN]]
        if len(found) > ITEMS_SHOWN:
            lines.append(f"- ... (+{len(found) - ITEMS_SHOWN} more)")
    return lines


def _publish(rep: Report, ref: str, commit: str | None, reason: str | None, items: list[Item]) -> None:
    """The flags, data.changes, the subsection, the annotation and the verdict suffix."""
    items = sorted(items, key=lambda item: (_ORDER[item.kind], item.path, item.subject))
    counts = {"weakening": 0, "info": 0}
    by_kind: dict[str, int] = {}
    for item in items:
        counts[SEVERITY[item.kind]] += 1
        by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
        rep.flag(item.kind, SEVERITY[item.kind], item.path, item.subject, item.text())
    rep.data["changes"] = {
        "ref": ref,
        "commit": commit,
        "evaluated": reason is None,
        "reason": reason,
        "weakening": counts["weakening"],
        "info": counts["info"],
    }
    rep.md += _markdown(ref, commit, reason, items, counts)
    if reason is not None:  # only info items then: one annotation of this section at most
        rep.annotate("warning", TITLE, f"policy changes not evaluated: {one_line(reason)}")
    elif counts["weakening"]:
        weakening = [kind for kind, severity in KINDS if severity == "weakening" and kind in by_kind]
        shown = ", ".join(f"{kind} {by_kind[kind]}" for kind in weakening)
        rep.annotate("warning", TITLE, f"{counts['weakening']} weakening change(s): {shown}")
    if reason is None:
        rep.verdict += f"; policy changes: {counts['weakening']} weakening, {counts['info']} info"
    else:
        rep.verdict += f"; policy changes not evaluated ({reason})"


def report(args: argparse.Namespace, cfg: Config, checked: CheckedPolicy, rep: Report, today: date) -> None:
    """Compare the policy at the merge base of --base with the checked current one into the section:
    its flags, data.changes, the subsection of the Markdown, the warning when a change weakens the
    policy or when the model is not evaluated, and the suffix of the verdict. The command line has
    set args.base_commit; base_inputs() may have read the side of the merge base already."""
    ref, commit = args.base, getattr(args, "base_commit", None)
    if commit is None:
        _publish(rep, ref, None, f"no merge-base with {ref}", [])
        return
    side = _side(args, cfg)
    reason = side.reason
    items: list[Item] = []
    try:
        found, problem = _file_items(cfg, commit, side)
        items += found
        reason = reason or problem
    except ReportError as exc:
        reason = reason or str(exc)
    if reason is None:
        try:
            items += _model(cfg, commit, side, checked, today)
        except ReportError as exc:
            reason = str(exc)
    _publish(rep, ref, commit, reason, items)
