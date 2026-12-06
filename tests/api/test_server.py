import socket
from collections.abc import Iterator

import httpx
import pytest

from immich_icloud_sync.api.server import Api, ListenFailed, Views
from immich_icloud_sync.daemon.runner import Request, Trigger

VIEWS = Views(
    status=lambda: {"running": False},
    runs=lambda limit: [{"id": n} for n in range(limit)],
    metrics=lambda: "immich_icloud_sync_up 1\n",
    accept=lambda: 3,
)


def serve(token: str | None) -> Iterator[tuple[httpx.Client, Trigger]]:
    trigger = Trigger()
    api = Api(listen=("127.0.0.1", 0), token=token, views=VIEWS, trigger=trigger)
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
    assert client.get("/api/v1/status").json() == {"running": False}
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
    assert client.get("/api/v1/status", headers=bearer).json() == {"running": False}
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
