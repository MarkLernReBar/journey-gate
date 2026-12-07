"""The created-id ledger: everything a journey creates is undone, even when it fails.

Every door that creates a record registers an undo callable here. The fixture that owns
the ledger calls :meth:`Ledger.teardown` from a ``finally`` block, so a failing
assertion, an exception inside a door, or a KeyboardInterrupt still runs the undo list.
Undo runs in reverse creation order (LIFO: a contact created after its company is
removed before it). One failing undo does not stop the others; every failure is
collected and raised together so leaks are reported rather than swallowed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class Entry:
    door: str
    kind: str
    ident: str
    undo: Callable[[], Any] | None = field(default=None, compare=False, repr=False)


class TeardownError(RuntimeError):
    """One or more undo steps failed; ``failures`` names each entry and its error."""

    def __init__(self, failures: list[tuple[Entry, BaseException]]):
        self.failures = failures
        lines = [f"{e.door}:{e.kind}:{e.ident}: {type(err).__name__}: {err}" for e, err in failures]
        super().__init__("teardown left records behind:\n  " + "\n  ".join(lines))


class Ledger:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self._entries: list[Entry] = []
        self._closed = False

    def created(self, door: str, kind: str, ident: Any, undo: Callable[[], Any] | None = None) -> Any:
        """Record one created thing; returns ``ident`` so a door can ``return ledger.created(...)``."""
        if self._closed:
            raise RuntimeError("the ledger is closed: nothing may be created after teardown")
        self._entries.append(Entry(door=door, kind=kind, ident=str(ident), undo=undo))
        return ident

    @property
    def entries(self) -> tuple[Entry, ...]:
        return tuple(self._entries)

    def as_rows(self) -> list[dict[str, str]]:
        return [{"door": e.door, "kind": e.kind, "id": e.ident} for e in self._entries]

    def teardown(self) -> list[Entry]:
        """Undo every entry, newest first. Returns what was undone; raises if any undo failed."""
        self._closed = True
        failures: list[tuple[Entry, BaseException]] = []
        undone: list[Entry] = []
        while self._entries:
            entry = self._entries.pop()
            if entry.undo is None:
                undone.append(entry)
                continue
            try:
                entry.undo()
            except BaseException as err:  # noqa: BLE001 - collect, never swallow
                failures.append((entry, err))
            else:
                undone.append(entry)
        if failures:
            raise TeardownError(failures)
        return undone
