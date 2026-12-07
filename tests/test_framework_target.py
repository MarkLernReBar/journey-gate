"""Deployed-target guards: staging hosts only, allow-listed writes only, own records only."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from journey_gate import report
from journey_gate import target as targets
from journey_gate.ledger import Ledger
from journey_gate.remote import RemoteRestDoor
from journey_gate.target import (
    TargetGuardError,
    WriteGuard,
    filter_deployed_items,
    require_target_url,
    staging_from_env,
)
from journey_gate.verdicts import EnvironmentNotReady

SUFFIX = "stg.app.example"
STG = f"https://demo-tenant.{SUFFIX}"


# --- host guard ------------------------------------------------------------------------


@pytest.mark.parametrize("url", [STG, STG + "/", f"https://sandbox-a.{SUFFIX}"])
def test_a_staging_tenant_host_is_accepted(url):
    assert require_target_url(url, allow_loopback=False, host_suffix=SUFFIX) == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "https://demo-tenant.app.example",  # production
        "https://app.example",
        f"https://demo-tenant.{SUFFIX}.evil.example",
        f"https://evil.example/?h=demo-tenant.{SUFFIX}",
        f"http://demo-tenant.{SUFFIX}",  # not https
        f"https://demo-tenant.{SUFFIX}:8443",
        f"https://user:pw@demo-tenant.{SUFFIX}",
        STG + "/workspace",
        f"https://a.b.{SUFFIX}",
        "http://127.0.0.1:8000",  # loopback without allow_loopback
    ],
)
def test_production_and_other_hosts_are_refused(url):
    with pytest.raises(TargetGuardError):
        require_target_url(url, allow_loopback=False, host_suffix=SUFFIX)


def test_loopback_is_only_for_the_local_self_test():
    assert require_target_url("http://127.0.0.1:8123", allow_loopback=True) == "http://127.0.0.1:8123"
    with pytest.raises(TargetGuardError):
        require_target_url("http://127.0.0.1", allow_loopback=True)
    with pytest.raises(TargetGuardError):
        require_target_url("http://10.0.0.5:8123", allow_loopback=True)


def test_an_unknown_journey_target_is_refused(monkeypatch):
    monkeypatch.setenv("JOURNEY_TARGET", "prod")
    with pytest.raises(TargetGuardError):
        targets.current()
    monkeypatch.delenv("JOURNEY_TARGET")
    assert targets.current() == targets.LOCAL


# --- configuration ---------------------------------------------------------------------

FULL = {
    "STAGING_ORG": "demo-tenant",
    "STAGING_MEMBER_EMAIL": "member@example.test",
    "STAGING_MEMBER_PASSWORD": "not-a-real-password",
}


def test_staging_target_from_env_defaults_the_url_and_hides_the_password():
    target = staging_from_env(FULL, host_suffix=SUFFIX)
    assert (target.name, target.base_url, target.org, target.email) == (
        "staging",
        STG,
        "demo-tenant",
        "member@example.test",
    )
    assert "not-a-real-password" not in repr(target)
    assert "not-a-real-password" not in json.dumps(target.describe())


def test_the_role_user_member_is_optional_and_its_password_is_hidden():
    bare = staging_from_env(FULL, host_suffix=SUFFIX)
    assert (bare.user_email, bare.user_password) == ("", "")
    assert "user_member" not in bare.describe()
    target = staging_from_env(
        {
            **FULL,
            "STAGING_USER_EMAIL": " user@example.test ",
            "STAGING_USER_PASSWORD": "another-fake-password",
        },
        host_suffix=SUFFIX,
    )
    assert (target.user_email, target.user_password) == ("user@example.test", "another-fake-password")
    assert target.describe()["user_member"] == "user@example.test"
    assert "another-fake-password" not in repr(target)
    assert "another-fake-password" not in json.dumps(target.describe())


@pytest.mark.parametrize("missing", ["STAGING_ORG", "STAGING_MEMBER_EMAIL", "STAGING_MEMBER_PASSWORD"])
def test_missing_configuration_is_blocked_env_naming_the_variable(missing):
    env = {k: v for k, v in FULL.items() if k != missing}
    with pytest.raises(EnvironmentNotReady, match=missing):
        staging_from_env(env, host_suffix=SUFFIX)


@pytest.mark.parametrize("base", [f"https://other-tenant.{SUFFIX}", "https://demo-tenant.app.example"])
def test_a_base_url_that_is_not_the_orgs_staging_host_is_refused(base):
    with pytest.raises(TargetGuardError):
        staging_from_env({**FULL, "STAGING_BASE_URL": base}, host_suffix=SUFFIX)


# --- write guard -----------------------------------------------------------------------


def test_reads_sign_in_and_allow_listed_creates_pass():
    guard = WriteGuard()
    assert guard.allows("GET", "/api/v1/crm/anything/")
    assert guard.allows("POST", "/api/v1/auth/password/")
    assert guard.allows("POST", "/api/v1/auth/logout/")
    assert guard.allows("POST", "/api/v1/sequences/")
    assert guard.refused == []


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/v1/lanes/abc/pause/"),
        ("PATCH", "/api/v1/lanes/abc/"),
        ("POST", "/api/v1/integrations/crm/test/"),
        ("POST", "/api/v1/approvals/assignments/1/approve/"),
        ("DELETE", "/api/v1/sequences/pre-existing/"),
        ("PATCH", "/api/v1/sequences/pre-existing/"),
        ("POST", "/api/v1/sequences/pre-existing/enroll/"),
        ("POST", "/api/v1/sequences/a/b/clone/"),
        ("PATCH", "/api/v1/sequences/pre-existing/clone/"),
    ],
)
def test_every_other_write_is_refused_and_recorded(method, path):
    guard = WriteGuard()
    assert not guard.allows(method, path)
    assert guard.refused == [f"{method} {path}"]


def test_a_clone_is_a_create_and_writes_only_its_copy():
    guard = WriteGuard()
    assert guard.allows("POST", "/api/v1/sequences/7f1c/clone/")
    assert not guard.allows("PATCH", "/api/v1/sequences/7f1c/")


def test_patch_and_delete_reach_only_a_record_this_run_created():
    guard = WriteGuard()
    guard.own("s-1")
    assert guard.allows("PATCH", "/api/v1/sequences/s-1/")
    assert guard.allows("DELETE", "/api/v1/sequences/s-1/")
    assert not guard.allows("DELETE", "/api/v1/sequences/s-2/")
    assert not guard.allows("DELETE", "/api/v1/sequences/s-1/steps/")


# --- REST door -------------------------------------------------------------------------


class FakeTarget:
    def __init__(self):
        self.requests: list[tuple[str, str]] = []
        self.rows: dict[str, dict] = {}

    def __call__(self, request, timeout=None):
        del timeout
        method, url = request.get_method(), request.full_url
        self.requests.append((method, url))
        path = url.replace(STG, "", 1).split("?")[0]
        if method == "POST" and path == "/api/v1/sequences/":
            row = {"id": f"s-{len(self.rows) + 1}", **json.loads(request.data)}
            self.rows[row["id"]] = row
            return self._answer(201, row)
        record = path.rstrip("/").rsplit("/", 1)[-1]
        if method == "DELETE" and self.rows.pop(record, None):
            return self._answer(204, None)
        if method == "GET" and record in self.rows:
            return self._answer(200, self.rows[record])
        raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO(b'{"detail":"Not found."}'))

    @staticmethod
    def _answer(status, body):
        raw = b"" if body is None else json.dumps(body).encode()
        return SimpleNamespace(status=status, read=lambda: raw)


@pytest.fixture
def fake_target(monkeypatch):
    fake = FakeTarget()

    class _Ctx:
        def __init__(self, response):
            self.response = response

        def __enter__(self):
            return self.response

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _Ctx(fake(req, timeout)))
    return fake


def _door(**kw):
    return RemoteRestDoor(STG, Ledger("unit"), WriteGuard(), cookies={"sessionid": "s", "csrftoken": "c"}, **kw)


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/admin/"),
        ("GET", "https://evil.example/api/v1/x/"),
        ("POST", "/api/v1/lanes/abc/pause/"),
        ("DELETE", "/api/v1/sequences/pre-existing/"),
    ],
)
def test_the_rest_door_refuses_before_any_request(fake_target, method, path):
    door = _door()
    with pytest.raises(TargetGuardError):
        door._request(method, path)
    assert fake_target.requests == []


def test_a_create_is_ledgered_and_its_undo_deletes_then_confirms_gone(fake_target):
    door = _door()
    row = door.create("/api/v1/sequences/", {"name": "journeys-run x"}, kind="sequence", detail="/api/v1/sequences/{id}/")
    assert door.guard.created == {row["id"]}
    (entry,) = door.ledger.entries
    entry.undo()
    assert [m for m, _ in fake_target.requests] == ["POST", "DELETE", "GET"]
    assert fake_target.rows == {}
    assert door.calls[-1].endswith(" 404")


# --- collection filter -------------------------------------------------------------------


def _items(*marked):
    return [
        SimpleNamespace(name=name, get_closest_marker=lambda m, keep=keep: keep if m == "deployed_target" else None)
        for name, keep in marked
    ]


@pytest.mark.parametrize("target,kept", [("staging", ["stg"]), ("local", ["stg", "hermetic"])])
def test_staging_mode_collects_only_the_staging_pack(monkeypatch, target, kept):
    monkeypatch.setenv("JOURNEY_TARGET", target)
    deselected = []
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items)))
    items = _items(("stg", True), ("hermetic", None))
    filter_deployed_items(config, items)
    assert [i.name for i in items] == kept
    assert [i.name for i in deselected] == (["hermetic"] if target == "staging" else [])


# --- release pin -------------------------------------------------------------------------

SERVED = {"service": "app-backend", "identified": True, "revision": "91436e87d3f40863017f25fd4490f2f2f12f565e"}


def test_an_unpinned_run_never_blocks_on_the_release():
    assert targets.release_pin({}) is None
    assert targets.release_mismatch(404, {}, None) is None


@pytest.mark.parametrize("raw", ["91436e87", "91436E87D3F40863017F25FD4490F2F2F12F565E"])
def test_a_pin_is_a_lower_case_sha_prefix(raw):
    pin = targets.release_pin({"STAGING_RELEASE": f" {raw} "})
    assert pin == raw.strip().lower()
    assert targets.release_mismatch(200, SERVED, pin) is None


@pytest.mark.parametrize("raw", ["main", "v1.2.3", "9143", "91436e87; rm -rf /", "g1436e87"])
def test_a_pin_that_is_not_a_sha_is_refused(raw):
    with pytest.raises(TargetGuardError):
        targets.release_pin({"STAGING_RELEASE": raw})


@pytest.mark.parametrize(
    "status,identity,cause",
    [
        (200, {**SERVED, "revision": "0123456789abcdef"}, "staging serves app-backend 0123456789ab, not the pinned release 91436e87"),
        (200, {"identified": False, "revision": ""}, "does not say which build it serves"),
        (404, {"detail": "Not found."}, "answered 404"),
    ],
)
def test_a_pinned_run_names_the_build_it_found_instead(status, identity, cause):
    assert cause in targets.release_mismatch(status, identity, "91436e87", service_label="app-backend")


def test_the_summary_names_the_release_and_flags_a_change_mid_run():
    data = {
        "status": "green",
        "counts": {"PASS": 1},
        "rows": [],
        "target": {
            "base_url": STG,
            "org": "demo-tenant",
            "release_pinned": "91436e87",
            "release_served": SERVED,
            "frontend_bundle": ["/assets/index-abc.js"],
            "release_changed": True,
            "release_after": {"revision": "fedcba9876543210"},
        },
    }
    text = report.render_markdown_summary(data, service_label="app-backend")
    assert "app-backend `91436e87d3f4` (pinned: `91436e87`)" in text and "/assets/index-abc.js" in text
    assert "changed during the run" in text and "fedcba987654" in text


def test_a_record_the_page_created_is_adopted_into_the_guard_and_the_ledger(fake_target):
    door = _door()
    door.adopt("s-9", kind="sequence", detail="/api/v1/sequences/{id}/")
    assert door.guard.allows("PATCH", "/api/v1/sequences/s-9/")
    (entry,) = door.ledger.entries
    assert (entry.kind, entry.ident) == ("sequence", "s-9")
