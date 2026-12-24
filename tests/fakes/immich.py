"""Canned Immich answers for unit tests. Real behaviour is checked in `tests/integration`."""

import json
from collections.abc import Callable, Mapping
from email.parser import BytesParser
from email.policy import HTTP
from typing import Any

import httpx

from immich_icloud_sync.immich.client import ImmichClient

type Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]

URL = "http://immich.test:2283"
VERSION = {"major": 3, "minor": 4, "patch": 2, "prerelease": None, "featureLevel": 2}
PERMISSIONS = ["user.read", "asset.upload", "asset.update", "stack.create"]


class ImmichStub:
    """Answers `(method, path)` with a fixed response, and records every request."""

    def __init__(self, routes: Mapping[tuple[str, str], Answer] | None = None) -> None:
        self.routes: dict[tuple[str, str], Answer] = dict(routes or {})
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._answer)
        self.stop_at: int | None = None  # the request at which the connection breaks, from 0

    def client(self, api_key: str = "key-alice") -> ImmichClient:
        return ImmichClient(URL, api_key, transport=self.transport)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        request.read()
        if len(self.requests) == self.stop_at:
            self.stop_at = None
            raise httpx.ConnectError("the pass was stopped here", request=request)
        self.requests.append(request)
        answer = self.routes.get((request.method, request.url.path))
        if answer is None:
            return httpx.Response(404, json={"message": f"no route for {request.url.path}"})
        return answer(request) if callable(answer) else answer


def users(**by_key: dict[str, Any]) -> Answer:
    """`GET /users/me` for several API keys: `users(**{"key-alice": {...}})`."""

    def answer(request: httpx.Request) -> httpx.Response:
        user = by_key.get(request.headers["x-api-key"])
        if user is None:
            return httpx.Response(401, json={"message": "Invalid API key"})
        return httpx.Response(200, json=user)

    return answer


def server(accounts: Mapping[str, str], permissions: list[str] = PERMISSIONS) -> ImmichStub:
    """A server where each API key belongs to its own user: `{api key: account name}`."""
    return ImmichStub(_ready(accounts, permissions))


def assets_server(
    accounts: Mapping[str, str], permissions: list[str] = PERMISSIONS
) -> "AssetsStub":
    """A ready server that also takes uploads, updates and stacks: `{api key: account name}`."""
    stub = AssetsStub()
    stub.routes.update(_ready(accounts, permissions))
    return stub


def _ready(accounts: Mapping[str, str], permissions: list[str]) -> dict[tuple[str, str], Answer]:
    """What the start-up checks ask for."""
    return {
        ("GET", "/api/server/version"): httpx.Response(200, json=VERSION),
        ("GET", "/api/users/me"): users(
            **{
                key: {"id": f"id-{name}", "email": f"{name}@example.com", "name": name.title()}
                for key, name in accounts.items()
            }
        ),
        ("GET", "/api/api-keys/me"): httpx.Response(200, json={"permissions": permissions}),
    }


def body(request: httpx.Request) -> Any:
    return json.loads(request.content)


def form(request: httpx.Request) -> dict[str, str]:
    """The fields of a multipart upload; the file is given as its name and content."""
    message = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    )
    fields = {}
    for part in message.iter_parts():
        name = str(part.get_param("name", header="content-disposition"))
        data = part.get_payload(decode=True)
        assert isinstance(data, bytes)
        fields[name] = data.decode()
        if name == "assetData":
            fields["file"] = str(part.get_filename())
    return fields


class AssetsStub(ImmichStub):
    """Uploads, updates and stacks, answered as Immich would for the cases unit tests need.

    An upload becomes the asset `asset-<file name>`, the same one when the file comes again. A
    locked asset is out of reach: an update that names it is refused, as the API key is. A
    search lists what `held` gives the API key, in one page.
    """

    def __init__(self) -> None:
        super().__init__(
            {
                ("POST", "/api/assets"): self._upload,
                ("PATCH", "/api/assets"): self._update,
                ("POST", "/api/stacks"): self._stack,
                ("POST", "/api/shared-spaces/space-1/assets"): self._publish,
                ("PUT", "/api/albums/album-1/assets"): self._publish,
                ("DELETE", "/api/assets"): self._trash,
                ("POST", "/api/trash/restore/assets"): self._restore,
                ("POST", "/api/search/metadata"): self._search,
            }
        )
        self.held: dict[str, list[dict[str, Any]]] = {}  # by API key, the assets a search lists
        self.trashed: set[str] = set()
        self.unpublishable: set[str] = set()  # assets a space or an album refuses
        self.published: list[tuple[str, str, list[str]]] = []  # destination, key, assets
        self.uploads: list[dict[str, str]] = []
        self.updates: list[dict[str, Any]] = []
        self.stacks: list[list[str]] = []
        self.locked: set[str] = set()
        self.refused: set[str] = set()  # file names whose upload is refused

    def _upload(self, request: httpx.Request) -> httpx.Response:
        fields = form(request)
        if fields["file"] in self.refused:
            return httpx.Response(400, json={"message": "Unsupported file type"})
        asset = f"asset-{fields['file']}"
        duplicate = any(f"asset-{upload['file']}" == asset for upload in self.uploads)
        self.uploads.append(fields)
        return httpx.Response(
            201, json={"id": asset, "status": "duplicate" if duplicate else "created"}
        )

    def _update(self, request: httpx.Request) -> httpx.Response:
        changes = body(request)
        if self.locked & set(changes["ids"]):
            return httpx.Response(400, json={"message": "Not found or no asset.update access"})
        self.updates.append(changes)
        if changes.get("visibility") == "locked":
            self.locked |= set(changes["ids"])
        return httpx.Response(204)

    def _trash(self, request: httpx.Request) -> httpx.Response:
        sent = body(request)
        assert sent["force"] is False  # never further than the trash
        self.trashed |= set(sent["ids"])
        return httpx.Response(204)

    def _restore(self, request: httpx.Request) -> httpx.Response:
        self.trashed -= set(body(request)["ids"])
        return httpx.Response(200, json={"count": 0})

    def _publish(self, request: httpx.Request) -> httpx.Response:
        """A space refuses a whole batch for one asset; an album answers asset by asset."""
        sent = body(request)
        destination = request.url.path.split("/")[3]
        assets = sent.get("assetIds") or sent["ids"]
        refused = [asset for asset in assets if asset in self.unpublishable]
        if destination.startswith("space") and refused:
            return httpx.Response(400, json={"message": "Not found or no asset.share access"})
        taken = [asset for asset in assets if asset not in refused]
        self.published.append((destination, request.headers["x-api-key"], taken))
        answers = [{"id": a, "success": a not in refused, "error": "not_found"} for a in assets]
        return httpx.Response(200, json=answers)

    def _search(self, request: httpx.Request) -> httpx.Response:
        sent = body(request)
        held = self.held.get(request.headers["x-api-key"], [])
        items = [i for i in held if i["visibility"] == sent["filter"]["visibility"]["eq"]]
        return httpx.Response(200, json={"assets": {"items": items, "nextCursor": None}})

    def _stack(self, request: httpx.Request) -> httpx.Response:
        self.stacks.append(body(request)["assetIds"])
        return httpx.Response(201, json={"id": f"stack-{len(self.stacks)}"})
