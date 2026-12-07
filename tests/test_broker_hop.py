"""Offline tests for the hermetic dispatcher -> broker -> publisher -> worker proof harness."""

from __future__ import annotations

import pytest

from journey_gate import (
    DEFAULT_ADMISSION_QUEUE,
    DEFAULT_ADMISSION_TASK,
    DEFAULT_TERMINAL_QUEUE,
    DEFAULT_TERMINAL_TASK,
    BrokerHopError,
    RouteTable,
    StubBrokerTransport,
    assert_route_configuration,
    assert_worker_task_ownership,
    build_sqs_broker_url,
    require_loopback_url,
    run_broker_hop_proof,
    select_routable_active_tenant,
    unwrap_cell_slice,
)
from journey_gate.broker_hop import validate_redis_loopback_url


def test_full_hermetic_broker_hop_proof_succeeds_and_drains_all_queues() -> None:
    persisted_side_effects: list[dict[str, object]] = []

    report = run_broker_hop_proof(
        trace_id="trace-ci-900",
        payload={"job": "daily_rollup", "day": "2026-12-07"},
        cell_slice_payload={
            "results": [
                {"org_id": "org-inactive", "routable": True, "lifecycle": "suspended"},
                {"org_id": "org-live-7", "routable": True, "lifecycle": "active"},
            ],
            "config_version": 12,
            "next": None,
            "returned": 2,
        },
        terminal_handler=lambda msg: (
            persisted_side_effects.append(dict(msg.payload)) or {"persisted": True}
        ),
    )

    assert report.passed is True
    assert report.tenant_id == "org-live-7"
    assert report.trace_id == "trace-ci-900"
    assert [hop.stage for hop in report.hops] == [
        "dispatch",
        "consume",
        "publish",
        "consume",
        "complete",
    ]
    assert [hop.actor for hop in report.hops] == [
        "dispatcher",
        "publisher",
        "publisher",
        "terminal",
        "terminal",
    ]
    assert report.remaining_depths == {
        DEFAULT_ADMISSION_QUEUE: 0,
        DEFAULT_TERMINAL_QUEUE: 0,
    }
    assert persisted_side_effects == [
        {
            "job": "daily_rollup",
            "day": "2026-12-07",
            "tenant_id": "org-live-7",
            "forwarded_from": "msg-0001",
        }
    ]
    assert "Worker task ownership verified" in report.format_summary()
    assert report.to_dict()["passed"] is True


def test_loopback_url_and_sqs_broker_guards_refuse_remote_or_malformed_endpoints() -> None:
    assert build_sqs_broker_url("http://127.0.0.1:9324") == "sqs://x:x@127.0.0.1:9324"
    assert build_sqs_broker_url("http://localhost:9324/") == "sqs://x:x@localhost:9324"
    assert build_sqs_broker_url("http://[::1]:9324") == "sqs://x:x@[::1]:9324"
    assert validate_redis_loopback_url("redis://127.0.0.1:6379/0") == "redis://127.0.0.1:6379/0"

    with pytest.raises(BrokerHopError, match="non-loopback"):
        require_loopback_url("http://sqs.us-east-1.amazonaws.com:443", "SQS")

    with pytest.raises(BrokerHopError, match="non-loopback"):
        require_loopback_url("http://10.0.0.5:9324", "SQS")

    with pytest.raises(BrokerHopError, match="unauthenticated loopback http"):
        build_sqs_broker_url("https://127.0.0.1:9324")

    with pytest.raises(BrokerHopError, match="unauthenticated loopback http"):
        build_sqs_broker_url("http://user:pass@127.0.0.1:9324")

    with pytest.raises(BrokerHopError, match="explicit port"):
        build_sqs_broker_url("http://127.0.0.1")

    with pytest.raises(BrokerHopError, match="path, query, or fragment"):
        build_sqs_broker_url("http://127.0.0.1:9324/queue")

    with pytest.raises(BrokerHopError, match="redis://"):
        validate_redis_loopback_url("http://127.0.0.1:6379/0")


