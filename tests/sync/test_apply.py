import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from immich_icloud_sync.icloud.model import Photo, Place, Resource, Role
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichUnreachable
from immich_icloud_sync.rules.flags import FlagChange, plan_flags
from immich_icloud_sync.rules.imports import Action, PlannedImport, plan_imports
from immich_icloud_sync.state.records import ImportState
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.apply import Importer, PhotoFailed, set_flags
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import AssetsStub

NOW = datetime(2026, 12, 5, 21, 0, tzinfo=UTC)
LIVE = (Role.ORIGINAL, Role.LIVE_VIDEO)
EDITED = (Role.ORIGINAL, Role.EDITED)


@pytest.fixture
def immich() -> AssetsStub:
    return AssetsStub()


@pytest.fixture
def state(tmp_path: Path) -> Iterator[StateStore]:
    with StateStore.open(tmp_path / "state.db") as store:
        yield store


class Setup:
    def __init__(self, tmp_path: Path, immich: AssetsStub, state: StateStore) -> None:
        self.workdir = tmp_path / "tmp"
        self.workdir.mkdir()
        self.immich, self.state = immich, state

    def run(self, item: PlannedImport, icloud: FakeICloud | None = None) -> None:
        icloud = icloud or FakeICloud({ALICE: [item.photo]})
        with self.immich.client() as client:
            importer = Importer(
                icloud=icloud,
                immich={"alice": client},
                state=self.state,
                workdir=self.workdir,
                now=lambda: NOW,
            )
            importer.run(item)

    def known(self, photo: Photo) -> ImportState | None:
        return self.state.imports(ALICE).get(photo.key.record)

    def clients(self) -> dict[str, ImmichClient]:
        return {"alice": self.immich.client()}


@pytest.fixture
def setup(tmp_path: Path, immich: AssetsStub, state: StateStore) -> Setup:
    return Setup(tmp_path, immich, state)


def planned(photo: Photo, known: Mapping[str, ImportState] | None = None) -> PlannedImport:
    [item] = plan_imports(ALICE, [photo], known or {}, owner="alice", skip_hidden=False).items
    return item


def test_a_photo_is_downloaded_uploaded_and_recorded(setup: Setup) -> None:
    new = photo(1, taken="2025-07-14T22:30:00+02:00", favorite=True)

    setup.run(planned(new))

    [upload] = setup.immich.uploads
    assert upload["file"] == "IMG_0001.HEIC"
    assert upload["assetData"] == f"{new.key}/original"
    assert (upload["visibility"], upload["isFavorite"]) == ("timeline", "true")
    assert upload["fileCreatedAt"] == "2025-07-14T22:30:00+02:00"
    assert setup.known(new) == ImportState(
        "alice",
        {Role.ORIGINAL: "asset-IMG_0001.HEIC"},
        NOW,
        favorite=True,
        filename="IMG_0001.HEIC",
        taken_at=new.taken_at,
        fingerprints={Role.ORIGINAL: new.resource(Role.ORIGINAL).fingerprint},
    )
    assert list(setup.workdir.iterdir()) == []


def test_date_place_and_caption_go_with_each_still(setup: Setup) -> None:
    new = photo(1, roles=EDITED, caption="Fireworks", place=Place(48.8584, 2.2945))

    setup.run(planned(new))

    for upload in setup.immich.uploads:
        assert 'exif:DateTimeOriginal="2026-11-28T18:02:00+01:00"' in upload["sidecarData"]
        assert 'exif:GPSLatitude="48,51.50400N"' in upload["sidecarData"]
        assert ">Fireworks<" in upload["sidecarData"]
    assert setup.immich.updates == []


def test_a_live_photo_has_its_hidden_video_uploaded_first_and_linked(setup: Setup) -> None:
    setup.run(planned(photo(1, roles=LIVE)))

    video, still = setup.immich.uploads
    assert (video["file"], video["visibility"], video["isFavorite"]) == (
        "IMG_0001.MOV",
        "hidden",
        "false",
    )
    assert still["livePhotoVideoId"] == "asset-IMG_0001.MOV"
    assert "sidecarData" not in video
    assert "sidecarData" in still
    assert setup.immich.stacks == []


