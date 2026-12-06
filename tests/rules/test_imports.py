from datetime import UTC, date, datetime

import pytest

from immich_icloud_sync.icloud.model import Library, Photo, Role
from immich_icloud_sync.rules.imports import Action, ImportPlan, Skipped, plan_imports
from immich_icloud_sync.rules.owners import NoOwner
from immich_icloud_sync.state.records import ImportState
from tests.fakes.icloud import ALICE, photo

DONE = datetime(2026, 12, 1, tzinfo=UTC)
LIVE = (Role.ORIGINAL, Role.LIVE_VIDEO)


def plan(
    photos: list[Photo], known: dict[str, ImportState] | None = None, *, skip_hidden: bool = False
) -> ImportPlan:
    return plan_imports(ALICE, photos, known or {}, owner="alice", skip_hidden=skip_hidden)


def test_a_new_photo_is_imported_with_all_its_files_by_the_library_owner() -> None:
    new = photo(1, roles=[Role.EDITED, Role.LIVE_VIDEO, Role.ORIGINAL])

    [item] = plan([new]).items

    assert item.action is Action.IMPORT
    assert item.photo == new
    assert item.owner == "alice"
    assert item.uploads == (Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED)


def test_an_imported_photo_is_up_to_date() -> None:
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "a1", Role.LIVE_VIDEO: "a2"}, DONE)}

    result = plan([photo(1, roles=LIVE)], known)

    assert result.items == ()
    assert result.up_to_date == 1


def test_an_imported_photo_gains_the_file_icloud_now_has() -> None:
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "a1"}, DONE)}

    [item] = plan([photo(1, roles=[Role.ORIGINAL, Role.EDITED])], known).items

    assert item.action is Action.COMPLETE
    assert item.uploads == (Role.EDITED,)


def test_a_stopped_import_resumes_with_its_missing_files_and_its_first_owner() -> None:
    known = {"R0001": ImportState("bob", {Role.LIVE_VIDEO: "a1"})}

    [item] = plan([photo(1, roles=LIVE)], known).items

    assert item.action is Action.RESUME
    assert item.owner == "bob"
    assert item.uploads == (Role.ORIGINAL,)


def test_a_resumed_import_carries_what_the_stopped_one_did() -> None:
    known = {"R0001": ImportState("alice", {Role.LIVE_VIDEO: "a1"}, locking=True)}

    [item] = plan([photo(1, roles=LIVE, hidden=True)], known).items

    assert item.uploaded == {Role.LIVE_VIDEO: "a1"}
    assert item.locking


def test_a_new_import_has_nothing_uploaded_yet() -> None:
    [item] = plan([photo(1)]).items

    assert (item.uploaded, item.locking) == ({}, False)


def test_a_stopped_import_with_every_file_uploaded_still_resumes_to_finish() -> None:
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "a1"})}

    [item] = plan([photo(1)], known).items

    assert item.action is Action.RESUME
    assert item.uploads == ()


def test_photos_are_planned_newest_first() -> None:
    old = photo(1, taken="2026-01-01T10:00:00+01:00")
    new = photo(2, taken="2026-11-28T10:00:00+01:00")
    same_time_as_new = photo(3, taken="2026-11-28T09:00:00+00:00")

    records = [item.photo.key.record for item in plan([old, same_time_as_new, new]).items]

    assert records == ["R0003", "R0002", "R0001"]


def test_the_plan_counts_what_it_will_upload() -> None:
    known = {"R0002": ImportState("alice", {Role.ORIGINAL: "a1"}, DONE)}
    photos = [photo(1, roles=LIVE), photo(2, roles=[Role.ORIGINAL, Role.EDITED])]

    result = plan(photos, known)

    assert {item.photo.key.record: item.size for item in result.items} == {
        "R0001": 5_000_000,
        "R0002": 2_500_000,
    }
    assert result.size == 7_500_000


def test_a_hidden_photo_is_skipped_in_skip_mode() -> None:
    hidden = photo(1, hidden=True)

    result = plan([hidden, photo(2)], skip_hidden=True)

    assert [item.photo.key.record for item in result.items] == ["R0002"]
    assert result.skipped == (Skipped(hidden, "hidden"),)
    assert result.settled


def test_a_hidden_photo_already_started_is_finished_in_skip_mode() -> None:
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "a1"})}

    [item] = plan([photo(1, hidden=True)], known, skip_hidden=True).items

    assert item.action is Action.RESUME
    assert item.locked


def test_a_photo_taken_before_since_is_left_out() -> None:
    late_evening = photo(1, taken="2026-10-31T23:30:00+01:00")
    just_after_midnight = photo(2, taken="2026-11-01T00:10:00+01:00")

    result = plan_imports(
        ALICE,
        [late_evening, just_after_midnight],
        {},
        owner="alice",
        skip_hidden=False,
        since=date(2026, 11, 1),
    )

    assert [item.photo for item in result.items] == [just_after_midnight]
    assert result.skipped == ()


