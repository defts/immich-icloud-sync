from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from immich_icloud_sync.config.model import Account, Target
from immich_icloud_sync.icloud.model import Changes, Library, Photo, PhotoKey, Role
from immich_icloud_sync.icloud.port import ICloudPhotos, ICloudUnavailable
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.models import Destination
from immich_icloud_sync.rules.deletions import DeletionRules
from immich_icloud_sync.rules.imports import Action
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.one_pass import plan_pass, run_pass
from immich_icloud_sync.sync.options import Options
from immich_icloud_sync.sync.render import render_results
from immich_icloud_sync.sync.report import AccountPass
from tests.fakes.config import account
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import AssetsStub

BOB = Library("personal", "bob")
SHARED = Library("shared", "SharedSync-0000")
NOW = datetime(2026, 12, 5, 21, 0, tzinfo=UTC)
OPTIONS = Options(skip_hidden=False, since=None, full=False)


def accounts(*names: str) -> list[Account]:
    return [account(name) for name in names]


@pytest.fixture
def state(tmp_path: Path) -> Iterator[StateStore]:
    with StateStore.open(tmp_path / "state.db") as store:
        yield store


class Pass:
    """Runs passes against fake iCloud accounts and a stubbed Immich, and keeps what they said."""

    def __init__(self, tmp_path: Path, state: StateStore) -> None:
        self.workdir = tmp_path / "tmp"
        self.workdir.mkdir()
        self.state = state
        self.immich = AssetsStub()
        self.told: list[str] = []

    def keys(self) -> list[str]:
        """The API key of each upload, in order."""
        return [
            request.headers["x-api-key"]
            for request in self.immich.requests
            if (request.method, request.url.path) == ("POST", "/api/assets")
        ]

    def run(
        self,
        icloud: dict[str, ICloudPhotos],
        options: Options = OPTIONS,
        destinations: dict[str, Destination] | None = None,
        configured: tuple[str, ...] = (),
    ) -> list[AccountPass]:
        """A pass over `icloud`'s accounts, and the `configured` ones without a session."""

        def connect(connected: Account) -> ICloudPhotos:
            if connected.name not in icloud:
                raise ICloudUnavailable("no iCloud session yet")
            return icloud[connected.name]

        with self.immich.client("key-alice") as alice, self.immich.client("key-bob") as bob:
            clients: dict[str, ImmichClient] = {"alice": alice, "bob": bob}
            return run_pass(
                accounts(*icloud, *configured),
                connect,
                immich=clients,
                state=self.state,
                workdir=self.workdir,
                options=options,
                destinations=destinations or {},
                now=lambda: NOW,
                tell=self.told.append,
            )


@pytest.fixture
def one_pass(tmp_path: Path, state: StateStore) -> Pass:
    return Pass(tmp_path, state)


def test_each_personal_library_is_imported_into_its_account(one_pass: Pass) -> None:
    icloud: dict[str, ICloudPhotos] = {
        "alice": FakeICloud({ALICE: [photo(1)], SHARED: [photo(2, library=SHARED)]}),
        "bob": FakeICloud({BOB: [photo(3, library=BOB)]}),
    }

    passes = one_pass.run(icloud)

    assert [(p.account, p.unavailable) for p in passes] == [("alice", None), ("bob", None)]
    assert [(lib.plan.library, lib.imported) for p in passes for lib in p.libraries] == [
        (ALICE, 1),
        (SHARED, 0),  # its photo has no contributor, nor a fallback owner
        (BOB, 1),
    ]
    assert {r.headers["x-api-key"] for r in one_pass.immich.requests} == {"key-alice", "key-bob"}
    assert one_pass.state.cursor(ALICE) == one_pass.state.cursor(BOB) == "0"
    assert one_pass.state.cursor(SHARED) == "0"