def test_an_edited_photo_is_stacked_with_its_edit_on_top(setup: Setup) -> None:
    setup.run(planned(photo(1, roles=(*EDITED, Role.ALTERNATE))))

    assert setup.immich.stacks == [
        ["asset-IMG_E0001.HEIC", "asset-IMG_0001.HEIC", "asset-IMG_0001.JPG"]
    ]


def test_an_edit_made_later_joins_the_photo(setup: Setup) -> None:
    edited = photo(1, roles=EDITED)
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "asset-IMG_0001.HEIC"}, NOW)}

    setup.run(planned(edited, known))

    assert [upload["file"] for upload in setup.immich.uploads] == ["IMG_E0001.HEIC"]
    assert setup.immich.stacks == [["asset-IMG_E0001.HEIC", "asset-IMG_0001.HEIC"]]


def test_a_resumed_import_uploads_only_what_is_missing(setup: Setup) -> None:
    live = photo(1, roles=LIVE)
    setup.state.start_import(live.key, owner="alice")
    setup.state.record_file(live.key, Role.LIVE_VIDEO, asset_id="video", fingerprint="f")
    icloud = FakeICloud({ALICE: [live]})

    setup.run(planned(live, setup.state.imports(ALICE)), icloud)

    assert icloud.downloads == [(live.key, Role.ORIGINAL)]
    [still] = setup.immich.uploads
    assert still["livePhotoVideoId"] == "video"
    known = setup.known(live)
    assert known is not None
    assert known.files == {Role.LIVE_VIDEO: "video", Role.ORIGINAL: "asset-IMG_0001.HEIC"}
    assert known.imported_at == NOW


def test_a_hidden_photo_goes_hidden_then_to_the_locked_folder_unstacked(setup: Setup) -> None:
    hidden = photo(1, roles=(*LIVE, Role.EDITED), hidden=True, caption="Secret")

    setup.run(planned(hidden))

    assert {upload["visibility"] for upload in setup.immich.uploads} == {"hidden"}
    assert setup.immich.stacks == []
    assert setup.immich.updates == [
        {"ids": ["asset-IMG_E0001.HEIC", "asset-IMG_0001.HEIC"], "visibility": "locked"}
    ]
    assert all(">Secret<" in upload["sidecarData"] for upload in setup.immich.uploads[1:])
    known = setup.known(hidden)
    assert known is not None
    assert (known.locking, known.done) == (True, True)


def test_the_lock_is_remembered_before_it_is_asked_for(setup: Setup) -> None:
    hidden = photo(1, hidden=True)
    setup.immich.routes["PATCH", "/api/assets"] = httpx.Response(500, json={"message": "down"})

    with pytest.raises(PhotoFailed):
        setup.run(planned(hidden))

    known = setup.known(hidden)
    assert known is not None
    assert (known.locking, known.done) == (True, False)


def test_a_lock_asked_for_again_is_finished_even_if_it_was_done(setup: Setup) -> None:
    hidden = photo(1, roles=EDITED, hidden=True)
    setup.state.start_import(hidden.key, owner="alice")
    for role in EDITED:
        name = hidden.resource(role).filename
        setup.state.record_file(hidden.key, role, asset_id=f"asset-{name}", fingerprint="f")
    setup.state.start_locking(hidden.key)
    setup.immich.locked = {"asset-IMG_0001.HEIC"}

    setup.run(planned(hidden, setup.state.imports(ALICE)))

    assert setup.immich.uploads == []
    assert setup.immich.locked == {"asset-IMG_0001.HEIC", "asset-IMG_E0001.HEIC"}
    known = setup.known(hidden)
    assert known is not None
    assert known.done


def test_a_hidden_photo_whose_file_immich_holds_locked_is_finished(setup: Setup) -> None:
    """Another tool locked it already: Immich answers the upload with that asset, which the API
    key cannot reach (R5)."""
    hidden = photo(1, hidden=True)
    setup.immich.uploads.append({"file": "IMG_0001.HEIC"})
    setup.immich.locked = {"asset-IMG_0001.HEIC"}

    setup.run(planned(hidden))

    known = setup.known(hidden)
    assert known is not None
    assert (known.files, known.locking, known.done) == (
        {Role.ORIGINAL: "asset-IMG_0001.HEIC"},
        True,
        True,
    )


