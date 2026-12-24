"""Keeping a pass and a sign-in from the status page off the same account's session (D21).

A pass holds each account it connected until it ends; a sign-in holds its account from the
password until it is signed in or given up. A sign-in is refused while a pass holds the account,
and a pass skips an account whose sign-in waits for its code, as it skips an expired one.
"""

import threading
from collections.abc import Callable

from immich_icloud_sync.config.model import Account
from immich_icloud_sync.icloud.port import ICloudPhotos, SignInNeeded


class SessionGuard:
    """Which accounts a pass reads, and which ones sign in; safe across threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reading: set[str] = set()
        self._signing_in: set[str] = set()

    def connecting(
        self, connect: Callable[[Account], ICloudPhotos]
    ) -> Callable[[Account], ICloudPhotos]:
        """`connect` for a pass: an account signing in is not connected, and counts as one to
        sign in; the others are held until `passed`, unless they fail to connect."""

        def guarded(account: Account) -> ICloudPhotos:
            with self._lock:
                if account.name in self._signing_in:
                    raise SignInNeeded("signing in from the status page")
                self._reading.add(account.name)
            try:
                return connect(account)
            except BaseException:
                with self._lock:  # an account the pass cannot read is free to sign in
                    self._reading.discard(account.name)
                raise

        return guarded

    def passed(self) -> None:
        """The pass is over: its accounts are free."""
        with self._lock:
            self._reading.clear()

    def begin_sign_in(self, account: str) -> bool:
        """Hold `account` for a sign-in; False while a pass reads it."""
        with self._lock:
            if account in self._reading:
                return False
            self._signing_in.add(account)
            return True

    def end_sign_in(self, account: str) -> None:
        with self._lock:
            self._signing_in.discard(account)
