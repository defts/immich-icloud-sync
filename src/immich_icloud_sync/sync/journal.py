"""Each pass in the journal of passes, and the webhooks it calls for (design §6, step 7)."""

from collections.abc import Callable
from datetime import datetime

from immich_icloud_sync.immich.errors import ImmichUnreachable
from immich_icloud_sync.immich.preflight import ServerProblems
from immich_icloud_sync.notify.webhooks import Notifier
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.report import AccountPass, outcome, summary


def journaled(
    attempt: Callable[[], list[AccountPass]],
    *,
    state: StateStore,
    notifier: Notifier,
    full: bool,
    reason: str,
    now: Callable[[], datetime],
) -> list[AccountPass]:
    """Run `attempt`, one pass, and journal how it ended.

    A pass that Immich stops, unreachable or not ready, or that anything else stops, is
    journaled as an error, told to the webhooks, and raised again. A pass stopped by hand stays
    in the journal without an end.
    """
    run = state.start_run(full=full, reason=reason, at=now())
    try:
        passes = attempt()
    except (ServerProblems, ImmichUnreachable) as error:
        _failed(state, notifier, run, str(error), now)
        raise
    except Exception as error:
        _failed(state, notifier, run, f"{type(error).__name__}: {error}", now)
        raise
    state.finish_run(run, outcome=outcome(passes), summary=summary(passes), at=now())
    notifier.after_pass(passes)
    return passes


def _failed(
    state: StateStore, notifier: Notifier, run: int, message: str, now: Callable[[], datetime]
) -> None:
    state.finish_run(run, outcome="error", summary={"error": message}, at=now())
    notifier.after_pass([], failure=message)
