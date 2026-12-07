"""Live-portal safety kit: run the same journey suite against a real SaaS sandbox safely.

Seven independent layers prevent a pull-request run from touching production or
leaving debris in a shared test portal:

1. **Portal pin.** ``pinned_portal_id`` (configured in code, never moved via env)
   must match ``GET /account-info/v3/details`` before any write can occur.
2. **Process-wide egress guard.** :class:`EgressGuard` permits only the portal host
   plus loopback and private addresses, refusing resolution of any other external host
   and blocking connects to any public IP not resolved from an allowed name.
3. **Session recorder and bearer guard.** :class:`PortalRecorder` wraps
   ``requests.Session.request`` to log every call, refuse foreign hosts and foreign
   bearer tokens, and adopt product-created object ids into the run ledger.
4. **Per-run DNS namespace.** :class:`RunNamespace` rewrites seeded emails, domains,
   and names under ``<label>.<run-tag>.<namespace_root>`` so concurrent runs never
   collide with human fixtures and crashed runs are discoverable by tag alone.
5. **Owned-record mutation barrier.** :class:`LiveHubSpotDoor` raises
   :class:`ForeignRecordError` on any attempt to modify or associate an object id
   that this run did not create.
6. **LIFO ledger teardown.** Every seeded and adopted record registers a delete undo
   in :class:`~journey_gate.ledger.Ledger` so cleanup runs newest-first even on failure.
7. **Stale sweeper and post-run leak check.** :mod:`journey_gate.sweep` removes tagged
   records older than a TTL and detects leaks from the active run tag.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import quote, urlencode, urlsplit

from journey_gate.ledger import Ledger
from journey_gate.verdicts import EnvironmentNotReady

#: Default synthetic sandbox portal id; override via LivePortalConfig or pinned_portal_id.
DEFAULT_PINNED_PORTAL_ID = "424242001"
PORTAL_HOST = "api.hubapi.com"
PORTAL_BASE = f"https://{PORTAL_HOST}"

TARGET_ENV = "JOURNEY_HUBSPOT_TARGET"
TOKEN_ENV = "JOURNEY_HUBSPOT_TOKEN"
PORTAL_ENV = "JOURNEY_HUBSPOT_PORTAL_ID"
NAMESPACE_ROOT_ENV = "JOURNEY_NAMESPACE_ROOT"
FAKE, TEST_PORTAL = "fake", "test_portal"

#: Default synthetic namespace root. For live HubSpot portals that reject RFC 2606 TLDs,
#: configure a real domain you control via ``JOURNEY_NAMESPACE_ROOT`` or ``namespace_root=``.
DEFAULT_NAMESPACE_ROOT = "journeys.sandbox.example"

#: Top-level domains HubSpot refuses with 400 INVALID_EMAIL (RFC 2606 / 6761 reserved).
RESERVED_TLDS = frozenset({"example", "test", "invalid", "localhost", "local", "internal", "lan", "home"})
_EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@(?P<domain>[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+)$")


def email_acceptable(email: str) -> bool:
    """Whether a live CRM accepts ``email``: valid DNS labels and non-reserved alphabetic TLD."""
    match = _EMAIL.match(str(email or ""))
    if not match:
        return False
    labels = match["domain"].lower().split(".")
    if any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in labels):
        return False
    tld = labels[-1]
    return tld.isalpha() and len(tld) >= 2 and tld not in RESERVED_TLDS


#: Environment HTTP answers retried and counted; product answers never retry.
RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
MAX_ENV_RETRIES = 3


class PortalGuardError(RuntimeError):
    """A portal door or call would reach something other than its configured target."""


class ForeignRecordError(PortalGuardError):
    """A door tried to change a portal record this run did not create."""


class FakeOnlyError(EnvironmentNotReady):
    """The journey step needs a control only the fake portal provides (owners, outages)."""


def target(environ: Mapping[str, str] = os.environ) -> str:
    """Return ``"test_portal"`` when running live, else ``"fake"``."""
    value = (environ.get(TARGET_ENV) or FAKE).strip().lower()
    if value not in (FAKE, TEST_PORTAL):
        raise PortalGuardError(f"{TARGET_ENV}={value!r}: expected {FAKE!r} or {TEST_PORTAL!r}")
    return value


def is_live(environ: Mapping[str, str] = os.environ) -> bool:
    return target(environ) == TEST_PORTAL


@dataclass(frozen=True)
class LivePortalConfig:
    token: str = field(repr=False)
    portal_id: str = DEFAULT_PINNED_PORTAL_ID
    portal_host: str = PORTAL_HOST
    namespace_root: str = DEFAULT_NAMESPACE_ROOT

    @property
    def portal_base(self) -> str:
        return f"https://{self.portal_host}"

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        pinned_portal_id: str = DEFAULT_PINNED_PORTAL_ID,
        portal_host: str = PORTAL_HOST,
        namespace_root: str | None = None,
    ) -> "LivePortalConfig":
        env = os.environ if environ is None else environ
        token = (env.get(TOKEN_ENV) or "").strip()
        if not token:
            raise EnvironmentNotReady(
                f"{TOKEN_ENV} is not set: the real-portal lane needs the test portal's private-app token "
                f"(set secret {TOKEN_ENV})"
            )
        configured = (env.get(PORTAL_ENV) or pinned_portal_id).strip()
        if configured != pinned_portal_id:
            raise PortalGuardError(
                f"{PORTAL_ENV}={configured} but this suite is pinned to portal {pinned_portal_id}; "
                "changing the pin requires a reviewed code change"
            )
        resolved_root = (namespace_root or env.get(NAMESPACE_ROOT_ENV) or DEFAULT_NAMESPACE_ROOT).strip().lower()
        return cls(
            token=token,
            portal_id=pinned_portal_id,
            portal_host=portal_host,
            namespace_root=resolved_root,
        )


# --- run namespace -------------------------------------------------------------------

_TAG = re.compile(r"^jr(?P<stamp>\d{12})-(?P<rand>[0-9a-f]{6})$")
_TAG_IN_TEXT = re.compile(r"jr\d{12}-[0-9a-f]{6}")


def new_run_tag(now: dt.datetime | None = None, rand: str | None = None) -> str:
    """``jr<YYYYMMDDhhmm UTC>-<6 hex>``: sortable, valid DNS label, unique per run."""
    moment = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    tag = f"jr{moment:%Y%m%d%H%M}-{rand or secrets.token_hex(3)}"
    if not _TAG.match(tag):
        raise ValueError(f"not a run tag: {tag!r}")
    return tag


def tag_started_at(tag: str) -> dt.datetime:
    match = _TAG.match(tag)
    if not match:
        raise ValueError(f"not a run tag: {tag!r}")
    return dt.datetime.strptime(match["stamp"], "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)


def tags_in(text: Any) -> set[str]:
    """Return every run tag present in ``text`` (email, domain, or record name)."""
    return set(_TAG_IN_TEXT.findall(str(text or "").lower()))


@dataclass(frozen=True)
class RunNamespace:
    """Maps a journey's fixture vocabulary into this run's slice of a shared portal.

    An empty ``tag`` acts as the identity namespace for the fake tier so journeys
    use identical fixture calls across both tiers.
    """

    tag: str = ""
    namespace_root: str = DEFAULT_NAMESPACE_ROOT

    def __post_init__(self) -> None:
        if self.tag and not _TAG.match(self.tag):
            raise ValueError(f"not a run tag: {self.tag!r}")

    @property
    def active(self) -> bool:
        return bool(self.tag)

    def domain(self, domain: str) -> str:
        """Rewrite ``acme.example`` into ``acme-example.<tag>.<namespace_root>``."""
        domain = str(domain).strip()
        if not self.tag or not domain or self.tag in domain.lower():
            return domain
        label = re.sub(r"[^a-z0-9-]+", "-", domain.lower()).strip("-")[:63].strip("-") or "x"
        return f"{label}.{self.tag}.{self.namespace_root}"

    def email(self, email: str) -> str:
        local, at, domain = str(email).partition("@")
        if not at:
            return email
        return f"{local}@{self.domain(domain)}"

    def name(self, name: str) -> str:
        if not self.tag or self.tag in str(name).lower():
            return name
        return f"{name} [{self.tag}]"

    def owns(self, text: Any) -> bool:
        return bool(self.tag) and self.tag in str(text or "").lower()

    def properties(self, object_type: str, properties: dict[str, Any]) -> dict[str, Any]:
        """Namespace identity fields of one record's properties."""
        out = dict(properties)
        if not self.tag:
            return out
        if out.get("email"):
            out["email"] = self.email(out["email"])
        if out.get("domain"):
            out["domain"] = self.domain(out["domain"])
        if object_type == "leads" and out.get("hs_lead_name"):
            out["hs_lead_name"] = self.name(out["hs_lead_name"])
        if object_type in ("companies", "deals") and out.get("name" if object_type == "companies" else "dealname"):
            key = "name" if object_type == "companies" else "dealname"
            out[key] = self.name(out[key])
        return out


