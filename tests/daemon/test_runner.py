import threading
from datetime import UTC, datetime, timedelta

from immich_icloud_sync.daemon.runner import Daemon, Request, Trigger
from immich_icloud_sync.daemon.schedule import Weekly

MONDAY = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


class Clock:
    def __init__(self) -> None:
        self.moment = MONDAY

    def now(self) -> datetime:
        return self.moment


class Scripted(Trigger):
    """Lets time pass instead of waiting, and makes the requests it was given at those times."""

    def __init__(
        self, clock: Clock, *, requests: dict[int, Request] | None = None, waits: int
    ) -> None:
        super().__init__()
        self.clock = clock
        self.requests = requests or {}
        self.waits_left = waits
        self.waited: list[float] = []

    def wait(self, seconds: float) -> Request | None:
        self.waited.append(seconds)
        self.waits_left -= 1
        if self.waits_left < 0:
            self.stop()
            return None
        request = self.requests.get(len(self.waited))
        if request is None:
            self.clock.moment += timedelta(seconds=seconds)
        return request


def daemon(
    trigger: Scripted, weekly: Weekly | None = None
) -> tuple[Daemon, list[tuple[bool, str]]]:
    passes: list[tuple[bool, str]] = []

    def run(full: bool, reason: str) -> None:  # noqa: FBT001 — the daemon's own signature
        passes.append((full, reason))
        trigger.clock.moment += timedelta(minutes=2)  # a pass takes time

    return Daemon(
        run=run, interval=QUARTER, weekly=weekly, trigger=trigger, now=trigger.clock.now
    ), passes


def test_a_pass_runs_at_start_then_every_interval_after_the_last() -> None:
    trigger = Scripted(Clock(), waits=3)
    looping, passes = daemon(trigger)

    looping.serve()

    assert passes == [(False, "schedule")] * 3
    assert trigger.waited == [0.0, 900.0, 900.0, 900.0]


def test_a_request_runs_a_pass_at_once() -> None:
    trigger = Scripted(Clock(), requests={2: Request(full=True)}, waits=2)
    looping, passes = daemon(trigger)

    looping.serve()

    assert passes == [(False, "schedule"), (True, "request")]


def test_a_full_pass_runs_weekly() -> None:
    clock = Clock()
    trigger = Scripted(clock, waits=2)
    looping, passes = daemon(trigger, Weekly(0, 12, 10))

    looping.serve()

    assert passes == [(False, "schedule"), (True, "weekly")]
    assert looping.next_full == datetime(2026, 12, 14, 12, 10, tzinfo=UTC)


def test_the_daemon_says_when_the_next_passes_are() -> None:
    trigger = Scripted(Clock(), waits=1)
    looping, _ = daemon(trigger, Weekly(6, 3, 30))

    looping.serve()

    assert looping.next_pass == MONDAY + timedelta(minutes=17)
    assert looping.next_full == datetime(2026, 12, 13, 3, 30, tzinfo=UTC)
    assert not looping.running


def test_a_request_during_a_pass_queues_exactly_one_more() -> None:
    trigger = Trigger()
    trigger.ask()
    trigger.ask(full=True)
    trigger.ask()

    assert trigger.wait(0) == Request(full=True)
    assert trigger.wait(0) is None


def test_stopping_wakes_the_wait_and_ends_the_loop() -> None:
    trigger = Trigger()
    threading.Timer(0.05, trigger.stop).start()

    assert trigger.wait(30) is None
    assert trigger.stopped


def test_a_wait_cut_short_waits_again() -> None:
    class Early(Scripted):
        def wait(self, seconds: float) -> Request | None:
            if len(self.waited) == 1:  # the second wait ends at once, with nothing asked
                self.waited.append(seconds)
                return None
            return super().wait(seconds)

    trigger = Early(Clock(), waits=2)
    looping, passes = daemon(trigger)

    looping.serve()

    assert passes == [(False, "schedule"), (False, "schedule")]
    assert trigger.waited == [0.0, 900.0, 900.0, 900.0]


def test_a_stop_during_a_pass_ends_the_loop_after_it() -> None:
    trigger = Trigger()
    passes: list[str] = []

    def run(full: bool, reason: str) -> None:  # noqa: FBT001, ARG001
        passes.append(reason)
        trigger.stop()

    Daemon(run=run, interval=QUARTER, weekly=None, trigger=trigger, now=lambda: MONDAY).serve()

    assert passes == ["schedule"]
