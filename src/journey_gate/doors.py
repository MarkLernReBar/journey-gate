"""The typed doors a journey acts and reads through.

* ``ui_rest``  :class:`UiRestDoor`  REST API calls through an authenticated client.
* ``shell``    :class:`ShellDoor`   in-process service calls, optionally wrapped in a
  tenant context manager.
* ``hubspot``  :class:`HubSpotDoor` loopback fake CRM portal over HTTP with a portal
  identity guard, token-bucket rate limiter, and environment-only retry budget.
* ``mailgun``  :class:`MailgunDoor` HMAC-SHA256 signed webhook envelope builder and
  injector.

Every door that creates a record registers its undo callable in the run's
:class:`~journey_gate.ledger.Ledger`.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterator, Sequence
from urllib.parse import quote, urlencode, urlsplit

from journey_gate.ledger import Ledger
from journey_gate.live_portal import PortalGuardError, RunNamespace  # noqa: F401
from journey_gate.verdicts import EnvironmentNotReady

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})


def require_loopback(base_url: str) -> str:
    """Refuse any origin other than ``http://127.0.0.1:<port>`` or ``http://localhost:<port>``."""
    parts = urlsplit(base_url)
    if not (
        parts.scheme == "http"
        and parts.hostname in LOOPBACK_HOSTS
        and parts.port is not None
        and not parts.username
        and not parts.password
        and parts.path in ("", "/")
        and not parts.query
    ):
        raise PortalGuardError(f"refusing portal base {base_url!r}: journeys only talk to a loopback fake")
    return base_url.rstrip("/")


@contextlib.contextmanager
def redirect_hubspot(base_url: str, *, client_cls: Any, attr: str = "BASE_URL") -> Iterator[str]:
    """Point ``client_cls.<attr>`` at a loopback fake for one ``with`` block and restore it in ``finally``."""
    target = require_loopback(base_url)
    had_attr = hasattr(client_cls, attr)
    original = getattr(client_cls, attr, None)
    setattr(client_cls, attr, target)
    try:
        yield target
    finally:
        if had_attr:
            setattr(client_cls, attr, original)
        else:
            delattr(client_cls, attr)


class RateLimiter:
    """Token-bucket rate limiter shared by portal doors in the process.

    ``monotonic`` and ``pause`` are injectable so tests drive refill and backoff
    deterministically without sleeping.
    """

    def __init__(
        self,
        *,
        capacity: int = 100,
        per_second: float = 10.0,
        monotonic: Callable[[], float] = time.monotonic,
        pause: Callable[[float], None] = time.sleep,
    ):
        if capacity < 1 or per_second <= 0:
            raise ValueError("a rate limiter needs a positive capacity and refill rate")
        self.capacity = capacity
        self.per_second = per_second
        self.monotonic = monotonic
        self.pause = pause
        self.reset()

    def reset(self) -> None:
        self.tokens = float(self.capacity)
        self.stamp = self.monotonic()
        self.waited_s = 0.0
        self.calls = 0

    def acquire(self) -> None:
        now = self.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.per_second)
        self.stamp = now
        if self.tokens < 1:
            wait = (1 - self.tokens) / self.per_second
            self.pause(wait)
            self.waited_s += wait
            self.tokens, self.stamp = 1.0, self.monotonic()
        self.tokens -= 1
        self.calls += 1


#: Process-wide limiter shared by default across doors (reset per test in conftest).
SHARED_LIMITER = RateLimiter()

#: Environment HTTP answers retried and counted; product answers never retry.
RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
MAX_ENV_RETRIES = 3


