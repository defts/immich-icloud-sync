"""The `immich-icloud-sync` command."""

import argparse
import getpass
import os
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from importlib.metadata import version
from pathlib import Path
from typing import TextIO

import httpx

from immich_icloud_sync import PROGRAM
from immich_icloud_sync.api.server import ListenFailed
from immich_icloud_sync.api.sign_in import Begin
from immich_icloud_sync.api.views import status_text
from immich_icloud_sync.config.load import ConfigError, load_config
from immich_icloud_sync.config.model import Account, Config
from immich_icloud_sync.daemon.guard import SessionGuard
from immich_icloud_sync.daemon.schedule import format_interval
from immich_icloud_sync.daemon.service import (
    Signals,
    install_signals,
    serve,
    signed_in_by_account,
)
from immich_icloud_sync.icloud.adapter import CloudKitPhotos
from immich_icloud_sync.icloud.port import ICloudPhotos
from immich_icloud_sync.icloud.session import (
    Prompts,
    SignInFailed,
    begin_sign_in,
    open_session,
    session_directory,
    sign_in,
)
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichUnreachable
from immich_icloud_sync.immich.preflight import ServerCheck, ServerProblems, check_server
from immich_icloud_sync.notify.webhooks import Notifier, poster
from immich_icloud_sync.state.errors import StateError
from immich_icloud_sync.state.store import RUNS_KEPT, StateStore
from immich_icloud_sync.sync.journal import journaled
from immich_icloud_sync.sync.lock import AlreadyRunning, one_at_a_time
from immich_icloud_sync.sync.one_pass import Connect, plan_pass, read_pass, run_pass
from immich_icloud_sync.sync.options import options_from
from immich_icloud_sync.sync.reconciling import adopt as adopt_found
from immich_icloud_sync.sync.reconciling import compare
from immich_icloud_sync.sync.render import render_plans, render_reconciliation, render_results
from immich_icloud_sync.sync.report import AccountPass, outcome

CONFIG_VARIABLE = "IMMICH_ICLOUD_SYNC_CONFIG"
OK, FAILED, USAGE, INTERRUPTED = 0, 1, 2, 130
FULL = "read every photo again, not only the changed ones"
ANY_ADDRESS = {"0.0.0.0": "127.0.0.1", "::": "::1"}  # noqa: S104 — where to reach a daemon

type ConnectICloud = Callable[[Account, Path], ICloudPhotos]  # an account, the data directory
type SignIn = Callable[[str, Path, Prompts], None]  # an Apple ID, its session directory


@dataclass(frozen=True)
class Context:
    """What the command takes from its surroundings, so that tests can stand in for it."""

    environ: Mapping[str, str]
    out: TextIO
    err: TextIO
    connect_icloud: ConnectICloud
    sign_in: SignIn
    prompts: Prompts
    now: Callable[[], datetime]
    signals: Signals  # how `daemon` hears SIGUSR1, SIGTERM and SIGINT
    transport: httpx.BaseTransport | None = None  # to Immich and webhooks; None for the network
    begin_sign_in: Begin = begin_sign_in  # a sign-in from the daemon's API


def icloud_session(account: Account, data_dir: Path) -> ICloudPhotos:
    """The account's iCloud Photos, through the session `auth` stored."""
    cloudkit = open_session(account.apple_id, session_directory(data_dir, account.name))
    return CloudKitPhotos(account.name, cloudkit)


class Terminal:
    """Prompts on the terminal; the password is read without being shown."""

    def __init__(self, out: TextIO) -> None:
        self._out = out

    def password(self, apple_id: str) -> str:
        return getpass.getpass(f"Apple password of {apple_id} (not stored): ")

    def code(self) -> str:
        return input("Two-factor code: ")

    def tell(self, message: str) -> None:
        self._out.write(f"{message}\n")


def main(argv: Sequence[str] | None = None) -> int:
    context = Context(
        environ=os.environ,
        out=sys.stdout,
        err=sys.stderr,
        connect_icloud=icloud_session,
        sign_in=sign_in,
        prompts=Terminal(sys.stdout),
        now=lambda: datetime.now(UTC),
        signals=install_signals,
    )
    return run(sys.argv[1:] if argv is None else argv, context)


def run(argv: Sequence[str], context: Context) -> int:
    """Run the command line `argv` and return the exit status; failures are explained on `err`."""
    args = _parser().parse_args(argv)
    try:
        return _command(args, context)
    except KeyboardInterrupt:
        if args.command == "auth":
            return _fail(context, INTERRUPTED, "stopped: the session is as it was")
        return _fail(context, INTERRUPTED, "stopped: the next pass resumes where this one stopped")
    except (UsageError, ConfigError) as error:
        return _fail(context, USAGE, str(error))
    except ServerProblems as problems:
        return _fail(context, FAILED, *problems.problems)
    except (StateError, AlreadyRunning, ImmichUnreachable, SignInFailed, ListenFailed) as error:
        return _fail(context, FAILED, str(error))


