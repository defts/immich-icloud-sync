"""Design §8.7: a pass can stop anywhere, and the next one converges without duplicates.

Progress is written step by step; wherever a pass stopped, the next plan resumes from there with
the same owner and the files already uploaded. Uploading a file Immich already holds returns the
existing asset rather than a copy: checked against real servers in
`tests/integration/test_contract.py`.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from immich_icloud_sync.icloud.model import Photo, Role
from immich_icloud_sync.immich.errors import ImmichUnreachable
from immich_icloud_sync.rules.imports import Action, plan_imports
from immich_icloud_sync.state.records import ImportState
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.apply import Importer
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import AssetsStub

ROLES = (Role.LIVE_VIDEO, Role.ORIGINAL, Role.EDITED)
PHOTO = photo(1, roles=ROLES)
NOW = datetime(2026, 12, 5, tzinfo=UTC)


@pytest.mark.parametrize("uploaded", range(len(ROLES) + 1))
def test_a_pass_stopped_during_an_import_resumes_it(tmp_path: Path, uploaded: int) -> None:
    with StateStore.open(tmp_path / "state.db") as store:
        store.start_import(PHOTO.key, owner="alice")
        for role in ROLES[:uploaded]:
            store.record_file(PHOTO.key, role, asset_id=f"asset-{role}", fingerprint="f")

    with StateStore.open(tmp_path / "state.db") as store:
        plan = plan_imports(ALICE, [PHOTO], store.imports(ALICE), owner="bob", skip_hidden=False)

    [item] = plan.items
    assert item.action is Action.RESUME
    assert item.owner == "alice"
    assert set(item.uploads) == set(ROLES[uploaded:])


def test_a_finished_import_is_not_planned_again(tmp_path: Path) -> None:
    with StateStore.open(tmp_path / "state.db") as store:
        store.start_import(PHOTO.key, owner="alice")
        for role in ROLES:
            fingerprint = PHOTO.resource(role).fingerprint
            store.record_file(PHOTO.key, role, asset_id=f"asset-{role}", fingerprint=fingerprint)
        store.finish_import(PHOTO.key, at=datetime(2026, 12, 5, tzinfo=UTC))

        plan = plan_imports(ALICE, [PHOTO], store.imports(ALICE), owner="alice", skip_hidden=False)

    assert plan.items == ()
    assert plan.up_to_date == 1


def run_to_the_end(tmp_path: Path, shown: Photo, immich: AssetsStub, icloud: FakeICloud) -> None:
    """One pass over `shown`, as the command runs it: plan from the state, then import."""
    workdir = tmp_path / "tmp"
    workdir.mkdir(exist_ok=True)
    with StateStore.open(tmp_path / "state.db") as state, immich.client() as client:
        plan = plan_imports(ALICE, [shown], state.imports(ALICE), owner="alice", skip_hidden=False)
        importer = Importer(
            icloud=icloud, immich={"alice": client}, state=state, workdir=workdir, now=lambda: NOW
        )
        for item in plan.items:
            importer.run(item)


def final_state(tmp_path: Path) -> ImportState:
    with StateStore.open(tmp_path / "state.db") as state:
        return state.imports(ALICE)[PHOTO.key.record]


VISIBLE = photo(1, roles=ROLES)
HIDDEN = photo(1, roles=ROLES, hidden=True)
REQUESTS = {"visible": 4, "hidden": 4}  # three uploads, then a stack or a lock


@pytest.mark.parametrize(
    ("shown", "stop_at"),
    [
        pytest.param(shown, stop, id=f"{name}, stopped at request {stop}")
        for name, shown in (("visible", VISIBLE), ("hidden", HIDDEN))
        for stop in range(REQUESTS[name])
    ],
)
def test_wherever_a_pass_stops_the_next_one_finishes_the_photo(
    tmp_path: Path, shown: Photo, stop_at: int
) -> None:
    expected = tmp_path / "uninterrupted"
    expected.mkdir()
    run_to_the_end(expected, shown, AssetsStub(), FakeICloud({ALICE: [shown]}))
    immich, icloud = AssetsStub(), FakeICloud({ALICE: [shown]})
    immich.stop_at = stop_at

    with pytest.raises(ImmichUnreachable):
        run_to_the_end(tmp_path, shown, immich, icloud)
    run_to_the_end(tmp_path, shown, immich, icloud)

    assert final_state(tmp_path) == final_state(expected)
    downloads = [role for _, role in icloud.downloads]
    assert len(downloads) - len(set(downloads)) <= 1  # only the file in flight comes again
    if shown.hidden:
        stills = {"asset-IMG_0001.HEIC", "asset-IMG_E0001.HEIC"}
        assert stills <= immich.locked
    else:
        assert immich.stacks[-1] == ["asset-IMG_E0001.HEIC", "asset-IMG_0001.HEIC"]
