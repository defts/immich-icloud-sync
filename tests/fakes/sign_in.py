"""Stand-ins for the steps of signing in to iCloud: a sign-in that succeeds marks its session
directory, as the real one does."""

import threading
from datetime import UTC, datetime
from pathlib import Path

from immich_icloud_sync.icloud.session import (
    CODE_ATTEMPTS,
    SIGNED_IN,
    Entered,
    PasswordRefused,
    PendingSignIn,
    SignInFailed,
)


def mark(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / SIGNED_IN).write_text(datetime.now(UTC).isoformat())


class Pending(PendingSignIn):
    """A sign-in that accepts `good`, or fails as told. A refused code spends the challenge when
    `single_use`, as pyicloud's trusted-device one. Asking for a code waits for `allowed`, as
    Apple waits for the person's device, and fails with `ask_failure` if there is one."""

    def __init__(
        self,
        good: str = "123456",
        *,
        failure: SignInFailed | None = None,
        ask_failure: SignInFailed | None = None,
        single_use: bool = False,
    ) -> None:
        super().__init__(None, Path(), Path())
        self.good, self.failure, self.ask_failure = good, failure, ask_failure
        self.single_use = single_use
        self.tried: list[str] = []
        self.asks = 0
        self.allowed = threading.Event()
        self.allowed.set()
        self.directory: Path | None = None

    def ask(self) -> str:
        self.allowed.wait(10)
        self.asks += 1
        if self.ask_failure is not None:
            self.closed = True
            raise self.ask_failure
        return "Apple sent a code on your Apple devices."

    def enter(self, code: str) -> Entered:
        self.tried.append(code)
        if self.failure:
            self.closed = True
            raise self.failure
        if code != self.good:
            if len(self.tried) == CODE_ATTEMPTS:
                self.closed = True
                raise SignInFailed(f"the code was refused {CODE_ATTEMPTS} times")
            return "spent" if self.single_use else "refused"
        if self.directory is not None:
            mark(self.directory)
        self.closed = True
        return "signed in"

    def close(self) -> None:
        self.closed = True


class Apple:
    """Stands in for `begin_sign_in`: the password `good` is accepted, unless Apple fails with
    `failure`."""

    def __init__(
        self,
        pending: Pending | None = None,
        good: str = "secret",
        failure: SignInFailed | None = None,
    ) -> None:
        self.pending, self.good, self.failure = pending, good, failure
        self.begun: list[tuple[str, Path, str]] = []

    def __call__(self, apple_id: str, directory: Path, password: str) -> PendingSignIn | None:
        self.begun.append((apple_id, directory, password))
        if self.failure is not None:
            raise self.failure
        if password != self.good:
            raise PasswordRefused("Apple refused the Apple ID or the password")
        if self.pending is None:
            mark(directory)
        else:
            self.pending.directory = directory
        return self.pending
