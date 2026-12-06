"""What a pass found and did, account by account."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from immich_icloud_sync.icloud.model import Photo
from immich_icloud_sync.rules.deletions import Kept, Restore, Trash
from immich_icloud_sync.rules.flags import FlagChange
from immich_icloud_sync.rules.imports import ImportPlan


@dataclass(frozen=True)
class LibraryPass:
    plan: ImportPlan
    cursor: str  # where the next read starts, kept if every planned photo is done
    unreadable: tuple[str, ...] = ()
    flags: tuple[FlagChange, ...] = ()  # flags changed in Photos since they were applied
    restore: tuple[Restore, ...] = ()  # taken out of Recently Deleted, their files in the trash
    trash: tuple[Trash, ...] = ()  # photos deleted in Photos, to trash
    kept: tuple[Kept, ...] = ()  # photos deleted in Photos, kept, and why
    brake: bool = False  # the brake holds deletions until someone accepts them
    imported: int = 0
    changed: int = 0  # photos whose flags were changed in Immich
    restored: int = 0
    trashed: int = 0
    failed: tuple[tuple[Photo, str], ...] = ()  # an import, a change, a restore, and why
    given_up: tuple[Photo, ...] = ()  # failed too many passes in a row: left for a full read
    published: int = 0
    unpublished: int = 0  # photos the destination refused, tried again at the next pass

    @property
    def settled(self) -> bool:
        """Whether the library's cursor can move on: no photo waits, and each failure was given
        up, so that one photo Immich keeps refusing does not hold the library for good."""
        given_up = {photo.key for photo in self.given_up}
        return self.plan.settled and all(photo.key in given_up for photo, _ in self.failed)

    @property
    def to_change(self) -> list[FlagChange]:
        """The flag changes that do something in Immich, or have to be told."""
        return [change for change in self.flags if change.visible]


@dataclass(frozen=True)
class AccountPass:
    account: str
    libraries: tuple[LibraryPass, ...] = ()
    unavailable: str | None = None  # why the account could not be read, or stopped being
    sign_in: bool = False  # someone has to sign in again to the account's iCloud


def summary(passes: Sequence[AccountPass]) -> dict[str, Any]:
    """A pass in numbers, for its journal, the API and the metrics: no photo, no secret."""
    return {
        "accounts": [
            {
                "account": account.account,
                "unavailable": account.unavailable,
                "sign_in": account.sign_in,
                "libraries": [
                    {
                        "library": str(library.plan.library),
                        "planned": len(library.plan.items),
                        "imported": library.imported,
                        "changed": library.changed,
                        "restored": library.restored,
                        "trashed": library.trashed,
                        "held": sum(1 for kept in library.kept if kept.by_brake),
                        "brake": library.brake,
                        "failed": len(library.failed),
                        "given_up": len(library.given_up),
                        "skipped": len(library.plan.skipped),
                        "unreadable": len(library.unreadable),
                        "published": library.published,
                        "unpublished": library.unpublished,
                        "up_to_date": library.plan.up_to_date,
                    }
                    for library in account.libraries
                ],
            }
            for account in passes
        ]
    }


def outcome(passes: Sequence[AccountPass]) -> str:
    """ "ok", or "failed" when an account could not be read or a photo was not imported."""
    failed = any(
        p.unavailable or any(lib.failed or lib.unpublished for lib in p.libraries) for p in passes
    )
    return "failed" if failed else "ok"
