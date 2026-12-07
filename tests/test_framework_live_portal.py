"""The 7-layer live-portal guards, proven against the in-process loopback fake."""

from __future__ import annotations

import datetime as dt
import socket

import pytest

from journey_gate import live_portal as lp
from journey_gate.doors import RateLimiter
from journey_gate.ledger import Ledger, TeardownError
from journey_gate.sweep import sweep
from journey_gate.verdicts import EnvironmentNotReady

TOKEN = "pat-test-not-a-real-token"
PINNED_ID = "424242001"
NS_ROOT = "journeys.sandbox.example"
LIVE_TLD_ROOT = "journeys.acme-sandbox.org"
NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.timezone.utc)
TAG = lp.new_run_tag(NOW, rand="a1b2c3")


def _iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _rewriting_opener(base_url: str, *, fail: dict | None = None, seen: list | None = None):
    real = lp.urllib_opener(timeout=5)

    def open_(method, url, headers, body):
        if seen is not None:
            seen.append((method, url, headers.get("Authorization")))
        for (want_method, fragment), status in (fail or {}).items():
            if method == want_method and fragment in url:
                return status, b'{"status":"error","message":"injected"}'
        return real(method, url.replace(lp.PORTAL_BASE, base_url), headers, body)

    return open_


@pytest.fixture
def pinned(portal):
    portal.state.portal_id = PINNED_ID
    return portal


def _door(pinned, ledger=None, *, tag=TAG, namespace_root=NS_ROOT, **kwargs) -> lp.LiveHubSpotDoor:
    opener = kwargs.pop("opener", None) or _rewriting_opener(pinned.base_url)
    cfg = lp.LivePortalConfig(token=TOKEN, portal_id=PINNED_ID, namespace_root=namespace_root)
    return lp.LiveHubSpotDoor(
        cfg,
        ledger or Ledger("t"),
        lp.RunNamespace(tag, namespace_root=namespace_root),
        opener=opener,
        limiter=kwargs.pop("limiter", RateLimiter()),
        **kwargs,
    )


# --- namespace ------------------------------------------------------------------------------


def test_a_run_tag_is_a_sortable_dns_label_that_names_its_start():
    assert TAG == "jr202612041200-a1b2c3"
    assert lp.tag_started_at(TAG) == NOW
    assert lp.tags_in(f"owner@acme-example.{TAG}.{NS_ROOT}") == {TAG}
    with pytest.raises(ValueError):
        lp.RunNamespace("Robert'); DROP")


def test_the_namespace_moves_emails_domains_and_names_into_the_run_and_never_twice():
    ns = lp.RunNamespace(TAG, namespace_root=NS_ROOT)

    assert ns.email("Owner@acme.example") == f"Owner@acme-example.{TAG}.{NS_ROOT}"
    assert ns.domain("sub.acme.example") == f"sub-acme-example.{TAG}.{NS_ROOT}"
    assert ns.email(ns.email("owner@acme.example")) == ns.email("owner@acme.example")
    assert ns.name("Lead") == f"Lead [{TAG}]"
    assert ns.properties("contacts", {"email": "a@b.example", "firstname": "Ann"}) == {
        "email": f"a@b-example.{TAG}.{NS_ROOT}",
        "firstname": "Ann",
    }
    assert ns.properties("companies", {"domain": "b.example", "name": "B"}) == {
        "domain": f"b-example.{TAG}.{NS_ROOT}",
        "name": f"B [{TAG}]",
    }
    assert ns.owns(f"x@b-example.{TAG}.{NS_ROOT}") and not ns.owns("x@b.example")


@pytest.mark.parametrize(
    "fixture_email",
    [
        "owner@j3-person-co.example",
        "DUP@contract-dup.example",
        "ops@j10-acme.example",
        "a.b+c@sub.domain.example",
        "x@" + "long-" * 20 + "co.example",
    ],
)
def test_every_namespaced_email_under_real_tld_root_is_acceptable(fixture_email):
    namespaced = lp.RunNamespace(TAG, namespace_root=LIVE_TLD_ROOT).email(fixture_email)

    assert lp.email_acceptable(namespaced), namespaced
    assert lp.tags_in(namespaced) == {TAG}
    assert not lp.email_acceptable(fixture_email)


@pytest.mark.parametrize(
    "email, ok",
    [
        ("owner@acme.com", True),
        ("owner@acme.example", False),
        ("owner@acme.test", False),
        ("owner@localhost", False),
        ("no-at-sign.com", False),
        ("a@-bad.com", False),
        ("a@acme.c0m", False),
    ],
)
def test_the_email_check_mirrors_crm_refusals(email, ok):
    assert lp.email_acceptable(email) is ok


