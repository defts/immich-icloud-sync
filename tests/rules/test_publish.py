from datetime import UTC, datetime

from immich_icloud_sync.icloud.model import Role
from immich_icloud_sync.rules.publish import ToPublish, to_publish
from immich_icloud_sync.state.records import ImportState

DONE = datetime(2026, 12, 5, tzinfo=UTC)


def test_an_imported_photo_is_published_by_the_top_of_its_stack() -> None:
    imports = {
        "R1": ImportState("alice", {Role.ORIGINAL: "o1", Role.EDITED: "e1"}, DONE),
        "R2": ImportState("bob", {Role.ORIGINAL: "o2", Role.LIVE_VIDEO: "v2"}, DONE),
    }

    assert to_publish(imports, published=set()) == [
        ToPublish("R1", "alice", "e1"),
        ToPublish("R2", "bob", "o2"),
    ]


def test_a_photo_is_published_once() -> None:
    imports = {"R1": ImportState("alice", {Role.ORIGINAL: "o1"}, DONE)}

    assert to_publish(imports, published={"R1"}) == []


def test_a_photo_not_imported_yet_waits() -> None:
    imports = {"R1": ImportState("alice", {Role.ORIGINAL: "o1"})}

    assert to_publish(imports, published=set()) == []


def test_a_hidden_photo_is_never_published() -> None:
    imports = {"R1": ImportState("alice", {Role.ORIGINAL: "o1"}, DONE, locking=True)}

    assert to_publish(imports, published=set()) == []


def test_a_photo_in_the_trash_is_not_published() -> None:
    imports = {"R1": ImportState("alice", {Role.ORIGINAL: "o1"}, DONE, trashed_at=DONE)}

    assert to_publish(imports, published=set()) == []
