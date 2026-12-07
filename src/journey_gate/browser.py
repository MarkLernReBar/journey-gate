"""The ``ui`` door: production frontend build driven in a real browser with network guards.

A browser step acts through this door (click, fill, navigate) while its verdict is
still read back through a backend door inside :func:`journey_gate.poll.read_back` or
:func:`journey_gate.poll.eventually`. Every browser request outside ``allowed_hosts``
(loopback by default) is aborted and recorded, and on deployed targets non-GET API
calls must pass :class:`~journey_gate.target.WriteGuard`.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from journey_gate.doors import LOOPBACK_HOSTS, require_loopback
from journey_gate.ledger import Ledger
from journey_gate.verdicts import EnvironmentNotReady

VIEWPORT = {"width": 1440, "height": 900}
#: Maximum time one browser action may wait; a slower page is a product FAIL.
ACTION_TIMEOUT_MS = 15_000
#: Maximum time a navigation may take; an unresponsive server is BLOCKED-ENV.
NAVIGATION_TIMEOUT_MS = 30_000


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def frontend_dir(product_dir: str | os.PathLike[str] | None = None) -> Path:
    root = Path(product_dir or os.environ.get("PRODUCT_DIR") or "")
    return root / "frontend"


def require_build(front: Path) -> Path:
    """Return the built ``dist/index.html``; raise EnvironmentNotReady if absent."""
    index = front / "dist" / "index.html"
    if not index.is_file():
        raise EnvironmentNotReady(
            f"no production frontend build at {index}: run `npm ci && npx vite build` in {front}"
        )
    if not (front / "node_modules" / ".bin" / "vite").exists():
        raise EnvironmentNotReady(f"{front}/node_modules has no vite: run `npm ci` in {front}")
    return index


@dataclass
class FrontendServer:
    """Run ``vite preview`` on loopback with ``/api`` proxied to a loopback backend."""

    front: Path
    api_target: str
    port: int = 0
    process: subprocess.Popen[str] | None = None
    log: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, *, timeout_s: float = 30.0) -> "FrontendServer":
        require_build(self.front)
        require_loopback(self.api_target)
        npx = shutil.which("npx")
        if not npx:
            raise EnvironmentNotReady("npx is not on PATH: the browser tier needs Node to serve the build")
        self.port = self.port or free_port()
        env = dict(os.environ, VITE_API_PROXY_TARGET=self.api_target)
        self.process = subprocess.Popen(
            [npx, "vite", "preview", "--host", "127.0.0.1", "--port", str(self.port), "--strictPort"],
            cwd=self.front,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                out = (self.process.stdout.read() if self.process.stdout else "")[-500:]
                raise EnvironmentNotReady(f"vite preview exited with {self.process.returncode}: {out}")
            try:
                with urllib.request.urlopen(self.url + "/", timeout=1) as response:
                    if response.status == 200:
                        return self
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        self.stop()
        raise EnvironmentNotReady(f"vite preview did not answer on {self.url} within {timeout_s:.0f}s")

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()


def launch_browser(playwright: Any) -> Any:
    """Launch headless Chromium; raise EnvironmentNotReady when the binary is absent."""
    try:
        return playwright.chromium.launch(headless=True)
    except Exception as err:  # noqa: BLE001
        first = " ".join(str(err).split())[:300]
        raise EnvironmentNotReady(
            f"Chromium did not launch (`python -m playwright install chromium`): {first}"
        ) from err


@dataclass(frozen=True)
class ApiCall:
    method: str
    path: str
    status: int
    query: str = ""


class BrowserDoor:
    """One browser context on a served frontend with host and API write interception."""

    door = "ui"

    def __init__(
        self,
        browser: Any,
        base_url: str,
        ledger: Ledger | None,
        *,
        allowed_hosts: frozenset[str] | None = None,
        write_guard: Any = None,
        cookie_name: str | None = None,
    ):
        if allowed_hosts is None:
            self.base_url = require_loopback(base_url)
            self.allowed_hosts = LOOPBACK_HOSTS
        else:
            self.base_url = base_url.rstrip("/")
            self.allowed_hosts = frozenset(allowed_hosts)
        self.write_guard = write_guard
        self.cookie_name = cookie_name
        self.ledger = ledger
        self.blocked: list[str] = []
        self.blocked_writes: list[str] = []
        self.console_errors: list[str] = []
        self.api_calls: list[ApiCall] = []
        self.context = browser.new_context(
            base_url=self.base_url,
            viewport=VIEWPORT,
            locale="en-US",
            timezone_id="UTC",
        )
        if ledger is not None:
            ledger.created(self.door, "browser_context", id(self.context), undo=self.context.close)
        self.context.set_default_timeout(ACTION_TIMEOUT_MS)
        self.context.set_default_navigation_timeout(NAVIGATION_TIMEOUT_MS)
        self.context.route("**/*", self._guard)
        self.page = self.context.new_page()
        self.page.on("console", self._console)
        self.page.on("pageerror", lambda err: self.console_errors.append(f"pageerror: {err}"[:300]))
        self.page.on("response", self._response)

    def _guard(self, route: Any) -> None:
        request = route.request
        parts = urlsplit(request.url)
        if request.url.startswith(("data:", "blob:")):
            route.continue_()
            return
        if (parts.hostname or "") not in self.allowed_hosts:
            self.blocked.append(request.url[:200])
            route.abort("blockedbyclient")
            return
        if (
            self.write_guard is not None
            and parts.path.startswith("/api/")
            and not self.write_guard.allows(request.method, parts.path)
        ):
            self.blocked_writes.append(f"{request.method} {parts.path}"[:200])
            route.abort("blockedbyclient")
            return
        route.continue_()

    def _console(self, message: Any) -> None:
        if message.type == "error":
            self.console_errors.append(message.text[:300])

    def _response(self, response: Any) -> None:
        parts = urlsplit(response.url)
        if parts.path.startswith("/api/"):
            self.api_calls.append(ApiCall(response.request.method, parts.path, response.status, parts.query))

    def begin(self, ledger: Ledger) -> "BrowserDoor":
        """Reset per-journey evidence buffers on a shared browser door."""
        self.ledger = ledger
        self.blocked.clear()
        self.blocked_writes.clear()
        self.console_errors.clear()
        self.api_calls.clear()
        return self

    def park(self) -> None:
        """Navigate to ``about:blank`` so background polling stops before teardown."""
        try:
            self.page.goto("about:blank")
        except Exception:  # noqa: BLE001
            pass

    def sign_in_with_password(self, email: str, password: str, *, login_path: str = "/login") -> None:
        self.open(login_path)
        form = self.page.get_by_test_id("login-credential-form")
        form.wait_for()
        self.page.get_by_test_id("login-email").fill(email)
        self.page.get_by_test_id("login-password").fill(password)
        self.page.get_by_test_id("login-submit").click()

    def session_key(self) -> str:
        name = self.cookie_name or "sessionid"
        return self.cookies().get(name, "")

    def cookies(self) -> dict[str, str]:
        return {c["name"]: str(c["value"]) for c in self.context.cookies(self.base_url)}

    def open(self, path: str) -> Any:
        try:
            self.page.goto(path, wait_until="domcontentloaded")
        except Exception as err:  # noqa: BLE001
            text = str(err)
            if "ERR_CONNECTION_REFUSED" in text or "ERR_EMPTY_RESPONSE" in text:
                raise EnvironmentNotReady(f"the frontend server at {self.base_url} is not answering") from err
            raise
        return self.page

    def path(self) -> str:
        return urlsplit(self.page.url).path

    def calls(self, method: str, prefix: str) -> list[ApiCall]:
        return [c for c in self.api_calls if c.method == method and c.path.startswith(prefix)]

    def server_errors(self) -> list[ApiCall]:
        return [c for c in self.api_calls if c.status >= 500]

    def evidence(self) -> dict[str, Any]:
        return {
            "url": self.page.url,
            "api_5xx": [f"{c.method} {c.path} {c.status}" for c in self.server_errors()][:10],
            "blocked_non_loopback": self.blocked[:10],
            **({"blocked_writes": self.blocked_writes[:10]} if self.write_guard is not None else {}),
            "console_errors": self.console_errors[:5],
        }
