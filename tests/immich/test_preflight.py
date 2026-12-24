import httpx
import pytest

from immich_icloud_sync.config.model import Target
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.models import Destination
from immich_icloud_sync.immich.preflight import ServerProblems, check_server
from tests.fakes.immich import URL, VERSION, ImmichStub, server

KEYS = {"key-alice": "alice", "key-bob": "bob"}


def problems(
    stub_keys: dict[str, str], accounts: dict[str, str], **options: list[str]
) -> list[str]:
    stub = server(stub_keys, **options)
    with pytest.raises(ServerProblems) as error:
        check_server({name: stub.client(key) for name, key in accounts.items()})
    return list(error.value.problems)


def test_a_supported_server_with_valid_keys_is_ready() -> None:
    stub = server(KEYS)

    check = check_server({"alice": stub.client("key-alice"), "bob": stub.client("key-bob")})

    assert str(check.version) == "3.4.2"
    assert check.users["bob"].email == "bob@example.com"


@pytest.mark.parametrize("version", [(2, 9, 0), (3, 3, 9), (5, 0, 0)])
def test_an_unsupported_version_is_refused(version: tuple[int, int, int]) -> None:
    stub = server(KEYS)
    major, minor, patch = version
    answer = VERSION | {"major": major, "minor": minor, "patch": patch}
    stub.routes["GET", "/api/server/version"] = httpx.Response(200, json=answer)

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")})

    assert error.value.problems == (
        f"Immich {major}.{minor}.{patch} is not supported: "
        "immich-icloud-sync works with Immich 3.4 to 4.x",
    )


@pytest.mark.parametrize("version", [(3, 4, 0), (3, 9, 2), (4, 0, 0), (4, 7, 1)])
def test_versions_from_3_4_to_4x_are_accepted(version: tuple[int, int, int]) -> None:
    stub = server(KEYS)
    major, minor, patch = version
    answer = VERSION | {"major": major, "minor": minor, "patch": patch}
    stub.routes["GET", "/api/server/version"] = httpx.Response(200, json=answer)

    check = check_server({"alice": stub.client("key-alice")})

    assert str(check.version) == f"{major}.{minor}.{patch}"


def test_a_key_missing_permissions_is_reported() -> None:
    assert problems(KEYS, {"alice": "key-alice"}, permissions=["user.read", "asset.read"]) == [
        "account alice: its API key lacks asset.update, asset.upload, stack.create"
    ]


def test_a_key_with_every_permission_is_enough() -> None:
    stub = server(KEYS, permissions=["all"])

    check_server({"alice": stub.client("key-alice")})


def test_a_refused_key_is_reported_for_its_account() -> None:
    assert problems(KEYS, {"alice": "key-alice", "bob": "key-wrong"}) == [
        "account bob: Immich answered 401 to GET /users/me: Invalid API key"
    ]


def test_two_accounts_cannot_share_an_immich_user() -> None:
    same_user = {"key-alice": "alice", "key-alice-2": "alice"}

    assert problems(same_user, {"alice": "key-alice", "bob": "key-alice-2"}) == [
        "accounts alice and bob use API keys of the same Immich user, alice@example.com"
    ]


def test_an_unreachable_server_is_reported() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[Errno 111] Connection refused", request=request)

    client = ImmichClient(URL, "key", transport=httpx.MockTransport(refuse))

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": client})

    assert error.value.problems == (
        f"cannot reach Immich at {URL}: [Errno 111] Connection refused",
    )


def target_server(*, spaces: list[dict[str, str]] | None = None) -> ImmichStub:
    stub = server(KEYS, permissions=["all"])
    stub.routes["GET", "/api/shared-spaces"] = httpx.Response(200, json=spaces or [])
    return stub


def test_each_account_sees_the_space_shared_photos_go_to() -> None:
    stub = target_server(spaces=[{"id": "s1", "name": "Family"}])

    check = check_server(
        {"alice": stub.client("key-alice"), "bob": stub.client("key-bob")},
        Target("space", "Family"),
    )

    assert check.destinations == {
        "alice": Destination("space", "s1", "Family"),
        "bob": Destination("space", "s1", "Family"),
    }


def test_a_destination_nobody_sees_says_how_to_make_it() -> None:
    stub = target_server()

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")}, Target("space", "Family"))

    assert error.value.problems == (
        'account alice sees no space named "Family", or more than one: create it in Noodle '
        "Gallery and add every account to it as an editor",
    )


def test_a_server_without_spaces_says_to_use_an_album() -> None:
    stub = target_server()
    stub.routes["GET", "/api/shared-spaces"] = httpx.Response(404, json={"message": "Not Found"})

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")}, Target("space", "Family"))

    assert error.value.problems == (
        "this server has no spaces, a feature of Noodle Gallery: use album:Family",
    )


def test_another_refusal_while_looking_for_the_destination_is_reported() -> None:
    stub = target_server()
    stub.routes["GET", "/api/shared-spaces"] = httpx.Response(403, json={"message": "Forbidden"})

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")}, Target("space", "Family"))

    assert error.value.problems == (
        "account alice: Immich answered 403 to GET /shared-spaces: Forbidden",
    )


def test_a_destination_needs_its_permissions() -> None:
    stub = server(KEYS)

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")}, Target("album", "Family"))

    assert error.value.problems == (
        "account alice: its API key lacks album.read, albumAsset.create",
    )


def trash_server(features: dict[str, bool], days: int = 30) -> ImmichStub:
    stub = server(KEYS, permissions=["all"])
    stub.routes["GET", "/api/server/features"] = httpx.Response(200, json=features)
    stub.routes["GET", "/api/server/config"] = httpx.Response(200, json={"trashDays": days})
    return stub


def test_deletions_need_a_trash_that_keeps_assets_long_enough() -> None:
    ready = trash_server({"trash": True}, 30)
    short = trash_server({"trash": True}, 7)
    off = trash_server({"trash": False})

    check_server({"alice": ready.client("key-alice")}, deletions=True)
    with pytest.raises(ServerProblems) as too_short:
        check_server({"alice": short.client("key-alice")}, deletions=True)
    with pytest.raises(ServerProblems) as turned_off:
        check_server({"alice": off.client("key-alice")}, deletions=True)

    assert too_short.value.problems == (
        "deletions need a trash that keeps assets 30 days or more, as long as Photos keeps a "
        "deleted photo; this server keeps them 7 days",
    )
    assert turned_off.value.problems == ("deletions need the server's trash, and it is off",)


def test_deletions_need_their_permission() -> None:
    stub = server(KEYS)

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")}, deletions=True)

    assert error.value.problems == ("account alice: its API key lacks asset.delete",)


def test_a_server_that_refuses_a_check_is_a_problem_not_a_crash() -> None:
    stub = trash_server({"trash": True})
    stub.routes["GET", "/api/server/config"] = httpx.Response(500, json={"message": "boom"})

    with pytest.raises(ServerProblems) as error:
        check_server({"alice": stub.client("key-alice")}, deletions=True)

    assert error.value.problems == ("Immich answered 500 to GET /server/config: boom",)
