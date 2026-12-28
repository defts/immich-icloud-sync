"""`run` from the fake iCloud into a real server, then again."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from immich_icloud_sync.icloud.model import Library, Photo, PhotoKey, Place, Resource, Role
from immich_icloud_sync.immich.preflight import REQUIRED_PERMISSIONS, TARGET_PERMISSIONS
from tests.fakes.command import Result, run_command
from tests.fakes.fingerprint import fingerprint_of
from tests.fakes.icloud import ALICE, FakeICloud
from tests.integration.media import image, video
from tests.integration.server import Person, Server

pytestmark = pytest.mark.integration

CONFIG = """\
data_dir = "data"

[immich]
url = "{url}"

[[account]]
name = "alice"
apple_id = "alice@example.com"
immich_api_key_env = "KEY_ALICE"
"""
NAMES = {
    Role.ORIGINAL: "IMG_{n}.PNG",
    Role.LIVE_VIDEO: "IMG_{n}.MOV",
    Role.EDITED: "IMG_E{n}.PNG",
    Role.ALTERNATE: "IMG_{n}_ALT.PNG",
}


@dataclass(frozen=True)
class Made:
    """A photo to make, number `n`, with real media files."""

    n: int
    roles: tuple[Role, ...] = (Role.ORIGINAL,)
    taken: str = "2026-11-28T18:02:00+01:00"
    favorite: bool = False
    hidden: bool = False
    caption: str | None = None
    place: Place | None = None
    contributor: str | None = None
    library: Library = ALICE


class MediaICloud(FakeICloud):
    """Serves real media files, the same bytes each time a file is asked for."""

    def __init__(
        self, directory: Path, *made: Made, contributor: str = "_alice", extra: Library = ALICE
    ) -> None:
        directory.mkdir(exist_ok=True)
        self._files: dict[tuple[PhotoKey, Role], bytes] = {}
        libraries: dict[Library, list[Photo]] = {extra: [], ALICE: []}
        for spec in made:
            libraries.setdefault(spec.library, []).append(self._photo(directory, spec))
        super().__init__(libraries, contributor=contributor)

    def download(self, photo: Photo, role: Role, into: Path) -> None:
        self.downloads.append((photo.key, role))
        into.write_bytes(self._files[photo.key, role])

    def _photo(self, directory: Path, spec: Made) -> Photo:
        n = f"{spec.n:04d}"
        key = PhotoKey(spec.library, f"R{n}")
        resources = []
        for role in spec.roles:
            name = NAMES[role].format(n=n)
            data = (video if role is Role.LIVE_VIDEO else image)(directory, name).read_bytes()
            self._files[key, role] = data
            resources.append(Resource(role, name, len(data), fingerprint_of(data)))
        return Photo(
            key=key,
            taken_at=datetime.fromisoformat(spec.taken),
            resources=tuple(resources),
            favorite=spec.favorite,
            hidden=spec.hidden,
            caption=spec.caption,
            place=spec.place,
            contributors=(spec.contributor,) if spec.contributor else (),
        )


def sync(
    tmp_path: Path,
    server: Server,
    person: Person,
    icloud: FakeICloud,
    transport: httpx.BaseTransport | None = None,
) -> Result:
    return run_command(
        tmp_path,
        ["run"],
        icloud={"alice": icloud},
        config=CONFIG.format(url=server.url),
        environ={"KEY_ALICE": person.api_key(REQUIRED_PERMISSIONS)},
        transport=transport,
    )


def test_a_library_is_imported_and_the_next_run_does_nothing(
    server: Server, person: Person, tmp_path: Path
) -> None:
    icloud = MediaICloud(
        tmp_path / "icloud",
        Made(
            1,
            roles=(Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED),
            caption="Fireworks",
            place=Place(48.8584, 2.2945),
            taken="2025-07-14T22:30:00+02:00",
        ),
        Made(2, favorite=True),
        Made(3, roles=(Role.ORIGINAL, Role.EDITED), hidden=True),
    )

    first = sync(tmp_path, server, person, icloud)
    server.wait_for_jobs()

    assert (first.code, first.err) == (0, "")
    assert "alice, personal library: 3 imported" in first.out.splitlines()
    timeline = {
        person.asset(asset)["originalFileName"]: person.asset(asset) for asset in person.timeline()
    }
    assert set(timeline) == {"IMG_E0001.PNG", "IMG_0001.PNG", "IMG_0002.PNG"}
    edited = timeline["IMG_E0001.PNG"]
    assert (edited["stack"]["primaryAssetId"], edited["stack"]["assetCount"]) == (edited["id"], 2)
    assert timeline["IMG_0001.PNG"]["livePhotoVideoId"] is not None
    assert edited["exifInfo"]["description"] == "Fireworks"
    assert (edited["exifInfo"]["latitude"], edited["exifInfo"]["longitude"]) == (48.8584, 2.2945)
    assert edited["localDateTime"].startswith("2025-07-14T22:30:00")
    assert timeline["IMG_0002.PNG"]["isFavorite"] is True
    hidden_ones = person.assets() - person.timeline()
    assert {person.asset(asset)["originalFileName"] for asset in hidden_ones} == {"IMG_0001.MOV"}
    count = len(person.assets())

    second = sync(tmp_path, server, person, icloud)

    assert (second.code, second.err) == (0, "")
    assert "alice, personal library: nothing to do" in second.out.splitlines()
    assert len(person.assets()) == count
    person.unlock()
    locked = person.search(visibility={"eq": "locked"})
    assert {person.asset(a)["originalFileName"] for a in locked} == {
        "IMG_0003.PNG",
        "IMG_E0003.PNG",
    }


class Stopping(httpx.BaseTransport):
    """The network, until the upload numbered `at` (from 0): then the connection breaks."""

    def __init__(self, at: int) -> None:
        self._network = httpx.HTTPTransport()
        self._at = at
        self._uploads = 0

    def close(self) -> None:
        self._network.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/assets":
            self._uploads += 1
            if self._uploads - 1 == self._at:
                raise httpx.ConnectError("the pass was stopped", request=request)
        return self._network.handle_request(request)


@pytest.mark.parametrize("at", [1, 3])
def test_a_run_stopped_in_the_middle_is_finished_by_the_next_without_duplicates(
    server: Server, person: Person, tmp_path: Path, at: int
) -> None:
    icloud = MediaICloud(
        tmp_path / "icloud",
        Made(1, roles=(Role.ORIGINAL, Role.LIVE_VIDEO, Role.EDITED)),
        Made(2, roles=(Role.ORIGINAL, Role.EDITED), hidden=True),
    )

    stopped = sync(tmp_path, server, person, icloud, transport=Stopping(at))
    finished = sync(tmp_path, server, person, icloud)
    server.wait_for_jobs()

    assert stopped.code == 1
    assert (finished.code, finished.err) == (0, "")
    assert len(person.assets()) == 3  # photo 1: its stack of two and its hidden video
    person.unlock()
    assert len(person.search(visibility={"eq": "locked"})) == 2


SHARED = Library("shared", "SharedSync-0000")
BOB = Library("personal", "bob")
TWO = (
    CONFIG
    + """
