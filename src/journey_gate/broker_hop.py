"""Hermetic ``dispatcher -> broker -> publisher -> worker`` CI hop proof harness.

Proves the multi-hop asynchronous pipeline topology deterministically offline
using an injected stub transport (or any custom broker adapter implementing
``BrokerTransport``), enforcing four structural invariants:

1. **Loopback endpoint isolation**: broker/emulator URLs must stay on loopback
   (``127.0.0.1``, ``localhost``, ``::1``) so CI proofs never touch shared infrastructure.
2. **Strict control-plane cell-slice witness**: ``unwrap_cell_slice`` refuses bare
   lists, missing ``results``, missing ``next``, or truncated ``next != None`` pages.
3. **Distinct queue routing**: admission and terminal tasks must route to separate
   declared queues so single-queue collapses cannot pass silently.
4. **Exclusive worker task ownership**: the publisher worker must consume only the
   admission task and the terminal worker must consume only the terminal task.
"""

from __future__ import annotations

import ipaddress
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlparse

DEFAULT_ADMISSION_TASK = "outbox.consume_ready_envelope"
DEFAULT_TERMINAL_TASK = "jobs.execute_terminal_work"
DEFAULT_ADMISSION_QUEUE = "ready_queue"
DEFAULT_TERMINAL_QUEUE = "worker_queue"
DEFAULT_SQS_ENDPOINT = "http://127.0.0.1:9324"
DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"


class BrokerHopError(RuntimeError):
    """Raised when any stage of the hermetic broker-hop proof fails."""


def require_loopback_url(url: str, label: str = "endpoint") -> str:
    """Validate that ``url`` targets a loopback host only (``localhost``, ``127.0.0.0/8``, ``::1``)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise BrokerHopError(f"{label} must include a hostname: {url!r}")
    if host == "localhost":
        return url
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise BrokerHopError(
            f"{label} must point to a loopback address, got non-loopback host {host!r}"
        ) from exc
    if not ip.is_loopback:
        raise BrokerHopError(
            f"{label} must point to a loopback address, got non-loopback IP {host!r}"
        )
    return url


def build_sqs_broker_url(endpoint: str) -> str:
    """Build a loopback ``sqs://`` broker URL from an emulator HTTP endpoint."""
    checked = require_loopback_url(endpoint, "SQS emulator endpoint")
    parsed = urlparse(checked)
    if parsed.scheme != "http" or parsed.username or parsed.password:
        raise BrokerHopError(
            "SQS emulator endpoint must be an unauthenticated loopback http URL"
        )
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise BrokerHopError(
            "SQS emulator endpoint must not contain a path, query, or fragment"
        )
    if parsed.port is None:
        raise BrokerHopError("SQS emulator endpoint must include an explicit port")
    hostname = parsed.hostname or ""
    authority = f"[{hostname}]" if ":" in hostname else hostname
    return f"sqs://x:x@{authority}:{parsed.port}"


def validate_redis_loopback_url(redis_url: str) -> str:
    """Ensure a Redis result-backend URL uses ``redis://`` on a loopback host."""
    checked = require_loopback_url(redis_url, "Redis endpoint")
    if urlparse(checked).scheme != "redis":
        raise BrokerHopError("Redis endpoint must use redis://")
    return checked


def unwrap_cell_slice(payload: Any, url: str = "/v1/cells/default/tenants") -> list[dict[str, Any]]:
    """Strictly unwrap a control-plane cell-slice envelope ``{results, next, ...}``.

    Refuses bare lists (pre-envelope wire regression), missing ``results``,
    non-list ``results``, missing ``next``, or truncated slices where
    ``next is not None``.
    """
    if not isinstance(payload, Mapping):
        raise BrokerHopError(
            f"control-plane cell slice contract violation: GET {url} returned a top-level "
            f"{type(payload).__name__}, expected an envelope object with 'results' and 'next'"
        )
    if "results" not in payload:
        raise BrokerHopError(
            f"control-plane cell slice contract violation: GET {url} returned an envelope "
            f"with no 'results' key (keys={sorted(str(k) for k in payload)})"
        )
    results = payload["results"]
    if not isinstance(results, list):
        raise BrokerHopError(
            f"control-plane cell slice contract violation: GET {url} returned 'results' "
            f"as {type(results).__name__}, expected a list of tenant rows"
        )
    if "next" not in payload:
        raise BrokerHopError(
            f"control-plane cell slice contract violation: GET {url} omitted the 'next' "
            f"completeness marker (keys={sorted(str(k) for k in payload)})"
        )
    if payload["next"] is not None:
        raise BrokerHopError(
            f"control-plane cell slice completeness violation: GET {url} returned truncated "
            f"slice with next={payload['next']!r}; bare GET must return next=None"
        )
    return list(results)


