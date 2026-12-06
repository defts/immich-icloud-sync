"""iCloud Photos records, read as photos.

A photo is a `CPLAsset` record, what Photos shows (date, place, caption, flags, the rendering of its
edits), and the `CPLMaster` it refers to, the files as taken (the original, the video of a Live
Photo, the second original of a RAW+JPEG pair). Several assets can share one master: a photo
duplicated in Photos is a second asset on the same original.
"""

import base64
import binascii
import plistlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import PurePath
from typing import Any

from immich_icloud_sync.icloud.model import (
    Camera,
    Library,
    Photo,
    PhotoKey,
    Place,
    Resource,
    Role,
)

type Record = Mapping[str, Any]

BURST_LEFT_OUT = 0x2  # in `burstFlags`: a frame of a burst that Photos does not show

# Uniform type identifiers of the files a photo can have, and the extension Apple gives them.
EXTENSIONS = {
    "public.jpeg": "JPG",
    "public.heic": "HEIC",
    "public.png": "PNG",
    "public.avif": "AVIF",
    "public.tiff": "TIF",
    "org.webmproject.webp": "WEBP",
    "com.compuserve.gif": "GIF",
    "com.adobe.raw-image": "DNG",
    "com.apple.quicktime-movie": "MOV",
    "public.mpeg-4": "MP4",
    "com.apple.m4v-video": "M4V",
}
VIDEOS = frozenset({"com.apple.quicktime-movie", "public.mpeg-4", "com.apple.m4v-video"})


class UnreadableRecord(ValueError):
    """A record lacks what makes it a photo, or holds a value that cannot be read."""


@dataclass(frozen=True)
class Download:
    """Where a file of a photo is: the URL read with its record, and how to read it again."""

    record: str  # the record holding the file
    field: str  # its resource prefix, such as "resOriginal"
    url: str


@dataclass(frozen=True)
class Decoded:
    photo: Photo
    downloads: Mapping[Role, Download]


def in_library(asset: Record) -> bool:
    """Whether Photos shows the asset in its library, hidden or not.

    Left out: the records a personal zone keeps for Shared Library photos (they have no master),
    Recently Deleted, duplicates Photos merged into another photo (`remappedRef`), and the frames of
    a burst other than the kept one.
    """
    return (
        master_name(asset) is not None
        and not _value(asset, "isDeleted")
        and not _value(asset, "isExpunged")
        and _value(asset, "remappedRef") is None
        and not int(_value(asset, "burstFlags") or 0) & BURST_LEFT_OUT
    )


def deleted_in_photos(asset: Record) -> bool:
    """Whether the asset's own record says it was deleted in Photos: in Recently Deleted, or for
    good. Only a record says so, never its absence (F17); a duplicate Photos merged into another
    photo was not deleted by anyone."""
    return (
        master_name(asset) is not None
        and _value(asset, "remappedRef") is None
        and bool(_value(asset, "isDeleted") or _value(asset, "isExpunged"))
    )


def master_name(asset: Record) -> str | None:
    reference = _value(asset, "masterRef")
    name = reference.get("recordName") if isinstance(reference, Mapping) else None
    return name if isinstance(name, str) else None


def decode(asset: Record, master: Record, library: Library) -> Decoded:
    """The photo an asset of `library` and its master make."""
    name = str(asset["recordName"])
    if master_name(asset) != master.get("recordName"):
        raise UnreadableRecord(f"{name}: not the master it refers to")
    filename = _text(master, "filenameEnc")
    if not filename:
        raise UnreadableRecord(f"{name}: its master has no file name")
    sources = _sources(asset, master)
    if Role.ORIGINAL not in sources:
        raise UnreadableRecord(f"{name}: no resOriginal in its master")
    resources, downloads = [], {}
    for role, (record, prefix) in sources.items():
        token = _value(record, f"{prefix}Res")
        if not (
            isinstance(token, Mapping)
            and isinstance(token.get("downloadURL"), str)
            and isinstance(token.get("size"), int)
            and isinstance(token.get("fileChecksum"), str)
        ):
            raise UnreadableRecord(f"{name}: {prefix}Res is not a file")
        kind = _value(record, f"{prefix}FileType")
        resources.append(
            Resource(role, _filename(filename, role, kind), token["size"], token["fileChecksum"])
        )
        downloads[role] = Download(str(record["recordName"]), prefix, token["downloadURL"])
    try:
        photo = Photo(
            key=PhotoKey(library, name),
            taken_at=_taken_at(asset, master),
            resources=tuple(resources),
            favorite=bool(_value(asset, "isFavorite")),
            hidden=bool(_value(asset, "isHidden")),
            caption=_caption(asset),
            place=_place(asset),
            camera=_camera(master),
            video=_value(master, "itemType") in VIDEOS,
            contributor=_contributor(asset),
        )
    except (ValueError, TypeError, binascii.Error, plistlib.InvalidFileException) as error:
        raise UnreadableRecord(f"{name}: {error}") from error
    return Decoded(photo, downloads)


