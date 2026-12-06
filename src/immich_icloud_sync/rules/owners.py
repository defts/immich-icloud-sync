"""Whose account a Shared Library photo goes to (design D6)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from immich_icloud_sync.config.model import OwnerRule
from immich_icloud_sync.icloud.model import Camera, Photo


@dataclass(frozen=True)
class NoOwner:
    """Why a photo goes to no account, for now (`retry`) or for good."""

    reason: str
    retry: bool = False


@dataclass(frozen=True)
class Owners:
    """The owner of a Shared Library photo: a camera rule, then its contributor, then a fallback.

    `contributors` maps the iCloud id of each account to its name. While `complete` is false,
    some account's id is still unknown: a photo from an unknown contributor may be one of theirs,
    so it waits rather than going to the fallback owner.
    """

    contributors: Mapping[str, str]
    rules: Sequence[OwnerRule] = ()
    fallback: str | None = None
    complete: bool = True

    def of(self, photo: Photo) -> str | NoOwner:
        for rule in self.rules:
            if _matches(rule, photo.camera):
                return rule.owner
        account = self.contributors.get(photo.contributor or "")
        if account is not None:
            return account
        if not self.complete:
            return NoOwner("its contributor is not known yet", retry=True)
        if self.fallback is not None:
            return self.fallback
        return NoOwner("put in the Shared Library by someone without an account here")


def _matches(rule: OwnerRule, camera: Camera | None) -> bool:
    if camera is None or camera.make.casefold() != rule.make.casefold():
        return False
    return rule.model is None or (camera.model or "").casefold() == rule.model.casefold()
