"""Trashing the photos deleted in Photos, once every library of a pass is read (design §8)."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from datetime import datetime

from immich_icloud_sync.icloud.model import Library
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.errors import ImmichRefused
from immich_icloud_sync.rules.deletions import (
    BRAKE_PERIOD,
    DeletionPlan,
    DeletionRules,
    Kept,
    plan_deletions,
)
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.render import line
from immich_icloud_sync.sync.steps import Tell


def plan_pass_deletions(
    state: StateStore,
    rules: DeletionRules,
    *,
    read: Collection[Library],
    names: Collection[str],
    now: Callable[[], datetime],
) -> DeletionPlan:
    """The deletions of the libraries a pass read in full (§8.3); those of a library it could not
    read, an account's session expired for instance, wait for a pass that does.

    A photo of an account no longer in the configuration, not in `names`, is kept: there is no
    key to trash it.
    """
    plan = plan_deletions(
        [deletion for deletion in state.pending_deletions() if deletion.key.library in read],
        state.all_imports(),
        rules=rules,
        now=now(),
        trashed_recently=state.trashed_since(now() - BRAKE_PERIOD),
    )
    orphans = [t for t in plan.trash if t.owner not in names]
    if not orphans:
        return plan
    why = "its owner is not an account here"
    kept = (Kept(t.key, why, filename=t.filename, taken_at=t.taken_at) for t in orphans)
    trash = tuple(t for t in plan.trash if t.owner in names)
    return replace(plan, trash=trash, kept=(*plan.kept, *kept))


def trash_photos(
    plan: DeletionPlan,
    immich: Mapping[str, ImmichClient],
    state: StateStore,
    now: Callable[[], datetime],
    tell: Tell,
) -> dict[Library, int]:
    """Move to the trash what the plan says, photo by photo; how many went, by library."""
    trashed: dict[Library, int] = {}
    for item in plan.trash:
        try:
            if item.assets:
                immich[item.owner].trash(list(item.assets))
        except ImmichRefused as error:
            tell(line("failed", item.taken_at, item.filename, str(error)))
            continue
        state.mark_trashed(item.key, at=now())
        trashed[item.key.library] = trashed.get(item.key.library, 0) + 1
        tell(line("trashed", item.taken_at, item.filename, "deleted in Photos"))
    for kept in plan.kept:
        if kept.final:
            state.forget_deletions(kept.key.library, [kept.key.record])
    state.hold_deletions(kept.key for kept in plan.kept if kept.by_brake)
    return trashed
