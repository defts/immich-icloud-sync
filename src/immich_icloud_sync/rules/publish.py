"""Which Shared Library photos to add to the destination (design D7)."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass

from immich_icloud_sync.icloud.model import Role
from immich_icloud_sync.state.records import ImportState


@dataclass(frozen=True)
class ToPublish:
    record: str
    owner: str  # whose key adds it: the destination takes a member's own assets
    asset: str  # the top of the photo's stack


def to_publish(
    imports: Mapping[str, ImportState], *, published: Collection[str]
) -> list[ToPublish]:
    """The imported photos not published yet, by record name.

    A photo is published once: one removed from the destination in Immich is not added again.
    A photo in the locked folder, or in the trash, is never published.
    """
    return [
        ToPublish(record, state.owner, state.files.get(Role.EDITED) or state.files[Role.ORIGINAL])
        for record, state in sorted(imports.items())
        if state.done and not state.locking and state.trashed_at is None and record not in published
    ]