def test_the_next_pass_reads_from_the_cursor_and_does_nothing(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1), photo(2)]})
    one_pass.run({"alice": alice})
    uploads = len(one_pass.immich.uploads)

    [again] = one_pass.run({"alice": alice})

    assert alice.reads == [(ALICE, None), (ALICE, "0")]
    assert again.libraries[0].plan.items == ()
    assert len(one_pass.immich.uploads) == uploads


def test_a_photo_changed_in_icloud_is_read_at_the_next_pass(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.run({"alice": alice})
    alice.put(photo(1, roles=[Role.ORIGINAL, Role.EDITED]))
    alice.put(photo(2))

    [again] = one_pass.run({"alice": alice})

    actions = {i.photo.key.record: i.action for i in again.libraries[0].plan.items}
    assert actions == {"R0001": Action.COMPLETE, "R0002": Action.IMPORT}
    assert one_pass.state.cursor(ALICE) == "2"


def test_a_full_pass_reads_everything_again(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.run({"alice": alice})

    [again] = one_pass.run({"alice": alice}, Options(skip_hidden=False, since=None, full=True))

    assert alice.reads[-1] == (ALICE, None)
    assert again.libraries[0].plan.up_to_date == 1


def test_a_failed_photo_keeps_the_cursor_where_it_was(one_pass: Pass) -> None:
    broken = photo(2)
    alice = FakeICloud({ALICE: [photo(1), broken]})
    alice.broken = {(broken.key, Role.ORIGINAL)}

    [first] = one_pass.run({"alice": alice})

    [library] = first.libraries
    assert library.imported == 1
    assert [(photo.key.record, why) for photo, why in library.failed] == [
        ("R0002", "IMG_0002.HEIC: the fingerprint differs")
    ]
    assert one_pass.state.cursor(ALICE) is None

    alice.broken = set()
    [second] = one_pass.run({"alice": alice})

    assert [item.photo.key.record for item in second.libraries[0].plan.items] == ["R0002"]
    assert one_pass.state.cursor(ALICE) == "0"


def test_photos_taken_before_since_are_left_out(one_pass: Pass) -> None:
    old, new = photo(1, taken="2025-01-01T10:00:00+01:00"), photo(2)
    options = Options(skip_hidden=False, since=date(2026, 1, 1), full=False)

    [result] = one_pass.run({"alice": FakeICloud({ALICE: [old, new]})}, options)

    assert [item.photo for item in result.libraries[0].plan.items] == [new]


def test_hidden_photos_can_be_skipped(one_pass: Pass) -> None:
    options = Options(skip_hidden=True, since=None, full=False)

    [result] = one_pass.run({"alice": FakeICloud({ALICE: [photo(1, hidden=True)]})}, options)

    assert len(result.libraries[0].plan.skipped) == 1
    assert one_pass.immich.uploads == []


def test_each_photo_is_told_as_it_is_done(one_pass: Pass) -> None:
    broken = photo(2, taken="2026-11-27T09:15:00+01:00")
    alice = FakeICloud({ALICE: [photo(1, roles=[Role.ORIGINAL, Role.LIVE_VIDEO]), broken]})
    alice.broken = {(broken.key, Role.ORIGINAL)}

    one_pass.run({"alice": alice})

    assert one_pass.told == [
        "alice, personal library: 2 to import, 8.0 MB to upload",
        "  imported  2026-11-28 18:02  IMG_0001.HEIC  original, live video",
        "  failed    2026-11-27 09:15  IMG_0002.HEIC  IMG_0002.HEIC: the fingerprint differs",
    ]


def test_records_that_cannot_be_read_are_told(one_pass: Pass) -> None:
    class Unreadable(FakeICloud):
        def changes(self, library: Library, cursor: str | None) -> Changes:
            found = super().changes(library, cursor)
            return Changes(found.photos, found.cursor, ("R9: no resOriginal in its master",))

    [result] = one_pass.run({"alice": Unreadable({ALICE: []})})

    assert result.libraries[0].unreadable == ("R9: no resOriginal in its master",)
    assert one_pass.told[-1] == "  unreadable: R9: no resOriginal in its master"
    assert one_pass.state.cursor(ALICE) == "0"


class ExpiresWhileImporting(FakeICloud):
    def download(self, photo: Photo, role: Role, into: Path) -> None:  # noqa: ARG002
        raise ICloudUnavailable("the iCloud session has expired")


def test_a_session_expiring_while_importing_stops_that_account(one_pass: Pass) -> None:
    icloud: dict[str, ICloudPhotos] = {
        "alice": ExpiresWhileImporting({ALICE: [photo(1)]}),
        "bob": FakeICloud({BOB: [photo(2, library=BOB)]}),
    }

    alice, bob = one_pass.run(icloud)

    assert alice.unavailable == "the iCloud session has expired"
    assert one_pass.state.cursor(ALICE) is None
    assert bob.libraries[0].imported == 1


def test_an_account_without_a_session_is_reported_and_the_others_imported(
    one_pass: Pass,
) -> None:
    passes = one_pass.run({"bob": FakeICloud({BOB: [photo(2, library=BOB)]})})

    assert [(p.account, p.unavailable) for p in passes] == [("bob", None)]


class ExpiresWhileReading:
    def libraries(self) -> Sequence[Library]:
        return [ALICE]

    def contributor(self) -> str:  # pragma: no cover
        return "_alice"

    def changes(self, library: Library, cursor: str | None) -> Changes:  # noqa: ARG002
        raise ICloudUnavailable("the iCloud session has expired")

    def download(self, photo: Photo, role: Role, into: Path) -> None:  # pragma: no cover
        raise NotImplementedError


def test_a_dry_run_plans_from_the_cursor_and_changes_nothing(state: StateStore) -> None:
    state.save_cursor(ALICE, "1", at=NOW)
    alice = FakeICloud({ALICE: [photo(1)]})
    alice.put(photo(2))
    alice.put(photo(3))

    [planned] = plan_pass(accounts("alice"), lambda _: alice, state, OPTIONS, lambda: NOW)

    assert [item.photo.key.record for item in planned.libraries[0].plan.items] == ["R0003"]
    assert state.cursor(ALICE) == "1"
    assert alice.downloads == []


def test_a_dry_run_reports_an_account_it_cannot_read(state: StateStore) -> None:
    [planned] = plan_pass(
        accounts("alice"), lambda _: ExpiresWhileReading(), state, OPTIONS, lambda: NOW
    )

    assert (planned.unavailable, planned.libraries) == ("the iCloud session has expired", ())


ALBUM = Destination("album", "album-1", "Family")


def shared_photo(number: int, contributor: str, *, hidden: bool = False) -> Photo:
    return photo(number, library=SHARED, contributor=contributor, hidden=hidden)


def members(*photos: Photo, bob_sees_it: bool = True) -> dict[str, ICloudPhotos]:
    """Alice and Bob, both members of the Shared Library that holds `photos`."""
    return {
        "alice": FakeICloud({ALICE: [], SHARED: list(photos)}, contributor="_alice"),
        "bob": FakeICloud(
            {BOB: [], **({SHARED: list(photos)} if bob_sees_it else {})}, contributor="_bob"
        ),
    }


def test_the_shared_library_is_read_once_through_the_first_member(one_pass: Pass) -> None:
    icloud = members(shared_photo(1, "_alice"))

    alice, bob = one_pass.run(icloud)

    assert [library.plan.library for library in alice.libraries] == [ALICE, SHARED]
    assert [library.plan.library for library in bob.libraries] == [BOB]
    assert SHARED not in [read for read, _ in icloud["bob"].reads]  # type: ignore[attr-defined]
    assert one_pass.state.cursor(SHARED) == "0"


def test_each_shared_photo_goes_to_its_contributor(one_pass: Pass) -> None:
    one_pass.run(members(shared_photo(1, "_alice"), shared_photo(2, "_bob")))

    owners = {
        upload["file"]: key
        for upload, key in zip(one_pass.immich.uploads, one_pass.keys(), strict=True)
    }
    assert owners == {"IMG_0001.HEIC": "key-alice", "IMG_0002.HEIC": "key-bob"}


def test_a_shared_photo_of_someone_without_an_account_is_left_out(one_pass: Pass) -> None:
    [alice, _] = one_pass.run(members(shared_photo(1, "_carol")))

    [left] = alice.libraries[1].plan.skipped
    assert left.reason == "put in the Shared Library by someone without an account here"
    assert one_pass.state.cursor(SHARED) == "0"


def test_a_fallback_owner_takes_the_photos_of_someone_without_an_account(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, fallback_owner="bob")

    one_pass.run(members(shared_photo(1, "_carol")), options)

    assert one_pass.keys() == ["key-bob"]


def test_photos_of_an_unknown_contributor_wait_for_every_account_to_be_known(
    one_pass: Pass,
) -> None:
    icloud = members(shared_photo(1, "_bob"))
    del icloud["bob"]  # never signed in: its id is not known

    alice, _ = one_pass.run(icloud, configured=("bob",))

    [left] = alice.libraries[1].plan.skipped
    assert left.retry
    assert one_pass.state.cursor(SHARED) is None


def test_the_owner_of_a_photo_several_people_shared_does_not_depend_on_who_is_read_first(
    one_pass: Pass,
) -> None:
    shared = photo(1, library=SHARED, contributors=("_bob", "_alice"))
    before = members(shared)
    del before["bob"]  # never signed in: its id is not known

    one_pass.run(before, configured=("bob",))
    waited = one_pass.keys()
    one_pass.run(members(shared))

    assert waited == []
    assert one_pass.keys() == ["key-bob"]


def test_an_account_seen_before_keeps_its_photos_while_its_session_is_expired(
    one_pass: Pass,
) -> None:
    one_pass.state.remember_contributor("bob", "_bob")
    icloud = members(shared_photo(1, "_bob"))
    del icloud["bob"]

    one_pass.run(icloud, configured=("bob",))

    assert one_pass.keys() == ["key-bob"]


def test_shared_photos_are_published_once_each_by_its_owner(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, target=Target("album", "Family"))
    icloud = members(
        shared_photo(1, "_alice"), shared_photo(2, "_bob"), shared_photo(3, "_bob", hidden=True)
    )

    [alice, _] = one_pass.run(icloud, options, {"alice": ALBUM, "bob": ALBUM})
    told = list(one_pass.told)
    one_pass.run(icloud, options, {"alice": ALBUM, "bob": ALBUM})

    assert one_pass.immich.published == [
        ("album-1", "key-alice", ["asset-IMG_0001.HEIC"]),
        ("album-1", "key-bob", ["asset-IMG_0002.HEIC"]),
    ]
    assert alice.libraries[1].published == 2
    assert told[-1] == "  published 2 photos to album:Family"


def test_a_dry_run_shows_who_each_shared_photo_goes_to(state: StateStore) -> None:
    icloud = members(shared_photo(1, "_bob"))

    alice, _ = plan_pass(
        accounts("alice", "bob"), lambda account: icloud[account.name], state, OPTIONS, lambda: NOW
    )

    [item] = alice.libraries[1].plan.items
    assert item.owner == "bob"
    assert state.cursor(SHARED) is None


def test_a_session_failing_in_the_shared_library_stops_that_account(one_pass: Pass) -> None:
    class Expires(FakeICloud):
        def changes(self, library: Library, cursor: str | None) -> Changes:
            if library.kind == "shared":
                raise ICloudUnavailable("the iCloud session has expired")
            return super().changes(library, cursor)

    icloud = members(shared_photo(1, "_alice"))
    icloud["alice"] = Expires({ALICE: [photo(2)], SHARED: []})

    alice, _ = one_pass.run(icloud)

    assert alice.unavailable == "the iCloud session has expired"
    assert [library.imported for library in alice.libraries] == [1]


def test_a_refused_publication_is_tried_again_at_the_next_pass(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, target=Target("album", "Family"))
    refusal = httpx.Response(400, json={"message": "no access"})
    one_pass.immich.routes["PUT", "/api/albums/album-1/assets"] = refusal
    icloud = members(shared_photo(1, "_alice"))

    one_pass.run(icloud, options, {"alice": ALBUM, "bob": ALBUM})

    assert one_pass.told[-1] == (
        "  not published, tried again at the next pass: "
        "Immich answered 400 to PUT /albums/album-1/assets: no access"
    )
    assert one_pass.state.published(SHARED, "album:Family") == set()


def test_flags_changed_in_photos_after_the_import_are_applied_once(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1), photo(2), photo(3, favorite=True)]})
    one_pass.run({"alice": alice})
    alice.put(photo(1, favorite=True))
    alice.put(photo(2, hidden=True))
    alice.put(photo(3))

    [changed] = one_pass.run({"alice": alice})
    [again] = one_pass.run({"alice": alice})

    assert changed.libraries[0].changed == 3
    assert one_pass.immich.updates == [
        {"ids": ["asset-IMG_0001.HEIC"], "isFavorite": True},
        {"ids": ["asset-IMG_0002.HEIC"], "visibility": "locked"},
        {"ids": ["asset-IMG_0003.HEIC"], "isFavorite": False},
    ]
    assert "  changed   2026-11-28 18:02  IMG_0002.HEIC  hidden: to the locked folder" in (
        one_pass.told
    )
    assert again.libraries[0].changed == 0


