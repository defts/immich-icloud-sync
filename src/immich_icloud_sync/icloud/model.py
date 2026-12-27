"""What iCloud tells about photos, free of CloudKit details."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal


@dataclass(frozen=True, order=True)
class Library:
    """A personal library, named after its account, or the Shared Library, named after its zone."""

    kind: Literal["personal", "shared"]
    name: str

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}"

    @classmethod
    def parse(cls, text: str) -> "Library":
        """A library from what `str` gives: personal:<account> or shared:<zone>."""
        kind, _, name = text.partition(":")
        if kind == "personal" and name:
            return cls("personal", name)
        if kind == "shared" and name:
            return cls("shared", name)
        raise ValueError(f"not a library: {text}")


@dataclass(frozen=True, order=True)
class PhotoKey:
    """A photo's identity: its library and its asset record name, never a file path (D4)."""

    library: Library
    record: str

    def __str__(self) -> str:
        return f"{self.library}/{self.record}"


class Role(StrEnum):
    """The part a file plays in a photo, in the order they are shown."""

    ORIGINAL = "original"  # the file as taken
    LIVE_VIDEO = "live_video"  # the motion part of a Live Photo
    EDITED = "edited"  # the current version, with the edits made in Photos
    ALTERNATE = "alternate"  # the second original of a RAW+JPEG pair

    @property
    def label(self) -> str:
        return self.value.replace("_", " ")


# What Immich shows of a photo, the top of its stack first; the video of a Live Photo stays hidden.
STILLS = (Role.EDITED, Role.ORIGINAL, Role.ALTERNATE)


@dataclass(frozen=True)
class Resource:
    role: Role
    filename: str
    size: int
    fingerprint: str  # iCloud's fingerprint of the file, to check a download against


@dataclass(frozen=True)
class Place:
    latitude: float
    longitude: float


@dataclass(frozen=True)
class Camera:
    make: str
    model: str | None = None


@dataclass(frozen=True)
class Photo:
    key: PhotoKey
    taken_at: datetime  # as Photos shows it, corrections included, in the zone it was taken in
    resources: tuple[Resource, ...]
    favorite: bool = False
    hidden: bool = False
    caption: str | None = None
    place: Place | None = None  # as Photos shows it, corrections included
    camera: Camera | None = None  # as its file says
    video: bool = False  # its original is a video
    contributors: tuple[str, ...] = ()  # who put it in the Shared Library, as iCloud user ids

    def __post_init__(self) -> None:
        if self.taken_at.utcoffset() is None:
            raise ValueError(f"{self.key}: the date it was taken has no time zone")
        roles = [resource.role for resource in self.resources]
        if roles.count(Role.ORIGINAL) != 1:
            raise ValueError(f"{self.key}: a photo has exactly one original")
        if len(set(roles)) != len(roles):
            raise ValueError(f"{self.key}: a photo has one file per role")

    @property
    def filename(self) -> str:
        return self.resource(Role.ORIGINAL).filename

    @property
    def roles(self) -> frozenset[Role]:
        return frozenset(resource.role for resource in self.resources)

    def resource(self, role: Role) -> Resource:
        return next(resource for resource in self.resources if resource.role is role)


@dataclass(frozen=True)
class Changes:
    """What a read of a library found, and where the next read starts."""

    photos: tuple[Photo, ...]
    cursor: str
    unreadable: tuple[str, ...] = ()  # why each photo that could not be read was left out
    deleted: tuple[PhotoKey, ...] = ()  # photos whose record says they were deleted in Photos
