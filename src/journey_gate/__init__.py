"""Zero-LLM pytest journey verification framework.

Blocks tautological tests via AST verdict linting, classifies every journey step
into a 4-state verdict algebra (PASS, FAIL, BLOCKED-ENV, strict KNOWN-GAP),
provides monotonic clock control and bounded read-back polling, and wraps live
SaaS targets in host/write guards with LIFO ledger cleanup.
"""

from __future__ import annotations

from journey_gate.broker_hop import (
    DEFAULT_ADMISSION_QUEUE,
    DEFAULT_ADMISSION_TASK,
    DEFAULT_TERMINAL_QUEUE,
    DEFAULT_TERMINAL_TASK,
    BrokerHopError,
    BrokerHopReport,
    BrokerMessage,
    BrokerTransport,
    HopReceipt,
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
from journey_gate.clock import JourneyClock
from journey_gate.ledger import Entry, Ledger, TeardownError
from journey_gate.lint import Finding, lint_paths, lint_source
from journey_gate.poll import MAX_TIMEOUT_S, Observed, ReadBackTimeout, eventually, read_back
from journey_gate.preflight import Preflight, failed
from journey_gate.report import PhaseOutcome, classify, render_markdown_summary, summarize
from journey_gate.revision_gate import (
    REQUIRED_OBSERVATION_FILES,
    ObservationGateResult,
    RevisionGateError,
    RevisionTriplet,
    capture_revision_pinned_walk,
    extract_revision,
    fetch_version_revision,
    reconcile_observation_dir,
    reconcile_observation_evidence,
)
from journey_gate.snapshots import SnapshotMismatch, assert_matches_snapshot, normalise
from journey_gate.verdicts import DOORS, LEVELS, ROW_COLUMNS, STEP_STATUSES, Door, EnvironmentNotReady, Row, Verdict

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_ADMISSION_QUEUE",
    "DEFAULT_ADMISSION_TASK",
    "DEFAULT_TERMINAL_QUEUE",
    "DEFAULT_TERMINAL_TASK",
    "DOORS",
    "LEVELS",
    "MAX_TIMEOUT_S",
    "REQUIRED_OBSERVATION_FILES",
    "ROW_COLUMNS",
    "STEP_STATUSES",
    "BrokerHopError",
    "BrokerHopReport",
    "BrokerMessage",
    "BrokerTransport",
    "Door",
    "Entry",
    "EnvironmentNotReady",
    "Finding",
    "HopReceipt",
    "JourneyClock",
    "Ledger",
    "ObservationGateResult",
    "Observed",
    "PhaseOutcome",
    "Preflight",
    "ReadBackTimeout",
    "RevisionGateError",
    "RevisionTriplet",
    "RouteTable",
    "Row",
    "SnapshotMismatch",
    "StubBrokerTransport",
    "TeardownError",
    "Verdict",
    "__version__",
    "assert_matches_snapshot",
    "assert_route_configuration",
    "assert_worker_task_ownership",
    "build_sqs_broker_url",
    "capture_revision_pinned_walk",
    "classify",
    "eventually",
    "extract_revision",
    "failed",
    "fetch_version_revision",
    "lint_paths",
    "lint_source",
    "normalise",
    "read_back",
    "reconcile_observation_dir",
    "reconcile_observation_evidence",
    "render_markdown_summary",
    "require_loopback_url",
    "run_broker_hop_proof",
    "select_routable_active_tenant",
    "summarize",
    "unwrap_cell_slice",
]
