"""Which photos of a library to import, and which of their files to upload."""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from immich_icloud_sync.icloud.model import Library, Photo, Role
from immich_icloud_sync.rules.owners import NoOwner
from immich_icloud_sync.state.records import ImportState


class Action(StrEnum):
    IMPORT = "import"  # never imported
    RESUME = "resume"  # an earlier pass stopped in the middle of it
    COMPLETE = "complete"  # imported, and iCloud now has a file it lacks
    REEDIT = "re-edit"  # edited again in Photos: the new edit goes on top, the old one below
    REVERT = "revert"  # its edit undone in Photos: the original goes back on top


@dataclass(frozen=True)
class PlannedImport:
    action: Action
    photo: Photo
    owner: str
    uploads: tuple[Role, ...]  # the files to upload; the others are in Immich already
    uploaded: Mapping[Role, str] = field(default_factory=dict)  # the asset of each file there
    locking: bool = False  # an earlier pass began moving its files to the locked folder
    old_edits: tuple[str, ...] = ()  # edits Photos no longer shows, kept low in the stack

    @property
    def locked(self) -> bool:
        """Whether the photo ends in the locked folder rather than the timeline.

        A photo already moved there stays there: following a change of its hidden flag is the
        work of the flag rules.
        """
        return self.photo.hidden or self.locking

    @property
    def size(self) -> int:
        return sum(self.photo.resource(role).size for role in self.uploads)


@dataclass(frozen=True)
class Skipped:
    photo: Photo
    reason: str
    retry: bool = False  # it has to be read again at the next pass


@dataclass(frozen=True)
class ImportPlan:
    library: Library
    items: tuple[PlannedImport, ...]  # newest photo first
    skipped: tuple[Skipped, ...]  # newest first
    up_to_date: int

    @property
    def size(self) -> int:
        return sum(item.size for item in self.items)

    @property
    def settled(self) -> bool:
        """Whether nothing it left out has to be read again."""
        return not any(skipped.retry for skipped in self.skipped)


def plan_imports(
    library: Library,
    photos: Iterable[Photo],
    known: Mapping[str, ImportState],
    *,
    owner: str | Callable[[Photo], str | NoOwner],
    skip_hidden: bool,
    since: date | None = None,
    leave_out: Collection[Role | Literal["video"]] = (),
    imported_files: Collection[str] = (),
) -> ImportPlan:
    """Plan the imports of `library`.

    `known` is the import state of the library's photos, by record name. A new photo goes to
    `owner`, or to the account `owner` decides for it; a photo whose import has started keeps the
    owner it was given then. With
    `skip_hidden`, a hidden photo is left out, unless its import has started: it is finished, so
    that it ends in the locked folder. A new photo taken before the day `since`, in the time zone
    it was taken in, is left out; a known one is followed whatever its age, and so is a new one
    whose original, by its fingerprint in `imported_files`, came with another photo: one moved
    from a personal library to the Shared Library (F15). `leave_out` names the files not to
    upload (the video of a Live Photo, edited versions), and "video" leaves new videos out.
    """
    decide = owner if callable(owner) else lambda _: owner
    items: list[PlannedImport] = []
    skipped: list[Skipped] = []
    up_to_date = 0
    for photo in photos:
        if photo.key.library != library:
            raise ValueError(f"{photo.key} is not in {library}")
        state = known.get(photo.key.record)
        if state is None:
            moved = photo.resource(Role.ORIGINAL).fingerprint in imported_files
            if since is not None and photo.taken_at.date() < since and not moved:
                continue
            decided = decide(photo)
            if photo.hidden and skip_hidden:
                skipped.append(Skipped(photo, "hidden"))
            elif photo.video and "video" in leave_out:
                skipped.append(Skipped(photo, "a video"))
            elif isinstance(decided, NoOwner):
                skipped.append(Skipped(photo, decided.reason, decided.retry))
            else:
                roles = _ordered(photo.roles - set(leave_out))
                items.append(PlannedImport(Action.IMPORT, photo, decided, roles))
            continue
        missing = _ordered(photo.roles - set(leave_out) - state.files.keys())
        if state.done and not missing:
            edited = _edit_changed(photo, state, leave_out)
            if edited is None:
                up_to_date += 1
                continue
            action, missing = edited
        else:
            action = Action.COMPLETE if state.done else Action.RESUME
        items.append(
            PlannedImport(
                action,
                photo,
                state.owner,
                missing,
                dict(state.files),
                state.locking,
                state.old_edits,
            )
        )
    return ImportPlan(
        library=library,
        items=tuple(sorted(items, key=lambda item: _taken(item.photo), reverse=True)),
        skipped=tuple(sorted(skipped, key=lambda left: _taken(left.photo), reverse=True)),
        up_to_date=up_to_date,
    )


def _edit_changed(
    photo: Photo, state: ImportState, leave_out: Collection[Role | Literal["video"]]
) -> tuple[Action, tuple[Role, ...]] | None:
    """Whether the edit of an imported photo was redone or undone in Photos, and what to upload."""
    if Role.EDITED not in state.files:
        return None
    if Role.EDITED not in photo.roles:
        return Action.REVERT, ()
    edit = photo.resource(Role.EDITED).fingerprint
    if Role.EDITED not in leave_out and state.fingerprints.get(Role.EDITED) != edit:
        return Action.REEDIT, (Role.EDITED,)
    return None


def _ordered(roles: Iterable[Role]) -> tuple[Role, ...]:
    chosen = set(roles)
    return tuple(role for role in Role if role in chosen)


def _taken(photo: Photo) -> tuple[datetime, str]:
    return (photo.taken_at, photo.key.record)
