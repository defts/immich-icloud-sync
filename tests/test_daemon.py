"""The `daemon`, `status` and `trigger` commands, and the journal every pass leaves."""

import json
import os
import signal
import socket
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from immich_icloud_sync.daemon.runner import Request, Trigger
from immich_icloud_sync.daemon.service import install_signals
from immich_icloud_sync.icloud.model import Changes, Library
from immich_icloud_sync.state.store import StateStore
from tests.fakes.command import CONFIG, run_command
from tests.fakes.daemon import BOB, KEYS, daemon, finished, free_port, icloud, wait_for
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import assets_server, server
from tests.fakes.sign_in import Apple, Pending

HOOK = '\n[[notify]]\nurl = "https://hooks.example.com/abc"\n'


def test_the_daemon_runs_a_pass_at_start_then_on_request_and_shows_them(tmp_path: Path) -> None:
    port = free_port()
    config = CONFIG + f'\n[api]\nlisten = "127.0.0.1:{port}"\n'
    seen: dict[str, Any] = {}

    def script(trigger: Trigger) -> None:  # noqa: ARG001
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as api:
            wait_for(lambda: finished(tmp_path) == 1)
            seen["sync"] = api.post("/api/v1/sync", json={"full": True}).json()
            wait_for(lambda: finished(tmp_path) == 2)
            seen["status"] = api.get("/api/v1/status").json()
            seen["runs"] = api.get("/api/v1/runs").json()
            seen["metrics"] = api.get("/metrics").text

    result = daemon(tmp_path, script, config=config)

    assert (result.code, result.err) == (0, "")
    lines = result.out.splitlines()
    assert lines[:2] == [
        "Daemon started: a pass every 15m, a full read Sun 03:30.",
        f"API at http://127.0.0.1:{port}",
    ]
    assert [line.split(", ", 1)[1] for line in lines if line.startswith("Pass at ")] == [
        "schedule",
        "request, full",
    ]
    assert "alice, personal library: 1 imported" in lines
    assert lines[-1] == "Daemon stopped."
    assert seen["sync"] == {"queued": True, "full": True}
    assert seen["status"]["last_run"]["reason"] == "request"
    assert seen["status"]["last_run"]["outcome"] == "ok"
    assert [a["readable"] for a in seen["status"]["accounts"]] == [True, True]
    assert seen["status"]["next_pass"] is not None
    assert [run["reason"] for run in seen["runs"]] == ["request", "schedule"]
    assert "immich_icloud_sync_last_run_ok 1\n" in seen["metrics"]


def test_a_pass_immich_stops_is_told_and_the_daemon_goes_on(tmp_path: Path) -> None:
    config = CONFIG + '\n[api]\nlisten = "off"\n'
    refusing = server({"secret-alice": "alice"})  # bob's key is unknown

    result = daemon(
        tmp_path,
        lambda _: wait_for(lambda: finished(tmp_path) == 1),
        config=config,
        transport=refusing.transport,
    )

    assert result.code == 0
    assert "API at" not in result.out
    assert "error: account bob: Immich answered 401 to GET /users/me: Invalid API key" in (
        result.out.splitlines()
    )
    with StateStore.reader(tmp_path / "data" / "state.db") as state:
        assert state.runs()[0].outcome == "error"


def test_a_daemon_stopped_during_a_pass_says_the_next_one_resumes(tmp_path: Path) -> None:
    class Interrupted(FakeICloud):
        def changes(self, library: Library, cursor: str | None) -> Changes:  # noqa: ARG002
            raise KeyboardInterrupt

    accounts = {"alice": Interrupted({ALICE: []}), "bob": FakeICloud({BOB: []})}
    config = CONFIG + '\n[api]\nlisten = "off"\n'

    def started() -> bool:
        with StateStore.reader(tmp_path / "data" / "state.db") as state:
            return bool(state.runs())

    result = daemon(tmp_path, lambda _: wait_for(started), config=config, accounts=accounts)

    assert result.code == 0
    assert result.out.splitlines()[-2:] == [
        "Stopped during a pass: the next one resumes where this one stopped.",
        "Daemon stopped.",
    ]
    with StateStore.reader(tmp_path / "data" / "state.db") as state:
        assert state.runs()[0].finished_at is None


