"""One pass: each account's personal library, then the Shared Library, read, planned and imported.

The Shared Library is read once, through the first member that sees it (design F14); each of its
photos goes to its owner (D6), and is then published to the destination (D7).
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from immich_icloud_sync.config.model import Account
from immich_icloud_sync.icloud.model import Library, Photo
from immich_icloud_sync.icloud.port import ICloudPhotos, ICloudUnavailable, SignInNeeded
from immich_icloud_sync.immich.client import ImmichClient
from immich_icloud_sync.immich.models import Destination
from immich_icloud_sync.rules.deletions import (
    DeletionPlan,
    to_restore,
)
from immich_icloud_sync.rules.flags import plan_flags
from immich_icloud_sync.rules.imports import ImportPlan, PlannedImport, Skipped, plan_imports
from immich_icloud_sync.rules.owners import NoOwner, Owners
from immich_icloud_sync.state.records import ImportState
from immich_icloud_sync.state.store import StateStore
from immich_icloud_sync.sync.apply import Importer
from immich_icloud_sync.sync.deleting import plan_pass_deletions, trash_photos
from immich_icloud_sync.sync.options import Options
from immich_icloud_sync.sync.publishing import publish_photos
from immich_icloud_sync.sync.render import header
from immich_icloud_sync.sync.report import AccountPass, LibraryPass
from immich_icloud_sync.sync.steps import (
    Tell,
    change_flags,
    count_failures,
    import_photos,
    reachable,
    restore_photos,
)

type Connect = Callable[[Account], ICloudPhotos]


@dataclass
class _Account:
    """An account as a pass goes: its iCloud, its libraries, what became of them."""

    name: str
    icloud: ICloudPhotos | None = None
    libraries: list[Library] = field(default_factory=list)
    done: list[LibraryPass] = field(default_factory=list)
    unavailable: ICloudUnavailable | None = None

    def report(self) -> AccountPass:
        why = self.unavailable
        return AccountPass(
            self.name,
            tuple(self.done),
            str(why) if why else None,
            sign_in=isinstance(why, SignInNeeded),
        )


def plan_pass(
    accounts: Sequence[Account],
    connect: Connect,
    state: StateStore,
    options: Options,
    now: Callable[[], datetime],
) -> list[AccountPass]:
    """Read and plan each library; nothing is changed but `state`, a copy in a dry run."""
    names = {account.name for account in accounts}

    def planned(
        account: _Account, icloud: ICloudPhotos, library: Library, owner: str | Owners
    ) -> None:
        planned = _plan(icloud, library, state, options, owner, now=now)
        account.done.append(reachable(planned, names))

    def deletions(seen: list[_Account]) -> None:
        plan = _deletions(seen, state, options, now, names)
        if plan is not None:
            _attach(seen, plan, trashed={})

    return _each_library(accounts, connect, state, options, act=planned, finish=deletions)


def run_pass(
    accounts: Sequence[Account],
    connect: Connect,
    *,
    immich: Mapping[str, ImmichClient],
    state: StateStore,
    workdir: Path,
    options: Options,
    destinations: Mapping[str, Destination],
    now: Callable[[], datetime],
    tell: Tell,
) -> list[AccountPass]:
    """Import each library, telling each photo as it is done, then publish shared photos.

    A library's cursor moves on only when every planned photo is done and none waits: a photo
    that failed comes again at the next pass, up to ATTEMPTS passes in a row; then it no longer
    holds its library, and waits for a full read, which plans every photo again. An account whose
    session fails is left where it stopped; an unreachable Immich stops the pass, which the next
    one resumes.
    """
    names = {account.name for account in accounts}

    def imported(
        account: _Account, icloud: ICloudPhotos, library: Library, owner: str | Owners
    ) -> None:
        planned = reachable(_plan(icloud, library, state, options, owner, now=now), names)
        tell(header(account.name, planned))
        importer = Importer(icloud=icloud, immich=immich, state=state, workdir=workdir, now=now)
        done = change_flags(import_photos(planned, importer, tell), immich, state, tell)
        done = count_failures(restore_photos(done, immich, state, tell), state, now)
        account.done.append(done)
        if done.settled:
            state.save_cursor(library, planned.cursor, at=now())
        if library.kind == "shared" and options.target.kind != "none":
            published, unpublished = publish_photos(
                library,
                state=state,
                immich=immich,
                destinations=destinations,
                target=options.target,
                now=now,
                tell=tell,
            )
            account.done[-1] = replace(done, published=published, unpublished=unpublished)

    def deletions(seen: list[_Account]) -> None:
        plan = _deletions(seen, state, options, now, names)
        if plan is not None:
            _attach(seen, plan, trashed=trash_photos(plan, immich, state, now, tell))

    return _each_library(accounts, connect, state, options, act=imported, finish=deletions)


def read_pass(
    accounts: Sequence[Account],
    connect: Connect,
    state: StateStore,
    options: Options,
    *,
    tell: Tell,
) -> tuple[list[PlannedImport | Skipped], list[AccountPass]]:
    """Read every photo of every library in full, telling each library as it is read and the
    records it cannot read, and say what a pass would do with each photo were it new: import it
    for an account, or leave it out. Nothing is changed but who each account is in iCloud."""
    photos: list[PlannedImport | Skipped] = []

    def read(
        account: _Account,
        icloud: ICloudPhotos,
        library: Library,
        owner: str | Owners,
    ) -> None:
        changes = icloud.changes(library, None)
        listed = changes.photos
        tell(f"{account.name}, {library.kind} library read: {len(listed)} in iCloud")
        for reason in changes.unreadable:
            tell(f"  unreadable: {reason}")
        plan = _plan_imports(library, listed, {}, state=state, options=options, owner=owner)
        decided: list[PlannedImport | Skipped] = [*plan.items, *plan.skipped]
        photos.extend(decided)
        planned = {item.photo.key for item in decided}
        photos.extend(Skipped(p, "older than import.since") for p in listed if p.key not in planned)

    passes = _each_library(accounts, connect, state, options, act=read, finish=lambda _: None)
    return photos, passes


def _each_library(
    accounts: Sequence[Account],
    connect: Connect,
    state: StateStore,
    options: Options,
    *,
    act: Callable[[_Account, ICloudPhotos, Library, str | Owners], None],
    finish: Callable[[list[_Account]], None],
) -> list[AccountPass]:
    """Act on each account's personal library, then on the Shared Library through one member,
    then `finish` with every account."""
    seen = [_Account(account.name) for account in accounts]
    for account, settings in zip(seen, accounts, strict=True):
        try:
            icloud = account.icloud = connect(settings)
            account.libraries = list(icloud.libraries())
            state.remember_contributor(account.name, icloud.contributor())
            for library in account.libraries:
                if library.kind == "personal":
                    act(account, icloud, library, account.name)
        except ICloudUnavailable as unavailable:
            account.unavailable = unavailable
    for reader in seen if options.shared else ():
        shared = [lib for lib in reader.libraries if lib.kind == "shared"]
        if reader.icloud is None or reader.unavailable is not None or not shared:
            continue
        try:
            act(reader, reader.icloud, shared[0], _owners(accounts, state, options))
        except ICloudUnavailable as unavailable:
            reader.unavailable = unavailable
        break
    finish(seen)
    return [account.report() for account in seen]


def _owners(accounts: Sequence[Account], state: StateStore, options: Options) -> Owners:
    names = {account.name for account in accounts}
    contributors = {
        contributor: name for contributor, name in state.contributors().items() if name in names
    }
    return Owners(
        contributors,
        options.owner_rules,
        options.fallback_owner,
        complete={a.name for a in accounts} <= set(contributors.values()),
    )


def _plan(
    icloud: ICloudPhotos,
    library: Library,
    state: StateStore,
    options: Options,
    owner: str | Owners,
    *,
    now: Callable[[], datetime],
) -> LibraryPass:
    changes = icloud.changes(library, None if options.full else state.cursor(library))
    known = state.imports(library)
    plan = _plan_imports(library, changes.photos, known, state=state, options=options, owner=owner)
    flags = tuple(plan_flags(changes.photos, known))
    if options.deletions is not None:
        state.note_deletions(library, [key.record for key in changes.deleted], at=now())
        state.forget_deletions(library, [photo.key.record for photo in changes.photos])
    restore = tuple(to_restore(changes.photos, known))  # trashed while deletions were on, maybe
    return LibraryPass(plan, changes.cursor, changes.unreadable, flags, restore)


def _plan_imports(
    library: Library,
    photos: Sequence[Photo],
    known: Mapping[str, ImportState],
    *,
    state: StateStore,
    options: Options,
    owner: str | Owners,
) -> ImportPlan:
    decide: Callable[..., str | NoOwner] | str = owner.of if isinstance(owner, Owners) else owner
    return plan_imports(
        library,
        photos,
        known,
        owner=decide,
        skip_hidden=options.skip_hidden,
        since=options.since,
        leave_out=options.leave_out,
        imported_files=state.fingerprints() if options.since is not None else (),
    )


def _attach(seen: list[_Account], plan: DeletionPlan, *, trashed: Mapping[Library, int]) -> None:
    """Give each library's pass its share of the deletions."""
    for account in seen:
        account.done = [
            replace(
                done,
                trash=tuple(t for t in plan.trash if t.key.library == done.plan.library),
                kept=tuple(k for k in plan.kept if k.key.library == done.plan.library),
                brake=plan.brake,
                trashed=trashed.get(done.plan.library, 0),
            )
            for done in account.done
        ]


def _deletions(
    seen: list[_Account],
    state: StateStore,
    options: Options,
    now: Callable[[], datetime],
    names: Collection[str],
) -> DeletionPlan | None:
    """The deletions of the libraries this pass read in full, or None when deletions are off.

    A library's pass is kept only once the library was read to the end and its photos done.
    """
    if options.deletions is None:
        return None
    return plan_pass_deletions(
        state,
        options.deletions,
        read={done.plan.library for account in seen for done in account.done},
        names=names,
        now=now,
    )