class UsageError(Exception):
    """The command was not given what it needs."""


def _command(args: argparse.Namespace, context: Context) -> int:
    path = _config_path(args.config, context.environ)
    config = load_config(path, context.environ)
    commands: dict[str, Callable[[], int]] = {
        "check": lambda: _check(path, config, context),
        "auth": lambda: _auth(config, args.account, context),
        "run": lambda: (_dry_run if args.dry_run else _run)(config, context, full=args.full),
        "daemon": lambda: _daemon(config, context),
        "status": lambda: _status(config, context),
        "trigger": lambda: _trigger(config, context, full=args.full),
        "accept-deletions": lambda: _accept_deletions(config, context),
        "reconcile": lambda: _reconcile(config, context, adopt=args.adopt),
    }
    return commands[args.command]()


def _config_path(given: str | None, environ: Mapping[str, str]) -> Path:
    path = given or environ.get(CONFIG_VARIABLE)
    if not path:
        raise UsageError(f"no configuration: pass --config or set {CONFIG_VARIABLE}")
    return Path(path)


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c", "--config", help=f"the configuration file (default: ${CONFIG_VARIABLE})"
    )
    parser = argparse.ArgumentParser(
        prog=PROGRAM, description="One-way sync from iCloud Photos to Immich and Noodle Gallery."
    )
    parser.add_argument("--version", action="version", version=f"{PROGRAM} {version(PROGRAM)}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    commands.add_parser(
        "check",
        parents=[common],
        help="show the configuration and check the Immich server and API keys",
    )
    auth = commands.add_parser(
        "auth", parents=[common], help="sign in to an account's iCloud and keep the session"
    )
    auth.add_argument("account", help="the name of the account in the configuration")
    one_pass = commands.add_parser("run", parents=[common], help="do one pass")
    one_pass.add_argument(
        "--dry-run", action="store_true", help="print what the pass would do, and change nothing"
    )
    one_pass.add_argument("--full", action="store_true", help=FULL)
    commands.add_parser(
        "daemon", parents=[common], help="run passes on schedule, with the HTTP API, until stopped"
    )
    commands.add_parser("status", parents=[common], help="show the last passes and each account")
    trigger = commands.add_parser(
        "trigger", parents=[common], help="ask the running daemon for a pass now"
    )
    trigger.add_argument("--full", action="store_true", help=FULL)
    reconciling = commands.add_parser(
        "reconcile",
        parents=[common],
        help="compare iCloud with Immich without downloading anything, and tell what is missing",
    )
    reconciling.add_argument(
        "--adopt",
        action="store_true",
        help="record the photos Immich holds already as imported, for passes to follow them",
    )
    commands.add_parser(
        "accept-deletions",
        parents=[common],
        help="let the deletions the brake holds go to the trash at the next pass",
    )
    return parser


def _check(path: Path, config: Config, context: Context) -> int:
    _say(context, *_describe_config(path, config))
    check = _ready(config, context)
    _say(context, "", *_describe_server(config, check), "", "Ready.")
    return OK


def _auth(config: Config, name: str, context: Context) -> int:
    account = next((a for a in config.accounts if a.name == name), None)
    if account is None:
        known = ", ".join(a.name for a in config.accounts)
        raise UsageError(f"no account named {name} in the configuration: {known}")
    directory = session_directory(config.data_dir, account.name)
    context.sign_in(account.apple_id, directory, context.prompts)
    _say(context, f"Signed in: the iCloud session of {account.name} is kept in {directory}.")
    return OK


def _dry_run(config: Config, context: Context, *, full: bool) -> int:
    check = _ready(config, context)
    with StateStore.snapshot(config.state_file) as state:
        passes = plan_pass(
            config.accounts,
            _connect(config, context),
            state,
            options_from(config, context.now().astimezone().date(), full=full),
            context.now,
        )
    _say(context, f"Immich {check.version} at {config.immich.url}", "")
    context.out.write(render_plans(passes))
    _say(context, "", "Dry run: nothing was changed.")
    return FAILED if any(p.unavailable for p in passes) else OK


def _run(config: Config, context: Context, *, full: bool) -> int:
    with one_at_a_time(config.data_dir), StateStore.open(config.state_file) as state:
        notifier = _notifier(config, context, state)
        passes = _pass(config, context, state, notifier, full=full, reason="command")
    _say(context, "", *render_results(passes).splitlines())
    return OK if outcome(passes) == "ok" else FAILED


