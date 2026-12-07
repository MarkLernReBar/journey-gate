"""Approved payload snapshots: exact outbound payloads reviewed in pull requests.

A field-mapping regression (a renamed property, a value written from the wrong column,
or an extra field leaking into a write) shows up immediately as a unified diff against
a committed YAML snapshot. Set ``JOURNEY_SNAPSHOT_UPDATE=1`` locally to write or update
a snapshot. Updates are refused whenever ``CI`` is set so a pipeline can never approve
its own output.

Values that change run to run are masked before comparison: synthetic record ids, ISO
timestamps, epoch-millisecond stamps, and UUIDs. Record ids and UUIDs are numbered in
order of first appearance within one payload (``<record-id-1>``, ``<record-id-2>``) so
swapped record references still produce a diff while fresh run ids stay green.
"""

from __future__ import annotations

import difflib
import os
import re
from pathlib import Path
from typing import Any

UPDATE_ENV = "JOURNEY_SNAPSHOT_UPDATE"

#: Run-to-run values masked in order (timestamp before bare number). A numbered mask
#: preserves identity within one payload call.
MASKS = (
    (re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"), "timestamp", False),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "uuid", True),
    (re.compile(r"\b70{2,}\d{6,}\b"), "record-id", True),
    (re.compile(r"\b1[5-9]\d{11}\b"), "epoch-ms", False),
)


class SnapshotMismatch(AssertionError):
    """The payload differs from its approved snapshot (an AssertionError: a product FAIL)."""


def normalise(value: Any, _seen: dict[str, dict[str, int]] | None = None) -> Any:
    """Mask run-to-run values deterministically in key-sorted traversal order."""
    seen: dict[str, dict[str, int]] = {} if _seen is None else _seen
    if isinstance(value, dict):
        return {str(k): normalise(v, seen) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [normalise(v, seen) for v in value]
    if isinstance(value, int) and not isinstance(value, bool):
        text = str(value)
        if any(pattern.fullmatch(text) for pattern, _, _ in MASKS):
            value = text
        else:
            return value
    if isinstance(value, str):
        for pattern, name, numbered in MASKS:
            if numbered:
                ids = seen.setdefault(name, {})

                def _replace(match: re.Match[str], ids: dict[str, int] = ids, name: str = name) -> str:
                    return f"<{name}-{ids.setdefault(match.group(0), len(ids) + 1)}>"

                value = pattern.sub(_replace, value)
            else:
                value = pattern.sub(f"<{name}>", value)
    return value


def _dump(value: Any) -> str:
    import yaml

    return yaml.safe_dump(value, sort_keys=True, allow_unicode=True, default_flow_style=False, width=100)


def assert_matches_snapshot(name: str, payload: Any, *, directory: Path) -> Any:
    """Compare ``payload`` (masked) with ``directory/<name>.yaml``; returns the masked payload."""
    import yaml

    if not re.fullmatch(r"[a-z0-9_.-]+", name):
        raise ValueError(f"snapshot name {name!r}: lowercase letters, digits, '_', '-', '.' only")
    path = Path(directory) / f"{name}.yaml"
    masked = normalise(payload)
    if os.environ.get(UPDATE_ENV) == "1":
        if os.environ.get("CI"):
            raise SnapshotMismatch(f"{UPDATE_ENV} is refused under CI: update snapshots locally and review the diff")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_dump(masked), encoding="utf-8")
        return masked
    if not path.exists():
        raise SnapshotMismatch(f"no approved snapshot {path}; create it with {UPDATE_ENV}=1 and review it")
    approved = yaml.safe_load(path.read_text(encoding="utf-8"))
    if approved != masked:
        diff = "\n".join(
            difflib.unified_diff(
                _dump(approved).splitlines(),
                _dump(masked).splitlines(),
                fromfile=f"{path.name} (approved)",
                tofile=f"{path.name} (this run)",
                lineterm="",
            )
        )
        raise SnapshotMismatch(f"payload differs from the approved snapshot {path}:\n{diff}")
    return masked
