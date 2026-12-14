"""The pyicloud glue, with stand-ins for pyicloud's service and CloudKit client."""

import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
import requests
from pyicloud.common.cloudkit.client import CloudKitAuthError, CloudKitRateLimited
from pyicloud.exceptions import (
    PyiCloudAcceptTermsException,
    PyiCloudAccountLockedException,
    PyiCloudEndpointGoneException,
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudTrustedDeviceChallengeRequiredException,
)

from immich_icloud_sync.icloud.cloudkit import CloudKitError, SessionExpired
from immich_icloud_sync.icloud.port import ICloudUnavailable
from immich_icloud_sync.icloud.session import (
    PyiCloudTransport,
    SignInFailed,
    SigningIn,
    begin_sign_in,
    open_session,
    session_directory,
    sign_in,
    signed_in_at,
)

APPLE_ID = "alice@example.com"
URL = "https://cvws.icloud-content.test/B/secret-part/${f}"


class Client:
    def __init__(self, *, answer: Any = None, error: Exception | None = None) -> None:
        self.answer, self.error = answer, error
        self.calls: list[tuple[str, Any]] = []

    def raw_post(self, path: str, body: dict[str, Any]) -> Any:
        self.calls.append((path, body))
        if self.error:
            raise self.error
        return self.answer

    def download_asset_stream(self, url: str, *, chunk_size: int) -> Iterator[bytes]:
        self.calls.append((url, chunk_size))
        yield b"half"
        if self.error:
            raise self.error
        yield b"-file"


class Answer:
    """What `requests` answers `users/caller`."""

    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code} {URL}")

    def json(self) -> Any:
        return self._body


def transport(
    private: Client | None = None, shared: Client | None = None, caller: Any = None
) -> PyiCloudTransport:
    def answer() -> Any:
        if isinstance(caller, Exception):
            raise caller
        return caller

    return PyiCloudTransport({"private": private or Client(), "shared": shared or Client()}, answer)


def test_a_request_goes_to_the_client_of_its_database() -> None:
    private, shared = Client(answer={"zones": []}), Client(answer={"zones": ["s"]})

    assert transport(private, shared).post("private", "/zones/list", {"a": 1}) == {"zones": []}
    assert transport(private, shared).post("shared", "/zones/list", {}) == {"zones": ["s"]}
    assert private.calls == [("/zones/list", {"a": 1})]


def test_a_file_streams_in_chunks_of_a_mebibyte() -> None:
    client = Client()

    assert b"".join(transport(client).stream(URL)) == b"half-file"
    assert client.calls == [(URL, 1 << 20)]


def test_the_caller_is_the_signed_in_user() -> None:
    assert transport(caller=Answer(200, {"userRecordName": "_me"})).caller() == "_me"


@pytest.mark.parametrize(
    ("caller", "kind", "message"),
    [
        (Answer(401, {}), SessionExpired, "iCloud refused the session"),
        (Answer(500, {}), CloudKitError, "iCloud cannot be reached (HTTPError)"),
        (Answer(200, {}), CloudKitError, "iCloud failed the request (KeyError)"),
        (
            requests.ConnectionError(URL),
            CloudKitError,
            "iCloud cannot be reached (ConnectionError)",
        ),
    ],
)
def test_a_caller_that_cannot_be_read_is_told_without_its_url(
    caller: Any, kind: type[CloudKitError], message: str
) -> None:
    with pytest.raises(kind) as failure:
        transport(caller=caller).caller()

    assert str(failure.value) == message


@pytest.mark.parametrize(
    ("error", "kind", "message"),
    [
        (CloudKitAuthError(f"HTTP 401 {URL}"), SessionExpired, "iCloud refused the session"),
        (CloudKitRateLimited(URL), CloudKitError, "iCloud asks to slow down"),
        (
            requests.ConnectionError(URL),
            CloudKitError,
            "iCloud cannot be reached (ConnectionError)",
        ),
        (PyiCloudException(URL), CloudKitError, "iCloud failed the request (PyiCloudException)"),
    ],
)
def test_a_failed_request_is_told_without_its_url(
    error: Exception, kind: type[CloudKitError], message: str
) -> None:
    with pytest.raises(kind) as failure:
        transport(Client(error=error)).post("private", "/zones/list", {})

    assert str(failure.value) == message
    assert failure.value.__cause__ is None


