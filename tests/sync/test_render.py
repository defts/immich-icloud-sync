from datetime import UTC, datetime
from textwrap import dedent

import pytest

from immich_icloud_sync.icloud.model import Library, Role
from immich_icloud_sync.rules.deletions import Kept, Restore, Trash
from immich_icloud_sync.rules.flags import FlagChange
from immich_icloud_sync.rules.imports import Action, PlannedImport, plan_imports
from immich_icloud_sync.rules.reconcile import Found, Gone, Missing, Reconciliation
from immich_icloud_sync.state.records import ImportState
from immich_icloud_sync.sync.render import (
    files,
    human_size,
    progress,
    render_plans,
    render_reconciliation,
    render_results,
)
from immich_icloud_sync.sync.report import AccountPass, LibraryPass, outcome, summary
from tests.fakes.icloud import ALICE, photo

DONE = datetime(2026, 12, 1, tzinfo=UTC)
BOB = Library("personal", "bob")
SHARED = Library("shared", "SharedSync-0000")
LIVE = (Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED)


def test_a_plan_shows_each_photo_newest_first_after_a_summary() -> None:
    photos = [
        photo(42, taken="2026-11-28T18:02:00+01:00", roles=LIVE, favorite=True),
        photo(41, taken="2026-11-27T09:15:00-05:00", hidden=True),
        photo(30, taken="2026-11-20T08:00:00+01:00", roles=LIVE),
        photo(7, taken="2026-11-10T12:00:00+01:00", roles=[Role.ORIGINAL, Role.EDITED]),
        photo(3, taken="2026-11-05T10:00:00+01:00", hidden=True),
        photo(1, taken="2026-01-01T10:00:00+01:00"),
    ]
    known = {
        "R0030": ImportState("alice", {Role.ORIGINAL: "a1", Role.LIVE_VIDEO: "a2"}),
        "R0007": ImportState("alice", {Role.ORIGINAL: "a3"}, DONE),
        "R0003": ImportState("alice", {Role.ORIGINAL: "a4"}),
        "R0001": ImportState("alice", {Role.ORIGINAL: "a5"}, DONE),
    }
    plan = plan_imports(ALICE, photos, known, owner="alice", skip_hidden=False)

    assert render_plans([AccountPass("alice", (LibraryPass(plan, "c"),))]).splitlines() == [
        "alice, personal library: "
        "2 to import, 2 to resume, 1 to complete, 1 up to date, 15.5 MB to upload",
        "  import    2026-11-28 18:02  IMG_0042.HEIC  original, live video, edited  favourite",
        "  import    2026-11-27 09:15  IMG_0041.HEIC  original                      locked folder",
        "  resume    2026-11-20 08:00  IMG_0030.HEIC  edited",
        "  complete  2026-11-10 12:00  IMG_0007.HEIC  edited",
        "  resume    2026-11-05 10:00  IMG_0003.HEIC  files already uploaded        locked folder",
    ]


def test_skipped_photos_are_listed() -> None:
    plan = plan_imports(ALICE, [photo(3, hidden=True)], {}, owner="alice", skip_hidden=True)

    assert render_plans([AccountPass("alice", (LibraryPass(plan, "c"),))]).splitlines() == [
        "alice, personal library: 1 skipped",
        "  skip      2026-11-28 18:02  IMG_0003.HEIC  not uploaded  hidden",
    ]


def test_an_empty_library_says_so() -> None:
    plan = plan_imports(ALICE, [], {}, owner="alice", skip_hidden=False)

    assert (
        render_plans([AccountPass("alice", (LibraryPass(plan, "c"),))])
        == "alice, personal library: nothing to do\n"
    )


def test_accounts_are_separated_and_an_unread_one_says_why() -> None:
    plan = plan_imports(ALICE, [], {}, owner="alice", skip_hidden=False)
    plans = [
        AccountPass("alice", (LibraryPass(plan, "c"),)),
        AccountPass("bob", unavailable="no iCloud session"),
    ]

    assert render_plans(plans) == dedent("""\
        alice, personal library: nothing to do

        bob: not read, no iCloud session
        """)