def _sources(asset: Record, master: Record) -> dict[Role, tuple[Record, str]]:
    """Which record and resource prefix holds each file of the photo, in the order of `Role`."""
    candidates = {
        Role.ORIGINAL: (master, "resOriginal"),
        Role.LIVE_VIDEO: (master, "resOriginalVidCompl"),
        # A video's edits are rendered as a video; its resJPEGFull is only a poster frame. A RAW
        # master's own resJPEGFull is Apple's rendering of the RAW file, not an edit.
        Role.EDITED: (asset, "resVidFull")
        if _value(asset, "resVidFullRes") or _value(master, "itemType") in VIDEOS
        else (asset, "resJPEGFull"),
        Role.ALTERNATE: (master, "resOriginalAlt"),
    }
    return {
        role: (record, prefix)
        for role, (record, prefix) in candidates.items()
        if _value(record, f"{prefix}Res") is not None
    }


def _filename(original: str, role: Role, kind: object) -> str:
    """Apple's names: IMG_0001.HEIC, its video IMG_0001.MOV, its edited version IMG_E0001.JPG."""
    path = PurePath(original)
    if role is Role.ORIGINAL:
        return original
    extension = EXTENSIONS.get(str(kind), path.suffix.lstrip("."))
    stem = path.stem
    if role is Role.EDITED:
        stem = f"IMG_E{stem[4:]}" if stem.startswith("IMG_") else f"{stem}_edited"
    return f"{stem}.{extension}"


def _taken_at(asset: Record, master: Record) -> datetime:
    """When Photos says the photo was taken, corrections included, in the zone it was taken in."""
    milliseconds = _value(asset, "assetDate") or _value(master, "originalCreationDate")
    if milliseconds is None:
        raise ValueError("no date")
    zone = timezone(timedelta(seconds=int(_value(asset, "timeZoneOffset") or 0)))
    seconds, rest = divmod(int(milliseconds), 1000)
    return datetime.fromtimestamp(seconds, zone) + timedelta(milliseconds=rest)


def _caption(asset: Record) -> str | None:
    """The description written in Photos, or else its title."""
    for field in ("extendedDescEnc", "captionEnc"):
        text = (_text(asset, field) or "").strip()
        if text:
            return text
    return None


def _place(asset: Record) -> Place | None:
    encoded = _value(asset, "locationEnc")
    if encoded is None:
        return None
    location = plistlib.loads(base64.b64decode(encoded))
    return Place(latitude=float(location["lat"]), longitude=float(location["lon"]))


def _camera(master: Record) -> Camera | None:
    """The make and model the file names, from the metadata Photos read in it."""
    encoded = _value(master, "mediaMetaDataEnc")
    if encoded is None:
        return None
    tiff = plistlib.loads(base64.b64decode(encoded)).get("{TIFF}", {})
    make, model = (str(tiff.get(key, "")).strip() for key in ("Make", "Model"))
    return Camera(make, model or None) if make else None


def _contributor(asset: Record) -> str | None:
    """Who put a Shared Library photo there; None in a personal library, or when it is unclear."""
    references = _value(asset, "contributors") or []
    if len(references) != 1 or not isinstance(references[0], Mapping):
        return None
    name = references[0].get("recordName")
    return name if isinstance(name, str) else None


def _text(record: Record, field: str) -> str | None:
    encoded = _value(record, field)
    return base64.b64decode(encoded).decode("utf-8", "replace") if encoded is not None else None


def _value(record: Record, field: str) -> Any:
    entry = record.get("fields", {}).get(field)
    return entry.get("value") if isinstance(entry, Mapping) else None
