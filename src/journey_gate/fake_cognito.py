"""Loopback stand-in for AWS Cognito ``cognito-idp`` custom auth and OIDC JWKS.

Speaks the ``application/x-amz-json-1.1`` wire protocol over ``127.0.0.1``:

* handles ``InitiateAuth(CUSTOM_AUTH)`` and ``RespondToAuthChallenge``;
* enforces ``SECRET_HASH`` for confidential app clients;
* delegates credential verification to the product's own loopback ``verify_url``
  with ``X-Service-Token`` so the fake never bypasses real password hashing;
* mints an ephemeral 2048-bit RSA keypair per run, signs RS256 ID tokens, and
  publishes the public JWK at ``/.well-known/jwks.json``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

from journey_gate.doors import require_loopback

TARGET_PREFIX = "AWSCognitoIdentityProviderService."
#: Botocore's per-service endpoint override env var for Cognito Identity Provider.
ENDPOINT_ENV = "AWS_ENDPOINT_URL_COGNITO_IDENTITY_PROVIDER"
KID = "journey-gate-fake-cognito"


@dataclass
class AppClient:
    """One tenant's confidential OIDC app client."""

    client_id: str
    client_secret: str
    org_id: str
    tenant: str


@dataclass
class FakeCognitoState:
    verify_url: str
    service_token: str
    clients: dict[str, AppClient] = field(default_factory=dict)
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)
    issuer: str = ""
    cause: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from jwt.algorithms import RSAAlgorithm

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
        jwk.update({"kid": KID, "alg": "RS256", "use": "sig"})
        self.jwks = {"keys": [jwk]}

    def register(self, *, org_id: str, tenant: str) -> AppClient:
        client = AppClient(
            client_id=f"journeys-{uuid.uuid4().hex[:12]}",
            client_secret=secrets.token_urlsafe(24),
            org_id=str(org_id),
            tenant=tenant,
        )
        with self.lock:
            self.clients[client.client_id] = client
        return client

    def forget(self, client_id: str) -> None:
        with self.lock:
            self.clients.pop(client_id, None)

    def _client(self, client_id: str) -> AppClient:
        client = self.clients.get(client_id)
        if client is None:
            raise CognitoError("ResourceNotFoundException", "app client not found")
        return client

    @staticmethod
    def secret_hash(username: str, client: AppClient) -> str:
        digest = hmac.new(client.client_secret.encode(), (username + client.client_id).encode(), hashlib.sha256)
        return base64.b64encode(digest.digest()).decode()

    def _check_secret_hash(self, username: str, presented: str, client: AppClient) -> None:
        if not hmac.compare_digest(presented or "", self.secret_hash(username, client)):
            raise CognitoError("NotAuthorizedException", "SECRET_HASH does not match")

    def initiate_auth(self, body: dict[str, Any]) -> dict[str, Any]:
        if body.get("AuthFlow") != "CUSTOM_AUTH":
            raise CognitoError("InvalidParameterException", "only CUSTOM_AUTH is modelled")
        client = self._client(str(body.get("ClientId") or ""))
        params = body.get("AuthParameters") or {}
        username = str(params.get("USERNAME") or "")
        self._check_secret_hash(username, str(params.get("SECRET_HASH") or ""), client)
        session = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[session] = {"username": username, "client_id": client.client_id}
        return {
            "ChallengeName": "CUSTOM_CHALLENGE",
            "Session": session,
            "ChallengeParameters": {"challengeType": "PASSWORD"},
        }

    def respond(self, body: dict[str, Any]) -> dict[str, Any]:
        client = self._client(str(body.get("ClientId") or ""))
        with self.lock:
            state = self.sessions.pop(str(body.get("Session") or ""), None)
        if state is None or state["client_id"] != client.client_id:
            raise CognitoError("NotAuthorizedException", "invalid session")
        answers = body.get("ChallengeResponses") or {}
        username = str(answers.get("USERNAME") or "")
        if username != state["username"]:
            raise CognitoError("NotAuthorizedException", "username changed between legs")
        self._check_secret_hash(username, str(answers.get("SECRET_HASH") or ""), client)
        verdict = self._verify(
            {
                "tenant": client.tenant,
                "email": username,
                "password": str(answers.get("ANSWER") or ""),
                "totp": "",
            }
        )
        if verdict.get("verified") is not True:
            raise CognitoError("NotAuthorizedException", "Incorrect username or password.")
        return {
            "ChallengeParameters": {},
            "AuthenticationResult": {
                "IdToken": self._id_token(username, client),
                "AccessToken": secrets.token_urlsafe(24),
                "ExpiresIn": 3600,
                "TokenType": "Bearer",
            },
        }

    def _verify(self, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            self.verify_url,
            data=json.dumps(payload).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "X-Service-Token": self.service_token},
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                verdict = json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as err:
            verdict = {"verified": False, "status": err.code}
        with self.lock:
            self.calls.append(
                {
                    "leg": "verify",
                    "email": payload["email"],
                    "tenant": payload["tenant"],
                    "verified": verdict.get("verified"),
                    "reason": verdict.get("reason"),
                }
            )
        return dict(verdict)

    def _id_token(self, username: str, client: AppClient) -> str:
        import jwt

        now = int(time.time())
        sub = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{client.org_id}/{username.lower()}"))
        claims = {
            "iss": self.issuer,
            "aud": client.client_id,
            "token_use": "id",
            "sub": sub,
            "email": username,
            "email_verified": True,
            "custom:org_id": client.org_id,
            "amr": ["pwd"],
            "auth_time": now,
            "iat": now,
            "exp": now + 3600,
        }
        return str(jwt.encode(claims, self.private_pem, algorithm="RS256", headers={"kid": KID}))


