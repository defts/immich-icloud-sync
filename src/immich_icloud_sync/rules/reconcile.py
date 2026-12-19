"""Which iCloud photos Immich already holds, compared without downloading a file (`reconcile`).

iCloud's fingerprint is not the checksum Immich keeps (F12): a file is matched by its size, then
by its name, which another tool may have changed a little (`IMG_1234-adjusted.JPG`,
`IMG_1234_HEVC.MOV`, accents and symbols dropped), then by its date. A photo is held when its
original is, in the trash too: one deleted in Immich stays deleted. One a pass imported, whose
original Immich no longer lists, is gone: a pass never uploads an original again.
"""

import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePath

from immich_icloud_sync.icloud.model import Photo, PhotoKey, Resource, Role
from immich_icloud_sync.immich.models import Asset
from immich_icloud_sync.rules.imports import PlannedImport, Skipped
from immich_icloud_sync.state.records import ImportState


@dataclass(frozen=True)
class Held:
    account: str  # whose Immich user holds the asset
    asset: Asset


@dataclass(frozen=True)
class Found:
    photo: Photo
    owner: str  # the account whose Immich user holds its original
    files: Mapping[Role, str]  # the asset of each of its files Immich holds, all the owner's
    expected: str | None = None  # the owner a pass would give it, when that is another account
    lacking: tuple[Role, ...] = ()  # the files a pass would upload that Immich does not hold
    trashed: bool = False  # its original is in Immich's trash: deleted there, not in Photos


@dataclass(frozen=True)
class Missing:
    photo: Photo
    owner: str | None  # the account a pass would import it for
    left_out: str | None = None  # or why a pass would leave it out


@dataclass(frozen=True)
class Gone:
    photo: Photo
    locked: bool  # sent to the locked folder, which no API key lists (R5); deleted in Immich if not


@dataclass(frozen=True)
class Reconciliation:
    found: tuple[Found, ...]
    missing: tuple[Missing, ...]  # the newest first
    extra: Mapping[str, int]  # by account, the assets no photo of iCloud has
    gone: tuple[Gone, ...]  # imported, then gone from what Immich lists; the newest first


def reconcile(
    photos: Iterable[PlannedImport | Skipped],
    assets: Mapping[str, Sequence[Asset]],
    imported: Mapping[PhotoKey, ImportState],
) -> Reconciliation:
    """Compare iCloud's photos with the assets of each account, `{account: its assets}`.

    `photos` tells what a pass would do with each photo were it new: import it for an account,
    or leave it out; `imported`, the photos whose import has started, what passes did. A photo
    held in another account is found there all the same: importing it again would make a copy.
    """
    index = _Index(assets)
    found: list[Found] = []
    missing: list[Missing] = []
    gone: list[Gone] = []
    for planned in photos:
        photo = planned.photo
        owner = planned.owner if isinstance(planned, PlannedImport) else None
        original = index.match(photo, photo.resource(Role.ORIGINAL), prefer=owner)
        if original is None:
            state = imported.get(photo.key)
            if state is not None and _gone(state, index):
                gone.append(Gone(photo, locked=state.locking))
                continue
            left_out = planned.reason if isinstance(planned, Skipped) else None
            missing.append(Missing(photo, owner, left_out))
            continue
        files = {Role.ORIGINAL: original.asset.id}
        for resource in photo.resources:
            if resource.role is not Role.ORIGINAL:
                held = index.match(photo, resource, prefer=original.account, only=True)
                if held is not None:
                    files[resource.role] = held.asset.id
        expected = owner if owner is not None and owner != original.account else None
        wanted = planned.uploads if isinstance(planned, PlannedImport) else _files(photo)
        lacking = tuple(role for role in wanted if role not in files)
        trashed = original.asset.trashed
        found.append(Found(photo, original.account, files, expected, lacking, trashed))
    missing.sort(key=lambda item: item.photo.taken_at, reverse=True)
    gone.sort(key=lambda item: item.photo.taken_at, reverse=True)
    return Reconciliation(tuple(found), tuple(missing), index.unmatched(), tuple(gone))


class _Index:
    def __init__(self, assets: Mapping[str, Sequence[Asset]]) -> None:
        self._by_size: dict[int, list[Held]] = defaultdict(list)
        self._by_name: dict[str, list[Held]] = defaultdict(list)  # assets Immich has not sized
        self._accounts = list(assets)
        self._matched: set[str] = set()
        self._ids = {asset.id for held in assets.values() for asset in held}
        for account, held in assets.items():
            for asset in held:
                if asset.size is not None:
                    self._by_size[asset.size].append(Held(account, asset))
                else:
                    self._by_name[_comparable(asset.filename)].append(Held(account, asset))

    def match(
        self, photo: Photo, resource: Resource, *, prefer: str | None, only: bool = False
    ) -> Held | None:
        """The asset that is this file, the `prefer` account's first; with `only`, its alone."""
        sized = [
            h for h in self._by_size.get(resource.size, ()) if _named(h.asset, photo, resource)
        ]
        named = self._by_name.get(_comparable(resource.filename), [])
        candidates = [h for h in (*sized, *named) if not only or h.account == prefer]
        if not candidates:
            return None
        best = min(candidates, key=lambda h: (h.account != prefer, _distance(h.asset, photo)))
        self._matched.add(best.asset.id)
        return best

    def lists(self, account: str) -> bool:
        """Whether the assets of `account` were listed."""
        return account in self._accounts

    def holds(self, asset_id: str) -> bool:
        """Whether an account lists the asset."""
        return asset_id in self._ids

    def unmatched(self) -> dict[str, int]:
        held = {h.asset.id: h.account for found in self._by_size.values() for h in found}
        held |= {h.asset.id: h.account for found in self._by_name.values() for h in found}
        extra = dict.fromkeys(self._accounts, 0)
        for asset, account in held.items():
            if asset not in self._matched:
                extra[account] += 1
        return {account: count for account, count in extra.items() if count}


def _gone(state: ImportState, index: _Index) -> bool:
    """Whether the original a pass imported is gone from what Immich lists.

    Only when no account lists the asset it became, its owner's assets being listed. One adopted
    on another photo's asset, one whose account is no longer configured, and one the tool trashed
    that Photos brought back stay missing.
    """
    original = state.files.get(Role.ORIGINAL)
    return (
        original is not None
        and state.trashed_at is None
        and index.lists(state.owner)
        and not index.holds(original)
    )


def _files(photo: Photo) -> tuple[Role, ...]:
    return tuple(resource.role for resource in photo.resources)


def _named(asset: Asset, photo: Photo, resource: Resource) -> bool:
    """Whether the asset's name is the file's, or starts as its photo's original does."""
    name = _stem(asset.filename)
    return name == _stem(resource.filename) or name.startswith(_stem(photo.filename))


def _stem(filename: str) -> str:
    return PurePath(_comparable(filename)).stem


def _comparable(filename: str) -> str:
    """A name as other tools keep it: no accent, no symbol beyond ASCII, any case (F25)."""
    ascii_only = unicodedata.normalize("NFD", filename).encode("ascii", "ignore").decode()
    return ascii_only.casefold()


def _distance(asset: Asset, photo: Photo) -> float:
    return abs((asset.taken_at - photo.taken_at).total_seconds())
