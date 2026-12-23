"""Reconcile verified lessons with the subject's existing experience (#1344 step 3).

Verification says what each proposed lesson's evidence establishes; this says what
that may change in what Rey already knows about the subject -- and refuses the rest.
The existing experience is the governed read's (``Control.ai_experiences``): every
generation of the subject, with its state, authority, staleness and verified claims.

The rules (user, 2026-11-12):

- **introduce** -- a key the subject has never recorded, proposed as a validated or
  candidate lesson.
- **consolidate** -- a validated lesson whose verified claims are exactly the
  authoritative experience's: a new generation of that identity, citing it. More
  evidence never makes a generation more authoritative than the one it supports.
- **validate** -- a validated lesson for a key with no authoritative experience yet.
- **invalidate** -- an authoritative experience a verified claim contradicts (the same
  column, present against absent): a rejected generation of that identity.
- **refuse** -- a validated lesson whose verified claims differ from the authoritative
  experience of the same key: never merged automatically.
- **leave** -- anything not validated, for a key already recorded: unverified claims
  never alter what is recorded. A rejected proposal of a new key changes nothing.

Claims are compared as what they assert -- kind, source and identity -- never by key
or statement. ExperiencePublisher applies these rules (``reconcile``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from rey_lib.ai.experience.verification import VerifiedLesson

__all__ = [
    "CONSOLIDATE", "INTRODUCE", "INVALIDATE", "LEAVE", "REFUSE", "VALIDATE",
    "Reconciled",
]

INTRODUCE: Final = "introduce"
CONSOLIDATE: Final = "consolidate"
VALIDATE: Final = "validate"
INVALIDATE: Final = "invalidate"
REFUSE: Final = "refuse"
LEAVE: Final = "leave"

@dataclass(frozen=True)
class Reconciled:
    """What one verified lesson may change, and why."""

    lesson: VerifiedLesson
    action: str
    reason: str
    #: The authoritative experience consolidated, or the one a validation follows.
    supports: int | None = None
    #: The authoritative experiences this lesson's verified claims contradict.
    invalidates: tuple[int, ...] = field(default_factory=tuple)
