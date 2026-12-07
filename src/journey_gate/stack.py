"""Tenant-neutral payload and fixture builders for hermetic journey packs.

Keeps test setup structured and free of hardcoded tenant identifiers: a pack composes
its sandbox CRM connection specs, write-authority budgets, exit rules, and contact
seeds using these pure builders, then feeds them to its own application services.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: Deterministic base64 test fixture key for local encryption hooks (never use in production).
TEST_ENCRYPTION_KEY = "am91cm5leS1nYXRlLXRlc3Qta2V5LTAxMjM0NTY3ODk="


@dataclass(frozen=True)
class SandboxConnectionSpec:
    portal_id: str
    provider_key: str = "hubspot_crm"
    environment: str = "sandbox"
    mode: str = "live"
    access_token: str = field(default="journey-fake-token", repr=False)
    refresh_token: str = field(default="journey-fake-refresh", repr=False)
    private_app: bool = False


@dataclass(frozen=True)
class WriteAuthoritySpec:
    engine_key: str = "outbound_pipeline"
    policy_key: str = "write_safety"
    mode: str = "live"
    max_crm_writes_per_run: int = 500
    max_crm_writes_per_day: int = 500
    max_tasks_per_day: int = 500


def sandbox_connection_spec(
    *,
    portal_id: str,
    token: str = "",
    provider_key: str = "hubspot_crm",
) -> SandboxConnectionSpec:
    """Build a sandbox CRM connection specification without embedding secret tokens in repr."""
    if token:
        return SandboxConnectionSpec(
            portal_id=str(portal_id),
            provider_key=provider_key,
            access_token=token,
            refresh_token="",
            private_app=True,
        )
    return SandboxConnectionSpec(portal_id=str(portal_id), provider_key=provider_key)


def exit_rule(
    obj: str,
    prop: str,
    values: list[str],
    category: str,
    *,
    provider: str = "hubspot",
    mode: str = "current_state",
    operator: str = "in",
    value_type: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Construct a normalized CRM exit-rule payload."""
    row: dict[str, Any] = {
        "provider": provider,
        "object": obj,
        "property": prop,
        "operator": operator,
        "values": list(values),
        "category": category,
        "match_mode": mode,
        **extra,
    }
    if value_type:
        row["value_type"] = value_type
    return row


def contact_seed(
    email: str,
    *,
    external_contact_id: int | str | None = None,
    first_name: str | None = None,
    last_name: str = "Journey",
    **properties: Any,
) -> dict[str, Any]:
    """Build a normalized contact seed payload matching a synced CRM record."""
    local, _, _ = email.partition("@")
    resolved_first = first_name if first_name is not None else (local.split("+")[-1][:30] or "Owner")
    payload: dict[str, Any] = {
        "email": email,
        "first_name": resolved_first,
        "last_name": last_name,
        "properties": {"email_verified": True, "customer_status": "prospect", **properties},
    }
    if external_contact_id is not None:
        payload["external_contact_id"] = int(external_contact_id)
    return payload
