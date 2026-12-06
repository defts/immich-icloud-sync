from datetime import UTC, datetime, timedelta

import httpx
import pytest

from immich_icloud_sync.config.model import Notify
from immich_icloud_sync.notify.webhooks import Notifier, poster
from immich_icloud_sync.rules.deletions import Kept
from immich_icloud_sync.rules.imports import plan_imports
from immich_icloud_sync.sync.report import AccountPass, LibraryPass
from tests.fakes.icloud import ALICE, photo

START = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
EVERYTHING = Notify(url="https://hooks.example.com/abc", events=("session_expired", "run_failed"))
FAILURES = Notify(url="https://other.example.com/x", events=("run_failed",))


class Hooks:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, object]]] = []
        self.told: list[str] = []
        self.moment = START
        self.warned: dict[str, datetime] = {}

    def notifier(self, *hooks: Notify) -> Notifier:
        return Notifier(
            hooks, warnings=self, now=lambda: self.moment, tell=self.told.append, post=self.post
        )

    def last_warning(self, subject: str) -> datetime | None:
        return self.warned.get(subject)

    def record_warning(self, subject: str, *, at: datetime) -> None:
        self.warned[subject] = at

    def forget_warning(self, subject: str) -> None:
        self.warned.pop(subject, None)

    def post(self, url: str, body: dict[str, object]) -> None:
        self.sent.append((url, body))


EXPIRED = AccountPass("bob", unavailable="the iCloud session has expired", sign_in=True)


def test_an_expired_session_is_told_once_a_day() -> None:
    hooks = Hooks()

    hooks.notifier(EVERYTHING).after_pass([EXPIRED])
    hooks.moment += timedelta(hours=23)
    hooks.notifier(EVERYTHING).after_pass([EXPIRED])  # another process: the state remembers
    hooks.moment += timedelta(hours=2)
    hooks.notifier(EVERYTHING).after_pass([EXPIRED])

    expired = [body for _, body in hooks.sent if body["event"] == "session_expired"]
    assert expired == [
        {
            "event": "session_expired",
            "account": "bob",
            "at": "2026-12-06T03:00:00+00:00",
            "message": "the iCloud session has expired: sign in with `immich-icloud-sync auth bob`",
        },
        {
            "event": "session_expired",
            "account": "bob",
            "at": "2026-12-07T04:00:00+00:00",
            "message": "the iCloud session has expired: sign in with `immich-icloud-sync auth bob`",
        },
    ]


def test_a_failed_pass_is_told_to_the_hooks_that_asked() -> None:
    hooks = Hooks()
    plan = plan_imports(ALICE, [photo(1)], {}, owner="alice", skip_hidden=False)
    failed = LibraryPass(plan, "c", failed=((plan.items[0].photo, "why"),))

    hooks.notifier(EVERYTHING, FAILURES).after_pass([AccountPass("alice", (failed,)), EXPIRED])

    failures = [(url, body["message"]) for url, body in hooks.sent if body["event"] == "run_failed"]
    message = "alice, personal library: 1 photos failed"  # bob's session has its own event
    assert failures == [(EVERYTHING.url, message), (FAILURES.url, message)]


def test_an_account_unavailable_for_another_reason_fails_the_pass() -> None:
    hooks = Hooks()

    hooks.notifier(FAILURES).after_pass([AccountPass("bob", unavailable="iCloud is down")])

    assert [body["message"] for _, body in hooks.sent] == ["bob: iCloud is down"]


def test_a_lasting_failure_is_told_once_a_day_and_again_after_a_good_pass() -> None:
    hooks = Hooks()

    def failing() -> None:
        hooks.notifier(FAILURES).after_pass([], failure="cannot reach Immich")

    failing()
    hooks.moment += timedelta(hours=1)
    failing()
    hooks.notifier(FAILURES).after_pass([AccountPass("alice")])
    failing()
    hooks.moment += timedelta(days=1)
    failing()

    assert len(hooks.sent) == 3


def test_a_session_signed_in_again_is_told_at_once_when_it_expires_again() -> None:
    hooks = Hooks()

    hooks.notifier(EVERYTHING).after_pass([EXPIRED])
    hooks.notifier(EVERYTHING).after_pass([AccountPass("bob")])
    hooks.notifier(EVERYTHING).after_pass([EXPIRED])
    hooks.notifier(EVERYTHING).after_pass([], failure="no pass")  # says nothing of bob

    expired = [body for _, body in hooks.sent if body["event"] == "session_expired"]
    assert len(expired) == 2
    assert "session_expired:bob" in hooks.warned


def test_a_pass_that_could_not_run_says_why() -> None:
    hooks = Hooks()

    hooks.notifier(FAILURES).after_pass([], failure="cannot reach Immich")

    assert [body["message"] for _, body in hooks.sent] == ["cannot reach Immich"]


def test_a_good_pass_sends_nothing() -> None:
    hooks = Hooks()

    hooks.notifier(EVERYTHING).after_pass([AccountPass("alice")])

    assert hooks.sent == []


def test_a_webhook_out_of_reach_is_told_without_its_url() -> None:
    hooks = Hooks()

    def unreachable(url: str, body: dict[str, object]) -> None:  # noqa: ARG001
        raise httpx.ConnectError(f"cannot reach {url}")

    notifier = Notifier(
        [FAILURES], warnings=hooks, now=lambda: START, tell=hooks.told.append, post=unreachable
    )
    notifier.after_pass([], failure="no pass")

    assert hooks.told == [
        "  webhook https://other.example.com/… for run_failed not reached: ConnectError"
    ]


def test_a_webhook_is_posted_as_json() -> None:
    received: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(204 if len(received) == 1 else 500)

    post = poster(httpx.MockTransport(answer))
    post("https://hooks.example.com/abc", {"event": "run_failed"})
    with pytest.raises(httpx.HTTPStatusError):
        post("https://hooks.example.com/abc", {"event": "run_failed"})

    request = received[0]
    assert request.headers["content-type"] == "application/json"
    assert request.content == b'{"event":"run_failed"}'


def test_deletions_held_by_the_brake_are_told_until_released() -> None:
    hooks = Hooks()
    plan = plan_imports(ALICE, [], {}, owner="alice", skip_hidden=False)
    why = "held by the brake"
    kept = tuple(Kept(photo(n).key, why, by_brake=True) for n in (1, 2))
    held = LibraryPass(plan, "c", kept=(*kept, Kept(photo(3).key, "delayed")), brake=True)
    everything = Notify(url="https://hooks.example.com/abc", events=("brake_engaged",))

    hooks.notifier(everything).after_pass([AccountPass("alice", (held,))])
    hooks.notifier(everything).after_pass([AccountPass("alice", (LibraryPass(plan, "c"),))])

    assert [body["message"] for _, body in hooks.sent] == [
        "2 photos deleted in Photos wait: accept their deletion with "
        "`immich-icloud-sync accept-deletions`"
    ]
    assert "brake_engaged" not in hooks.warned


def test_a_problem_no_webhook_heard_is_told_again_at_the_next_pass() -> None:
    hooks = Hooks()
    calls: list[str] = []

    def down_once(url: str, body: dict[str, object]) -> None:  # noqa: ARG001
        calls.append(url)
        if len(calls) == 1:
            raise httpx.ConnectError("down")

    for _ in range(3):
        Notifier(
            [FAILURES], warnings=hooks, now=lambda: START, tell=hooks.told.append, post=down_once
        ).after_pass([], failure="no pass")

    assert len(calls) == 2  # missed, then told, then quiet for a day
