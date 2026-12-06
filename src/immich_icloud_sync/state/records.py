from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from immich_icloud_sync.icloud.model import PhotoKey, Role


@dataclass(frozen=True)
class ImportState:
    """How far the import of one photo went."""

    owner: str
    files: Mapping[Role, str]  # the Immich asset each uploaded file became
    imported_at: datetime | None = None
    locking: bool = False  # its files are being moved to the locked folder
    favorite: bool = False  # its flags in Photos when they were last applied
    hidden: bool = False
    trashed_at: datetime | None = None  # deleted in Photos, and its files sent to the Immich trash
    filename: str = ""  # of its original, and when it was taken, to tell it once deleted
    taken_at: datetime | None = None
    fingerprints: Mapping[Role, str] = field(default_factory=dict)  # of each file uploaded
    old_edits: tuple[str, ...] = ()  # edits redone or undone in Photos, kept in the stack

    @property
    def assets(self) -> tuple[str, ...]:
        """Every asset the photo holds in Immich, old edits included."""
        return (*self.files.values(), *self.old_edits)

    @property
    def done(self) -> bool:
        return self.imported_at is not None


@dataclass(frozen=True)
class PendingDeletion:
    """An imported photo deleted in Photos, whose files are not in the Immich trash yet."""

    key: PhotoKey
    seen_at: datetime
    accepted: bool = False  # accepted despite the brake


@dataclass(frozen=True)
class RunRecord:
    """A pass, as the journal of passes keeps it."""

    id: int
    started_at: datetime
    full: bool
    reason: str
    finished_at: datetime | None = None
    outcome: str | None = None  # ok, failed, error; None while it runs or once stopped
    summary: Mapping[str, Any] = field(default_factory=dict)
