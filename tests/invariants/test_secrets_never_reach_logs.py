"""Design §8.8: secrets never reach logs, API responses or webhooks.

The secrets are the Immich API keys, the API's tokens, the Apple password given to sign in from
the API, and the path and query of a webhook's URL, where services keep theirs. What the commands
print, what the daemon's API answers, what the journal keeps and what webhooks carry are checked.
That iCloud's errors are told without their URLs is checked in `tests/icloud/test_session.py`.
"""

import json
from pathlib import Path

import httpx

from immich_icloud_sync.config.load import load_config
from immich_icloud_sync.daemon.runner import Trigger
from immich_icloud_sync.icloud.model import Library
from immich_icloud_sync.state.store import StateStore
from tests.fakes.command import BOB_KEY, CONFIG, SECRETS, Person, Result, run_command
from tests.fakes.daemon import daemon, finished, free_port, wait_for
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import assets_server, server
from tests.fakes.sign_in import Apple, Pending

ALICE_KEY = SECRETS["KEY_ALICE"]
KEYS = {ALICE_KEY: "alice", BOB_KEY: "bob"}


def assert_no_secret(result: Result) -> None:
    for secret in (ALICE_KEY, BOB_KEY):
        assert secret not in result.out
        assert secret not in result.err


def test_check_shows_where_secrets_come_from_but_not_their_value(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["check"], transport=server(KEYS).transport)

    assert "Immich API key from environment variable KEY_ALICE" in result.out
    assert_no_secret(result)


def test_a_dry_run_prints_no_secret(tmp_path: Path) -> None:
    icloud = {"alice": FakeICloud({ALICE: [photo(1)]})}

    result = run_command(
        tmp_path, ["run", "--dry-run"], icloud=icloud, transport=server(KEYS).transport
    )

    assert result.code == 1  # bob has no iCloud session
    assert_no_secret(result)


def test_a_run_prints_no_secret(tmp_path: Path) -> None:
    bob = Library("personal", "bob")
    icloud = {"alice": FakeICloud({ALICE: [photo(1)]}), "bob": FakeICloud({bob: []})}

    result = run_command(tmp_path, ["run"], icloud=icloud, transport=assets_server(KEYS).transport)

    assert result.code == 0
    assert_no_secret(result)


def test_signing_in_never_shows_the_apple_password(tmp_path: Path) -> None:
    person = Person(codes=["123456"])

    result = run_command(tmp_path, ["auth", "alice"], person=person)

    assert result.code == 0
    assert "apple-password" not in result.out + result.err


def test_a_refused_key_is_not_repeated(tmp_path: Path) -> None:
    result = run_command(tmp_path, ["check"], transport=server({}).transport)

    assert "Invalid API key" in result.err
    assert_no_secret(result)


def test_a_secret_written_in_the_configuration_is_not_repeated(tmp_path: Path) -> None:
    config = CONFIG.replace('immich_api_key_env = "KEY_ALICE"', f'immich_api_key = "{ALICE_KEY}"')

    result = run_command(tmp_path, ["check"], config=config)

    assert result.code == 2
    assert "secrets never go in the configuration file" in result.err
    assert_no_secret(result)


def test_the_configuration_masks_its_secrets(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        CONFIG + '\n[import]\nsince = "1 year"\n[shared_library]\ntarget = "album:Family"\n'
    )
    (tmp_path / "bob.key").write_text(BOB_KEY)

    config = load_config(tmp_path / "config.toml", SECRETS)

    for text in (repr(config), str(config), config.model_dump_json()):
        assert ALICE_KEY not in text
        assert BOB_KEY not in text


HOOK_SECRET = "hook-path-secret"
API_TOKEN = "api-token-secret"


def test_the_daemon_api_the_journal_and_webhooks_carry_no_secret(tmp_path: Path) -> None:
    port = free_port()
    (tmp_path / "api.token").write_text(API_TOKEN + "\n")
    config = CONFIG + (
        f'\n[api]\nlisten = "127.0.0.1:{port}"\ntoken_file = "api.token"\n'
        f'\n[[notify]]\nurl = "https://hooks.example.com/{HOOK_SECRET}?key={HOOK_SECRET}"\n'
    )
    immich = assets_server(KEYS)
    sent: list[bytes] = []

    def hook(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(204)

    immich.routes["POST", f"/{HOOK_SECRET}"] = hook
    seen: list[str] = []

    def script(trigger: Trigger) -> None:  # noqa: ARG001
        wait_for(lambda: finished(tmp_path) == 1)
        headers = {"Authorization": f"Bearer {API_TOKEN}"}
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=headers) as api:
            seen.extend(
                api.get(path).text for path in ("/api/v1/status", "/api/v1/runs", "/metrics")
            )

    accounts = {"alice": FakeICloud({ALICE: [photo(1)]})}  # bob cannot be read: a webhook goes
    result = daemon(tmp_path, script, config=config, transport=immich.transport, accounts=accounts)

    with StateStore.reader(tmp_path / "data" / "state.db") as state:
        journal = json.dumps([run.summary for run in state.runs()])
    assert sent, "the expired session was told"
    assert len(seen) == 3
    for text in (result.out, result.err, journal, *seen, *(body.decode() for body in sent)):
        for secret in (ALICE_KEY, BOB_KEY, API_TOKEN, HOOK_SECRET):
            assert secret not in text


def test_a_password_given_to_sign_in_is_never_answered_nor_printed(tmp_path: Path) -> None:
    password = "apple-password-42"
    apple = Apple(Pending(), good=password)
    port = free_port()
    (tmp_path / "sign-in.token").write_text("sign-in-secret\n")
    config = CONFIG + (
        f'\n[api]\nlisten = "127.0.0.1:{port}"\nsign_in_token_file = "sign-in.token"\n'
    )
    answers: list[str] = []

    def script(trigger: Trigger) -> None:  # noqa: ARG001
        wait_for(lambda: finished(tmp_path) == 1)
        bearer = {"Authorization": "Bearer sign-in-secret"}
        path = "/api/v1/accounts/bob/sign-in"
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=bearer) as api:
            for given in ("wrong", password):
                answers.append(api.post(path, json={"password": given}).text)
            answers.append(api.get(path).text)
            answers.append(api.post(f"{path}/code", json={"code": "1"}).text)
            answers.append(api.get("/api/v1/status").text)
            answers.append(api.delete(path).text)

    result = daemon(tmp_path, script, config=config, begin=apple)

    assert len(answers) == 6
    for text in (*answers, result.out, result.err):
        assert password not in text
        assert "sign-in-secret" not in text
