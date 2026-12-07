"""Minimal loopback fake CRM HTTP server used by framework unit tests.

Implements only the HubSpot-shaped endpoints exercised by ``HubSpotDoor``,
``LiveHubSpotDoor``, and ``sweep`` so the entire framework test suite runs
hermetically over real loopback TCP sockets with zero external dependencies.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit


class FakePortalState:
    def __init__(self, portal_id: str = "424242") -> None:
        self.portal_id = portal_id
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self._next_id = 70000000001
            self.objects: dict[str, dict[str, dict[str, Any]]] = {}
            self.keys: dict[str, tuple[str, str]] = {}
            self.associations: dict[tuple[str, str, str], list[str]] = {}
            self.owners: list[dict[str, Any]] = []
            self.outage: dict[str, Any] | None = None
            self.requests: list[dict[str, Any]] = []
            self.writes: list[dict[str, Any]] = []

    def create_object(self, object_type: str, properties: dict[str, Any], *, key: str = "") -> dict[str, Any]:
        with self.lock:
            oid = str(self._next_id)
            self._next_id += 1
            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            props = dict(properties)
            created_key = "hs_createdate" if object_type == "leads" else "createdate"
            props.setdefault(created_key, now_iso)
            props.setdefault("hs_object_id", oid)
            record = {"id": oid, "properties": props}
            self.objects.setdefault(object_type, {})[oid] = record
            if key:
                self.keys[key] = (object_type, oid)
            return record

    def _resolve(self, ref: str, default_type: str | None = None) -> tuple[str, str]:
        if ref in self.keys:
            return self.keys[ref]
        if ":" in ref:
            kind, oid = ref.split(":", 1)
            return kind, oid
        if default_type:
            return default_type, ref
        raise KeyError(ref)

    def link(self, from_type: str, from_id: str, to_type: str, to_id: str) -> None:
        with self.lock:
            bucket = self.associations.setdefault((from_type, from_id, to_type), [])
            if to_id not in bucket:
                bucket.append(to_id)
            rev = self.associations.setdefault((to_type, to_id, from_type), [])
            if from_id not in rev:
                rev.append(from_id)


def _match_filter(props: dict[str, Any], flt: dict[str, Any]) -> bool:
    prop = str(flt.get("propertyName") or "")
    op = str(flt.get("operator") or "EQ")
    want = str(flt.get("value") or "")
    actual = props.get(prop)
    if actual is None:
        return False
    actual_str = str(actual)
    if op == "EQ":
        return actual_str.lower() == want.lower()
    if op == "GTE":
        return actual_str >= want
    return False


def _handler(state: FakePortalState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            del args

        def _send(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _read_body(self) -> Any:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw) if raw else None

        def _maybe_outage(self, path: str) -> int | None:
            with state.lock:
                spec = state.outage
                if not spec:
                    return None
                prefix = str(spec.get("path_prefix") or "")
                if prefix and not path.startswith(prefix):
                    return None
                if "count" in spec:
                    remaining = int(spec["count"])
                    if remaining <= 0:
                        return None
                    spec["count"] = remaining - 1
                return int(spec.get("status", 503))

        def _dispatch(self, method: str) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            query = parse_qs(parts.query)
            body = self._read_body() if method in ("POST", "PATCH", "PUT") else None

            if not path.startswith("/__fake__/"):
                outage_status = self._maybe_outage(path)
                if outage_status is not None:
                    self._send(outage_status, {"status": "error", "message": "injected outage"})
                    return

            # Control endpoints ---------------------------------------------------
            if path == "/__fake__/writes" and method == "GET":
                self._send(200, {"writes": list(state.writes)})
                return
            if path == "/__fake__/requests" and method == "GET":
                self._send(200, {"requests": list(state.requests)})
                return
            if path == "/__fake__/outage":
                with state.lock:
                    state.outage = dict(body) if method == "POST" and isinstance(body, dict) else None
                self._send(200, {"ok": True})
                return
            if path == "/__fake__/owners" and method == "POST":
                with state.lock:
                    state.owners = list(body or [])
                self._send(200, {"owners": list(state.owners)})
                return
            if path == "/__fake__/associations" and method == "POST":
                from_t, from_id = state._resolve(str(body["from"]))
                to_t, to_id = state._resolve(str(body["to"]))
                state.link(from_t, from_id, to_t, to_id)
                self._send(200, {"ok": True})
                return
            if path.startswith("/__fake__/objects/"):
                segs = [unquote(s) for s in path.split("/")[3:] if s]
                if method == "POST" and len(segs) == 1:
                    rec = state.create_object(segs[0], (body or {}).get("properties") or {}, key=str((body or {}).get("key") or ""))
                    self._send(201, {"object": rec})
                    return
                if method == "PATCH" and len(segs) == 2:
                    kind, oid = state._resolve(segs[1], segs[0])
                    with state.lock:
                        rec = state.objects.get(kind, {}).get(oid)
                        if rec is None:
                            self._send(404, {"message": "not found"})
                            return
                        rec["properties"].update((body or {}).get("properties") or {})
                    self._send(200, rec)
                    return
                if method == "DELETE" and len(segs) == 2:
                    kind, oid = state._resolve(segs[1], segs[0])
                    with state.lock:
                        removed = state.objects.get(kind, {}).pop(oid, None)
                    self._send(200 if removed else 404, {"deleted": bool(removed)})
                    return

            # Account info --------------------------------------------------------
            if path == "/account-info/v3/details" and method == "GET":
                self._send(200, {"portalId": state.portal_id})
                return

            # CRM v3 objects ------------------------------------------------------
            if path.startswith("/crm/v3/objects/"):
                segs = [unquote(s) for s in path.split("/")[4:] if s]
                object_type = segs[0]
                if method == "POST" and len(segs) == 1:
                    rec = state.create_object(object_type, (body or {}).get("properties") or {})
                    status = 201
                    self._record(method, path, body, status)
                    self._send(status, rec)
                    return
                if method == "POST" and len(segs) == 2 and segs[1] == "search":
                    groups = (body or {}).get("filterGroups") or []
                    matches = []
                    with state.lock:
                        for rec in state.objects.get(object_type, {}).values():
                            props = rec["properties"]
                            if not groups or any(
                                all(_match_filter(props, flt) for flt in grp.get("filters") or [])
                                for grp in groups
                            ):
                                matches.append(rec)
                    self._record(method, path, body, 200, is_write=False)
                    self._send(200, {"total": len(matches), "results": matches})
                    return
                if method == "POST" and len(segs) == 3 and segs[1] == "batch" and segs[2] == "read":
                    ids = [str(item["id"]) for item in (body or {}).get("inputs") or []]
                    with state.lock:
                        found = [state.objects.get(object_type, {})[i] for i in ids if i in state.objects.get(object_type, {})]
                    self._record(method, path, body, 200, is_write=False)
                    self._send(200, {"results": found})
                    return
                if len(segs) == 2:
                    oid = segs[1]
                    if method == "GET":
                        with state.lock:
                            rec = state.objects.get(object_type, {}).get(oid)
                        if rec is None:
                            self._record(method, path, body, 404, is_write=False)
                            self._send(404, {"message": "not found"})
                            return
                        want_props = query.get("properties", [])
                        if want_props:
                            names = {n for item in want_props for n in item.split(",") if n}
                            filtered = {"id": rec["id"], "properties": {k: v for k, v in rec["properties"].items() if k in names}}
                        else:
                            filtered = rec
                        self._record(method, path, body, 200, is_write=False)
                        self._send(200, filtered)
                        return
                    if method == "PATCH":
                        with state.lock:
                            rec = state.objects.get(object_type, {}).get(oid)
                            if rec is None:
                                self._send(404, {"message": "not found"})
                                return
                            rec["properties"].update((body or {}).get("properties") or {})
                        self._record(method, path, body, 200)
                        self._send(200, rec)
                        return
                    if method == "DELETE":
                        with state.lock:
                            removed = state.objects.get(object_type, {}).pop(oid, None)
                        status = 204 if removed else 404
                        self._record(method, path, body, status)
                        self._send(status, None if removed else {"message": "not found"})
                        return

            # CRM v4 associations -------------------------------------------------
            if path.startswith("/crm/v4/objects/"):
                segs = [unquote(s) for s in path.split("/")[4:] if s]
                # GET /crm/v4/objects/<from_type>/<from_id>/associations/<to_type>
                if method == "GET" and len(segs) == 4 and segs[2] == "associations":
                    from_t, from_id, _, to_t = segs
                    with state.lock:
                        ids = list(state.associations.get((from_t, from_id, to_t), ()))
                    self._record(method, path, body, 200, is_write=False)
                    self._send(200, {"results": [{"toObjectId": i} for i in ids]})
                    return
                # PUT /crm/v4/objects/<from_type>/<from_id>/associations/default/<to_type>/<to_id>
                if method == "PUT" and len(segs) == 6 and segs[2] == "associations" and segs[3] == "default":
                    from_t, from_id, _, _, to_t, to_id = segs
                    state.link(from_t, from_id, to_t, to_id)
                    self._record(method, path, body, 200)
                    self._send(200, {"ok": True})
                    return
                # PUT /crm/v4/objects/<from_type>/<from_id>/associations/<to_type>/<to_id>
                if method == "PUT" and len(segs) == 5 and segs[2] == "associations":
                    from_t, from_id, _, to_t, to_id = segs
                    state.link(from_t, from_id, to_t, to_id)
                    self._record(method, path, body, 200)
                    self._send(200, {"ok": True})
                    return

            self._send(404, {"message": f"unhandled {method} {path}"})

        def _record(self, method: str, path: str, body: Any, status: int, *, is_write: bool = True) -> None:
            entry = {"method": method, "path": path, "body": body, "status": status}
            with state.lock:
                state.requests.append(entry)
                if is_write and method in ("POST", "PATCH", "PUT", "DELETE"):
                    state.writes.append(entry)

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PATCH(self) -> None:  # noqa: N802
            self._dispatch("PATCH")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

    return Handler


def start_in_thread(portal_id: str = "424242") -> tuple[ThreadingHTTPServer, str, FakePortalState]:
    state = FakePortalState(portal_id=portal_id)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    server.daemon_threads = True
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, name="fake-portal", daemon=True).start()
    return server, base_url, state
