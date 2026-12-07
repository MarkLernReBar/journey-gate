"""The verdict vocabulary and the row shape every journey step reports.

A journey step ends in exactly one of four verdicts:

* ``PASS``        observed equals expected, read back through a door.
* ``FAIL``        the product does not do what the step expects. Only a product
                  assertion produces it: an environment problem never does.
* ``BLOCKED-ENV`` a precondition of the run is missing (the preflight said so, or a
                  door could not reach its backing service). It names one cause.
* ``KNOWN-GAP``   a gap already recorded in the spec, run as a strict expected
                  failure: if the product starts doing the right thing the run turns
                  red, so a closed gap is noticed and the marker removed.

The row columns are the results table: ``step | title | status | door | expected |
observed | verdict | evidence``. ``status`` is the delta status (KEEP, CHANGED,
NEW) and is carried through unchanged.
"""

from __future__ import annotations

import enum
from dataclasses import asdict, dataclass, field
from typing import Any


class Verdict(str, enum.Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED_ENV = "BLOCKED-ENV"
    KNOWN_GAP = "KNOWN-GAP"

    def __str__(self) -> str:
        return self.value


#: Delta statuses a journey step can carry.
STEP_STATUSES = frozenset({"KEEP", "CHANGED", "NEW"})


class Door(str, enum.Enum):
    """The typed doors a step may act and read through."""

    UI = "ui"
    UI_REST = "ui_rest"
    SHELL = "shell"
    HUBSPOT = "hubspot"
    MAILGUN = "mailgun"


DOORS = frozenset(door.value for door in Door)

#: Test levels for a spec row: unit, table-driven integration, or end-to-end journey.
LEVELS = ("unit", "integration", "journey")

ROW_COLUMNS = ("step", "title", "status", "door", "expected", "observed", "verdict", "evidence")


class EnvironmentNotReady(RuntimeError):
    """Raised by a door or preflight when the run environment is missing a piece.

    The reporter turns it into BLOCKED-ENV with ``cause`` as the one-line reason, never
    into FAIL: a red caused by the environment is not a verdict about the product.
    """

    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause


@dataclass
class Row:
    step: str
    status: str
    door: str
    expected: str
    #: A short plain-English name for the journey so report readers know what ran.
    title: str = ""
    observed: str = ""
    verdict: Verdict = Verdict.FAIL
    evidence: dict[str, Any] = field(default_factory=dict)
    nodeid: str = ""
    duration_s: float = 0.0
    level: str = "journey"
    #: Wall seconds per pytest phase (setup / call / teardown).
    phase_s: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in STEP_STATUSES:
            raise ValueError(f"{self.step}: status {self.status!r} is not one of {sorted(STEP_STATUSES)}")
        try:
            Door(self.door)
        except ValueError:
            raise ValueError(f"{self.step}: door {self.door!r} is not one of {sorted(DOORS)}") from None
        if not str(self.expected).strip():
            raise ValueError(f"{self.step}: a step must say what it expects")
        if self.level not in LEVELS:
            raise ValueError(f"{self.step}: level {self.level!r} is not one of {list(LEVELS)}")

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["verdict"] = str(self.verdict)
        return data
