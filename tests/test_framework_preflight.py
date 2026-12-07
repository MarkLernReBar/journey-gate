"""The preflight names each missing piece once and never reports it as a product failure."""

from __future__ import annotations

import pytest

from journey_gate.preflight import Preflight, failed
from journey_gate.verdicts import EnvironmentNotReady


def _down():
    raise EnvironmentNotReady("fake CRM portal at http://127.0.0.1:9 is not answering")


def _crash():
    raise KeyError("HUBSPOT_ENCRYPTION_KEY")


def test_each_check_answers_ready_or_one_cause_line():
    preflight = Preflight()
    preflight.register("database", lambda: None)
    preflight.register("fake_crm", _down)
    preflight.register("encryption", _crash)
    preflight.register("signing", lambda: "MAILGUN_WEBHOOK_SIGNING_KEY\n   is not set")

    results = preflight.run()

    assert results["database"] is None
    assert results["fake_crm"] == "fake CRM portal at http://127.0.0.1:9 is not answering"
    assert results["encryption"] == "KeyError: 'HUBSPOT_ENCRYPTION_KEY'"
    assert results["signing"] == "MAILGUN_WEBHOOK_SIGNING_KEY is not set"
    assert set(failed(results)) == {"fake_crm", "encryption", "signing"}


def test_a_check_name_is_registered_once():
    preflight = Preflight()
    preflight.register("database", lambda: None)
    with pytest.raises(ValueError):
        preflight.register("database", lambda: None)


def test_this_package_preflight_is_ready_in_the_test_environment(journey_preflight):
    assert failed(journey_preflight) == {}
    assert {"fake_crm", "hubspot_portal"} <= set(journey_preflight)