def test_an_expired_download_url_is_told_without_it() -> None:
    error = PyiCloudEndpointGoneException(f"Apple no longer serves {URL}")

    with pytest.raises(CloudKitError) as failure:
        b"".join(transport(Client(error=error)).stream(URL))

    assert str(failure.value) == "the download URL has expired"


def test_sessions_are_kept_per_account_in_the_data_directory() -> None:
    assert session_directory(Path("/data"), "alice") == Path("/data/sessions/alice")


class Web:
    """Stands in for pyicloud's `requests` session."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, Any]] = []

    def get(self, url: str, *, params: Any, timeout: int) -> Answer:
        self.asked.append((url, params))
        assert timeout > 0
        return Answer(200, {"userRecordName": "_alice"})


class Service:
    """Stands in for PyiCloudService; class attributes set the scenario."""

    instances: ClassVar[list["Service"]] = []
    failure: Exception | None = None
    requires_2fa = False
    requires_2sa = False
    trusted = True
    security_key_names: list[str] | None = None
    delivery = "trusted_device"
    code_requested = True
    codes: tuple[str, ...] = ("123456",)
    single_use = False  # a refused code spends the challenge, as pyicloud's trusted-device one
    trust_failure: Exception | None = None  # raised by trusting the session, after the code

    def __init__(self, apple_id: str, password: str | None = None, **options: Any) -> None:
        if self.failure:
            raise self.failure
        self.apple_id, self.password, self.options = apple_id, password, options
        self.authenticated = self.trusted_now = self.existing_code = self.closed = False
        self.tried: list[str] = []
        self.requests = 0
        self.instances.append(self)
        self.params = {"clientId": "c"}
        self.data = {"dsInfo": {"dsid": "42"}}
        self.session = Web()
        if password is not None:  # a sign-in: what it found in its directory, and its cookies
            cookies = Path(options["cookie_directory"])
            self.found = sorted(path.name for path in cookies.iterdir())
            (cookies / "cookies").write_text(apple_id)

    def authenticate(self) -> None:
        self.authenticated = True

    @property
    def is_trusted_session(self) -> bool:
        return self.trusted or self.trusted_now

    def get_webservice_url(self, name: str) -> str:
        return f"https://{name}.icloud.test:443"

    def request_2fa_code(self) -> bool:
        self.requests += 1
        return self.code_requested

    @property
    def two_factor_delivery_method(self) -> str:
        return self.delivery

    def use_existing_trusted_device_code(self) -> None:
        self.existing_code = True

    def validate_2fa_code(self, code: str) -> bool:
        self.tried.append(code)
        if code not in self.codes and self.single_use:
            raise PyiCloudTrustedDeviceChallengeRequiredException("request a new verification code")
        return code in self.codes

    def _clear_trusted_device_bridge_state(self) -> None:
        self.closed = True

    def trust_session(self) -> None:
        if self.trust_failure:
            raise self.trust_failure
        self.trusted_now = True


@pytest.fixture
def service() -> type[Service]:
    class Scenario(Service):
        instances: ClassVar[list[Service]] = []

    return Scenario


def test_a_stored_session_opens_the_photos_database(tmp_path: Path, service: type[Service]) -> None:
    made: list[tuple[str, Any, dict[str, Any]]] = []

    def client(url: str, session: Any, params: dict[str, Any]) -> Client:
        made.append((url, session, params))
        return Client(answer={"zones": []})

    cloudkit = open_session(APPLE_ID, tmp_path, service=service, client=client)

    assert cloudkit.zones() == []
    assert cloudkit.caller() == "_alice"
    [api] = service.instances
    assert api.password is None
    assert api.options == {
        "cookie_directory": str(tmp_path),
        "with_family": False,
        "authenticate": False,
    }
    assert api.authenticated
    params = {"clientId": "c", "dsid": "42", "remapEnums": True, "getCurrentSyncToken": True}
    container = "https://ckdatabasews.icloud.test:443/database/1/com.apple.photos.cloud/production"
    assert made == [
        (f"{container}/private", api.session, params),
        (f"{container}/shared", api.session, params),
    ]
    assert api.session.asked == [(f"{container}/public/users/caller", params)]


def test_no_session_directory_is_no_session(tmp_path: Path, service: type[Service]) -> None:
    with pytest.raises(ICloudUnavailable, match="no iCloud session yet"):
        open_session(APPLE_ID, tmp_path / "missing", service=service)


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ({"failure": PyiCloudFailedLoginException("No password set")}, "has expired"),
        ({"requires_2fa": True}, "has expired"),
        ({"trusted": False}, "has expired"),
        ({"failure": requests.Timeout(URL)}, r"iCloud cannot be reached \(Timeout\)"),
        ({"failure": PyiCloudAcceptTermsException("terms")}, "accept new iCloud terms"),
    ],
)
def test_a_session_that_cannot_be_used_makes_the_account_unavailable(
    tmp_path: Path, service: type[Service], scenario: dict[str, Any], message: str
) -> None:
    for name, value in scenario.items():
        setattr(service, name, value)

    with pytest.raises(ICloudUnavailable, match=message) as failure:
        open_session(APPLE_ID, tmp_path, service=service)
    assert URL not in str(failure.value)


class Person:
    def __init__(self, *codes: str) -> None:
        self.codes = list(codes)
        self.told: list[str] = []

    def password(self, apple_id: str) -> str:
        return f"password of {apple_id}"

    def code(self) -> str:
        code = self.codes.pop(0)
        if code == "^C":
            raise KeyboardInterrupt
        return code

    def tell(self, message: str) -> None:
        self.told.append(message)


def test_signing_in_keeps_a_trusted_session_in_a_private_directory(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa, service.trusted = True, False
    directory = tmp_path / "sessions" / "alice"

    sign_in(APPLE_ID, directory, person := Person("123 456"), service=service)

    [api] = service.instances
    assert api.password == f"password of {APPLE_ID}"
    assert api.options == {
        "cookie_directory": str(tmp_path / "sessions" / "alice.signing-in"),
        "with_family": False,
    }
    assert api.tried == ["123456"]
    assert api.trusted_now
    assert person.told == ["Apple sent a code on your Apple devices."]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_a_session_already_trusted_needs_no_code(tmp_path: Path, service: type[Service]) -> None:
    sign_in(APPLE_ID, tmp_path / "alice", person := Person(), service=service)

    assert person.told == []


def test_a_session_the_code_made_trusted_is_not_trusted_again(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa = True

    sign_in(APPLE_ID, tmp_path / "alice", Person("123456"), service=service)

    assert not service.instances[0].trusted_now


def test_a_code_shown_on_a_device_is_waited_for(tmp_path: Path, service: type[Service]) -> None:
    service.requires_2fa, service.code_requested = True, False

    sign_in(APPLE_ID, tmp_path / "alice", person := Person("123456"), service=service)

    assert service.instances[0].existing_code
    assert person.told == ["Allow the sign-in on one of your Apple devices to see the code."]


def test_a_code_sent_by_text_says_so(tmp_path: Path, service: type[Service]) -> None:
    service.requires_2fa, service.delivery = True, "sms"

    sign_in(APPLE_ID, tmp_path / "alice", person := Person("123456"), service=service)

    assert person.told == ["Apple sent a code by text message."]


def test_a_refused_code_can_be_typed_again(tmp_path: Path, service: type[Service]) -> None:
    service.requires_2fa = True

    sign_in(APPLE_ID, tmp_path / "alice", person := Person("000000", "123456"), service=service)

    assert service.instances[0].tried == ["000000", "123456"]
    assert service.instances[0].requests == 1
    assert person.told[-1] == "Apple refused the code; try again."


def test_a_spent_challenge_asks_apple_for_a_new_code(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa, service.single_use = True, True

    sign_in(APPLE_ID, tmp_path / "alice", person := Person("000000", "123456"), service=service)

    assert service.instances[0].tried == ["000000", "123456"]
    assert service.instances[0].requests == 2  # pyicloud's challenge is single-use (F26)
    assert person.told[-2:] == [
        "Apple refused the code.",
        "Apple sent a code on your Apple devices.",
    ]


@pytest.mark.parametrize(
    ("scenario", "codes", "message"),
    [
        ({"requires_2fa": True}, ("1", "2", "3"), "the code was refused 3 times"),
        (
            {"requires_2fa": True, "single_use": True},
            ("1", "2", "3"),
            "the code was refused 3 times",
        ),
        (
            {"failure": PyiCloudFailedLoginException("x")},
            (),
            "refused the Apple ID or the password",
        ),
        (
            {"failure": PyiCloudAccountLockedException(403, requests.Response())},
            (),
            "the account is locked",
        ),
        ({"failure": requests.ConnectionError(URL)}, (), r"cannot be reached \(ConnectionError\)"),
        ({"requires_2fa": True, "security_key_names": ["Key"]}, (), "security key, not supported"),
        ({"requires_2sa": True}, (), "older two-step verification, not supported"),
        ({"trusted": False}, (), "Apple did not trust the session"),
        (
            {"failure": PyiCloudAcceptTermsException("terms")},
            (),
            "^Apple asks to accept new iCloud terms$",
        ),
        (
            {
                "requires_2fa": True,
                "trusted": False,
                "trust_failure": PyiCloudAcceptTermsException("terms"),
            },
            ("123456",),
            "^Apple asks to accept new iCloud terms$",
        ),
        (
            {"requires_2fa": True, "trusted": False, "trust_failure": requests.Timeout(URL)},
            ("123456",),
            r"cannot be reached \(Timeout\)",
        ),
    ],
)
def test_a_sign_in_that_gives_no_usable_session_fails(
    tmp_path: Path,
    service: type[Service],
    scenario: dict[str, Any],
    codes: tuple[str, ...],
    message: str,
) -> None:
    for name, value in scenario.items():
        setattr(service, name, value)

    with pytest.raises(SignInFailed, match=message):
        sign_in(APPLE_ID, tmp_path / "alice", Person(*codes), service=service)


def test_an_account_without_photos_on_the_web_is_unavailable(
    tmp_path: Path, service: type[Service]
) -> None:
    class NoPhotos(service):  # type: ignore[valid-type,misc]
        def get_webservice_url(self, name: str) -> str:
            raise KeyError(name)

    with pytest.raises(ICloudUnavailable, match=r"not open to the web \(KeyError\)"):
        open_session(APPLE_ID, tmp_path, service=NoPhotos)


def test_an_empty_code_is_asked_again_and_counts_as_no_attempt(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa = True

    sign_in(APPLE_ID, tmp_path / "alice", person := Person("", " ", "123456"), service=service)

    assert service.instances[0].tried == ["123456"]
    assert person.told == ["Apple sent a code on your Apple devices."]


def test_a_sign_in_starts_afresh_and_takes_the_place_of_the_session(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa, service.trusted = True, False
    directory = tmp_path / "alice"
    for left in (directory, tmp_path / "alice.signing-in", tmp_path / "alice.replaced"):
        left.mkdir()
        (left / "stale").write_text("from an earlier attempt")

    sign_in(APPLE_ID, directory, Person("123456"), service=service)

    assert service.instances[0].found == []  # nothing an earlier attempt left (F27)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["alice"]
    assert sorted(path.name for path in directory.iterdir()) == ["cookies", "signed-in"]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.parametrize("codes", [("1", "2", "3"), ("^C",)])
def test_a_sign_in_that_fails_or_is_stopped_leaves_the_session_as_it_was(
    tmp_path: Path, service: type[Service], codes: tuple[str, ...]
) -> None:
    service.requires_2fa, service.trusted = True, False
    directory = tmp_path / "alice"
    directory.mkdir()
    (directory / "cookies").write_text("the session in use")

    with pytest.raises((SignInFailed, KeyboardInterrupt)):
        sign_in(APPLE_ID, directory, Person(*codes), service=service)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["alice"]
    assert (directory / "cookies").read_text() == "the session in use"


def test_a_sign_in_begun_with_the_password_waits_for_its_code(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa, service.trusted, service.single_use = True, False, True
    directory = tmp_path / "alice"

    pending = begin_sign_in(APPLE_ID, directory, "secret", service=service)

    assert pending is not None
    assert not directory.exists()  # the session comes once Apple trusts it
    assert pending.ask() == "Apple sent a code on your Apple devices."
    assert pending.enter("000000") == "spent"
    assert pending.enter("123456") == "signed in"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["alice"]
    assert signed_in_at(directory) is not None
    pending.close()  # nothing left to give up
    assert not service.instances[0].closed


def test_a_password_alone_keeps_a_session_already_trusted(
    tmp_path: Path, service: type[Service]
) -> None:
    assert begin_sign_in(APPLE_ID, tmp_path / "alice", "secret", service=service) is None
    assert service.instances[0].password == "secret"
    assert signed_in_at(tmp_path / "alice") is not None


def test_a_sign_in_given_up_closes_the_bridge_and_leaves_the_session(
    tmp_path: Path, service: type[Service]
) -> None:
    service.requires_2fa, service.trusted = True, False
    directory = tmp_path / "alice"
    directory.mkdir()
    (directory / "cookies").write_text("the session in use")
    pending = begin_sign_in(APPLE_ID, directory, "secret", service=service)
    assert pending is not None

    pending.close()
    pending.close()

    assert service.instances[0].closed
    assert sorted(path.name for path in tmp_path.iterdir()) == ["alice"]
    assert (directory / "cookies").read_text() == "the session in use"


def test_a_code_apple_cannot_send_ends_the_sign_in(tmp_path: Path, service: type[Service]) -> None:
    class Unreachable(service):  # type: ignore[valid-type,misc]
        def request_2fa_code(self) -> bool:
            raise requests.ConnectionError(URL)

    Unreachable.requires_2fa, Unreachable.trusted = True, False
    pending = begin_sign_in(APPLE_ID, tmp_path / "alice", "secret", service=Unreachable)

    assert pending is not None
    with pytest.raises(SignInFailed, match=r"Apple sent no code \(ConnectionError\): wait a few"):
        pending.ask()
    assert list(tmp_path.iterdir()) == []


def test_a_session_without_its_moment_has_none(tmp_path: Path) -> None:
    (tmp_path / "signed-in").write_text("not a moment")

    assert signed_in_at(tmp_path) is None
    assert signed_in_at(tmp_path / "missing") is None


def test_checking_the_password_asks_for_no_code_until_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[bool] = []

    def request(self: SigningIn) -> bool:  # noqa: ARG001
        asked.append(True)
        return True

    def authenticate(self: SigningIn, **options: Any) -> None:  # noqa: ARG001 — as pyicloud
        self.request_2fa_code()  # pyicloud asks for a code once the password is accepted

    monkeypatch.setattr("pyicloud.PyiCloudService.request_2fa_code", request)
    monkeypatch.setattr("pyicloud.PyiCloudService.authenticate", authenticate)

    api = SigningIn(APPLE_ID, "secret", cookie_directory=str(tmp_path), with_family=False)
    during = list(asked)
    api.request_2fa_code()

    assert (during, asked) == ([], [True])


def test_a_code_that_leaves_the_session_untrusted_fails(
    tmp_path: Path, service: type[Service]
) -> None:
    class Distrustful(service):  # type: ignore[valid-type,misc]
        def trust_session(self) -> None:
            pass

    Distrustful.requires_2fa, Distrustful.trusted = True, False
    pending = begin_sign_in(APPLE_ID, tmp_path / "alice", "secret", service=Distrustful)

    assert pending is not None
    with pytest.raises(SignInFailed, match="Apple did not trust the session"):
        pending.enter("123456")
    assert list(tmp_path.iterdir()) == []