class HubSpotDoor:
    """Loopback fake portal door over HTTP. Refuses any portal id other than ``portal_id``."""

    door = "hubspot"
    ns = RunNamespace()

    def __init__(
        self,
        base_url: str,
        portal_id: str,
        ledger: Ledger,
        *,
        timeout: float = 10.0,
        limiter: RateLimiter | None = None,
    ):
        self.base_url = require_loopback(base_url)
        self.portal_id = str(portal_id)
        self.ledger = ledger
        self.timeout = timeout
        self.limiter = limiter or SHARED_LIMITER
        self.env_retries = 0
        answered = self._call("GET", "/account-info/v3/details")
        seen = str(answered.get("portalId"))
        if seen != self.portal_id:
            raise PortalGuardError(
                f"portal guard: the HubSpot door is configured for portal {self.portal_id} "
                f"but {self.base_url} answers as portal {seen}"
            )

    def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        ok: tuple[int, ...] = (200, 201, 204, 207),
    ) -> Any:
        data = None if body is None else json.dumps(body).encode()
        status = 0
        raw = b""
        for attempt in range(MAX_ENV_RETRIES + 1):
            self.limiter.acquire()
            request = urllib.request.Request(self.base_url + path, data=data, method=method)
            request.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    status, raw = response.status, response.read()
            except urllib.error.HTTPError as err:
                status, raw = err.code, err.read()
            except (urllib.error.URLError, OSError) as err:
                raise EnvironmentNotReady(f"fake CRM portal at {self.base_url} is not answering ({err})") from err
            if status in RETRYABLE_STATUSES and status not in ok and attempt < MAX_ENV_RETRIES:
                self.env_retries += 1
                self.limiter.pause(0.05 * (2**attempt))
                continue
            break
        payload = json.loads(raw or b"{}")
        if status in RETRYABLE_STATUSES and status not in ok:
            raise EnvironmentNotReady(f"{method} {path} kept answering {status} after {MAX_ENV_RETRIES} retries")
        if status not in ok:
            raise PortalDoorError(method, path, status, payload)
        return payload

    def seed(
        self,
        object_type: str,
        properties: dict[str, Any],
        *,
        key: str = "",
        associations: list[dict[str, Any]] | None = None,
    ) -> str:
        body: dict[str, Any] = {"properties": properties}
        if key:
            body["key"] = key
        if associations:
            body["associations"] = associations
        created = self._call("POST", f"/__fake__/objects/{object_type}", body)["object"]
        object_id = str(created["id"])
        return str(
            self.ledger.created(
                self.door,
                object_type,
                object_id,
                undo=lambda: self._call("DELETE", f"/__fake__/objects/{object_type}/{object_id}", ok=(200, 404)),
            )
        )

    def set(self, object_type: str, ref: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self._call("PATCH", f"/__fake__/objects/{object_type}/{quote(str(ref))}", {"properties": properties})

    def associate(self, from_ref: str, to_ref: str, type_id: int | None = None) -> None:
        edge: dict[str, Any] = {"from": from_ref, "to": to_ref}
        if type_id is not None:
            edge["type"] = type_id
        self._call("POST", "/__fake__/associations", edge)

    def owners(self, owners: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(self._call("POST", "/__fake__/owners", owners)["owners"])

    def outage(self, spec: dict[str, Any] | None) -> None:
        self._call("DELETE" if spec is None else "POST", "/__fake__/outage", spec or None)

    def get(
        self,
        object_type: str,
        object_id: str,
        properties: Sequence[str] = (),
        with_history: Sequence[str] = (),
    ) -> dict[str, Any] | None:
        query: dict[str, str] = {}
        if properties:
            query["properties"] = ",".join(properties)
        if with_history:
            query["propertiesWithHistory"] = ",".join(with_history)
        suffix = f"?{urlencode(query)}" if query else ""
        try:
            return self._call("GET", f"/crm/v3/objects/{object_type}/{quote(str(object_id))}{suffix}")
        except PortalDoorError as err:
            if err.status == 404:
                return None
            raise

    def get_many(
        self,
        object_type: str,
        ids: Sequence[str],
        properties: Sequence[str] = (),
    ) -> dict[str, dict[str, Any]]:
        if not ids:
            return {}
        body = {"inputs": [{"id": str(i)} for i in ids], "properties": list(properties)}
        answer = self._call("POST", f"/crm/v3/objects/{object_type}/batch/read", body)
        return {str(r["id"]): r for r in answer.get("results") or []}

    def writes_to(self, object_type: str) -> list[dict[str, Any]]:
        prefixes = (f"/crm/v3/objects/{object_type}", f"/crm/v4/objects/{object_type}/")
        return [w for w in self.writes() if str(w.get("path", "")).startswith(prefixes)]

    def find(
        self,
        object_type: str,
        prop: str,
        value: str,
        properties: Sequence[str] = (),
    ) -> dict[str, Any] | None:
        body = {
            "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
            "properties": list(properties) or [prop],
            "limit": 10,
        }
        results = self._call("POST", f"/crm/v3/objects/{object_type}/search", body).get("results") or []
        return results[0] if results else None

    def count(self, object_type: str, prop: str, value: str) -> int:
        body = {
            "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
            "properties": [prop],
            "limit": 100,
        }
        return int(self._call("POST", f"/crm/v3/objects/{object_type}/search", body).get("total") or 0)

    def associated(self, from_type: str, from_id: str, to_type: str) -> list[str]:
        answer = self._call("GET", f"/crm/v4/objects/{from_type}/{from_id}/associations/{to_type}", ok=(200, 404))
        return [str(r.get("toObjectId")) for r in answer.get("results") or []]

    def writes(self) -> list[dict[str, Any]]:
        return list(self._call("GET", "/__fake__/writes")["writes"])

    def requests(self) -> list[dict[str, Any]]:
        return list(self._call("GET", "/__fake__/requests")["requests"])


class PortalDoorError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, payload: Any):
        self.status, self.payload = status, payload
        super().__init__(f"{method} {path} -> {status}: {json.dumps(payload)[:400]}")


class UiRestDoor:
    """REST API door over an injected client (or DRF ``APIClient`` when installed)."""

    door = "ui_rest"

    def __init__(self, user: Any, ledger: Ledger, *, host: str = "testserver", client: Any = None):
        self.ledger = ledger
        if client is not None:
            self.client = client
        else:
            from rest_framework.test import APIClient

            self.client = APIClient(HTTP_HOST=host)
            self.client.force_authenticate(user=user)

    def get(self, url: str, **params: Any) -> tuple[int, Any]:
        response = self.client.get(url, params)
        return response.status_code, _json(response)

    def post(self, url: str, body: dict[str, Any]) -> tuple[int, Any]:
        response = self.client.post(url, body, format="json")
        return response.status_code, _json(response)

    def put(self, url: str, body: dict[str, Any]) -> tuple[int, Any]:
        response = self.client.put(url, body, format="json")
        return response.status_code, _json(response)


def _json(response: Any) -> Any:
    try:
        return response.json()
    except (ValueError, TypeError):
        raw = getattr(response, "content", b"")
        return {"_raw": raw.decode(errors="replace")[:2000] if isinstance(raw, bytes) else str(raw)[:2000]}


class ShellDoor:
    """In-process service calls, optionally wrapped in a caller-supplied tenant scope."""

    door = "shell"

    def __init__(
        self,
        organization: Any,
        ledger: Ledger,
        *,
        tenant_scope: Callable[[Any], contextlib.AbstractContextManager[Any]] | None = None,
    ):
        self.organization = organization
        self.ledger = ledger
        self._tenant_scope = tenant_scope

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)

    def bound(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run ``fn`` inside the configured tenant context manager."""
        if self._tenant_scope is None:
            raise EnvironmentNotReady("ShellDoor.bound requires a tenant_scope context factory")
        with self._tenant_scope(self.organization):
            return fn(*args, **kwargs)


class MailgunDoor:
    """Build and deliver HMAC-SHA256 signed webhook envelopes into a local webhook endpoint."""

    door = "mailgun"

    def __init__(
        self,
        signing_key: str,
        client: Any,
        *,
        url: str | None = None,
        clock: Callable[[], float] = time.time,
    ):
        if not signing_key:
            raise EnvironmentNotReady("MAILGUN_WEBHOOK_SIGNING_KEY is not set for the journey run")
        self.signing_key = signing_key
        self.client = client
        self.url = url
        self.clock = clock

    def sign(self, timestamp: str, token: str) -> str:
        return hmac.new(self.signing_key.encode(), (timestamp + token).encode(), hashlib.sha256).hexdigest()

    def verify(self, timestamp: str, token: str, signature: str) -> bool:
        expected = self.sign(timestamp, token)
        return hmac.compare_digest(expected, signature or "")

    def envelope(self, event_data: dict[str, Any]) -> dict[str, Any]:
        timestamp, token = str(int(self.clock())), secrets.token_hex(25)
        return {
            "signature": {"timestamp": timestamp, "token": token, "signature": self.sign(timestamp, token)},
            "event-data": event_data,
        }

    def deliver(self, event_data: dict[str, Any]) -> tuple[int, Any]:
        if not self.url:
            raise EnvironmentNotReady("MailgunDoor.deliver requires an explicit webhook url")
        response = self.client.post(self.url, self.envelope(event_data), format="json")
        return response.status_code, _json(response)
