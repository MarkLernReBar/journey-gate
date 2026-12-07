"""Revision-pinned browser observation gate binding screenshots to one served build.

A claim that "revision X renders screenshot Y" is valid only when three
``/api/version`` reads agree verbatim: ``before == at_capture == after``, and a
screenshot artifact was captured.  A missing read, a deploy landing mid-walk,
or a stale revision mismatching ``expected_revision`` fails closed with a
recomputed verdict and self-describing ``evidence.json`` + ``summary.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

REQUIRED_OBSERVATION_FILES: tuple[str, ...] = (
    "evidence.json",
    "revision-before.json",
    "revision-after.json",
)


class RevisionGateError(RuntimeError):
    """Raised when an observation directory or version probe cannot establish revision pinning."""


@dataclass(frozen=True)
class RevisionTriplet:
    """Three ``/api/version`` reads bracketing a single browser capture."""

    before: str | None
    at_capture: str | None
    after: str | None
    expected: str | None = None

    @property
    def agrees(self) -> bool:
        """True only when all three reads are non-empty, equal, and match ``expected`` if set."""
        if not (self.before and self.at_capture and self.after):
            return False
        if not (self.before == self.at_capture == self.after):
            return False
        if self.expected is not None and self.before != self.expected:
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "before": self.before,
            "at_capture": self.at_capture,
            "after": self.after,
            "agrees": self.agrees,
        }
        if self.expected is not None:
            payload["expected"] = self.expected
        return payload


@dataclass(frozen=True)
class ObservationGateResult:
    """Reconciled observation artifact verdict, revision triplet, and Markdown summary."""

    verdict: Literal["PASS", "FAIL"]
    revision: RevisionTriplet
    failure_reasons: tuple[str, ...]
    evidence: dict[str, Any]
    summary_markdown: str

    @property
    def passed(self) -> bool:
        return self.verdict == "PASS"


def extract_revision(payload: Any, *, field: str = "revision") -> str | None:
    """Extract a non-empty revision string from a ``/api/version`` JSON payload."""
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get(field)
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    return text or None


def fetch_version_revision(
    url: str,
    *,
    fetcher: Callable[[str], Any] | None = None,
    timeout_seconds: float = 5.0,
    field: str = "revision",
) -> str:
    """Read ``/api/version`` via an injected fetcher or stdlib HTTP and require a non-empty revision."""
    if fetcher is not None:
        payload = fetcher(url)
    else:
        with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
            payload = json.load(response)
    revision = extract_revision(payload, field=field)
    if not revision:
        raise RevisionGateError(
            f"version endpoint {url} did not return a non-empty {field!r} string"
        )
    return revision


def _load_json_or_none(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _normalize_optional_str(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _render_summary_markdown(evidence: Mapping[str, Any], triplet: RevisionTriplet) -> str:
    tenant = _as_mapping(evidence.get("tenant"))
    shot = _as_mapping(evidence.get("screenshot"))
    console = _as_mapping(evidence.get("console"))
    on_screen = _as_mapping(evidence.get("on_screen_strings"))
    assertions = _as_list(evidence.get("assertions"))
    reasons = _as_list(evidence.get("failure_reasons"))
    headings = _as_list(on_screen.get("headings"))
    console_errors = _as_list(console.get("errors"))
    network_failures = _as_list(evidence.get("network_failures"))

    lines = [
        "# Observation walk",
        "",
        f"* journey: `{evidence.get('journey')}`",
        f"* verdict: **{evidence.get('verdict')}**",
        f"* revision: `{triplet.at_capture}` (agrees across all three reads: {triplet.agrees})",
        f"* captured: {evidence.get('captured_at_utc')} (UTC)",
        (
            f"* tenant: `{tenant.get('session_org_id')}` "
            f"(`{tenant.get('organization_slug')}`, {tenant.get('organization_name')})"
        ),
        f"* host: `{evidence.get('host')}`",
        (
            f"* screenshot: `{shot.get('path')}` "
            f"({shot.get('bytes')} bytes, sha256 `{shot.get('sha256')}`)"
        ),
        f"* server errors observed: {evidence.get('server_errors')}",
        f"* console errors: {len(console_errors)}",
        f"* network failures: {len(network_failures)}",
        "",
        "## Assertions",
        "",
    ]
    for row in assertions:
        if isinstance(row, Mapping):
            status = "PASS" if row.get("passed") else "FAIL"
            lines.append(f"* [{status}] `{row.get('id')}`: {row.get('observed')}")
    lines.extend(["", "## On screen", ""])
    for heading in headings:
        lines.append(f"* {heading}")
    if reasons:
        lines.extend(["", "## Failure reasons", ""])
        for reason in reasons:
            lines.append(f"* {reason}")
    return "\n".join(lines) + "\n"


def reconcile_observation_evidence(
    evidence: Mapping[str, Any],
    *,
    before_payload: Any,
    after_payload: Any,
    expected_revision: str | None = None,
    out_dir: Path | None = None,
    verify_screenshot_file: bool = False,
    revision_field: str = "revision",
) -> ObservationGateResult:
    """Reconcile one observation walk against pre- and post-capture ``/api/version`` reads.

    Replaces any prior ``revision_agrees`` assertion and failure reasons so
    re-running reconciliation on an existing ``evidence.json`` is idempotent.
    """
    reconciled: dict[str, Any] = json.loads(json.dumps(dict(evidence), default=str))

    before = extract_revision(before_payload, field=revision_field)
    after = extract_revision(after_payload, field=revision_field)
    nested_revision = reconciled.get("revision")
    at_capture = (
        _normalize_optional_str(nested_revision.get("at_capture"))
        if isinstance(nested_revision, Mapping)
        else None
    )
    expected = _normalize_optional_str(expected_revision)

    triplet = RevisionTriplet(
        before=before,
        at_capture=at_capture,
        after=after,
        expected=expected,
    )
    reconciled["revision"] = triplet.to_dict()

    existing_assertions = [
        row
        for row in (reconciled.get("assertions") or [])
        if isinstance(row, Mapping) and row.get("id") != "revision_agrees"
    ]
    expected_text = (
        f"the same /api/version revision ({expected}) before, at capture, and after"
        if expected is not None
        else "the same /api/version revision before, at capture, and after"
    )
    existing_assertions.append(
        {
            "id": "revision_agrees",
            "expected": expected_text,
            "observed": triplet.to_dict(),
            "passed": triplet.agrees,
        }
    )
    reconciled["assertions"] = existing_assertions

    reasons = [
        str(reason)
        for reason in (reconciled.get("failure_reasons") or [])
        if not str(reason).startswith(("revision_agrees:", "screenshot:"))
    ]

    if not triplet.agrees:
        if not (before and at_capture and after):
            reasons.append(
                "revision_agrees: a /api/version read is missing "
                f"(before={before!r} at_capture={at_capture!r} after={after!r})"
            )
        elif not (before == at_capture == after):
            reasons.append(
                "revision_agrees: the served revision CHANGED during the walk, so this "
                "artifact cannot be attributed to one build "
                f"(before={before} at_capture={at_capture} after={after})"
            )
        else:
            reasons.append(
                "revision_agrees: served revision does not match expected deploy revision "
                f"(served={before} expected={expected})"
            )

    shot = _as_mapping(reconciled.get("screenshot"))
    shot_path_raw = _normalize_optional_str(shot.get("path"))
    if not shot_path_raw:
        reasons.append("screenshot: no screenshot was captured")
    elif verify_screenshot_file and out_dir is not None:
        candidate = Path(shot_path_raw)
        resolved = candidate if candidate.is_absolute() else (out_dir / candidate)
        if not resolved.is_file():
            reasons.append(f"screenshot: declared file is missing on disk ({shot_path_raw})")
        else:
            raw_bytes = resolved.read_bytes()
            if not raw_bytes:
                reasons.append(f"screenshot: captured file is empty ({shot_path_raw})")
            else:
                declared_sha = _normalize_optional_str(shot.get("sha256"))
                actual_sha = hashlib.sha256(raw_bytes).hexdigest()
                if declared_sha and declared_sha != actual_sha:
                    reasons.append(
                        "screenshot: sha256 digest mismatch "
                        f"(declared={declared_sha} actual={actual_sha})"
                    )

    reconciled["failure_reasons"] = reasons
    verdict: Literal["PASS", "FAIL"] = "FAIL" if reasons else "PASS"
    reconciled["verdict"] = verdict

    summary_md = _render_summary_markdown(reconciled, triplet)
    return ObservationGateResult(
        verdict=verdict,
        revision=triplet,
        failure_reasons=tuple(reasons),
        evidence=reconciled,
        summary_markdown=summary_md,
    )


def capture_revision_pinned_walk(
    walk_fn: Callable[[], Mapping[str, Any]],
    *,
    read_version: Callable[[], Any],
    expected_revision: str | None = None,
    out_dir: Path | None = None,
    verify_screenshot_file: bool = False,
    revision_field: str = "revision",
) -> ObservationGateResult:
    """Execute ``walk_fn`` bracketed by pre- and post-walk ``/api/version`` reads.

    Both boundary reads run around the capture and are reconciled with
    ``evidence["revision"]["at_capture"]`` so mid-walk rollouts fail closed.
    """
    before_payload = read_version()
    evidence = walk_fn()
    after_payload = read_version()
    return reconcile_observation_evidence(
        evidence,
        before_payload=before_payload,
        after_payload=after_payload,
        expected_revision=expected_revision,
        out_dir=out_dir,
        verify_screenshot_file=verify_screenshot_file,
        revision_field=revision_field,
    )


def reconcile_observation_dir(
    out_dir: str | Path,
    *,
    expected_revision: str | None = None,
    verify_screenshot_file: bool = False,
    revision_field: str = "revision",
) -> ObservationGateResult:
    """Load an observation directory, reconcile revision agreement, and rewrite artifacts."""
    out = Path(out_dir)
    missing = [name for name in REQUIRED_OBSERVATION_FILES if not (out / name).is_file()]
    if missing:
        raise RevisionGateError(
            "observation directory is incomplete; missing "
            + ", ".join(missing)
            + " (this run observed nothing and is NOT a pass)"
        )

    evidence = _load_json_or_none(out / "evidence.json")
    if not isinstance(evidence, Mapping):
        raise RevisionGateError("evidence.json is missing or not a valid JSON object")

    before_payload = _load_json_or_none(out / "revision-before.json")
    after_payload = _load_json_or_none(out / "revision-after.json")

    result = reconcile_observation_evidence(
        evidence,
        before_payload=before_payload,
        after_payload=after_payload,
        expected_revision=expected_revision,
        out_dir=out,
        verify_screenshot_file=verify_screenshot_file,
        revision_field=revision_field,
    )

    (out / "evidence.json").write_text(
        json.dumps(result.evidence, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    (out / "summary.md").write_text(result.summary_markdown, encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bind one browser observation artifact to a single served /api/version revision."
    )
    parser.add_argument("--out", required=True, help="Observation output directory")
    parser.add_argument(
        "--expected-revision",
        default=None,
        help="Optional deploy revision SHA that all three reads must match",
    )
    parser.add_argument(
        "--verify-screenshot",
        action="store_true",
        help="Verify the declared screenshot file exists on disk and matches sha256 when set",
    )
    args = parser.parse_args(argv)
    try:
        result = reconcile_observation_dir(
            args.out,
            expected_revision=args.expected_revision,
            verify_screenshot_file=args.verify_screenshot,
        )
    except RevisionGateError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 1

    print(result.summary_markdown, end="")
    if not result.passed:
        print("REFUSED: this artifact is not a captured pass at one revision", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
