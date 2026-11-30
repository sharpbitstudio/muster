"""Flags: what a section saw weaken the policy or the tests, or only notes, beside its verdict.

A flag changes no exit code, no violation and no verdict. The envelope lists the flags of its
sections in the order of the sections, each with an id: its kind, its path and its subject, each part
percent-encoded for %, : and #, joined by colons, then # and how many flags of the same identity
came before it in the envelope, plus one. The id is opaque: it is compared as a whole.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

SEVERITIES = ("weakening", "info")


@dataclass(frozen=True)
class Flag:
    kind: str
    severity: str  # one of SEVERITIES
    section: str  # the name of the section that made it
    path: str | None  # a repository-relative POSIX path, or None for a flag about no file
    subject: tuple[str, ...]  # the parts of what changed, a compound subject in several parts
    detail: str  # one line of text

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:  # a bug of the section, not an input error
            raise ValueError(f"flag severity {self.severity!r} is none of {', '.join(SEVERITIES)}")
        subject = self.subject
        if not isinstance(subject, tuple) or not subject or not all(isinstance(part, str) for part in subject):
            raise TypeError(f"flag subject {subject!r} is not a non-empty tuple of str")  # a bug as well
        if "".join(self.detail.splitlines()) != self.detail:  # a line boundary of str.splitlines(): a bug too
            raise ValueError(f"flag detail {self.detail!r} is not one line")


def encode(part: str) -> str:
    """A part of an id, with %, : and # percent-encoded, so that no part can look like two."""
    return part.replace("%", "%25").replace(":", "%3A").replace("#", "%23")


def identity(flag: Flag) -> str:
    """The id of a flag without its number: kind, encoded path (empty for none) and encoded subject."""
    return f"{flag.kind}:{encode(flag.path or '')}:{':'.join(encode(part) for part in flag.subject)}"


def with_ids(flags: Sequence[Flag]) -> list[dict]:
    """The flags as the envelope carries them, in the given order; each id ends in # and the count,
    from 1, of the flags of its identity so far in the list. The path is given as it is, or None."""
    counts: dict[str, int] = {}
    items = []
    for flag in flags:
        key = identity(flag)
        counts[key] = counts.get(key, 0) + 1
        items.append(
            {
                "id": f"{key}#{counts[key]}",
                "kind": flag.kind,
                "severity": flag.severity,
                "section": flag.section,
                "path": flag.path,
                "detail": flag.detail,
            }
        )
    return items
