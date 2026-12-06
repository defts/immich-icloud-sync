from datetime import datetime
from xml.etree import ElementTree

from immich_icloud_sync.icloud.model import Place
from immich_icloud_sync.rules.metadata import Metadata
from immich_icloud_sync.sync.sidecar import sidecar

NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "exif": "http://ns.adobe.com/exif/1.0/",
    "photoshop": "http://ns.adobe.com/photoshop/1.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
}
TAKEN = datetime.fromisoformat("2025-07-14T22:30:00.123+02:00")


def read(data: bytes) -> dict[str, str]:
    packet = data.decode().split("?>", 1)[1].rsplit("<?", 1)[0]
    root = ElementTree.fromstring(packet)  # noqa: S314 — the tool's own output
    description = root.find(".//rdf:Description", NS)
    assert description is not None
    found = {key.split("}")[1]: value for key, value in description.attrib.items() if "}" in key}
    caption = description.find("dc:description/rdf:Alt/rdf:li", NS)
    if caption is not None:
        found["caption"] = caption.text or ""
    return found


def test_a_sidecar_carries_the_date_place_and_caption() -> None:
    xmp = sidecar(Metadata("Fireworks", TAKEN, Place(48.8584, 2.2945)))

    assert read(xmp) == {
        "about": "",
        "DateTimeOriginal": "2025-07-14T22:30:00.123+02:00",
        "DateCreated": "2025-07-14T22:30:00.123+02:00",
        "GPSLatitude": "48,51.50400N",
        "GPSLongitude": "2,17.67000E",
        "caption": "Fireworks",
    }


def test_the_southern_and_western_hemispheres_have_their_letters() -> None:
    xmp = sidecar(Metadata(None, TAKEN, Place(-33.8568, -151.2153)))

    found = read(xmp)
    assert (found["GPSLatitude"], found["GPSLongitude"]) == ("33,51.40800S", "151,12.91800W")


def test_a_date_without_milliseconds_has_none() -> None:
    xmp = sidecar(Metadata(None, datetime.fromisoformat("2025-07-14T22:30:00-05:00"), None))

    assert read(xmp) == {
        "about": "",
        "DateTimeOriginal": "2025-07-14T22:30:00-05:00",
        "DateCreated": "2025-07-14T22:30:00-05:00",
    }


def test_a_caption_is_escaped() -> None:
    caption = 'Tom & "Jerry" <3'

    assert read(sidecar(Metadata(caption, TAKEN, None)))["caption"] == caption
