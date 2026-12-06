"""The only way into iCloud: read-only, by design."""

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from immich_icloud_sync.icloud.model import Changes, Library, Photo, Role


class ICloudUnavailable(Exception):
    """The account cannot be read now: no session yet, an expired one, or iCloud failing."""


class SignInNeeded(ICloudUnavailable):
    """No session is kept for the account, or iCloud no longer takes it: someone has to sign in."""


class DownloadFailed(Exception):
    """A file could not be downloaded, or what came is not the file iCloud describes."""


class ICloudPhotos(Protocol):
    """One Apple account's iCloud Photos.

    Nothing is ever written to iCloud: this port has no method that could. Never add one.
    """

    def libraries(self) -> Sequence[Library]:
        """The personal library of the account, and the Shared Library if it takes part in one."""
        ...

    def contributor(self) -> str:
        """The account's id among the contributors of Shared Library photos."""
        ...

    def changes(self, library: Library, cursor: str | None) -> Changes:
        """The photos of `library` added or changed since `cursor`, or all of them without one.

        Photos in Recently Deleted are left out. A photo changed while the library is read may
        come again at the next read, never be missed.
        """
        ...

    def download(self, photo: Photo, role: Role, into: Path) -> None:
        """Write the file of `photo` playing `role` to `into`, checked against its fingerprint.

        Raises DownloadFailed for this file alone, and ICloudUnavailable when the account cannot
        be read.
        """
        ...