def test_a_refused_change_keeps_the_cursor_and_is_tried_again(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.run({"alice": alice})
    cursor = one_pass.state.cursor(ALICE)
    alice.put(photo(1, favorite=True))
    one_pass.immich.routes["PATCH", "/api/assets"] = httpx.Response(500, json={"message": "down"})

    [failed] = one_pass.run({"alice": alice})

    assert [(p.key.record, why) for p, why in failed.libraries[0].failed] == [
        ("R0001", "Immich answered 500 to PATCH /assets: down")
    ]
    assert one_pass.state.cursor(ALICE) == cursor


def test_a_dry_run_shows_the_flags_to_change(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.run({"alice": alice})
    alice.put(photo(1, favorite=True))

    [planned] = plan_pass(accounts("alice"), lambda _: alice, one_pass.state, OPTIONS, lambda: NOW)

    [change] = planned.libraries[0].to_change
    assert change.favorite is True
    assert one_pass.immich.updates == []


def test_the_favourite_of_a_locked_photo_is_only_recorded(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1, hidden=True)]})
    one_pass.run({"alice": alice})
    updates = list(one_pass.immich.updates)
    alice.put(photo(1, hidden=True, favorite=True))

    [recorded] = one_pass.run({"alice": alice})

    assert (recorded.libraries[0].changed, one_pass.immich.updates) == (0, updates)
    assert one_pass.state.imports(ALICE)["R0001"].favorite


