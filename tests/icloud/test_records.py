"""CloudKit records read as photos, on anonymised real records (`fixtures/records.json`)."""

from datetime import datetime

import pytest

from immich_icloud_sync.icloud.model import Camera, Library, Photo, PhotoKey, Resource, Role
from immich_icloud_sync.icloud.records import (
    Download,
    UnreadableRecord,
    decode,
    deleted_in_photos,
    in_library,
)
from tests.fakes.fingerprint import fingerprint_of
from tests.fakes.records import Record, case, content, one

ALICE = Library("personal", "alice")
SHARED = Library("shared", "SharedSync-00000000-0000-4000-8000-000000000000")
CREATOR, MEMBER = "_" + "a" * 32, "_" + "b" * 32


def photo_of(name: str) -> Photo:
    asset, master = one(name)
    return decode(asset, master, ALICE).photo


def resource(role: Role, filename: str, size: int, *source: str) -> Resource:
    return Resource(role, filename, size, fingerprint_of(content(*source)))


def test_a_photo_is_its_asset_with_the_file_of_its_master() -> None:
    asset, _ = one("photo")

    assert photo_of("photo") == Photo(
        key=PhotoKey(ALICE, asset["recordName"]),
        taken_at=datetime.fromisoformat("2026-11-03T11:00:00+02:00"),
        resources=(resource(Role.ORIGINAL, "IMG_0001.JPG", 32, "photo", "master", "resOriginal"),),
        camera=Camera("Apple", "iPhone 15 Pro"),
    )


def test_the_date_is_the_one_photos_shows_in_the_zone_it_was_taken_in() -> None:
    corrected = photo_of("corrected")

    assert corrected.taken_at == datetime.fromisoformat("2026-11-11T11:00:00+02:00")
    assert corrected.taken_at.utcoffset() is not None


def test_a_photo_without_its_time_zone_is_dated_in_utc() -> None:
    asset, master = one("photo")
    del asset["fields"]["timeZoneOffset"]

    taken = decode(asset, master, ALICE).photo

    assert taken.taken_at == datetime.fromisoformat("2026-11-03T09:00:00+00:00")


def test_a_photo_without_a_date_is_dated_when_its_file_was_created() -> None:
    asset, master = one("corrected")
    del asset["fields"]["assetDate"]

    taken = decode(asset, master, ALICE).photo.taken_at

    assert taken.date().isoformat() == "2023-11-29"


def test_a_place_is_read_from_the_asset() -> None:
    place = photo_of("located").place

    assert place is not None
    assert (place.latitude, place.longitude) == pytest.approx((48.8604, 2.2965))
    assert photo_of("photo").place is None


def test_the_caption_is_the_description_written_in_photos() -> None:
    assert photo_of("captioned").caption == "Fireworks over the river"
    assert photo_of("path_caption").caption == "DCIM\\100GOPRO\\G0010001.JPG"
    assert photo_of("titled").caption == "Fireworks over the river"
    assert photo_of("photo").caption is None


def test_a_title_stands_in_for_a_missing_or_empty_description() -> None:
    asset, master = one("titled")
    asset["fields"]["extendedDescEnc"]["value"] = ""

    assert decode(asset, master, ALICE).photo.caption == "Summer evening"


def test_a_shared_photo_says_who_contributed_it() -> None:
    assert photo_of("shared_by_creator").contributors == (CREATOR,)
    assert photo_of("shared_by_member").contributors == (MEMBER,)
    assert photo_of("photo").contributors == ()


def test_a_photo_with_several_contributors_keeps_them_in_order() -> None:
    asset, master = one("shared_by_member")
    references = asset["fields"]["contributors"]["value"]
    references.append(dict(references[0], recordName=CREATOR))
    references.append(dict(references[0], recordName=MEMBER))
    references.extend(["not a reference", {}, {"recordName": 123}, {"recordName": ""}])

    assert decode(asset, master, SHARED).photo.contributors == (MEMBER, CREATOR)


def test_the_camera_comes_from_the_file() -> None:
    assert photo_of("shared_camera").camera == Camera("Canon", "EOS R6")
    assert photo_of("photo").camera == Camera("Apple", "iPhone 15 Pro")


def test_a_file_without_a_camera_has_none() -> None:
    asset, master = one("photo")
    del master["fields"]["mediaMetaDataEnc"]

    assert decode(asset, master, ALICE).photo.camera is None


def test_flags_are_read_from_the_asset() -> None:
    assert (photo_of("favorite").favorite, photo_of("favorite").hidden) == (True, False)
    assert (photo_of("hidden").favorite, photo_of("hidden").hidden) == (False, True)


def test_a_live_photo_has_its_video_named_after_its_still() -> None:
    assert photo_of("live").resources == (
        resource(Role.ORIGINAL, "IMG_0003.JPG", 31, "live", "master", "resOriginal"),
        resource(Role.LIVE_VIDEO, "IMG_0003.MOV", 39, "live", "master", "resOriginalVidCompl"),
    )


def test_an_edited_photo_has_its_rendering_from_the_asset() -> None:
    assert photo_of("edited").resource(Role.EDITED) == resource(
        Role.EDITED, "IMG_E0004.JPG", 32, "edited", "asset", "resJPEGFull"
    )