def select_routable_active_tenant(
    rows: Sequence[Mapping[str, Any]],
    *,
    url: str = "/v1/cells/default/tenants",
) -> Mapping[str, Any]:
    """Select the first tenant row that is both ``routable is True`` and ``lifecycle == 'active'``."""
    for item in rows:
        if item.get("routable") is True and item.get("lifecycle") == "active":
            return item
    raise BrokerHopError(
        f"control-plane cell slice returned {len(rows)} row(s) from GET {url} "
        "but none were both routable and active"
    )


@dataclass(frozen=True)
class BrokerMessage:
    """One deterministic envelope carried over a broker queue."""

    message_id: str
    queue: str
    task_name: str
    trace_id: str
    payload: dict[str, Any]
    delivery_attempt: int = 1


@dataclass(frozen=True)
class HopReceipt:
    """Recorded transition through one hop of the broker pipeline."""

    sequence: int
    stage: str
    actor: str
    queue: str
    task_name: str
    message_id: str
    trace_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "stage": self.stage,
            "actor": self.actor,
            "queue": self.queue,
            "task_name": self.task_name,
            "message_id": self.message_id,
            "trace_id": self.trace_id,
        }


class BrokerTransport(Protocol):
    """Minimal transport port implemented by ``StubBrokerTransport`` or real brokers."""

    def declare_queue(self, queue: str) -> None: ...

    def publish(
        self,
        *,
        queue: str,
        task_name: str,
        trace_id: str,
        payload: Mapping[str, Any],
    ) -> BrokerMessage: ...

    def consume(self, queue: str) -> BrokerMessage | None: ...

    def depth(self, queue: str) -> int: ...


class StubBrokerTransport:
    """Deterministic in-memory broker with queue isolation and fault-injection hooks."""

    def __init__(
        self,
        *,
        declared_queues: Sequence[str] = (),
        require_declared: bool = True,
        route_override: Mapping[str, str] | None = None,
        drop_queues: Sequence[str] = (),
    ) -> None:
        self._require_declared = require_declared
        self._queues: dict[str, deque[BrokerMessage]] = {}
        self._route_override = dict(route_override or {})
        self._drop_queues = set(drop_queues)
        self._next_id = 0
        self.published: list[BrokerMessage] = []
        self.consumed: list[BrokerMessage] = []
        for queue in declared_queues:
            self.declare_queue(queue)

    def declare_queue(self, queue: str) -> None:
        name = queue.strip()
        if not name:
            raise BrokerHopError("queue name must not be empty")
        self._queues.setdefault(name, deque())

    def publish(
        self,
        *,
        queue: str,
        task_name: str,
        trace_id: str,
        payload: Mapping[str, Any],
    ) -> BrokerMessage:
        effective_queue = self._route_override.get(task_name, queue)
        if self._require_declared and effective_queue not in self._queues:
            raise BrokerHopError(f"cannot publish to undeclared queue {effective_queue!r}")
        self._queues.setdefault(effective_queue, deque())
        self._next_id += 1
        msg = BrokerMessage(
            message_id=f"msg-{self._next_id:04d}",
            queue=effective_queue,
            task_name=task_name,
            trace_id=trace_id,
            payload=dict(payload),
        )
        self.published.append(msg)
        if effective_queue not in self._drop_queues:
            self._queues[effective_queue].append(msg)
        return msg

    def consume(self, queue: str) -> BrokerMessage | None:
        if self._require_declared and queue not in self._queues:
            raise BrokerHopError(f"cannot consume from undeclared queue {queue!r}")
        bucket = self._queues.get(queue)
        if not bucket:
            return None
        msg = bucket.popleft()
        self.consumed.append(msg)
        return msg

    def depth(self, queue: str) -> int:
        return len(self._queues.get(queue, ()))


@dataclass(frozen=True)
class RouteTable:
    """Explicit task-to-queue routing authority."""

    routes: Mapping[str, str]

    def resolve(self, task_name: str) -> str:
        queue = self.routes.get(task_name)
        if not queue or not queue.strip():
            raise BrokerHopError(f"task {task_name!r} has no declared broker queue route")
        return queue.strip()


def assert_route_configuration(
    route_table: RouteTable,
    *,
    admission_task: str = DEFAULT_ADMISSION_TASK,
    terminal_task: str = DEFAULT_TERMINAL_TASK,
    expected_admission_queue: str = DEFAULT_ADMISSION_QUEUE,
    expected_terminal_queue: str = DEFAULT_TERMINAL_QUEUE,
) -> dict[str, str]:
    """Verify admission and terminal tasks route to distinct expected queues."""
    if expected_admission_queue == expected_terminal_queue:
        raise BrokerHopError(
            f"admission and terminal queues must be distinct, both were {expected_admission_queue!r}"
        )
    actual_admission = route_table.resolve(admission_task)
    actual_terminal = route_table.resolve(terminal_task)
    if actual_admission != expected_admission_queue:
        raise BrokerHopError(
            f"{admission_task} routed to {actual_admission!r}, expected {expected_admission_queue!r}"
        )
    if actual_terminal != expected_terminal_queue:
        raise BrokerHopError(
            f"{terminal_task} routed to {actual_terminal!r}, expected {expected_terminal_queue!r}"
        )
    return {
        admission_task: actual_admission,
        terminal_task: actual_terminal,
    }


