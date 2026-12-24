"""One Apple account's iCloud Photos over CloudKit: the `ICloudPhotos` port."""

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from immich_icloud_sync.icloud.cloudkit import (
    LISTS,
    PAGE,
    RECENTLY_DELETED,
    CloudKit,
    CloudKitError,
    CursorRefused,
    Record,
    SessionExpired,
    Zone,
)
from immich_icloud_sync.icloud.fingerprint import Fingerprint
from immich_icloud_sync.icloud.model import Changes, Library, Photo, PhotoKey, Resource, Role
from immich_icloud_sync.icloud.port import DownloadFailed, ICloudUnavailable, SignInNeeded
from immich_icloud_sync.icloud.records import (
    Download,
    UnreadableRecord,
    decode,
    deleted_in_photos,
    in_library,
    master_name,
)

PERSONAL_ZONE = "PrimarySync"
SHARED_ZONE_PREFIX = "SharedSync-"


class CloudKitPhotos:
    """The libraries an Apple account reads, as photos; implements `ICloudPhotos`.

    A library's first read takes the zone's current token, then reads its indexed lists; later
    reads follow the change feed from the token they were given (design F16).
    """

    def __init__(self, account: str, cloudkit: CloudKit) -> None:
        self._account = account
        self._cloudkit = cloudkit
        self._zones: dict[Library, Zone] = {}
        self._downloads: dict[tuple[PhotoKey, Role], Download] = {}
        self._read_at: dict[tuple[PhotoKey, Role], int] = {}  # the renewal a URL comes from
        self._renewals = 0
        self._fetched: set[tuple[PhotoKey, Role]] = set()
        self._turn: dict[PhotoKey, tuple[datetime, str]] = {}  # the order photos are imported in
        self._contributor: str | None = None

    def libraries(self) -> list[Library]:
        try:
            zones = self._cloudkit.zones()
        except CloudKitError as error:
            raise _unavailable(error, "iCloud Photos") from error
        found = (self._library(zone) for zone in zones)
        return list(dict.fromkeys(library for library in found if library is not None))

    def contributor(self) -> str:
        if self._contributor is None:
            try:
                self._contributor = self._cloudkit.caller()
            except CloudKitError as error:
                raise _unavailable(error, "iCloud Photos") from error
        return self._contributor

    def changes(self, library: Library, cursor: str | None) -> Changes:
        try:
            return self._read(library, cursor)
        except CloudKitError as error:
            raise _unavailable(error, library) from error

    def download(self, photo: Photo, role: Role, into: Path) -> None:
        resource, file = photo.resource(role), (photo.key, role)
        try:
            try:
                self._fetch(self._downloads[file].url, resource, into)
            except CloudKitError:  # download URLs expire within hours (F22): renew them
                self._renew(file)
                self._fetch(self._downloads[file].url, resource, into)
        except SessionExpired as error:
            raise _unavailable(error, photo.key.library) from error
        except CloudKitError as error:
            raise DownloadFailed(f"{resource.filename}: {error}") from error
        self._fetched.add(file)

    def _read(self, library: Library, cursor: str | None) -> Changes:
        zone = self._zone(library)
        if cursor is not None:
            try:
                changed = self._cloudkit.changes(zone, cursor)
            except CursorRefused:
                pass
            else:
                return self._photos(library, zone, changed.records, changed.token)
        listings = [
            self._cloudkit.listed(zone, name) for name in (*LISTS.values(), RECENTLY_DELETED)
        ]
        token = zone.token or listings[0].token  # a zone of the shared database has it there
        if token is None:
            raise CloudKitError(f"{zone.name} has no sync token")
        records = [record for listing in listings for record in listing.records]
        return self._photos(library, zone, records, token)

    def _library(self, zone: Zone) -> Library | None:
        if zone.name == PERSONAL_ZONE and zone.database == "private":
            return Library("personal", self._account)
        if zone.name.startswith(SHARED_ZONE_PREFIX):
            return Library("shared", zone.name)
        return None

    def _zone(self, library: Library) -> Zone:
        """The zone of `library`, with its current token."""
        for zone in self._cloudkit.zones():
            if self._library(zone) == library:
                self._zones[library] = zone
                return zone
        name = PERSONAL_ZONE if library.kind == "personal" else library.name
        raise CloudKitError(f"no {name} zone")

    def _photos(
        self, library: Library, zone: Zone, records: Iterable[Record], cursor: str
    ) -> Changes:
        masters: dict[str, Record] = {}
        assets: dict[str, Record] = {}
        deleted: list[PhotoKey] = []
        for record in records:
            if record.get("recordType") == "CPLMaster":
                masters[record["recordName"]] = record
            elif record.get("recordType") == "CPLAsset" and in_library(record):
                assets[record["recordName"]] = record
            elif record.get("recordType") == "CPLAsset" and deleted_in_photos(record):
                deleted.append(PhotoKey(library, str(record["recordName"])))
        missing = {master_name(asset) or "" for asset in assets.values()} - masters.keys()
        if missing:
            masters |= {m["recordName"]: m for m in self._cloudkit.lookup(zone, sorted(missing))}
        photos, unreadable = [], []
        for name, asset in assets.items():
            master = masters.get(master_name(asset) or "")
            if master is None:
                unreadable.append(f"{name}: its master is missing")
                continue
            try:
                decoded = decode(asset, master, library)
            except UnreadableRecord as error:
                unreadable.append(str(error))
                continue
            photos.append(decoded.photo)
            self._turn[decoded.photo.key] = (decoded.photo.taken_at, name)
            for role, download in decoded.downloads.items():
                self._downloads[decoded.photo.key, role] = download
                self._read_at[decoded.photo.key, role] = self._renewals
        return Changes(tuple(photos), cursor, tuple(unreadable), tuple(deleted))

    def _fetch(self, url: str, resource: Resource, into: Path) -> None:
        running = Fingerprint()
        with into.open("wb") as file:
            for chunk in self._cloudkit.stream(url.replace("${f}", quote(resource.filename))):
                running.update(chunk)
                file.write(chunk)
        if (running.size, running.value()) != (resource.size, resource.fingerprint):
            raise DownloadFailed(f"{resource.filename}: not the file iCloud describes")

    def _renew(self, failed: tuple[PhotoKey, Role]) -> None:
        """New download URLs for the file that failed and for the files of its library due after
        it, photos being imported newest first: those whose URL was read with it or before have
        expired too (F22). One lookup of 200 records, rather than one per file; renewing files
        further on would be wasted, their URLs expiring again before their turn."""
        library, read_at, turn = failed[0].library, self._read_at[failed], self._turn[failed[0]]
        due = sorted(
            (
                file
                for file in self._downloads
                if file[0].library == library
                and file not in self._fetched
                and self._read_at[file] <= read_at
                and self._turn[file[0]] <= turn
            ),
            key=lambda file: self._turn[file[0]],
            reverse=True,
        )
        self._renewals += 1
        names = list(dict.fromkeys(self._downloads[file].record for file in due))[:PAGE]
        found = {r["recordName"]: r for r in self._cloudkit.lookup(self._zones[library], names)}
        for file in due:
            source = self._downloads[file]
            fields = found.get(source.record, {}).get("fields", {})
            url = fields.get(f"{source.field}Res", {}).get("value", {}).get("downloadURL")
            if isinstance(url, str):
                self._downloads[file] = Download(source.record, source.field, url)
                self._read_at[file] = self._renewals
        if self._read_at[failed] != self._renewals:
            raise CloudKitError("its record is gone")


def _unavailable(error: CloudKitError, what: object) -> ICloudUnavailable:
    kind = SignInNeeded if isinstance(error, SessionExpired) else ICloudUnavailable
    return kind(f"{what}: {error}")
