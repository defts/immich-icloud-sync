from datetime import datetime

import pytest

from immich_icloud_sync.icloud.model import Place
from immich_icloud_sync.rules.metadata import Metadata, metadata
from tests.fakes.icloud import photo

PLACE = Place(48.8584, 2.2945)


def test_the_date_place_and_caption_are_the_ones_photos_shows() -> None:
    shown = photo(
        1,
        taken="2025-07-14T22:30:00+02:00",
        caption="Fireworks",
        place=PLACE,
    )

    assert metadata(shown) == Metadata(
        description="Fireworks",
        taken_at=datetime.fromisoformat("2025-07-14T22:30:00+02:00"),
        place=PLACE,
    )


def test_a_photo_without_place_or_caption_sets_neither() -> None:
    plain = metadata(photo(1))

    assert (plain.description, plain.place) == (None, None)


@pytest.mark.parametrize(
    "caption",
    [
        "IMG_0001.HEIC",
        "img_0001.heic",
        "DCIM\\161GOPRO\\G0019433.JPG",
        "/Users/someone/Pictures/2012/DSC_0042.jpg",
        "G0019433.JPG",
        "VID_20190101_120000.mp4",
    ],
)
def test_a_file_name_or_path_is_not_a_caption(caption: str) -> None:
    assert metadata(photo(1, caption=caption)).description is None


@pytest.mark.parametrize(
    "caption",
    ["Paris, 14 July", "Grandma's 80th birthday", "4/5 stars", "v2.0 of the plan", "The end."],
)
def test_words_are_a_caption(caption: str) -> None:
    assert metadata(photo(1, caption=caption)).description == caption
