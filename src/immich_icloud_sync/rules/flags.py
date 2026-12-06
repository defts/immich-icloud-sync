"""Favourites and hiding changed in Photos after a photo was imported (design D8, D9)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from immich_icloud_sync.icloud.model import STILLS, Photo
from immich_icloud_sync.state.records import ImportState


@dataclass(frozen=True)
class FlagChange:
    photo: Photo  # as Photos shows it now: its flags are recorded once the change is done
    owner: str
    stills: tuple[str, ...]  # its assets Immich shows, the top of its stack first
    favorite: bool | None = None  # to set on the stills, when it changed
    lock: bool = False  # hidden in Photos: to the locked folder
    resume: bool = False  # the lock was asked for before, and may have been done
    stays_locked: bool = False  # shown again in Photos: an API key cannot unlock it (R5)

    @property
    def visible(self) -> bool:
        """Whether it changes anything in Immich, or has to be told."""
        return self.favorite is not None or self.lock or self.stays_locked


def plan_flags(photos: Iterable[Photo], known: Mapping[str, ImportState]) -> list[FlagChange]:
    """The flags of imported photos that changed in Photos since they were last recorded.

    Only a change between two states of Photos is applied, so a favourite set in Immich stays.
    A photo in the locked folder is out of reach of an API key: a new favourite is only
    recorded, and a photo shown again stays locked.
    """
    changes = []
    for photo in photos:
        state = known.get(photo.key.record)
        if state is None or not state.done:
            continue
        if (photo.favorite, photo.hidden) == (state.favorite, state.hidden):
            continue
        reachable = not state.locking
        stills = (*(state.files[role] for role in STILLS if role in state.files), *state.old_edits)
        favorite = photo.favorite if photo.favorite != state.favorite and reachable else None
        changes.append(
            FlagChange(
                photo,
                state.owner,
                stills,
                favorite=favorite,
                lock=photo.hidden and not state.hidden,
                resume=photo.hidden and not state.hidden and state.locking,
                stays_locked=not photo.hidden and state.hidden and state.locking,
            )
        )
    return changes
