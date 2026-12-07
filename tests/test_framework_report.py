"""Verdicts are classified in one place and land the same in JSON rows and JUnit XML."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from journey_gate import report
from journey_gate.report import PhaseOutcome
from journey_gate.verdicts import EnvironmentNotReady, Row, Verdict

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.mark.parametrize(
    "phase, verdict",
    [
        (PhaseOutcome("call", "passed"), Verdict.PASS),
        (PhaseOutcome("call", "failed", "AssertionError", "assert 'active' == 'completed'"), Verdict.FAIL),
        (PhaseOutcome("call", "failed", "ReadBackTimeout", "not observed"), Verdict.FAIL),
        (PhaseOutcome("setup", "failed", "EnvironmentNotReady", "fake_crm: not answering"), Verdict.BLOCKED_ENV),
        (PhaseOutcome("call", "failed", "EnvironmentNotReady", "fake_crm: down"), Verdict.BLOCKED_ENV),
        (PhaseOutcome("setup", "skipped", message="BLOCKED-ENV: no signing key"), Verdict.BLOCKED_ENV),
        (PhaseOutcome("call", "skipped", wasxfail="KNOWN-GAP: J7.5"), Verdict.KNOWN_GAP),
        (PhaseOutcome("call", "failed", message="[XPASS(strict)] KNOWN-GAP: J7.5"), Verdict.FAIL),
        (PhaseOutcome("setup", "failed", "IntegrityError", "seed broke"), Verdict.FAIL),
        (
            PhaseOutcome("setup", "failed", "OperationalError", "connection refused", environment_error=True),
            Verdict.BLOCKED_ENV,
        ),
        (
            PhaseOutcome("call", "failed", "OperationalError", "connection refused", environment_error=True),
            Verdict.FAIL,
        ),
    ],
)
def test_classification(phase, verdict):
    assert report.classify(phase)[0] is verdict


def test_environment_errors_are_database_and_connection_failures_only():
    class OperationalError(Exception):
        __module__ = "psycopg.errors"

    class InterfaceError(Exception):
        __module__ = "django.db.utils"

    class IntegrityError(Exception):
        __module__ = "django.db.utils"

    assert report.is_environment_error(OperationalError("could not connect"))
    assert report.is_environment_error(InterfaceError("connection already closed"))
    assert report.is_environment_error(ConnectionRefusedError(61, "Connection refused"))
    assert report.is_environment_error(EnvironmentNotReady("fake_crm: down"))
    assert not report.is_environment_error(IntegrityError("duplicate key"))
    assert not report.is_environment_error(ValueError("bad seed"))


def test_teardown_and_setup_passes_settle_nothing():
    assert report.classify(PhaseOutcome("setup", "passed")) == (None, "")
    assert report.classify(PhaseOutcome("teardown", "passed")) == (None, "")


def _row(step, verdict, observed=""):
    return Row(step=step, status="NEW", door="shell", expected="x", observed=observed, verdict=verdict)


def test_a_blocked_run_reads_environment_not_ready_not_product_fail():
    summary = report.summarize([_row("A", Verdict.PASS), _row("B", Verdict.BLOCKED_ENV, "fake_crm: down")])
    assert summary["status"] == "environment_not_ready"
    assert summary["environment_ready"] is False
    assert summary["blocked_causes"] == ["fake_crm: down"]
    assert report.summarize([_row("A", Verdict.FAIL), _row("B", Verdict.BLOCKED_ENV, "x")])["status"] == "product_fail"
    assert report.summarize([_row("A", Verdict.PASS), _row("B", Verdict.KNOWN_GAP)])["status"] == "green"


def test_a_teardown_leak_is_never_green_and_never_hides_a_product_fail():
    leaked = _row("A", Verdict.PASS)
    leaked.evidence[report.TEARDOWN_KEY] = "TeardownError: hubspot:companies:7: boom"
    summary = report.summarize([leaked, _row("B", Verdict.BLOCKED_ENV, "x")])
    assert summary["status"] == "teardown_leak"
    assert summary["teardown_leaks"] == ["A"]
    assert report.summarize([leaked, _row("B", Verdict.FAIL)])["status"] == "product_fail"
    assert report.summarize([_row("A", Verdict.PASS)])["teardown_leaks"] == []


def test_a_row_refuses_an_unknown_door_status_or_blank_expectation():
    with pytest.raises(ValueError):
        Row(step="X", status="NEW", door="browser", expected="x")
    with pytest.raises(ValueError):
        Row(step="X", status="MAYBE", door="shell", expected="x")
    with pytest.raises(ValueError):
        Row(step="X", status="NEW", door="shell", expected=" ")


PACK = '''
import pytest
from journey_gate.poll import read_back
from journey_gate.verdicts import EnvironmentNotReady

@pytest.fixture(scope="session")
def journey_preflight():
    return {"fake_crm": None, "mailgun_key": "MAILGUN_WEBHOOK_SIGNING_KEY is not set"}

@pytest.mark.journey(step="T1", title="Sum answers 2", status="NEW", door="shell", expected="answers 2")
def test_passes(journey_row):
    value = read_back(lambda: 1 + 1, what="sum")
    journey_row.observe(value)
    assert value == 2

@pytest.mark.journey(step="T2", title="Stage moves", status="KEEP", door="hubspot", expected="stage moved")
def test_fails(journey_row):
    value = read_back(lambda: "new-stage-id", what="stage")
    assert value == "1193756818"

@pytest.mark.journey(step="T3", title="Bounce is recorded", status="NEW", door="mailgun", expected="bounce recorded",
                     needs=("fake_crm", "mailgun_key"))
def test_blocked_by_preflight(journey_row):
    raise AssertionError("must never run")

@pytest.mark.journey(step="T4", title="HubSpot read works", status="CHANGED", door="hubspot", expected="read works")
def test_blocked_inside_a_door():
    raise EnvironmentNotReady("fake CRM portal at http://127.0.0.1:1 is not answering")

@pytest.mark.known_gap(reason="J7.5 Lead create failure swallowed")
@pytest.mark.journey(step="T5", title="Row is held by target", status="KEEP", door="shell", expected="held by target")
def test_known_gap_still_open():
    assert read_back(lambda: "accepted", what="status") == "held_by_target"

@pytest.mark.known_gap(reason="J11.4 legacy walk binds the owner")
@pytest.mark.journey(step="T6", title="Hold is named", status="KEEP", door="shell", expected="named hold")
def test_known_gap_closed():
    assert read_back(lambda: "held", what="status") == "held"

def test_not_a_journey():
    assert read_back(lambda: 3, what="x") == 3
'''


def _run_pack(tmp_path_factory, source: str):
    root = tmp_path_factory.mktemp("pack")
    (root / "test_pack.py").write_text(textwrap.dedent(source), encoding="utf-8")
    rows_path, junit_path = root / "rows.json", root / "junit.xml"
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    env.pop("DJANGO_SETTINGS_MODULE", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "journey_gate.plugin",
            "-p",
            "no:django",
            "-p",
            "no:cacheprovider",
            "-q",
            "--rootdir",
            str(root),
            "-c",
            os.devnull,
            f"--journey-report={rows_path}",
            "--journey-run-id=r-test",
            f"--junitxml={junit_path}",
            str(root / "test_pack.py"),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    rows = json.loads(rows_path.read_text(encoding="utf-8"))
    return proc, rows, ET.parse(junit_path).getroot()


@pytest.fixture(scope="module")
def plugin_run(tmp_path_factory):
    return _run_pack(tmp_path_factory, PACK)


def test_the_plugin_writes_one_row_per_journey_with_its_verdict(plugin_run):
    proc, rows, _ = plugin_run
    verdicts = {r["step"]: r["verdict"] for r in rows["rows"]}
    assert verdicts == {
        "T1": "PASS",
        "T2": "FAIL",
        "T3": "BLOCKED-ENV",
        "T4": "BLOCKED-ENV",
        "T5": "KNOWN-GAP",
        "T6": "FAIL",
    }, proc.stdout[-3000:]
    assert rows["run_id"] == "r-test"
    assert rows["status"] == "product_fail"
    assert rows["counts"] == {"PASS": 1, "FAIL": 2, "BLOCKED-ENV": 2, "KNOWN-GAP": 1}
    assert proc.returncode == 1


def test_rows_carry_the_observed_value_and_one_cause_line(plugin_run):
    _, rows, _ = plugin_run
    by_step = {r["step"]: r for r in rows["rows"]}
    assert by_step["T1"]["observed"] == "2"
    assert "1193756818" in by_step["T2"]["observed"]
    assert by_step["T3"]["observed"] == "mailgun_key: MAILGUN_WEBHOOK_SIGNING_KEY is not set"
    assert by_step["T4"]["observed"].startswith("fake CRM portal at http://127.0.0.1:1")
    assert "gap now passes" in by_step["T6"]["observed"]
    assert set(rows["columns"]) <= set(by_step["T1"])
    assert sorted(rows["blocked_causes"]) == sorted([by_step["T3"]["observed"], by_step["T4"]["observed"]])


def test_junit_carries_the_same_verdicts(plugin_run):
    _, _, junit = plugin_run
    verdicts = {}
    for case in junit.iter("testcase"):
        props = {p.get("name"): p.get("value") for p in case.iter("property")}
        if "verdict" in props:
            verdicts[props["step"]] = props["verdict"]
    assert verdicts["T1"] == "PASS" and verdicts["T3"] == "BLOCKED-ENV" and verdicts["T5"] == "KNOWN-GAP"
    names = {case.get("name") for case in junit.iter("testcase")}
    assert "test_not_a_journey" in names


ENV_PACK = '''
import pytest

@pytest.fixture(scope="session")
def research_database():
    raise ConnectionRefusedError(61, "Connection refused: is the server running on 127.0.0.1:55432?")

@pytest.mark.journey(step="E1", title="Contact enrolls", status="NEW", door="shell", expected="enrolled")
def test_first(research_database):
    raise AssertionError("must never run")

@pytest.mark.journey(step="E2", title="Row is listed", status="NEW", door="ui_rest", expected="listed")
def test_second(research_database):
    raise AssertionError("must never run")
'''


def test_a_session_fixture_that_cannot_reach_the_database_is_blocked_env(tmp_path_factory):
    proc, rows, _ = _run_pack(tmp_path_factory, ENV_PACK)
    by_step = {r["step"]: r for r in rows["rows"]}
    assert {s: r["verdict"] for s, r in by_step.items()} == {"E1": "BLOCKED-ENV", "E2": "BLOCKED-ENV"}, proc.stdout[-3000:]
    cause = by_step["E1"]["observed"]
    assert cause.startswith("ConnectionRefusedError: ") and "Connection refused" in cause
    assert "\n" not in cause
    assert rows["status"] == "environment_not_ready"
    assert rows["environment_ready"] is False
    assert rows["blocked_causes"] == [cause]


LEAK_PACK = '''
import pytest
from journey_gate.ledger import Ledger

@pytest.fixture
def ledger():
    book = Ledger("r-leak")
    try:
        yield book
    finally:
        book.teardown()

def _refuse():
    raise RuntimeError("portal answered 500 on delete")

@pytest.mark.journey(step="L1", title="Company is created", status="NEW", door="hubspot", expected="company created")
def test_leaks(ledger, journey_row):
    ledger.created("hubspot", "companies", "7", undo=_refuse)
    journey_row.observe("created")

@pytest.mark.journey(step="L2", title="Enrollment is cleaned up", status="NEW", door="shell", expected="clean")
def test_clean(ledger):
    ledger.created("shell", "enrollment", "9", undo=lambda: None)
'''


def test_a_ledger_teardown_failure_makes_the_run_a_teardown_leak(tmp_path_factory):
    proc, rows, _ = _run_pack(tmp_path_factory, LEAK_PACK)
    by_step = {r["step"]: r for r in rows["rows"]}
    assert by_step["L1"]["verdict"] == "PASS", proc.stdout[-3000:]
    assert by_step["L1"]["evidence"][report.TEARDOWN_KEY].startswith("TeardownError: ")
    assert "hubspot:companies:7" in by_step["L1"]["evidence"][report.TEARDOWN_KEY]
    assert report.TEARDOWN_KEY not in by_step["L2"]["evidence"]
    assert proc.returncode == 1
    assert rows["status"] == "teardown_leak"
    assert rows["teardown_leaks"] == ["L1"]


UNTITLED_PACK = '''
import pytest

@pytest.mark.journey(step="U1", status="NEW", door="shell", expected="answers 2")
def test_untitled():
    assert 1 + 1 == 2
'''

LONG_TITLE_PACK = '''
import pytest

@pytest.mark.journey(step="U2", status="NEW", door="shell", expected="answers 2", title="x" * 91)
def test_long_title():
    assert 1 + 1 == 2
'''


@pytest.mark.parametrize(
    "source, message",
    [
        (UNTITLED_PACK, "title is required"),
        (LONG_TITLE_PACK, "title is 91 characters; keep it to 90"),
    ],
)
def test_a_journey_needs_a_short_title(tmp_path_factory, source, message):
    root = tmp_path_factory.mktemp("untitled")
    (root / "test_pack.py").write_text(textwrap.dedent(source), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    env.pop("DJANGO_SETTINGS_MODULE", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "journey_gate.plugin",
            "-p",
            "no:django",
            "-p",
            "no:cacheprovider",
            "-q",
            "--rootdir",
            str(root),
            "-c",
            os.devnull,
            str(root / "test_pack.py"),
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 4, proc.stdout[-2000:] + proc.stderr[-2000:]
    assert message in proc.stdout + proc.stderr


def test_rows_carry_the_journey_title(plugin_run):
    _, rows, _ = plugin_run
    by_step = {r["step"]: r for r in rows["rows"]}
    assert by_step["T1"]["title"] == "Sum answers 2"
    assert "title" in rows["columns"]


def _summary_row(step, title, verdict, nodeid, expected="checks the thing"):
    return {
        "step": step,
        "title": title,
        "verdict": verdict,
        "door": "ui",
        "expected": expected,
        "observed": "",
        "nodeid": nodeid,
        "phase_s": {"setup": 1.0, "call": 2.0, "teardown": 0.5},
    }


def test_the_summary_groups_steps_under_their_family_and_names_each_journey():
    families = {
        "tests/workflows/ui/test_approvals.py": {"key": "workflows.ui_approvals", "title": "Approvals family"},
        "tests/workflows/ui/test_lanes.py": {"key": "workflows.ui_lanes", "title": "Lanes family"},
    }
    data = {
        "status": "product_fail",
        "counts": {"PASS": 2, "FAIL": 1},
        "rows": [
            _summary_row("UI-LANE.1", "Reject a lane candidate", "FAIL", "tests/workflows/ui/test_lanes.py::test_a"),
            _summary_row(
                "UI-APP.1",
                "Approve a drafted email",
                "PASS",
                "tests/workflows/ui/test_approvals.py::test_b",
                expected="assignment approved",
            ),
            _summary_row("X.1", "", "PASS", "tests/elsewhere/test_x.py::test_c", expected="falls back to expected"),
        ],
    }
    text = report.render_markdown_summary(data, families=families)
    overview = text.index("### What was tested")
    assert overview < text.index("- **Approvals family**: 1 step, 1 PASS") < text.index("- **Lanes family**: 1 step, 1 FAIL")
    assert text.index("#### Approvals family") < text.index("#### Lanes family") < text.index("#### Other journeys")
    assert "| UI-APP.1 | Approve a drafted email | PASS | ui | 1.0 / 2.0 / 0.5 |" in text
    assert "| UI-LANE.1 | Reject a lane candidate | FAIL |" in text
    assert "| X.1 | falls back to expected | PASS |" in text
    assert "- **UI-APP.1** assignment approved" in text