def test_unwrap_cell_slice_rejects_every_wire_contract_regression() -> None:
    # Bare list (pre-envelope regression)
    with pytest.raises(BrokerHopError, match="top-level list"):
        unwrap_cell_slice([{"org_id": "1"}])

    # Missing results key
    with pytest.raises(BrokerHopError, match="no 'results' key"):
        unwrap_cell_slice({"next": None})

    # Non-list results
    with pytest.raises(BrokerHopError, match="expected a list"):
        unwrap_cell_slice({"results": {"org_id": "1"}, "next": None})

    # Missing next marker
    with pytest.raises(BrokerHopError, match="omitted the 'next'"):
        unwrap_cell_slice({"results": []})

    # Non-null next cursor (truncated page)
    with pytest.raises(BrokerHopError, match="truncated slice"):
        unwrap_cell_slice({"results": [{"org_id": "1"}], "next": "cursor-2"})

    # No active routable tenant
    with pytest.raises(BrokerHopError, match="none were both routable and active"):
        select_routable_active_tenant(
            [{"org_id": "1", "routable": False, "lifecycle": "active"}]
        )


def test_route_configuration_rejects_collapsed_or_misrouted_queues() -> None:
    bad_routes = RouteTable(
        {
            DEFAULT_ADMISSION_TASK: "wrong_queue",
            DEFAULT_TERMINAL_TASK: DEFAULT_TERMINAL_QUEUE,
        }
    )
    with pytest.raises(BrokerHopError, match="routed to 'wrong_queue'"):
        assert_route_configuration(bad_routes)

    with pytest.raises(BrokerHopError, match="must be distinct"):
        assert_route_configuration(
            RouteTable(
                {
                    DEFAULT_ADMISSION_TASK: "shared",
                    DEFAULT_TERMINAL_TASK: "shared",
                }
            ),
            expected_admission_queue="shared",
            expected_terminal_queue="shared",
        )


def test_worker_task_ownership_catches_missing_or_cross_subscribed_tasks() -> None:
    good = assert_worker_task_ownership(
        f"Task {DEFAULT_ADMISSION_TASK}[m1] received",
        f"Task {DEFAULT_TERMINAL_TASK}[m2] received",
    )
    assert DEFAULT_ADMISSION_TASK in good and DEFAULT_TERMINAL_TASK in good

    # Publisher accidentally consumed terminal task too
    with pytest.raises(BrokerHopError, match="publisher incorrectly received the terminal task"):
        assert_worker_task_ownership(
            f"Task {DEFAULT_ADMISSION_TASK}[m1]\nTask {DEFAULT_TERMINAL_TASK}[m2]",
            f"Task {DEFAULT_TERMINAL_TASK}[m2]",
        )

    # Terminal worker accidentally consumed admission task
    with pytest.raises(
        BrokerHopError, match="terminal worker incorrectly received the admission task"
    ):
        assert_worker_task_ownership(
            f"Task {DEFAULT_ADMISSION_TASK}[m1]",
            f"Task {DEFAULT_TERMINAL_TASK}[m2]\nTask {DEFAULT_ADMISSION_TASK}[m1]",
        )


def test_broker_hop_fails_closed_when_queue_drops_or_misroutes_message() -> None:
    dropping_broker = StubBrokerTransport(
        declared_queues=(DEFAULT_ADMISSION_QUEUE, DEFAULT_TERMINAL_QUEUE),
        drop_queues=(DEFAULT_TERMINAL_QUEUE,),
    )
    with pytest.raises(BrokerHopError, match="terminal worker found no message"):
        run_broker_hop_proof(transport=dropping_broker)

    misrouting_broker = StubBrokerTransport(
        declared_queues=(DEFAULT_ADMISSION_QUEUE, DEFAULT_TERMINAL_QUEUE),
        route_override={DEFAULT_TERMINAL_TASK: DEFAULT_ADMISSION_QUEUE},
    )
    with pytest.raises(BrokerHopError, match="terminal worker found no message"):
        run_broker_hop_proof(transport=misrouting_broker)