# --- egress guard --------------------------------------------------------------------


class EgressBlocked(PortalGuardError):
    pass


def _local_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified


class EgressGuard:
    """Process-wide guard: only ``allowed_hosts`` and local addresses are reachable."""

    LOCAL_NAMES = frozenset({"localhost", "postgres", "redis", "db", "host.docker.internal"})

    def __init__(self, allowed_hosts: tuple[str, ...] = (PORTAL_HOST,), *, resolver: Callable[..., Any] | None = None):
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self._resolver = resolver
        self._resolved: set[str] = set()
        self._lock = threading.Lock()
        self._originals: dict[str, Any] = {}
        self.blocked: list[str] = []

    def name_allowed(self, host: Any) -> bool:
        if not isinstance(host, str):
            return True
        name = host.strip().lower().rstrip(".")
        return not name or name in self.allowed_hosts or name in self.LOCAL_NAMES or _local_ip(name)

    def address_allowed(self, address: Any) -> bool:
        if isinstance(address, (str, bytes)) or not isinstance(address, tuple) or not address:
            return True
        host = address[0]
        if not isinstance(host, str) or not host:
            return True
        name = host.lower()
        if name in self.LOCAL_NAMES or _local_ip(name):
            return True
        with self._lock:
            return name in self._resolved

    def install(self) -> "EgressGuard":
        if self._originals:
            return self
        real_getaddrinfo = self._resolver or socket.getaddrinfo
        self._originals = {
            "getaddrinfo": socket.getaddrinfo,
            "connect": socket.socket.connect,
            "connect_ex": socket.socket.connect_ex,
        }
        guard = self
        allowed_desc = ", ".join(sorted(self.allowed_hosts))

        def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
            if not guard.name_allowed(host):
                guard.blocked.append(str(host))
                raise EgressBlocked(f"the real-portal lane reaches only {allowed_desc}; refused to resolve {host!r}")
            answers = real_getaddrinfo(host, *args, **kwargs)
            name = str(host).lower() if isinstance(host, str) else ""
            if name in guard.allowed_hosts:
                with guard._lock:
                    guard._resolved.update(str(a[4][0]).lower() for a in answers)
            return answers

        def connect(sock: socket.socket, address: Any) -> Any:
            if not guard.address_allowed(address):
                guard.blocked.append(repr(address))
                raise EgressBlocked(f"the real-portal lane reaches only {allowed_desc}; refused to connect to {address!r}")
            return guard._originals["connect"](sock, address)

        def connect_ex(sock: socket.socket, address: Any) -> Any:
            if not guard.address_allowed(address):
                guard.blocked.append(repr(address))
                raise EgressBlocked(f"the real-portal lane reaches only {allowed_desc}; refused to connect to {address!r}")
            return guard._originals["connect_ex"](sock, address)

        socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
        socket.socket.connect = connect  # type: ignore[method-assign,assignment]
        socket.socket.connect_ex = connect_ex  # type: ignore[method-assign,assignment]
        return self

    def uninstall(self) -> None:
        if not self._originals:
            return
        socket.getaddrinfo = self._originals["getaddrinfo"]  # type: ignore[assignment]
        socket.socket.connect = self._originals["connect"]  # type: ignore[method-assign]
        socket.socket.connect_ex = self._originals["connect_ex"]  # type: ignore[method-assign]
        self._originals = {}


