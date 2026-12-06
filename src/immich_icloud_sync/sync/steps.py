"""The steps of a library's pass after its plan: imports, flag changes, restores, failures."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from datetime import datetime

from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused
from immich_icloud_sync.rules.imports import Skipped
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.apply import Importer, PhotoFailed, set_flags
from immich_icloud_sync.sync.render import files, flag_changes, progress
from immich_icloud_sync.sync.report import LibraryPass

type Tell = Callable[[str], None]

ATTEMPTS = 3  # passes in a row a photo can fail before it no longer holds its library


def reachable(planned: LibraryPass, names: Collection[str]) -> LibraryPass:
    """Leave out what belongs to an account no longer in the configuration: it has no key."""
    plan = planned.plan
    gone = [item for item in plan.items if item.owner not in names]
    owners = {c.owner for c in planned.flags} | {r.owner for r in planned.restore}
    if not gone and owners <= set(names):
        return planned
    skipped = [
        Skipped(item.photo, f"its owner, {item.owner}, is not an account here") for item in gone
    ]
    return replace(
        planned,
        plan=replace(
            plan,
            items=tuple(item for item in plan.items if item.owner in names),
            skipped=(*plan.skipped, *skipped),
        ),
        flags=tuple(change for change in planned.flags if change.owner in names),
        restore=tuple(item for item in planned.restore if item.owner in names),
    )


def import_photos(planned: LibraryPass, importer: Importer, tell: Tell) -> LibraryPass:
    shared = planned.plan.library.kind == "shared"
    imported, failed = 0, []
    for item in planned.plan.items:
        try:
            importer.run(item)
        except PhotoFailed as error:
            failed.append((item.photo, str(error)))
            tell(progress("failed", item.photo, str(error)))
        else:
            imported += 1
            detail = files(item) + (f", to {item.owner}" if shared else "")
            tell(progress("imported", item.photo, detail))
    for reason in planned.unreadable:
        tell(f"  unreadable: {reason}")
    return replace(planned, imported=imported, failed=tuple(failed))


def change_flags(
    planned: LibraryPass, immich: Mapping[str, ImmichClient], state: StateStore, tell: Tell
) -> LibraryPass:
    """Apply the flags changed in Photos, photo by photo; a refusal is tried again next pass."""
    changed, failed = 0, list(planned.failed)
    for change in planned.flags:
        try:
            set_flags(change, immich=immich, state=state)
        except PhotoFailed as error:
            failed.append((change.photo, str(error)))
            tell(progress("failed", change.photo, str(error)))
            continue
        if change.visible:
            changed += 1
            tell(progress("changed", change.photo, flag_changes(change)))
    return replace(planned, changed=changed, failed=tuple(failed))


def restore_photos(
    planned: LibraryPass, immich: Mapping[str, ImmichClient], state: StateStore, tell: Tell
) -> LibraryPass:
    """Take out of the trash the photos taken out of Recently Deleted."""
    restored, failed = 0, list(planned.failed)
    for item in planned.restore:
        try:
            immich[item.owner].restore(list(item.assets))
        except ImmichRefused as error:
            failed.append((item.photo, str(error)))
            tell(progress("failed", item.photo, str(error)))
            continue
        state.mark_restored(item.photo.key)
        restored += 1
        tell(progress("restored", item.photo, "taken out of Recently Deleted"))
    return replace(planned, restored=restored, failed=tuple(failed))


def count_failures(
    done: LibraryPass, state: StateStore, now: Callable[[], datetime]
) -> LibraryPass:
    """Count the passes in a row each photo failed, and give up on those that failed too often."""
    failed = dict(done.failed)  # a photo that failed twice in a pass counts once
    tried = [item.photo for item in done.plan.items]
    tried += [change.photo for change in done.flags] + [item.photo for item in done.restore]
    state.clear_failures(done.plan.library, {p.key.record for p in tried if p not in failed})
    given_up = tuple(
        photo
        for photo, why in failed.items()
        if state.note_failure(photo.key, why, at=now()) >= ATTEMPTS
    )
    return replace(done, given_up=given_up)