def test_records_that_cannot_be_read_are_listed_after_the_plan() -> None:
    plan = plan_imports(ALICE, [photo(1)], {}, owner="alice", skip_hidden=False)
    library = LibraryPass(plan, "c", unreadable=("R9: no resOriginal in its master",))

    assert render_plans([AccountPass("alice", (library,))]).splitlines() == [
        "alice, personal library: 1 to import, 3.0 MB to upload",
        "  import    2026-11-28 18:02  IMG_0001.HEIC  original",
        "  unreadable: R9: no resOriginal in its master",
    ]


def test_a_photo_in_progress_reads_like_a_planned_one() -> None:
    assert progress("imported", photo(42), "original") == (
        "  imported  2026-11-28 18:02  IMG_0042.HEIC  original"
    )


def test_the_results_of_a_pass_say_what_each_library_became() -> None:
    plan = plan_imports(ALICE, [photo(1), photo(2)], {}, owner="alice", skip_hidden=False)
    alice = LibraryPass(plan, "c", ("R9: why",), imported=1, failed=((plan.items[0].photo, "why"),))
    bob = LibraryPass(plan_imports(BOB, [], {}, owner="bob", skip_hidden=False), "c")
    passes = [
        AccountPass("alice", (alice,)),
        AccountPass("bob", (bob,), unavailable="the iCloud session has expired"),
        AccountPass("carol", unavailable="no iCloud session yet"),
    ]

    assert render_results(passes).splitlines() == [
        "alice, personal library: 1 imported, 1 failed, tried again at the next pass, 1 unreadable",
        "bob, personal library: 0 imported",
        "bob: stopped, the iCloud session has expired",
        "carol: not read, no iCloud session yet",
    ]


@pytest.mark.parametrize(
    ("count", "text"),
    [
        (0, "0 B"),
        (999, "999 B"),
        (1_500, "1.5 kB"),
        (13_000_000, "13.0 MB"),
        (2_000_000_000_000, "2.0 TB"),
        (5_000_000_000_000_000, "5000.0 TB"),
    ],
)
def test_sizes_read_in_decimal_units(count: int, text: str) -> None:
    assert human_size(count) == text


def test_the_results_say_how_many_shared_photos_were_published() -> None:
    plan = plan_imports(SHARED, [], {}, owner="alice", skip_hidden=False)
    shared = LibraryPass(plan, "c", imported=3, published=2)

    assert render_results([AccountPass("alice", (shared,))]) == (
        "alice, shared library: 3 imported, 2 published\n"
    )


def test_a_pass_sums_up_in_numbers() -> None:
    plan = plan_imports(ALICE, [photo(1), photo(2)], {}, owner="alice", skip_hidden=False)
    alice = LibraryPass(plan, "c", ("R9: why",), imported=1, failed=((plan.items[0].photo, "why"),))
    passes = [AccountPass("alice", (alice,)), AccountPass("bob", unavailable="gone", sign_in=True)]

    assert summary(passes) == {
        "accounts": [
            {
                "account": "alice",
                "unavailable": None,
                "sign_in": False,
                "libraries": [
                    {
                        "library": "personal:alice",
                        "planned": 2,
                        "imported": 1,
                        "changed": 0,
                        "restored": 0,
                        "trashed": 0,
                        "held": 0,
                        "brake": False,
                        "failed": 1,
                        "given_up": 0,
                        "skipped": 0,
                        "unreadable": 1,
                        "published": 0,
                        "unpublished": 0,
                        "up_to_date": 0,
                    }
                ],
            },
            {"account": "bob", "unavailable": "gone", "sign_in": True, "libraries": []},
        ]
    }
    assert outcome(passes) == "failed"
    assert outcome([AccountPass("alice")]) == "ok"


