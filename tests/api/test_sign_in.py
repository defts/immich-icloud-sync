import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from immich_icloud_sync.api.sign_in import (
    ALLOW,
    BUSY,
    NONE_WAITS,
    NOT_YET,
    REFUSED,
    SPENT,
    SignInRefused,
    WebSignIn,
    later,
)
from immich_icloud_sync.daemon.guard import SessionGuard
from immich_icloud_sync.icloud.port import ICloudUnavailable, SignInNeeded
from immich_icloud_sync.icloud.session import SignInFailed, session_directory, signed_in_at
from tests.fakes.config import account
from tests.fakes.icloud import FakeICloud
from tests.fakes.sign_in import Apple, Pending, mark

START = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
APPLE_ID = "alice@example.com"


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


class Timers:
    """Stands in for `later`: what is due runs when the test says so."""

    def __init__(self) -> None:
        self.due: list[tuple[float, Callable[[], None]]] = []
        self.cancelled = 0

    def __call__(self, seconds: float, call: Callable[[], None]) -> Callable[[], None]:
        self.due.append((seconds, call))

        def cancel() -> None:
            self.cancelled += 1

        return cancel


def web(
    data_dir: Path,
    apple: Apple,
    clock: Clock | None = None,
    guard: SessionGuard | None = None,
    timers: Timers | None = None,
) -> WebSignIn:
    return WebSignIn(
        {"alice": APPLE_ID},
        data_dir,
        guard=guard or SessionGuard(),
        begin=apple,
        now=clock or Clock(),
        after=timers or Timers(),
    )


def signed_in(data_dir: Path) -> bool:
    return signed_in_at(session_directory(data_dir, "alice")) is not None


def refused(call: object, *args: str) -> tuple[int, str]:
    assert callable(call)
    with pytest.raises(SignInRefused) as error:
        call(*args)
    return error.value.status, str(error.value)


def test_a_password_alone_signs_in_a_session_apple_trusts(tmp_path: Path) -> None:
    apple = Apple()
    sign_in = web(tmp_path, apple)

    answer = sign_in.password("alice", "secret")

    assert answer == {"account": "alice", "signed_in": True}
    assert apple.begun == [(APPLE_ID, tmp_path / "sessions" / "alice", "secret")]
    assert signed_in(tmp_path)


def test_a_sign_in_waits_for_its_code_then_signs_in(tmp_path: Path) -> None:
    sign_in = web(tmp_path, Apple(pending := Pending()))

    first = sign_in.password("alice", "secret")
    waiting = signed_in(tmp_path)
    second = sign_in.code("alice", "123 456")

    assert first == {
        "account": "alice",
        "signed_in": False,
        "message": f"Apple accepted the password: {ALLOW}.",
    }
    assert not waiting
    assert second == {"account": "alice", "signed_in": True}
    assert pending.tried == ["123456"]
    assert signed_in(tmp_path)
    assert refused(sign_in.code, "alice", "123456") == (409, NONE_WAITS)


def test_a_refused_code_is_given_again_three_times_in_all(tmp_path: Path) -> None:
    sign_in = web(tmp_path, Apple(pending := Pending()))
    sign_in.password("alice", "secret")

    first = refused(sign_in.code, "alice", "000000")
    second = refused(sign_in.code, "alice", "111111")
    third = refused(sign_in.code, "alice", "222222")

    assert first == second == (422, REFUSED)
    assert pending.asks == 1  # a plain refusal asks for no new code
    assert third == (400, "the code was refused 3 times")
    assert refused(sign_in.code, "alice", "123456")[0] == 409
    assert not signed_in(tmp_path)


def test_a_spent_challenge_asks_apple_for_a_new_code(tmp_path: Path) -> None:
    sign_in = web(tmp_path, Apple(pending := Pending(single_use=True)))
    sign_in.password("alice", "secret")

    spent = refused(sign_in.code, "alice", "000000")
    signed = sign_in.code("alice", "123456")

    assert spent == (422, SPENT)
    assert pending.asks == 2  # pyicloud's challenge is single-use (F26)
    assert signed["signed_in"]


def test_an_empty_code_counts_as_no_attempt(tmp_path: Path) -> None:
    sign_in = web(tmp_path, Apple(pending := Pending()))
    sign_in.password("alice", "secret")

    empty = refused(sign_in.code, "alice", " ")

    assert empty == (400, "the code is empty")
    assert pending.tried == []
    assert sign_in.code("alice", "123456")["signed_in"]


def test_a_code_that_fails_the_sign_in_ends_it(tmp_path: Path) -> None:
    pending = Pending(failure=SignInFailed("Apple did not trust the session"))
    sign_in = web(tmp_path, Apple(pending))
    sign_in.password("alice", "secret")

    assert refused(sign_in.code, "alice", "123456") == (400, "Apple did not trust the session")
    assert refused(sign_in.code, "alice", "123456")[0] == 409


