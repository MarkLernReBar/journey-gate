"""Deployed-target host guards, release pinning, and write barriers.

A deployed staging pack runs in two modes:

* ``JOURNEY_TARGET`` unset (``local``): against a loopback hermetic stack.
* ``JOURNEY_TARGET=staging``: against a deployed staging tenant whose hostname matches
  the configured staging host suffix (default ``stg.app.example``, configurable via
  ``STAGING_HOST_SUFFIX`` or explicit parameter).

Safety by construction:

* **Host guard.** Production hosts, arbitrary domains, non-HTTPS URLs, non-443 ports,
  userinfo credentials, paths, queries, and fragments are refused before any request.
* **Release pin.** ``STAGING_RELEASE`` pins the run to a 7 to 40 hex revision prefix
  returned by ``GET /api/version/`` so verdicts are attributable to one build.
* **Write guard.** :class:`WriteGuard` allows read methods freely, allow-listed auth
  and create paths, and ``PATCH`` / ``DELETE`` only on record ids owned by this run.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Pattern
from urllib.parse import urlsplit

from journey_gate.verdicts import EnvironmentNotReady

LOCAL = "local"
STAGING = "staging"
TARGETS = (LOCAL, STAGING)

#: Default synthetic staging domain suffix; override with STAGING_HOST_SUFFIX or argument.
DEFAULT_STAGING_HOST_SUFFIX = "stg.app.example"
STAGING_SUFFIX_ENV = "STAGING_HOST_SUFFIX"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
#: Prefix for records created by a deployed-target journey run.
RUN_PREFIX = "journeys-run"

_TENANT_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def staging_host_pattern(host_suffix: str = DEFAULT_STAGING_HOST_SUFFIX) -> Pattern[str]:
    """Compile a strict single-label subdomain matcher for ``https://<org>.<host_suffix>``."""
    suffix = host_suffix.strip().lower().lstrip(".")
    if not suffix or "." not in suffix:
        raise TargetGuardError(f"staging host suffix {host_suffix!r} must be a qualified domain suffix")
    return re.compile(rf"^{_TENANT_LABEL}\.{re.escape(suffix)}$")


class TargetGuardError(RuntimeError):
    """A deployed-target door was pointed somewhere it must never go."""


def current(environ: Mapping[str, str] = os.environ) -> str:
    target = (environ.get("JOURNEY_TARGET") or LOCAL).strip().lower()
    if target not in TARGETS:
        raise TargetGuardError(f"JOURNEY_TARGET={target!r} is not one of {TARGETS}")
    return target


def is_staging(environ: Mapping[str, str] = os.environ) -> bool:
    return current(environ) == STAGING


def require_target_url(
    base_url: str,
    *,
    allow_loopback: bool,
    host_suffix: str = DEFAULT_STAGING_HOST_SUFFIX,
) -> str:
    """Return ``base_url`` without trailing slash if it matches the staging host or loopback."""
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    clean = (
        not parts.username
        and not parts.password
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
    )
    host_rx = staging_host_pattern(host_suffix)
    if clean and parts.scheme == "https" and host_rx.match(host) and parts.port in (None, 443):
        return base_url.rstrip("/")
    if clean and allow_loopback and parts.scheme == "http" and host in LOOPBACK_HOSTS and parts.port:
        return base_url.rstrip("/")
    raise TargetGuardError(
        f"refusing target {base_url!r}: the staging pack runs only against "
        f"https://<org>.{host_suffix} (or loopback for its self-test)"
    )


@dataclass(frozen=True)
class Target:
    """One deployed staging organization and the member credentials the pack signs in with."""

    name: str  # "local" | "staging"
    base_url: str
    org: str
    email: str
    password: str = field(repr=False)
    #: Optional second member with standard user role for permission checks.
    user_email: str = ""
    user_password: str = field(default="", repr=False)

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).netloc

    def describe(self) -> dict[str, str]:
        """Report-safe metadata for the target (never includes passwords)."""
        described = {"target": self.name, "base_url": self.base_url, "org": self.org, "member": self.email}
        if self.user_email:
            described["user_member"] = self.user_email
        return described


