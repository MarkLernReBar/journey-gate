"""Tests for fake_cognito (OIDC JWKS + CUSTOM_AUTH), browser network/write guards, and stack builders."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from journey_gate import browser as browser_mod
from journey_gate import fake_cognito, stack
from journey_gate.ledger import Ledger
from journey_gate.live_portal import PortalGuardError
from journey_gate.target import WriteGuard


def _start_verify_server(valid_password: str, expected_token: str) -> tuple[ThreadingHTTPServer, str]:
    class VerifyHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            del args

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            token_ok = self.headers.get("X-Service-Token") == expected_token
            ok = token_ok and body.get("password") == valid_password
            payload = json.dumps({"verified": ok, "reason": "ok" if ok else "bad_password"}).encode()
            self.send_response(200 if token_ok else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), VerifyHandler)
    server.daemon_threads = True
    url = f"http://127.0.0.1:{server.server_address[1]}/internal/auth/verify"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, url


def _cognito_post(issuer: str, action: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        issuer + "/",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": f"{fake_cognito.TARGET_PREFIX}{action}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_fake_cognito_custom_auth_mints_rs256_jwt_verifiable_via_jwks():
    jwt = pytest.importorskip("jwt")
    from jwt.algorithms import RSAAlgorithm

    verify_srv, verify_url = _start_verify_server("correct-horse", "svc-secret")
    cognito_srv, state = fake_cognito.start_in_thread(verify_url=verify_url, service_token="svc-secret")
    try:
        client = state.register(org_id="org-7", tenant="demo-tenant")
        secret_hash = state.secret_hash("alice@demo.example", client)

        status, init = _cognito_post(
            state.issuer,
            "InitiateAuth",
            {
                "AuthFlow": "CUSTOM_AUTH",
                "ClientId": client.client_id,
                "AuthParameters": {"USERNAME": "alice@demo.example", "SECRET_HASH": secret_hash},
            },
        )
        assert status == 200
        assert init["ChallengeName"] == "CUSTOM_CHALLENGE"

        status, auth = _cognito_post(
            state.issuer,
            "RespondToAuthChallenge",
            {
                "ClientId": client.client_id,
                "Session": init["Session"],
                "ChallengeResponses": {
                    "USERNAME": "alice@demo.example",
                    "SECRET_HASH": secret_hash,
                    "ANSWER": "correct-horse",
                },
            },
        )
        assert status == 200
        token = auth["AuthenticationResult"]["IdToken"]

        with urllib.request.urlopen(state.issuer + "/.well-known/jwks.json", timeout=5) as resp:
            jwks = json.loads(resp.read())
        public_key = RSAAlgorithm.from_jwk(json.dumps(jwks["keys"][0]))
        claims = jwt.decode(token, public_key, algorithms=["RS256"], audience=client.client_id, issuer=state.issuer)
        assert claims["email"] == "alice@demo.example"
        assert claims["custom:org_id"] == "org-7"
        assert claims["token_use"] == "id"
    finally:
        cognito_srv.shutdown()
        cognito_srv.server_close()
        verify_srv.shutdown()
        verify_srv.server_close()


def test_fake_cognito_rejects_bad_password_and_non_loopback_verify_url():
    pytest.importorskip("jwt")
    with pytest.raises(PortalGuardError):
        fake_cognito.start_in_thread(verify_url="https://prod.app.example/internal/verify", service_token="t")

    verify_srv, verify_url = _start_verify_server("correct-horse", "svc-secret")
    cognito_srv, state = fake_cognito.start_in_thread(verify_url=verify_url, service_token="svc-secret")
    try:
        client = state.register(org_id="org-7", tenant="demo-tenant")
        secret_hash = state.secret_hash("alice@demo.example", client)
        _, init = _cognito_post(
            state.issuer,
            "InitiateAuth",
            {
                "AuthFlow": "CUSTOM_AUTH",
                "ClientId": client.client_id,
                "AuthParameters": {"USERNAME": "alice@demo.example", "SECRET_HASH": secret_hash},
            },
        )
        status, err = _cognito_post(
            state.issuer,
            "RespondToAuthChallenge",
            {
                "ClientId": client.client_id,
                "Session": init["Session"],
                "ChallengeResponses": {
                    "USERNAME": "alice@demo.example",
                    "SECRET_HASH": secret_hash,
                    "ANSWER": "wrong-password",
                },
            },
        )
        assert status == 400
        assert err["__type"] == "NotAuthorizedException"
    finally:
        cognito_srv.shutdown()
        cognito_srv.server_close()
        verify_srv.shutdown()
        verify_srv.server_close()


def test_check_client_endpoint_validates_loopback_override():
    ok_factory = lambda: SimpleNamespace(meta=SimpleNamespace(endpoint_url="http://127.0.0.1:9999/"))  # noqa: E731
    bad_factory = lambda: SimpleNamespace(meta=SimpleNamespace(endpoint_url="https://cognito-idp.us-east-1.amazonaws.com"))  # noqa: E731
    assert fake_cognito.check_client_endpoint(ok_factory, "http://127.0.0.1:9999") is None
    cause = fake_cognito.check_client_endpoint(bad_factory, "http://127.0.0.1:9999")
    assert cause is not None and fake_cognito.ENDPOINT_ENV in cause


def test_browser_door_guard_blocks_foreign_hosts_and_unlisted_writes():
    routes: list = []

    class FakePage:
        url = "https://demo.stg.app.example/sequences"

        def on(self, event, cb):
            del event, cb

        def goto(self, path, wait_until="domcontentloaded"):
            del wait_until
            self.url = path

    class FakeContext:
        def __init__(self):
            self.closed = False

        def set_default_timeout(self, ms):
            del ms

        def set_default_navigation_timeout(self, ms):
            del ms

        def route(self, pattern, handler):
            del pattern
            routes.append(handler)

        def new_page(self):
            return FakePage()

        def close(self):
            self.closed = True

    fake_ctx = FakeContext()
    fake_browser = SimpleNamespace(new_context=lambda **kw: fake_ctx)
    book = Ledger("ui-run")
    guard = WriteGuard()
    door = browser_mod.BrowserDoor(
        fake_browser,
        "https://demo.stg.app.example",
        book,
        allowed_hosts=frozenset({"demo.stg.app.example"}),
        write_guard=guard,
    )

    def _run_route(method: str, url: str) -> str:
        outcome = []
        route = SimpleNamespace(
            request=SimpleNamespace(method=method, url=url),
            continue_=lambda: outcome.append("continued"),
            abort=lambda code: outcome.append(f"aborted:{code}"),
        )
        routes[0](route)
        return outcome[0]

    assert _run_route("GET", "https://demo.stg.app.example/api/v1/sequences/") == "continued"
    assert _run_route("GET", "https://analytics.evil.example/pixel.js") == "aborted:blockedbyclient"
    assert _run_route("DELETE", "https://demo.stg.app.example/api/v1/sequences/pre-existing/") == "aborted:blockedbyclient"
    assert _run_route("POST", "https://demo.stg.app.example/api/v1/sequences/") == "continued"

    ev = door.evidence()
    assert ev["blocked_non_loopback"] == ["https://analytics.evil.example/pixel.js"]
    assert ev["blocked_writes"] == ["DELETE /api/v1/sequences/pre-existing/"]

    book.teardown()
    assert fake_ctx.closed is True


def test_stack_builders_keep_secrets_out_of_repr_and_normalize_payloads():
    conn = stack.sandbox_connection_spec(portal_id="424242001", token="secret-pat-value")
    assert conn.private_app is True
    assert "secret-pat-value" not in repr(conn)

    rule = stack.exit_rule("contacts", "lifecyclestage", ["customer"], "existing_customer", value_type="string")
    assert rule["provider"] == "hubspot" and rule["value_type"] == "string"

    seed = stack.contact_seed("team+alice@acme.example", external_contact_id="101", tier="enterprise")
    assert seed["first_name"] == "alice"
    assert seed["external_contact_id"] == 101
    assert seed["properties"]["tier"] == "enterprise"