def test_a_lock_asked_for_again_still_fails_on_another_refusal(setup: Setup) -> None:
    hidden = photo(1, hidden=True)
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "old"}, locking=True)}
    setup.immich.routes["PATCH", "/api/assets"] = httpx.Response(500, json={"message": "down"})

    with pytest.raises(PhotoFailed, match="down"):
        setup.run(planned(hidden, known))


def test_an_edit_of_a_locked_photo_is_locked_alone(setup: Setup) -> None:
    hidden = photo(1, roles=EDITED, hidden=True)
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "old"}, NOW, locking=True)}
    setup.immich.locked = {"old"}

    setup.run(planned(hidden, known))

    assert setup.immich.stacks == []
    [update] = setup.immich.updates
    assert (update["ids"], update["visibility"]) == (["asset-IMG_E0001.HEIC"], "locked")


def test_a_failed_download_fails_the_photo_alone(setup: Setup) -> None:
    broken = photo(1, roles=EDITED)
    icloud = FakeICloud({ALICE: [broken]})
    icloud.broken = {(broken.key, Role.EDITED)}

    with pytest.raises(PhotoFailed, match=r"IMG_E0001\.HEIC: the fingerprint differs"):
        setup.run(planned(broken), icloud)

    known = setup.known(broken)
    assert known is not None
    assert (known.files, known.done) == ({Role.ORIGINAL: "asset-IMG_0001.HEIC"}, False)
    assert list(setup.workdir.iterdir()) == []


def test_a_refused_upload_fails_the_photo_alone(setup: Setup) -> None:
    setup.immich.refused = {"IMG_0001.HEIC"}

    with pytest.raises(PhotoFailed, match="Unsupported file type"):
        setup.run(planned(photo(1)))

    assert list(setup.workdir.iterdir()) == []


def test_an_unreachable_immich_stops_everything(setup: Setup) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    setup.immich.routes["POST", "/api/assets"] = down

    with pytest.raises(ImmichUnreachable):
        setup.run(planned(photo(1)))


def test_each_owner_uploads_with_their_own_key(tmp_path: Path, state: StateStore) -> None:
    immich = AssetsStub()
    workdir = tmp_path / "tmp"
    workdir.mkdir()
    bobs = photo(1)
    [item] = plan_imports(ALICE, [bobs], {}, owner="bob", skip_hidden=False).items
    with immich.client("key-alice") as alice, immich.client("key-bob") as bob:
        Importer(
            icloud=FakeICloud({ALICE: [bobs]}),
            immich={"alice": alice, "bob": bob},
            state=state,
            workdir=workdir,
            now=lambda: NOW,
        ).run(item)

    assert {request.headers["x-api-key"] for request in immich.requests} == {"key-bob"}


def flagged(setup: Setup, before: Photo, now: Photo) -> FlagChange:
    """`before` imported, then changed in Photos into `now`: the change a pass plans."""
    setup.run(planned(before))
    [change] = plan_flags([now], {now.key.record: setup.known(now)})  # type: ignore[dict-item]
    return change


def test_a_new_favourite_is_set_on_every_still_and_recorded(setup: Setup) -> None:
    now = photo(1, roles=EDITED, favorite=True)
    change = flagged(setup, photo(1, roles=EDITED), now)

    set_flags(change, immich=setup.clients(), state=setup.state)

    assert setup.immich.updates[-1] == {
        "ids": ["asset-IMG_E0001.HEIC", "asset-IMG_0001.HEIC"],
        "isFavorite": True,
    }
    assert plan_flags([now], setup.state.imports(ALICE)) == []


def test_a_photo_hidden_later_is_locked_and_recorded(setup: Setup) -> None:
    now = photo(1, roles=EDITED, hidden=True)
    change = flagged(setup, photo(1, roles=EDITED), now)

    set_flags(change, immich=setup.clients(), state=setup.state)

    assert setup.immich.updates[-1] == {
        "ids": ["asset-IMG_E0001.HEIC", "asset-IMG_0001.HEIC"],
        "visibility": "locked",
    }
    known = setup.known(now)
    assert known is not None
    assert (known.locking, known.hidden) == (True, True)


def test_a_lock_asked_for_again_takes_each_still_alone(setup: Setup) -> None:
    now = photo(1, roles=EDITED, hidden=True)
    change = flagged(setup, photo(1, roles=EDITED), now)
    setup.state.start_locking(now.key)  # the previous attempt stopped after locking the edit
    setup.immich.locked = {"asset-IMG_E0001.HEIC"}
    resumed = replace(change, resume=True)

    set_flags(resumed, immich=setup.clients(), state=setup.state)

    assert setup.immich.updates[-1] == {"ids": ["asset-IMG_0001.HEIC"], "visibility": "locked"}


