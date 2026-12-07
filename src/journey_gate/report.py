"""Turn pytest phase reports into verdict rows, write JSON, and render Markdown summaries.

JUnit is pytest's own ``--junitxml``; the plugin attaches each row's verdict, step, and
door as JUnit properties so the XML carries the same verdict as the JSON.

Classification rules (centralized here so they are unit-testable without running pytest):

* an :class:`~journey_gate.verdicts.EnvironmentNotReady` anywhere, or a skip whose
  reason starts with ``BLOCKED-ENV:`` -> ``BLOCKED-ENV`` with the cause as ``observed``;
* a setup-phase failure whose exception is an environment error
  (:func:`is_environment_error`: a database ``OperationalError``/``InterfaceError`` from
  Django or psycopg, or a builtin ``ConnectionError``) -> ``BLOCKED-ENV``;
* an expected failure of a ``known_gap`` journey (strict xfail on AssertionError)
  -> ``KNOWN-GAP``; an unexpected pass fails strictly -> ``FAIL``;
* a pass -> ``PASS``; any other failure in setup or call -> ``FAIL``.

Teardown failures (such as :class:`~journey_gate.ledger.TeardownError`) never overwrite
the test's earned verdict, but are recorded in ``evidence["teardown_error"]`` so the run
status becomes ``teardown_leak``. Precedence: ``product_fail`` > ``teardown_leak`` >
``environment_not_ready`` > ``green``.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from journey_gate.verdicts import LEVELS, Row, Verdict

BLOCKED_PREFIX = "BLOCKED-ENV:"
GAP_PREFIX = "KNOWN-GAP:"
TEARDOWN_KEY = "teardown_error"
OTHER_FAMILY = "Other journeys"

#: (top-level module, class name) pairs of database errors indicating unreachable infra.
_DB_ENVIRONMENT_ERRORS = frozenset(
    (module, name)
    for module in ("django", "psycopg", "psycopg2")
    for name in ("OperationalError", "InterfaceError")
)


def is_environment_error(exc: BaseException) -> bool:
    """Whether ``exc`` indicates missing infrastructure rather than a product defect."""
    if isinstance(exc, ConnectionError):
        return True
    for cls in type(exc).__mro__:
        if cls.__name__ == "EnvironmentNotReady":
            return True
        if (cls.__module__.split(".")[0], cls.__name__) in _DB_ENVIRONMENT_ERRORS:
            return True
    return False


@dataclass(frozen=True)
class PhaseOutcome:
    """The slice of a pytest ``TestReport`` read by verdict classification."""

    when: str  # setup | call | teardown
    outcome: str  # passed | failed | skipped
    exc_type: str = ""
    message: str = ""
    wasxfail: str | None = None
    environment_error: bool = False


def classify(phase: PhaseOutcome) -> tuple[Verdict | None, str]:
    """Return the verdict one phase settles, or ``(None, "")`` when it settles nothing."""
    if phase.exc_type == "EnvironmentNotReady":
        return Verdict.BLOCKED_ENV, phase.message
    if phase.when == "setup" and phase.outcome == "failed" and phase.environment_error:
        return Verdict.BLOCKED_ENV, f"{phase.exc_type}: {phase.message}" if phase.exc_type else phase.message
    if phase.outcome == "skipped" and phase.message.startswith(BLOCKED_PREFIX):
        return Verdict.BLOCKED_ENV, phase.message[len(BLOCKED_PREFIX) :].strip()
    if phase.wasxfail is not None and phase.outcome == "skipped":
        return Verdict.KNOWN_GAP, phase.wasxfail
    if phase.when == "call" and phase.outcome == "failed" and "XPASS(strict)" in phase.message:
        return Verdict.FAIL, "known gap now passes: remove the known_gap marker (" + phase.message + ")"
    if phase.outcome == "failed" and phase.when in ("setup", "call"):
        return Verdict.FAIL, phase.message
    if phase.when == "call" and phase.outcome == "passed":
        return Verdict.PASS, ""
    return None, ""


def summarize(rows: Iterable[Row]) -> dict[str, Any]:
    rows = list(rows)
    counts = Counter(str(r.verdict) for r in rows)
    blocked = [r for r in rows if r.verdict is Verdict.BLOCKED_ENV]
    failed = [r for r in rows if r.verdict is Verdict.FAIL]
    leaks = [r for r in rows if r.evidence.get(TEARDOWN_KEY)]
    if failed:
        status = "product_fail"
    elif leaks:
        status = "teardown_leak"
    elif blocked:
        status = "environment_not_ready"
    else:
        status = "green"
    return {
        "status": status,
        "environment_ready": not blocked,
        "counts": {v.value: counts.get(v.value, 0) for v in Verdict},
        "counts_by_level": {
            level: {v.value: sum(1 for r in rows if r.level == level and r.verdict is v) for v in Verdict}
            for level in LEVELS
        },
        "blocked_causes": sorted({r.observed for r in blocked}),
        "teardown_leaks": sorted(r.step for r in leaks),
    }


def write_json(path: Path, rows: Iterable[Row], *, run_id: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    ordered = sorted(rows, key=lambda r: (r.step, r.nodeid))
    payload = {
        "schema_version": 1,
        "run_id": run_id,
        **summarize(ordered),
        "columns": ["step", "title", "status", "door", "expected", "observed", "verdict", "evidence"],
        "rows": [r.as_dict() for r in ordered],
        **(extra or {}),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=False, default=str) + "\n", encoding="utf-8")
    return payload


def summary_lines(rows: Iterable[Row]) -> list[str]:
    ordered = sorted(rows, key=lambda r: r.step)
    lines = [
        f"{str(r.verdict):<11} {r.step:<10} {r.door:<8} {r.title or r.expected[:60]}"
        + (f"  -> {r.observed[:120]}" if r.verdict is not Verdict.PASS and r.observed else "")
        for r in ordered
    ]
    s = summarize(ordered)
    lines.append(
        "journeys: " + ", ".join(f"{k} {v}" for k, v in s["counts"].items()) + f" -> {s['status']}"
    )
    for cause in s["blocked_causes"]:
        lines.append(f"  environment not ready: {cause}")
    for step in s["teardown_leaks"]:
        lines.append(f"  teardown left records behind: {step}")
    return lines


def _cell(value: object, limit: int) -> str:
    text = " ".join(str(value).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "..."


def load_families(path: Path) -> dict[str, dict[str, str]]:
    """Load ``{test file path: {"key", "title"}}`` from a families JSON file."""
    try:
        families = json.loads(path.read_text(encoding="utf-8"))["families"]
    except (OSError, ValueError, KeyError):
        return {}
    return {
        spec["path"]: {"key": key, "title": str(spec.get("title") or key)}
        for key, spec in families.items()
    }


def family_of(nodeid: str, families: dict[str, dict[str, str]]) -> str:
    """Resolve the family title for a pytest nodeid by path suffix."""
    path = nodeid.split("::", 1)[0]
    for family_path, family in families.items():
        if path == family_path or path.endswith("/" + family_path):
            return family["title"]
    return OTHER_FAMILY


def _grouped(rows: list[dict[str, Any]], families: dict[str, dict[str, str]]) -> dict[str, list[dict[str, Any]]]:
    order = {spec["title"]: index for index, spec in enumerate(families.values())}
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(family_of(row.get("nodeid", ""), families), []).append(row)
    return dict(sorted(groups.items(), key=lambda item: order.get(item[0], len(order))))


def _tally(rows: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["verdict"]] = counts.get(row["verdict"], 0) + 1
    return ", ".join(f"{n} {verdict}" for verdict, n in sorted(counts.items()))


def render_markdown_summary(
    data: dict[str, Any] | None,
    *,
    product_sha: str = "",
    stack_ref: str = "",
    service_label: str = "service",
    families: dict[str, dict[str, str]] | None = None,
) -> str:
    """Render a journey JSON report as a Markdown step summary."""
    family_map = families or {}
    lines: list[str] = []
    if product_sha or stack_ref:
        lines.append(f"Tested {service_label} checkout `{product_sha or '?'}` with journey stack `{stack_ref or '?'}`\n")
    if data is None:
        lines.append("### Journeys\n\nNo verdict rows were written (the run stopped before the journeys).")
        return "\n".join(lines) + "\n"
    counts = data["counts"]
    target = data.get("target")
    if target:
        served = (target.get("release_served") or {}).get("revision") or "unknown"
        pin = target.get("release_pinned") or "unpinned"
        lines.append(
            f"Target `{target.get('base_url')}` (org `{target.get('org')}`), {service_label} `{served[:12]}`"
            f" (pinned: `{pin}`), frontend `{', '.join(target.get('frontend_bundle') or []) or 'unknown'}`\n"
        )
        if target.get("release_changed"):
            after_rev = (target.get("release_after") or {}).get("revision", "?")[:12]
            lines.append(
                f"**The served release changed during the run** (to `{after_rev}`): "
                "these verdicts are not attributable to one release.\n"
            )
    lines.append(f"### Journeys: {data['status']}\n")
    lines.append(" | ".join(f"{k} {v}" for k, v in counts.items()) + "\n")
    lines.append("| level | " + " | ".join(counts) + " |")
    lines.append("|---|" + "---|" * len(counts))
    for level, by_level in data.get("counts_by_level", {}).items():
        lines.append(f"| {level} | " + " | ".join(str(by_level.get(k, 0)) for k in counts) + " |")
    lines.append("")
    for cause in data.get("blocked_causes", []):
        lines.append(f"- environment not ready: {cause}")
    for step in data.get("teardown_leaks", []):
        lines.append(f"- teardown left records behind: {step}")

    groups = _grouped(list(data["rows"]), family_map)
    if groups:
        lines.append("\n### What was tested\n")
        for title, rows in groups.items():
            lines.append(f"- **{_cell(title, 140)}**: {len(rows)} step{'s' * (len(rows) != 1)}, {_tally(rows)}")
    for title, rows in groups.items():
        lines.append(f"\n#### {_cell(title, 140)}\n")
        lines.append("| step | journey | verdict | door | setup / run / teardown s | observed |")
        lines.append("|---|---|---|---|---|---|")
        for row in rows:
            phase = row.get("phase_s", {})
            name = row.get("title") or _cell(row.get("expected", ""), 90)
            lines.append(
                f"| {row['step']} | {_cell(name, 120)} | {row['verdict']} | {row['door']} "
                f"| {phase.get('setup', 0)} / {phase.get('call', 0)} / {phase.get('teardown', 0)} "
                f"| {_cell(row['observed'], 140)} |"
            )
        lines.append("\n<details><summary>What each step checks</summary>\n")
        for row in rows:
            lines.append(f"- **{row['step']}** {_cell(row.get('expected', ''), 600)}")
        lines.append("\n</details>")
    return "\n".join(lines) + "\n"
