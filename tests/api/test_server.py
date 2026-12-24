import base64
import hashlib
import re
import socket
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from immich_icloud_sync.api.server import Api, ListenFailed, Views
from immich_icloud_sync.api.sign_in import WebSignIn
from immich_icloud_sync.daemon.guard import SessionGuard
from immich_icloud_sync.daemon.runner import Request, Trigger
from immich_icloud_sync.icloud.session import session_directory, signed_in_at
from tests.fakes.sign_in import Apple, Pending

VIEWS = Views(
    status=lambda: {"running": False},
    runs=lambda limit: [{"id": n} for n in range(limit)],
    metrics=lambda: "immich_icloud_sync_up 1\n",
    accept=lambda: 3,
)


def serve(
    token: str | None, views: Views = VIEWS, sign_in_token: str | None = None
) -> Iterator[tuple[httpx.Client, Trigger]]:
    trigger = Trigger()
    api = Api(
        listen=("127.0.0.1", 0),
        token=token,
        views=views,
        trigger=trigger,
        sign_in_token=sign_in_token,
    )
    api.start()
    host, port = api.address
    with httpx.Client(base_url=f"http://{host}:{port}") as client:
        yield client, trigger
    api.stop()


@pytest.fixture
def open_api() -> Iterator[tuple[httpx.Client, Trigger]]:
    yield from serve(None)


@pytest.fixture
def guarded_api() -> Iterator[tuple[httpx.Client, Trigger]]:
    yield from serve("api-secret")


def test_health_status_runs_and_metrics_are_served(open_api: tuple[httpx.Client, Trigger]) -> None:
    client, _ = open_api

    assert client.get("/healthz").text == "ok\n"
    assert client.get("/api/v1/status").json() == {"running": False, "can_sign_in": False}
    assert client.get("/api/v1/runs?limit=2").json() == [{"id": 0}, {"id": 1}]
    assert len(client.get("/api/v1/runs?limit=999").json()) == 100
    assert len(client.get("/api/v1/runs?limit=x").json()) == 20
    metrics = client.get("/metrics")
    assert metrics.headers["content-type"] == "text/plain; version=0.0.4"
    assert metrics.text == "immich_icloud_sync_up 1\n"


def test_a_pass_can_be_asked_for(open_api: tuple[httpx.Client, Trigger]) -> None:
    client, trigger = open_api

    answer = client.post("/api/v1/sync", json={"full": True})

    assert (answer.status_code, answer.json()) == (202, {"queued": True, "full": True})
    assert trigger.wait(0) == Request(full=True)
    assert client.post("/api/v1/sync").json() == {"queued": True, "full": False}


def test_a_body_that_is_not_json_is_refused(open_api: tuple[httpx.Client, Trigger]) -> None:
    client, trigger = open_api

    assert client.post("/api/v1/sync", content=b"full").status_code == 400
    assert trigger.wait(0) is None


def test_an_unknown_endpoint_is_not_found(open_api: tuple[httpx.Client, Trigger]) -> None:
    client, _ = open_api

    assert client.get("/api/v1/nothing").status_code == 404
    assert client.post("/api/v1/status").status_code == 404


def test_a_token_guards_everything_but_health(guarded_api: tuple[httpx.Client, Trigger]) -> None:
    client, trigger = guarded_api
    bearer = {"Authorization": "Bearer api-secret"}

    assert client.get("/healthz").status_code == 200
    assert client.get("/api/v1/status").status_code == 401
    assert client.post("/api/v1/sync", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert trigger.wait(0) is None
    assert client.get("/api/v1/status", headers=bearer).json() == {
        "running": False,
        "can_sign_in": False,
    }
    assert client.post("/api/v1/sync", headers=bearer).status_code == 202


def test_an_address_in_use_is_explained() -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]

        with pytest.raises(ListenFailed, match=f"the API cannot listen on 127.0.0.1:{port}: "):
            Api(listen=("127.0.0.1", port), token=None, views=VIEWS, trigger=Trigger())


def test_the_api_listens_on_ipv6_too() -> None:
    api = Api(listen=("::1", 0), token=None, views=VIEWS, trigger=Trigger())
    api.start()
    try:
        assert httpx.get(f"http://[::1]:{api.address[1]}/healthz").text == "ok\n"
    finally:
        api.stop()


def test_deletions_held_by_the_brake_can_be_accepted(
    open_api: tuple[httpx.Client, Trigger],
) -> None:
    client, _ = open_api

    answer = client.post("/api/v1/deletions/accept")

    assert (answer.status_code, answer.json()) == (200, {"accepted": 3})