def test_a_refused_change_fails_the_photo_and_records_nothing(setup: Setup) -> None:
    now = photo(1, favorite=True)
    change = flagged(setup, photo(1), now)
    setup.immich.routes["PATCH", "/api/assets"] = httpx.Response(403, json={"message": "no"})

    with pytest.raises(PhotoFailed, match="Immich answered 403 to PATCH /assets: no"):
        set_flags(change, immich=setup.clients(), state=setup.state)

    assert plan_flags([now], setup.state.imports(ALICE)) == [change]


def test_a_resumed_import_gives_its_earlier_stills_the_flags_of_now(setup: Setup) -> None:
    """Stopped while the photo was hidden, resumed once it was shown again and favourited."""
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "asset-IMG_0001.HEIC"}, hidden=True)}
    now = photo(1, roles=EDITED, favorite=True)

    setup.run(planned(now, known))

    assert setup.immich.updates == [
        {"ids": ["asset-IMG_0001.HEIC"], "isFavorite": True, "visibility": "timeline"}
    ]
    state = setup.known(now)
    assert state is not None
    assert (state.favorite, state.hidden, state.done) == (True, False, True)


def test_a_live_video_added_later_is_linked_to_its_still(setup: Setup) -> None:
    known = {"R0001": ImportState("alice", {Role.ORIGINAL: "asset-IMG_0001.HEIC"}, NOW)}
    setup.immich.routes["PATCH", "/api/assets/asset-IMG_0001.HEIC"] = httpx.Response(200, json={})

    setup.run(planned(photo(1, roles=LIVE), known))

    [link] = [r for r in setup.immich.requests if r.url.path == "/api/assets/asset-IMG_0001.HEIC"]
    assert json.loads(link.content) == {"livePhotoVideoId": "asset-IMG_0001.MOV"}


def edited_before(setup: Setup) -> Photo:
    """Photo 1, imported with an edit that Photos has since redone or undone."""
    first = photo(1, roles=EDITED)
    setup.run(planned(first))
    setup.immich.stacks.clear()
    return first


def test_an_edit_redone_goes_on_top_and_the_old_one_stays_below(setup: Setup) -> None:
    first = edited_before(setup)
    new_edit = Resource(Role.EDITED, "IMG_E0001 (2).HEIC", 1000, "new-edit")
    again = replace(first, resources=(first.resource(Role.ORIGINAL), new_edit))

    setup.run(planned(again, setup.state.imports(ALICE)))

    assert setup.immich.stacks == [
        ["asset-IMG_E0001 (2).HEIC", "asset-IMG_0001.HEIC", "asset-IMG_E0001.HEIC"]
    ]
    known = setup.known(again)
    assert known is not None
    assert (known.files[Role.EDITED], known.old_edits, known.done) == (
        "asset-IMG_E0001 (2).HEIC",
        ("asset-IMG_E0001.HEIC",),
        True,
    )


def test_an_edit_undone_puts_the_original_back_on_top(setup: Setup) -> None:
    first = edited_before(setup)
    undone = replace(first, resources=(first.resource(Role.ORIGINAL),))

    setup.run(planned(undone, setup.state.imports(ALICE)))

    assert setup.immich.stacks == [["asset-IMG_0001.HEIC", "asset-IMG_E0001.HEIC"]]
    assert setup.immich.uploads[-1]["file"] == "IMG_E0001.HEIC"  # nothing uploaded again


def test_an_edit_undone_while_the_pass_stopped_is_finished_by_the_next(setup: Setup) -> None:
    first = edited_before(setup)
    undone = replace(first, resources=(first.resource(Role.ORIGINAL),))
    setup.state.retire_edit(first.key)  # the pass stopped right after

    [item] = plan_imports(
        ALICE, [undone], setup.state.imports(ALICE), owner="alice", skip_hidden=False
    ).items
    setup.run(item)

    assert item.action is Action.RESUME
    assert setup.immich.stacks == [["asset-IMG_0001.HEIC", "asset-IMG_E0001.HEIC"]]
