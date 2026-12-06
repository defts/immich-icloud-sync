"""The daemon's loop: a pass at start, then on schedule, on request, and weekly in full (D13)."""

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from immich_icloud_sync.daemon.schedule import Weekly


@dataclass(frozen=True)
class Request:
    full: bool


class Trigger:
    """Asks the daemon for a pass, or to stop. A request during a pass queues exactly one more."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._request: Request | None = None
        self.stopped = False

    def ask(self, *, full: bool = False) -> None:
        with self._changed:
            earlier = self._request.full if self._request else False
            self._request = Request(full=full or earlier)
            self._changed.notify_all()

    def stop(self) -> None:
        with self._changed:
            self.stopped = True
            self._changed.notify_all()

    def wait(self, seconds: float) -> Request | None:
        """The request made, at once or within `seconds`; None when the time ran out or on stop."""
        with self._changed:
            self._changed.wait_for(lambda: self._request is not None or self.stopped, seconds)
            request, self._request = self._request, None
            return None if self.stopped else request


class Daemon:
    def __init__(
        self,
        *,
        run: Callable[[bool, str], None],
        interval: timedelta,
        weekly: Weekly | None,
        trigger: Trigger,
        now: Callable[[], datetime],
    ) -> None:
        self._run = run
        self._interval = interval
        self._weekly = weekly
        self._trigger = trigger
        self._now = now
        self.next_pass: datetime | None = None
        self.next_full: datetime | None = None
        self.running = False

    def serve(self) -> None:
        """Run passes until the trigger says stop. `run(full, reason)` does one pass."""
        self.next_pass = self._now()
        self.next_full = self._weekly.next_after(self._now()) if self._weekly else None
        while not self._trigger.stopped:
            due = min(moment for moment in (self.next_pass, self.next_full) if moment)
            request = self._trigger.wait(max(0.0, (due - self._now()).total_seconds()))
            if self._trigger.stopped:
                return
            now = self._now()
            weekly = self.next_full is not None and now >= self.next_full
            if request is None and not weekly and now < self.next_pass:
                continue
            reason = "request" if request else "weekly" if weekly else "schedule"
            self.running = True
            try:
                self._run(weekly or (request is not None and request.full), reason)
            finally:
                self.running = False
            self.next_pass = self._now() + self._interval
            if weekly and self._weekly is not None:
                self.next_full = self._weekly.next_after(self._now())
