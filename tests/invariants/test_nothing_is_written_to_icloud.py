"""Design §8.1: nothing is written to iCloud.

The port has no method that could write; the adapter sends every request through a guard that lets
reads alone through, and every request it sends in its tests is one of them.
"""

from pathlib import Path

import pytest

from immich_icloud_sync.icloud.adapter import CloudKitPhotos
from immich_icloud_sync.icloud.cloudkit import READS, CloudKit, NotARead
from immich_icloud_sync.icloud.model import Library, Role
from immich_icloud_sync.icloud.port import DownloadFailed, ICloudPhotos
from tests.fakes.cloudkit import PERSONAL_ZONE, feed_page, personal_library
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.records import one

PORT_METHODS = {"libraries", "contributor", "changes", "download"}


def test_the_icloud_port_has_no_write_method() -> None:
    # A method joins this list once it is shown to only read.
    methods = {name for name in vars(ICloudPhotos) if not name.startswith("_")}

    assert methods == PORT_METHODS


def test_the_fake_icloud_is_the_port() -> None:
    icloud: ICloudPhotos = FakeICloud({ALICE: [photo(1)]})

    assert list(icloud.libraries()) == [ALICE]
    assert icloud.changes(ALICE, None).photos == (photo(1),)


def test_the_only_requests_sent_to_icloud_are_reads() -> None:
    assert {"/zones/list", "/records/query", "/records/lookup", "/changes/zone"} == READS


@pytest.mark.parametrize("path", ["/records/modify", "/zones/modify", "/zones/delete", "/assets"])
def test_a_request_that_is_not_a_read_never_leaves(path: str) -> None:
    transport = personal_library()

    with pytest.raises(NotARead):
        CloudKit(transport)._post("private", path, {})
    assert transport.requests == []


def test_everything_the_adapter_does_is_a_read(tmp_path: Path) -> None:
    transport = personal_library()
    icloud = CloudKitPhotos("alice", CloudKit(transport))
    library = Library("personal", "alice")
    transport.feed["token-0"] = feed_page([one("favorite")[0]], then="token-1")
    transport.feed["old"] = {"zoneID": PERSONAL_ZONE, "serverErrorCode": "CHANGE_TOKEN_EXPIRED"}

    icloud.libraries()
    icloud.contributor()
    icloud.changes(library, "token-0")
    icloud.changes(library, "old")
    photos = icloud.changes(library, None).photos
    for found in photos:
        for role in found.roles:
            icloud.download(found, role, tmp_path / "file")
    transport.files.clear()  # every URL expired: each download looks its record up again
    with pytest.raises(DownloadFailed):
        icloud.download(photos[0], Role.ORIGINAL, tmp_path / "file")

    paths = {path for path, _ in transport.requests}
    assert paths == READS
