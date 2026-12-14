"""Signing accounts in to iCloud from the status page, with the sign-in token (D21).

The steps of `auth`, split in requests: the password, then the two-factor code. Between them the
sign-in waits in memory, ten minutes at most, in a session directory of its own; the password is
handed to Apple and never kept. Asking Apple for a code can wait until the person allows the
sign-in on a device, so it runs on its own thread, and each request answers at once. A sign-in
ends, with its connection to Apple's trusted-device bridge, once signed in, refused, given up,
replaced by a new password, out of time, or when the daemon stops. Refused passwords hold an
account back for a while, so the API cannot be used to guess one. A pass and a sign-in never share
an account (`SessionGuard`).
"""

import math
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from immich_icloud_sync.daemon.guard import SessionGuard
from immich_icloud_sync.icloud.session import (
    PasswordRefused,
    PendingSignIn,
    SignInFailed,
    session_directory,
)

WAIT_FOR_CODE = timedelta(minutes=10)
WAIT_FOR_ASKING = 1  # seconds a code waits for the request of the code it answers
PASSWORD_ATTEMPTS = 3
HOLD_BACK = timedelta(minutes=15)
ALLOW = "allow the sign-in on one of your Apple devices to see the code"
NOT_YET = (
    "Apple has not sent the code yet: allow the sign-in on one of your Apple devices, or wait "
    "for a text message"
)
REFUSED = "Apple refused the code; try again"
SPENT = "Apple refused the code: a new one is asked for"  # F26; `progress` says where it comes
NONE_WAITS = "no sign-in waits for a code: give the password first"
BUSY = "a pass reads this account: try again in a minute"

type Begin = Callable[[str, Path, str], PendingSignIn | None]  # Apple ID, session, password
type Later = Callable[[float, Callable[[], None]], Callable[[], None]]  # seconds, call; cancel


class SignInRefused(Exception):
    """The request cannot go on; `status` is the HTTP status that says why."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def later(seconds: float, call: Callable[[], None]) -> Callable[[], None]:
    """Run `call` on a thread of its own after `seconds`; what it returns cancels it."""
    timer = threading.Timer(seconds, call)
    timer.daemon = True
    timer.start()
    return timer.cancel


@dataclass
class _Waiting:
    pending: PendingSignIn
    until: datetime
    asking: threading.Thread | None = None
    failure: SignInFailed | None = None
    message: str | None = None  # where the code comes, once Apple sent it
    cancel_timer: Callable[[], None] = field(default=lambda: None)

    def ask(self) -> None:
        """Ask Apple for a code on a thread of its own: it can wait for the person's device."""
        self.message = None

        def run() -> None:
            try:
                self.message = self.pending.ask()
            except SignInFailed as error:
                self.failure = error

        self.asking = threading.Thread(target=run, daemon=True)
        self.asking.start()

    def asked(self) -> None:
        """Wait a moment for the code to be asked for; raise what went wrong."""
        assert self.asking is not None  # noqa: S101 — `ask` runs as soon as the sign-in waits
        self.asking.join(WAIT_FOR_ASKING)
        if self.asking.is_alive():  # 425: too early, the sign-in still waits for its code
            raise SignInRefused(425, NOT_YET)
        if self.failure is not None:
            raise SignInRefused(400, str(self.failure))


@dataclass
class _Failures:
    count: int
    until: datetime


