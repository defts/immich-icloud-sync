"""A fake iCloud account, and photos made to order."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from immich_icloud_sync.icloud.model import (
    Camera,
    Changes,
    Library,
    Photo,
    PhotoKey,
    Place,
    Resource,
    Role,
)
from immich_icloud_sync.icloud.port import DownloadFailed
from tests.fakes.fingerprint import fingerprint_of

ALICE = Library("personal", "alice")

FILENAMES = {
    Role.ORIGINAL: "IMG_{n}.HEIC",
    Role.LIVE_VIDEO: "IMG_{n}.MOV",
    Role.EDITED: "IMG_E{n}.HEIC",
    Role.ALTERNATE: "IMG_{n}.JPG",
}
SIZES = {Role.ORIGINAL: 3_000_000, Role.LIVE_VIDEO: 2_000_000, Role.EDITED: 2_500_000}


def content(key: PhotoKey, role: Role) -> bytes:
    """What the fake serves for a file: unique to the photo and the role."""
    return f"{key}/{role}".encode()


class FakeICloud:
    """Serves libraries that tests change between reads; implements `ICloudPhotos`.

    A cursor is the number of changes made so far: a read from it returns the photos changed since.
    """

    def __init__(
        self, libraries: Mapping[Library, Sequence[Photo]], contributor: str | None = None
    ) -> None:
        personal = next((lib.name for lib in libraries if lib.kind == "personal"), "someone")
        self._contributor = contributor or f"_{personal}"
        self._photos = {
            library: {photo.key.record: photo for photo in photos}
            for library, photos in libraries.items()
        }
        self._changes: list[PhotoKey] = []
        self._deleted: set[PhotoKey] = set()  # in Recently Deleted
        self.reads: list[tuple[Library, str | None]] = []
        self.downloads: list[tuple[PhotoKey, Role]] = []
        self.broken: set[tuple[PhotoKey, Role]] = set()  # downloads that fail

    def libraries(self) -> Sequence[Library]:
        return list(self._photos)

    def contributor(self) -> str:
        return self._contributor

    def changes(self, library: Library, cursor: str | None) -> Changes:
        self.reads.append((library, cursor))
        photos = self._photos[library]
        if cursor is None:
            changed = list(photos.values())
            deleted = [key for key in self._deleted if key.library == library]
        else:
            keys = dict.fromkeys(
                key for key in self._changes[int(cursor) :] if key.library == library
            )
            changed = [photos[key.record] for key in keys if key.record in photos]
            deleted = [key for key in keys if key in self._deleted]
        return Changes(tuple(changed), str(len(self._changes)), deleted=tuple(sorted(deleted)))

    def download(self, photo: Photo, role: Role, into: Path) -> None:
        self.downloads.append((photo.key, role))
        if (photo.key, role) in self.broken:
            raise DownloadFailed(f"{photo.resource(role).filename}: the fingerprint differs")
        into.write_bytes(content(photo.key, role))

    def put(self, photo: Photo) -> None:
        """Add or change a photo, or take it out of Recently Deleted, as a phone would."""
        self._photos[photo.key.library][photo.key.record] = photo
        self._deleted.discard(photo.key)
        self._changes.append(photo.key)

    def vanish(self, photo: Photo) -> None:
        """A photo gone, with no record saying why: as a read that would miss it."""
        del self._photos[photo.key.library][photo.key.record]

    def delete(self, photo: Photo) -> None:
        """Delete a photo: it goes to Recently Deleted."""
        del self._photos[photo.key.library][photo.key.record]
        self._deleted.add(photo.key)
        self._changes.append(photo.key)


def photo(
    number: int,
    *,
    library: Library = ALICE,
    taken: str = "2026-11-28T18:02:00+01:00",
    roles: Iterable[Role] = (Role.ORIGINAL,),
    favorite: bool = False,
    hidden: bool = False,
    caption: str | None = None,
    place: Place | None = None,
    contributor: str | None = None,
    contributors: tuple[str, ...] = (),
    camera: Camera | None = None,
    video: bool = False,
) -> Photo:
    """Photo number `n` of a library: record `R000n`, file `IMG_000n.HEIC` and its siblings."""
    n = f"{number:04d}"
    key = PhotoKey(library, f"R{n}")
    resources = tuple(
        Resource(
            role,
            FILENAMES[role].format(n=n),
            SIZES.get(role, 1_000_000),
            fingerprint_of(content(key, role)),
        )
        for role in roles
    )
    return Photo(
        key=key,
        taken_at=datetime.fromisoformat(taken),
        resources=resources,
        favorite=favorite,
        hidden=hidden,
        caption=caption,
        place=place,
        contributors=(contributor,) if contributor else contributors,
        camera=camera,
        video=video,
    )
