from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from immich_icloud_sync.icloud.adapter import CloudKitPhotos
from immich_icloud_sync.icloud.cloudkit import LISTS, CloudKit, CloudKitError, SessionExpired
from immich_icloud_sync.icloud.model import Library, Photo, PhotoKey, Role
from immich_icloud_sync.icloud.port import (
    DownloadFailed,
    ICloudPhotos,
    ICloudUnavailable,
    SignInNeeded,
)
from tests.fakes.cloudkit import (
    CREATOR,
    MEMBER,
    PERSONAL_ZONE,
    SHARED_ZONE_NAME,
    FakeTransport,
    feed_page,
    personal_library,
)
from tests.fakes.records import case, content, one

ALICE = Library("personal", "alice")
SHOWN = [
    "photo", "located", "live", "edited", "edited_video", "slow_motion", "screenshot", "raw",
    "corrected", "captioned", "path_caption", "titled", "favorite", "hidden", "burst", "duplicate",
]  # fmt: skip


def adapter(transport: FakeTransport) -> CloudKitPhotos:
    return CloudKitPhotos("alice", CloudKit(transport))


def shown(*names: str) -> set[str]:
    """The asset record names of these cases that Photos shows."""
    return {
        asset["recordName"]
        for name in names
        for asset, _ in case(name)
        if asset["fields"].get("burstFlags", {}).get("value") != 2
    }


def records(photos: tuple[Photo, ...]) -> set[str]:
    return {photo.key.record for photo in photos}


def test_it_is_the_port() -> None:
    icloud: ICloudPhotos = adapter(personal_library())

    assert icloud.libraries() == [ALICE]


def test_a_shared_library_is_named_after_its_zone() -> None:
    transport = personal_library()
    shared = {"zoneName": "SharedSync-0000", "ownerRecordName": "_owner"}
    transport.zones += [{"zoneID": shared, "syncToken": "t"}, {"zoneID": {"zoneName": "Other"}}]

    assert adapter(transport).libraries() == [ALICE, Library("shared", "SharedSync-0000")]


def test_the_shared_library_of_a_member_is_read_in_the_shared_database() -> None:
    transport = personal_library()
    shared = Library("shared", SHARED_ZONE_NAME)
    zone = {"zoneName": SHARED_ZONE_NAME, "ownerRecordName": CREATOR}
    transport.shared_zones = [{"zoneID": zone}]
    transport.lists[LISTS["visible"]] = [one("shared_by_member")]
    transport.lists[LISTS["hidden"]] = []
    transport.query_token = "token-q"
    icloud = adapter(transport)

    changes = icloud.changes(shared, None)

    assert icloud.libraries() == [ALICE, shared]
    assert [photo.contributors for photo in changes.photos] == [(MEMBER,)]
    assert changes.cursor == "token-q"
    assert transport.databases[-1] == "shared"


def test_a_shared_library_seen_in_both_databases_is_one_library() -> None:
    transport = personal_library()
    zone = {"zoneName": SHARED_ZONE_NAME, "ownerRecordName": CREATOR}
    transport.zones.append({"zoneID": zone, "syncToken": "t"})
    transport.shared_zones = [{"zoneID": zone}]

    assert adapter(transport).libraries() == [ALICE, Library("shared", SHARED_ZONE_NAME)]


def test_the_account_says_who_it_is_among_contributors() -> None:
    transport = personal_library()
    icloud = adapter(transport)

    assert icloud.contributor() == icloud.contributor() == CREATOR
    assert transport.requests == []


def test_an_account_that_cannot_say_who_it_is_is_unavailable() -> None:
    icloud = CloudKitPhotos("alice", CloudKit(Failing(SessionExpired("HTTP 401"))))

    with pytest.raises(SignInNeeded, match="HTTP 401"):
        icloud.contributor()


def test_a_first_read_lists_every_photo_photos_shows_and_keeps_the_zone_token() -> None:
    changes = adapter(personal_library()).changes(ALICE, None)

    assert records(changes.photos) == shown(*SHOWN)
    assert changes.cursor == "token-0"
    assert changes.unreadable == ()
    assert [key.record for key in changes.deleted] == [one("deleted")[0]["recordName"]]


def test_a_first_read_takes_the_token_before_the_lists() -> None:
    transport = personal_library()

    adapter(transport).changes(ALICE, None)

    paths = [path for path, _ in transport.requests]
    assert paths[:2] == ["/zones/list", "/zones/list"]
    assert set(paths[2:]) == {"/records/query"}


def test_a_later_read_follows_the_feed_and_looks_up_masters_it_lacks() -> None:
    transport = personal_library()
    favorite, _ = one("favorite")
    live, live_master = one("live")
    deleted, deleted_master = one("deleted")
    remapped, _ = one(
        "remapped"
    )  # a duplicate merged into another photo: neither shown nor deleted
    _, located_master = one("located")
    transport.feed["token-0"] = feed_page(
        [favorite, live, live_master, deleted, deleted_master, remapped, located_master],
        then="token-1",
    )

    changes = adapter(transport).changes(ALICE, "token-0")

    assert records(changes.photos) == shown("favorite", "live")
    assert changes.deleted == (PhotoKey(ALICE, deleted["recordName"]),)
    assert changes.cursor == "token-1"
    [lookup] = [body for path, body in transport.requests if path == "/records/lookup"]
    assert lookup["records"] == [
        {"recordName": favorite["fields"]["masterRef"]["value"]["recordName"]}
    ]


