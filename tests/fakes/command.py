"""Run the command as a user would, with a fake iCloud and any Immich transport."""

import io
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

from immich_icloud_sync.api.sign_in import Begin
from immich_icloud_sync.cli import Context, run
from immich_icloud_sync.config.model import Account
from immich_icloud_sync.daemon.runner import Trigger
from immich_icloud_sync.daemon.service import Signals
from immich_icloud_sync.icloud.port import ICloudPhotos, SignInNeeded
from immich_icloud_sync.icloud.session import Prompts, SignInFailed
from tests.fakes.sign_in import Apple

SECRETS = {"KEY_ALICE": "secret-alice", "HOME": "/home/user"}
BOB_KEY = "secret-bob"
NOW = datetime(2026, 12, 5, 21, 0, tzinfo=UTC)

CONFIG = """\
data_dir = "data"

[immich]
url = "http://immich.test:2283"

[[account]]
name = "alice"
apple_id = "alice@example.com"
immich_api_key_env = "KEY_ALICE"

[[account]]
name = "bob"
apple_id = "bob@example.com"
immich_api_key_file = "bob.key"
"""


@dataclass
class Person:
    """Answers the prompts of `auth`; signing in succeeds when the code is right."""

    codes: list[str] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    signed_in: list[tuple[str, Path]] = field(default_factory=list)

    def sign_in(self, apple_id: str, directory: Path, prompts: Prompts) -> None:
        prompts.password(apple_id)
        if prompts.code() != "123456":
            raise SignInFailed("the code was refused 3 times")
        self.signed_in.append((apple_id, directory))

    def password(self, apple_id: str) -> str:
        self.asked.append(f"password of {apple_id}")
        return "apple-password"

    def code(self) -> str:
        self.asked.append("code")
        return self.codes.pop(0)

    def tell(self, message: str) -> None:
        self.asked.append(message)


@dataclass(frozen=True)
class Result:
    code: int
    out: str
    err: str


def run_command(
    directory: Path,
    args: Sequence[str],
    *,
    icloud: Mapping[str, ICloudPhotos] | None = None,
    transport: httpx.BaseTransport | None = None,
    config: str = CONFIG,
    environ: Mapping[str, str] = SECRETS,
    person: Person | None = None,
    signals: Signals | None = None,
    begin: Begin | None = None,
) -> Result:
    """Run `immich-icloud-sync <args> --config <directory>/config.toml`.

    An account missing from `icloud` has no iCloud session.
    """
    (directory / "config.toml").write_text(config)
    (directory / "bob.key").write_text(BOB_KEY + "\n")
    icloud = icloud or {}

    def connect(account: Account, data_dir: Path) -> ICloudPhotos:
        assert data_dir.is_absolute()
        if account.name not in icloud:
            raise SignInNeeded("no iCloud session yet")
        return icloud[account.name]

    out, err = io.StringIO(), io.StringIO()
    person = person or Person()
    context = Context(
        environ=environ,
        out=out,
        err=err,
        connect_icloud=connect,
        sign_in=person.sign_in,
        prompts=person,
        now=lambda: NOW,
        signals=signals or _no_signals,
        transport=transport,
        begin_sign_in=begin or Apple(),
    )
    code = run([*args, "--config", str(directory / "config.toml")], context)
    return Result(code, out.getvalue(), err.getvalue())


def _no_signals(trigger: Trigger, running: Callable[[], bool]) -> None:
    """A daemon under test is stopped through its trigger, never by a signal."""