[[account]]
name = "bob"
apple_id = "bob@example.com"
immich_api_key_env = "KEY_BOB"

[shared_library]
target = "{target}"
"""
)


@pytest.mark.parametrize("kind", ["album", "space"])
def test_shared_photos_go_to_their_contributor_and_to_the_destination_once(
    server: Server, person: Person, tmp_path: Path, kind: str
) -> None:
    if kind == "space" and server.http.get("/shared-spaces").status_code == 404:
        pytest.skip("spaces are a feature of Noodle Gallery")
    partner = server.new_user()
    if kind == "album":
        member = {"userId": partner.id(), "role": "editor"}
        found = server.call(
            "POST", "/albums", person.token, json={"albumName": "Family", "albumUsers": [member]}
        )
        count = f"/albums/{found['id']}"
    else:
        space = server.call("POST", "/shared-spaces", person.token, json={"name": "Family"})["id"]
        member = {"userId": partner.id(), "role": "editor"}
        server.call("POST", f"/shared-spaces/{space}/members", person.token, json=member)
        count = f"/shared-spaces/{space}"
    photos = (
        Made(1, library=SHARED, contributor="_alice"),
        Made(2, library=SHARED, contributor="_bob", roles=(Role.ORIGINAL, Role.EDITED)),
        Made(3, library=SHARED, contributor="_bob", hidden=True),
    )
    alice = MediaICloud(tmp_path / "alice", *photos, contributor="_alice")
    bob = MediaICloud(tmp_path / "bob", contributor="_bob", extra=BOB)
    sharing = REQUIRED_PERMISSIONS | TARGET_PERMISSIONS[kind]
    environ = {"KEY_ALICE": person.api_key(sharing), "KEY_BOB": partner.api_key(sharing)}

    def run() -> Result:
        return run_command(
            tmp_path,
            ["run"],
            icloud={"alice": alice, "bob": bob},
            config=TWO.format(url=server.url, target=f"{kind}:Family"),
            environ=environ,
        )

    first, second = run(), run()

    assert (first.code, first.err) == (0, "")
    assert "alice, shared library: 3 imported, 2 published" in first.out.splitlines()
    assert (second.code, second.err) == (0, "")
    names = {
        member: {person_.asset(a)["originalFileName"] for a in person_.timeline()}
        for member, person_ in (("alice", person), ("bob", partner))
    }
    assert names == {"alice": {"IMG_0001.PNG"}, "bob": {"IMG_0002.PNG", "IMG_E0002.PNG"}}
    # Photos 1 and 2 are published, by the top of their stack; a space counts every asset of a
    # stack, photo 2's edit and original.
    assert server.call("GET", count, person.token)["assetCount"] == {"album": 2, "space": 3}[kind]
