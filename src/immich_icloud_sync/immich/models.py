"""What the client sends to Immich and reads back."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class Answer(BaseModel):
    """Part of an Immich response; the fields the tool does not use are ignored."""

    model_config = ConfigDict(frozen=True, extra="ignore")


class ServerVersion(Answer):
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


class User(Answer):
    id: str
    email: str
    name: str


class Visibility(StrEnum):
    TIMELINE = "timeline"
    ARCHIVE = "archive"  # out of the timeline, by the user's choice
    HIDDEN = "hidden"  # out of every view; how a Live Photo's video is kept
    LOCKED = "locked"  # in the locked folder, behind the user's PIN code


@dataclass(frozen=True)
class Destination:
    """Where Shared Library photos are published, a Noodle space or an album, as a user sees it."""

    kind: Literal["space", "album"]
    id: str
    name: str


@dataclass(frozen=True)
class Asset:
    """An asset as `reconcile` compares it with iCloud: its file, its size, its date."""

    id: str
    filename: str  # as uploaded
    size: int | None  # in bytes, once Immich has read the file
    taken_at: datetime  # as Immich has it, in UTC
    visibility: Visibility
    trashed: bool = False  # in the server's trash


@dataclass(frozen=True)
class Upload:
    id: str
    duplicate: bool  # Immich already held this file: `id` is the existing asset


@dataclass(frozen=True)
class AssetChanges:
    """What to change on assets; what is left as None is not touched.

    Dates, places and captions travel in the sidecar of each upload instead: Immich can extract a
    file's metadata after such a change, and replace them (design D8).
    """

    favorite: bool | None = None
    visibility: Visibility | None = None

    def as_json(self) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        if self.favorite is not None:
            changes["isFavorite"] = self.favorite
        if self.visibility is not None:
            changes["visibility"] = self.visibility.value
        return changes