def test_the_identity_namespace_leaves_the_fake_tier_byte_for_byte_unchanged():
    ns = lp.RunNamespace()

    assert not ns.active
    assert ns.email("owner@acme.example") == "owner@acme.example"
    assert ns.properties("leads", {"hs_lead_name": "Lead"}) == {"hs_lead_name": "Lead"}


# --- configuration and portal pin -----------------------------------------------------------


def test_the_lane_is_off_unless_asked_and_refuses_an_unknown_target(monkeypatch):
    monkeypatch.delenv(lp.TARGET_ENV, raising=False)
    assert lp.target() == "fake" and not lp.is_live()
    monkeypatch.setenv(lp.TARGET_ENV, "production")
    with pytest.raises(lp.PortalGuardError):
        lp.target()


def test_the_config_needs_a_token_and_cannot_move_the_pin():
    with pytest.raises(EnvironmentNotReady, match=lp.TOKEN_ENV):
        lp.LivePortalConfig.from_env({}, pinned_portal_id=PINNED_ID)
    with pytest.raises(lp.PortalGuardError, match="pinned"):
        lp.LivePortalConfig.from_env({lp.TOKEN_ENV: TOKEN, lp.PORTAL_ENV: "9999999"}, pinned_portal_id=PINNED_ID)
    config = lp.LivePortalConfig.from_env({lp.TOKEN_ENV: TOKEN}, pinned_portal_id=PINNED_ID)
    assert config.portal_id == PINNED_ID
    assert TOKEN not in repr(config)


def test_a_token_for_another_portal_is_refused_before_any_write(portal):
    portal.state.portal_id = "1234567"
    seen: list = []

    with pytest.raises(lp.PortalGuardError, match="not the pinned test portal"):
        _door(portal, opener=_rewriting_opener(portal.base_url, seen=seen))

    assert [(m, u.rsplit("/", 3)[-3:]) for m, u, _ in seen] == [("GET", ["account-info", "v3", "details"])]
    assert portal.state.objects == {}


def test_a_refused_token_is_an_environment_answer_not_a_product_verdict(pinned):
    opener = _rewriting_opener(pinned.base_url, fail={("GET", "/account-info"): 401})

    with pytest.raises(EnvironmentNotReady, match="401"):
        lp.check_portal(TOKEN, pinned_portal_id=PINNED_ID, opener=opener)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.hubapi.com/crm/v3/objects/contacts",
        "https://api.mailgun.net/v3/x/messages",
        "https://api.hubapi.com.evil.example/crm",
        "https://user:pw@api.hubapi.com/crm",
    ],
)
def test_only_the_portal_host_over_https_is_a_portal_url(url):
    with pytest.raises(lp.PortalGuardError):
        lp.require_portal_url(url)


# --- door: namespace, ownership, teardown, rate limit ---------------------------------------


def test_seeds_are_namespaced_and_every_call_carries_the_run_token(pinned):
    seen: list = []
    door = _door(pinned, opener=_rewriting_opener(pinned.base_url, seen=seen))

    contact_id = door.seed("contacts", {"email": "owner@acme.example"})

    record = door.get("contacts", contact_id, ["email"])
    assert record["properties"]["email"] == f"owner@acme-example.{TAG}.{NS_ROOT}"
    assert door.find("contacts", "email", "owner@acme.example")["id"] == contact_id
    assert {auth for _, _, auth in seen} == {f"Bearer {TOKEN}"}


def test_the_door_changes_only_records_this_run_created(pinned):
    stranger = pinned.state.create_object("contacts", {"email": "human@fixture.example"})
    door = _door(pinned)
    mine = door.seed("contacts", {"email": "owner@acme.example"})

    door.set("contacts", mine, {"firstname": "Ann"})
    with pytest.raises(lp.ForeignRecordError):
        door.set("contacts", str(stranger["id"]), {"firstname": "Mallory"})
    with pytest.raises(lp.ForeignRecordError):
        door.associate(f"contacts:{mine}", f"contacts:{stranger['id']}")
    with pytest.raises(lp.ForeignRecordError):
        door.seed("leads", {"hs_lead_name": "L"}, associations=[{"to": {"id": str(stranger["id"])}, "types": []}])
    assert door.get("contacts", str(stranger["id"]), ["firstname"])["properties"].get("firstname") in (None, "")


def test_the_fakes_controls_are_refused_on_a_real_portal(pinned):
    door = _door(pinned)

    with pytest.raises(lp.FakeOnlyError):
        door.owners([{"id": "1"}])
    with pytest.raises(lp.FakeOnlyError):
        door.outage({"mode": "500"})


