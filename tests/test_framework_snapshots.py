"""Approved snapshots fail on any real difference, mask run noise, and never self-approve in CI."""

from __future__ import annotations

import pytest

from journey_gate.snapshots import UPDATE_ENV, SnapshotMismatch, assert_matches_snapshot, normalise

WRITE = {
    "method": "POST",
    "path": "/crm/v3/objects/companies",
    "at": "2026-12-01T11:41:22.440Z",
    "body": {
        "properties": {
            "domain": "acme15.example",
            "seat_count": 1024,
            "hs_object_id": "70000000001",
            "hs_timestamp": 1796125527051,
        }
    },
}


def test_run_to_run_values_are_masked_and_the_rest_is_kept():
    masked = normalise(WRITE)

    assert masked["at"] == "<timestamp>"
    assert masked["body"]["properties"]["hs_object_id"] == "<record-id-1>"
    assert masked["body"]["properties"]["hs_timestamp"] == "<epoch-ms>"
    assert masked["body"]["properties"]["seat_count"] == 1024
    assert masked["path"] == "/crm/v3/objects/companies"


def test_an_update_writes_the_snapshot_and_a_matching_run_passes(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv(UPDATE_ENV, "1")
    assert_matches_snapshot("j4_demo", [WRITE], directory=tmp_path)
    monkeypatch.delenv(UPDATE_ENV)

    again = dict(WRITE, at="2026-12-02T09:00:00.000Z")
    assert assert_matches_snapshot("j4_demo", [again], directory=tmp_path)[0]["path"] == WRITE["path"]


def test_a_mapping_regression_fails_with_a_diff(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv(UPDATE_ENV, "1")
    assert_matches_snapshot("j4_demo", [WRITE], directory=tmp_path)
    monkeypatch.delenv(UPDATE_ENV)
    wrong_column = {**WRITE, "body": {"properties": {**WRITE["body"]["properties"], "seat_count": 3079}}}

    with pytest.raises(SnapshotMismatch) as caught:
        assert_matches_snapshot("j4_demo", [wrong_column], directory=tmp_path)

    assert "-      seat_count: 1024" in str(caught.value)
    assert "+      seat_count: 3079" in str(caught.value)


def test_a_missing_snapshot_fails_rather_than_passing(tmp_path, monkeypatch):
    monkeypatch.delenv(UPDATE_ENV, raising=False)
    with pytest.raises(SnapshotMismatch, match="no approved snapshot"):
        assert_matches_snapshot("never_approved", [WRITE], directory=tmp_path)


def test_ci_can_never_approve_its_own_output(tmp_path, monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv(UPDATE_ENV, "1")
    with pytest.raises(SnapshotMismatch, match="refused under CI"):
        assert_matches_snapshot("j4_demo", [WRITE], directory=tmp_path)
    assert not (tmp_path / "j4_demo.yaml").exists()


ASSOCIATE = {
    "method": "PUT",
    "path": "/crm/v4/objects/contacts/70000000002/associations/default/companies/70000000001",
    "body": {
        "contact": 70000000002,
        "company": "70000000001",
        "run": "0b7c1f6e-2a4d-4d7e-9c55-1f2e3d4c5b6a",
        "other_run": "9f8e7d6c-5b4a-4c3d-8e2f-1a0b9c8d7e6f",
    },
}


def test_ids_are_numbered_in_order_of_first_appearance_within_one_payload():
    masked = normalise([ASSOCIATE, WRITE])

    assert masked[0]["body"] == {
        "company": "<record-id-1>",
        "contact": "<record-id-2>",
        "other_run": "<uuid-1>",
        "run": "<uuid-2>",
    }
    assert masked[0]["path"] == "/crm/v4/objects/contacts/<record-id-2>/associations/default/companies/<record-id-1>"
    assert masked[1]["body"]["properties"]["hs_object_id"] == "<record-id-1>"
    assert normalise(WRITE)["body"]["properties"]["hs_object_id"] == "<record-id-1>"


def test_a_write_sent_to_the_wrong_record_fails(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv(UPDATE_ENV, "1")
    assert_matches_snapshot("j4_demo", [ASSOCIATE], directory=tmp_path)
    monkeypatch.delenv(UPDATE_ENV)
    swapped = {**ASSOCIATE, "path": "/crm/v4/objects/contacts/70000000001/associations/default/companies/70000000002"}

    with pytest.raises(SnapshotMismatch) as caught:
        assert_matches_snapshot("j4_demo", [swapped], directory=tmp_path)
    assert "companies/<record-id-1>" in str(caught.value)

    rerun = {
        **ASSOCIATE,
        "path": "/crm/v4/objects/contacts/70000000012/associations/default/companies/70000000011",
        "body": {**ASSOCIATE["body"], "contact": 70000000012, "company": "70000000011"},
    }
    assert_matches_snapshot("j4_demo", [rerun], directory=tmp_path)
