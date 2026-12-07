"""The ``ui_rest`` door over HTTP for a deployed target (see :mod:`journey_gate.target`).

A deployed staging instance has no in-process test client, so journeys read back
through the same REST API the browser uses over HTTPS with the signed-in session
cookie. Every write passes through :class:`~journey_gate.target.WriteGuard`: only
allow-listed creates and ``PATCH`` / ``DELETE`` on ids owned by this run are sent.
Every created record registers a ledger undo that deletes the record and confirms
a subsequent ``GET`` returns 404.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode, urlsplit

from journey_gate.ledger import Ledger
from journey_gate.target import TargetGuardError, WriteGuard
from journey_gate.verdicts import EnvironmentNotReady

USER_AGENT = "journey-gate/1"
#: Environment answers retried and counted; product answers never retry.
RETRYABLE = frozenset({502, 503, 504})
TIMEOUT_S = 20.0


class RemoteRestDoor:
    """The target's REST API on ``base_url`` authenticated via session ``cookies``."""

    door = "ui_rest"

    def __init__(
        self,
        base_url: str,
        ledger: Ledger,
        guard: WriteGuard,
        *,
        cookies: dict[str, str] | None = None,
        api_prefix: str = "/api/",
    ):
        self.base_url = base_url.rstrip("/")
        self.ledger = ledger
        self.guard = guard
        self.cookies = dict(cookies or {})
        self.api_prefix = api_prefix
        self.env_retries = 0
        self.calls: list[str] = []

    @property
    def signed_in(self) -> bool:
        return bool(self.cookies.get("sessionid"))

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        if not path.startswith(self.api_prefix) or urlsplit(path).netloc:
            raise TargetGuardError(f"the remote door only calls {self.api_prefix} paths, not {path!r}")
        if not self.guard.allows(method, urlsplit(path).path):
            raise TargetGuardError(f"write guard: {method} {path} is not allowed on a deployed target")
        url = self.base_url + path + (("?" + urlencode(params)) if params else "")
        data = None if body is None else json.dumps(body).encode()
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if method not in ("GET", "HEAD") and "csrftoken" in self.cookies:
            headers.update(
                {
                    "X-CSRFToken": self.cookies["csrftoken"],
                    "Origin": self.base_url,
                    "Referer": self.base_url + "/",
                }
            )
        status = 0
        raw = b""
        for attempt in range(4):
            request = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                    status, raw = response.status, response.read()
            except urllib.error.HTTPError as err:
                status, raw = err.code, err.read()
            except (urllib.error.URLError, OSError) as err:
                raise EnvironmentNotReady(f"the target {self.base_url} is not answering ({err})") from err
            if status in RETRYABLE and attempt < 3:
                self.env_retries += 1
                time.sleep(0.5 * (2**attempt))
                continue
            break
        self.calls.append(f"{method} {path} {status}")
        if status in RETRYABLE:
            raise EnvironmentNotReady(f"{method} {path} kept answering {status}")
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {"_raw": raw[:500].decode(errors="replace")}
        return status, payload

    def get(self, path: str, **params: Any) -> tuple[int, Any]:
        return self._request("GET", path, params=params or None)

    def get_query(self, path: str, query: str) -> tuple[int, Any]:
        """GET the exact query string observed in a browser ``ApiCall.query``."""
        return self._request("GET", path + (f"?{query}" if query else ""))

    def create(self, path: str, body: dict[str, Any], *, kind: str, detail: str) -> dict[str, Any]:
        """POST an allow-listed create and register its delete + 404 verification in the ledger."""
        status, payload = self._request("POST", path, body)
        if status not in (200, 201) or not isinstance(payload, dict) or not payload.get("id"):
            raise AssertionError(f"POST {path} answered {status}: {str(payload)[:300]}")
        record_id = str(payload["id"])
        self.guard.own(record_id)
        self.ledger.created(
            self.door,
            kind,
            record_id,
            undo=lambda: self.delete_own(detail.format(id=record_id)),
        )
        return payload

    def adopt(self, record_id: str, *, kind: str, detail: str) -> None:
        """Register a record created via the browser into both the write guard and the ledger."""
        record_id = str(record_id)
        self.guard.own(record_id)
        self.ledger.created(
            self.door,
            kind,
            record_id,
            undo=lambda: self.delete_own(detail.format(id=record_id)),
        )

    def patch_own(self, detail: str, body: dict[str, Any]) -> tuple[int, Any]:
        return self._request("PATCH", detail, body)

    def delete_own(self, detail: str) -> None:
        """DELETE a record owned by this run and confirm subsequent GET answers 404."""
        status, payload = self._request("DELETE", detail)
        if status not in (200, 202, 204, 404):
            raise RuntimeError(f"DELETE {detail} answered {status}: {str(payload)[:300]}")
        gone, _ = self._request("GET", detail)
        if gone != 404:
            raise RuntimeError(f"{detail} still answers {gone} after its delete")