def _daemon(config: Config, context: Context) -> int:
    with one_at_a_time(config.data_dir), StateStore.open(config.state_file) as state:
        notifier = _notifier(config, context, state)
        guard = SessionGuard()  # keeps passes and sign-ins from the API off the same account
        connect = guard.connecting(_connect(config, context))

        def one_pass(full: bool, reason: str) -> None:  # noqa: FBT001 — the daemon's call
            moment = context.now().astimezone()
            _say(context, f"Pass at {moment:%Y-%m-%d %H:%M:%S}, {reason}{', full' if full else ''}")
            try:
                passes = _pass(
                    config, context, state, notifier, full=full, reason=reason, connect=connect
                )
            except (ServerProblems, ImmichUnreachable) as error:
                problems = error.problems if isinstance(error, ServerProblems) else (str(error),)
                _say(context, *(f"error: {problem}" for problem in problems), "")
                return
            except Exception as error:
                _say(context, f"error: {type(error).__name__}: {error}", "")
                return
            finally:
                guard.passed()
            _say(context, "", *render_results(passes).splitlines(), "")

        serve(
            config,
            one_pass,
            signals=context.signals,
            now=context.now,
            tell=partial(_say, context),
            begin=context.begin_sign_in,
            guard=guard,
        )
    return OK


def _pass(
    config: Config,
    context: Context,
    state: StateStore,
    notifier: Notifier,
    *,
    full: bool,
    reason: str,
    connect: Connect | None = None,
) -> list[AccountPass]:
    """One pass, journaled; Immich not ready or out of reach raises."""

    def attempt() -> list[AccountPass]:
        with ExitStack() as stack:
            check = _ready(config, context)
            clients = _clients(config, context, stack)
            workdir = _empty(config.data_dir / "tmp")
            _say(context, f"Immich {check.version} at {config.immich.url}", "")
            return run_pass(
                config.accounts,
                connect or _connect(config, context),
                immich=clients,
                state=state,
                workdir=workdir,
                options=options_from(config, context.now().astimezone().date(), full=full),
                destinations=check.destinations,
                now=context.now,
                tell=partial(_say, context),
            )

    return journaled(
        attempt, state=state, notifier=notifier, full=full, reason=reason, now=context.now
    )


def _notifier(config: Config, context: Context, state: StateStore) -> Notifier:
    return Notifier(
        config.notify,
        warnings=state,
        now=context.now,
        tell=partial(_say, context),
        post=poster(context.transport),
    )


def _status(config: Config, context: Context) -> int:
    with StateStore.reader(config.state_file) as state:
        runs, read_at = state.runs(RUNS_KEPT), state.read_at()
    _say(context, *status_text(runs, read_at=read_at, signed_in=signed_in_by_account(config)))
    finished = [run for run in runs if run.finished_at is not None]
    return OK if finished and finished[0].outcome == "ok" else FAILED


def _reconcile(config: Config, context: Context, *, adopt: bool) -> int:
    with ExitStack() as stack:
        clients = _clients(config, context, stack)
        check = check_server(clients, config.shared_library.target, reading=True)
        _say(context, f"Immich {check.version} at {config.immich.url}", "")
        if adopt:
            stack.enter_context(one_at_a_time(config.data_dir))
            state = stack.enter_context(StateStore.open(config.state_file))
        else:
            state = stack.enter_context(StateStore.snapshot(config.state_file))
        options = options_from(config, context.now().astimezone().date(), full=True)
        photos, passes = read_pass(
            config.accounts,
            _connect(config, context),
            state,
            options,
            tell=partial(_say, context),
        )
        result = compare(photos, clients, state)
        target = config.shared_library.target
        published = str(target) if target.kind != "none" else None
        adopted = adopt_found(result, state, target=published, now=context.now) if adopt else 0
    _say(context, "", *render_reconciliation(result).splitlines())
    unread = [p for p in passes if p.unavailable]
    _say(context, *render_results(unread).splitlines())
    if adopt:
        _say(context, f"Adopted: {adopted}. Passes follow them from now on, without a copy.")
    else:
        _say(context, "Nothing was downloaded, and nothing changed.")
    return FAILED if unread else OK


def _accept_deletions(config: Config, context: Context) -> int:
    if config.deletions.mode == "off":
        raise UsageError("deletions are off ([deletions] mode): there is nothing to accept")
    with StateStore.open(config.state_file) as state:
        count = state.accept_deletions()
    _say(context, f"{count} deletions accepted: the next pass moves them to the trash.")
    return OK