def test_a_sign_in_ends_after_ten_minutes(tmp_path: Path) -> None:
    clock, timers = Clock(), Timers()
    sign_in = web(tmp_path, Apple(pending := Pending()), clock, timers=timers)
    sign_in.password("alice", "secret")

    [(seconds, expire)] = timers.due
    expire()

    assert seconds == 600
    assert pending.closed
    assert refused(sign_in.code, "alice", "123456") == (409, NONE_WAITS)


def test_a_code_past_its_time_is_refused_before_the_timer(tmp_path: Path) -> None:
    clock = Clock()
    sign_in = web(tmp_path, Apple(pending := Pending()), clock)
    sign_in.password("alice", "secret")

    clock.now += timedelta(minutes=10)

    assert refused(sign_in.code, "alice", "123456") == (409, NONE_WAITS)
    assert pending.closed


def test_an_ended_sign_in_leaves_the_timer_nothing_to_do(tmp_path: Path) -> None:
    timers = Timers()
    sign_in = web(tmp_path, Apple(first := Pending()), timers=timers)
    sign_in.password("alice", "secret")
    sign_in.code("alice", "123456")
    sign_in.password("alice", "secret")  # first's timer, run late, ends no other sign-in

    timers.due[0][1]()

    assert first.closed
    assert sign_in.code("alice", "123456")["signed_in"]


def test_a_new_password_gives_up_the_sign_in_that_waits(tmp_path: Path) -> None:
    first, second = Pending(), Pending()
    apple = Apple(first)
    timers = Timers()
    sign_in = web(tmp_path, apple, timers=timers)
    sign_in.password("alice", "secret")

    apple.pending = second
    sign_in.password("alice", "secret")
    sign_in.code("alice", "123456")

    assert first.closed
    assert (first.tried, second.tried) == ([], ["123456"])
    assert timers.cancelled >= 1


def test_a_sign_in_is_given_up_on_request(tmp_path: Path) -> None:
    guard = SessionGuard()
    sign_in = web(tmp_path, Apple(pending := Pending()), guard=guard)
    sign_in.password("alice", "secret")

    answer = sign_in.cancel("alice")

    assert answer == {"account": "alice", "signed_in": False}
    assert pending.closed
    assert refused(sign_in.code, "alice", "123456")[0] == 409
    assert guard.begin_sign_in("alice")  # nothing holds the account any more


def test_closing_gives_up_every_sign_in(tmp_path: Path) -> None:
    sign_in = web(tmp_path, Apple(pending := Pending()))
    sign_in.password("alice", "secret")

    sign_in.close()

    assert pending.closed


def test_refused_passwords_hold_the_account_back_for_a_while(tmp_path: Path) -> None:
    clock = Clock()
    apple = Apple()
    sign_in = web(tmp_path, apple, clock)

    tries = [refused(sign_in.password, "alice", "wrong") for _ in range(3)]
    held = refused(sign_in.password, "alice", "secret")
    clock.now += timedelta(minutes=10, seconds=30)
    still = refused(sign_in.password, "alice", "secret")
    clock.now += timedelta(minutes=4)
    last = refused(sign_in.password, "alice", "secret")
    clock.now += timedelta(minutes=1)
    later_on = sign_in.password("alice", "secret")

    assert tries == [(400, "Apple refused the Apple ID or the password")] * 3
    assert held == (429, "too many refused passwords: try again in 15 minutes")
    assert still == (429, "too many refused passwords: try again in 5 minutes")
    assert last == (429, "too many refused passwords: try again in 1 minute")
    assert len(apple.begun) == 3 + 1
    assert later_on["signed_in"]


def test_only_refused_passwords_hold_the_account_back(tmp_path: Path) -> None:
    apple = Apple(failure=SignInFailed("iCloud cannot be reached (ConnectionError)"))
    sign_in = web(tmp_path, apple)

    tries = [refused(sign_in.password, "alice", "secret") for _ in range(4)]
    apple.failure = None

    assert tries == [(400, "iCloud cannot be reached (ConnectionError)")] * 4
    assert sign_in.password("alice", "secret")["signed_in"]


def test_refusals_long_ago_do_not_add_up(tmp_path: Path) -> None:
    clock = Clock()
    sign_in = web(tmp_path, Apple(), clock)

    for _ in range(2):
        refused(sign_in.password, "alice", "wrong")
    clock.now += timedelta(minutes=15)
    refused(sign_in.password, "alice", "wrong")

    assert sign_in.password("alice", "secret")["signed_in"]


def test_an_empty_password_is_refused_without_asking_apple(tmp_path: Path) -> None:
    apple = Apple()
    sign_in = web(tmp_path, apple)

    assert refused(sign_in.password, "alice", "") == (400, "the password is empty")
    assert apple.begun == []


@pytest.mark.parametrize("step", ["password", "code", "progress", "cancel"])
def test_an_account_of_another_configuration_is_not_found(tmp_path: Path, step: str) -> None:
    sign_in = web(tmp_path, Apple())
    args = ("mallory",) if step in ("progress", "cancel") else ("mallory", "secret")

    assert refused(getattr(sign_in, step), *args) == (404, "no such account")


