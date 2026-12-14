"""iCloud sessions through pyicloud: signing in once, then reading with the stored session.

A session lives in `<data_dir>/sessions/<account>`, readable by its owner alone. The password is
asked when signing in and never stored. A sign-in starts afresh beside the session, and takes its
place once Apple trusts it, marked with the moment it did. Nothing but this module touches
pyicloud.
"""

import shutil
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import requests
from pyicloud import PyiCloudService
from pyicloud.common.cloudkit.client import (
    CloudKitAuthError,
    CloudKitContainerClient,
    CloudKitRateLimited,
)
from pyicloud.exceptions import (
    PyiCloudAcceptTermsException,
    PyiCloudAccountLockedException,
    PyiCloudEndpointGoneException,
    PyiCloudException,
    PyiCloudFailedLoginException,
    PyiCloudTrustedDeviceChallengeRequiredException,
)

from immich_icloud_sync.icloud.cloudkit import (
    DATABASES,
    CloudKit,
    CloudKitError,
    Database,
    SessionExpired,
)
from immich_icloud_sync.icloud.port import ICloudUnavailable, SignInNeeded

CONTAINER = "/database/1/com.apple.photos.cloud/production"
CHUNK = 1 << 20
CODE_ATTEMPTS = 3
SIGNING_IN = ".signing-in"  # beside the session: where a sign-in starts afresh (F27)
REPLACED = ".replaced"  # beside the session: the one a sign-in replaces, while it does
SIGNED_IN = "signed-in"  # in a session: when it was signed in

type Service = Callable[..., Any]  # PyiCloudService, or a stand-in in tests
type Client = Callable[[str, Any, dict[str, Any]], Any]  # CloudKitContainerClient, or a stand-in


class SignInFailed(Exception):
    """Signing in did not give a session the tool can keep."""


class PasswordRefused(SignInFailed):
    """Apple refused the Apple ID or the password: the failure that guessing causes."""


class SigningIn(PyiCloudService):
    """PyiCloudService that asks for no two-factor code while it checks the password.

    pyicloud asks for one as soon as Apple accepts the password, and with a trusted device that
    can wait until the person allows the sign-in on it (F29). Deferred, the password is answered
    at once, and `PendingSignIn.ask` asks for the code when the caller is ready to wait.
    """

    def __init__(self, *args: Any, **options: Any) -> None:
        self.deferring_code = True
        super().__init__(*args, **options)
        self.deferring_code = False

    def request_2fa_code(self) -> bool:
        if self.deferring_code:
            return True
        return bool(super().request_2fa_code())


class Prompts(Protocol):
    """How `sign_in` asks a person for what only they know."""

    def password(self, apple_id: str) -> str: ...

    def code(self) -> str: ...

    def tell(self, message: str) -> None: ...


