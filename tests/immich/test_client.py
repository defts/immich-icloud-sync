from datetime import datetime
from email import message_from_bytes
from email.message import Message
from pathlib import Path

import httpx
import pytest

from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused, ImmichUnreachable
from immich_icloud_sync.immich.models import AssetChanges, Destination, Upload, User, Visibility
from tests.fakes.immich import URL, VERSION, ImmichStub, body

TAKEN = datetime.fromisoformat("2026-11-28T18:02:00+01:00")


def form(request: httpx.Request) -> dict[str, Message]:
    """The parts of a multipart body, by field name."""
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    message = message_from_bytes(head + request.content)
    return {
        str(part.get_param("name", header="content-disposition")): part
        for part in message.get_payload()
        if isinstance(part, Message)
    }


def fields(request: httpx.Request) -> dict[str, str]:
    """The text fields of a multipart body."""
    return {
        name: str(part.get_payload()) for name, part in form(request).items() if name != "assetData"
    }


def test_requests_go_under_api_with_the_key_in_a_header() -> None:
    stub = ImmichStub({("GET", "/api/server/version"): httpx.Response(200, json=VERSION)})

    with stub.client("secret-key") as client:
        client.version()

    [request] = stub.requests
    assert str(request.url) == f"{URL}/api/server/version"
    assert request.headers["x-api-key"] == "secret-key"


def test_the_server_version_is_read() -> None:
    stub = ImmichStub({("GET", "/api/server/version"): httpx.Response(200, json=VERSION)})

    version = stub.client().version()

    assert (version.major, version.minor, version.patch) == (3, 4, 2)
    assert str(version) == "3.4.2"


def test_the_user_of_the_key_is_read() -> None:
    me = {"id": "id-1", "email": "alice@example.com", "name": "Alice", "isAdmin": False}
    stub = ImmichStub({("GET", "/api/users/me"): httpx.Response(200, json=me)})

    assert stub.client().me() == User(id="id-1", email="alice@example.com", name="Alice")


def test_the_permissions_of_the_key_are_read() -> None:
    key = {"id": "k", "name": "sync", "permissions": ["asset.upload", "user.read"]}
    stub = ImmichStub({("GET", "/api/api-keys/me"): httpx.Response(200, json=key)})

    assert stub.client().permissions() == {"asset.upload", "user.read"}


def test_a_file_is_uploaded_with_its_date_and_visibility(tmp_path: Path) -> None:
    file = tmp_path / "upload.tmp"
    file.write_bytes(b"photo bytes")
    stub = ImmichStub(
        {("POST", "/api/assets"): httpx.Response(201, json={"id": "a1", "status": "created"})}
    )

    upload = stub.client().upload(
        file, filename="IMG_0001.HEIC", taken_at=TAKEN, visibility=Visibility.HIDDEN
    )

    assert upload == Upload(id="a1", duplicate=False)
    [request] = stub.requests
    assert fields(request) == {
        "fileCreatedAt": "2026-11-28T18:02:00+01:00",
        "fileModifiedAt": "2026-11-28T18:02:00+01:00",
        "visibility": "hidden",
        "isFavorite": "false",
    }
    data = form(request)["assetData"]
    assert data.get_filename() == "IMG_0001.HEIC"
    assert data.get_payload(decode=True) == b"photo bytes"


def test_a_favourite_live_photo_is_uploaded_with_its_video(tmp_path: Path) -> None:
    file = tmp_path / "upload.tmp"
    file.write_bytes(b"photo bytes")
    stub = ImmichStub(
        {("POST", "/api/assets"): httpx.Response(200, json={"id": "a1", "status": "duplicate"})}
    )

    upload = stub.client().upload(
        file, filename="IMG_0001.HEIC", taken_at=TAKEN, favorite=True, live_video="v1"
    )

    assert upload == Upload(id="a1", duplicate=True)
    sent = fields(stub.requests[0])
    assert (sent["visibility"], sent["isFavorite"], sent["livePhotoVideoId"]) == (
        "timeline",
        "true",
        "v1",
    )


def test_assets_are_updated_with_the_given_changes_only() -> None:
    stub = ImmichStub({("PUT", "/api/assets"): httpx.Response(204)})

    stub.client().update(["a1", "a2"], AssetChanges(favorite=False))
    stub.client().update(["a3"], AssetChanges(visibility=Visibility.LOCKED))

    assert [body(request) for request in stub.requests] == [
        {"ids": ["a1", "a2"], "isFavorite": False},
        {"ids": ["a3"], "visibility": "locked"},
    ]