def test_an_api_that_cannot_listen_stops_the_daemon(tmp_path: Path) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        config = CONFIG + f'\n[api]\nlisten = "127.0.0.1:{port}"\n'

        result = daemon(tmp_path, lambda _: None, config=config)

    assert result.code == 1
    assert result.err.startswith(f"error: the API cannot listen on 127.0.0.1:{port}: ")


def test_the_api_on_ipv6_is_shown_with_brackets(tmp_path: Path) -> None:
    config = CONFIG + f'\n[api]\nlisten = "[::1]:{free_port()}"\n'

    result = daemon(tmp_path, lambda _: wait_for(lambda: finished(tmp_path) == 1), config=config)

    assert result.out.splitlines()[1].startswith("API at http://[::1]:")


def test_signals_ask_for_a_pass_or_stop_the_daemon() -> None:
    handled = (signal.SIGUSR1, signal.SIGTERM, signal.SIGINT)
    previous = {number: signal.getsignal(number) for number in handled}
    trigger, running = Trigger(), [False]
    try:
        install_signals(trigger, lambda: running[0])

        os.kill(os.getpid(), signal.SIGUSR1)
        assert trigger.wait(1) == Request(full=False)

        running[0] = True
        with pytest.raises(KeyboardInterrupt):  # noqa: PT012 — the signal lands after the kill
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)

        running[0] = False
        os.kill(os.getpid(), signal.SIGINT)
        assert trigger.wait(1) is None
        assert trigger.stopped
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def test_a_run_is_journaled_and_a_failure_goes_to_the_webhooks(tmp_path: Path) -> None:
    immich = assets_server(KEYS)
    hooks: list[dict[str, Any]] = []

    def hook(request: httpx.Request) -> httpx.Response:
        hooks.append(json.loads(request.content))
        return httpx.Response(204)

    immich.routes["POST", "/abc"] = hook
    accounts = {"alice": FakeICloud({ALICE: [photo(1)]})}  # bob has no session

    result = run_command(
        tmp_path, ["run"], config=CONFIG + HOOK, icloud=accounts, transport=immich.transport
    )

    assert result.code == 1
    with StateStore.reader(tmp_path / "data" / "state.db") as state:
        [run] = state.runs()
    assert (run.reason, run.full, run.outcome) == ("command", False, "failed")
    assert [(body["event"], body["account"]) for body in hooks] == [("session_expired", "bob")]


def test_status_shows_the_journal(tmp_path: Path) -> None:
    run_command(tmp_path, ["run"], icloud=icloud(), transport=assets_server(KEYS).transport)

    result = run_command(tmp_path, ["status"])

    assert (result.code, result.err) == (0, "")
    lines = result.out.splitlines()
    assert lines[0].startswith("Last pass: ")
    assert lines[0].endswith(", command, ok, 1 imported")
    assert lines[1:3] == ["  alice: read", "  bob: read"]


def test_status_fails_when_the_last_pass_did(tmp_path: Path) -> None:
    accounts = {"alice": FakeICloud({ALICE: []})}
    run_command(tmp_path, ["run"], icloud=accounts, transport=assets_server(KEYS).transport)

    result = run_command(tmp_path, ["status"])

    assert result.code == 1
    assert "  bob: never read: no iCloud session yet; sign in with " in result.out


def test_status_before_any_pass_is_explained(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["status"])

    assert result.code == 1
    assert result.err.endswith("does not exist: no pass has run yet\n")


