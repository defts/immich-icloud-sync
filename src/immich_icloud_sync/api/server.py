"""The daemon's HTTP API: health, status, the passes of late, metrics, and asking for a pass (§9);
and at `/`, a status page that reads it.

It answers on its own thread. Every endpoint but `/healthz` and the page needs the bearer token
when one is set; one is required as soon as the API listens beyond this machine (D14). The page
holds no data: it asks the browser for the token, and reads the API with it.
"""

import base64
import hashlib
import hmac
import json
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlsplit

from immich_icloud_sync.daemon.runner import Trigger

MAX_RUNS = 100
MAX_BODY = 1024
PAGE = files("immich_icloud_sync.api").joinpath("page.html").read_text(encoding="utf-8")


def page_policy(page: str) -> str:
    """The page runs its own script and style, nothing else, and talks to this API only."""

    def allowed(tag: str) -> str:
        inline = page.split(f"<{tag}>", 1)[1].split(f"</{tag}>", 1)[0]
        digest = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
        return f"'sha256-{digest}'"

    return (
        f"default-src 'none'; script-src {allowed('script')}; style-src {allowed('style')}; "
        "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    )


PAGE_HEADERS = {
    "Content-Security-Policy": page_policy(PAGE),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
}


@dataclass(frozen=True)
class Views:
    """What the API shows, each read when asked."""

    status: Callable[[], dict[str, Any]]
    runs: Callable[[int], list[dict[str, Any]]]
    metrics: Callable[[], str]
    accept: Callable[[], int]  # accepts the deletions the brake holds; how many


class ListenFailed(Exception):
    """The API cannot listen where the configuration says."""


class Api:
    def __init__(
        self, *, listen: tuple[str, int], token: str | None, views: Views, trigger: Trigger
    ) -> None:
        handler = _handler(token, views, trigger)
        host, port = listen
        server = ThreadingHTTPServer
        if ":" in host:
            server = _IPv6Server
        try:
            self._server = server(listen, handler)
        except OSError as error:
            raise ListenFailed(
                f"the API cannot listen on {host}:{port}: {error.strerror}"
            ) from None
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _IPv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _handler(token: str | None, views: Views, trigger: Trigger) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "immich-icloud-sync"

        def do_GET(self) -> None:
            path, query = self._target()
            if path == "/healthz":
                self._send(HTTPStatus.OK, "text/plain", b"ok\n")
            elif path == "/":
                page = PAGE.encode()
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", page, PAGE_HEADERS)
            elif not self._allowed():
                return
            elif path == "/api/v1/status":
                self._json(HTTPStatus.OK, views.status())
            elif path == "/api/v1/runs":
                limit = query.get("limit", ["20"])[0]
                count = min(int(limit), MAX_RUNS) if limit.isdigit() else 20
                self._json(HTTPStatus.OK, views.runs(count))
            elif path == "/metrics":
                text = views.metrics().encode()
                self._send(HTTPStatus.OK, "text/plain; version=0.0.4", text)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "no such endpoint"})

        def do_POST(self) -> None:
            path, _ = self._target()
            if not self._allowed():
                return
            if path == "/api/v1/deletions/accept":
                self._json(HTTPStatus.OK, {"accepted": views.accept()})
                return
            if path != "/api/v1/sync":
                self._json(HTTPStatus.NOT_FOUND, {"error": "no such endpoint"})
                return
            given = self.headers.get("Content-Length", "0")
            length = int(given) if given.isdigit() else 0
            try:
                asked = json.loads(self.rfile.read(min(length, MAX_BODY)) or b"{}")
                full = asked.get("full", False) is True if isinstance(asked, dict) else False
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "the body is not JSON"})
                return
            trigger.ask(full=full)
            self._json(HTTPStatus.ACCEPTED, {"queued": True, "full": full})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — the base's name
            """Requests are not logged: a token could show up in a misused URL."""

        def _target(self) -> tuple[str, dict[str, list[str]]]:
            parts = urlsplit(self.path)
            return parts.path, parse_qs(parts.query)

        def _allowed(self) -> bool:
            if token is None:
                return True
            given = self.headers.get("Authorization", "")
            if hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
                return True
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "a bearer token is needed"})
            return False

        def _json(self, status: HTTPStatus, body: Any) -> None:
            self._send(status, "application/json", json.dumps(body, default=str).encode())

        def _send(
            self, status: HTTPStatus, kind: str, body: bytes, headers: dict[str, str] | None = None
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    return Handler