def test_teardown_deletes_what_the_stack_and_the_product_created_newest_first(pinned):
    book = Ledger("t")
    door = _door(pinned, book)
    company = door.seed("companies", {"domain": "acme.example"})
    contact = door.seed("contacts", {"email": "owner@acme.example"})
    door.adopt("leads", pinned.state.create_object("leads", {"hs_lead_name": "made by the product"})["id"])

    undone = book.teardown()

    assert [e.ident for e in undone][-2:] == [contact, company]
    for kind, ident in (("companies", company), ("contacts", contact)):
        assert door.get(kind, ident) is None


def test_a_failed_delete_is_a_reported_leak_not_a_silent_one(pinned):
    book = Ledger("t")
    door = _door(pinned, book, opener=_rewriting_opener(pinned.base_url, fail={("DELETE", "/contacts/"): 500}))
    door.seed("contacts", {"email": "owner@acme.example"})

    with pytest.raises(TeardownError, match="contacts"):
        book.teardown()


def test_environment_answers_retry_through_the_shared_limiter(pinned):
    calls = {"n": 0}
    real = _rewriting_opener(pinned.base_url)

    def flaky(method, url, headers, body):
        if "/crm/v3/objects/contacts/" in url and method == "GET" and calls["n"] < 2:
            calls["n"] += 1
            return 429, b"{}"
        return real(method, url, headers, body)

    pauses: list[float] = []
    limiter = RateLimiter(pause=pauses.append)
    door = _door(pinned, opener=flaky, limiter=limiter)
    contact = door.seed("contacts", {"email": "owner@acme.example"})

    assert door.get("contacts", contact)["id"] == contact
    assert door.env_retries == 2 and len(pauses) >= 2
    assert limiter.calls >= 4


# --- recorder -------------------------------------------------------------------------------


def test_the_recorder_refuses_other_hosts_and_foreign_bearers_and_keeps_loopback():
    recorder = lp.PortalRecorder(TOKEN)

    recorder.check("GET", "http://127.0.0.1:5432/x", {})
    recorder.check("GET", "https://api.hubapi.com/crm/v3/owners/", {"Authorization": f"Bearer {TOKEN}"})
    with pytest.raises(lp.PortalGuardError):
        recorder.check("POST", "https://api.mailgun.net/v3/x/messages", {})
    with pytest.raises(lp.PortalGuardError, match="bearer"):
        recorder.check("GET", "https://api.hubapi.com/crm/v3/owners/", {"Authorization": "Bearer someone-else"})


def test_the_recorder_logs_the_products_calls_and_hands_its_creates_to_the_ledger():
    adopted: list = []
    recorder = lp.PortalRecorder(TOKEN, on_create=lambda kind, ident: adopted.append((kind, ident)))

    recorder.record("POST", "https://api.hubapi.com/crm/v3/objects/leads", {"properties": {}}, 201, {"id": "11"})
    recorder.record(
        "POST",
        "https://api.hubapi.com/crm/v3/objects/notes/batch/create",
        {},
        201,
        {"results": [{"id": "21"}, {"id": "22"}]},
    )
    recorder.record("POST", "https://api.hubapi.com/crm/v3/objects/contacts/search", {}, 200, {"results": []})
    recorder.record("POST", "https://api.hubapi.com/crm/v3/objects/leads", {}, 400, {"id": "never"})

    assert adopted == [("leads", "11"), ("notes", "21"), ("notes", "22")]
    assert [(r["method"], r["path"], r["status"]) for r in recorder.log][2] == (
        "POST",
        "/crm/v3/objects/contacts/search",
        200,
    )


def test_the_recorder_wraps_requests_sessions_only_inside_its_block():
    requests = pytest.importorskip("requests")
    from requests.adapters import BaseAdapter
    from requests.models import Response

    class Canned(BaseAdapter):
        def send(self, request, **kwargs):
            del kwargs
            response = Response()
            response.status_code, response._content, response.url = 201, b'{"id": "77"}', request.url
            response.request = request
            return response

        def close(self):
            pass

    adopted: list = []
    recorder = lp.PortalRecorder(TOKEN, on_create=lambda kind, ident: adopted.append((kind, ident)))
    session = requests.Session()
    session.mount("https://", Canned())
    session.headers["Authorization"] = f"Bearer {TOKEN}"
    original = requests.Session.request

    with recorder.installed():
        session.post("https://api.hubapi.com/crm/v3/objects/leads", json={"properties": {"hs_lead_name": "x"}})
        with pytest.raises(lp.PortalGuardError):
            session.post("https://api.mailgun.net/v3/x/messages", data={"to": "a@b.example"})

    assert requests.Session.request is original
    assert adopted == [("leads", "77")]
    assert recorder.log[0]["body"] == {"properties": {"hs_lead_name": "x"}}


