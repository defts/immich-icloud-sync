"""Which photos deleted in Photos go to the Immich trash, under the guards of design §8."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from immich_icloud_sync.icloud.model import Photo, PhotoKey
from immich_icloud_sync.state.records import ImportState, PendingDeletion

BRAKE_PERIOD = timedelta(days=1)


@dataclass(frozen=True)
class DeletionRules:
    window: timedelta  # a photo imported longer ago is kept
    brake: int  # more deletions than this in a day wait for someone to accept them
    personal_delay: timedelta  # a deletion from a personal library waits this long


@dataclass(frozen=True)
class Trash:
    key: PhotoKey
    owner: str
    assets: tuple[str, ...]  # its files no other photo uses; none when another photo uses them all
    filename: str = ""  # to tell it
    taken_at: datetime | None = None


@dataclass(frozen=True)
class Kept:
    key: PhotoKey
    reason: str
    final: bool = False  # it stays in Immich for good; otherwise a later pass may trash it
    filename: str = ""
    taken_at: datetime | None = None
    by_brake: bool = False  # held by the brake, until someone accepts it


@dataclass(frozen=True)
class Restore:
    photo: Photo
    owner: str
    assets: tuple[str, ...]


def to_restore(photos: Iterable[Photo], known: Mapping[str, ImportState]) -> list[Restore]:
    """The photos shown again in Photos whose files went to the Immich trash."""
    return [
        Restore(photo, state.owner, state.assets)
        for photo in photos
        if (state := known.get(photo.key.record)) is not None and state.trashed_at is not None
    ]


@dataclass(frozen=True)
class DeletionPlan:
    trash: tuple[Trash, ...] = ()
    kept: tuple[Kept, ...] = ()
    brake: bool = False  # the brake holds deletions until someone accepts them


def plan_deletions(
    pending: Sequence[PendingDeletion],
    known: Mapping[PhotoKey, ImportState],
    *,
    rules: DeletionRules,
    now: datetime,
    complete: bool,
    trashed_recently: int,
) -> DeletionPlan:
    """Plan the trashing of the photos deleted in Photos.

    `known` is the import state of every photo, `trashed_recently` how many photos went to the
    trash in the last day. Nothing is trashed after an incomplete read (§8.3). A photo imported
    before the window, or in the locked folder, is kept for good; a deletion from a personal
    library waits, for a photo moved to the Shared Library to show up there; a file another photo
    still uses stays (§8.5). Beyond the brake, every deletion not accepted yet waits.
    """
    if not complete:
        why = "an account could not be read in this pass"
        return DeletionPlan(kept=tuple(_keep(d.key, known[d.key], why) for d in pending))
    doomed = {deletion.key for deletion in pending}
    in_use = {
        asset
        for key, state in known.items()
        if key not in doomed and state.trashed_at is None
        for asset in state.assets
    }
    ready: list[tuple[PendingDeletion, Trash]] = []
    kept: list[Kept] = []
    for deletion in pending:
        state = known[deletion.key]
        reason = _kept(deletion, state, rules, now)
        if reason is not None:
            kept.append(_keep(deletion.key, state, *reason))
            continue
        assets = tuple(asset for asset in state.assets if asset not in in_use)
        trash = Trash(deletion.key, state.owner, assets, state.filename, state.taken_at)
        ready.append((deletion, trash))
    waiting = [trash for deletion, trash in ready if not deletion.accepted]
    brake = trashed_recently + len(waiting) > rules.brake
    if brake:
        why = "held by the brake, until someone accepts it"
        kept += (
            Kept(trash.key, why, filename=trash.filename, taken_at=trash.taken_at, by_brake=True)
            for trash in waiting
        )
    going = tuple(trash for deletion, trash in ready if deletion.accepted or not brake)
    return DeletionPlan(going, tuple(kept), brake)


def _keep(key: PhotoKey, state: ImportState, reason: str, final: bool = False) -> Kept:  # noqa: FBT001, FBT002 — _kept's answer
    return Kept(key, reason, final=final, filename=state.filename, taken_at=state.taken_at)


def _kept(
    deletion: PendingDeletion, state: ImportState, rules: DeletionRules, now: datetime
) -> tuple[str, bool] | None:
    """Why a photo is kept, and whether for good; None when it can go."""
    if state.locking:
        return "in the locked folder, out of reach of an API key", True
    if state.imported_at is not None and now - state.imported_at > rules.window:
        return f"imported more than {rules.window.days} days ago", True
    personal = deletion.key.library.kind == "personal"
    if personal and now - deletion.seen_at < rules.personal_delay:
        return "deleted from a personal library: it may be moving to the Shared Library", False
    return None