def _trigger(config: Config, context: Context, *, full: bool) -> int:
    if config.api.listen is None:
        raise UsageError("the API is off ([api] listen): send SIGUSR1 to the daemon instead")
    host, port = config.api.listen
    host = ANY_ADDRESS.get(host, host)
    url = f"http://{f'[{host}]' if ':' in host else host}:{port}/api/v1/sync"
    token = config.api.token
    headers = {"Authorization": f"Bearer {token.reveal()}"} if token else {}
    try:
        with httpx.Client(transport=context.transport, timeout=10) as client:
            answer = client.post(url, json={"full": full}, headers=headers)
    except httpx.HTTPError as error:
        message = f"no daemon answers at {url}: is it running? ({type(error).__name__})"
        return _fail(context, FAILED, message)
    if answer.status_code != httpx.codes.ACCEPTED:
        return _fail(context, FAILED, f"the daemon answered {answer.status_code} at {url}")
    _say(context, f"A {'full ' if full else ''}pass is queued.")
    return OK


def _connect(config: Config, context: Context) -> Connect:
    return lambda account: context.connect_icloud(account, config.data_dir)


def _empty(directory: Path) -> Path:
    """A private directory for downloads, emptied of what a stopped pass left."""
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(mode=0o700)
    return directory


def _describe_config(path: Path, config: Config) -> list[str]:
    """The effective configuration; a secret shows where it comes from, never its value."""
    chosen, shared = config.imports, config.shared_library
    settings = {
        "data_dir": config.data_dir,
        "immich.url": config.immich.url,
        "import.since": chosen.since if chosen.since is not None else "every photo",
        "import.videos": _yes(chosen.videos),
        "import.live_photo_videos": _yes(chosen.live_photo_videos),
        "import.edited_versions": _yes(chosen.edited_versions),
        "hidden.mode": config.hidden.mode,
        "deletions.mode": config.deletions.mode,
        "deletions.window_days": config.deletions.window_days,
        "deletions.brake": config.deletions.brake,
        "deletions.personal_delay": format_interval(config.deletions.personal_delay),
        "shared_library.enabled": _yes(shared.enabled),
        "shared_library.target": shared.target,
        "shared_library.fallback_owner": shared.fallback_owner or "none",
        "schedule.interval": format_interval(config.schedule.interval),
        "schedule.full_scan": config.schedule.full_scan or "off",
        "api.listen": _address(config.api.listen),
        "api.token": f"from {config.api.token.source}" if config.api.token else "none",
        "api.sign_in_token": (
            f"from {config.api.sign_in_token.source}" if config.api.sign_in_token else "none"
        ),
    }
    width = max(map(len, settings))
    lines = [f"Configuration {path}"]
    lines += (f"  {name:<{width}}  {value}" for name, value in settings.items())
    lines += (
        f"  owner_rule: {rule.make} {rule.model or '(any model)'} to {rule.owner}"
        for rule in config.owner_rules
    )
    lines += (f"  notify: {hook}" for hook in config.notify)
    lines += (
        f"  account {account.name}: Apple ID {account.apple_id}, "
        f"Immich API key from {account.immich_api_key.source}"
        for account in config.accounts
    )
    return lines


def _address(listen: tuple[str, int] | None) -> str:
    if listen is None:
        return "off"
    host, port = listen
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _yes(chosen: bool) -> str:  # noqa: FBT001 — a setting's value
    return "yes" if chosen else "no"


def _describe_server(config: Config, check: ServerCheck) -> list[str]:
    lines = [f"Immich {check.version} at {config.immich.url}"]
    lines += (f"  account {name}: Immich user {user.email}" for name, user in check.users.items())
    target = config.shared_library.target
    if check.destinations:
        lines.append(f"  shared photos go to {target}, seen by every account")
    return lines


def _clients(config: Config, context: Context, stack: ExitStack) -> dict[str, ImmichClient]:
    return {
        account.name: stack.enter_context(
            ImmichClient(
                config.immich.url, account.immich_api_key.reveal(), transport=context.transport
            )
        )
        for account in config.accounts
    }


def _ready(config: Config, context: Context) -> ServerCheck:
    """Check the server and every account's key, or raise ServerProblems."""
    with ExitStack() as stack:
        return check_server(
            _clients(config, context, stack),
            config.shared_library.target,
            deletions=config.deletions.mode == "trash",
        )


def _say(context: Context, *lines: str) -> None:
    context.out.writelines(f"{line}\n" for line in lines)
    context.out.flush()


def _fail(context: Context, code: int, *problems: str) -> int:
    context.err.writelines(f"error: {problem}\n" for problem in problems)
    return code
