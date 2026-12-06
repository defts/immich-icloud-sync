"""Design §8.6: a photo removed from the destination in Immich is not published again.

Each Shared Library photo is published once, and the state remembers it: a later pass, a full one
included, never adds it again, whatever became of it in the space or album.
"""

from pathlib import Path

import httpx

from tests.fakes.command import CONFIG, run_command
from tests.invariants.deleting import members, shared, trash_server

ALBUM = CONFIG + '\n[shared_library]\ntarget = "album:Family"\n'


def test_a_shared_photo_is_published_once_whatever_the_passes(tmp_path: Path) -> None:
    immich = trash_server()
    family = httpx.Response(200, json=[{"id": "album-1", "albumName": "Family"}])
    immich.routes["GET", "/api/albums"] = family
    icloud = members(shared(1))

    for args in (["run"], ["run"], ["run", "--full"]):
        run_command(tmp_path, args, config=ALBUM, icloud=icloud, transport=immich.transport)

    assert immich.published == [("album-1", "secret-alice", ["asset-IMG_0001.HEIC"])]
