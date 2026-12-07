"""The ledger undoes what a journey made; the clock moves only forward; polls are bounded."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from journey_gate.clock import JourneyClock
from journey_gate.ledger import Ledger, TeardownError
from journey_gate.poll import MAX_TIMEOUT_S, ReadBackTimeout, eventually, read_back


class _ClockTarget:
    @staticmethod
    def now() -> datetime:
        return datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc)


# -- ledger ------------------------------------------------------------------------


def test_teardown_undoes_in_reverse_creation_order():
    undone: list[str] = []
    book = Ledger("run1")
    book.created("hubspot", "company", "c1", undo=lambda: undone.append("c1"))
    book.created("hubspot", "contact", "p1", undo=lambda: undone.append("p1"))
    book.created("shell", "lane", "l1", undo=lambda: undone.append("l1"))

    book.teardown()

    assert undone == ["l1", "p1", "c1"]


def test_a_failing_undo_does_not_stop_the_others_and_is_reported():
    undone: list[str] = []
    book = Ledger("run1")
    book.created("hubspot", "company", "c1", undo=lambda: undone.append("c1"))
    book.created("hubspot", "contact", "p1", undo=lambda: 1 / 0)
    book.created("hubspot", "lead", "l1", undo=lambda: undone.append("l1"))

    with pytest.raises(TeardownError) as caught:
        book.teardown()

    assert undone == ["l1", "c1"]
    assert [(e.kind, e.ident) for e, _ in caught.value.failures] == [("contact", "p1")]
    assert "hubspot:contact:p1: ZeroDivisionError" in str(caught.value)


def test_teardown_runs_when_the_journey_body_raises():
    undone: list[str] = []
    book = Ledger("run1")
    with pytest.raises(AssertionError):
        try:
            book.created("hubspot", "contact", "p1", undo=lambda: undone.append("p1"))
            raise AssertionError("the product did the wrong thing")
        finally:
            book.teardown()
    assert undone == ["p1"]


def test_nothing_may_be_created_after_teardown():
    book = Ledger("run1")
    book.teardown()
    with pytest.raises(RuntimeError):
        book.created("shell", "lane", "l1")


# -- clock -------------------------------------------------------------------------


def test_the_installed_clock_patches_targets_and_restores_on_exit():
    clock = JourneyClock.at("2026-12-02T17:00:00+00:00")
    target = f"{__name__}._ClockTarget.now"
    with clock.installed(targets=(target,)):
        assert _ClockTarget.now() == datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
        clock.advance(minutes=61)
        assert _ClockTarget.now() == datetime(2026, 12, 2, 18, 1, tzinfo=timezone.utc)
    assert _ClockTarget.now() == datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc)


def test_the_clock_never_moves_backward_and_needs_an_aware_start():
    clock = JourneyClock.at("2026-12-02T17:00:00+00:00")
    with pytest.raises(ValueError):
        clock.advance(minutes=-1)
    with pytest.raises(ValueError):
        clock.set(datetime(2026, 12, 1, tzinfo=timezone.utc))
    with pytest.raises(ValueError):
        JourneyClock(datetime(2026, 12, 2))


# -- poll --------------------------------------------------------------------------


class _Ticker:
    def __init__(self):
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.now += seconds


def test_eventually_returns_the_read_once_the_predicate_holds():
    ticker, reads = _Ticker(), iter([None, None, {"status": "completed"}])
    got = eventually(
        lambda: next(reads),
        lambda v: v is not None,
        what="enrollment completed",
        timeout=5,
        interval=1,
        monotonic=ticker.monotonic,
        pause=ticker.pause,
    )
    assert got == {"status": "completed"}
    assert ticker.now == 2.0


def test_eventually_times_out_with_the_last_observed_value():
    ticker = _Ticker()
    with pytest.raises(ReadBackTimeout) as caught:
        eventually(
            lambda: {"status": "active"},
            lambda v: v["status"] == "completed",
            what="enrollment completed",
            timeout=3,
            interval=1,
            monotonic=ticker.monotonic,
            pause=ticker.pause,
        )
    assert caught.value.last == {"status": "active"}
    assert caught.value.reads == 4
    assert "last read: {'status': 'active'}" in str(caught.value)
    assert isinstance(caught.value, AssertionError)


@pytest.mark.parametrize("timeout", [0, -1, MAX_TIMEOUT_S + 1])
def test_eventually_refuses_an_unbounded_or_empty_wait(timeout):
    with pytest.raises(ValueError):
        eventually(lambda: 1, bool, what="x", timeout=timeout)


def test_read_back_is_one_read():
    calls: list[int] = []
    assert read_back(lambda: calls.append(1) or 7, what="value") == 7
    assert calls == [1]
