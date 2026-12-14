"""iCloud sessions through pyicloud: signing in once, then reading with the stored session.

A session lives in `<data_dir>/sessions/<account>`, readable by its owner alone. The password is
asked when signing in and never stored. A sign-in starts afresh beside the session, and takes its
place once Apple trusts it. Nothing but this module touches pyicloud.
"""

import shutil
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, Protocol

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

type Service = Callable[..., Any]  # PyiCloudService, or a stand-in in tests
type Client = Callable[[str, Any, dict[str, Any]], Any]  # CloudKitContainerClient, or a stand-in


class SignInFailed(Exception):
    """Signing in did not give a session the tool can keep."""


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
    apple_id: str, directory: Path, prompts: Prompts, *, service: Service = PyiCloudService
) -> None:
    """Sign in with the password and a two-factor code, and keep the session in `directory`.

    The sign-in starts from an empty directory beside it, whatever an earlier attempt left there
    (F27), and takes the session's place only once Apple trusts it: a sign-in that fails, or is
    stopped, leaves the session as it was.
    """
    fresh = directory.with_name(directory.name + SIGNING_IN)
    shutil.rmtree(fresh, ignore_errors=True)
    _private_directory(fresh)
    try:
        _sign_in(apple_id, fresh, prompts, service)
    except BaseException:  # Ctrl+C at a prompt too
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    replaced = directory.with_name(directory.name + REPLACED)
    shutil.rmtree(replaced, ignore_errors=True)
    if directory.exists():
        directory.rename(replaced)
    fresh.rename(directory)
    shutil.rmtree(replaced, ignore_errors=True)


def _sign_in(apple_id: str, directory: Path, prompts: Prompts, service: Service) -> None:
    try:
        api = service(
            apple_id, prompts.password(apple_id), cookie_directory=str(directory), with_family=False
        )
    except PyiCloudAccountLockedException:
        raise SignInFailed("Apple says the account is locked") from None
    except PyiCloudFailedLoginException:
        raise SignInFailed("Apple refused the Apple ID or the password") from None
    except (PyiCloudException, requests.RequestException) as error:
        raise SignInFailed(str(_failure(error))) from None
    try:
        if api.requires_2fa:
            _second_factor(api, prompts)
        elif api.requires_2sa:
            raise SignInFailed("the account uses the older two-step verification, not supported")
    except (PyiCloudException, requests.RequestException) as error:  # Apple, after the code
        raise SignInFailed(str(_failure(error))) from None
    if not api.is_trusted_session:
        raise SignInFailed("Apple did not trust the session")


def _second_factor(api: Any, prompts: Prompts) -> None:
    if api.security_key_names:
        raise SignInFailed("the account signs in with a security key, not supported")
    _ask_for_code(api, prompts)
    refused = 0
    while True:
        try:
            if api.validate_2fa_code(_code(prompts)):
                break
            spent = False
        except PyiCloudTrustedDeviceChallengeRequiredException:
            spent = True
        refused += 1
        if refused == CODE_ATTEMPTS:
            raise SignInFailed(f"the code was refused {CODE_ATTEMPTS} times")
        if spent:
            # pyicloud's trusted-device challenge is single-use: a refused code spends it (F26)
            prompts.tell("Apple refused the code.")
            _ask_for_code(api, prompts)
        else:
            prompts.tell("Apple refused the code; try again.")
    if not api.is_trusted_session:
        api.trust_session()


def _code(prompts: Prompts) -> str:
    """The code the person gives; an empty one is asked again, and counts as no attempt."""
    while True:
        code = prompts.code().replace(" ", "").strip()
        if code:
            return code


def _ask_for_code(api: Any, prompts: Prompts) -> None:
    if api.request_2fa_code():
        where = {"trusted_device": " on your Apple devices", "sms": " by text message"}
        prompts.tell(f"Apple sent a code{where.get(api.two_factor_delivery_method, '')}.")
    else:
        api.use_existing_trusted_device_code()
        prompts.tell("Allow the sign-in on one of your Apple devices to see the code.")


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