def assert_worker_task_ownership(
    publisher_log: str,
    terminal_log: str,
    *,
    admission_task: str = DEFAULT_ADMISSION_TASK,
    terminal_task: str = DEFAULT_TERMINAL_TASK,
) -> str:
    """Prove exclusive task ownership across the separate publisher and terminal workers."""
    admission_marker = f"Task {admission_task}["
    terminal_marker = f"Task {terminal_task}["
    failures: list[str] = []
    if admission_marker not in publisher_log:
        failures.append("publisher did not receive the admission task")
    if terminal_marker in publisher_log:
        failures.append("publisher incorrectly received the terminal task")
    if terminal_marker not in terminal_log:
        failures.append("terminal worker did not receive the terminal task")
    if admission_marker in terminal_log:
        failures.append("terminal worker incorrectly received the admission task")
    if failures:
        raise BrokerHopError("worker task-ownership proof failed: " + "; ".join(failures))
    return f"publisher consumed {admission_task}; terminal consumed {terminal_task}"


@dataclass(frozen=True)
class BrokerHopReport:
    """Structured result emitted by ``run_broker_hop_proof``."""

    passed: bool
    trace_id: str
    routes: dict[str, str]
    hops: tuple[HopReceipt, ...]
    ownership_summary: str
    publisher_log: str
    terminal_log: str
    terminal_result: Any
    tenant_id: str | None = None
    remaining_depths: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "trace_id": self.trace_id,
            "tenant_id": self.tenant_id,
            "routes": dict(self.routes),
            "hops": [hop.to_dict() for hop in self.hops],
            "ownership_summary": self.ownership_summary,
            "remaining_depths": dict(self.remaining_depths),
            "terminal_result": self.terminal_result,
        }

    def format_summary(self) -> str:
        lines = [
            "Broker route configuration verified.",
            *(f"  {task} -> {queue}" for task, queue in sorted(self.routes.items())),
            f"Trace {self.trace_id} completed {len(self.hops)} hop(s).",
            *(
                f"  [{hop.sequence}] {hop.stage:<10} actor={hop.actor:<10} "
                f"queue={hop.queue:<14} task={hop.task_name} ({hop.message_id})"
                for hop in self.hops
            ),
            f"Worker task ownership verified: {self.ownership_summary}.",
        ]
        if self.tenant_id is not None:
            lines.insert(1, f"Seeded routable tenant: {self.tenant_id}")
        return "\n".join(lines)


