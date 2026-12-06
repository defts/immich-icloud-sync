from datetime import datetime

import pytest

from immich_icloud_sync.icloud.model import Library, Photo, PhotoKey, Resource, Role
from tests.fakes.icloud import ALICE, photo


def test_a_photo_is_known_by_its_library_and_record() -> None:
    assert str(photo(7).key) == "personal:alice/R0007"
    assert str(PhotoKey(Library("shared", "SharedSync-1234"), "R1")) == "shared:SharedSync-1234/R1"


def test_a_photo_is_named_after_its_original() -> None:
    live = photo(7, roles=[Role.LIVE_VIDEO, Role.ORIGINAL])

    assert live.filename == "IMG_0007.HEIC"
    assert live.roles == {Role.ORIGINAL, Role.LIVE_VIDEO}
    assert live.resource(Role.LIVE_VIDEO).filename == "IMG_0007.MOV"


def test_a_photo_has_exactly_one_original() -> None:
    with pytest.raises(ValueError, match="exactly one original"):
        photo(1, roles=[Role.EDITED])


def test_a_photo_has_one_file_per_role() -> None:
    with pytest.raises(ValueError, match="one file per role"):
        photo(1, roles=[Role.ORIGINAL, Role.EDITED, Role.EDITED])


def test_a_photo_date_has_a_time_zone() -> None:
    with pytest.raises(ValueError, match="no time zone"):
        Photo(
            key=PhotoKey(ALICE, "R1"),
            taken_at=datetime(2026, 11, 28, 18, 2),  # noqa: DTZ001 — the case under test
            resources=(Resource(Role.ORIGINAL, "IMG_0001.HEIC", 1, "f"),),
        )


def test_a_role_reads_as_words() -> None:
    assert [role.label for role in Role] == ["original", "live video", "edited", "alternate"]


@pytest.mark.parametrize(
    "library", [Library("personal", "alice"), Library("shared", "SharedSync-0000:x")]
)
def test_a_library_reads_back_from_its_name(library: Library) -> None:
    assert Library.parse(str(library)) == library


@pytest.mark.parametrize("text", ["personal:", "alice", "album:x"])
def test_an_unknown_library_name_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="not a library"):
        Library.parse(text)
