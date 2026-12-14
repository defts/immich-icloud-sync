"""`daemon`: passes on schedule, the HTTP API beside them, and signals (design D13).

SIGUSR1 asks for a pass. SIGTERM and SIGINT stop the daemon: between two passes at once, during
one by interrupting it, which the next pass resumes.
"""

import signal
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Any

from immich_icloud_sync.api.server import Api, Views
from immich_icloud_sync.api.sign_in import Begin, WebSignIn
from immich_icloud_sync.api.views import metrics_view, run_view, status_view
from immich_icloud_sync.config.model import Config
from immich_icloud_sync.daemon.guard import SessionGuard
from immich_icloud_sync.daemon.runner import Daemon, Trigger
from immich_icloud_sync.daemon.schedule import format_interval
from immich_icloud_sync.icloud.session import session_directory, signed_in_at
from immich_icloud_sync.state.records import RunRecord
from immich_icloud_sync.state.store import RUNS_KEPT, StateStore

type Signals = Callable[[Trigger, Callable[[], bool]], None]  # the trigger, whether a pass runs
type OnePass = Callable[[bool, str], None]  # full, reason


def install_signals(trigger: Trigger, running: Callable[[], bool]) -> None:
    def stop(number: int, frame: FrameType | None) -> None:  # noqa: ARG001 — a handler's signature
        if running():
            raise KeyboardInterrupt
        trigger.stop()

    def ask(number: int, frame: FrameType | None) -> None:  # noqa: ARG001 — a handler's signature
        trigger.ask()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGUSR1, ask)


def serve(
    config: Config,
    one_pass: OnePass,
    *,
    signals: Signals,
    now: Callable[[], datetime],
    tell: Callable[[str], None],
    begin: Begin,
    guard: SessionGuard,
) -> None:
    """Run passes until a signal stops the daemon; the API answers meanwhile, if it is on.
    With a sign-in token, accounts sign in through it with `begin`, kept off the passes by
    `guard`."""
    trigger = Trigger()
    daemon = Daemon(
        run=one_pass,
        interval=config.schedule.interval,
        weekly=config.schedule.full_scan,
        trigger=trigger,
        now=lambda: now().astimezone(),  # the weekly time is local
    )
    api = sign_in = None
    if config.api.listen is not None:
        token = config.api.token.reveal() if config.api.token else None
        sign_in_token = config.api.sign_in_token
        if sign_in_token is not None:
            accounts = {account.name: account.apple_id for account in config.accounts}
            sign_in = WebSignIn(accounts, config.data_dir, guard=guard, begin=begin, now=now)
        views = _views(config, daemon, sign_in)
        api = Api(
            listen=config.api.listen,
            token=token,
            views=views,
            trigger=trigger,
            sign_in_token=sign_in_token.reveal() if sign_in_token else None,
        )
    signals(trigger, lambda: daemon.running)
    weekly = (
        f"a full read {config.schedule.full_scan}" if config.schedule.full_scan else "no full read"
    )
    tell(f"Daemon started: a pass every {format_interval(config.schedule.interval)}, {weekly}.")
    if api is not None:
        api.start()
        host, port = api.address
        where = f"http://{f'[{host}]' if ':' in host else host}:{port}"
        tell(f"API at {where}" + (", accounts can sign in there" if sign_in else ""))
    try:
        daemon.serve()
    except KeyboardInterrupt:
        tell("Stopped during a pass: the next one resumes where this one stopped.")
    finally:
        if api is not None:
            api.stop()
        if sign_in is not None:
            sign_in.close()
    tell("Daemon stopped.")


def signed_in_by_account(config: Config) -> dict[str, datetime]:
    """When each account last signed in, for those whose session says so."""
    found = {
        account.name: signed_in_at(session_directory(config.data_dir, account.name))
        for account in config.accounts
    }
    return {name: at for name, at in found.items() if at is not None}


def _views(config: Config, daemon: Daemon, sign_in: WebSignIn | None) -> Views:
    """The API's views, each read from the state file when asked, on the API's own thread."""
    state_file = config.state_file

    def runs(limit: int) -> list[RunRecord]:
        with StateStore.reader(state_file) as state:
            return state.runs(limit)

    def status() -> dict[str, Any]:
        with StateStore.reader(state_file) as state:
            return status_view(
                state.runs(RUNS_KEPT),
                running=daemon.running,
                next_pass=daemon.next_pass,
                next_full=daemon.next_full,
                read_at=state.read_at(),
                signed_in=signed_in_by_account(config),
            )

    return Views(
        status=status,
        runs=lambda limit: [run_view(run) for run in runs(limit)],
        metrics=lambda: metrics_view(
            runs(RUNS_KEPT), running=daemon.running, next_pass=daemon.next_pass
        ),
        accept=lambda: _accept(state_file),
        sign_in=sign_in,
    )


def _accept(state_file: Path) -> int:
    with StateStore.open(state_file) as state:
        return state.accept_deletions()