def test_the_shared_library_can_be_left_out(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, shared=False)
    icloud = members(shared_photo(1, "_alice"))

    alice, _ = one_pass.run(icloud, options)

    assert [library.plan.library for library in alice.libraries] == [ALICE]
    assert one_pass.state.cursor(SHARED) is None


RULES = DeletionRules(window=timedelta(days=30), brake=10, personal_delay=timedelta(0))
DELETING = Options(skip_hidden=False, since=None, full=False, deletions=RULES)


def deleted_after_import(one_pass: Pass, *photos: Photo) -> FakeICloud:
    alice = FakeICloud({ALICE: list(photos)})
    one_pass.run({"alice": alice}, DELETING)
    alice.delete(photos[0])
    return alice


def test_a_photo_deleted_in_photos_goes_to_the_immich_trash(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1, roles=[Role.ORIGINAL, Role.EDITED]), photo(2))

    [deleting] = one_pass.run({"alice": alice}, DELETING)

    assert one_pass.immich.trashed == {"asset-IMG_0001.HEIC", "asset-IMG_E0001.HEIC"}
    assert deleting.libraries[0].trashed == 1
    assert "  trashed   2026-11-28 18:02  IMG_0001.HEIC  deleted in Photos" in one_pass.told
    assert one_pass.state.imports(ALICE)["R0001"].trashed_at == NOW
    assert one_pass.state.pending_deletions() == []