class PyiCloudTransport:
    """CloudKit requests through a pyicloud client; implements `cloudkit.Transport`.

    Errors are described without pyicloud's messages: they can hold a download URL, which grants
    access to a file until it expires (design §8.8).
    """

    def __init__(self, clients: Mapping[Database, Any], caller: Callable[[], Any]) -> None:
        self._clients = clients
        self._caller = caller

    def post(self, database: Database, path: str, body: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            answer: Mapping[str, Any] = self._clients[database].raw_post(path, dict(body))
        except (PyiCloudException, requests.RequestException) as error:
            raise _failure(error) from None
        return answer

    def stream(self, url: str) -> Iterator[bytes]:
        try:
            yield from self._clients["private"].download_asset_stream(url, chunk_size=CHUNK)
        except (PyiCloudException, requests.RequestException) as error:
            raise _failure(error) from None

    def caller(self) -> str:
        try:
            response = self._caller()
            if response.status_code in (401, 403):
                raise CloudKitAuthError(f"HTTP {response.status_code}")
            response.raise_for_status()
            name = response.json()["userRecordName"]
        except (PyiCloudException, requests.RequestException, ValueError, KeyError) as error:
            raise _failure(error) from None
        return str(name)


def session_directory(data_dir: Path, account: str) -> Path:
    return data_dir / "sessions" / account


def open_session(
    apple_id: str,
    directory: Path,
    *,
    service: Service = PyiCloudService,
    client: Client = CloudKitContainerClient,
) -> CloudKit:
    """CloudKit through the session stored in `directory`.

    Raises SignInNeeded without a usable session, ICloudUnavailable when iCloud cannot be reached.
    """
    if not directory.is_dir():
        raise SignInNeeded("no iCloud session yet")
    try:
        api = service(
            apple_id, cookie_directory=str(directory), with_family=False, authenticate=False
        )
        api.authenticate()  # with the stored session alone: no password is given
    except PyiCloudFailedLoginException:
        raise SignInNeeded("the iCloud session has expired") from None
    except (PyiCloudException, requests.RequestException) as error:
        raise ICloudUnavailable(str(_failure(error))) from None
    if api.requires_2fa or not api.is_trusted_session:
        raise SignInNeeded("the iCloud session has expired")
    try:
        root = f"{api.get_webservice_url('ckdatabasews')}{CONTAINER}"
        params = {
            **api.params,
            "dsid": api.data["dsInfo"]["dsid"],
            "remapEnums": True,
            "getCurrentSyncToken": True,
        }
    except (PyiCloudException, KeyError) as error:  # an account without iCloud Photos on the web
        raise ICloudUnavailable(
            f"iCloud Photos is not open to the web ({type(error).__name__})"
        ) from None
    clients = {
        database: client(f"{root}/{database}", api.session, params) for database in DATABASES
    }

    def caller() -> Any:
        return api.session.get(f"{root}/public/users/caller", params=params, timeout=60)

    return CloudKit(PyiCloudTransport(clients, caller))


def sign_in(
    apple_id: str, directory: Path, prompts: Prompts, *, service: Service = SigningIn
) -> None:
    """Sign in with the password and a two-factor code, and keep the session in `directory`.

    The sign-in starts from an empty directory beside it, whatever an earlier attempt left there
    (F27), and takes the session's place only once Apple trusts it: a sign-in that fails, or is
    stopped, leaves the session as it was.
    """
    pending = begin_sign_in(apple_id, directory, prompts.password(apple_id), service=service)
    if pending is None:
        return
    try:
        prompts.tell(pending.ask())
        while (entered := pending.enter(_code(prompts))) != "signed in":
            if entered == "spent":  # pyicloud's trusted-device challenge is single-use (F26)
                prompts.tell("Apple refused the code.")
                prompts.tell(pending.ask())
            else:
                prompts.tell("Apple refused the code; try again.")
    finally:
        pending.close()  # nothing left to close once signed in


def begin_sign_in(
    apple_id: str, directory: Path, password: str, *, service: Service = SigningIn
) -> "PendingSignIn | None":
    """Give Apple the password, from an empty directory beside `directory`: None once the
    session took the place of `directory`, else the sign-in that waits for a two-factor code.
    The password goes to Apple and is never kept."""
    fresh = directory.with_name(directory.name + SIGNING_IN)
    shutil.rmtree(fresh, ignore_errors=True)
    _private_directory(fresh)
    try:
        pending = _give_password(service, apple_id, password, fresh, directory)
    except BaseException:  # Ctrl+C too
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    if pending is None:
        _take_place(fresh, directory)
    return pending


def _give_password(
    service: Service, apple_id: str, password: str, fresh: Path, directory: Path
) -> "PendingSignIn | None":
    try:
        api = service(apple_id, password, cookie_directory=str(fresh), with_family=False)
    except PyiCloudAccountLockedException:
        raise SignInFailed("Apple says the account is locked") from None
    except PyiCloudFailedLoginException:
        raise PasswordRefused("Apple refused the Apple ID or the password") from None
    except (PyiCloudException, requests.RequestException) as error:
        raise SignInFailed(str(_failure(error))) from None
    if api.requires_2fa:
        if api.security_key_names:
            raise SignInFailed("the account signs in with a security key, not supported")
        return PendingSignIn(api, fresh, directory)
    if api.requires_2sa:
        raise SignInFailed("the account uses the older two-step verification, not supported")
    if not api.is_trusted_session:
        raise SignInFailed("Apple did not trust the session")
    return None


type Entered = Literal["signed in", "refused", "spent"]


class PendingSignIn:
    """A sign-in whose password Apple accepted, waiting for its two-factor code.

    It works in its own directory, which takes the session's place once Apple trusts it; closed,
    it leaves the session as it was.
    """

    def __init__(self, api: Any, fresh: Path, directory: Path) -> None:
        self._api = api
        self._fresh = fresh
        self._directory = directory
        self._refused = 0
        self.closed = False

    def ask(self) -> str:
        """Ask Apple for a code, and say where it comes. With a trusted device, this can wait
        until the person allows the sign-in on it (F29)."""
        try:
            return _ask_for_code(self._api)
        except (PyiCloudException, requests.RequestException) as error:
            self.close()
            raise SignInFailed(
                f"Apple sent no code ({type(error).__name__}): wait a few minutes, then sign in "
                "again"
            ) from None

    def enter(self, code: str) -> Entered:
        """Try a code. "refused": give the code again; "spent": Apple's challenge ended with the
        refusal, so `ask` for a new code (F26). The third refusal, or a failure to reach Apple,
        ends the sign-in."""
        try:
            accepted, spent = self._validate(code)
        except (PyiCloudException, requests.RequestException) as error:  # Apple, after the code
            self.close()
            raise SignInFailed(str(_failure(error))) from None
        if not accepted:
            self._refused += 1
            if self._refused == CODE_ATTEMPTS:
                self.close()
                raise SignInFailed(f"the code was refused {CODE_ATTEMPTS} times")
            return "spent" if spent else "refused"
        if not self._api.is_trusted_session:
            self.close()
            raise SignInFailed("Apple did not trust the session")
        _take_place(self._fresh, self._directory)
        self.closed = True
        return "signed in"

    def _validate(self, code: str) -> tuple[bool, bool]:
        """Whether Apple accepted the code, and whether its refusal spent the challenge."""
        try:
            accepted = bool(self._api.validate_2fa_code(code))
        except PyiCloudTrustedDeviceChallengeRequiredException:
            return False, True
        if accepted and not self._api.is_trusted_session:
            self._api.trust_session()
        return accepted, False

    def close(self) -> None:
        """Give the sign-in up: its connection to Apple's trusted-device bridge closes, and what
        it wrote goes. A prompt already on the devices stays until it is dismissed or expires."""
        if self.closed:
            return
        self.closed = True
        with suppress(PyiCloudException, requests.RequestException):
            # pyicloud has no public way to end the trusted-device challenge it holds open
            self._api._clear_trusted_device_bridge_state()
        shutil.rmtree(self._fresh, ignore_errors=True)


def signed_in_at(directory: Path) -> datetime | None:
    """When the session in `directory` was signed in, if it was since it began to be marked."""
    try:
        return datetime.fromisoformat((directory / SIGNED_IN).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _take_place(fresh: Path, directory: Path) -> None:
    """Put the session signed in in `fresh` in the place of `directory`'s, marked signed in."""
    (fresh / SIGNED_IN).write_text(f"{datetime.now(UTC).isoformat()}\n", encoding="utf-8")
    replaced = directory.with_name(directory.name + REPLACED)
    shutil.rmtree(replaced, ignore_errors=True)
    if directory.exists():
        directory.rename(replaced)
    fresh.rename(directory)
    shutil.rmtree(replaced, ignore_errors=True)


def _code(prompts: Prompts) -> str:
    """The code the person gives; an empty one is asked again, and counts as no attempt."""
    while True:
        code = prompts.code().replace(" ", "").strip()
        if code:
            return code


def _ask_for_code(api: Any) -> str:
    if api.request_2fa_code():
        where = {"trusted_device": " on your Apple devices", "sms": " by text message"}
        return f"Apple sent a code{where.get(api.two_factor_delivery_method, '')}."
    api.use_existing_trusted_device_code()
    return "Allow the sign-in on one of your Apple devices to see the code."


def _private_directory(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)


def _failure(error: Exception) -> CloudKitError:
    """What went wrong, in words that hold no URL nor token."""
    if isinstance(error, CloudKitAuthError):
        return SessionExpired("iCloud refused the session")
    if isinstance(error, CloudKitRateLimited):
        return CloudKitError("iCloud asks to slow down")
    if isinstance(error, PyiCloudAcceptTermsException):  # F28
        return CloudKitError("Apple asks to accept new iCloud terms")
    if isinstance(error, PyiCloudEndpointGoneException):
        return CloudKitError("the download URL has expired")
    if isinstance(error, requests.RequestException):
        return CloudKitError(f"iCloud cannot be reached ({type(error).__name__})")
    return CloudKitError(f"iCloud failed the request ({type(error).__name__})")