def test_a_photo_known_before_since_is_still_followed() -> None:
    started = {"R0001": ImportState("alice", {Role.ORIGINAL: "a1"})}
    imported = {"R0002": ImportState("alice", {Role.ORIGINAL: "a2"}, DONE)}
    old = "2020-01-01T10:00:00+01:00"
    photos = [photo(1, taken=old), photo(2, taken=old, roles=[Role.ORIGINAL, Role.EDITED])]

    result = plan_imports(
        ALICE, photos, started | imported, owner="alice", skip_hidden=False, since=date(2026, 1, 1)
    )

    assert {item.photo.key.record: item.action for item in result.items} == {
        "R0001": Action.RESUME,
        "R0002": Action.COMPLETE,
    }


def test_each_new_photo_goes_to_the_owner_decided_for_it() -> None:
    decided: dict[str, str | NoOwner] = {"R0001": "bob", "R0002": NoOwner("no account", retry=True)}

    def owner(photo: Photo) -> str | NoOwner:
        return decided.get(photo.key.record, "alice")

    result = plan_imports(ALICE, [photo(1), photo(2), photo(3)], {}, owner=owner, skip_hidden=False)

    assert {item.photo.key.record: item.owner for item in result.items} == {
        "R0001": "bob",
        "R0003": "alice",
    }
    assert result.skipped == (Skipped(photo(2), "no account", retry=True),)
    assert not result.settled


def test_a_started_import_keeps_its_owner_whatever_is_decided_now() -> None:
    known = {"R0001": ImportState("bob", {Role.ORIGINAL: "a1"})}

    [item] = plan_imports(
        ALICE, [photo(1)], known, owner=lambda _: NoOwner("gone"), skip_hidden=False
    ).items

    assert item.owner == "bob"


def test_photos_from_another_library_are_refused() -> None:
    stranger = photo(1, library=Library("personal", "bob"))

    with pytest.raises(ValueError, match="personal:bob/R0001 is not in personal:alice"):
        plan([stranger])


def test_videos_can_be_left_out() -> None:
    clip = photo(1, video=True)

    result = plan_imports(
        ALICE, [clip, photo(2)], {}, owner="alice", skip_hidden=False, leave_out=["video"]
    )

    assert [item.photo.key.record for item in result.items] == ["R0002"]
    assert result.skipped == (Skipped(clip, "a video"),)


def test_files_can_be_left_out() -> None:
    every = photo(1, roles=[Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED])

    [item] = plan_imports(
        ALICE,
        [every],
        {},
        owner="alice",
        skip_hidden=False,
        leave_out=[Role.LIVE_VIDEO, Role.EDITED],
    ).items

    assert item.uploads == (Role.ORIGINAL,)


def test_a_file_left_out_does_not_make_an_import_incomplete() -> None:
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "a1"}, DONE)}
    edited = photo(1, roles=[Role.ORIGINAL, Role.EDITED])

    result = plan_imports(
        ALICE, [edited], known, owner="alice", skip_hidden=False, leave_out=[Role.EDITED]
    )

    assert (result.items, result.up_to_date) == ((), 1)


def test_a_photo_moved_from_another_library_is_followed_whatever_its_age() -> None:
    """Moved to the Shared Library, it keeps its original (F15): its first copy may be trashed."""
    old = photo(1, taken="2020-01-01T12:00:00+00:00")
    moved = old.resource(Role.ORIGINAL).fingerprint

    result = plan_imports(
        ALICE,
        [old],
        {},
        owner="alice",
        skip_hidden=False,
        since=date(2025, 1, 1),
        imported_files={moved},
    )

    assert [item.photo for item in result.items] == [old]


def imported_with_edit(fingerprint: str) -> ImportState:
    files = {Role.ORIGINAL: "o1", Role.EDITED: "e1"}
    return ImportState(
        "alice", files, DONE, fingerprints={Role.EDITED: fingerprint}, old_edits=("e0",)
    )


def test_an_edit_redone_in_photos_goes_on_top_of_the_stack() -> None:
    edited = photo(1, roles=[Role.ORIGINAL, Role.EDITED])

    [item] = plan_imports(
        ALICE, [edited], {"R0001": imported_with_edit("before")}, owner="alice", skip_hidden=False
    ).items

    assert (item.action, item.uploads, item.old_edits) == (Action.REEDIT, (Role.EDITED,), ("e0",))


def test_an_edit_undone_in_photos_puts_the_original_back_on_top() -> None:
    [item] = plan_imports(
        ALICE, [photo(1)], {"R0001": imported_with_edit("before")}, owner="alice", skip_hidden=False
    ).items

    assert (item.action, item.uploads, item.uploaded[Role.EDITED]) == (Action.REVERT, (), "e1")


def test_an_edit_unchanged_or_left_out_is_up_to_date() -> None:
    edited = photo(1, roles=[Role.ORIGINAL, Role.EDITED])
    same = imported_with_edit(edited.resource(Role.EDITED).fingerprint)

    unchanged = plan_imports(ALICE, [edited], {"R0001": same}, owner="alice", skip_hidden=False)
    left_out = plan_imports(
        ALICE,
        [edited],
        {"R0001": imported_with_edit("before")},
        owner="alice",
        skip_hidden=False,
        leave_out=[Role.EDITED],
    )

    assert (unchanged.up_to_date, left_out.up_to_date) == (1, 1)
