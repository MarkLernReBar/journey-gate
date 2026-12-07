"""Environment preflight: find a missing piece before any journey runs, name it once.

Every check runs once per session before the first journey, and each journey declares
the checks it ``needs``. A failed check turns dependent journeys into ``BLOCKED-ENV``
with a one-line cause instead of a misleading product ``FAIL``, while journeys that do
not need that dependency still run.

A check returns ``None`` when ready, raises :class:`~journey_gate.verdicts.EnvironmentNotReady`,
or returns a cause string when unready. Any other exception is caught and reported as
the cause too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from journey_gate.verdicts import EnvironmentNotReady

Check = Callable[[], "str | None"]


@dataclass
class Preflight:
    checks: dict[str, Check] = field(default_factory=dict)

    def register(self, name: str, check: Check) -> None:
        if name in self.checks:
            raise ValueError(f"preflight check {name!r} is already registered")
        self.checks[name] = check

    def run(self) -> dict[str, str | None]:
        """``{name: None}`` for a ready piece, ``{name: "<one-line cause>"}`` otherwise."""
        results: dict[str, str | None] = {}
        for name, check in self.checks.items():
            try:
                cause = check()
            except EnvironmentNotReady as err:
                cause = err.cause
            except Exception as err:  # noqa: BLE001 - a crashing check is an unready env
                cause = f"{type(err).__name__}: {err}"
            results[name] = _one_line(cause) if cause else None
        return results


def _one_line(cause: str) -> str:
    text = " ".join(str(cause).split())
    return text[:300]


def failed(results: dict[str, str | None]) -> dict[str, str]:
    return {name: cause for name, cause in results.items() if cause}