class CognitoError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _handler(state: FakeCognitoState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def _send(self, status: int, payload: Any, content_type: str = "application/x-amz-json-1.1") -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/.well-known/jwks.json":
                self._send(200, state.jwks, "application/json")
            else:
                self._send(404, {"message": "not found"}, "application/json")

        def do_POST(self) -> None:  # noqa: N802
            target = self.headers.get("X-Amz-Target", "")
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            operation = target[len(TARGET_PREFIX) :] if target.startswith(TARGET_PREFIX) else target
            with state.lock:
                state.calls.append({"leg": operation, "client_id": body.get("ClientId")})
            try:
                if operation == "InitiateAuth":
                    self._send(200, state.initiate_auth(body))
                elif operation == "RespondToAuthChallenge":
                    self._send(200, state.respond(body))
                else:
                    raise CognitoError("InvalidAction", f"{operation} is not modelled")
            except CognitoError as err:
                self._send(400, {"__type": err.code, "message": err.message})

    return Handler


def check_client_endpoint(client_factory: Callable[[], Any], expected: str) -> str | None:
    """Confirm a caller's ``cognito-idp`` client resolves to the loopback fake."""
    try:
        client = client_factory()
    except Exception as err:  # noqa: BLE001
        return f"the cognito-idp client could not be built: {err}"
    endpoint = str(getattr(getattr(client, "meta", None), "endpoint_url", "") or "").rstrip("/")
    if endpoint != expected.rstrip("/"):
        return f"the cognito-idp client resolves to {endpoint!r}, not the loopback fake (set {ENDPOINT_ENV})"
    return None


def start_in_thread(*, verify_url: str, service_token: str) -> tuple[ThreadingHTTPServer, FakeCognitoState]:
    """Start the fake on an ephemeral loopback port; ``state.issuer`` holds its base URL."""
    parts = urlsplit(verify_url)
    require_loopback(f"{parts.scheme}://{parts.netloc}")
    state = FakeCognitoState(verify_url=verify_url, service_token=service_token)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    server.daemon_threads = True
    state.issuer = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, name="fake-cognito", daemon=True).start()
    return server, state
