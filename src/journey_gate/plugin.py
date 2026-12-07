"""The pytest plugin that marks a test as a journey step and reports its verdict.

Load with ``-p journey_gate.plugin`` or via the ``pytest11`` entry point. Declare a
step with the ``journey`` marker::

    @pytest.mark.journey(
        step="J1.1",
        status="NEW",
        door="hubspot",
        title="Approving a row writes the company and contact",
        expected="company and contact created with mapped properties",
        needs=("fake_crm", "database"),
    )
    def test_j1_1_approve(journey_row, ...):
        company = eventually(read_company, lambda c: c is not None, what="company created")
        journey_row.observe(company["properties"], company_id=company["id"])
        assert company["properties"]["seat_count"] == "240"

``title`` is required and bounded to 90 characters so report tables stay scannable.
``needs`` declares preflight checks (:mod:`journey_gate.preflight`); a failed check
marks dependent journeys ``BLOCKED-ENV`` before the test body executes.
``@pytest.mark.known_gap(reason=...)`` runs as a strict expected failure on
``AssertionError`` so closed gaps turn red immediately.

Output: ``--journey-report <path>`` (or ``JOURNEY_REPORT``) writes JSON rows; pytest's
``--junitxml`` receives ``verdict``, ``step``, and ``door`` properties on each case.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

import pytest

from journey_gate import report
from journey_gate.verdicts import DOORS, LEVELS, STEP_STATUSES, Door, EnvironmentNotReady, Row

ROWS_KEY = pytest.StashKey[dict[str, Row]]()
#: Top-level report metadata a conftest can attach (for example deployed target info).
REPORT_EXTRA_KEY = pytest.StashKey[dict[str, Any]]()
ROW_KEY = pytest.StashKey[Row]()
#: A title is a table cell label, not the full expectation.
TITLE_MAX = 90


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("journey_gate")
    group.addoption("--journey-report", default=None, help="write journey verdict rows (JSON) here")
    group.addoption("--journey-run-id", default=None, help="run id stamped on the report and the ledger")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "journey(step, status, door, title, expected, needs=(), level='journey'): a spec row with a reported verdict",
    )
    config.addinivalue_line(
        "markers", "known_gap(reason): a recorded product gap, run as a strict expected failure"
    )
    config.stash[ROWS_KEY] = {}


def run_id(config: pytest.Config) -> str:
    value = config.getoption("--journey-run-id", default=None) or os.environ.get("JOURNEY_RUN_ID")
    if not value:
        value = getattr(config, "_journey_run_id", None) or uuid.uuid4().hex[:10]
        config._journey_run_id = value  # type: ignore[attr-defined]
    return str(value)


def _row_for(item: pytest.Item) -> Row | None:
    marker = item.get_closest_marker("journey")
    if marker is None:
        return None
    existing = item.stash.get(ROW_KEY, None)
    if existing is not None:
        return existing
    kwargs = marker.kwargs
    row = Row(
        step=str(kwargs.get("step") or ""),
        status=str(kwargs.get("status") or ""),
        door=str(kwargs.get("door") or ""),
        expected=str(kwargs.get("expected") or ""),
        title=" ".join(str(kwargs.get("title") or "").split()),
        nodeid=item.nodeid,
        level=str(kwargs.get("level") or "journey"),
    )
    item.stash[ROW_KEY] = row
    item.config.stash[ROWS_KEY][item.nodeid] = row
    return row


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    del config
    for item in items:
        marker = item.get_closest_marker("journey")
        if marker is not None:
            kwargs = marker.kwargs
            problems = []
            if not str(kwargs.get("step") or "").strip():
                problems.append("step is required")
            if kwargs.get("status") not in STEP_STATUSES:
                problems.append(f"status must be one of {sorted(STEP_STATUSES)}")
            if kwargs.get("door") not in {door.value for door in Door}:
                problems.append(f"door must be one of {sorted(DOORS)}")
            if not str(kwargs.get("expected") or "").strip():
                problems.append("expected is required")
            title = " ".join(str(kwargs.get("title") or "").split())
            if not title:
                problems.append("title is required (a short plain-English name for the journey)")
            elif len(title) > TITLE_MAX:
                problems.append(f"title is {len(title)} characters; keep it to {TITLE_MAX} (the detail goes in expected)")
            if str(kwargs.get("level") or "journey") not in LEVELS:
                problems.append(f"level must be one of {list(LEVELS)}")
            if problems:
                raise pytest.UsageError(f"{item.nodeid}: journey marker: {'; '.join(problems)}")
        gap = item.get_closest_marker("known_gap")
        if gap is not None:
            reason = str(gap.kwargs.get("reason") or (gap.args[0] if gap.args else "")).strip()
            if not reason:
                raise pytest.UsageError(f"{item.nodeid}: known_gap needs a reason naming the recorded gap")
            item.add_marker(
                pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"{report.GAP_PREFIX} {reason}")
            )


class _Observer:
    """Fixture interface handed to a test to attach observed values and evidence."""

    def __init__(self, row: Row):
        self._row = row

    def observe(self, observed: Any, **evidence: Any) -> Any:
        self._row.observed = observed if isinstance(observed, str) else repr(observed)
        self._row.evidence.update(evidence)
        return observed

    def evidence(self, **evidence: Any) -> None:
        self._row.evidence.update(evidence)

    @property
    def row(self) -> Row:
        return self._row


@pytest.fixture
def journey_row(request: pytest.FixtureRequest) -> _Observer:
    row = _row_for(request.node)
    if row is None:
        raise pytest.UsageError("journey_row is only for tests marked @pytest.mark.journey")
    return _Observer(row)


@pytest.fixture(scope="session")
def journey_preflight() -> dict[str, str | None]:
    """Preflight results ``{check: None | cause}``; override in conftest for real checks."""
    return {}


@pytest.fixture(autouse=True)
def _journey_environment_gate(request: pytest.FixtureRequest) -> None:
    marker = request.node.get_closest_marker("journey")
    if marker is None:
        return
    needs = tuple(marker.kwargs.get("needs") or ())
    if not needs:
        return
    results = request.getfixturevalue("journey_preflight")
    for need in needs:
        if need not in results:
            raise EnvironmentNotReady(f"{need}: no preflight check is registered under this name")
        cause = results[need]
        if cause:
            raise EnvironmentNotReady(f"{need}: {cause}")


def _phase(rep: pytest.TestReport, call: pytest.CallInfo[Any]) -> report.PhaseOutcome:
    exc_type, message = "", ""
    if call.excinfo is not None:
        exc_type = call.excinfo.type.__name__
        cause = getattr(call.excinfo.value, "cause", None)
        raw_text = str(cause if cause else call.excinfo.value).strip()
        message = raw_text.splitlines()[0][:500] if raw_text else exc_type
    if rep.outcome == "skipped" and isinstance(rep.longrepr, tuple) and len(rep.longrepr) == 3:
        message = str(rep.longrepr[2]).removeprefix("Skipped: ")
    if rep.outcome == "failed" and not message:
        message = (rep.longreprtext or "").strip().splitlines()[-1][:500] if rep.longreprtext else ""
    if rep.outcome == "failed" and "XPASS(strict)" in (rep.longreprtext or ""):
        message = rep.longreprtext.strip()[:500]
    return report.PhaseOutcome(
        when=rep.when,
        outcome=rep.outcome,
        exc_type=exc_type,
        message=message,
        wasxfail=getattr(rep, "wasxfail", None),
        environment_error=call.excinfo is not None and report.is_environment_error(call.excinfo.value),
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]):
    outcome = yield
    rep: pytest.TestReport = outcome.get_result()
    row = _row_for(item)
    if row is None:
        return
    row.phase_s[rep.when] = round(row.phase_s.get(rep.when, 0.0) + rep.duration, 3)
    verdict, observed = report.classify(_phase(rep, call))
    if rep.when == "teardown" and rep.outcome == "failed":
        if call.excinfo is not None:
            text = f"{call.excinfo.type.__name__}: {' '.join(str(call.excinfo.value).split())}"
        else:
            text = ((rep.longreprtext or "").strip().splitlines() or ["teardown failed"])[-1]
        row.evidence[report.TEARDOWN_KEY] = text[:500]
    if verdict is not None:
        row.verdict = verdict
        row.duration_s = round(row.duration_s + rep.duration, 3)
        if observed and (verdict is not report.Verdict.PASS or not row.observed):
            row.observed = observed
    if rep.when == "teardown":
        # pytest's JUnit writer reads properties from the teardown report.
        rep.user_properties.extend(
            [("verdict", str(row.verdict)), ("step", row.step), ("door", row.door)]
        )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    del exitstatus
    config = session.config
    rows = list(config.stash.get(ROWS_KEY, {}).values())
    path = config.getoption("--journey-report", default=None) or os.environ.get("JOURNEY_REPORT")
    if path and rows:
        report.write_json(
            Path(path),
            rows,
            run_id=run_id(config),
            extra=config.stash.get(REPORT_EXTRA_KEY, None),
        )


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    del exitstatus
    rows = list(config.stash.get(ROWS_KEY, {}).values())
    if not rows:
        return
    terminalreporter.section("journey verdicts")
    for key, value in (config.stash.get(REPORT_EXTRA_KEY, None) or {}).items():
        terminalreporter.write_line(f"{key}: {value}")
    for line in report.summary_lines(rows):
        terminalreporter.write_line(line)
