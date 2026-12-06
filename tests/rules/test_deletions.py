from datetime import UTC, datetime, timedelta

from immich_icloud_sync.icloud.model import Library, PhotoKey, Role
from immich_icloud_sync.rules.deletions import (
    DeletionPlan,
    DeletionRules,
    Kept,
    Restore,
    Trash,
    plan_deletions,
    to_restore,
)
from immich_icloud_sync.state.records import ImportState, PendingDeletion
from tests.fakes.icloud import photo

NOW = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
SHARED = Library("shared", "SharedSync-0000")
ALICE = Library("personal", "alice")
RULES = DeletionRules(window=timedelta(days=30), brake=3, personal_delay=timedelta(hours=24))
BRAKE = "held by the brake, until someone accepts it"


def key(number: int, library: Library = SHARED) -> PhotoKey:
    return PhotoKey(library, f"R{number:04d}")


def imported(number: int, *, days: int = 1, **changes: object) -> ImportState:
    files = {Role.ORIGINAL: f"o{number}", Role.EDITED: f"e{number}"}
    return ImportState("alice", files, NOW - timedelta(days=days), **changes)  # type: ignore[arg-type]


def pending(*keys: PhotoKey, hours: int = 48, accepted: bool = False) -> list[PendingDeletion]:
    return [PendingDeletion(k, NOW - timedelta(hours=hours), accepted=accepted) for k in keys]


def plan(
    deletions: list[PendingDeletion],
    known: dict[PhotoKey, ImportState],
    *,
    complete: bool = True,
    trashed_recently: int = 0,
) -> DeletionPlan:
    return plan_deletions(
        deletions,
        known,
        rules=RULES,
        now=NOW,
        complete=complete,
        trashed_recently=trashed_recently,
    )


def test_a_photo_deleted_in_photos_goes_to_the_trash_with_its_files() -> None:
    result = plan(pending(key(1)), {key(1): imported(1), key(2): imported(2)})

    assert result == DeletionPlan(trash=(Trash(key(1), "alice", ("o1", "e1")),))


def test_an_incomplete_read_removes_nothing() -> None:
    """Design §8.3."""
    result = plan(pending(key(1)), {key(1): imported(1)}, complete=False)

    assert result.trash == ()
    assert result.kept == (Kept(key(1), "an account could not be read in this pass"),)


def test_a_photo_imported_before_the_window_is_kept_for_good() -> None:
    """Design §8.5."""
    result = plan(pending(key(1)), {key(1): imported(1, days=31)})

    assert result.kept == (Kept(key(1), "imported more than 30 days ago", final=True),)


def test_a_photo_whose_import_never_finished_goes_with_what_it_uploaded() -> None:
    started = ImportState("alice", {Role.ORIGINAL: "o1"})

    assert plan(pending(key(1)), {key(1): started}).trash == (Trash(key(1), "alice", ("o1",)),)


def test_a_deletion_from_a_personal_library_waits_for_a_move_to_show_up() -> None:
    """Design §8.5: a photo moved to the Shared Library leaves its personal library first."""
    early, late = pending(key(1, ALICE), hours=2), pending(key(2, ALICE), hours=25)
    known = {key(1, ALICE): imported(1), key(2, ALICE): imported(2)}

    result = plan(early + late, known)

    assert [trash.key for trash in result.trash] == [key(2, ALICE)]
    assert result.kept == (
        Kept(
            key(1, ALICE), "deleted from a personal library: it may be moving to the Shared Library"
        ),
    )


def test_a_file_another_photo_still_uses_stays() -> None:
    """A photo moved between libraries, or duplicated in Photos, shares its files (F15, F19)."""
    moved = ImportState("alice", {Role.ORIGINAL: "o1"}, NOW)
    known = {key(1, ALICE): imported(1), key(1): moved}

    [trash] = plan(pending(key(1, ALICE), hours=30), known).trash

    assert trash.assets == ("e1",)


def test_files_shared_by_two_deleted_photos_both_go() -> None:
    known = {key(1): imported(1), key(2): ImportState("alice", {Role.ORIGINAL: "o1"}, NOW)}

    result = plan(pending(key(1), key(2)), known)

    assert [trash.assets for trash in result.trash] == [("o1", "e1"), ("o1",)]


def test_a_file_of_a_photo_trashed_before_is_not_in_use() -> None:
    known = {key(1): imported(1), key(2): imported(1, trashed_at=NOW)}

    assert plan(pending(key(1)), known).trash[0].assets == ("o1", "e1")


def test_a_locked_photo_is_out_of_reach() -> None:
    """Design R5: an API key cannot trash a photo in the locked folder."""
    result = plan(pending(key(1)), {key(1): imported(1, locking=True)})

    assert result.kept == (
        Kept(key(1), "in the locked folder, out of reach of an API key", final=True),
    )


def test_deletions_beyond_the_brake_wait_for_someone_to_accept_them() -> None:
    """Design §8.5."""
    known = {key(n): imported(n) for n in range(1, 4)}

    result = plan(pending(key(1), key(2), key(3)), known, trashed_recently=1)

    assert result.brake
    assert result.trash == ()
    assert result.kept == tuple(Kept(key(n), BRAKE, by_brake=True) for n in range(1, 4))


def test_accepted_deletions_go_past_the_brake() -> None:
    known = {key(n): imported(n) for n in range(1, 5)}
    deletions = pending(key(1), key(2), accepted=True) + pending(key(3), key(4))

    result = plan(deletions, known, trashed_recently=3)

    assert result.brake
    assert [trash.key for trash in result.trash] == [key(1), key(2)]
    assert [kept.key for kept in result.kept] == [key(3), key(4)]


def test_deletions_within_the_brake_go() -> None:
    known = {key(n): imported(n) for n in range(1, 4)}

    result = plan(pending(key(1), key(2), key(3)), known)

    assert not result.brake
    assert len(result.trash) == 3


def test_a_photo_shown_again_in_photos_comes_out_of_the_trash() -> None:
    back, still = photo(1), photo(2)
    known = {"R0001": imported(1, trashed_at=NOW), "R0002": imported(2)}

    assert to_restore([back, still, photo(3)], known) == [Restore(back, "alice", ("o1", "e1"))]


def test_a_photo_to_trash_or_keep_is_told_by_its_file_and_date() -> None:
    state = imported(1, filename="IMG_0001.HEIC", taken_at=NOW)

    [trash] = plan(pending(key(1)), {key(1): state}).trash
    [kept] = plan(pending(key(1)), {key(1): state}, complete=False).kept

    assert (
        (trash.filename, trash.taken_at) == (kept.filename, kept.taken_at) == ("IMG_0001.HEIC", NOW)
    )
