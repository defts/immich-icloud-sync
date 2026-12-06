import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from immich_icloud_sync.icloud.model import Library, PhotoKey, Role
from immich_icloud_sync.state.errors import StateError
from immich_icloud_sync.state.records import ImportState, PendingDeletion, RunRecord
from immich_icloud_sync.state.store import RUNS_KEPT, StateStore
from tests.fakes.icloud import ALICE, photo

BOB = Library("personal", "bob")
KEY = PhotoKey(ALICE, "R0001")
NOW = datetime(2026, 12, 5, 17, 30, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    with StateStore.open(tmp_path / "state.db") as opened:
        yield opened


def test_a_new_state_file_is_created_with_its_directory(tmp_path: Path) -> None:
    path = tmp_path / "data" / "state.db"

    with StateStore.open(path) as store:
        assert store.imports(ALICE) == {}
    assert path.is_file()


def test_an_import_records_its_owner_and_files_until_it_is_finished(store: StateStore) -> None:
    store.start_import(KEY, owner="alice")
    store.record_file(KEY, Role.ORIGINAL, asset_id="asset-1", fingerprint="f1")

    started = store.imports(ALICE)["R0001"]
    assert (started.owner, started.files, started.done) == (
        "alice",
        {Role.ORIGINAL: "asset-1"},
        False,
    )
    assert started.fingerprints == {Role.ORIGINAL: "f1"}

    store.record_file(KEY, Role.EDITED, asset_id="asset-2", fingerprint="f2")
    store.finish_import(KEY, at=NOW)

    state = store.imports(ALICE)["R0001"]
    assert state.files == {Role.ORIGINAL: "asset-1", Role.EDITED: "asset-2"}
    assert state.imported_at == NOW
    assert state.done


def test_starting_an_import_again_keeps_its_first_owner(store: StateStore) -> None:
    store.start_import(KEY, owner="alice")
    store.start_import(KEY, owner="bob")

    assert store.imports(ALICE)["R0001"].owner == "alice"


def test_a_file_uploaded_again_keeps_the_latest_asset(store: StateStore) -> None:
    store.start_import(KEY, owner="alice")
    store.record_file(KEY, Role.ORIGINAL, asset_id="asset-1", fingerprint="f1")
    store.record_file(KEY, Role.ORIGINAL, asset_id="asset-9", fingerprint="f9")

    assert store.imports(ALICE)["R0001"].files == {Role.ORIGINAL: "asset-9"}


def test_moving_a_photo_to_the_locked_folder_is_remembered(store: StateStore) -> None:
    store.start_import(KEY, owner="alice")
    assert not store.imports(ALICE)["R0001"].locking

    store.start_locking(KEY)

    assert store.imports(ALICE)["R0001"].locking


def test_only_a_started_import_can_be_locked(store: StateStore) -> None:
    with pytest.raises(StateError, match="personal:alice/R0001 was never started"):
        store.start_locking(KEY)


def test_each_library_keeps_its_own_cursor(store: StateStore) -> None:
    assert store.cursor(ALICE) is None

    store.save_cursor(ALICE, "token-1", at=NOW)
    store.save_cursor(ALICE, "token-2", at=NOW)
    store.save_cursor(BOB, "token-9", at=NOW)

    assert (store.cursor(ALICE), store.cursor(BOB)) == ("token-2", "token-9")


def test_imports_are_read_one_library_at_a_time(store: StateStore) -> None:
    store.start_import(KEY, owner="alice")
    store.start_import(PhotoKey(BOB, "R0001"), owner="bob")

    assert list(store.imports(BOB).values()) == [ImportState("bob", {})]


def test_a_file_belongs_to_a_started_import(store: StateStore) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        store.record_file(KEY, Role.ORIGINAL, asset_id="asset-1", fingerprint="f1")


def test_only_a_started_import_can_finish(store: StateStore) -> None:
    with pytest.raises(StateError, match="personal:alice/R0001 was never started"):
        store.finish_import(KEY, at=NOW)


def test_the_state_outlives_the_process(tmp_path: Path) -> None:
    with StateStore.open(tmp_path / "state.db") as store:
        store.start_import(KEY, owner="alice")

    with StateStore.open(tmp_path / "state.db") as store:
        assert store.imports(ALICE)["R0001"].owner == "alice"


def test_a_snapshot_reads_the_state_and_never_writes_it(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with StateStore.open(path) as store:
        store.start_import(KEY, owner="alice")

    with StateStore.snapshot(path) as snapshot:
        assert snapshot.imports(ALICE)["R0001"].owner == "alice"
        snapshot.start_import(PhotoKey(ALICE, "R0002"), owner="alice")

    with StateStore.open(path) as store:
        assert set(store.imports(ALICE)) == {"R0001"}


def test_a_snapshot_of_a_missing_state_is_empty_and_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "data" / "state.db"

    with StateStore.snapshot(path) as snapshot:
        assert snapshot.imports(ALICE) == {}
    assert not path.parent.exists()


def test_a_file_that_is_not_a_state_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    path.write_text("not a database, but long enough to look like a file header" * 4)

    with pytest.raises(StateError, match="file is not a database"):
        StateStore.open(path)
    with pytest.raises(StateError, match="file is not a database"):
        StateStore.snapshot(path)


def test_each_account_is_known_by_its_icloud_id(store: StateStore) -> None:
    store.remember_contributor("alice", "_a")
    store.remember_contributor("bob", "_old")
    store.remember_contributor("bob", "_b")

    assert store.contributors() == {"_a": "alice", "_b": "bob"}


def test_publications_are_kept_per_library_and_target(store: StateStore) -> None:
    for record in ("R0001", "R0002"):
        store.start_import(PhotoKey(ALICE, record), owner="alice")
    store.mark_published(ALICE, ["R0001"], "space:Family")
    store.mark_published(ALICE, ["R0001", "R0002"], "album:Family")
    store.mark_published(ALICE, ["R0001"], "space:Family")

    assert store.published(ALICE, "space:Family") == {"R0001"}
    assert store.published(ALICE, "album:Family") == {"R0001", "R0002"}
    assert store.published(BOB, "space:Family") == set()


def test_a_pass_is_journaled_from_its_start_to_its_end(store: StateStore) -> None:
    run = store.start_run(full=True, reason="weekly", at=NOW)

    [running] = store.runs()
    assert running == RunRecord(id=run, started_at=NOW, full=True, reason="weekly")

    store.finish_run(run, outcome="ok", summary={"accounts": []}, at=NOW)

    [finished] = store.runs()
    assert (finished.finished_at, finished.outcome) == (NOW, "ok")
    assert finished.summary == {"accounts": []}


def test_the_journal_keeps_the_last_passes(store: StateStore) -> None:
    for _ in range(RUNS_KEPT + 5):
        run = store.start_run(full=False, reason="schedule", at=NOW)
        store.finish_run(run, outcome="ok", summary={}, at=NOW)

    assert len(store.runs(limit=1000)) == RUNS_KEPT
    assert [run.id for run in store.runs(limit=2)] == [RUNS_KEPT + 5, RUNS_KEPT + 4]


def test_the_last_warning_of_each_problem_is_kept_until_it_is_over(store: StateStore) -> None:
    store.record_warning("session_expired:bob", at=NOW)
    later = NOW.replace(hour=20)
    store.record_warning("session_expired:bob", at=later)
    store.record_warning("run_failed", at=NOW)
    store.forget_warning("run_failed")
    store.forget_warning("run_failed")

    assert store.last_warning("session_expired:bob") == later
    assert store.last_warning("run_failed") is None


def test_a_reader_sees_what_was_written_and_writes_nothing(tmp_path: Path) -> None:
    with StateStore.open(tmp_path / "state.db") as writer:
        writer.start_run(full=False, reason="schedule", at=NOW)

        with StateStore.reader(tmp_path / "state.db") as reader:
            assert [run.reason for run in reader.runs()] == ["schedule"]
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.start_run(full=False, reason="request", at=NOW)


def test_a_reader_needs_a_state_file(tmp_path: Path) -> None:
    with pytest.raises(StateError, match="does not exist: no pass has run yet"):
        StateStore.reader(tmp_path / "state.db")


def test_a_reader_refuses_a_state_of_another_version(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("PRAGMA user_version = 99")
    db.close()

    with pytest.raises(StateError, match="schema 99, this version reads 1"):
        StateStore.reader(tmp_path / "state.db")


def test_a_reader_refuses_a_file_that_is_not_a_state(tmp_path: Path) -> None:
    (tmp_path / "state.db").write_bytes(b"not a database, " * 100)

    with pytest.raises(StateError, match="file is not a database"):
        StateStore.reader(tmp_path / "state.db")


def test_flags_are_recorded_at_the_start_of_an_import_then_as_applied(store: StateStore) -> None:
    key = PhotoKey(ALICE, "R0001")
    store.start_import(key, owner="alice", favorite=True)
    store.start_import(key, owner="alice", hidden=True)  # a retry changes nothing

    assert (store.imports(ALICE)["R0001"].favorite, store.imports(ALICE)["R0001"].hidden) == (
        True,
        False,
    )

    store.save_flags(key, favorite=False, hidden=True)

    assert (store.imports(ALICE)["R0001"].favorite, store.imports(ALICE)["R0001"].hidden) == (
        False,
        True,
    )


def test_flags_of_a_photo_never_imported_cannot_be_recorded(store: StateStore) -> None:
    with pytest.raises(StateError, match="never started"):
        store.save_flags(PhotoKey(ALICE, "R0009"), favorite=True, hidden=False)


def test_photos_deleted_in_photos_wait_until_trashed_or_shown_again(store: StateStore) -> None:
    for record in ("R0001", "R0002", "R0003"):
        store.start_import(PhotoKey(ALICE, record), owner="alice")
    store.note_deletions(ALICE, ["R0001", "R0002", "R0009"], at=NOW)  # R0009 was never imported
    store.note_deletions(ALICE, ["R0001"], at=NOW.replace(hour=20))  # seen first at NOW

    assert store.pending_deletions() == [
        PendingDeletion(PhotoKey(ALICE, "R0001"), NOW),
        PendingDeletion(PhotoKey(ALICE, "R0002"), NOW),
    ]

    store.forget_deletions(ALICE, ["R0002"])
    assert store.accept_deletions() == 0  # the brake held none
    store.hold_deletions([PhotoKey(ALICE, "R0001")])
    assert store.accept_deletions() == 1
    store.mark_trashed(PhotoKey(ALICE, "R0001"), at=NOW)
    store.note_deletions(ALICE, ["R0001"], at=NOW)  # trashed already: not again

    assert store.pending_deletions() == []
    assert store.imports(ALICE)["R0001"].trashed_at == NOW
    assert store.trashed_since(NOW.replace(hour=0)) == 1
    assert store.trashed_since(NOW) == 0

    store.mark_restored(PhotoKey(ALICE, "R0001"))

    assert store.imports(ALICE)["R0001"].trashed_at is None


def test_an_accepted_deletion_says_so(store: StateStore) -> None:
    store.start_import(PhotoKey(ALICE, "R0001"), owner="alice")
    store.note_deletions(ALICE, ["R0001"], at=NOW)
    store.hold_deletions([PhotoKey(ALICE, "R0001")])
    store.accept_deletions()

    assert store.pending_deletions() == [
        PendingDeletion(PhotoKey(ALICE, "R0001"), NOW, accepted=True)
    ]


def test_every_import_of_every_library_is_known_with_its_file_and_date(store: StateStore) -> None:
    shared = Library("shared", "SharedSync-0000")
    store.start_import(
        PhotoKey(ALICE, "R0001"), owner="alice", filename="IMG_0001.HEIC", taken_at=NOW
    )
    store.start_import(PhotoKey(shared, "R0002"), owner="bob")

    known = store.all_imports()

    assert set(known) == {PhotoKey(ALICE, "R0001"), PhotoKey(shared, "R0002")}
    assert (known[PhotoKey(ALICE, "R0001")].filename, known[PhotoKey(ALICE, "R0001")].taken_at) == (
        "IMG_0001.HEIC",
        NOW,
    )


def test_failures_in_a_row_are_counted_until_the_photo_is_done(store: StateStore) -> None:
    key = PhotoKey(ALICE, "R0001")

    counts = [store.note_failure(key, "refused", at=NOW) for _ in range(3)]
    store.clear_failures(ALICE, ["R0001"])

    assert counts == [1, 2, 3]
    assert store.note_failure(key, "refused", at=NOW) == 1


def test_an_asset_trashed_with_its_photo_is_known_to_be_in_the_trash(store: StateStore) -> None:
    key = PhotoKey(ALICE, "R0001")
    store.start_import(key, owner="alice")
    store.record_file(key, Role.ORIGINAL, asset_id="a1", fingerprint="f")

    before = store.in_trash("a1")
    store.mark_trashed(key, at=NOW)

    assert (before, store.in_trash("a1"), store.in_trash("a2")) == (False, True, False)


def test_each_library_says_when_it_was_last_read(store: StateStore) -> None:
    store.save_cursor(ALICE, "t1", at=NOW)

    assert store.read_at() == {"personal:alice": NOW}


def test_the_fingerprint_of_every_imported_file_is_known(store: StateStore) -> None:
    key = PhotoKey(ALICE, "R0001")
    store.start_import(key, owner="alice")
    store.record_file(key, Role.ORIGINAL, asset_id="a1", fingerprint="f1")

    assert store.fingerprints() == {"f1"}


def test_an_edit_redone_or_undone_is_kept_as_an_old_one(store: StateStore) -> None:
    key = PhotoKey(ALICE, "R0001")
    store.start_import(key, owner="alice")
    store.record_file(key, Role.ORIGINAL, asset_id="o1", fingerprint="fo")
    store.record_file(key, Role.EDITED, asset_id="e1", fingerprint="fe1")
    store.finish_import(key, at=NOW)

    store.retire_edit(key)
    store.record_file(key, Role.EDITED, asset_id="e2", fingerprint="fe2")
    store.finish_import(key, at=NOW)
    store.retire_edit(key)

    state = store.imports(ALICE)["R0001"]
    assert (state.files, state.old_edits, state.done) == (
        {Role.ORIGINAL: "o1"},
        ("e1", "e2"),
        False,
    )
    assert state.fingerprints == {Role.ORIGINAL: "fo"}
    assert state.assets == ("o1", "e1", "e2")


def test_a_batch_writes_all_of_it_or_nothing(store: StateStore) -> None:
    def stopped() -> None:
        with store.batch():
            store.start_import(photo(2).key, owner="alice")
            raise RuntimeError

    with store.batch():
        store.start_import(photo(1).key, owner="alice")
    with pytest.raises(RuntimeError):
        stopped()

    assert set(store.imports(ALICE)) == {"R0001"}
