from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import pytest

from immich_icloud_sync.icloud.cloudkit import (
    LISTS,
    CloudKit,
    CloudKitError,
    CursorRefused,
    NotARead,
    Zone,
)
from tests.fakes.cloudkit import PERSONAL_ZONE, FakeTransport, feed_page
from tests.fakes.records import Record, assets, masters

VISIBLE = LISTS["visible"]
ZONE = Zone("PrimarySync", PERSONAL_ZONE, "token-0")


def pairs(count: int) -> list[tuple[Record, Record]]:
    """`count` distinct photos, each an asset and its master."""
    asset, master = assets()[0], masters()[0]
    made = []
    for n in range(count):
        a, m = dict(asset), dict(master)
        a["recordName"], m["recordName"] = f"A{n:04d}", f"M{n:04d}"
        made.append((a, m))
    return made


def names(records: Sequence[Mapping[str, Any]]) -> list[str]:
    return [record["recordName"] for record in records]


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


def test_zones_come_with_their_current_token(transport: FakeTransport) -> None:
    transport.zones.append({"zoneID": {"zoneName": "Other"}, "deleted": True})

    assert CloudKit(transport).zones() == [ZONE]


def test_a_zone_without_a_token_is_listed_without_one(transport: FakeTransport) -> None:
    del transport.zones[0]["syncToken"]

    assert CloudKit(transport).zones() == [Zone("PrimarySync", PERSONAL_ZONE, None)]


@pytest.mark.parametrize("count", [0, 1, 99, 100, 101, 250])
def test_an_indexed_list_is_read_to_its_end(transport: FakeTransport, count: int) -> None:
    transport.lists[VISIBLE] = pairs(count)

    records = CloudKit(transport).listed(ZONE, VISIBLE).records

    expected = [name for pair in pairs(count) for name in names(list(pair))]
    assert sorted(names(records)) == sorted(expected)
    assert len(records) == len(set(names(records)))


def test_a_list_keeps_the_token_its_first_answer_gave(transport: FakeTransport) -> None:
    transport.lists[VISIBLE] = pairs(3)
    transport.query_token = "token-9"

    assert CloudKit(transport).listed(ZONE, VISIBLE).token == "token-9"


def test_zones_of_the_shared_database_are_listed_too(transport: FakeTransport) -> None:
    shared = {"zoneName": "SharedSync-0000", "ownerRecordName": "_creator"}
    transport.shared_zones = [{"zoneID": shared}]

    zones = CloudKit(transport).zones()

    assert zones == [ZONE, Zone("SharedSync-0000", shared, None, "shared")]


def test_requests_go_to_the_database_of_their_zone(transport: FakeTransport) -> None:
    shared = Zone("SharedSync-0000", {"zoneName": "SharedSync-0000"}, None, "shared")
    transport.feed["t"] = feed_page([], then="t")

    CloudKit(transport).changes(shared, "t")
    CloudKit(transport).lookup(shared, ["M1"])
    CloudKit(transport).listed(shared, VISIBLE)

    assert set(transport.databases) == {"shared"}


def test_the_caller_is_the_signed_in_account(transport: FakeTransport) -> None:
    transport.user = "_me"

    assert CloudKit(transport).caller() == "_me"


def test_pages_of_a_list_overlap_so_that_a_deletion_cannot_hide_a_photo(
    transport: FakeTransport,
) -> None:
    transport.lists[VISIBLE] = pairs(250)

    CloudKit(transport).listed(ZONE, VISIBLE)

    starts = [
        body["query"]["filterBy"][0]["fieldValue"]["value"]
        for path, body in transport.requests
        if path == "/records/query"
    ]
    assert starts[:3] == [0, 95, 190]


def change_feed(transport: FakeTransport, pages: dict[str, Record]) -> None:
    transport.feed.update(pages)


def test_changes_are_read_until_no_more_are_coming(transport: FakeTransport) -> None:
    (a1, m1), (a2, m2) = pairs(2)
    change_feed(
        transport,
        {
            "token-0": feed_page([a1, m1], then="token-1", more=True),
            "token-1": feed_page([], then="token-2", more=True),
            "token-2": feed_page([a2, m2], then="token-3"),
        },
    )

    changes = CloudKit(transport).changes(ZONE, "token-0")

    assert names(changes.records) == ["A0000", "M0000", "A0001", "M0001"]
    assert changes.token == "token-3"


def test_only_photo_records_are_asked_for(transport: FakeTransport) -> None:
    change_feed(transport, {"token-0": feed_page([], then="token-0")})

    CloudKit(transport).changes(ZONE, "token-0")

    [(_, body)] = transport.requests
    assert body["zones"][0]["desiredRecordTypes"] == ["CPLAsset", "CPLMaster"]


@pytest.mark.parametrize("code", ["BAD_REQUEST", "CHANGE_TOKEN_EXPIRED"])
def test_a_refused_cursor_says_so(transport: FakeTransport, code: str) -> None:
    error = {"zoneID": PERSONAL_ZONE, "serverErrorCode": code, "reason": "Unknown sync type"}
    change_feed(transport, {"token-0": error})

    with pytest.raises(CursorRefused, match=f"PrimarySync: {code}"):
        CloudKit(transport).changes(ZONE, "token-0")


def test_another_zone_error_is_a_failure(transport: FakeTransport) -> None:
    error = {"zoneID": PERSONAL_ZONE, "serverErrorCode": "SERVICE_UNAVAILABLE", "retryAfter": 30}
    change_feed(transport, {"token-0": error})

    with pytest.raises(CloudKitError, match="PrimarySync: SERVICE_UNAVAILABLE") as failure:
        CloudKit(transport).changes(ZONE, "token-0")
    assert not isinstance(failure.value, CursorRefused)


def test_records_are_looked_up_by_name_and_missing_ones_left_out(
    transport: FakeTransport,
) -> None:
    found = {f"M{n:04d}": {"recordName": f"M{n:04d}", "fields": {}} for n in range(250)}
    transport.records.update(found)

    records = CloudKit(transport).lookup(ZONE, [*found, "gone"])

    assert names(records) == list(found)
    sizes = [len(body["records"]) for path, body in transport.requests]
    assert sizes == [200, 51]


def test_no_lookup_is_sent_for_no_name(transport: FakeTransport) -> None:
    assert CloudKit(transport).lookup(ZONE, []) == []
    assert transport.requests == []


class Writer:
    """A transport that would accept anything."""

    def post(self, database: str, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # noqa: ARG002  # pragma: no cover
        raise AssertionError(f"{path} reached the transport")

    def stream(self, url: str) -> Iterator[bytes]:  # pragma: no cover
        raise AssertionError(url)

    def caller(self) -> str:  # pragma: no cover
        raise AssertionError("caller")


@pytest.mark.parametrize("path", ["/records/modify", "/zones/modify", "/assets/upload", "/x"])
def test_a_request_that_is_not_a_read_never_leaves(path: str) -> None:
    cloudkit = CloudKit(Writer())

    with pytest.raises(NotARead, match=path):
        cloudkit._post("private", path, {})  # the guard itself is under test