# --- portal transport ----------------------------------------------------------------

#: (method, url, headers, body) -> (status, raw body)
Opener = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


def urllib_opener(timeout: float = 20.0, *, portal_host: str = PORTAL_HOST) -> Opener:
    def open_(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()
        except (urllib.error.URLError, OSError) as err:
            raise EnvironmentNotReady(f"CRM portal at {portal_host} is not answering ({type(err).__name__})") from err

    return open_


def require_portal_url(url: str, *, portal_host: str = PORTAL_HOST) -> str:
    parts = urlsplit(url)
    expected_host = portal_host.lower()
    if (
        parts.scheme != "https"
        or (parts.hostname or "").lower() != expected_host
        or parts.port not in (None, 443)
        or parts.username
        or parts.password
    ):
        raise PortalGuardError(
            f"refusing {parts.scheme}://{parts.hostname}: the real-portal lane talks only to https://{expected_host}"
        )
    return url


def check_portal(
    token: str,
    *,
    pinned_portal_id: str = DEFAULT_PINNED_PORTAL_ID,
    portal_host: str = PORTAL_HOST,
    opener: Opener | None = None,
    limiter: Any = None,
) -> dict[str, Any]:
    """Read the token's portal and refuse anything other than ``pinned_portal_id``."""
    open_ = opener or urllib_opener(portal_host=portal_host)
    if limiter is not None:
        limiter.acquire()
    base = f"https://{portal_host}"
    status, raw = open_(
        "GET",
        require_portal_url(f"{base}/account-info/v3/details", portal_host=portal_host),
        {"Authorization": f"Bearer {token}", "Accept": "application/json"},
        None,
    )
    if status == 401:
        raise EnvironmentNotReady(f"the test portal refused the token (401): rotate {TOKEN_ENV}")
    if status != 200:
        raise EnvironmentNotReady(f"account-info answered {status}; cannot confirm the portal")
    details = json.loads(raw or b"{}")
    seen = str(details.get("portalId") or "")
    if seen != pinned_portal_id:
        raise PortalGuardError(
            f"portal guard: the token belongs to portal {seen or '?'}, not the pinned test portal "
            f"{pinned_portal_id}; nothing was written"
        )
    return dict(details)


# --- session recorder ----------------------------------------------------------------

_OBJECT_CREATE = re.compile(r"^/crm/v3/objects/(?P<type>[^/]+)$")
_OBJECT_BATCH_CREATE = re.compile(r"^/crm/v3/objects/(?P<type>[^/]+)/batch/(?:create|upsert)$")


class PortalRecorder:
    """Wraps ``requests.Session.request`` to record calls, enforce host/bearer, and adopt creates."""

    def __init__(
        self,
        token: str,
        *,
        portal_host: str = PORTAL_HOST,
        on_create: Callable[[str, str], None] | None = None,
    ):
        self._token = token
        self.portal_host = portal_host.lower()
        self.on_create = on_create
        self.log: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def check(self, method: str, url: str, headers: dict[str, str] | None) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if host in EgressGuard.LOCAL_NAMES or _local_ip(host):
            return
        require_portal_url(url, portal_host=self.portal_host)
        auth = ""
        for key, value in (headers or {}).items():
            if key.lower() == "authorization":
                auth = str(value)
        if auth and auth != f"Bearer {self._token}":
            raise PortalGuardError(f"{method} {parts.path}: refused a bearer that is not the test portal's token")

    def record(self, method: str, url: str, body: Any, status: int, payload: Any) -> None:
        parts = urlsplit(url)
        if (parts.hostname or "").lower() != self.portal_host:
            return
        path = parts.path
        with self._lock:
            self.log.append(
                {
                    "method": method.upper(),
                    "path": path,
                    "query": parts.query,
                    "body": body,
                    "status": status,
                }
            )
        if self.on_create is None or method.upper() != "POST" or status not in (200, 201):
            return
        created: list[tuple[str, str]] = []
        if (m := _OBJECT_CREATE.match(path)) and isinstance(payload, dict) and payload.get("id"):
            created.append((m["type"], str(payload["id"])))
        elif (m := _OBJECT_BATCH_CREATE.match(path)) and isinstance(payload, dict):
            created += [(m["type"], str(r["id"])) for r in payload.get("results") or [] if r.get("id")]
        for object_type, object_id in created:
            self.on_create(object_type, object_id)

    @contextlib.contextmanager
    def installed(self) -> Iterator["PortalRecorder"]:
        import requests

        original = requests.Session.request
        recorder = self

        def request(session: Any, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
            merged = dict(session.headers or {})
            merged.update(kwargs.get("headers") or {})
            recorder.check(str(method), str(url), merged)
            response = original(session, method, url, *args, **kwargs)
            body = kwargs.get("json")
            if body is None and isinstance(kwargs.get("data"), (str, bytes)):
                with contextlib.suppress(ValueError, TypeError):
                    body = json.loads(kwargs["data"])
            try:
                payload = response.json()
            except ValueError:
                payload = None
            recorder.record(str(method), str(url), body, int(response.status_code), payload)
            return response

        requests.Session.request = request  # type: ignore[method-assign,assignment]
        try:
            yield self
        finally:
            requests.Session.request = original  # type: ignore[method-assign,assignment]


# --- live portal door ----------------------------------------------------------------


class LiveHubSpotDoor:
    """The pinned test portal, seeded and read over its real API with ownership guards."""

    door = "hubspot"

    def __init__(
        self,
        config: LivePortalConfig,
        ledger: Ledger,
        namespace: RunNamespace,
        *,
        recorder: PortalRecorder | None = None,
        opener: Opener | None = None,
        limiter: Any = None,
        check: bool = True,
        require_acceptable_email: bool = False,
    ):
        from journey_gate.doors import SHARED_LIMITER

        if not namespace.active:
            raise PortalGuardError("a live door needs a run namespace: the portal is shared")
        self._token = config.token
        self.portal_id = config.portal_id
        self.portal_host = config.portal_host
        self.base_url = config.portal_base
        self.ledger = ledger
        self.ns = namespace
        self.recorder = recorder
        self.opener = opener or urllib_opener(portal_host=self.portal_host)
        self.limiter = limiter or SHARED_LIMITER
        self.require_acceptable_email = require_acceptable_email
        self.timeout = 20.0
        self.env_retries = 0
        self._owned: set[tuple[str, str]] = set()
        self._keys: dict[str, tuple[str, str]] = {}
        if check:
            check_portal(
                self._token,
                pinned_portal_id=self.portal_id,
                portal_host=self.portal_host,
                opener=self.opener,
                limiter=self.limiter,
            )

    def raw(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        """One portal call returning the portal's own status code."""
        url = require_portal_url(self.base_url + path, portal_host=self.portal_host)
        data = None if body is None else json.dumps(body).encode()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        status = 0
        raw = b""
        for attempt in range(MAX_ENV_RETRIES + 1):
            self.limiter.acquire()
            status, raw = self.opener(method, url, headers, data)
            if status in RETRYABLE_STATUSES and attempt < MAX_ENV_RETRIES:
                self.env_retries += 1
                self.limiter.pause(min(10.0, 1.0 * (2**attempt)))
                continue
            break
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {"_raw": (raw or b"")[:400].decode(errors="replace")}
        if status in RETRYABLE_STATUSES:
            raise EnvironmentNotReady(f"{method} {path} kept answering {status} after {MAX_ENV_RETRIES} retries")
        if method.upper() == "POST" and status in (200, 201):
            self._adopt_created(path, payload)
        return status, payload

    def _call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        ok: tuple[int, ...] = (200, 201, 204, 207),
    ) -> Any:
        from journey_gate.doors import PortalDoorError

        status, payload = self.raw(method, path, body)
        if status not in ok:
            raise PortalDoorError(method, path, status, payload)
        return payload

    def _adopt_created(self, path: str, payload: Any) -> None:
        if (m := _OBJECT_CREATE.match(path)) and isinstance(payload, dict) and payload.get("id"):
            self.adopt(m["type"], str(payload["id"]), creator="stack")
        elif (m := _OBJECT_BATCH_CREATE.match(path)) and isinstance(payload, dict):
            for row in payload.get("results") or []:
                if row.get("id"):
                    self.adopt(m["type"], str(row["id"]), creator="stack")

    def adopt(self, object_type: str, object_id: str, *, creator: str = "product") -> str:
        """Own a record created during this run and schedule its deletion (idempotent)."""
        key = (object_type, str(object_id))
        if key in self._owned:
            return str(object_id)
        self._owned.add(key)
        return str(
            self.ledger.created(
                self.door,
                f"{object_type}({creator})",
                str(object_id),
                undo=lambda: self._call(
                    "DELETE", f"/crm/v3/objects/{object_type}/{quote(str(object_id))}", ok=(200, 204, 404)
                ),
            )
        )

    def owns(self, object_type: str, object_id: str) -> bool:
        return (object_type, str(object_id)) in self._owned

    def _require_owned(self, object_type: str, object_id: str) -> None:
        if not self.owns(object_type, object_id):
            raise ForeignRecordError(
                f"{object_type}/{object_id} was not created by this run; the real-portal lane changes only its own records"
            )

    def _resolve(self, ref: str, default_type: str | None = None) -> tuple[str, str]:
        ref = str(ref)
        if ref in self._keys:
            return self._keys[ref]
        object_type, colon, object_id = ref.partition(":")
        if colon:
            return object_type, object_id
        if default_type:
            return default_type, ref
        raise PortalGuardError(f"unknown record reference {ref!r}: seed it with key= first")

    def seed(
        self,
        object_type: str,
        properties: dict[str, Any],
        *,
        key: str = "",
        associations: list[dict[str, Any]] | None = None,
    ) -> str:
        body: dict[str, Any] = {"properties": self.ns.properties(object_type, properties)}
        email = body["properties"].get("email")
        if email and self.require_acceptable_email and not email_acceptable(email):
            raise ValueError(f"the namespace produced an address the CRM refuses: {email!r}")
        if associations:
            owned_ids = {object_id for _, object_id in self._owned}
            for association in associations:
                to_id = str((association.get("to") or {}).get("id") or "")
                if to_id not in owned_ids:
                    raise ForeignRecordError(f"a seed may associate only records this run created, not {to_id or '?'}")
            body["associations"] = associations
        created = self._call("POST", f"/crm/v3/objects/{object_type}", body, ok=(200, 201))
        object_id = str(created["id"])
        if key:
            self._keys[key] = (object_type, object_id)
        return object_id

    def set(self, object_type: str, ref: str, properties: dict[str, Any]) -> dict[str, Any]:
        kind, object_id = self._resolve(ref, object_type)
        self._require_owned(kind, object_id)
        return self._call(
            "PATCH",
            f"/crm/v3/objects/{kind}/{quote(object_id)}",
            {"properties": self.ns.properties(kind, properties)},
        )

    def associate(self, from_ref: str, to_ref: str, type_id: int | None = None) -> None:
        from_type, from_id = self._resolve(from_ref)
        to_type, to_id = self._resolve(to_ref)
        self._require_owned(from_type, from_id)
        self._require_owned(to_type, to_id)
        base = f"/crm/v4/objects/{from_type}/{quote(from_id)}/associations"
        if type_id is None:
            self._call("PUT", f"{base}/default/{to_type}/{quote(to_id)}")
        else:
            self._call(
                "PUT",
                f"{base}/{to_type}/{quote(to_id)}",
                [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": int(type_id)}],
            )

    def owners(self, owners: list[dict[str, Any]]) -> list[dict[str, Any]]:
        del owners
        raise FakeOnlyError("owners are users of the real portal; a journey cannot create them")

    def outage(self, spec: dict[str, Any] | None) -> None:
        del spec
        raise FakeOnlyError("a real portal cannot be told to fail; outage journeys run against the fake only")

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
        status, payload = self.raw("GET", f"/crm/v3/objects/{object_type}/{quote(str(object_id))}{suffix}")
        if status == 404:
            return None
        if status != 200:
            from journey_gate.doors import PortalDoorError

            raise PortalDoorError("GET", object_type, status, payload)
        return payload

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

    def _search(self, object_type: str, prop: str, value: str, properties: list[str], limit: int) -> dict[str, Any]:
        body = {
            "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
            "properties": list(properties) or [prop],
            "limit": limit,
        }
        return self._call("POST", f"/crm/v3/objects/{object_type}/search", body)

    def find(
        self,
        object_type: str,
        prop: str,
        value: str,
        properties: Sequence[str] = (),
    ) -> dict[str, Any] | None:
        if prop == "email":
            value = self.ns.email(value)
        elif prop == "domain":
            value = self.ns.domain(value)
        results = self._search(object_type, prop, value, list(properties), 10).get("results") or []
        return results[0] if results else None

    def count(self, object_type: str, prop: str, value: str) -> int:
        return int(self._search(object_type, prop, value, [prop], 100).get("total") or 0)

    def associated(self, from_type: str, from_id: str, to_type: str) -> list[str]:
        status, answer = self.raw("GET", f"/crm/v4/objects/{from_type}/{from_id}/associations/{to_type}")
        if status == 404:
            return []
        return [str(r.get("toObjectId")) for r in (answer or {}).get("results") or []]

    def requests(self) -> list[dict[str, Any]]:
        if self.recorder is None:
            raise EnvironmentNotReady("no recorder on the product's HTTP session")
        return list(self.recorder.log)

    def writes(self) -> list[dict[str, Any]]:
        reads = ("/search", "/batch/read")
        return [
            r
            for r in self.requests()
            if r["method"] in ("POST", "PATCH", "PUT", "DELETE") and not str(r["path"]).endswith(reads)
        ]

    def writes_to(self, object_type: str) -> list[dict[str, Any]]:
        prefixes = (f"/crm/v3/objects/{object_type}", f"/crm/v4/objects/{object_type}/")
        return [w for w in self.writes() if str(w.get("path", "")).startswith(prefixes)]


def lead_stage_ids(door: Any) -> dict[str, str]:
    """Return ``{label (lower case): stage id}`` across the portal's Lead pipelines."""
    status, answer = door.raw("GET", "/crm/v3/pipelines/leads")
    if status != 200:
        raise EnvironmentNotReady(f"lead pipelines answered {status}")
    stages: dict[str, str] = {}
    for pipeline in answer.get("results") or []:
        for stage in pipeline.get("stages") or []:
            stages.setdefault(str(stage.get("label", "")).strip().lower(), str(stage.get("id")))
    return stages


def utcnow() -> dt.datetime:
    return dt.datetime.fromtimestamp(time.time(), dt.timezone.utc)
