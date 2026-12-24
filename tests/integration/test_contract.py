"""What the tool relies on, checked against a real server through the client."""

from datetime import datetime
from pathlib import Path

import pytest

from immich_icloud_sync.icloud.model import Place
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused
from immich_icloud_sync.immich.models import AssetChanges, Destination, Upload, Visibility
from immich_icloud_sync.immich.preflight import (
    DELETION_PERMISSIONS,
    READING_PERMISSIONS,
    REQUIRED_PERMISSIONS,
    TARGET_PERMISSIONS,
    ServerProblems,
    check_server,
)
from immich_icloud_sync.rules.metadata import Metadata
from immich_icloud_sync.sync.sidecar import sidecar
from tests.integration.media import Media, image, video
from tests.integration.server import Person, Server

pytestmark = pytest.mark.integration

TAKEN = datetime.fromisoformat("2026-11-28T18:02:00+01:00")


def upload(
    client: ImmichClient,
    file: Path,
    *,
    visibility: Visibility = Visibility.TIMELINE,
    favorite: bool = False,
    live_video: str | None = None,
) -> Upload:
    return client.upload(
        file,
        filename=file.name,
        taken_at=TAKEN,
        visibility=visibility,
        favorite=favorite,
        live_video=live_video,
    )


def test_the_server_is_ready_for_a_key_with_the_required_permissions(
    client: ImmichClient, person: Person
) -> None:
    check = check_server({"alice": client})

    assert check.users["alice"].email == person.email


def test_a_key_without_a_required_permission_is_reported(server: Server, person: Person) -> None:
    key = person.api_key(REQUIRED_PERMISSIONS - {"stack.create"})

    with ImmichClient(server.url, key) as weak, pytest.raises(ServerProblems) as error:
        check_server({"alice": weak})

    assert error.value.problems == ("account alice: its API key lacks stack.create",)


def test_a_wrong_key_is_refused(server: Server) -> None:
    with ImmichClient(server.url, "not-a-key") as client, pytest.raises(ImmichRefused) as refused:
        client.me()

    assert refused.value.status == 401


def test_a_file_uploaded_again_is_the_same_asset(client: ImmichClient, tmp_path: Path) -> None:
    file = image(tmp_path, "IMG_0001.PNG")

    first = upload(client, file)
    again = upload(client, file)

    assert not first.duplicate
    assert again == Upload(id=first.id, duplicate=True)


def test_a_favourite_is_set_at_upload(client: ImmichClient, person: Person, tmp_path: Path) -> None:
    favourite = upload(client, image(tmp_path, "IMG_0001.PNG"), favorite=True)

    assert person.asset(favourite.id)["isFavorite"] is True