def test_a_photo_shown_again_in_photos_comes_out_of_the_trash(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1))
    one_pass.run({"alice": alice}, DELETING)
    alice.put(photo(1))

    [restoring] = one_pass.run({"alice": alice}, DELETING)

    assert one_pass.immich.trashed == set()
    assert restoring.libraries[0].restored == 1
    assert one_pass.state.imports(ALICE)["R0001"].trashed_at is None


def test_a_photo_shown_again_before_it_was_trashed_is_no_longer_to_trash(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1))
    waiting = replace(DELETING, deletions=replace(RULES, personal_delay=timedelta(hours=24)))
    [held] = one_pass.run({"alice": alice}, waiting)
    alice.put(photo(1))

    one_pass.run({"alice": alice}, waiting)

    assert [kept.reason for kept in held.libraries[0].kept] == [
        "deleted from a personal library: it may be moving to the Shared Library"
    ]
    assert one_pass.state.pending_deletions() == []
    assert one_pass.immich.trashed == set()


def test_deletions_go_on_in_the_libraries_read_while_another_waits(one_pass: Pass) -> None:
    """Design §8.3: only the deletions of a library the pass could not read wait."""
    alice = deleted_after_import(one_pass, photo(1))
    one_pass.state.start_import(photo(2, library=BOB).key, owner="bob")
    one_pass.state.note_deletions(BOB, ["R0002"], at=NOW)  # seen before his session expired

    one_pass.run({"alice": alice}, DELETING, configured=("bob",))

    assert one_pass.immich.trashed == {"asset-IMG_0001.HEIC"}
    assert [d.key for d in one_pass.state.pending_deletions()] == [photo(2, library=BOB).key]


