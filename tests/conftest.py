"""Shared pytest fixtures for journey-gate framework tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from _fake_portal import start_in_thread

from journey_gate import doors
from journey_gate.ledger import Ledger
from journey_gate.preflight import Preflight

FAKE_PORTAL_ID = "424242"


@pytest.fixture(scope="session")
def fake_portal():
    server, base_url, state = start_in_thread(portal_id=FAKE_PORTAL_ID)
    try:
        yield SimpleNamespace(base_url=base_url, state=state, portal_id=FAKE_PORTAL_ID)
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def portal(fake_portal):
    fake_portal.state.reset()
    fake_portal.state.portal_id = FAKE_PORTAL_ID
    try:
        yield fake_portal
    finally:
        fake_portal.state.reset()


@pytest.fixture(scope="session")
def journey_preflight(fake_portal):
    preflight = Preflight()

    def _check_portal() -> str | None:
        fake_portal.state.reset()
        fake_portal.state.portal_id = FAKE_PORTAL_ID
        doors.HubSpotDoor(fake_portal.base_url, fake_portal.portal_id, Ledger("preflight"))
        return None

    preflight.register("fake_crm", _check_portal)
    preflight.register("hubspot_portal", _check_portal)
    return preflight.run()


@pytest.fixture(autouse=True)
def _reset_shared_limiter():
    doors.SHARED_LIMITER.reset()
    yield doors.SHARED_LIMITER
