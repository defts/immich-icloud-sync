"""What a photo's assets in Immich say about it: the date, place and caption Photos shows."""

import re
from dataclasses import dataclass
from datetime import datetime

from immich_icloud_sync.icloud.model import Photo, Place

# A caption that is only a file name, or the path of one: what old imports wrote as a title.
FILE_NAME = re.compile(
    r"(?:.*[\\/])?[^\\/\s]+\."
    r"(?:jpe?g|heic|heif|png|gif|tiff?|webp|avif|dng|cr2|cr3|nef|arw|raf|orf|rw2"
    r"|mov|mp4|m4v|avi|3gp|mts)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Metadata:
    description: str | None
    taken_at: datetime
    place: Place | None


def metadata(photo: Photo) -> Metadata:
    """Given for every photo, even when it matches the file: Photos is the reference (F21)."""
    caption = photo.caption
    if caption is not None and FILE_NAME.fullmatch(caption):
        caption = None
    return Metadata(description=caption, taken_at=photo.taken_at, place=photo.place)
