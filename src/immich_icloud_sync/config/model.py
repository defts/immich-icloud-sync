"""The configuration file, as validated settings."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from immich_icloud_sync.config.secrets import Secret, load_context, take_secret
from immich_icloud_sync.config.since import Since, parse_since
from immich_icloud_sync.daemon.schedule import (
    Weekly,
    format_interval,
    parse_interval,
    parse_weekly,
)

ACCOUNT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
TARGET = re.compile(r"(?P<kind>space|album):(?P<name>.*\S.*)")

type HiddenMode = Literal["lock", "skip"]
type Event = Literal["session_expired", "run_failed", "brake_engaged"]
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
type TargetKind = Literal["space", "album", "none"]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Immich(Settings):
    url: str

    @field_validator("url")
    @classmethod
    def _plain_server_url(cls, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("must be an http:// or https:// URL")
        if parts.query or parts.fragment:
            raise ValueError("must not have a query or a fragment")
        if parts.username or parts.password:
            raise ValueError("must not hold a user or a password: it is printed in messages")
        if parts.path.rstrip("/").endswith("/api"):
            raise ValueError("leave out /api, it is added to every request")
        return url.rstrip("/")


class Account(Settings):
    """An Apple account and the Immich user its photos belong to."""

    name: str
    apple_id: str = Field(min_length=1)
    immich_api_key: Secret

    @model_validator(mode="before")
    @classmethod
    def _read_secrets(cls, data: Any, info: ValidationInfo) -> Any:
        return take_secret(data, "immich_api_key", load_context(info))

    @field_validator("name")
    @classmethod
    def _plain_name(cls, name: str) -> str:
        if not ACCOUNT_NAME.fullmatch(name):
            raise ValueError(
                "use 1 to 32 lowercase letters, digits, - or _, starting with a letter or a digit"
            )
        return name


class Import(Settings):
    since: Since | None = None  # photos taken earlier are not imported
    videos: bool = True
    live_photo_videos: bool = True  # the motion of a Live Photo, with its still
    edited_versions: bool = True  # stacked on their original

    @field_validator("since", mode="plain")
    @classmethod
    def _date_or_age(cls, since: object) -> Since:
        return parse_since(since)

    @field_serializer("since")
    def _as_text(self, since: Since | None) -> str | None:
        return None if since is None else str(since)


class Hidden(Settings):
    mode: HiddenMode = "lock"


@dataclass(frozen=True)
class Target:
    """Where Shared Library photos are published: a Noodle space, an album, or nowhere."""

    kind: TargetKind
    name: str | None = None

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}" if self.name else self.kind


NOWHERE = Target("none")


class SharedLibrary(Settings):
    enabled: bool = True  # false leaves the Shared Library out: personal libraries only
    target: Target = NOWHERE
    fallback_owner: str | None = None  # owner of the photos of a participant without an account

    @field_validator("target", mode="plain")
    @classmethod
    def _a_target(cls, target: object) -> Target:
        if target == "none":
            return Target("none")
        found = TARGET.fullmatch(target) if isinstance(target, str) else None
        if found is None:
            raise ValueError('write "space:<name>", "album:<name>" or "none"')
        return Target(cast(TargetKind, found["kind"]), found["name"].strip())

    @field_serializer("target")
    def _as_text(self, target: Target) -> str:
        return str(target)


class Deletions(Settings):
    """Photos deleted in Photos go to the Immich trash, under the guards of design §8."""

    mode: Literal["off", "trash"] = "off"
    window_days: int = Field(30, ge=1)  # a photo imported longer ago is kept
    brake: int = Field(200, ge=1)  # more deletions in a day wait for `accept-deletions`
    personal_delay: timedelta = timedelta(minutes=15)  # for a move to the Shared Library to show

    @field_validator("personal_delay", mode="plain")
    @classmethod
    def _a_delay(cls, delay: object) -> timedelta:
        return parse_interval(delay if isinstance(delay, str) else "")

    @field_serializer("personal_delay")
    def _delay_as_text(self, delay: timedelta) -> str:
        return format_interval(delay)


class Schedule(Settings):
    interval: timedelta = timedelta(minutes=15)  # between two passes of `daemon`
    full_scan: Weekly | None = Weekly(6, 3, 30)  # a pass that reads every photo again

    @field_validator("interval", mode="plain")
    @classmethod
    def _an_interval(cls, interval: object) -> timedelta:
        return parse_interval(interval if isinstance(interval, str) else "")

    @field_validator("full_scan", mode="plain")
    @classmethod
    def _a_weekly_time(cls, full_scan: object) -> Weekly | None:
        if full_scan == "off":
            return None
        return parse_weekly(full_scan if isinstance(full_scan, str) else "")

    @field_serializer("interval")
    def _interval_as_text(self, interval: timedelta) -> str:
        return format_interval(interval)

    @field_serializer("full_scan")
    def _weekly_as_text(self, full_scan: Weekly | None) -> str:
        return str(full_scan) if full_scan else "off"


class Api(Settings):
    """The HTTP API of `daemon`: status, metrics, a way to ask for a pass, and, with a sign-in
    token, signing accounts in to iCloud from the status page (D21)."""

    listen: tuple[str, int] | None = ("127.0.0.1", 8787)
    token: Secret | None = None
    sign_in_token: Secret | None = None  # set: the sign-in endpoints are on, for it alone

    @model_validator(mode="before")
    @classmethod
    def _read_token(cls, data: Any, info: ValidationInfo) -> Any:
        for name in ("token", "sign_in_token"):
            if isinstance(data, dict) and {name, f"{name}_file", f"{name}_env"} & data.keys():
                data = take_secret(data, name, load_context(info))
        return data

    @field_validator("listen", mode="plain")
    @classmethod
    def _an_address(cls, listen: object) -> tuple[str, int] | None:
        if listen == "off":
            return None
        host, _, port = str(listen).rpartition(":")
        if not host or not port.isdigit() or not 0 < int(port) < 65536:  # noqa: PLR2004
            raise ValueError('write a host and a port, such as "127.0.0.1:8787", or "off"')
        return host.strip("[]"), int(port)

    @model_validator(mode="after")
    def _a_token_beyond_this_machine(self) -> "Api":
        if self.listen is not None and self.listen[0] not in LOOPBACK and self.token is None:
            raise ValueError(
                "listening beyond this machine needs a token: set token_file or token_env"
            )
        if (
            self.token is not None
            and self.sign_in_token is not None
            and self.token.reveal() == self.sign_in_token.reveal()
        ):
            raise ValueError("the sign-in token has to differ from the token")
        return self

    @field_serializer("listen")
    def _listen_as_text(self, listen: tuple[str, int] | None) -> str:
        return f"{listen[0]}:{listen[1]}" if listen else "off"


class Notify(Settings):
    """A webhook: each event of `events` is posted to `url` as JSON."""

    url: str
    events: tuple[Event, ...] = ("session_expired", "run_failed", "brake_engaged")

    @field_validator("url")
    @classmethod
    def _a_web_address(cls, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("must be an http:// or https:// URL")
        return url

    def __str__(self) -> str:
        """Where it goes, without the path or query, where a webhook keeps its secret."""
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.hostname}/… for {', '.join(self.events)}"


class OwnerRule(Settings):
    """Photos from this camera belong to `owner`, whoever put them in the Shared Library."""

    make: str = Field(min_length=1)
    model: str | None = None
    owner: str


class Config(Settings):
    data_dir: Path
    immich: Immich
    accounts: tuple[Account, ...] = Field(validation_alias="account")
    imports: Import = Field(Import(), validation_alias="import")
    hidden: Hidden = Hidden()
    deletions: Deletions = Deletions()
    shared_library: SharedLibrary = SharedLibrary()
    owner_rules: tuple[OwnerRule, ...] = Field((), validation_alias="owner_rule")
    schedule: Schedule = Schedule()
    api: Api = Api()
    notify: tuple[Notify, ...] = ()

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.db"

    @field_validator("data_dir", mode="before")
    @classmethod
    def _a_path(cls, data_dir: object) -> object:
        if not isinstance(data_dir, Path):
            raise ValueError("must be a directory path")  # noqa: TRY004 — pydantic expects ValueError
        return data_dir

    @field_validator("shared_library")
    @classmethod
    def _fallback_is_an_account(cls, shared: SharedLibrary, info: ValidationInfo) -> SharedLibrary:
        owner, names = shared.fallback_owner, _account_names(info)
        if owner is not None and names is not None and owner not in names:
            raise ValueError(f"fallback_owner {owner} is not an account of this configuration")
        return shared

    @field_validator("owner_rules")
    @classmethod
    def _owners_are_accounts(
        cls, rules: tuple[OwnerRule, ...], info: ValidationInfo
    ) -> tuple[OwnerRule, ...]:
        names = _account_names(info)
        for number, rule in enumerate(rules, start=1):
            if names is not None and rule.owner not in names:
                raise ValueError(
                    f"the owner of rule {number}, {rule.owner}, is not an account of this "
                    "configuration"
                )
        return rules

    @field_validator("accounts")
    @classmethod
    def _named_once(cls, accounts: tuple[Account, ...]) -> tuple[Account, ...]:
        if not accounts:
            raise ValueError("add at least one [[account]]")
        names = Counter(account.name for account in accounts)
        twice = sorted(name for name, count in names.items() if count > 1)
        if twice:
            raise ValueError(", ".join(twice) + " is used by two accounts")
        return accounts


def _account_names(info: ValidationInfo) -> set[str] | None:
    """The names of the accounts, or None when they are not valid themselves."""
    accounts = info.data.get("accounts")
    return {account.name for account in accounts} if accounts is not None else None
