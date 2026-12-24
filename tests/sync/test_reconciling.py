from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from immich_icloud_sync.icloud.model import Library, Role
from immich_icloud_sync.rules.reconcile import Found, Reconciliation
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.reconciling import adopt
from tests.fakes.icloud import ALICE, photo

NOW = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
SHARED = Library("shared", "SharedSync-0000")


@pytest.fixture
def state(tmp_path: Path) -> Iterator[StateStore]:
    with StateStore.open(tmp_path / "state.db") as store:
        yield store


def test_photos_found_are_recorded_as_imported_where_they_are(state: StateStore) -> None:
    live = photo(1, roles=[Role.ORIGINAL, Role.LIVE_VIDEO], favorite=True)
    shared = photo(2, library=SHARED, hidden=True)
    found = (
        Found(live, "alice", {Role.ORIGINAL: "o1"}),  # its video is missing: the next pass adds it
        Found(shared, "bob", {Role.ORIGINAL: "o2"}, expected="alice"),
    )

    adopted = adopt(
        Reconciliation(found, (), {}, ()), state, target="space:Family", now=lambda: NOW
    )

    assert adopted == 2
    first = state.imports(ALICE)["R0001"]
    assert (first.owner, first.files, first.done) == ("alice", {Role.ORIGINAL: "o1"}, True)
    assert not first.favorite  # not applied yet: the next pass applies the favourite of Photos
    assert first.fingerprints == {Role.ORIGINAL: live.resource(Role.ORIGINAL).fingerprint}
    second = state.imports(SHARED)["R0002"]
    assert (second.owner, second.hidden) == (
        "bob",
        False,
    )  # shown in Immich: the next pass locks it
    assert state.published(SHARED, "space:Family") == {"R0002"}


def test_a_photo_the_state_knows_is_left_as_it_is(state: StateStore) -> None:
    known = photo(1)
    state.start_import(known.key, owner="bob")

    adopted = adopt(
        Reconciliation((Found(known, "alice", {Role.ORIGINAL: "o1"}),), (), {}, ()),
        state,
        target=None,
        now=lambda: NOW,
    )

    assert adopted == 0
    assert state.imports(ALICE)["R0001"].owner == "bob"


def test_a_photo_recorded_under_a_partner_is_given_back_to_its_owner(state: StateStore) -> None:
    known = photo(1)
    state.start_import(known.key, owner="alice")
    state.record_file(known.key, Role.ORIGINAL, asset_id="o1", fingerprint="f1")
    state.finish_import(known.key, at=NOW)

    adopted = adopt(
        Reconciliation((Found(known, "bob", {Role.ORIGINAL: "o1"}),), (), {}, ()),
        state,
        target=None,
        now=lambda: NOW,
    )

    assert adopted == 1
    given = state.imports(ALICE)["R0001"]
    assert (given.owner, given.files, given.imported_at) == ("bob", {Role.ORIGINAL: "o1"}, NOW)
