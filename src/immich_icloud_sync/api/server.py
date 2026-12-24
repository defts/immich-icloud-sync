"""The daemon's HTTP API: health, status, the passes of late, metrics, and asking for a pass (§9);
with a sign-in token, signing accounts in (D21); and at `/`, a status page that reads it.

It answers on its own thread. Every endpoint but `/healthz` and the page needs the bearer token
when one is set; one is required as soon as the API listens beyond this machine (D14). The sign-in
endpoints need the sign-in token, which also does all the token does. The page holds no data: it
asks the browser for the token, and reads the API with it.
"""

import base64
import hashlib
import hmac
import json
import re
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, urlsplit

from immich_icloud_sync.api.sign_in import SignInRefused, WebSignIn
from immich_icloud_sync.daemon.runner import Trigger

MAX_RUNS = 100
MAX_BODY = 1024
SIGN_IN = re.compile(r"/api/v1/accounts/(?P<account>[a-z0-9_-]+)/sign-in(?P<code>/code)?")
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
    sign_in: WebSignIn | None = None  # None: accounts sign in with `auth` only


class ListenFailed(Exception):
    """The API cannot listen where the configuration says."""


class Api:
    def __init__(
        self,
        *,
        listen: tuple[str, int],
        token: str | None,
        views: Views,
        trigger: Trigger,
        sign_in_token: str | None = None,
    ) -> None:
        handler = _handler(token, sign_in_token, views, trigger)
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


def _handler(
    token: str | None, sign_in_token: str | None, views: Views, trigger: Trigger
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "immich-icloud-sync"

        def do_GET(self) -> None:
            path, query = self._target()
            if path == "/healthz":
                self._send(HTTPStatus.OK, "text/plain", b"ok\n")
            elif path == "/":
                page = PAGE.encode()
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", page, PAGE_HEADERS)
            elif (signing := SIGN_IN.fullmatch(path)) and not signing["code"]:
                if self._signing_allowed():
                    self._sign_in(lambda: _on(views).progress(signing["account"]))
            elif not self._allowed():
                return
            elif path == "/api/v1/status":
                can = views.sign_in is not None and self._who() == "sign-in"
                self._json(HTTPStatus.OK, {**views.status(), "can_sign_in": can})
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
            given = self.headers.get("Content-Length", "0")
            length = int(given) if given.isdigit() else 0
            body = self.rfile.read(min(length, MAX_BODY))  # read first: a reset loses the answer
            if signing := SIGN_IN.fullmatch(path):
                if self._signing_allowed():
                    field = "code" if signing["code"] else "password"
                    given_value = _field(body, field)
                    if given_value is None:
                        self._json(HTTPStatus.BAD_REQUEST, {"error": f'the body needs "{field}"'})
                        return
                    account = signing["account"]
                    if signing["code"]:
                        self._sign_in(lambda: _on(views).code(account, given_value))
                    else:
                        self._sign_in(lambda: _on(views).password(account, given_value))
                return
            if not self._allowed():
                return
            if path == "/api/v1/deletions/accept":
                self._json(HTTPStatus.OK, {"accepted": views.accept()})
                return
            if path != "/api/v1/sync":
                self._json(HTTPStatus.NOT_FOUND, {"error": "no such endpoint"})
                return
            try:
                asked = json.loads(body or b"{}")
                full = asked.get("full", False) is True if isinstance(asked, dict) else False
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "the body is not JSON"})
                return
            trigger.ask(full=full)
            self._json(HTTPStatus.ACCEPTED, {"queued": True, "full": full})

        def do_DELETE(self) -> None:
            path, _ = self._target()
            signing = SIGN_IN.fullmatch(path)
            if signing is None or signing["code"]:
                if self._allowed():
                    self._json(HTTPStatus.NOT_FOUND, {"error": "no such endpoint"})
                return
            if self._signing_allowed():
                self._sign_in(lambda: _on(views).cancel(signing["account"]))

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — the base's name
            """Requests are not logged: a token could show up in a misused URL."""

        def _target(self) -> tuple[str, dict[str, list[str]]]:
            parts = urlsplit(self.path)
            return parts.path, parse_qs(parts.query)

        def _who(self) -> str:
            """Which token the request carries: "sign-in", "token", or "none"."""
            given = self.headers.get("Authorization", "").encode()
            if sign_in_token is not None and hmac.compare_digest(
                given, f"Bearer {sign_in_token}".encode()
            ):
                return "sign-in"
            if token is not None and hmac.compare_digest(given, f"Bearer {token}".encode()):
                return "token"
            return "none"

        def _allowed(self) -> bool:
            if token is None or self._who() != "none":
                return True
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "a bearer token is needed"})
            return False

        def _signing_allowed(self) -> bool:
            """The sign-in endpoints: off without a sign-in token, open to it alone."""
            if views.sign_in is None:
                if self._allowed():
                    off = "signing in here is off ([api] sign_in_token)"
                    self._json(HTTPStatus.NOT_FOUND, {"error": off})
                return False
            who = self._who()
            if who == "sign-in":
                return True
            if who == "token":
                refused = "this token cannot sign accounts in: use the sign-in token"
                self._json(HTTPStatus.FORBIDDEN, {"error": refused})
            else:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "the sign-in token is needed"})
            return False

        def _sign_in(self, step: Callable[[], dict[str, Any]]) -> None:
            try:
                answer = step()
            except SignInRefused as refused:
                self._json(HTTPStatus(refused.status), {"error": str(refused)})
                return
            self._json(HTTPStatus.OK, answer)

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


def _on(views: Views) -> WebSignIn:
    assert views.sign_in is not None  # noqa: S101 — checked by `_signing_allowed`
    return views.sign_in


def _field(body: bytes, name: str) -> str | None:
    """The text `name` of a JSON body, or None."""
    try:
        asked = json.loads(body or b"null")
    except ValueError:
        return None
    value = asked.get(name) if isinstance(asked, dict) else None
    return value if isinstance(value, str) else None