def test_a_live_photo_is_linked_to_its_hidden_video(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    motion = upload(client, video(tmp_path, "IMG_0001.MOV"), visibility=Visibility.HIDDEN)
    still = upload(client, image(tmp_path, "IMG_0001.PNG"), live_video=motion.id)

    assert person.asset(still.id)["livePhotoVideoId"] == motion.id
    assert person.timeline() == {still.id}


def test_a_stack_has_its_first_asset_on_top(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    names = ("IMG_E0001.PNG", "IMG_0001.PNG", "IMG_0001_ALT.PNG")
    edited, original, alternate = (upload(client, image(tmp_path, name)).id for name in names)

    client.stack([edited, original, alternate])

    stack = person.asset(original)["stack"]
    assert (stack["primaryAssetId"], stack["assetCount"]) == (edited, 3)


def test_stacking_the_same_assets_again_keeps_one_stack(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    edited, original = (upload(client, image(tmp_path, n)).id for n in ("E.PNG", "O.PNG"))

    client.stack([edited, original])
    client.stack([edited, original])

    stack = person.asset(original)["stack"]
    assert (stack["primaryAssetId"], stack["assetCount"]) == (edited, 2)


def test_an_edit_made_later_tops_the_stack_of_its_original(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    original, alternate = (upload(client, image(tmp_path, n)).id for n in ("O.PNG", "A.PNG"))
    client.stack([original, alternate])
    edited = upload(client, image(tmp_path, "E.PNG")).id

    client.stack([edited, original, alternate])

    stack = person.asset(alternate)["stack"]
    assert (stack["primaryAssetId"], stack["assetCount"]) == (edited, 3)


def test_the_locked_folder_has_no_stacks(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    edited, original = (upload(client, image(tmp_path, n)).id for n in ("E.PNG", "O.PNG"))
    client.stack([edited, original])

    client.update([edited, original], AssetChanges(visibility=Visibility.LOCKED))

    person.unlock()
    assert person.asset(original)["stack"] is None


def test_a_locked_live_photo_keeps_its_hidden_video(
    server: Server, client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    motion = upload(client, video(tmp_path, "IMG_0001.MOV"), visibility=Visibility.HIDDEN).id
    still = upload(
        client, image(tmp_path, "IMG_0001.PNG"), visibility=Visibility.HIDDEN, live_video=motion
    ).id

    client.update([still], AssetChanges(visibility=Visibility.LOCKED))
    server.wait_for_jobs()

    assert person.timeline() == set()
    assert person.asset(motion)["visibility"] == "hidden"
    person.unlock()
    seen = person.asset(still)
    assert (seen["visibility"], seen["livePhotoVideoId"]) == ("locked", motion)


@pytest.mark.parametrize("make", [image, video], ids=["photo", "video"])
def test_a_sidecar_sets_the_date_place_and_caption_for_good(
    server: Server, client: ImmichClient, person: Person, tmp_path: Path, make: Media
) -> None:
    taken = datetime.fromisoformat("2025-07-14T22:30:00.123+02:00")
    shown = sidecar(Metadata("Fireworks", taken, Place(48.8584, 2.2945)))
    name = "IMG_0001.MOV" if make is video else "IMG_0001.PNG"
    asset = client.upload(make(tmp_path, name), filename=name, taken_at=TAKEN, sidecar=shown).id
    server.wait_for_jobs()
    refresh = {"assetIds": [asset], "name": "refresh-metadata"}
    server.call("POST", "/assets/jobs", person.token, json=refresh)  # extract it again
    server.wait_for_jobs()

    seen = person.asset(asset)
    exif = seen["exifInfo"]
    assert exif["description"] == "Fireworks"
    assert datetime.fromisoformat(exif["dateTimeOriginal"]) == taken
    assert seen["localDateTime"].startswith("2025-07-14T22:30:00.123")
    assert (exif["latitude"], exif["longitude"]) == pytest.approx((48.8584, 2.2945))


def test_a_hidden_upload_is_never_in_the_timeline(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    hidden = upload(client, image(tmp_path, "IMG_0001.PNG"), visibility=Visibility.HIDDEN)

    assert person.asset(hidden.id)["visibility"] == "hidden"
    assert hidden.id not in person.timeline()


def test_a_locked_asset_is_out_of_reach_of_the_api_key(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    file = image(tmp_path, "IMG_0001.PNG")
    hidden = upload(client, file, visibility=Visibility.HIDDEN)

    client.update([hidden.id], AssetChanges(visibility=Visibility.LOCKED))

    with pytest.raises(ImmichRefused) as refused:
        client.update([hidden.id], AssetChanges(visibility=Visibility.LOCKED))
    assert refused.value.status == 400
    assert upload(client, file) == Upload(id=hidden.id, duplicate=True)
    assert hidden.id not in person.assets()
    assert not person.can_see(hidden.id)
    person.unlock()
    assert person.asset(hidden.id)["visibility"] == "locked"


def test_every_asset_the_key_reaches_is_listed_with_its_size(
    server: Server, person: Person, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("immich_icloud_sync.immich.client.SEARCH_PAGE", 1)  # of one date: ties
    key = person.api_key(REQUIRED_PERMISSIONS | READING_PERMISSIONS | DELETION_PERMISSIONS)
    with ImmichClient(server.url, key) as c:
        motion_file, still_file = video(tmp_path, "IMG_0001.MOV"), image(tmp_path, "IMG_0001.PNG")
        motion = upload(c, motion_file, visibility=Visibility.HIDDEN)
        still = upload(c, still_file, live_video=motion.id)
        archived, locked, trashed = (
            upload(c, image(tmp_path, f"IMG_000{n}.PNG")) for n in (2, 3, 4)
        )
        c.update([archived.id], AssetChanges(visibility=Visibility.ARCHIVE))
        c.update([locked.id], AssetChanges(visibility=Visibility.LOCKED))
        c.trash([trashed.id])
        server.wait_for_jobs()

        assets = {asset.id: asset for asset in c.assets()}

    assert set(assets) == {still.id, motion.id, archived.id, trashed.id}  # locked: out of reach
    assert (assets[still.id].filename, assets[still.id].taken_at) == ("IMG_0001.PNG", TAKEN)
    assert assets[still.id].size == still_file.stat().st_size
    assert assets[motion.id].size == motion_file.stat().st_size
    assert assets[motion.id].visibility is Visibility.HIDDEN
    assert assets[archived.id].visibility is Visibility.ARCHIVE
    assert [asset.id for asset in assets.values() if asset.trashed] == [trashed.id]


def test_the_photos_a_partner_shares_are_the_partners(
    server: Server, person: Person, tmp_path: Path
) -> None:
    partner = server.new_user()
    reading = REQUIRED_PERMISSIONS | READING_PERMISSIONS
    with (
        ImmichClient(server.url, person.api_key(reading)) as mine,
        ImmichClient(server.url, partner.api_key(reading)) as theirs,
    ):
        own = upload(mine, image(tmp_path, "IMG_0001.PNG")).id
        shared = upload(theirs, image(tmp_path, "IMG_0002.PNG")).id
        server.call("POST", "/partners", partner.token, json={"sharedWithId": person.id()})
        shown = {"inTimeline": True}
        server.call("PUT", f"/partners/{partner.id()}", person.token, json=shown)

        assert person.timeline() == {own, shared}
        assert [asset.id for asset in mine.assets()] == [own]
        with pytest.raises(ImmichRefused):
            mine.update([shared], AssetChanges(favorite=True))


ALBUM_SHARING = REQUIRED_PERMISSIONS | TARGET_PERMISSIONS["album"]
SPACE_SHARING = REQUIRED_PERMISSIONS | TARGET_PERMISSIONS["space"]


def test_each_member_publishes_its_own_photos_to_a_shared_album(
    server: Server, person: Person, tmp_path: Path
) -> None:
    partner = server.new_user()
    album = server.call(
        "POST",
        "/albums",
        person.token,
        json={"albumName": "Family", "albumUsers": [{"userId": partner.id(), "role": "editor"}]},
    )["id"]
    ids = []
    for member in (person, partner):
        with ImmichClient(server.url, member.api_key(ALBUM_SHARING)) as client:
            destination = client.find_destination("album", "Family")
            assert destination is not None
            asset = upload(client, image(tmp_path, f"{member.email}.PNG")).id
            client.publish(destination, [asset])
            client.publish(destination, [asset])
            ids.append(asset)

    assert server.call("GET", f"/albums/{album}", person.token)["assetCount"] == len(ids)


def test_each_member_publishes_its_own_photos_to_a_space(
    server: Server, person: Person, tmp_path: Path
) -> None:
    if server.http.get("/shared-spaces").status_code == 404:
        pytest.skip("spaces are a feature of Noodle Gallery")
    partner = server.new_user()
    space = server.call("POST", "/shared-spaces", person.token, json={"name": "Family"})["id"]
    server.call(
        "POST",
        f"/shared-spaces/{space}/members",
        person.token,
        json={"userId": partner.id(), "role": "editor"},
    )
    for member in (person, partner):
        with ImmichClient(server.url, member.api_key(SPACE_SHARING)) as client:
            destination = client.find_destination("space", "Family")
            assert destination == Destination("space", space, "Family")
            asset = upload(client, image(tmp_path, f"{member.email}.PNG")).id
            client.publish(destination, [asset])
            client.publish(destination, [asset])

    assert server.call("GET", f"/shared-spaces/{space}", person.token)["assetCount"] == 2


@pytest.mark.parametrize("kind", ["album", "space"])
def test_a_photo_hidden_after_its_publication_leaves_the_destination(
    server: Server, person: Person, tmp_path: Path, kind: str
) -> None:
    if kind == "space" and server.http.get("/shared-spaces").status_code == 404:
        pytest.skip("spaces are a feature of Noodle Gallery")
    partner = server.new_user()
    member = {"userId": partner.id(), "role": "editor"}
    if kind == "album":
        made = {"albumName": "Family", "albumUsers": [member]}
        where = f"/albums/{server.call('POST', '/albums', person.token, json=made)['id']}"
    else:
        space = server.call("POST", "/shared-spaces", person.token, json={"name": "Family"})["id"]
        server.call("POST", f"/shared-spaces/{space}/members", person.token, json=member)
        where = f"/shared-spaces/{space}"
    sharing = ALBUM_SHARING if kind == "album" else SPACE_SHARING
    with ImmichClient(server.url, person.api_key(sharing)) as client:
        destination = client.find_destination(kind, "Family")  # type: ignore[arg-type]
        assert destination is not None
        asset = upload(client, image(tmp_path, "IMG_0001.PNG")).id
        client.publish(destination, [asset])
        client.update([asset], AssetChanges(favorite=True))
        assert person.asset(asset)["isFavorite"]
        client.update([asset], AssetChanges(visibility=Visibility.LOCKED))

    assert server.call("GET", where, person.token)["assetCount"] == 0
    assert server.call("GET", where, partner.token)["assetCount"] == 0


DELETING = REQUIRED_PERMISSIONS | {"asset.delete"}


def test_an_asset_goes_to_the_trash_and_comes_back(
    server: Server, person: Person, tmp_path: Path
) -> None:
    with ImmichClient(server.url, person.api_key(DELETING)) as client:
        assert client.trash_days() == 30
        asset = upload(client, image(tmp_path, "IMG_0001.PNG")).id
        client.trash([asset])
        trashed = person.asset(asset)["isTrashed"]
        client.restore([asset])

    assert trashed
    assert not person.asset(asset)["isTrashed"]


def test_a_check_with_deletions_asks_for_their_permission(server: Server, person: Person) -> None:
    with (
        ImmichClient(server.url, person.api_key(REQUIRED_PERMISSIONS)) as client,
        pytest.raises(ServerProblems) as error,
    ):
        check_server({"alice": client}, deletions=True)

    assert error.value.problems == ("account alice: its API key lacks asset.delete",)


@pytest.mark.parametrize("kind", ["album", "space"])
def test_a_destination_says_which_asset_it_refuses_and_takes_the_others(
    server: Server, person: Person, tmp_path: Path, kind: str
) -> None:
    if kind == "space" and server.http.get("/shared-spaces").status_code == 404:
        pytest.skip("spaces are a feature of Noodle Gallery")
    if kind == "album":
        server.call("POST", "/albums", person.token, json={"albumName": "Family"})
    else:
        server.call("POST", "/shared-spaces", person.token, json={"name": "Family"})
    sharing = ALBUM_SHARING if kind == "album" else SPACE_SHARING
    with ImmichClient(server.url, person.api_key(sharing)) as client:
        destination = client.find_destination(kind, "Family")  # type: ignore[arg-type]
        assert destination is not None
        kept = upload(client, image(tmp_path, "IMG_0001.PNG")).id
        locked = upload(client, image(tmp_path, "IMG_0002.PNG")).id
        client.update(
            [locked], AssetChanges(visibility=Visibility.LOCKED)
        )  # out of the key's reach

        refused = client.publish(destination, [kept, locked])

    assert set(refused) == {locked}
    where = f"/albums/{destination.id}" if kind == "album" else f"/shared-spaces/{destination.id}"
    assert server.call("GET", where, person.token)["assetCount"] == 1


def test_a_file_sent_again_while_in_the_trash_is_the_trashed_asset(
    server: Server, person: Person, tmp_path: Path
) -> None:
    file = image(tmp_path, "IMG_0001.PNG")
    with ImmichClient(server.url, person.api_key(DELETING)) as client:
        first = upload(client, file).id
        client.trash([first])

        again = upload(client, file)

    assert (again.id, again.duplicate) == (first, True)
    assert person.asset(first)["isTrashed"]


def test_a_live_video_uploaded_after_its_still_can_be_linked(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    still = upload(client, image(tmp_path, "IMG_0001.PNG")).id
    motion = upload(client, video(tmp_path, "IMG_0001.MOV"), visibility=Visibility.HIDDEN).id

    client.link_live_video(still, motion)

    assert person.asset(still)["livePhotoVideoId"] == motion


def test_a_new_stack_takes_the_old_one_in_with_its_first_asset_on_top(
    client: ImmichClient, person: Person, tmp_path: Path
) -> None:
    """How an edit redone, then undone, in Photos is shown: the old edits stay in the stack."""
    original = upload(client, image(tmp_path, "IMG_0001.PNG")).id
    old_edit = upload(client, image(tmp_path, "IMG_E0001.PNG")).id
    client.stack([old_edit, original])
    new_edit = upload(client, image(tmp_path, "IMG_E0001_2.PNG")).id

    client.stack([new_edit, original, old_edit])
    redone = person.asset(original)["stack"]
    client.stack([original, new_edit, old_edit])
    undone = person.asset(original)["stack"]

    assert (redone["primaryAssetId"], redone["assetCount"]) == (new_edit, 3)
    assert (undone["primaryAssetId"], undone["assetCount"]) == (original, 3)
