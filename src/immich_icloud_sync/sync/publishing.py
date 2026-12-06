"""Publishing Shared Library photos to the target, each by its owner's key (design D7)."""

from collections.abc import Callable, Mapping
from datetime import datetime

from immich_icloud_sync.config.model import Target
from immich_icloud_sync.icloud.model import Library, PhotoKey
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused
from immich_icloud_sync.immich.models import Destination
from immich_icloud_sync.rules.publish import to_publish
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.steps import ATTEMPTS, Tell


def publish_photos(
    library: Library,
    *,
    state: StateStore,
    immich: Mapping[str, ImmichClient],
    destinations: Mapping[str, Destination],
    target: Target,
    now: Callable[[], datetime],
    tell: Tell,
) -> tuple[int, int]:
    """Publish the photos imported and not published yet, each owner its own.

    Returns how many were published, and how many refused. A photo the destination keeps
    refusing, ATTEMPTS passes in a row, is given up: it counts as published, never asked again.
    """
    imports = state.imports(library)
    pending = to_publish(imports, published=state.published(library, str(target)))
    by_owner: dict[str, list[tuple[str, str]]] = {}
    for item in pending:
        if item.owner in destinations:  # an account no longer configured has no key
            by_owner.setdefault(item.owner, []).append((item.record, item.asset))
    count, unpublished = 0, 0
    for owner, photos in by_owner.items():
        try:
            refused = immich[owner].publish(destinations[owner], [asset for _, asset in photos])
        except ImmichRefused as error:
            tell(f"  not published, tried again at the next pass: {error}")
            unpublished += len(photos)
            continue
        done = [record for record, asset in photos if asset not in refused]
        for record, asset in photos:
            if asset not in refused:
                continue
            name, why = imports[record].filename or record, refused[asset]
            if state.note_failure(PhotoKey(library, record), why, at=now()) >= ATTEMPTS:
                done.append(record)
                tell(f"  {name}: refused by {target} again ({why}), given up")
            else:
                unpublished += 1
                tell(f"  {name}: refused by {target} ({why}), tried again at the next pass")
        state.mark_published(library, done, str(target))
        count += len(photos) - len(refused)
    if count:
        tell(f"  published {count} photos to {target}")
    return count, unpublished
