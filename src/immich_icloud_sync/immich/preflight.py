"""Before a pass: a supported server, and an API key that works for every account."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from immich_icloud_sync.config.model import NOWHERE, Target
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused, ImmichUnreachable
from immich_icloud_sync.immich.models import Destination, ServerVersion, User

# The Immich versions accepted, one release of each major being tested in CI (design D19).
OLDEST = (3, 4)  # major, minor
NEWEST_MAJOR = 4

# Every permission the client's calls need. The contract tests run with a key holding exactly these.
REQUIRED_PERMISSIONS = frozenset({"user.read", "asset.upload", "asset.update", "stack.create"})
TARGET_PERMISSIONS = {
    "none": frozenset[str](),
    "space": frozenset({"sharedSpace.read", "sharedSpaceAsset.create"}),
    "album": frozenset({"album.read", "albumAsset.create"}),
}
HOW_TO_CREATE = {
    "space": "create it in Noodle Gallery and add every account to it as an editor",
    "album": "create it and share it with every account as an editor",
}
NOT_FOUND = 404
DELETION_PERMISSIONS = frozenset({"asset.delete"})
READING_PERMISSIONS = frozenset({"asset.read"})  # for `reconcile`
TRASH_DAYS = 30  # how long Photos keeps a photo in Recently Deleted


@dataclass(frozen=True)
class ServerCheck:
    version: ServerVersion
    users: Mapping[str, User]  # the Immich user of each account
    destinations: Mapping[str, Destination] = field(default_factory=dict)  # as each account sees it


class ServerProblems(Exception):
    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(self.problems))


def check_server(
    clients: Mapping[str, ImmichClient],
    target: Target = NOWHERE,
    *,
    deletions: bool = False,
    reading: bool = False,
) -> ServerCheck:
    """Check the server, each account's key, and that each sees where shared photos go.

    `clients` is `{account name: its client}`. With `deletions`, the server's trash has to keep
    an asset as long as Photos keeps a deleted photo, for one restored there to come back. With
    `reading`, each key has to list its user's assets, as `reconcile` does.
    """
    required = REQUIRED_PERMISSIONS | TARGET_PERMISSIONS[target.kind]
    required |= READING_PERMISSIONS if reading else frozenset()
    try:
        check = _check(clients, required | (DELETION_PERMISSIONS if deletions else frozenset()))
        if deletions:
            _trash_keeps_long_enough(next(iter(clients.values())))
        if target.kind == "none" or target.name is None:
            return check
        destinations = _destinations(clients, target.kind, target.name)
    except (ImmichUnreachable, ImmichRefused) as failure:
        raise ServerProblems([str(failure)]) from failure
    return ServerCheck(check.version, check.users, destinations)


def _trash_keeps_long_enough(client: ImmichClient) -> None:
    days = client.trash_days()
    if days is None:
        raise ServerProblems(["deletions need the server's trash, and it is off"])
    if days < TRASH_DAYS:
        raise ServerProblems(
            [
                f"deletions need a trash that keeps assets {TRASH_DAYS} days or more, "
                f"as long as Photos keeps a deleted photo; this server keeps them {days} days"
            ]
        )


def _destinations(
    clients: Mapping[str, ImmichClient], kind: Literal["space", "album"], name: str
) -> dict[str, Destination]:
    found, problems = {}, []
    for account, client in clients.items():
        try:
            destination = client.find_destination(kind, name)
        except ImmichRefused as refused:
            if kind == "space" and refused.status == NOT_FOUND:
                raise ServerProblems(
                    [f"this server has no spaces, a feature of Noodle Gallery: use album:{name}"]
                ) from refused
            raise ServerProblems([f"account {account}: {refused}"]) from refused
        if destination is None:
            problems.append(
                f'account {account} sees no {kind} named "{name}", or more than one: '
                f"{HOW_TO_CREATE[kind]}"
            )
        else:
            found[account] = destination
    if problems:
        raise ServerProblems(problems)
    return found


def _check(clients: Mapping[str, ImmichClient], required: frozenset[str]) -> ServerCheck:
    version = next(iter(clients.values())).version()
    if (version.major, version.minor) < OLDEST or version.major > NEWEST_MAJOR:
        supported = f"{OLDEST[0]}.{OLDEST[1]} to {NEWEST_MAJOR}.x"
        raise ServerProblems(
            [f"Immich {version} is not supported: immich-icloud-sync works with Immich {supported}"]
        )
    problems: list[str] = []
    users: dict[str, User] = {}
    for name, client in clients.items():
        try:
            users[name] = client.me()
            granted = client.permissions()
        except ImmichRefused as refused:
            problems.append(f"account {name}: {refused}")
            continue
        missing = sorted(required - granted) if "all" not in granted else []
        if missing:
            problems.append(f"account {name}: its API key lacks {', '.join(missing)}")
    problems += _shared_users(users)
    if problems:
        raise ServerProblems(problems)
    return ServerCheck(version=version, users=users)


def _shared_users(users: Mapping[str, User]) -> list[str]:
    accounts: dict[str, list[str]] = defaultdict(list)
    for name, user in users.items():
        accounts[user.id].append(name)
    return [
        f"accounts {' and '.join(names)} use API keys of the same Immich user, "
        f"{users[names[0]].email}"
        for names in accounts.values()
        if len(names) > 1
    ]