def test_a_sign_in_waits_while_a_pass_reads_the_account(tmp_path: Path) -> None:
    guard = SessionGuard()
    apple = Apple()
    sign_in = web(tmp_path, apple, guard=guard)
    guard.connecting(lambda _: FakeICloud({}))(account("alice"))

    busy = refused(sign_in.password, "alice", "secret")
    guard.passed()

    assert busy == (409, BUSY)
    assert apple.begun == []
    assert sign_in.password("alice", "secret")["signed_in"]


@pytest.mark.parametrize(
    "failure",
    [SignInNeeded("no iCloud session yet"), ICloudUnavailable("iCloud cannot be reached")],
)
def test_an_account_a_pass_cannot_connect_is_free_to_sign_in(
    tmp_path: Path, failure: Exception
) -> None:
    guard = SessionGuard()
    sign_in = web(tmp_path, Apple(), guard=guard)

    def connect(_: object) -> FakeICloud:
        raise failure

    with pytest.raises(type(failure)):
        guard.connecting(connect)(account("alice"))

    assert sign_in.password("alice", "secret")["signed_in"]  # while the pass goes on


def test_a_pass_skips_an_account_that_waits_for_its_code(tmp_path: Path) -> None:
    guard = SessionGuard()
    sign_in = web(tmp_path, Apple(Pending()), guard=guard)
    icloud = FakeICloud({})
    connect = guard.connecting(lambda _: icloud)
    sign_in.password("alice", "secret")

    with pytest.raises(SignInNeeded, match="signing in from the status page"):
        connect(account("alice"))
    sign_in.code("alice", "123456")

    assert connect(account("alice")) is icloud


def test_an_account_waiting_for_apple_holds_no_other_back(tmp_path: Path) -> None:
    checking, answer = threading.Event(), threading.Event()

    def begin(apple_id: str, directory: Path, _password: str) -> None:
        if apple_id == APPLE_ID:  # Apple takes its time with alice's password
            checking.set()
            answer.wait(10)
        mark(directory)

    sign_in = WebSignIn(
        {"alice": APPLE_ID, "bob": "bob@example.com"},
        tmp_path,
        guard=SessionGuard(),
        begin=begin,
        now=Clock(),
        after=Timers(),
    )
    alice = threading.Thread(target=sign_in.password, args=("alice", "secret"))
    alice.start()
    checking.wait(10)

    bob = sign_in.password("bob", "secret")
    still_waiting = alice.is_alive()
    answer.set()
    alice.join()

    assert bob["signed_in"]
    assert still_waiting


def test_a_code_is_asked_for_in_the_background_and_its_progress_shown(tmp_path: Path) -> None:
    pending = Pending()
    pending.allowed.clear()  # the person has not allowed the sign-in on a device yet
    sign_in = web(tmp_path, Apple(pending))

    sign_in.password("alice", "secret")
    asking = sign_in.progress("alice")
    pending.allowed.set()
    sign_in._waiting["alice"].asking.join()  # type: ignore[union-attr]
    asked = sign_in.progress("alice")

    assert asking == {"account": "alice", "asking": True, "message": None, "error": None}
    assert asked == {
        "account": "alice",
        "asking": False,
        "message": "Apple sent a code on your Apple devices.",
        "error": None,
    }


def test_a_code_apple_could_not_send_ends_the_sign_in(tmp_path: Path) -> None:
    failure = SignInFailed("Apple sent no code (ConnectionError): wait a few minutes")
    sign_in = web(tmp_path, Apple(Pending(ask_failure=failure)))
    sign_in.password("alice", "secret")
    sign_in._waiting["alice"].asking.join()  # type: ignore[union-attr]

    progress = sign_in.progress("alice")

    assert progress["error"] == str(failure)
    assert refused(sign_in.progress, "alice")[0] == 409


def test_a_code_apple_could_not_send_is_told_to_the_code_too(tmp_path: Path) -> None:
    failure = SignInFailed("Apple sent no code (ConnectionError): wait a few minutes")
    sign_in = web(tmp_path, Apple(Pending(ask_failure=failure)))
    sign_in.password("alice", "secret")

    assert refused(sign_in.code, "alice", "123456") == (400, str(failure))
    assert refused(sign_in.code, "alice", "123456")[0] == 409


def test_a_code_given_before_the_device_allowed_the_sign_in_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("immich_icloud_sync.api.sign_in.WAIT_FOR_ASKING", 0.01)
    pending = Pending()
    pending.allowed.clear()
    sign_in = web(tmp_path, Apple(pending))
    sign_in.password("alice", "secret")

    early = refused(sign_in.code, "alice", "123456")
    pending.allowed.set()

    assert early == (425, NOT_YET)
    assert sign_in.code("alice", "123456")["signed_in"]  # the sign-in still waits


def test_no_progress_without_a_sign_in_waiting(tmp_path: Path) -> None:
    assert refused(web(tmp_path, Apple()).progress, "alice") == (409, NONE_WAITS)


def test_later_runs_a_call_after_a_while_unless_cancelled() -> None:
    ran = threading.Event()
    cancelled = threading.Event()

    later(0.01, ran.set)
    later(0.01, cancelled.set)()

    assert ran.wait(5)
    assert not cancelled.wait(0.1)