def test_a_refused_cursor_reads_the_library_again_in_full() -> None:
    transport = personal_library()
    transport.feed["old"] = {"zoneID": PERSONAL_ZONE, "serverErrorCode": "BAD_REQUEST"}

    changes = adapter(transport).changes(ALICE, "old")

    assert records(changes.photos) == shown(*SHOWN)
    assert changes.cursor == "token-0"


def test_a_photo_that_cannot_be_read_is_reported_and_the_others_kept() -> None:
    transport = personal_library()
    photo, master = one("photo")
    del master["fields"]["resOriginalRes"]
    transport.feed["token-0"] = feed_page([photo, master, *one("located")], then="token-1")

    changes = adapter(transport).changes(ALICE, "token-0")

    assert records(changes.photos) == shown("located")
    assert changes.unreadable == (f"{photo['recordName']}: no resOriginal in its master",)


def test_an_asset_whose_master_is_gone_is_reported() -> None:
    transport = personal_library()
    photo, master = one("photo")
    del transport.records[master["recordName"]]
    transport.feed["token-0"] = feed_page([photo], then="token-1")

    changes = adapter(transport).changes(ALICE, "token-0")

    assert changes.unreadable == (f"{photo['recordName']}: its master is missing",)


class Failing:
    def __init__(self, error: CloudKitError) -> None:
        self.error = error

    def post(self, database: str, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # noqa: ARG002
        raise self.error

    def caller(self) -> str:
        raise self.error

    def stream(self, url: str) -> Iterator[bytes]:  # noqa: ARG002  # pragma: no cover
        raise self.error


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (SessionExpired("HTTP 401"), "personal:alice: HTTP 401"),
        (CloudKitError("HTTP 503"), "personal:alice: HTTP 503"),
    ],
)
def test_a_library_that_cannot_be_read_is_unavailable(error: CloudKitError, message: str) -> None:
    icloud = CloudKitPhotos("alice", CloudKit(Failing(error)))

    with pytest.raises(ICloudUnavailable, match=message):
        icloud.changes(ALICE, None)


def test_zones_that_hold_no_photos_are_passed_over() -> None:
    transport = personal_library()
    transport.zones.insert(0, {"zoneID": {"zoneName": "CMM"}, "syncToken": "t"})

    assert adapter(transport).changes(ALICE, None).cursor == "token-0"


def test_libraries_that_cannot_be_listed_are_unavailable() -> None:
    icloud = CloudKitPhotos("alice", CloudKit(Failing(SessionExpired("HTTP 401"))))

    with pytest.raises(ICloudUnavailable, match="HTTP 401"):
        icloud.libraries()


def test_a_zone_that_is_not_there_is_unavailable() -> None:
    transport = personal_library()
    transport.zones = []

    with pytest.raises(ICloudUnavailable, match="personal:alice: no PrimarySync zone"):
        adapter(transport).changes(ALICE, None)


def test_a_zone_without_a_token_is_unavailable() -> None:
    transport = personal_library()
    del transport.zones[0]["syncToken"]

    with pytest.raises(ICloudUnavailable, match="PrimarySync has no sync token"):
        adapter(transport).changes(ALICE, None)


def read(transport: FakeTransport, name: str) -> tuple[CloudKitPhotos, Photo]:
    icloud = adapter(transport)
    asset, _ = case(name)[0]
    [photo] = [p for p in icloud.changes(ALICE, None).photos if p.key.record == asset["recordName"]]
    return icloud, photo


def test_a_download_writes_the_file_named_in_its_url(tmp_path: Path) -> None:
    transport = personal_library()
    icloud, live = read(transport, "live")

    icloud.download(live, Role.LIVE_VIDEO, tmp_path / "file")

    assert (tmp_path / "file").read_bytes() == content("live", "master", "resOriginalVidCompl")
    assert transport.streams[-1].split("/")[-1].startswith("IMG_0003.MOV?")


def test_an_expired_url_is_asked_for_again(tmp_path: Path) -> None:
    transport = personal_library()
    icloud, edited = read(transport, "edited")
    asset, _ = one("edited")
    url = asset["fields"]["resJPEGFullRes"]["value"]["downloadURL"]
    fresh = url.replace("/B/", "/B/fresh-")
    transport.files[fresh] = transport.files.pop(url)
    asset["fields"]["resJPEGFullRes"]["value"]["downloadURL"] = fresh
    transport.records[asset["recordName"]] = asset

    icloud.download(edited, Role.EDITED, tmp_path / "file")

    assert (tmp_path / "file").read_bytes() == content("edited", "asset", "resJPEGFull")
    assert transport.requests[-1][0] == "/records/lookup"


