"""The doors refuse anything but the fake portal, undo what they seed, and sign webhooks."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from journey_gate import doors
from journey_gate.doors import (
    MAX_ENV_RETRIES,
    HubSpotDoor,
    MailgunDoor,
    PortalDoorError,
    PortalGuardError,
    RateLimiter,
    ShellDoor,
    UiRestDoor,
    redirect_hubspot,
    require_loopback,
)
from journey_gate.ledger import Ledger
from journey_gate.verdicts import EnvironmentNotReady


class _DummyCRMClient:
    BASE_URL = "https://api.hubapi.com"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.hubapi.com",
        "http://api.hubapi.com:80",
        "https://127.0.0.1:8767",
        "http://10.0.0.5:8767",
        "http://127.0.0.1",
        "http://127.0.0.1:8767/crm",
        "http://user:pw@127.0.0.1:8767",
    ],
)
def test_only_a_loopback_http_origin_is_accepted(url):
    with pytest.raises(PortalGuardError):
        require_loopback(url)


def test_the_redirect_is_restored_even_when_the_block_raises(portal):
    real = _DummyCRMClient.BASE_URL
    with pytest.raises(RuntimeError):
        with redirect_hubspot(portal.base_url, client_cls=_DummyCRMClient):
            assert _DummyCRMClient.BASE_URL == portal.base_url
            raise RuntimeError("journey failed")
    assert _DummyCRMClient.BASE_URL == real == "https://api.hubapi.com"


def test_the_door_refuses_a_portal_it_was_not_configured_for(portal):
    with pytest.raises(PortalGuardError) as caught:
        HubSpotDoor(portal.base_url, "999999001", Ledger("r"))
    assert "answers as portal 424242" in str(caught.value)


def test_an_unreachable_portal_is_an_environment_problem_not_a_failure():
    with pytest.raises(EnvironmentNotReady):
        HubSpotDoor("http://127.0.0.1:9", "424242", Ledger("r"), timeout=1)


class FakeClock:
    """A monotonic clock that advances only when told or when paused."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.pauses: list[float] = []

    def __call__(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.now += seconds


def _limiter(clock: FakeClock, capacity: int = 3, per_second: float = 2.0) -> RateLimiter:
    return RateLimiter(capacity=capacity, per_second=per_second, monotonic=clock, pause=clock.pause)


def test_a_full_bucket_serves_capacity_calls_without_waiting():
    clock = FakeClock()
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.acquire()
    assert clock.pauses == []
    assert limiter.calls == 3
    assert limiter.waited_s == 0.0
    assert limiter.tokens == pytest.approx(0.0)


def test_an_empty_bucket_waits_exactly_until_one_token_has_refilled():
    clock = FakeClock()
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.acquire()
    clock.now += 0.2
    limiter.acquire()
    assert clock.pauses == [pytest.approx((1 - 0.4) / 2.0)]
    assert limiter.waited_s == pytest.approx(0.3)
    assert limiter.calls == 4
    assert limiter.tokens == pytest.approx(0.0)


def test_tokens_refill_with_elapsed_time_and_never_exceed_capacity():
    clock = FakeClock()
    limiter = _limiter(clock)
    for _ in range(3):
        limiter.acquire()
    clock.now += 1.0
    limiter.acquire()
    assert limiter.tokens == pytest.approx(1.0)
    clock.now += 3600.0
    limiter.acquire()
    assert limiter.tokens == pytest.approx(2.0)
    assert clock.pauses == []


def test_reset_restores_a_full_bucket_and_clears_the_counters():
    clock = FakeClock()
    limiter = _limiter(clock)
    for _ in range(4):
        limiter.acquire()
    assert limiter.waited_s > 0
    limiter.reset()
    assert (limiter.tokens, limiter.calls, limiter.waited_s) == (3.0, 0, 0.0)
    for _ in range(3):
        limiter.acquire()
    assert len(clock.pauses) == 1


@pytest.mark.parametrize("capacity, per_second", [(0, 1.0), (-1, 1.0), (1, 0.0), (1, -2.0)])
def test_a_limiter_needs_a_positive_capacity_and_rate(capacity, per_second):
    with pytest.raises(ValueError):
        RateLimiter(capacity=capacity, per_second=per_second)


@pytest.fixture
def quiet_door(portal):
    clock = FakeClock()
    limiter = RateLimiter(capacity=1000, per_second=1000.0, monotonic=clock, pause=clock.pause)
    door = HubSpotDoor(portal.base_url, portal.portal_id, Ledger("r"), limiter=limiter)
    company = door.seed("companies", {"domain": "qa-retry.example"})
    yield door, company, clock
    door.outage(None)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_environment_answers_are_retried_and_counted(quiet_door, status):
    door, company, clock = quiet_door
    door.outage({"mode": "http_error", "status": status, "count": 2, "path_prefix": "/crm/v3/objects/companies"})

    assert door.get("companies", company, ["domain"])["properties"]["domain"] == "qa-retry.example"
    assert door.env_retries == 2
    assert clock.pauses[-2:] == [pytest.approx(0.05), pytest.approx(0.1)]


def test_a_persistent_environment_answer_is_not_ready_after_the_retry_budget(quiet_door):
    door, company, _ = quiet_door
    door.outage({"mode": "http_error", "status": 503, "path_prefix": "/crm/v3/objects/companies"})

    with pytest.raises(EnvironmentNotReady, match=f"after {MAX_ENV_RETRIES} retries"):
        door.get("companies", company)
    assert door.env_retries == MAX_ENV_RETRIES


@pytest.mark.parametrize("status", [400, 403, 409])
def test_a_product_answer_is_never_retried(quiet_door, status):
    door, company, _ = quiet_door
    door.outage({"mode": "http_error", "status": status, "count": 1, "path_prefix": "/crm/v3/objects/companies"})

    with pytest.raises(PortalDoorError) as caught:
        door.get("companies", company)
    assert caught.value.status == status
    assert door.env_retries == 0


def test_seeded_records_are_removed_by_the_ledger(portal):
    book = Ledger("r")
    door = HubSpotDoor(portal.base_url, portal.portal_id, book)
    company = door.seed("companies", {"domain": "qa-alpha.example", "name": "Alpha"}, key="alpha")
    contact = door.seed("contacts", {"email": "owner@qa-alpha.example"})
    door.associate(f"contacts:{contact}", "alpha", 1)
    assert door.get("companies", company, ["domain"])["properties"]["domain"] == "qa-alpha.example"
    assert door.associated("contacts", contact, "companies") == [company]

    book.teardown()

    assert door.get("companies", company) is None
    assert door.get("contacts", contact) is None


def test_mailgun_envelopes_sign_and_verify_hmac_sha256():
    door = MailgunDoor("journey-signing-key", client=SimpleNamespace())
    envelope = door.envelope({"event": "failed", "severity": "permanent"})
    sig = envelope["signature"]

    assert door.verify(sig["timestamp"], sig["token"], sig["signature"]) is True
    assert door.verify(sig["timestamp"], sig["token"], "0" * 64) is False


def test_mailgun_door_without_a_signing_key_is_blocked_env():
    with pytest.raises(EnvironmentNotReady):
        MailgunDoor("", client=SimpleNamespace())


def test_mailgun_door_delivers_signed_envelope_to_injected_client():
    received: list[tuple[str, dict]] = []

    class FakeClient:
        def post(self, url, body, format="json"):
            del format
            received.append((url, body))
            ok = door.verify(
                body["signature"]["timestamp"],
                body["signature"]["token"],
                body["signature"]["signature"],
            )
            return SimpleNamespace(
                status_code=200 if ok else 401,
                json=lambda: {"event_type": body["event-data"]["event"]} if ok else {"detail": "bad sig"},
            )

    door = MailgunDoor("journey-signing-key", client=FakeClient(), url="/webhooks/mailgun/")
    status, body = door.deliver({"event": "delivered", "id": "evt-1"})
    assert status == 200
    assert body == {"event_type": "delivered"}
    assert received[0][0] == "/webhooks/mailgun/"


def test_shell_and_ui_rest_doors_operate_with_injected_hooks():
    entered: list[str] = []

    @contextlib.contextmanager
    def scope(org):
        entered.append(org)
        yield

    shell = ShellDoor("org-42", Ledger("r"), tenant_scope=scope)
    assert shell.call(lambda x: x + 1, 41) == 42
    assert shell.bound(lambda: "scoped") == "scoped"
    assert entered == ["org-42"]

    class FakeRestClient:
        def get(self, url, params):
            return SimpleNamespace(status_code=200, json=lambda: {"url": url, "params": params})

        def post(self, url, body, format="json"):
            del format
            return SimpleNamespace(status_code=201, json=lambda: {"url": url, "body": body})

        def put(self, url, body, format="json"):
            del format
            return SimpleNamespace(status_code=200, json=lambda: {"url": url, "body": body})

    rest = UiRestDoor(user=None, ledger=Ledger("r"), client=FakeRestClient())
    assert rest.get("/api/items/", page=1) == (200, {"url": "/api/items/", "params": {"page": 1}})
    assert rest.post("/api/items/", {"name": "a"}) == (201, {"url": "/api/items/", "body": {"name": "a"}})
    assert rest.put("/api/items/1/", {"name": "b"}) == (200, {"url": "/api/items/1/", "body": {"name": "b"}})


def test_every_door_call_and_every_retry_takes_one_token_from_its_limiter(portal):
    clock = FakeClock()
    limiter = RateLimiter(capacity=1000, per_second=1000.0, monotonic=clock, pause=clock.pause)
    door = HubSpotDoor(portal.base_url, portal.portal_id, Ledger("r"), limiter=limiter)
    assert door.limiter is limiter
    assert limiter.calls == 1

    company = door.seed("companies", {"domain": "qa-tokens.example"})
    assert limiter.calls == 2
    door.outage({"mode": "http_error", "status": 503, "count": 2, "path_prefix": "/crm/v3/objects/companies"})
    assert limiter.calls == 3
    door.get("companies", company)
    assert limiter.calls == 6
    door.outage(None)


def test_a_door_without_a_limiter_shares_the_process_limiter(portal):
    before = doors.SHARED_LIMITER.calls
    door = HubSpotDoor(portal.base_url, portal.portal_id, Ledger("r"))
    assert door.limiter is doors.SHARED_LIMITER
    door.writes()
    assert doors.SHARED_LIMITER.calls == before + 2
