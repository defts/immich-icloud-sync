"""CloudKit requests of iCloud Photos: zones, indexed lists, the change feed, lookups, files.

An account's photos sit in two databases of the photos container: `private` holds its personal
library, and the Shared Library when the account created it; `shared` holds the Shared Library
of the other members (design F14). Every request goes through `CloudKit._post`, which refuses
anything but a read (design §8.1).
"""

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

type Record = Mapping[str, Any]
type Database = Literal["private", "shared"]

DATABASES: tuple[Database, ...] = ("private", "shared")
READS = frozenset({"/zones/list", "/records/query", "/records/lookup", "/changes/zone"})

# The indexed lists of a zone that hold every photo Photos shows: asset and master pairs, newest
# first whatever the direction asked (F17).
LISTS = {
    "visible": "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
    "hidden": "CPLAssetAndMasterHiddenByAssetDate",
}
RECENTLY_DELETED = "CPLAssetAndMasterDeletedByExpungedDate"  # F13
PHOTO_RECORDS = ["CPLAsset", "CPLMaster"]
PAGE = 200  # records asked for per request; CloudKit sends at most about that many
OVERLAP = 5  # photos of a list read again on the next page, in case a deletion shifts the ranks
REFUSED_CURSOR = frozenset({"BAD_REQUEST", "CHANGE_TOKEN_EXPIRED"})


class Transport(Protocol):
    """CloudKit's web service, through an authenticated session.

    Raises SessionExpired when the session is refused, CloudKitError for any other failure.
    """

    def post(self, database: Database, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        """POST to a path of one of the photos container's databases."""
        ...

    def stream(self, url: str) -> Iterator[bytes]:
        """The content at a download URL, in chunks."""
        ...

    def caller(self) -> str:
        """The user record name of the signed-in account."""
        ...


class CloudKitError(Exception):
    """A request failed, or CloudKit answered it with an error."""


class SessionExpired(CloudKitError):
    """iCloud no longer takes the session: someone has to sign in again."""


class CursorRefused(CloudKitError):
    """CloudKit no longer takes a sync token: the zone has to be read in full again."""


class NotARead(Exception):
    """A request that could change iCloud was about to be sent. It never is."""


@dataclass(frozen=True)
class Zone:
    name: str
    id: Mapping[str, Any]  # the zoneID object, as CloudKit gives it and expects it back
    token: str | None  # the zone's current sync token, when `zones/list` gives it
    database: Database = "private"


@dataclass(frozen=True)
class Listing:
    records: list[Record]
    token: str | None  # the zone's sync token, as the first page gave it


@dataclass(frozen=True)
class ZoneChanges:
    records: list[Record]  # photo records, and tombstones of deleted ones
    token: str  # where the next read starts


class CloudKit:
    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def zones(self) -> list[Zone]:
        """The zones of both databases."""
        return [
            Zone(str(zone["zoneID"]["zoneName"]), zone["zoneID"], zone.get("syncToken"), database)
            for database in DATABASES
            for zone in self._post(database, "/zones/list", {}).get("zones", [])
            if not zone.get("deleted")
        ]

    def listed(self, zone: Zone, list_type: str) -> Listing:
        """Every record of an indexed list.

        Paging ends with a page that brings nothing new: past its end, a list starts over (F17).
        """
        records: list[Record] = []
        seen: set[str] = set()
        start, token = 0, None
        while True:
            query = {"recordType": list_type, "filterBy": [_rank(start), _ascending()]}
            body = {"query": query, "resultsLimit": PAGE, "zoneID": zone.id}
            answer = self._post(zone.database, "/records/query", body)
            if token is None:
                token = answer.get("syncToken")
            page = answer.get("records", [])
            new = [record for record in page if record.get("recordName") not in seen]
            if not new:
                return Listing(records, token)
            records += new
            seen.update(str(record["recordName"]) for record in new)
            photos = sum(1 for record in page if record.get("recordType") == "CPLAsset")
            start += max(photos - OVERLAP, 1)

    def changes(self, zone: Zone, token: str) -> ZoneChanges:
        """The photo records changed in `zone` since `token`, following every page (F16)."""
        records: list[Record] = []
        while True:
            request = {"zoneID": zone.id, "syncToken": token, "desiredRecordTypes": PHOTO_RECORDS}
            body = {"zones": [request], "resultsLimit": PAGE}
            [entry] = self._post(zone.database, "/changes/zone", body)["zones"]
            code = entry.get("serverErrorCode")
            if code is not None:
                kind = CursorRefused if code in REFUSED_CURSOR else CloudKitError
                raise kind(f"{zone.name}: {code} {entry.get('reason', '')}".rstrip())
            records += entry.get("records", [])
            token = str(entry["syncToken"])
            if not entry.get("moreComing"):
                return ZoneChanges(records, token)

    def lookup(self, zone: Zone, names: Collection[str]) -> list[Record]:
        """The records of these names that exist."""
        wanted, found = list(names), []
        for start in range(0, len(wanted), PAGE):
            batch = [{"recordName": name} for name in wanted[start : start + PAGE]]
            body = {"records": batch, "zoneID": zone.id}
            answer = self._post(zone.database, "/records/lookup", body)
            found += [r for r in answer.get("records", []) if "serverErrorCode" not in r]
        return found

    def caller(self) -> str:
        return self._transport.caller()

    def stream(self, url: str) -> Iterator[bytes]:
        return self._transport.stream(url)

    def _post(self, database: Database, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if path not in READS:
            raise NotARead(f"{path} is not a read: nothing is ever written to iCloud")
        return self._transport.post(database, path, body)


def _rank(start: int) -> dict[str, Any]:
    return {"fieldName": "startRank", "comparator": "EQUALS", "fieldValue": _int(start)}


def _ascending() -> dict[str, Any]:
    value = {"type": "STRING", "value": "ASCENDING"}
    return {"fieldName": "direction", "comparator": "EQUALS", "fieldValue": value}


def _int(value: int) -> dict[str, Any]:
    return {"type": "INT64", "value": value}