@pytest.mark.parametrize("length", ["-1", "many"])
def test_a_strange_content_length_reads_no_body(
    open_api: tuple[httpx.Client, Trigger], length: str
) -> None:
    client, _ = open_api
    host, port = client.base_url.host, client.base_url.port or 80
    request = f"POST /api/v1/sync HTTP/1.1\r\nHost: {host}\r\nContent-Length: {length}\r\n\r\n"

    with socket.create_connection((host, port), timeout=5) as raw:
        raw.sendall(request.encode())
        answer = b"".join(iter(lambda: raw.recv(4096), b"")).decode()  # until the server closes

    assert answer.startswith("HTTP/1.0 202")
    assert answer.endswith('{"queued": true, "full": false}')


def test_the_page_is_served_without_the_token(guarded_api: tuple[httpx.Client, Trigger]) -> None:
    client, _ = guarded_api

    page = client.get("/")

    assert page.status_code == 200
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert "<title>immich-icloud-sync</title>" in page.text
    assert page.headers["referrer-policy"] == "no-referrer"


class _Inline(HTMLParser):
    """The text of the page's script and style, as a browser reads it."""

    def __init__(self) -> None:
        super().__init__()
        self.found: dict[str, str] = {}
        self._in: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        self._in = tag if tag in {"script", "style"} else None

    def handle_endtag(self, tag: str) -> None:  # noqa: ARG002
        self._in = None

    def handle_data(self, data: str) -> None:
        if self._in is not None:
            self.found[self._in] = self.found.get(self._in, "") + data


def test_the_page_runs_only_its_own_script_and_style(
    open_api: tuple[httpx.Client, Trigger],
) -> None:
    client, _ = open_api
    page = client.get("/")
    directives = page.headers["content-security-policy"].split("; ")
    policy = dict(directive.split(" ", 1) for directive in directives)
    inline = _Inline()
    inline.feed(page.text)

    def digest(text: str) -> str:
        return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"

    assert policy["default-src"] == "'none'"
    assert policy["script-src"] == digest(inline.found["script"])
    assert policy["style-src"] == digest(inline.found["style"])
    assert policy["connect-src"] == "'self'"


def test_the_page_asks_only_for_endpoints_the_api_serves(
    open_api: tuple[httpx.Client, Trigger],
) -> None:
    client, _ = open_api

    asked = set(re.findall(r"api/v1/[a-z/]+", client.get("/").text))

    assert asked == {"api/v1/status", "api/v1/runs", "api/v1/sync", "api/v1/accounts/"}
    assert client.get("/api/v1/status").status_code == 200
    assert client.get("/api/v1/runs").status_code == 200
    assert client.post("/api/v1/sync", json={"full": False}).status_code == 202


TOKEN, SIGN_IN_TOKEN = "api-secret", "sign-in-secret"
MAIN = {"Authorization": f"Bearer {TOKEN}"}
SIGNING = {"Authorization": f"Bearer {SIGN_IN_TOKEN}"}


@pytest.fixture
def signing_api(tmp_path: Path) -> Iterator[tuple[httpx.Client, Path]]:
    sign_in = WebSignIn(
        {"alice": "alice@example.com"},
        tmp_path,
        guard=SessionGuard(),
        begin=Apple(Pending()),
        now=lambda: datetime(2026, 12, 6, tzinfo=UTC),
    )
    views = replace(VIEWS, sign_in=sign_in)
    for client, _ in serve(TOKEN, views, SIGN_IN_TOKEN):
        yield client, tmp_path
    sign_in.close()


def signed_in(data_dir: Path) -> bool:
    return signed_in_at(session_directory(data_dir, "alice")) is not None


def test_an_account_signs_in_with_its_password_then_its_code(
    signing_api: tuple[httpx.Client, Path],
) -> None:
    client, data_dir = signing_api

    first = client.post(
        "/api/v1/accounts/alice/sign-in", json={"password": "secret"}, headers=SIGNING
    )
    second = client.post(
        "/api/v1/accounts/alice/sign-in/code", json={"code": "123456"}, headers=SIGNING
    )

    assert (first.status_code, first.json()["signed_in"]) == (200, False)
    assert first.json()["message"].startswith("Apple accepted the password: allow the sign-in")
    assert (second.status_code, second.json()) == (200, {"account": "alice", "signed_in": True})
    assert signed_in(data_dir)