def daemon_api(answer: int, asked: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(answer, json={"queued": True})

    return httpx.MockTransport(handle)


def test_trigger_asks_the_daemon_for_a_pass(tmp_path: Path) -> None:
    asked: list[httpx.Request] = []

    result = run_command(tmp_path, ["trigger", "--full"], transport=daemon_api(202, asked))

    assert (result.code, result.out) == (0, "A full pass is queued.\n")
    [request] = asked
    assert str(request.url) == "http://127.0.0.1:8787/api/v1/sync"
    assert json.loads(request.content) == {"full": True}
    assert "authorization" not in request.headers


@pytest.mark.parametrize(
    ("listen", "url"),
    [
        ("0.0.0.0:9000", "http://127.0.0.1:9000/api/v1/sync"),
        ("[::]:9000", "http://[::1]:9000/api/v1/sync"),
        ("[fd00::2]:9000", "http://[fd00::2]:9000/api/v1/sync"),
    ],
)
def test_trigger_reaches_a_daemon_listening_everywhere_with_its_token(
    tmp_path: Path, listen: str, url: str
) -> None:
    (tmp_path / "api.token").write_text("api-secret\n")
    config = CONFIG + f'\n[api]\nlisten = "{listen}"\ntoken_file = "api.token"\n'
    asked: list[httpx.Request] = []

    result = run_command(tmp_path, ["trigger"], config=config, transport=daemon_api(202, asked))

    assert (result.code, result.out) == (0, "A pass is queued.\n")
    assert str(asked[0].url) == url
    assert asked[0].headers["authorization"] == "Bearer api-secret"


def test_trigger_without_the_api_says_to_send_a_signal(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["trigger"], config=CONFIG + '\n[api]\nlisten = "off"\n')

    assert (result.code, result.err) == (
        2,
        "error: the API is off ([api] listen): send SIGUSR1 to the daemon instead\n",
    )


def test_trigger_refused_or_unanswered_is_explained(tmp_path: Path) -> None:
    refused = run_command(tmp_path, ["trigger"], transport=daemon_api(401, []))

    def unanswered(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    silent = run_command(tmp_path, ["trigger"], transport=httpx.MockTransport(unanswered))

    url = "http://127.0.0.1:8787/api/v1/sync"
    assert (refused.code, refused.err) == (1, f"error: the daemon answered 401 at {url}\n")
    assert (silent.code, silent.err) == (
        1,
        f"error: no daemon answers at {url}: is it running? (ConnectError)\n",
    )


def test_check_shows_the_daemon_settings(tmp_path: Path) -> None:
    (tmp_path / "api.token").write_text("api-secret\n")
    config = CONFIG + HOOK + '\n[api]\nlisten = "[::]:9000"\ntoken_file = "api.token"\n'
    config += '\n[schedule]\ninterval = "1h"\nfull_scan = "off"\n'

    result = run_command(tmp_path, ["check"], config=config, transport=server(KEYS).transport)

    lines = result.out.splitlines()
    assert "  schedule.interval              1h" in lines
    assert "  schedule.full_scan             off" in lines
    assert "  api.listen                     [::]:9000" in lines
    assert f"  api.token                      from file {tmp_path / 'api.token'}" in lines
    assert (
        "  notify: https://hooks.example.com/… for session_expired, run_failed, brake_engaged"
        in lines
    )
    assert "api-secret" not in result.out


def test_check_shows_an_api_turned_off(tmp_path: Path) -> None:
    config = CONFIG + '\n[api]\nlisten = "off"\n'

    result = run_command(tmp_path, ["check"], config=config, transport=server(KEYS).transport)

    assert "  api.listen                     off" in result.out.splitlines()


TRASH = CONFIG + '\n[deletions]\nmode = "trash"\npersonal_delay = "1s"\n'


def trash_server() -> Any:
    immich = assets_server(KEYS)
    immich.routes["GET", "/api/api-keys/me"] = httpx.Response(200, json={"permissions": ["all"]})
    immich.routes["GET", "/api/server/features"] = httpx.Response(200, json={"trash": True})
    immich.routes["GET", "/api/server/config"] = httpx.Response(200, json={"trashDays": 30})
    return immich


def test_a_run_with_deletions_on_trashes_a_photo_deleted_in_photos(tmp_path: Path) -> None:
    immich = trash_server()
    accounts = icloud()
    run_command(tmp_path, ["run"], config=TRASH, icloud=accounts, transport=immich.transport)
    accounts["alice"].delete(photo(1))

    first = run_command(
        tmp_path, ["run"], config=TRASH, icloud=accounts, transport=immich.transport
    )

    assert first.code == 0
    assert "alice, personal library: 0 imported" in first.out  # the delay is not over yet
    with StateStore.open(tmp_path / "data" / "state.db") as state:
        assert len(state.pending_deletions()) == 1


def test_deletions_held_by_the_brake_are_accepted_by_hand(tmp_path: Path) -> None:
    with StateStore.open(tmp_path / "data" / "state.db") as state:
        state.start_import(photo(1).key, owner="alice")
        state.note_deletions(ALICE, ["R0001"], at=photo(1).taken_at)
        state.hold_deletions([photo(1).key])

    result = run_command(tmp_path, ["accept-deletions"], config=TRASH)

    assert (result.code, result.out) == (
        0,
        "1 deletions accepted: the next pass moves them to the trash.\n",
    )


def test_accepting_deletions_while_they_are_off_is_refused(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["accept-deletions"])

    assert (result.code, result.err) == (
        2,
        "error: deletions are off ([deletions] mode): there is nothing to accept\n",
    )


def test_the_daemon_accepts_deletions_through_its_api(tmp_path: Path) -> None:
    port = free_port()
    config = TRASH + f'\n[api]\nlisten = "127.0.0.1:{port}"\n'
    seen: dict[str, Any] = {}

    def script(trigger: Trigger) -> None:  # noqa: ARG001
        wait_for(lambda: finished(tmp_path) == 1)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}") as api:
            seen["accepted"] = api.post("/api/v1/deletions/accept").json()

    daemon(tmp_path, script, config=config, transport=trash_server().transport)

    assert seen["accepted"] == {"accepted": 0}


def test_a_pass_stopped_by_something_unexpected_is_told_and_the_daemon_goes_on(
    tmp_path: Path,
) -> None:
    class Broken(FakeICloud):
        def changes(self, library: Library, cursor: str | None) -> Changes:  # noqa: ARG002
            raise OSError("No space left on device")

    accounts = {"alice": Broken({ALICE: []}), "bob": FakeICloud({BOB: []})}
    config = CONFIG + '\n[api]\nlisten = "off"\n'

    result = daemon(
        tmp_path,
        lambda _: wait_for(lambda: finished(tmp_path) == 1),
        config=config,
        accounts=accounts,
    )

    assert result.code == 0
    assert "error: OSError: No space left on device" in result.out.splitlines()


def test_an_account_signs_in_from_the_api_and_waits_for_the_next_pass(tmp_path: Path) -> None:
    port = free_port()
    (tmp_path / "api.token").write_text("api-secret\n")
    (tmp_path / "sign-in.token").write_text("sign-in-secret\n")
    config = CONFIG + (
        f'\n[api]\nlisten = "127.0.0.1:{port}"\ntoken_file = "api.token"\n'
        'sign_in_token_file = "sign-in.token"\n'
    )
    seen: dict[str, Any] = {}

    def script(trigger: Trigger) -> None:  # noqa: ARG001
        wait_for(lambda: finished(tmp_path) == 1)
        bearer = {"Authorization": "Bearer sign-in-secret"}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=bearer) as api:
            seen["before"] = api.get("/api/v1/status").json()
            seen["answer"] = api.post(
                "/api/v1/accounts/bob/sign-in", json={"password": "secret"}
            ).json()
            seen["after"] = api.get("/api/v1/status").json()

    apple = Apple()
    result = daemon(
        tmp_path, script, config=config, accounts={"alice": icloud()["alice"]}, begin=apple
    )

    assert result.out.splitlines()[1] == (
        f"API at http://127.0.0.1:{port}, accounts can sign in there"
    )
    assert seen["before"]["can_sign_in"]
    assert seen["answer"] == {"account": "bob", "signed_in": True}
    assert apple.begun == [("bob@example.com", tmp_path / "data" / "sessions" / "bob", "secret")]
    bob = seen["after"]["accounts"][1]
    assert (bob["account"], bob["readable"], bob["sign_in"]) == ("bob", False, False)
    assert bob["signed_in"] is not None
    assert "bob@example.com" not in json.dumps(seen)  # no Apple ID in the API
    assert finished(tmp_path) == 1  # signing in asks for no pass


def test_a_sign_in_waiting_when_the_daemon_stops_is_given_up(tmp_path: Path) -> None:
    port = free_port()
    (tmp_path / "sign-in.token").write_text("sign-in-secret\n")
    config = CONFIG + (
        f'\n[api]\nlisten = "127.0.0.1:{port}"\nsign_in_token_file = "sign-in.token"\n'
    )
    pending = Pending()

    def script(trigger: Trigger) -> None:  # noqa: ARG001
        wait_for(lambda: finished(tmp_path) == 1)
        bearer = {"Authorization": "Bearer sign-in-secret"}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=bearer) as api:
            api.post("/api/v1/accounts/bob/sign-in", json={"password": "secret"})

    daemon(tmp_path, script, config=config, begin=Apple(pending))

    assert pending.closed