def expire_every_url(transport: FakeTransport) -> None:
    """Give every file a new URL, as iCloud does when the ones read before expire (F22)."""
    for record in transport.records.values():
        for entry in record["fields"].values():
            if entry["type"] == "ASSETID" and entry["value"]["downloadURL"] in transport.files:
                url = entry["value"]["downloadURL"]
                fresh = url.replace("/B/", "/B/fresh-")
                transport.files[fresh] = transport.files.pop(url)
                entry["value"]["downloadURL"] = fresh


def lookups(transport: FakeTransport) -> list[set[str]]:
    return [
        {entry["recordName"] for entry in body["records"]}
        for path, body in transport.requests
        if path == "/records/lookup"
    ]


def in_import_order(icloud: CloudKitPhotos) -> list[Photo]:
    """The photos of the library, newest first, as a pass imports them."""
    photos = icloud.changes(ALICE, None).photos
    return sorted(photos, key=lambda photo: (photo.taken_at, photo.key.record), reverse=True)


def test_an_expired_url_renews_the_files_due_after_it_in_one_lookup(tmp_path: Path) -> None:
    transport = personal_library()
    icloud = adapter(transport)
    photos = in_import_order(icloud)
    before = len(lookups(transport))
    expire_every_url(transport)

    icloud.download(photos[2], Role.ORIGINAL, tmp_path / "first")
    icloud.download(photos[3], Role.ORIGINAL, tmp_path / "second")

    assert (tmp_path / "second").stat().st_size == photos[3].resource(Role.ORIGINAL).size
    assert len(lookups(transport)) == before + 1


def test_a_file_due_before_the_expired_one_is_not_renewed(tmp_path: Path) -> None:
    transport = personal_library()
    icloud = adapter(transport)
    photos = in_import_order(icloud)
    _, master = one("photo")
    expire_every_url(transport)

    icloud.download(photos[-1], Role.ORIGINAL, tmp_path / "file")

    assert lookups(transport)[-1] == {master["recordName"]}


def test_renewing_asks_for_one_page_of_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("immich_icloud_sync.icloud.adapter.PAGE", 1)
    transport = personal_library()
    icloud = adapter(transport)
    photos = in_import_order(icloud)
    before = len(lookups(transport))
    expire_every_url(transport)

    icloud.download(photos[2], Role.ORIGINAL, tmp_path / "first")
    icloud.download(photos[3], Role.ORIGINAL, tmp_path / "second")

    assert len(lookups(transport)) == before + 2
    assert all(len(names) == 1 for names in lookups(transport)[before:])


def test_a_file_already_downloaded_is_not_renewed(tmp_path: Path) -> None:
    transport = personal_library()
    icloud = adapter(transport)
    photos = {photo.key.record: photo for photo in icloud.changes(ALICE, None).photos}
    asset, master = one("photo")
    other_asset, other_master = one("located")
    icloud.download(photos[asset["recordName"]], Role.ORIGINAL, tmp_path / "first")
    expire_every_url(transport)

    icloud.download(photos[other_asset["recordName"]], Role.ORIGINAL, tmp_path / "second")

    assert master["recordName"] not in lookups(transport)[-1]
    assert other_master["recordName"] in lookups(transport)[-1]


def test_a_file_that_is_not_the_one_icloud_describes_is_refused(tmp_path: Path) -> None:
    transport = personal_library()
    icloud, photo = read(transport, "photo")
    _, master = one("photo")
    transport.files[master["fields"]["resOriginalRes"]["value"]["downloadURL"]] = b"something else"

    with pytest.raises(DownloadFailed, match=r"IMG_0001\.JPG: not the file iCloud describes"):
        icloud.download(photo, Role.ORIGINAL, tmp_path / "file")


def test_a_file_iCloud_no_longer_serves_fails_alone(tmp_path: Path) -> None:  # noqa: N802
    transport = personal_library()
    icloud, photo = read(transport, "photo")
    transport.files.clear()

    with pytest.raises(DownloadFailed, match=r"IMG_0001\.JPG: HTTP 403"):
        icloud.download(photo, Role.ORIGINAL, tmp_path / "file")


def test_a_file_whose_record_is_gone_fails_alone(tmp_path: Path) -> None:
    transport = personal_library()
    icloud, photo = read(transport, "photo")
    transport.files.clear()
    transport.records.clear()

    with pytest.raises(DownloadFailed, match=r"IMG_0001\.JPG: its record is gone"):
        icloud.download(photo, Role.ORIGINAL, tmp_path / "file")


def test_an_expired_session_during_a_download_makes_the_account_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = personal_library()
    icloud, photo = read(transport, "photo")
    transport.files.clear()

    def expired(database: str, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:  # noqa: ARG001
        raise SessionExpired("HTTP 401")

    monkeypatch.setattr(transport, "post", expired)

    with pytest.raises(ICloudUnavailable, match="HTTP 401"):
        icloud.download(photo, Role.ORIGINAL, tmp_path / "file")