@pytest.mark.parametrize(
    ("headers", "refusal"),
    [
        ({}, (401, "the sign-in token is needed")),
        ({"Authorization": "Bearer wrong"}, (401, "the sign-in token is needed")),
        (MAIN, (403, "this token cannot sign accounts in: use the sign-in token")),
    ],
)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/accounts/alice/sign-in"),
        ("POST", "/api/v1/accounts/alice/sign-in/code"),
        ("GET", "/api/v1/accounts/alice/sign-in"),
        ("DELETE", "/api/v1/accounts/alice/sign-in"),
    ],
)
def test_signing_in_needs_the_sign_in_token(
    signing_api: tuple[httpx.Client, Path],
    method: str,
    path: str,
    headers: dict[str, str],
    refusal: tuple[int, str],
) -> None:
    client, data_dir = signing_api

    answer = client.request(method, path, json={"password": "secret"}, headers=headers)

    assert (answer.status_code, answer.json()) == (refusal[0], {"error": refusal[1]})
    assert not signed_in(data_dir)


def test_the_sign_in_token_does_what_the_token_does(
    signing_api: tuple[httpx.Client, Path],
) -> None:
    client, _ = signing_api

    by_token = client.get("/api/v1/status", headers=MAIN).json()
    by_sign_in_token = client.get("/api/v1/status", headers=SIGNING).json()

    assert (by_token["can_sign_in"], by_sign_in_token["can_sign_in"]) == (False, True)
    assert client.get("/api/v1/runs", headers=SIGNING).status_code == 200
    assert client.post("/api/v1/sync", headers=SIGNING).status_code == 202
    assert client.get("/api/v1/status").status_code == 401


@pytest.mark.parametrize(
    ("path", "body", "status", "error"),
    [
        ("alice/sign-in", {"password": "wrong"}, 400, "Apple refused the Apple ID or the password"),
        ("alice/sign-in", {"code": "123456"}, 400, 'the body needs "password"'),
        ("alice/sign-in", None, 400, 'the body needs "password"'),
        (
            "alice/sign-in/code",
            {"code": "123456"},
            409,
            "no sign-in waits for a code: give the password first",
        ),
        ("alice/sign-in/code", {"code": 123456}, 400, 'the body needs "code"'),
        ("mallory/sign-in", {"password": "secret"}, 404, "no such account"),
    ],
)
def test_a_sign_in_that_cannot_go_on_says_why(
    signing_api: tuple[httpx.Client, Path],
    path: str,
    body: object,
    status: int,
    error: str,
) -> None:
    client, data_dir = signing_api

    answer = client.post(f"/api/v1/accounts/{path}", json=body, headers=SIGNING)

    assert (answer.status_code, answer.json()) == (status, {"error": error})
    assert not signed_in(data_dir)


def test_a_body_that_is_not_json_does_not_sign_in(
    signing_api: tuple[httpx.Client, Path],
) -> None:
    client, _ = signing_api

    answer = client.post("/api/v1/accounts/alice/sign-in", content=b"secret", headers=SIGNING)

    assert answer.status_code == 400


def test_a_sign_in_waiting_for_its_code_says_where_it_stands_and_can_be_given_up(
    signing_api: tuple[httpx.Client, Path],
) -> None:
    client, _ = signing_api
    client.post("/api/v1/accounts/alice/sign-in", json={"password": "secret"}, headers=SIGNING)

    waiting = client.get("/api/v1/accounts/alice/sign-in", headers=SIGNING)
    given_up = client.delete("/api/v1/accounts/alice/sign-in", headers=SIGNING)
    after = client.get("/api/v1/accounts/alice/sign-in", headers=SIGNING)

    assert waiting.status_code == 200
    assert set(waiting.json()) == {"account", "asking", "message", "error"}
    assert given_up.json() == {"account": "alice", "signed_in": False}
    assert after.status_code == 409


def test_only_the_sign_in_endpoint_can_be_deleted(
    signing_api: tuple[httpx.Client, Path],
) -> None:
    client, _ = signing_api

    assert client.delete("/api/v1/status", headers=MAIN).status_code == 404
    assert client.delete("/api/v1/accounts/alice/sign-in/code", headers=MAIN).status_code == 404
    assert client.delete("/api/v1/status").status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/accounts/alice/sign-in"),
        ("POST", "/api/v1/accounts/alice/sign-in/code"),
        ("GET", "/api/v1/accounts/alice/sign-in"),
        ("DELETE", "/api/v1/accounts/alice/sign-in"),
    ],
)
def test_signing_in_is_off_without_a_sign_in_token(
    open_api: tuple[httpx.Client, Trigger], method: str, path: str
) -> None:
    client, _ = open_api

    answer = client.request(method, path, json={"password": "secret"})

    assert (answer.status_code, answer.json()) == (
        404,
        {"error": "signing in here is off ([api] sign_in_token)"},
    )


def test_signing_in_off_still_needs_the_token(guarded_api: tuple[httpx.Client, Trigger]) -> None:
    client, _ = guarded_api

    assert client.get("/api/v1/accounts/alice/sign-in").status_code == 401
