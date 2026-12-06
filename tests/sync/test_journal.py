from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from immich_icloud_sync.config.model import Notify
from immich_icloud_sync.immich.errors import ImmichUnreachable
from immich_icloud_sync.immich.preflight import ServerProblems
from immich_icloud_sync.notify.webhooks import Notifier
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.journal import journaled
from immich_icloud_sync.sync.report import AccountPass

NOW = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
HOOK = Notify(url="https://hooks.example.com/x", events=("run_failed",))


@pytest.fixture
def state(tmp_path: Path) -> Iterator[StateStore]:
    with StateStore.open(tmp_path / "state.db") as opened:
        yield opened


def journal(state: StateStore, attempt: object, sent: list[dict[str, object]]) -> list[AccountPass]:
    notifier = Notifier(
        [HOOK], warnings=state, now=lambda: NOW, tell=print, post=lambda _, body: sent.append(body)
    )
    return journaled(
        attempt,  # type: ignore[arg-type]
        state=state,
        notifier=notifier,
        full=True,
        reason="request",
        now=lambda: NOW,
    )


def test_a_pass_is_journaled_with_its_summary(state: StateStore) -> None:
    sent: list[dict[str, object]] = []

    passes = journal(state, lambda: [AccountPass("alice")], sent)

    [run] = state.runs()
    assert passes == [AccountPass("alice")]
    assert (run.full, run.reason, run.outcome, run.finished_at) == (True, "request", "ok", NOW)
    assert run.summary == {
        "accounts": [{"account": "alice", "unavailable": None, "sign_in": False, "libraries": []}]
    }
    assert sent == []


def test_a_failed_pass_is_journaled_and_told(state: StateStore) -> None:
    sent: list[dict[str, object]] = []

    journal(state, lambda: [AccountPass("bob", unavailable="gone")], sent)

    assert state.runs()[0].outcome == "failed"
    assert [body["message"] for body in sent] == ["bob: gone"]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            ServerProblems(["account bob: its API key lacks asset.upload", "x"]),
            "account bob: its API key lacks asset.upload; x",
        ),
        (
            ImmichUnreachable("cannot reach Immich at http://immich.test"),
            "cannot reach Immich at http://immich.test",
        ),
    ],
)
def test_a_pass_immich_stops_is_an_error(state: StateStore, error: Exception, message: str) -> None:
    sent: list[dict[str, object]] = []

    def attempt() -> list[AccountPass]:
        raise error

    with pytest.raises(type(error)):
        journal(state, attempt, sent)

    [run] = state.runs()
    assert (run.outcome, run.summary) == ("error", {"error": message})
    assert [body["message"] for body in sent] == [message]


def test_a_pass_stopped_by_hand_has_no_end(state: StateStore) -> None:
    def attempt() -> list[AccountPass]:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        journal(state, attempt, [])

    [run] = state.runs()
    assert (run.finished_at, run.outcome) == (None, None)


def test_a_pass_stopped_by_anything_else_is_journaled_and_told(state: StateStore) -> None:
    sent: list[dict[str, object]] = []

    def attempt() -> list[AccountPass]:
        raise OSError("No space left on device")

    with pytest.raises(OSError, match="No space left"):
        journal(state, attempt, sent)

    [run] = state.runs()
    assert (run.outcome, run.summary) == ("error", {"error": "OSError: No space left on device"})
    assert [body["message"] for body in sent] == ["OSError: No space left on device"]
