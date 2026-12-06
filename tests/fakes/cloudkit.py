"""A fake CloudKit endpoint, behaving as the real one was seen to (design F11, F16, F17)."""

import json
from collections.abc import Iterator, Mapping, Sequence
from functools import cache
from typing import Any

from immich_icloud_sync.icloud.cloudkit import LISTS, RECENTLY_DELETED, CloudKitError
from tests.fakes import records

type Record = dict[str, Any]

CREATOR = "_" + "a" * 32  # as in the fixture: the user who created the Shared Library
MEMBER = "_" + "b" * 32
SHARED_ZONE_NAME = "SharedSync-00000000-0000-4000-8000-000000000000"
PERSONAL_ZONE = {
    "zoneName": "PrimarySync",
    "ownerRecordName": "_00000000000000000000000000000000",
    "zoneType": "REGULAR_CUSTOM_ZONE",
}


class FakeTransport:
    """Serves zones, indexed lists, a change feed, lookups and files; records every request.

    An indexed list is served from `lists`, newest first, a pair of asset and master per photo; a
    start rank past its end gets the first page again (F17). The change feed is served from `feed`:
    the page each token leads to. Lookups find `records` by name. A file is served from `files` by
    URL; an unknown URL fails as an expired one does.
    """

    def __init__(self) -> None:
        self.zones: list[Record] = [{"zoneID": PERSONAL_ZONE, "syncToken": "token-0"}]
        self.shared_zones: list[Record] = []  # zones of the `shared` database
        self.user = CREATOR
        self.query_token: str | None = None  # the token a list's answer carries
        self.lists: dict[str, list[tuple[Record, Record]]] = {}
        self.feed: dict[str, Record] = {}
        self.records: dict[str, Record] = {}
        self.files: dict[str, bytes] = {}
        self.requests: list[tuple[str, Any]] = []
        self.databases: list[str] = []
        self.streams: list[str] = []

    def post(self, database: str, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        self.requests.append((path, json.loads(json.dumps(body))))
        self.databases.append(database)
        match path:
            case "/zones/list":
                return {"zones": self.zones if database == "private" else self.shared_zones}
            case "/records/query":
                answer: dict[str, Any] = {"records": self._page(body)}
                if self.query_token is not None:
                    answer["syncToken"] = self.query_token
                return answer
            case "/changes/zone":
                [zone] = body["zones"]
                return {"zones": [self.feed[zone.get("syncToken", "")]]}
            case "/records/lookup":
                return {"records": [self._lookup(entry["recordName"]) for entry in body["records"]]}
        raise AssertionError(f"the fake does not serve {path}")

    def caller(self) -> str:
        return self.user

    def stream(self, url: str) -> Iterator[bytes]:
        self.streams.append(url)
        data = next(
            (data for template, data in self.files.items() if _matches(template, url)), None
        )
        if data is None:
            raise CloudKitError("HTTP 403 on asset GET")
        yield data[: len(data) // 2]
        yield data[len(data) // 2 :]

    def serve(self, *pairs: tuple[Record, Record | None]) -> None:
        """Make the files of these records downloadable and their records found by name."""
        for asset, master in pairs:
            for record in (asset, master):
                if record is None:
                    continue
                self.records[record["recordName"]] = record
                for name, entry in record["fields"].items():
                    if entry["type"] == "ASSETID":
                        self.files[entry["value"]["downloadURL"]] = _content(record, name)

    def _page(self, body: Mapping[str, Any]) -> list[Record]:
        query = body["query"]
        start = next(
            f["fieldValue"]["value"] for f in query["filterBy"] if f["fieldName"] == "startRank"
        )
        pairs = self.lists.get(query["recordType"], [])
        if start >= len(pairs):
            start = 0
        page = pairs[start : start + body["resultsLimit"] // 2]
        return [record for pair in page for record in pair]

    def _lookup(self, name: str) -> Record:
        return self.records.get(name, {"recordName": name, "serverErrorCode": "NOT_FOUND"})


HIDDEN_CASES = ("hidden",)
LEFT_OUT_CASES = ("deleted", "remapped", "sparse")  # Photos does not show them


def personal_library() -> FakeTransport:
    """A personal zone holding every case of the fixture, listed as iCloud lists them."""
    transport = FakeTransport()
    visible: list[tuple[Record, Record]] = []
    hidden: list[tuple[Record, Record]] = []
    deleted: list[tuple[Record, Record]] = []
    for name in records.cases():
        for asset, master in records.case(name):
            transport.serve((asset, master))
            if name in LEFT_OUT_CASES or name.startswith("shared_") or master is None:
                if name == "deleted" and master is not None:
                    deleted.append((asset, master))
                continue
            if asset["fields"].get("burstFlags", {}).get("value") == 2:  # a frame left out
                continue
            (hidden if name in HIDDEN_CASES else visible).append((asset, master))
    transport.lists = {
        LISTS["visible"]: visible,
        LISTS["hidden"]: hidden,
        RECENTLY_DELETED: deleted,
    }
    return transport


def feed_page(records: Sequence[Record], *, then: str, more: bool = False) -> Record:
    """A page of the change feed, leading to the token `then`."""
    return {
        "zoneID": PERSONAL_ZONE,
        "records": list(records),
        "syncToken": then,
        "moreComing": more,
    }


def _matches(template: str, url: str) -> bool:
    """Whether `url` is the download URL `template` with a file name in place of `${f}`."""
    head, _, tail = template.partition("${f}")
    return url.startswith(head) and url.endswith(tail) and "/" not in url[len(head) : -len(tail)]


def _content(record: Record, field: str) -> bytes:
    """The content the fixture describes for a file: see `tests/fakes/records.py`."""
    case_name, kind = _cases()[record["recordName"]]
    return records.content(case_name, kind, field.removesuffix("Res"))


@cache
def _cases() -> dict[str, tuple[str, str]]:
    """The case and the kind ("asset" or "master") of each record of the fixture."""
    found: dict[str, tuple[str, str]] = {}
    for name in records.cases():
        for asset, master in records.case(name):
            found.setdefault(asset["recordName"], (name, "asset"))
            if master is not None:
                found.setdefault(master["recordName"], (name, "master"))
    return found