def test_deletions_beyond_the_brake_wait_and_say_so(one_pass: Pass) -> None:
    braking = replace(DELETING, deletions=replace(RULES, brake=1))
    alice = FakeICloud({ALICE: [photo(1), photo(2)]})
    one_pass.run({"alice": alice}, braking)
    alice.delete(photo(1))
    alice.delete(photo(2))

    [held] = one_pass.run({"alice": alice}, braking)

    assert held.libraries[0].brake
    assert one_pass.immich.trashed == set()
    assert render_results([held]).splitlines()[-1] == (
        "Deletions are held by the brake: accept them with `immich-icloud-sync accept-deletions`"
    )
    one_pass.state.accept_deletions()
    one_pass.run({"alice": alice}, braking)
    assert len(one_pass.immich.trashed) == 2


def test_a_photo_kept_for_good_is_no_longer_waiting(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1, hidden=True))

    [kept] = one_pass.run({"alice": alice}, DELETING)

    assert kept.libraries[0].kept[0].final
    assert one_pass.state.pending_deletions() == []


def test_a_refused_trashing_is_tried_again_at_the_next_pass(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1))
    one_pass.immich.routes["DELETE", "/api/assets"] = httpx.Response(500, json={"message": "down"})

    one_pass.run({"alice": alice}, DELETING)

    assert "Immich answered 500 to DELETE /assets: down" in one_pass.told[-1]
    assert len(one_pass.state.pending_deletions()) == 1


