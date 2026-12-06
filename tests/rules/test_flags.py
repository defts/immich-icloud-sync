from datetime import UTC, datetime

from immich_icloud_sync.icloud.model import Role
from immich_icloud_sync.rules.flags import FlagChange, plan_flags
from immich_icloud_sync.state.records import ImportState
from tests.fakes.icloud import photo

DONE = datetime(2026, 12, 1, tzinfo=UTC)
FILES = {Role.ORIGINAL: "o1", Role.LIVE_VIDEO: "v1", Role.EDITED: "e1"}


def imported(*, favorite: bool = False, hidden: bool = False, locking: bool = False) -> ImportState:
    return ImportState("alice", FILES, DONE, locking=locking, favorite=favorite, hidden=hidden)


def test_a_favourite_set_in_photos_is_set_on_the_stills() -> None:
    now = photo(1, favorite=True)

    assert plan_flags([now], {"R0001": imported()}) == [
        FlagChange(now, "alice", ("e1", "o1"), favorite=True)
    ]


def test_a_favourite_removed_in_photos_is_removed() -> None:
    [change] = plan_flags([photo(1)], {"R0001": imported(favorite=True)})

    assert change.favorite is False
    assert change.visible


def test_flags_that_did_not_change_in_photos_are_left_alone() -> None:
    """A favourite set in Immich stays: only a change in Photos is applied (design D9)."""
    assert plan_flags([photo(1)], {"R0001": imported()}) == []
    assert plan_flags([photo(1, favorite=True)], {"R0001": imported(favorite=True)}) == []


def test_a_photo_hidden_in_photos_goes_to_the_locked_folder() -> None:
    now = photo(1, hidden=True, favorite=True)

    assert plan_flags([now], {"R0001": imported()}) == [
        FlagChange(now, "alice", ("e1", "o1"), favorite=True, lock=True)
    ]


def test_a_lock_that_was_stopped_is_asked_for_again() -> None:
    [change] = plan_flags([photo(1, hidden=True)], {"R0001": imported(locking=True)})

    assert (change.lock, change.resume) == (True, True)


def test_a_locked_photo_shown_again_in_photos_stays_locked() -> None:
    """An API key cannot take a photo out of the locked folder (design R5)."""
    now = photo(1, favorite=True)

    [change] = plan_flags([now], {"R0001": imported(hidden=True, locking=True)})

    assert change == FlagChange(now, "alice", ("e1", "o1"), stays_locked=True)
    assert change.visible


def test_the_favourite_of_a_locked_photo_is_only_recorded() -> None:
    now = photo(1, hidden=True, favorite=True)

    [change] = plan_flags([now], {"R0001": imported(hidden=True, locking=True)})

    assert change == FlagChange(now, "alice", ("e1", "o1"))
    assert not change.visible


def test_photos_not_imported_yet_have_no_flags_to_change() -> None:
    started = ImportState("alice", {Role.ORIGINAL: "o1"})

    assert plan_flags([photo(1, favorite=True), photo(2)], {"R0001": started}) == []