def test_an_edited_video_has_its_rendered_video_not_its_poster() -> None:
    assert photo_of("edited_video").resource(Role.EDITED) == resource(
        Role.EDITED, "IMG_E0005.MOV", 37, "edited_video", "asset", "resVidFull"
    )


def test_the_rendering_of_a_raw_original_is_not_an_edit() -> None:
    raw = photo_of("raw")

    assert raw.filename == "IMG_0008.DNG"
    assert raw.resource(Role.EDITED) == resource(
        Role.EDITED, "IMG_E0008.JPG", 29, "raw", "asset", "resJPEGFull"
    )


def test_a_video_says_so() -> None:
    assert photo_of("edited_video").video
    assert not photo_of("live").video


def test_a_slow_motion_video_without_rendering_is_its_original() -> None:
    assert photo_of("slow_motion").roles == {Role.ORIGINAL}


def test_a_photo_duplicated_in_photos_is_two_photos_of_one_file() -> None:
    first, second = (
        decode(asset, master, ALICE).photo for asset, master in case("duplicate") if master
    )

    assert first.key != second.key
    assert first.resource(Role.ORIGINAL) == second.resource(Role.ORIGINAL)
    assert first.roles == {Role.ORIGINAL}
    assert second.roles == {Role.ORIGINAL, Role.EDITED}


@pytest.mark.parametrize(
    "name",
    [
        "photo",
        "located",
        "live",
        "edited",
        "edited_video",
        "slow_motion",
        "screenshot",
        "raw",
        "corrected",
        "captioned",
        "path_caption",
        "titled",
        "favorite",
        "hidden",
        "duplicate",
        "shared_by_creator",
        "shared_by_member",
        "shared_camera",
    ],
)
def test_photos_of_the_library_are_in_it(name: str) -> None:
    assert all(in_library(asset) for asset, _ in case(name))


@pytest.mark.parametrize("name", ["deleted", "remapped", "sparse"])
def test_what_photos_does_not_show_is_not_in_the_library(name: str) -> None:
    assert not any(in_library(asset) for asset, _ in case(name))


def test_only_the_kept_frame_of_a_burst_is_in_the_library() -> None:
    kept = [
        asset["fields"]["burstFlags"]["value"] for asset, _ in case("burst") if in_library(asset)
    ]

    assert kept == [16]


def test_each_file_says_where_to_download_it() -> None:
    asset, master = one("live")

    downloads = decode(asset, master, ALICE).downloads

    assert downloads[Role.LIVE_VIDEO] == Download(
        record=master["recordName"],
        field="resOriginalVidCompl",
        url=master["fields"]["resOriginalVidComplRes"]["value"]["downloadURL"],
    )
    edited_asset, edited_master = one("edited")
    edited = decode(edited_asset, edited_master, ALICE)
    assert edited.downloads[Role.EDITED].record == edited_asset["recordName"]


def unreadable(asset: Record, master: Record) -> str:
    with pytest.raises(UnreadableRecord) as error:
        decode(asset, master, ALICE)
    return str(error.value)


def test_a_master_without_its_original_is_unreadable() -> None:
    asset, master = one("photo")
    del master["fields"]["resOriginalRes"]

    assert unreadable(asset, master) == f"{asset['recordName']}: no resOriginal in its master"


def test_a_master_without_a_file_name_is_unreadable() -> None:
    asset, master = one("photo")
    del master["fields"]["filenameEnc"]

    assert unreadable(asset, master) == f"{asset['recordName']}: its master has no file name"


def test_a_file_without_its_download_is_unreadable() -> None:
    asset, master = one("live")
    del master["fields"]["resOriginalVidComplRes"]["value"]["downloadURL"]

    assert (
        unreadable(asset, master) == f"{asset['recordName']}: resOriginalVidComplRes is not a file"
    )


def test_a_photo_without_any_date_is_unreadable() -> None:
    asset, master = one("photo")
    del asset["fields"]["assetDate"]
    del master["fields"]["originalCreationDate"]

    assert unreadable(asset, master) == f"{asset['recordName']}: no date"


def test_a_place_that_cannot_be_read_makes_the_photo_unreadable() -> None:
    asset, master = one("located")
    asset["fields"]["locationEnc"]["value"] = "bm90IGEgcGxpc3Q="

    assert unreadable(asset, master).startswith(f"{asset['recordName']}: ")


def test_a_master_of_another_asset_is_refused() -> None:
    asset, _ = one("photo")
    _, master = one("located")

    assert unreadable(asset, master) == f"{asset['recordName']}: not the master it refers to"


def test_a_photo_deleted_in_photos_says_so_in_its_record() -> None:
    assert all(deleted_in_photos(asset) for asset, _ in case("deleted"))
    assert not any(deleted_in_photos(asset) for asset, _ in case("photo"))
    assert not any(deleted_in_photos(asset) for asset, _ in case("remapped"))
    assert not any(deleted_in_photos(asset) for asset, _ in case("sparse"))


def test_a_photo_deleted_for_good_says_so_too() -> None:
    asset, _ = one("photo")
    asset["fields"]["isExpunged"] = {"value": 1, "type": "INT64"}

    assert deleted_in_photos(asset)


def test_a_merged_duplicate_was_not_deleted_by_anyone() -> None:
    asset, _ = one("remapped")
    asset["fields"]["isDeleted"] = {"value": 1, "type": "INT64"}

    assert not deleted_in_photos(asset)
