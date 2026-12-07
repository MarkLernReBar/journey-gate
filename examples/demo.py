#!/usr/bin/env python3
"""Offline 5-second demonstration of journey-gate mechanical guarantees.

Runs with zero network calls and zero API keys:
1. AST verdict linter rejects tautological `assert True` and missing `read_back()`.
2. 4-state verdict algebra separates PASS, FAIL, BLOCKED-ENV, and strict KNOWN-GAP.
3. Monotonic JourneyClock freezes time and refuses backward jumps.
4. Deployed-target WriteGuard + LIFO Ledger block foreign writes and unwind in reverse order.
"""

from __future__ import annotations

import textwrap
from datetime import datetime, timezone

from journey_gate import (
    JourneyClock,
    Ledger,
    PhaseOutcome,
    Row,
    capture_revision_pinned_walk,
    classify,
    lint_source,
    run_broker_hop_proof,
    summarize,
)
from journey_gate.live_portal import RunNamespace, new_run_tag
from journey_gate.target import WriteGuard


def main() -> int:
    print("== 1. AST verdict linter ==")
    tautological = textwrap.dedent(
        """
        def test_agent_shortcut(door):
            door.post("/approve/", {})
            assert True

        def test_missing_readback(door):
            status, _ = door.post("/approve/", {})
            assert status == 200

        def test_real_journey(door):
            company = eventually(lambda: door.get("companies", "1"), bool, what="company synced")
            assert company["properties"]["status"] == "active"
        """
    )
    findings = lint_source(tautological, "test_sample.py")
    for finding in findings:
        print(f"  REJECTED: {finding}")
    assert len(findings) == 3

    print("\n== 2. 4-state verdict algebra ==")
    phases = [
        ("J1.1", "shell", "Create record", PhaseOutcome("call", "passed")),
        ("J1.2", "hubspot", "Sync properties", PhaseOutcome("call", "failed", "AssertionError", "expected 240, got 0")),
        ("J1.3", "mailgun", "Deliver webhook", PhaseOutcome("setup", "failed", "EnvironmentNotReady", "signing key unset")),
        ("J1.4", "ui_rest", "Known defect", PhaseOutcome("call", "skipped", wasxfail="KNOWN-GAP: issue #42")),
    ]
    rows: list[Row] = []
    for step, door, title, phase in phases:
        verdict, observed = classify(phase)
        assert verdict is not None
        row = Row(step=step, status="NEW", door=door, title=title, expected="verified", observed=observed, verdict=verdict)
        rows.append(row)
        print(f"  {str(row.verdict):<11} {row.step} ({row.door:<7}) {row.title}")
    summary = summarize(rows)
    print(f"  Run status: {summary['status']} | counts: {summary['counts']}")
    assert summary["counts"] == {"PASS": 1, "FAIL": 1, "BLOCKED-ENV": 1, "KNOWN-GAP": 1}

    print("\n== 3. Monotonic JourneyClock ==")
    clock = JourneyClock.at("2026-12-02T17:00:00+00:00")
    before = clock.now()
    after = clock.advance(minutes=61)
    print(f"  Advanced: {before.isoformat()} -> {after.isoformat()}")
    try:
        clock.set(datetime(2026, 12, 1, tzinfo=timezone.utc))
        raise AssertionError("backward jump should have been rejected")
    except ValueError as err:
        print(f"  Backward jump refused: {err}")

    print("\n== 4. Live-portal namespace, WriteGuard, and LIFO Ledger ==")
    tag = new_run_tag(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc), rand="a1b2c3")
    ns = RunNamespace(tag, namespace_root="journeys.sandbox.example")
    print(f"  Namespaced email: owner@acme.example -> {ns.email('owner@acme.example')}")

    guard = WriteGuard()
    allowed_create = guard.allows("POST", "/api/v1/sequences/")
    blocked_foreign = guard.allows("DELETE", "/api/v1/sequences/pre-existing/")
    guard.own("seq-901")
    allowed_own_delete = guard.allows("DELETE", "/api/v1/sequences/seq-901/")
    print(
        f"  WriteGuard: create={allowed_create}, delete_foreign={blocked_foreign}, "
        f"delete_own={allowed_own_delete}, refused={guard.refused}"
    )
    assert allowed_create and not blocked_foreign and allowed_own_delete

    cleanup_order: list[str] = []
    ledger = Ledger(tag)
    ledger.created("hubspot", "company", "cmp-1", undo=lambda: cleanup_order.append("company:cmp-1"))
    ledger.created("hubspot", "contact", "cnt-2", undo=lambda: cleanup_order.append("contact:cnt-2"))
    ledger.created("ui_rest", "sequence", "seq-901", undo=lambda: cleanup_order.append("sequence:seq-901"))
    ledger.teardown()
    print(f"  LIFO teardown order: {cleanup_order}")
    assert cleanup_order == ["sequence:seq-901", "contact:cnt-2", "company:cmp-1"]

    print("\n== 5. Revision-pinned observation gate ==")
    pinned_reads = iter([{"revision": "rev-abc123"}, {"revision": "rev-abc123"}])
    ok_obs = capture_revision_pinned_walk(
        lambda: {
            "journey": "dashboard-smoke",
            "revision": {"at_capture": "rev-abc123"},
            "screenshot": {"path": "dashboard.png", "bytes": 4096},
            "assertions": [],
            "failure_reasons": [],
        },
        read_version=lambda: next(pinned_reads),
        expected_revision="rev-abc123",
    )
    drift_reads = iter([{"revision": "rev-abc123"}, {"revision": "rev-def456"}])
    drift_obs = capture_revision_pinned_walk(
        lambda: {
            "journey": "dashboard-smoke",
            "revision": {"at_capture": "rev-abc123"},
            "screenshot": {"path": "dashboard.png", "bytes": 4096},
            "assertions": [],
            "failure_reasons": [],
        },
        read_version=lambda: next(drift_reads),
    )
    print(f"  Pinned build verdict: {ok_obs.verdict} (agrees={ok_obs.revision.agrees})")
    print(f"  Mid-walk deploy drift verdict: {drift_obs.verdict} ({drift_obs.failure_reasons[0]})")
    assert ok_obs.passed and not drift_obs.passed

    print("\n== 6. Hermetic dispatcher -> broker -> publisher -> worker proof ==")
    hop_report = run_broker_hop_proof(
        trace_id="demo-hop-001",
        cell_slice_payload={
            "results": [{"org_id": "tenant-42", "routable": True, "lifecycle": "active"}],
            "next": None,
        },
    )
    print(
        f"  Broker hop passed: {hop_report.passed} | tenant={hop_report.tenant_id} | "
        f"hops={len(hop_report.hops)} | {hop_report.ownership_summary}"
    )
    assert hop_report.passed and len(hop_report.hops) == 5
    print("\nAll journey-gate guarantees verified offline.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
