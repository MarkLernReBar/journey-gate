"""Zero-LLM pytest journey verification framework.

Blocks tautological tests via AST verdict linting, classifies every journey step
into a 4-state verdict algebra (PASS, FAIL, BLOCKED-ENV, strict KNOWN-GAP),
provides monotonic clock control and bounded read-back polling, and wraps live
SaaS targets in host/write guards with LIFO ledger cleanup.
"""

from __future__ import annotations

from journey_gate.clock import JourneyClock
from journey_gate.ledger import Entry, Ledger, TeardownError
from journey_gate.lint import Finding, lint_paths, lint_source
from journey_gate.poll import MAX_TIMEOUT_S, Observed, ReadBackTimeout, eventually, read_back
from journey_gate.preflight import Preflight, failed
from journey_gate.report import PhaseOutcome, classify, render_markdown_summary, summarize
from journey_gate.snapshots import SnapshotMismatch, assert_matches_snapshot, normalise
from journey_gate.verdicts import DOORS, LEVELS, ROW_COLUMNS, STEP_STATUSES, Door, EnvironmentNotReady, Row, Verdict

__version__ = "0.1.0"

__all__ = [
    "DOORS",
    "LEVELS",
    "MAX_TIMEOUT_S",
    "ROW_COLUMNS",
    "STEP_STATUSES",
    "Door",
    "Entry",
    "EnvironmentNotReady",
    "Finding",
    "JourneyClock",
    "Ledger",
    "Observed",
    "PhaseOutcome",
    "Preflight",
    "ReadBackTimeout",
    "Row",
    "SnapshotMismatch",
    "TeardownError",
    "Verdict",
    "__version__",
    "assert_matches_snapshot",
    "classify",
    "eventually",
    "failed",
    "lint_paths",
    "lint_source",
    "normalise",
    "read_back",
    "render_markdown_summary",
    "summarize",
]
