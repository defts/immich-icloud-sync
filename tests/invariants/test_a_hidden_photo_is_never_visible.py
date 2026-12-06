"""Design §8.4: a hidden photo is never visible, at any point of its import.

The plan sends every hidden photo to the locked folder, or nowhere; the import uploads each of its
files hidden and then locks them, and never asks for anything else. That the server keeps them out
of every view is checked against real servers, in `tests/integration/test_contract.py`.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from immich_icloud_sync.icloud.model import Photo, Role
from immich_icloud_sync.rules.imports import plan_imports
from immich_icloud_sync.state.records import ImportState
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.apply import Importer
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import AssetsStub

ROLES = (Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED, Role.ALTERNATE)
NOW = datetime(2026, 12, 5, tzinfo=UTC)


def test_a_hidden_photo_is_planned_for_the_locked_folder() -> None:
    hidden = photo(1, roles=ROLES, hidden=True)
    started = {"R0002": ImportState("alice", {Role.ORIGINAL: "a1"})}
    photos = [hidden, photo(2, roles=ROLES, hidden=True)]

    plan = plan_imports(ALICE, photos, started, owner="alice", skip_hidden=False)

    assert len(plan.items) == 2
    assert all(item.locked for item in plan.items)


def test_a_hidden_photo_is_not_uploaded_in_skip_mode() -> None:
    plan = plan_imports(ALICE, [photo(1, hidden=True)], {}, owner="alice", skip_hidden=True)

    assert plan.items == ()


def import_hidden(tmp_path: Path, hidden: Photo, immich: AssetsStub, *, known: bool) -> None:
    with StateStore.open(tmp_path / "state.db") as state, immich.client() as client:
        if known:  # its original came earlier, and is in the locked folder already
            state.start_import(hidden.key, owner="alice")
            state.record_file(hidden.key, Role.ORIGINAL, asset_id="old", fingerprint="f")
            state.start_locking(hidden.key)
            state.finish_import(hidden.key, at=NOW)
            immich.locked.add("old")
        [item] = plan_imports(
            ALICE, [hidden], state.imports(ALICE), owner="alice", skip_hidden=False
        ).items
        workdir = tmp_path / "tmp"
        workdir.mkdir()
        Importer(
            icloud=FakeICloud({ALICE: [hidden]}),
            immich={"alice": client},
            state=state,
            workdir=workdir,
            now=lambda: NOW,
        ).run(item)


@pytest.mark.parametrize(
    ("roles", "known"),
    [
        pytest.param((Role.ORIGINAL,), False, id="photo"),
        pytest.param((Role.ORIGINAL, Role.LIVE_VIDEO), False, id="live photo"),
        pytest.param(ROLES, False, id="every file"),
        pytest.param((Role.ORIGINAL, Role.EDITED), True, id="edited after its import"),
    ],
)
def test_every_file_of_a_hidden_photo_is_uploaded_hidden_and_only_ever_locked(
    tmp_path: Path, roles: tuple[Role, ...], *, known: bool
) -> None:
    immich = AssetsStub()
    hidden = photo(1, roles=roles, hidden=True, favorite=True)

    import_hidden(tmp_path, hidden, immich, known=known)

    assert immich.uploads
    assert {upload["visibility"] for upload in immich.uploads} == {"hidden"}
    assert {update.get("visibility") for update in immich.updates} == {"locked"}
    assert immich.stacks == []
    stills = {f"asset-{upload['file']}" for upload in immich.uploads} - {"asset-IMG_0001.MOV"}
    assert stills <= immich.locked