# --- egress ---------------------------------------------------------------------------------


def test_egress_reaches_the_portal_and_loopback_and_nothing_else():
    def resolver(host, *args, **kwargs):
        del host, args, kwargs
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.16.0.1", 443))]

    guard = lp.EgressGuard(resolver=resolver)
    assert guard.name_allowed("api.hubapi.com") and guard.name_allowed("localhost")
    assert guard.name_allowed("127.0.0.1") and guard.name_allowed("10.0.0.5")
    assert not guard.name_allowed("api.mailgun.net") and not guard.name_allowed("api.openai.com")

    guard.install()
    try:
        assert not guard.address_allowed(("104.16.0.1", 443))
        socket.getaddrinfo("api.hubapi.com", 443)
        assert guard.address_allowed(("104.16.0.1", 443))
        assert guard.address_allowed(("127.0.0.1", 55432))
        assert not guard.address_allowed(("8.8.8.8", 443))
        with pytest.raises(lp.EgressBlocked):
            socket.getaddrinfo("api.mailgun.net", 443)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(lp.EgressBlocked):
                sock.connect(("8.8.8.8", 443))
        finally:
            sock.close()
    finally:
        guard.uninstall()
    assert "api.mailgun.net" in guard.blocked


# --- sweeper --------------------------------------------------------------------------------


def _seed_raw(pinned, kind, props):
    return str(pinned.state.create_object(kind, props)["id"])


def _link(door, from_type, from_id, to_type, to_id):
    door.raw("PUT", f"/crm/v4/objects/{from_type}/{from_id}/associations/default/{to_type}/{to_id}")


def test_the_sweeper_removes_stale_tagged_records_and_only_those(pinned):
    stale = lp.new_run_tag(NOW - dt.timedelta(days=2), rand="01d01d")
    fresh = lp.new_run_tag(NOW - dt.timedelta(minutes=10), rand="f4e54e")
    door = _door(pinned)
    stale_contact = _seed_raw(pinned, "contacts", {"email": f"a@x.{stale}.example"})
    stale_company = _seed_raw(pinned, "companies", {"domain": f"x.{stale}.example", "name": "X"})
    fresh_contact = _seed_raw(pinned, "contacts", {"email": f"b@x.{fresh}.example"})
    human = _seed_raw(pinned, "contacts", {"email": "human@fixture.example"})
    product_lead = _seed_raw(pinned, "leads", {"hs_lead_name": "made by the product", "hs_createdate": _iso(NOW)})
    human_note = _seed_raw(
        pinned,
        "notes",
        {"hs_note_body": "older than the run", "hs_createdate": _iso(NOW - dt.timedelta(days=20))},
    )
    _link(door, "contacts", stale_contact, "leads", product_lead)
    _link(door, "contacts", stale_contact, "notes", human_note)

    dry = sweep(door, now=NOW, ttl=dt.timedelta(hours=6))
    assert dry.deleted == [] and door.get("contacts", stale_contact) is not None

    report = sweep(door, now=NOW, ttl=dt.timedelta(hours=6), apply=True)

    deleted = {(r["type"], r["id"]) for r in report.deleted}
    assert deleted == {("contacts", stale_contact), ("companies", stale_company), ("leads", product_lead)}
    for kind, ident in (("contacts", fresh_contact), ("contacts", human), ("notes", human_note)):
        assert door.get(kind, ident) is not None, (kind, ident)
    assert report.failed == []


def test_the_post_run_leak_check_finds_this_runs_records_whatever_their_age(pinned):
    door = _door(pinned)
    leaked = door.seed("contacts", {"email": "owner@acme.example"})
    other_tag = lp.new_run_tag(NOW, rand="0be4e4")
    other = _seed_raw(pinned, "contacts", {"email": f"c@x.{other_tag}.example"})

    report = sweep(door, now=NOW, only_tag=TAG)

    assert [(r["type"], r["id"]) for r in report.found if r not in report.kept] == [("contacts", leaked)]
    assert any(r["id"] == other for r in report.kept)
    assert sweep(door, now=NOW, ttl=dt.timedelta(0), keep_tags=frozenset({TAG}), apply=True).deleted == [
        {"type": "contacts", "id": other, "tag": other_tag}
    ]
