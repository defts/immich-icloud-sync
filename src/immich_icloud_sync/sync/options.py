"""What a pass does, as the configuration says."""

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from immich_icloud_sync.config.model import NOWHERE, Config, OwnerRule, Target
from immich_icloud_sync.config.since import start_of
from immich_icloud_sync.icloud.model import Role
from immich_icloud_sync.rules.deletions import DeletionRules


@dataclass(frozen=True)
class Options:
    skip_hidden: bool
    since: date | None  # new photos taken before this day are left out
    full: bool  # read every photo, whatever the cursors say
    owner_rules: tuple[OwnerRule, ...] = ()
    fallback_owner: str | None = None
    target: Target = NOWHERE
    shared: bool = True  # whether the Shared Library is read
    leave_out: tuple[Role | Literal["video"], ...] = ()  # see `plan_imports`
    deletions: DeletionRules | None = None  # None leaves photos deleted in Photos in Immich


def options_from(config: Config, today: date, *, full: bool) -> Options:
    """The options of a pass, as the configuration says; `today` dates an age in `since`."""
    since = config.imports.since
    return Options(
        skip_hidden=config.hidden.mode == "skip",
        since=start_of(since, today) if since is not None else None,
        full=full,
        owner_rules=config.owner_rules,
        fallback_owner=config.shared_library.fallback_owner,
        target=config.shared_library.target,
        shared=config.shared_library.enabled,
        leave_out=_left_out(config),
        deletions=_deletion_rules(config),
    )


def _deletion_rules(config: Config) -> DeletionRules | None:
    chosen = config.deletions
    if chosen.mode == "off":
        return None
    return DeletionRules(
        window=timedelta(days=chosen.window_days),
        brake=chosen.brake,
        personal_delay=chosen.personal_delay,
    )


def _left_out(config: Config) -> tuple[Role | Literal["video"], ...]:
    chosen = config.imports
    left: list[Role | Literal["video"]] = [] if chosen.videos else ["video"]
    if not chosen.live_photo_videos:
        left.append(Role.LIVE_VIDEO)
    if not chosen.edited_versions:
        left.append(Role.EDITED)
    return tuple(left)
