"""Read-back asserts: poll a door until the state is there, within a bounded time.

State a product writes asynchronously (an outbox dispatch, a sweep side effect, a
webhook handler) is asserted by reading it back, never by sleeping a fixed interval.
:func:`eventually` calls ``read`` until ``until(value)`` holds or ``timeout`` seconds
of wall clock pass, and on timeout raises :class:`ReadBackTimeout` carrying the last
observed value so the report's ``observed`` column shows what was actually there.

Every journey step ends in :func:`eventually` or :func:`read_back`. The verdict lint
(:mod:`journey_gate.lint`) checks that each journey asserts on a value one of them returned.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

T = TypeVar("T")

DEFAULT_TIMEOUT_S = 10.0
DEFAULT_INTERVAL_S = 0.05
#: A step may not wait longer than this: a slower read is an environment problem.
MAX_TIMEOUT_S = 60.0


class ReadBackTimeout(AssertionError):
    """The read never satisfied the predicate. An AssertionError: it is a product FAIL."""

    def __init__(self, what: str, last: Any, reads: int, waited_s: float):
        self.what, self.last, self.reads, self.waited_s = what, last, reads, waited_s
        super().__init__(
            f"{what}: not observed after {reads} read(s) in {waited_s:.2f}s; last read: {last!r}"
        )


@dataclass(frozen=True)
class Observed:
    """A value read back through a door, with how many reads it took."""

    value: Any
    reads: int
    waited_s: float


def eventually(
    read: Callable[[], T],
    until: Callable[[T], bool],
    *,
    what: str,
    timeout: float = DEFAULT_TIMEOUT_S,
    interval: float = DEFAULT_INTERVAL_S,
    monotonic: Callable[[], float] = time.monotonic,
    pause: Callable[[float], None] = time.sleep,
) -> T:
    """Return ``read()`` once ``until`` holds; raise :class:`ReadBackTimeout` otherwise."""
    if not 0 < timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT_S}] seconds, got {timeout}")
    if interval <= 0:
        raise ValueError("interval must be positive")
    started = monotonic()
    reads = 0
    last: Any = None
    while True:
        last = read()
        reads += 1
        if until(last):
            return last
        waited = monotonic() - started
        if waited >= timeout:
            raise ReadBackTimeout(what, last, reads, waited)
        pause(min(interval, max(timeout - waited, 0.0)))


def read_back(read: Callable[[], T], *, what: str) -> T:
    """One read with no wait, for state the product writes before it answers."""
    del what
    return read()
