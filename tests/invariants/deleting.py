"""A server with its trash on, and a command line with deletions on: for the deletion invariants."""

import json
from typing import Any

import httpx

from immich_icloud_sync.icloud.model import Library, Photo
from tests.fakes.command import CONFIG
from tests.fakes.icloud import ALICE, FakeICloud, photo
from tests.fakes.immich import AssetsStub, assets_server

KEYS = {"secret-alice": "alice", "secret-bob": "bob"}
BOB = Library("personal", "bob")
SHARED = Library("shared", "SharedSync-0000")  # deletions there wait for no move to show up
TRASH = CONFIG + '\n[deletions]\nmode = "trash"\npersonal_delay = "1s"\nbrake = 2\n'


def trash_server(days: int = 30, *, enabled: bool = True) -> AssetsStub:
    immich = assets_server(KEYS)
    immich.routes["GET", "/api/api-keys/me"] = httpx.Response(200, json={"permissions": ["all"]})
    immich.routes["GET", "/api/server/features"] = httpx.Response(200, json={"trash": enabled})
    immich.routes["GET", "/api/server/config"] = httpx.Response(200, json={"trashDays": days})
    return immich


def deletions(immich: AssetsStub) -> list[dict[str, Any]]:
    """The bodies of every deletion sent."""
    return [
        json.loads(request.content)
        for request in immich.requests
        if request.method == "DELETE" or "/trash/" in request.url.path
    ]


def shared(number: int) -> Photo:
    return photo(number, library=SHARED, contributor="_alice")


def members(*photos: Photo) -> dict[str, FakeICloud]:
    """Alice and Bob, both members of the Shared Library that holds `photos`."""
    return {
        "alice": FakeICloud({ALICE: [], SHARED: list(photos)}, contributor="_alice"),
        "bob": FakeICloud({BOB: []}, contributor="_bob"),
    }