def test_a_refused_restore_fails_the_photo(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1))
    one_pass.run({"alice": alice}, DELETING)
    alice.put(photo(1))
    refusal = httpx.Response(500, json={"message": "down"})
    one_pass.immich.routes["POST", "/api/trash/restore/assets"] = refusal

    [failed] = one_pass.run({"alice": alice}, DELETING)

    assert [why for _, why in failed.libraries[0].failed] == [
        "Immich answered 500 to POST /trash/restore/assets: down"
    ]


def test_a_dry_run_shows_what_would_be_trashed(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1))

    [planned] = plan_pass(accounts("alice"), lambda _: alice, one_pass.state, DELETING, lambda: NOW)

    assert [trash.filename for trash in planned.libraries[0].trash] == ["IMG_0001.HEIC"]
    assert one_pass.immich.trashed == set()


def test_deletions_are_not_followed_when_off(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.run({"alice": alice})
    alice.delete(photo(1))

    one_pass.run({"alice": alice})

    assert one_pass.state.pending_deletions() == []
    assert one_pass.immich.trashed == set()


def test_a_deleted_duplicate_leaves_the_file_its_twin_still_uses(one_pass: Pass) -> None:
    """Photos duplicated in Photos share their original (F19)."""
    twin = replace(photo(1), key=PhotoKey(ALICE, "R0002"))
    alice = FakeICloud({ALICE: [photo(1), twin]})
    one_pass.run({"alice": alice}, DELETING)
    alice.delete(twin)

    one_pass.run({"alice": alice}, DELETING)

    assert one_pass.immich.trashed == set()
    assert one_pass.state.imports(ALICE)["R0002"].trashed_at == NOW


def test_a_photo_immich_keeps_refusing_stops_holding_its_library(one_pass: Pass) -> None:
    """One photo refused for good must not keep the feed of its library from moving on."""
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.immich.refused = {"IMG_0001.HEIC"}
    cursors = []

    passes = []
    for _ in range(3):
        [account] = one_pass.run({"alice": alice})
        passes.append(account)
        cursors.append(one_pass.state.cursor(ALICE))

    assert cursors == [None, None, "0"]
    assert [len(p.libraries[0].given_up) for p in passes] == [0, 0, 1]
    assert render_results([passes[-1]]) == (
        "alice, personal library: 0 imported, 1 failed again, left for the next full read\n"
    )


def test_a_photo_done_at_last_counts_its_failures_from_one_again(one_pass: Pass) -> None:
    alice = FakeICloud({ALICE: [photo(1)]})
    one_pass.immich.refused = {"IMG_0001.HEIC"}
    one_pass.run({"alice": alice})
    one_pass.run({"alice": alice})
    one_pass.immich.refused = set()
    one_pass.run({"alice": alice})
    alice.put(photo(1, favorite=True))
    one_pass.immich.routes["PATCH", "/api/assets"] = httpx.Response(500, json={"message": "down"})

    [account] = one_pass.run({"alice": alice})

    assert account.libraries[0].given_up == ()


SPACE = Destination("space", "space-1", "Family")


def test_a_photo_the_destination_refuses_is_tried_again_then_given_up(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, target=Target("space", "Family"))
    icloud = members(shared_photo(1, "_alice"), shared_photo(2, "_alice"))
    one_pass.immich.unpublishable = {"asset-IMG_0001.HEIC"}

    results = [
        one_pass.run(icloud, options, {"alice": SPACE, "bob": SPACE})[0].libraries[1]
        for _ in range(3)
    ]

    assert [(lib.published, lib.unpublished) for lib in results] == [(1, 1), (0, 1), (0, 0)]
    assert one_pass.state.published(SHARED, "space:Family") == {"R0001", "R0002"}
    assert (
        "  IMG_0001.HEIC: refused by space:Family again (Not found or no asset.share access), "
        "given up" in one_pass.told
    )


def test_a_destination_refusing_everything_is_tried_again(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, target=Target("album", "Family"))
    one_pass.immich.routes["PUT", "/api/albums/album-1/assets"] = httpx.Response(
        403, json={"message": "no access"}
    )

    [alice, _] = one_pass.run(
        members(shared_photo(1, "_alice")), options, {"alice": ALBUM, "bob": ALBUM}
    )

    assert alice.libraries[1].unpublished == 1
    assert one_pass.state.published(SHARED, "album:Family") == set()


def test_a_file_trashed_with_a_deleted_photo_comes_back_with_a_new_one(one_pass: Pass) -> None:
    """Deleted in Photos and trashed, then the same file added again as a new photo."""
    alice = deleted_after_import(one_pass, photo(1))
    one_pass.run({"alice": alice}, DELETING)
    alice.put(replace(photo(1), key=PhotoKey(ALICE, "R0009")))

    one_pass.run({"alice": alice}, DELETING)

    assert one_pass.immich.trashed == set()
    assert one_pass.state.imports(ALICE)["R0009"].done


def alice_alone(*photos: Photo) -> dict[str, ICloudPhotos]:
    """Alice, after Bob was taken out of the configuration."""
    return {"alice": FakeICloud({ALICE: [], SHARED: list(photos)}, contributor="_alice")}


def test_photos_of_an_account_taken_out_of_the_configuration_are_left_alone(
    one_pass: Pass,
) -> None:
    one_pass.immich.refused = {"IMG_0003.HEIC"}
    one_pass.run(members(shared_photo(2, "_bob"), shared_photo(3, "_bob")))
    updates = list(one_pass.immich.updates)
    favourite = replace(shared_photo(2, "_bob"), favorite=True)

    [alice] = one_pass.run(alice_alone(favourite, shared_photo(3, "_bob"), shared_photo(4, "_bob")))

    assert one_pass.immich.updates == updates
    assert {left.photo.key.record: left.reason for left in alice.libraries[1].plan.skipped} == {
        "R0003": "its owner, bob, is not an account here",
        "R0004": "put in the Shared Library by someone without an account here",
    }


def test_a_deletion_of_an_account_taken_out_is_kept(one_pass: Pass) -> None:
    icloud = members(shared_photo(1, "_bob"))
    one_pass.run(icloud, DELETING)
    alone = alice_alone(shared_photo(1, "_bob"))
    alone["alice"].delete(shared_photo(1, "_bob"))  # type: ignore[attr-defined]

    [alice] = one_pass.run(alone, DELETING)

    assert [kept.reason for kept in alice.libraries[1].kept] == ["its owner is not an account here"]
    assert one_pass.immich.trashed == set()


def test_a_photo_of_an_account_taken_out_is_not_published(one_pass: Pass) -> None:
    options = Options(skip_hidden=False, since=None, full=False, target=Target("album", "Family"))
    refusal = httpx.Response(403, json={"message": "no access"})
    one_pass.immich.routes["PUT", "/api/albums/album-1/assets"] = refusal
    one_pass.run(members(shared_photo(1, "_bob")), options, {"alice": ALBUM, "bob": ALBUM})
    del one_pass.immich.routes["PUT", "/api/albums/album-1/assets"]

    [alice] = one_pass.run(alice_alone(shared_photo(1, "_bob")), options, {"alice": ALBUM})

    assert (alice.libraries[1].published, alice.libraries[1].unpublished) == (0, 0)


def test_a_photo_trashed_before_deletions_were_turned_off_still_comes_back(one_pass: Pass) -> None:
    alice = deleted_after_import(one_pass, photo(1))
    one_pass.run({"alice": alice}, DELETING)
    alice.put(photo(1))

    [restoring] = one_pass.run({"alice": alice})  # deletions off now

    assert restoring.libraries[0].restored == 1
