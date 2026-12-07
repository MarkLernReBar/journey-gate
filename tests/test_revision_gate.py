"""Offline tests for revision-pinned browser observation reconciliation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from journey_gate import (
    RevisionGateError,
    capture_revision_pinned_walk,
    extract_revision,
    fetch_version_revision,
    reconcile_observation_dir,
    reconcile_observation_evidence,
)
from journey_gate.revision_gate import main as revision_gate_main


def _sample_evidence(
    *,
    at_capture: str | None = "rev-101",
    screenshot_path: str | None = "capture.png",
    screenshot_sha256: str | None = None,
    extra_failure_reasons: list[str] | None = None,
) -> dict[str, Any]:
    screenshot: dict[str, Any] = {}
    if screenshot_path is not None:
        screenshot["path"] = screenshot_path
        screenshot["bytes"] = 128
    if screenshot_sha256 is not None:
        screenshot["sha256"] = screenshot_sha256
    return {
        "journey": "checkout-smoke",
        "captured_at_utc": "2026-12-07T12:00:00Z",
        "host": "https://app.example.test",
        "tenant": {
            "session_org_id": "org-1",
            "organization_slug": "acme",
            "organization_name": "Acme Corp",
        },
        "revision": {"at_capture": at_capture},
        "screenshot": screenshot,
        "server_errors": 0,
        "console": {"errors": []},
        "network_failures": [],
        "on_screen_strings": {"headings": ["Dashboard"]},
        "assertions": [
            {"id": "page_loaded", "expected": True, "observed": True, "passed": True}
        ],
        "failure_reasons": list(extra_failure_reasons or []),
    }


def _write_obs_dir(
    tmp_path: Path,
    *,
    evidence: dict[str, Any],
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    write_screenshot_bytes: bytes | None = None,
) -> Path:
    (tmp_path / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
    if before is not None:
        (tmp_path / "revision-before.json").write_text(json.dumps(before), encoding="utf-8")
    if after is not None:
        (tmp_path / "revision-after.json").write_text(json.dumps(after), encoding="utf-8")
    if write_screenshot_bytes is not None:
        (tmp_path / "capture.png").write_bytes(write_screenshot_bytes)
    return tmp_path


def test_reconcile_passes_when_all_three_reads_agree_and_screenshot_present() -> None:
    result = reconcile_observation_evidence(
        _sample_evidence(at_capture="sha-aaa"),
        before_payload={"revision": "sha-aaa"},
        after_payload={"revision": "sha-aaa"},
        expected_revision="sha-aaa",
    )
    assert result.passed is True
    assert result.verdict == "PASS"
    assert result.revision.agrees is True
    assert result.failure_reasons == ()
    assert any(
        row["id"] == "revision_agrees" and row["passed"] is True
        for row in result.evidence["assertions"]
    )
    assert "verdict: **PASS**" in result.summary_markdown


def test_reconcile_fails_closed_on_mid_walk_deploy_drift() -> None:
    result = reconcile_observation_evidence(
        _sample_evidence(at_capture="sha-old"),
        before_payload={"revision": "sha-old"},
        after_payload={"revision": "sha-new"},
    )
    assert result.passed is False
    assert result.verdict == "FAIL"
    assert result.revision.agrees is False
    assert any("CHANGED during the walk" in reason for reason in result.failure_reasons)


def test_reconcile_fails_closed_on_stale_deploy_vs_expected_revision() -> None:
    result = reconcile_observation_evidence(
        _sample_evidence(at_capture="sha-stale"),
        before_payload={"revision": "sha-stale"},
        after_payload={"revision": "sha-stale"},
        expected_revision="sha-target",
    )
    assert result.passed is False
    assert any("expected deploy revision" in reason for reason in result.failure_reasons)


def test_reconcile_fails_closed_on_missing_version_read_or_missing_screenshot() -> None:
    missing_after = reconcile_observation_evidence(
        _sample_evidence(at_capture="sha-1"),
        before_payload={"revision": "sha-1"},
        after_payload={},
    )
    assert missing_after.passed is False
    assert any("read is missing" in reason for reason in missing_after.failure_reasons)

    no_shot = reconcile_observation_evidence(
        _sample_evidence(at_capture="sha-1", screenshot_path=None),
        before_payload={"revision": "sha-1"},
        after_payload={"revision": "sha-1"},
    )
    assert no_shot.passed is False
    assert any("no screenshot was captured" in reason for reason in no_shot.failure_reasons)


def test_reconcile_is_idempotent_across_repeated_runs(tmp_path: Path) -> None:
    shot_bytes = b"\x89PNG\r\n\x1a\nfakepng"
    sha = hashlib.sha256(shot_bytes).hexdigest()
    _write_obs_dir(
        tmp_path,
        evidence=_sample_evidence(at_capture="sha-1", screenshot_sha256=sha),
        before={"revision": "sha-1"},
        after={"revision": "sha-1"},
        write_screenshot_bytes=shot_bytes,
    )

    first = reconcile_observation_dir(tmp_path, verify_screenshot_file=True)
    second = reconcile_observation_dir(tmp_path, verify_screenshot_file=True)
    assert first.passed and second.passed

    saved = json.loads((tmp_path / "evidence.json").read_text(encoding="utf-8"))
    rev_assertions = [row for row in saved["assertions"] if row["id"] == "revision_agrees"]
    assert len(rev_assertions) == 1
    assert (tmp_path / "summary.md").is_file()


def test_reconcile_detects_tampered_or_missing_screenshot_file(tmp_path: Path) -> None:
    _write_obs_dir(
        tmp_path,
        evidence=_sample_evidence(at_capture="sha-1", screenshot_sha256="0" * 64),
        before={"revision": "sha-1"},
        after={"revision": "sha-1"},
        write_screenshot_bytes=b"real-png-bytes",
    )
    mismatch = reconcile_observation_dir(tmp_path, verify_screenshot_file=True)
    assert mismatch.passed is False
    assert any("sha256 digest mismatch" in reason for reason in mismatch.failure_reasons)


def test_reconcile_dir_rejects_incomplete_directory(tmp_path: Path) -> None:
    (tmp_path / "evidence.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RevisionGateError, match="revision-before.json"):
        reconcile_observation_dir(tmp_path)


def test_capture_revision_pinned_walk_brackets_walk_with_before_and_after_reads() -> None:
    calls: list[str] = []

    def read_version() -> dict[str, str]:
        calls.append("version")
        return {"revision": "rev-777"}

    def walk() -> dict[str, Any]:
        calls.append("walk")
        return _sample_evidence(at_capture="rev-777")

    result = capture_revision_pinned_walk(
        walk,
        read_version=read_version,
        expected_revision="rev-777",
    )
    assert calls == ["version", "walk", "version"]
    assert result.passed is True


def test_extract_and_fetch_version_revision_validation() -> None:
    assert extract_revision({"revision": "  abc123  "}) == "abc123"
    assert extract_revision({"revision": ""}) is None
    assert extract_revision({"revision": True}) is None
    assert extract_revision(["not", "a", "dict"]) is None

    rev = fetch_version_revision(
        "http://127.0.0.1:8000/api/version",
        fetcher=lambda _url: {"revision": "build-42"},
    )
    assert rev == "build-42"

    with pytest.raises(RevisionGateError, match="did not return"):
        fetch_version_revision(
            "http://127.0.0.1:8000/api/version",
            fetcher=lambda _url: {"revision": ""},
        )


def test_cli_returns_zero_on_pass_and_one_on_drift(tmp_path: Path) -> None:
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    _write_obs_dir(
        ok_dir,
        evidence=_sample_evidence(at_capture="rev-1"),
        before={"revision": "rev-1"},
        after={"revision": "rev-1"},
    )
    assert revision_gate_main(["--out", str(ok_dir), "--expected-revision", "rev-1"]) == 0

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    _write_obs_dir(
        bad_dir,
        evidence=_sample_evidence(at_capture="rev-1"),
        before={"revision": "rev-1"},
        after={"revision": "rev-2"},
    )
    assert revision_gate_main(["--out", str(bad_dir)]) == 1