def run_broker_hop_proof(
    *,
    transport: BrokerTransport | None = None,
    route_table: RouteTable | None = None,
    payload: Mapping[str, Any] | None = None,
    trace_id: str = "hop-trace-001",
    admission_task: str = DEFAULT_ADMISSION_TASK,
    terminal_task: str = DEFAULT_TERMINAL_TASK,
    admission_queue: str = DEFAULT_ADMISSION_QUEUE,
    terminal_queue: str = DEFAULT_TERMINAL_QUEUE,
    sqs_endpoint: str = DEFAULT_SQS_ENDPOINT,
    redis_url: str = DEFAULT_REDIS_URL,
    cell_slice_payload: Any | None = None,
    publisher_transform: Callable[[BrokerMessage], Mapping[str, Any]] | None = None,
    terminal_handler: Callable[[BrokerMessage], Any] | None = None,
) -> BrokerHopReport:
    """Execute a complete hermetic ``dispatcher -> broker -> publisher -> worker`` proof.

    Uses ``StubBrokerTransport`` by default so CI and unit tests verify routing,
    cell-slice contract shape, multi-hop queue isolation, terminal effect read-back,
    and worker task ownership in milliseconds with zero external services.
    """
    build_sqs_broker_url(sqs_endpoint)
    validate_redis_loopback_url(redis_url)

    tenant_id: str | None = None
    if cell_slice_payload is not None:
        rows = unwrap_cell_slice(cell_slice_payload)
        tenant_row = select_routable_active_tenant(rows)
        raw_tenant_id = tenant_row.get("org_id") or tenant_row.get("tenant_id")
        if not raw_tenant_id:
            raise BrokerHopError("selected cell-slice tenant row is missing org_id/tenant_id")
        tenant_id = str(raw_tenant_id)

    effective_routes = route_table or RouteTable(
        {
            admission_task: admission_queue,
            terminal_task: terminal_queue,
        }
    )
    verified_routes = assert_route_configuration(
        effective_routes,
        admission_task=admission_task,
        terminal_task=terminal_task,
        expected_admission_queue=admission_queue,
        expected_terminal_queue=terminal_queue,
    )

    broker: BrokerTransport = (
        transport
        if transport is not None
        else StubBrokerTransport(declared_queues=(admission_queue, terminal_queue))
    )
    broker.declare_queue(admission_queue)
    broker.declare_queue(terminal_queue)

    hops: list[HopReceipt] = []
    publisher_lines: list[str] = []
    terminal_lines: list[str] = []

    def record(stage: str, actor: str, msg: BrokerMessage) -> None:
        hops.append(
            HopReceipt(
                sequence=len(hops) + 1,
                stage=stage,
                actor=actor,
                queue=msg.queue,
                task_name=msg.task_name,
                message_id=msg.message_id,
                trace_id=msg.trace_id,
            )
        )

    # Hop 1: Dispatcher publishes admission envelope to the admission queue.
    initial_payload = dict(payload or {"event": "broker_hop_probe"})
    if tenant_id is not None and "tenant_id" not in initial_payload:
        initial_payload["tenant_id"] = tenant_id
    dispatched = broker.publish(
        queue=verified_routes[admission_task],
        task_name=admission_task,
        trace_id=trace_id,
        payload=initial_payload,
    )
    record("dispatch", "dispatcher", dispatched)

    # Hop 2: Publisher worker consumes exclusively from the admission queue and
    # forwards the terminal task onto the terminal queue.
    pub_msg = broker.consume(admission_queue)
    if pub_msg is None:
        raise BrokerHopError(
            f"publisher worker found no message on admission queue {admission_queue!r}"
        )
    publisher_lines.append(f"Task {pub_msg.task_name}[{pub_msg.message_id}] received")
    record("consume", "publisher", pub_msg)

    if pub_msg.task_name != admission_task:
        # Still run ownership assertion so the failure names exact cross-queue bleed.
        assert_worker_task_ownership(
            "\n".join(publisher_lines),
            "\n".join(terminal_lines),
            admission_task=admission_task,
            terminal_task=terminal_task,
        )

    forwarded_payload = (
        dict(publisher_transform(pub_msg))
        if publisher_transform is not None
        else {**pub_msg.payload, "forwarded_from": pub_msg.message_id}
    )
    published_terminal = broker.publish(
        queue=verified_routes[terminal_task],
        task_name=terminal_task,
        trace_id=pub_msg.trace_id,
        payload=forwarded_payload,
    )
    publisher_lines.append(
        f"Published {published_terminal.task_name}[{published_terminal.message_id}] "
        f"to {published_terminal.queue}"
    )
    record("publish", "publisher", published_terminal)

    # Hop 3: Terminal worker consumes exclusively from the terminal queue and
    # executes the terminal side effect.
    term_msg = broker.consume(terminal_queue)
    if term_msg is None:
        raise BrokerHopError(
            f"terminal worker found no message on terminal queue {terminal_queue!r}"
        )
    terminal_lines.append(f"Task {term_msg.task_name}[{term_msg.message_id}] received")
    record("consume", "terminal", term_msg)

    if term_msg.trace_id != trace_id:
        raise BrokerHopError(
            f"trace_id drifted across broker hops: expected {trace_id!r}, got {term_msg.trace_id!r}"
        )

    terminal_result = (
        terminal_handler(term_msg)
        if terminal_handler is not None
        else {"status": "completed", "message_id": term_msg.message_id, "payload": term_msg.payload}
    )
    terminal_lines.append(f"Task {term_msg.task_name}[{term_msg.message_id}] succeeded")
    record("complete", "terminal", term_msg)

    publisher_log = "\n".join(publisher_lines)
    terminal_log = "\n".join(terminal_lines)
    ownership_summary = assert_worker_task_ownership(
        publisher_log,
        terminal_log,
        admission_task=admission_task,
        terminal_task=terminal_task,
    )

    remaining_depths = {
        admission_queue: broker.depth(admission_queue),
        terminal_queue: broker.depth(terminal_queue),
    }
    if any(depth != 0 for depth in remaining_depths.values()):
        raise BrokerHopError(
            f"queues were not drained after broker-hop proof: {remaining_depths}"
        )

    return BrokerHopReport(
        passed=True,
        trace_id=trace_id,
        routes=verified_routes,
        hops=tuple(hops),
        ownership_summary=ownership_summary,
        publisher_log=publisher_log,
        terminal_log=terminal_log,
        terminal_result=terminal_result,
        tenant_id=tenant_id,
        remaining_depths=remaining_depths,
    )