def test_a_plan_shows_the_flags_to_change_and_the_results_count_them() -> None:
    plan = plan_imports(ALICE, [], {}, owner="alice", skip_hidden=False)
    changes = (
        FlagChange(photo(1, favorite=True), "alice", ("a1",), favorite=True),
        FlagChange(photo(2), "alice", ("a2",), favorite=False, lock=True),
        FlagChange(photo(3), "alice", ("a3",), stays_locked=True),
        FlagChange(photo(4), "alice", ("a4",)),  # only recorded
    )
    library = LibraryPass(plan, "c", flags=changes, changed=3)

    assert render_plans([AccountPass("alice", (library,))]).splitlines() == [
        "alice, personal library: 3 to change",
        "  change    2026-11-28 18:02  IMG_0001.HEIC  favourite",
        "  change    2026-11-28 18:02  IMG_0002.HEIC  no longer favourite, hidden: to the locked "
        "folder",
        "  change    2026-11-28 18:02  IMG_0003.HEIC  shown again in Photos: stays in the locked "
        "folder",
    ]
    assert render_results([AccountPass("alice", (library,))]) == (
        "alice, personal library: 0 imported, 3 changed\n"
    )


def test_a_plan_shows_what_deletions_do_and_the_results_count_them() -> None:
    plan = plan_imports(ALICE, [], {}, owner="alice", skip_hidden=False)
    taken = datetime(2026, 11, 28, 18, 2, tzinfo=UTC)
    library = LibraryPass(
        plan,
        "c",
        restore=(Restore(photo(1), "alice", ("a1",)),),
        trash=(Trash(photo(2).key, "alice", ("a2",), "IMG_0002.HEIC", taken),),
        kept=(
            Kept(
                photo(3).key, "an account could not be read in this pass", filename="IMG_0003.HEIC"
            ),
        ),
        restored=1,
        trashed=1,
    )

    assert render_plans([AccountPass("alice", (library,))]).splitlines() == [
        "alice, personal library: 1 to restore, 1 to trash",
        "  restore   2026-11-28 18:02  IMG_0001.HEIC  taken out of Recently Deleted",
        "  trash     2026-11-28 18:02  IMG_0002.HEIC  deleted in Photos",
        "  keep                        IMG_0003.HEIC  deleted in Photos              "
        "an account could not be read in this pass",
    ]
    assert render_results([AccountPass("alice", (library,))]) == (
        "alice, personal library: 0 imported, 1 restored, 1 trashed\n"
    )


@pytest.mark.parametrize(
    ("action", "text"),
    [
        (Action.REEDIT, "edited again in Photos: the new edit on top"),
        (Action.REVERT, "edit undone in Photos: the original on top"),
    ],
)
def test_an_edit_redone_or_undone_says_so(action: Action, text: str) -> None:
    item = PlannedImport(action, photo(1), "alice", ())

    assert files(item) == text


def test_a_reconciliation_lists_what_a_pass_would_import_and_counts_what_it_leaves_out() -> None:
    shared, hidden = photo(2, library=SHARED), photo(1, roles=LIVE, hidden=True)
    result = Reconciliation(
        found=(Found(shared, "bob", {Role.ORIGINAL: "a1"}, trashed=True),),
        missing=(Missing(photo(3), "alice"), Missing(hidden, None, "hidden")),
        extra={"alice": 3, "bob": 1},
        gone=(),
    )

    assert render_reconciliation(result).splitlines() == [
        "alice, personal library: 2 in iCloud, 0 in Immich, 1 missing, "
        "1 a pass leaves out (1 hidden)",
        "  missing   2026-11-28 18:02  IMG_0003.HEIC  original  for alice",
        "",
        "shared library: 1 in iCloud, 1 in Immich, 1 in its trash, 0 missing",
        "  trashed   2026-11-28 18:02  IMG_0002.HEIC  in Immich's trash  stays there once adopted",
        "",
        "In Immich without a photo in iCloud: alice 3, bob 1",
    ]


def test_a_reconciliation_lists_the_photos_deleted_in_immich_and_counts_the_locked_ones() -> None:
    deleted, locked = photo(2), photo(1, hidden=True)
    result = Reconciliation(
        found=(Found(photo(3), "alice", {Role.ORIGINAL: "a3"}),),
        missing=(),
        extra={},
        gone=(Gone(deleted, locked=False), Gone(locked, locked=True)),
    )

    assert render_reconciliation(result).splitlines() == [
        "alice, personal library: 3 in iCloud, 1 in Immich, 1 deleted in Immich, "
        "1 in the locked folder, 0 missing",
        "  deleted   2026-11-28 18:02  IMG_0002.HEIC  from Immich  a pass leaves it out",
    ]
