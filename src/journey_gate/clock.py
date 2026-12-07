"""An injectable monotonic clock for scheduled work a journey would otherwise wait for.

Rather than waiting in real time for hourly sweeps, weekday send windows, or overnight
refills, a journey freezes ``now``, triggers the scheduled work directly, and advances
the clock strictly forward between steps.

``JourneyClock.installed()`` patches the target clock callables (defaulting to
``django.utils.timezone.now`` when Django is installed, or caller-supplied ``targets``)
for the duration of a ``with`` block. Wall-clock timing (``time.monotonic``) is never
patched, so :func:`journey_gate.poll.eventually` still bounds waits in real time.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Iterator, Sequence
from unittest import mock

DEFAULT_CLOCK_TARGETS: tuple[str, ...] = ("django.utils.timezone.now",)


class JourneyClock:
    def __init__(self, start: datetime):
        if start.tzinfo is None:
            raise ValueError("a journey clock starts at an aware datetime")
        self._now = start

    @classmethod
    def at(cls, iso: str) -> "JourneyClock":
        """Create a clock from an ISO-8601 timestamp (defaults naive input to UTC)."""
        value = datetime.fromisoformat(iso)
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_timezone.utc)
        return cls(value)

    def now(self) -> datetime:
        return self._now

    def advance(self, **delta: float) -> datetime:
        """Move forward (``minutes=61``, ``days=1``); a clock never moves backward."""
        step = timedelta(**delta)
        if step < timedelta(0):
            raise ValueError("a journey clock only moves forward")
        self._now = self._now + step
        return self._now

    def set(self, when: datetime) -> datetime:
        if when.tzinfo is None:
            raise ValueError("a journey clock requires an aware datetime")
        if when < self._now:
            raise ValueError("a journey clock only moves forward")
        self._now = when
        return self._now

    @contextlib.contextmanager
    def installed(
        self,
        extra_targets: Sequence[str] = (),
        *,
        targets: Sequence[str] | None = None,
    ) -> Iterator["JourneyClock"]:
        base = DEFAULT_CLOCK_TARGETS if targets is None else tuple(targets)
        all_targets = (*base, *extra_targets)
        with contextlib.ExitStack() as stack:
            for target in all_targets:
                stack.enter_context(mock.patch(target, side_effect=self.now))
            yield self
