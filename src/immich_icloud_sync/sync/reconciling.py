"""`reconcile`: iCloud's photos against Immich's assets, without downloading a file.

It tells which photos Immich holds, in which account, and which it lacks. Adopting what it found
records those photos as imported, so that passes follow them from there without a copy.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime

from immich_icloud_sync.icloud.model import PhotoKey
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.rules.imports import PlannedImport, Skipped
from immich_icloud_sync.rules.reconcile import Reconciliation, reconcile
from immich_icloud_sync.state.records import ImportState
from immich_icloud_sync.state.store import StateStore


def compare(
    photos: Sequence[PlannedImport | Skipped],
    immich: Mapping[str, ImmichClient],
    state: StateStore,
) -> Reconciliation:
    """Compare the photos a full read gave, with what a pass would do with each, with the assets
    of every account and with what passes imported."""
    assets = {account: list(c.assets()) for account, c in immich.items()}
    return reconcile(photos, assets, state.all_imports())


def adopt(
    result: Reconciliation,
    state: StateStore,
    *,
    target: str | None,
    now: Callable[[], datetime],
) -> int:
    """Record the photos found as imported, in the account that holds them; how many there are.

    A photo the state knows already is left as it is, unless its very files are in another account
    than the state says: a partner's, which earlier versions could mix up. A file Immich lacks is
    added by the next pass. A Shared Library photo counts as published, so that one taken out of
    the target stays out. No flag counts as applied: the next pass applies Photos' favourites,
    adding them and never removing one Immich has, and locks the photos hidden in Photos.
    """
    known = state.all_imports()
    with state.batch():  # tens of thousands of photos: one write to disk, not one each
        return _adopt(result, state, known, target=target, now=now)


def _adopt(
    result: Reconciliation,
    state: StateStore,
    known: Mapping[PhotoKey, ImportState],
    *,
    target: str | None,
    now: Callable[[], datetime],
) -> int:
    adopted = 0
    for found in result.found:
        photo = found.photo
        if photo.key in known:
            recorded = known[photo.key]
            if recorded.files == found.files and recorded.owner != found.owner:
                state.change_owner(photo.key, found.owner)
                adopted += 1
            continue
        state.start_import(
            photo.key,
            owner=found.owner,
            favorite=False,
            hidden=False,
            filename=photo.filename,
            taken_at=photo.taken_at,
        )
        for role, asset in found.files.items():
            fingerprint = photo.resource(role).fingerprint
            state.record_file(photo.key, role, asset_id=asset, fingerprint=fingerprint)
        state.finish_import(photo.key, at=now())
        if target is not None and photo.key.library.kind == "shared":
            state.mark_published(photo.key.library, [photo.key.record], target)
        adopted += 1
    return adopted
