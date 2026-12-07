"""The sweeper: delete run-tagged records left behind by a crashed live-portal run.

The ledger cleans up records when a journey fails, but cannot run if the process is
killed mid-run. Every live seed carries its run tag (:class:`journey_gate.live_portal.RunNamespace`)
in its email, domain, or name. The sweeper searches for tagged records older than ``ttl``
plus attached Leads, notes, and tasks created after the tag's start timestamp. Untagged
human fixtures are never touched.

Dry-run by default; pass ``apply=True`` to delete.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable

from journey_gate.live_portal import tag_started_at, tags_in

#: Identity fields that carry a run tag, per object type.
TAGGED_FIELDS: dict[str, tuple[str, ...]] = {
    "contacts": ("email",),
    "companies": ("domain", "name"),
    "leads": ("hs_lead_name",),
    "deals": ("dealname",),
}
#: Product-created objects attached to a tagged contact or company.
ATTACHED_TYPES = ("leads", "notes", "tasks")
CREATED_FIELDS = ("hs_createdate", "createdate")
LOOKBACK = dt.timedelta(days=30)
PAGE = 100


@dataclass
class SweepReport:
    found: list[dict[str, str]] = field(default_factory=list)
    deleted: list[dict[str, str]] = field(default_factory=list)
    kept: list[dict[str, str]] = field(default_factory=list)
    failed: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"found": self.found, "deleted": self.deleted, "kept": self.kept, "failed": self.failed}


def _iso(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse(stamp: Any) -> dt.datetime | None:
    text = str(stamp or "").strip()
    if not text:
        return None
    if text.isdigit():
        return dt.datetime.fromtimestamp(int(text) / 1000, dt.timezone.utc)
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _tagged(door: Any, object_type: str, since: dt.datetime) -> list[tuple[str, str]]:
    fields = TAGGED_FIELDS[object_type]
    created = "hs_createdate" if object_type == "leads" else "createdate"
    out: list[tuple[str, str]] = []
    after: str | None = None
    while True:
        body: dict[str, Any] = {
            "filterGroups": [{"filters": [{"propertyName": created, "operator": "GTE", "value": _iso(since)}]}],
            "properties": list(fields),
            "limit": PAGE,
            "sorts": [{"propertyName": created, "direction": "ASCENDING"}],
        }
        if after:
            body["after"] = after
        status, answer = door.raw("POST", f"/crm/v3/objects/{object_type}/search", body)
        if status != 200:
            raise RuntimeError(f"search {object_type} answered {status}")
        for row in answer.get("results") or []:
            props = row.get("properties") or {}
            tags = set().union(*(tags_in(props.get(f)) for f in fields))
            if len(tags) == 1:
                out.append((str(row["id"]), tags.pop()))
        after = ((answer.get("paging") or {}).get("next") or {}).get("after")
        if not after:
            return out


def _attached(door: Any, object_type: str, object_id: str, started: dt.datetime) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for kind in ATTACHED_TYPES:
        status, answer = door.raw("GET", f"/crm/v4/objects/{object_type}/{object_id}/associations/{kind}")
        if status != 200:
            continue
        ids = [str(r.get("toObjectId")) for r in answer.get("results") or [] if r.get("toObjectId")]
        if not ids:
            continue
        status, read = door.raw(
            "POST",
            f"/crm/v3/objects/{kind}/batch/read",
            {"inputs": [{"id": i} for i in ids], "properties": list(CREATED_FIELDS)},
        )
        if status != 200:
            continue
        for row in (read or {}).get("results") or []:
            props = row.get("properties") or {}
            created = next((c for c in (_parse(props.get(f)) for f in CREATED_FIELDS) if c), None)
            if created is not None and created >= started:
                found.append((kind, str(row["id"])))
    return found


def sweep(
    door: Any,
    *,
    now: dt.datetime,
    ttl: dt.timedelta = dt.timedelta(hours=6),
    only_tag: str = "",
    keep_tags: frozenset[str] = frozenset(),
    apply: bool = False,
    log: Callable[[str], None] = lambda _m: None,
) -> SweepReport:
    """Find (and with ``apply=True`` delete) run-tagged records."""
    report = SweepReport()
    since = now - LOOKBACK
    doomed: list[tuple[str, str, str]] = []
    for object_type in TAGGED_FIELDS:
        for object_id, tag in _tagged(door, object_type, since):
            row = {"type": object_type, "id": object_id, "tag": tag}
            report.found.append(row)
            if tag in keep_tags or (only_tag and tag != only_tag) or (not only_tag and now - tag_started_at(tag) < ttl):
                report.kept.append(row)
                continue
            if object_type in ("contacts", "companies"):
                for kind, attached_id in _attached(door, object_type, object_id, tag_started_at(tag)):
                    doomed.append((kind, attached_id, tag))
            doomed.append((object_type, object_id, tag))
    seen: set[tuple[str, str]] = set()
    for object_type, object_id, tag in doomed:
        if (object_type, object_id) in seen:
            continue
        seen.add((object_type, object_id))
        row = {"type": object_type, "id": object_id, "tag": tag}
        if not apply:
            log(f"would delete {object_type}/{object_id} ({tag})")
            continue
        status, _ = door.raw("DELETE", f"/crm/v3/objects/{object_type}/{object_id}")
        if status in (200, 204, 404):
            report.deleted.append(row)
            log(f"deleted {object_type}/{object_id} ({tag})")
        else:
            report.failed.append({**row, "status": str(status)})
            log(f"FAILED to delete {object_type}/{object_id} ({tag}): {status}")
    return report
