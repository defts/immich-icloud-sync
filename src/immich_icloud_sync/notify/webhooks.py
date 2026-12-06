"""Webhooks: an event posted as JSON to the URLs that asked for it (D15).

`session_expired` goes out for an account that has to sign in again, `run_failed` for a pass
that could not read an account for another reason, failed a photo, or could not run,
`brake_engaged` while the brake holds deletions. Each goes out
at once, then at most once a day while the problem lasts, whatever the number of passes or
processes; once it is over, the next one goes out at once again. A webhook that cannot be reached
is told, never raised: the sync goes on without it.
"""

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Protocol

import httpx

from immich_icloud_sync import PROGRAM
from immich_icloud_sync.config.model import Event, Notify
from immich_icloud_sync.sync.report import AccountPass

QUIET = timedelta(days=1)  # between two warnings about the same problem
TIMEOUT = 10.0

type Post = Callable[[str, dict[str, object]], None]


class Warnings(Protocol):
    """When each problem was last told; the state keeps it."""

    def last_warning(self, subject: str) -> datetime | None: ...

    def record_warning(self, subject: str, *, at: datetime) -> None: ...

    def forget_warning(self, subject: str) -> None: ...


def poster(transport: httpx.BaseTransport | None = None) -> Post:
    """Posts a body as JSON; `transport` stands in for the network in tests."""

    def post(url: str, body: dict[str, object]) -> None:
        with httpx.Client(transport=transport, timeout=TIMEOUT) as client:
            client.post(url, json=body).raise_for_status()

    return post


class Notifier:
    def __init__(
        self,
        hooks: Sequence[Notify],
        *,
        warnings: Warnings,
        now: Callable[[], datetime],
        tell: Callable[[str], None],
        post: Post,
    ) -> None:
        self._hooks = hooks
        self._warnings = warnings
        self._now = now
        self._tell = tell
        self._post = post

    def after_pass(self, passes: Sequence[AccountPass], *, failure: str | None = None) -> None:
        """Send what a pass calls for. `failure` says why it could not run, if it could not."""
        for account in passes:
            subject = f"session_expired:{account.account}"
            if account.sign_in:
                message = f"{account.unavailable}: sign in with `{PROGRAM} auth {account.account}`"
                self._warn(subject, "session_expired", account.account, message)
            elif account.unavailable is None:
                self._warnings.forget_warning(subject)
        problems = [
            f"{account.account}: {account.unavailable}"
            for account in passes
            if account.unavailable and not account.sign_in
        ]
        problems += [
            f"{account.account}, {library.plan.library.kind} library: {len(library.failed)} "
            "photos failed"
            for account in passes
            for library in account.libraries
            if library.failed
        ]
        problems += [
            f"{account.account}, {library.plan.library.kind} library: {library.unpublished} "
            "photos not published"
            for account in passes
            for library in account.libraries
            if library.unpublished
        ]
        if failure is not None or problems:
            message = "; ".join([failure] if failure else problems)
            self._warn("run_failed", "run_failed", None, message)
        else:
            self._warnings.forget_warning("run_failed")
        held = [
            kept
            for account in passes
            for library in account.libraries
            for kept in library.kept
            if kept.by_brake
        ]
        if held:
            message = (
                f"{len(held)} photos deleted in Photos wait: accept their deletion with "
                f"`{PROGRAM} accept-deletions`"
            )
            self._warn("brake_engaged", "brake_engaged", None, message)
        elif failure is None:
            self._warnings.forget_warning("brake_engaged")

    def _warn(self, subject: str, event: Event, account: str | None, message: str) -> None:
        """Send an event, unless the same problem was told less than a day ago.

        A problem no webhook could be told of is told again at the next pass.
        """
        now, last = self._now(), self._warnings.last_warning(subject)
        if (last is None or now - last >= QUIET) and self._send(event, account, message):
            self._warnings.record_warning(subject, at=now)

    def _send(self, event: Event, account: str | None, message: str) -> bool:
        """Post an event to the webhooks that asked for it; whether one at least received it."""
        body: dict[str, object] = {
            "event": event,
            "account": account,
            "at": self._now().isoformat(),
            "message": message,
        }
        hooks = [hook for hook in self._hooks if event in hook.events]
        delivered = not hooks
        for hook in hooks:
            try:
                self._post(hook.url, body)
            except httpx.HTTPError as error:
                self._tell(f"  webhook {hook} not reached: {type(error).__name__}")
            else:
                delivered = True
        return delivered
