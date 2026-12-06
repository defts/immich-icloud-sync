"""Carrying out planned imports and flag changes, one photo at a time, so that a pass can stop
anywhere."""

from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from immich_icloud_sync.icloud.model import STILLS, PhotoKey, Role
from immich_icloud_sync.icloud.port import DownloadFailed, ICloudPhotos
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused
from immich_icloud_sync.immich.models import AssetChanges, Upload, Visibility
from immich_icloud_sync.rules.flags import FlagChange
from immich_icloud_sync.rules.imports import Action, PlannedImport
from immich_icloud_sync.rules.metadata import metadata
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.sidecar import sidecar

# A Live Photo's video goes first, for its still to be linked to it at upload.
UPLOAD_ORDER = (Role.LIVE_VIDEO, Role.ORIGINAL, Role.EDITED, Role.ALTERNATE)
BAD_REQUEST = 400


class PhotoFailed(Exception):
    """One photo could not be imported; the next pass tries again from where it stopped."""


class Importer:
    def __init__(
        self,
        *,
        icloud: ICloudPhotos,
        immich: Mapping[str, ImmichClient],
        state: StateStore,
        workdir: Path,
        now: Callable[[], datetime],
    ) -> None:
        self._icloud = icloud
        self._immich = immich
        self._state = state
        self._workdir = workdir
        self._now = now

    def run(self, item: PlannedImport) -> None:
        """Import a photo, recording each step as it is done.

        Raises PhotoFailed when iCloud or Immich turns this photo down. ICloudUnavailable and
        ImmichUnreachable concern every photo, and are left to the caller.
        """
        try:
            self._run(item)
        except (DownloadFailed, ImmichRefused) as error:
            raise PhotoFailed(str(error)) from error

    def _run(self, item: PlannedImport) -> None:
        key = item.photo.key
        client = self._immich[item.owner]
        photo = item.photo
        self._state.start_import(
            key,
            owner=item.owner,
            favorite=photo.favorite,
            hidden=photo.hidden,
            filename=photo.filename,
            taken_at=photo.taken_at,
        )
        assets, old_edits = dict(item.uploaded), item.old_edits
        if item.action in (Action.REEDIT, Action.REVERT):
            self._state.retire_edit(key)  # a pass stopped from here on resumes the import
            old_edits = (*old_edits, assets.pop(Role.EDITED))
        held = False  # a file Immich had already: another tool may have locked it
        for role in UPLOAD_ORDER:
            if role in item.uploads:
                upload = self._upload(client, item, role, assets.get(Role.LIVE_VIDEO))
                assets[role], held = upload.id, held or upload.duplicate
        if Role.LIVE_VIDEO in item.uploads and Role.ORIGINAL in item.uploaded:
            client.link_live_video(assets[Role.ORIGINAL], assets[Role.LIVE_VIDEO])
        stills = [*(assets[role] for role in STILLS if role in assets), *old_edits]
        if item.locked:
            _lock(client, self._state, key, stills, one_by_one=item.locking or held)
        else:
            if item.action is Action.RESUME:
                self._catch_up(client, item)
            if len(stills) > 1:
                client.stack(stills)
        if item.action is Action.RESUME:
            self._state.save_flags(key, favorite=photo.favorite, hidden=photo.hidden)
        self._state.finish_import(key, at=self._now())

    def _catch_up(self, client: ImmichClient, item: PlannedImport) -> None:
        """Give the stills a stopped pass sent the flags the photo has now: it may have been
        hidden then, or had another favourite."""
        earlier = [item.uploaded[role] for role in STILLS if role in item.uploaded]
        if earlier:
            changes = AssetChanges(favorite=item.photo.favorite, visibility=Visibility.TIMELINE)
            client.update(earlier, changes)

    def _upload(
        self, client: ImmichClient, item: PlannedImport, role: Role, live_video: str | None
    ) -> Upload:
        photo = item.photo
        resource = photo.resource(role)
        path = self._workdir / f"{uuid4().hex}.part"
        try:
            self._icloud.download(photo, role, path)
            visibility = (
                Visibility.HIDDEN if role is Role.LIVE_VIDEO or item.locked else Visibility.TIMELINE
            )
            still = role is not Role.LIVE_VIDEO
            upload = client.upload(
                path,
                filename=resource.filename,
                taken_at=photo.taken_at,
                visibility=visibility,
                favorite=photo.favorite and still,
                live_video=live_video if role is Role.ORIGINAL else None,
                sidecar=sidecar(metadata(photo)) if still else None,
            )
        finally:
            path.unlink(missing_ok=True)
        if upload.duplicate and self._state.in_trash(upload.id):
            client.restore([upload.id])  # a file trashed for a photo deleted, back with a new one
        self._state.record_file(
            photo.key, role, asset_id=upload.id, fingerprint=resource.fingerprint
        )
        return upload


def set_flags(change: FlagChange, *, immich: Mapping[str, ImmichClient], state: StateStore) -> None:
    """Apply what changed in Photos, then record the photo's flags.

    Raises PhotoFailed when Immich turns the change down; the next pass tries again.
    """
    client, key = immich[change.owner], change.photo.key
    try:
        if change.favorite is not None:
            client.update(list(change.stills), AssetChanges(favorite=change.favorite))
        if change.lock:
            _lock(client, state, key, list(change.stills), one_by_one=change.resume)
    except ImmichRefused as error:
        raise PhotoFailed(str(error)) from error
    state.save_flags(key, favorite=change.photo.favorite, hidden=change.photo.hidden)


def _lock(
    client: ImmichClient, state: StateStore, key: PhotoKey, stills: list[str], *, one_by_one: bool
) -> None:
    """Move the stills to the locked folder, which has no stacks.

    Once locked, an asset is out of reach of the API key, and Immich refuses a request that names
    it. The first time, one request locks them all. When some may be there already, the lock
    asked for again or a file Immich had, each still is asked for on its own, and a refusal means
    it is there already.
    """
    locked = AssetChanges(visibility=Visibility.LOCKED)
    state.start_locking(key)
    if not one_by_one:
        client.update(stills, locked)
        return
    for asset in stills:
        try:
            client.update([asset], locked)
        except ImmichRefused as refused:
            if refused.status != BAD_REQUEST:
                raise