def staging_from_env(
    environ: Mapping[str, str] = os.environ,
    *,
    host_suffix: str | None = None,
) -> Target:
    """Resolve a staging target from environment variables; raise EnvironmentNotReady if incomplete."""
    suffix = (host_suffix or environ.get(STAGING_SUFFIX_ENV) or DEFAULT_STAGING_HOST_SUFFIX).strip().lower()
    org = (environ.get("STAGING_ORG") or "").strip().lower()
    if not org:
        raise EnvironmentNotReady("STAGING_ORG is not set: name the staging organization subdomain (e.g. demo-tenant)")
    base = (environ.get("STAGING_BASE_URL") or f"https://{org}.{suffix}").strip()
    base = require_target_url(base, allow_loopback=False, host_suffix=suffix)
    hostname = urlsplit(base).hostname or ""
    if hostname.split(".")[0] != org:
        raise TargetGuardError(f"STAGING_BASE_URL {base} is not the host of STAGING_ORG={org}")
    missing = [name for name in ("STAGING_MEMBER_EMAIL", "STAGING_MEMBER_PASSWORD") if not environ.get(name)]
    if missing:
        raise EnvironmentNotReady(
            f"{' and '.join(missing)} not set: staging member credentials must be supplied via environment secrets"
        )
    return Target(
        STAGING,
        base,
        org,
        environ["STAGING_MEMBER_EMAIL"].strip(),
        environ["STAGING_MEMBER_PASSWORD"],
        user_email=(environ.get("STAGING_USER_EMAIL") or "").strip(),
        user_password=environ.get("STAGING_USER_PASSWORD") or "",
    )


def filter_deployed_items(config: object, items: list[object], *, environ: Mapping[str, str] = os.environ) -> None:
    """Deselect non-``deployed_target`` pytest items when running against staging."""
    if not is_staging(environ):
        return
    kept = []
    deselected = []
    for item in items:
        if getattr(item, "get_closest_marker")("deployed_target") is not None:
            kept.append(item)
        else:
            deselected.append(item)
    if deselected:
        getattr(config, "hook").pytest_deselected(items=deselected)
        items[:] = kept


# --- release pinning -----------------------------------------------------------------

RELEASE = re.compile(r"^[0-9a-f]{7,40}$")
VERSION_PATH = "/api/version/"


def release_pin(environ: Mapping[str, str] = os.environ) -> str | None:
    """Return ``STAGING_RELEASE`` as a lowercase revision prefix, or ``None`` when unpinned."""
    raw = (environ.get("STAGING_RELEASE") or "").strip().lower()
    if not raw:
        return None
    if not RELEASE.match(raw):
        raise TargetGuardError(f"STAGING_RELEASE={raw!r} is not a commit sha (7 to 40 hex characters)")
    return raw


def release_mismatch(
    status: int,
    identity: object,
    pin: str | None,
    *,
    service_label: str = "service",
) -> str | None:
    """Return why the served build disagrees with ``pin``, or ``None`` if matched or unpinned."""
    if pin is None:
        return None
    revision = str((identity or {}).get("revision") or "").lower() if isinstance(identity, dict) else ""
    if status != 200 or not isinstance(identity, dict) or not identity.get("identified") or not revision:
        return (
            f"the release is pinned to {pin} but GET {VERSION_PATH} answered {status} without a revision: "
            "the target does not say which build it serves"
        )
    if not revision.startswith(pin):
        return (
            f"staging serves {service_label} {revision[:12]}, not the pinned release {pin}: "
            "re-run once that release is deployed, or pin the one that is"
        )
    return None


# --- write guard ---------------------------------------------------------------------

#: Default non-GET auth calls permitted on a deployed target.
SIGN_IN_WRITES: tuple[tuple[str, Pattern[str]], ...] = (
    ("POST", re.compile(r"^/api/v1/auth/password/$")),
    ("POST", re.compile(r"^/api/v1/auth/logout/$")),
)

#: Default allow-listed create routes (every created id is tracked in the ledger).
CREATES: tuple[tuple[str, Pattern[str]], ...] = (
    ("POST", re.compile(r"^/api/v1/sequences/$")),
    ("POST", re.compile(r"^/api/v1/sequences/[^/]+/clone/$")),
)

#: Default per-record writes permitted only on record ids owned by this run.
OWN_RECORD_WRITES: tuple[tuple[str, str], ...] = (
    ("PATCH", "/api/v1/sequences/{id}/"),
    ("DELETE", "/api/v1/sequences/{id}/"),
)


@dataclass
class WriteGuard:
    """Decides every non-GET call on a deployed target and logs every refusal."""

    created: set[str] = field(default_factory=set)
    refused: list[str] = field(default_factory=list)
    sign_in_writes: tuple[tuple[str, Pattern[str]], ...] = SIGN_IN_WRITES
    creates: tuple[tuple[str, Pattern[str]], ...] = CREATES
    own_record_writes: tuple[tuple[str, str], ...] = OWN_RECORD_WRITES

    def own(self, record_id: str) -> None:
        self.created.add(str(record_id))

    def allows(self, method: str, path: str) -> bool:
        method = method.upper()
        if method in ("GET", "HEAD", "OPTIONS"):
            return True
        if any(m == method and rx.match(path) for m, rx in self.sign_in_writes):
            return True
        if any(m == method and rx.match(path) for m, rx in self.creates):
            return True
        if any(
            m == method and path == pattern.format(id=rid)
            for m, pattern in self.own_record_writes
            for rid in self.created
        ):
            return True
        self.refused.append(f"{method} {path}")
        return False