def test_a_stack_is_made_with_its_cover_first() -> None:
    answer = {"id": "s1", "primaryAssetId": "a2", "assets": []}
    stub = ImmichStub({("POST", "/api/stacks"): httpx.Response(201, json=answer)})

    assert stub.client().stack(["a2", "a1"]) == "s1"
    assert body(stub.requests[0]) == {"assetIds": ["a2", "a1"]}


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(401, json={"message": "Invalid API key"}), "Invalid API key"),
        (httpx.Response(400, json={"message": ["one", "two"]}), "one; two"),
        (httpx.Response(500, text="Internal error"), "Internal error"),
        (httpx.Response(500), "no explanation"),
    ],
)
def test_a_refusal_says_what_immich_answered(answer: httpx.Response, message: str) -> None:
    stub = ImmichStub({("GET", "/api/users/me"): answer})

    with pytest.raises(ImmichRefused) as refused:
        stub.client().me()

    assert refused.value.status == answer.status_code
    assert refused.value.message == message
    assert str(refused.value) == f"Immich answered {answer.status_code} to GET /users/me: {message}"


def test_a_long_refusal_is_cut_short() -> None:
    stub = ImmichStub({("GET", "/api/users/me"): httpx.Response(500, text="x" * 1000)})

    with pytest.raises(ImmichRefused) as refused:
        stub.client().me()

    assert len(refused.value.message) == 300


def test_an_unreachable_server_is_reported() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 111] Connection refused", request=request)

    client = ImmichClient(URL, "key", transport=httpx.MockTransport(refuse))

    with pytest.raises(ImmichUnreachable) as unreachable:
        client.version()

    assert str(unreachable.value) == f"cannot reach Immich at {URL}: [Errno 111] Connection refused"