class WebSignIn:
    """The sign-ins in progress, one per account; safe to call from the API's threads."""

    def __init__(
        self,
        accounts: Mapping[str, str],
        data_dir: Path,
        *,
        guard: SessionGuard,
        begin: Begin,
        now: Callable[[], datetime],
        after: Later = later,
    ) -> None:
        """`accounts` maps each account to its Apple ID, from the configuration."""
        self._accounts = dict(accounts)
        self._data_dir = data_dir
        self._guard = guard
        self._begin = begin
        self._now = now
        self._after = after
        self._waiting: dict[str, _Waiting] = {}
        self._failures: dict[str, _Failures] = {}
        self._locks = {name: threading.Lock() for name in self._accounts}

    def password(self, account: str, password: str) -> dict[str, Any]:
        """The first step: Apple checks the password, then asks for a code or keeps the
        session."""
        self._known(account)
        if not password:
            raise SignInRefused(400, "the password is empty")
        with self._locks[account]:
            now = self._now()
            failures = self._failures.get(account)
            if failures and failures.count >= PASSWORD_ATTEMPTS and now < failures.until:
                minutes = math.ceil((failures.until - now) / timedelta(minutes=1))
                unit = "minute" if minutes == 1 else "minutes"
                raise SignInRefused(
                    429, f"too many refused passwords: try again in {minutes} {unit}"
                )
            self._end(account)  # a new password replaces a sign-in that waits
            if not self._guard.begin_sign_in(account):
                raise SignInRefused(409, BUSY)
            try:
                directory = session_directory(self._data_dir, account)
                pending = self._begin(self._accounts[account], directory, password)
            except PasswordRefused as error:
                self._guard.end_sign_in(account)
                self._refused(account, now)
                raise SignInRefused(400, str(error)) from None
            except SignInFailed as error:
                self._guard.end_sign_in(account)
                raise SignInRefused(400, str(error)) from None
            self._failures.pop(account, None)
            if pending is None:
                self._guard.end_sign_in(account)
                return {"account": account, "signed_in": True}
            waiting = _Waiting(pending, now + WAIT_FOR_CODE)
            waiting.ask()
            self._waiting[account] = waiting
            waiting.cancel_timer = self._after(
                WAIT_FOR_CODE.total_seconds(), lambda: self._expire(account, waiting)
            )
        message = f"Apple accepted the password: {ALLOW}."
        return {"account": account, "signed_in": False, "message": message}

    def progress(self, account: str) -> dict[str, Any]:
        """Where the sign-in that waits for a code stands: whether Apple is still asked for the
        code (it waits for the person's device), where the code comes, or what went wrong."""
        self._known(account)
        with self._locks[account]:
            waiting = self._current(account)
            asking = waiting.asking is not None and waiting.asking.is_alive()
            failure = str(waiting.failure) if waiting.failure is not None else None
            message = waiting.message
            if failure is not None:
                self._end(account)
        return {"account": account, "asking": asking, "message": message, "error": failure}

    def code(self, account: str, code: str) -> dict[str, Any]:
        """The second step: the two-factor code of the sign-in that waits for it."""
        self._known(account)
        given = code.replace(" ", "").strip()
        if not given:
            raise SignInRefused(400, "the code is empty")  # counts as no attempt
        with self._locks[account]:
            waiting = self._current(account)
            try:
                waiting.asked()
                entered = waiting.pending.enter(given)
            except SignInRefused as refused:
                if refused.status != 425:  # noqa: PLR2004 — too early: it still waits
                    self._end(account)
                raise
            except SignInFailed as error:
                self._end(account)
                raise SignInRefused(400, str(error)) from None
            if entered == "spent":
                waiting.ask()
                raise SignInRefused(422, SPENT)
            if entered == "refused":
                raise SignInRefused(422, REFUSED)
            self._end(account)
        return {"account": account, "signed_in": True}

    def cancel(self, account: str) -> dict[str, Any]:
        """Give up the sign-in that waits, if one does."""
        self._known(account)
        with self._locks[account]:
            self._end(account)
        return {"account": account, "signed_in": False}

    def close(self) -> None:
        """Give up every sign-in that waits: the daemon stops."""
        for account, lock in self._locks.items():
            with lock:
                self._end(account)

    def _current(self, account: str) -> _Waiting:
        waiting = self._waiting.get(account)
        if waiting is None or self._now() >= waiting.until:
            self._end(account)
            raise SignInRefused(409, NONE_WAITS)
        return waiting

    def _expire(self, account: str, waiting: _Waiting) -> None:
        with self._locks[account]:
            if self._waiting.get(account) is waiting:
                self._end(account)

    def _end(self, account: str) -> None:
        """End the account's sign-in, if one waits; called under the account's lock."""
        waiting = self._waiting.pop(account, None)
        if waiting is None:
            return
        waiting.cancel_timer()
        waiting.pending.close()
        self._guard.end_sign_in(account)

    def _known(self, account: str) -> None:
        if account not in self._accounts:
            raise SignInRefused(404, "no such account")

    def _refused(self, account: str, now: datetime) -> None:
        failures = self._failures.get(account)
        count = failures.count + 1 if failures and now < failures.until else 1
        self._failures[account] = _Failures(count, now + HOLD_BACK)