def test_a_timeout_is_reported_even_without_a_message() -> None:
    def hang(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    client = ImmichClient(URL, "key", transport=httpx.MockTransport(hang))

    with pytest.raises(ImmichUnreachable, match="ReadTimeout"):
        client.version()


SPACES = [{"id": "s1", "name": "Family"}, {"id": "s2", "name": "Work"}]


def test_a_space_is_found_by_its_name() -> None:
    stub = ImmichStub({("GET", "/api/shared-spaces"): httpx.Response(200, json=SPACES)})

    assert stub.client().find_destination("space", "Family") == Destination("space", "s1", "Family")
    assert stub.client().find_destination("space", "Holidays") is None


def test_an_album_is_found_among_owned_and_shared_ones() -> None:
    def albums(request: httpx.Request) -> httpx.Response:
        shared = request.url.params["shared"] == "true"
        found = (
            [{"id": "a2", "albumName": "Family"}] if shared else [{"id": "a1", "albumName": "Me"}]
        )
        return httpx.Response(200, json=found)

    stub = ImmichStub({("GET", "/api/albums"): albums})

    assert stub.client().find_destination("album", "Family") == Destination("album", "a2", "Family")


def test_two_destinations_of_one_name_are_none() -> None:
    twice = [{"id": "s1", "name": "Family"}, {"id": "s3", "name": "Family"}]
    stub = ImmichStub({("GET", "/api/shared-spaces"): httpx.Response(200, json=twice)})

    assert stub.client().find_destination("space", "Family") is None


def test_an_album_owned_and_shared_is_one_album() -> None:
    family = [{"id": "a1", "albumName": "Family"}]
    stub = ImmichStub({("GET", "/api/albums"): httpx.Response(200, json=family)})

    assert stub.client().find_destination("album", "Family") == Destination("album", "a1", "Family")


def test_assets_are_published_to_a_space_in_batches() -> None:
    stub = ImmichStub({("POST", "/api/shared-spaces/s1/assets"): httpx.Response(204)})
    assets = [f"a{n}" for n in range(501)]

    stub.client().publish(Destination("space", "s1", "Family"), assets)

    assert [len(body(request)["assetIds"]) for request in stub.requests] == [500, 1]


def test_assets_are_published_to_an_album() -> None:
    stub = ImmichStub({("PUT", "/api/albums/a1/assets"): httpx.Response(200, json=[])})

    stub.client().publish(Destination("album", "a1", "Family"), ["x", "y"])

    [request] = stub.requests
    assert body(request) == {"ids": ["x", "y"]}


def test_a_sidecar_goes_with_its_file(tmp_path: Path) -> None:
    file = tmp_path / "upload.part"
    file.write_bytes(b"photo")
    stub = ImmichStub(
        {("POST", "/api/assets"): httpx.Response(201, json={"id": "a1", "status": "created"})}
    )

    stub.client().upload(file, filename="IMG_0001.HEIC", taken_at=TAKEN, sidecar=b"<xmp/>")

    parts = form(stub.requests[0])
    assert parts["sidecarData"].get_filename() == "sidecar.xmp"
    assert parts["sidecarData"].get_payload() == "<xmp/>"
    assert "filename" not in fields(stub.requests[0])


def test_the_trash_says_how_long_it_keeps_assets() -> None:
    stub = ImmichStub(
        {
            ("GET", "/api/server/features"): httpx.Response(200, json={"trash": True}),
            ("GET", "/api/server/config"): httpx.Response(200, json={"trashDays": 30}),
        }
    )

    assert stub.client().trash_days() == 30


def test_a_trash_turned_off_keeps_nothing() -> None:
    stub = ImmichStub({("GET", "/api/server/features"): httpx.Response(200, json={"trash": False})})

    assert stub.client().trash_days() is None


def test_assets_go_to_the_trash_and_come_back_in_batches() -> None:
    stub = ImmichStub(
        {
            ("DELETE", "/api/assets"): httpx.Response(204),
            ("POST", "/api/trash/restore/assets"): httpx.Response(200, json={"count": 1}),
        }
    )
    assets = [f"a{n}" for n in range(501)]

    stub.client().trash(assets)
    stub.client().restore(["a1"])

    sent = [(request.method, body(request)) for request in stub.requests]
    assert [
        (method, len(sent_body["ids"]), sent_body.get("force")) for method, sent_body in sent
    ] == [
        ("DELETE", 500, False),
        ("DELETE", 1, False),
        ("POST", 1, None),
    ]


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_proxy_without_its_server_is_immich_out_of_reach(status: int) -> None:
    stub = ImmichStub({("GET", "/api/users/me"): httpx.Response(status, text="Bad gateway")})

    with pytest.raises(ImmichUnreachable, match=f"cannot reach Immich at .*: HTTP {status}"):
        stub.client().me()


def test_an_album_says_which_assets_it_refused() -> None:
    answers = [
        {"id": "x", "success": True},
        {"id": "y", "success": False, "error": "duplicate"},
        {"id": "z", "success": False, "error": "not_found"},
    ]
    stub = ImmichStub({("PUT", "/api/albums/a1/assets"): httpx.Response(200, json=answers)})

    refused = stub.client().publish(Destination("album", "a1", "Family"), ["x", "y", "z"])

    assert refused == {"z": "not_found"}


def test_a_space_refusing_a_batch_is_asked_asset_by_asset() -> None:
    def add(request: httpx.Request) -> httpx.Response:
        if "bad" in body(request)["assetIds"]:
            return httpx.Response(400, json={"message": "no access"})
        return httpx.Response(204)

    stub = ImmichStub({("POST", "/api/shared-spaces/s1/assets"): add})

    refused = stub.client().publish(Destination("space", "s1", "Family"), ["ok", "bad"])

    assert refused == {"bad": "no access"}
    assert [body(r)["assetIds"] for r in stub.requests] == [["ok", "bad"], ["ok"], ["bad"]]


def test_a_space_refusing_a_lone_asset_says_why() -> None:
    refusal = httpx.Response(403, json={"message": "not a member"})
    stub = ImmichStub({("POST", "/api/shared-spaces/s1/assets"): refusal})

    with pytest.raises(ImmichRefused, match="not a member"):
        stub.client().publish(Destination("space", "s1", "Family"), ["a"])


def test_a_space_refusing_one_by_one_for_another_reason_raises() -> None:
    answers = iter(
        [
            httpx.Response(400, json={"message": "no access"}),
            httpx.Response(403, json={"message": "gone"}),
        ]
    )
    stub = ImmichStub({("POST", "/api/shared-spaces/s1/assets"): lambda _: next(answers)})

    with pytest.raises(ImmichRefused, match="gone"):
        stub.client().publish(Destination("space", "s1", "Family"), ["a", "b"])


def test_every_asset_a_key_reaches_is_listed_page_by_page() -> None:
    def search(request: httpx.Request) -> httpx.Response:
        sent = body(request)
        assert (sent["withExif"], sent["withDeleted"]) == (True, True)
        if sent["visibility"] == "timeline":
            item = {
                "id": f"t{sent['page']}",
                "originalFileName": "IMG_0001.HEIC",
                "fileCreatedAt": "2026-11-28T17:02:00.000Z",
                "exifInfo": {"fileSizeInByte": 1000},
                "isTrashed": sent["page"] == 2,
            }
            following = "2" if sent["page"] == 1 else None
            return httpx.Response(200, json={"assets": {"items": [item], "nextPage": following}})
        if sent["visibility"] == "hidden":
            unsized = {
                "id": "h1",
                "originalFileName": "IMG_0001.MOV",
                "fileCreatedAt": "2026-11-28T17:02:01.000Z",
                "exifInfo": None,
            }
            return httpx.Response(200, json={"assets": {"items": [unsized], "nextPage": None}})
        return httpx.Response(200, json={"assets": {"items": [], "nextPage": None}})

    stub = ImmichStub({("POST", "/api/search/metadata"): search})

    assets = list(stub.client().assets())

    assert [(a.id, a.filename, a.size, a.visibility, a.trashed) for a in assets] == [
        ("t1", "IMG_0001.HEIC", 1000, Visibility.TIMELINE, False),
        ("t2", "IMG_0001.HEIC", 1000, Visibility.TIMELINE, True),
        ("h1", "IMG_0001.MOV", None, Visibility.HIDDEN, False),
    ]
    assert assets[0].taken_at == datetime.fromisoformat("2026-11-28T17:02:00+00:00")
