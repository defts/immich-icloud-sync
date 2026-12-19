"""Passes as text: a summary per library, then one line per photo."""

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime

from immich_icloud_sync import PROGRAM
from immich_icloud_sync.icloud.model import Library, Photo, Role
from immich_icloud_sync.rules.flags import FlagChange
from immich_icloud_sync.rules.imports import Action, PlannedImport
from immich_icloud_sync.rules.reconcile import Found, Gone, Missing, Reconciliation
from immich_icloud_sync.sync.report import AccountPass, LibraryPass

UNITS = ("B", "kB", "MB", "GB", "TB")
type Row = tuple[str, datetime | None, str, str, list[str]]  # word, date, file, what, notes
WIDTH = max(len(word) for word in [*Action, "imported", "restored", "change"])


def render_plans(passes: Sequence[AccountPass]) -> str:
    """What a pass would do: each library's plan, photo by photo."""
    blocks = []
    for account in passes:
        if account.unavailable is not None:
            blocks.append([f"{account.account}: not read, {_why(account)}"])
        for library in account.libraries:
            rows = [_row(item) for item in library.plan.items]
            rows += [
                ("change", *_told(change.photo), flag_changes(change), [])
                for change in library.to_change
            ]
            rows += [
                ("restore", *_told(item.photo), "taken out of Recently Deleted", [])
                for item in library.restore
            ]
            rows += [
                ("trash", t.taken_at, t.filename, "deleted in Photos", []) for t in library.trash
            ]
            rows += [
                ("keep", k.taken_at, k.filename, "deleted in Photos", [k.reason])
                for k in library.kept
            ]
            rows += [
                ("skip", *_told(left.photo), "not uploaded", [left.reason])
                for left in library.plan.skipped
            ]
            unreadable = [f"  unreadable: {reason}" for reason in library.unreadable]
            blocks.append([header(account.account, library), *_table(rows), *unreadable])
    return "\n".join("\n".join(block) + "\n" for block in blocks)


def render_results(passes: Sequence[AccountPass]) -> str:
    """What a pass did, in one line per library."""
    lines = []
    for account in passes:
        for library in account.libraries:
            kind = library.plan.library.kind
            lines.append(f"{account.account}, {kind} library: {', '.join(_results(library))}")
        if account.unavailable is not None:
            state = "stopped" if account.libraries else "not read"
            lines.append(f"{account.account}: {state}, {_why(account)}")
    if any(library.brake for account in passes for library in account.libraries):
        lines.append(
            f"Deletions are held by the brake: accept them with `{PROGRAM} accept-deletions`"
        )
    return "".join(f"{text}\n" for text in lines)


def _results(library: LibraryPass) -> list[str]:
    again = len({photo.key for photo, _ in library.failed}) - len(library.given_up)
    counts = [
        (library.changed, "changed"),
        (library.restored, "restored"),
        (library.trashed, "trashed"),
        (sum(1 for kept in library.kept if kept.by_brake), "deletions held by the brake"),
        (library.published, "published"),
        (library.unpublished, "not published, tried again at the next pass"),
        (again, "failed, tried again at the next pass"),
        (len(library.given_up), "failed again, left for the next full read"),
        (len(library.unreadable), "unreadable"),
    ]
    return [f"{library.imported} imported"] + [f"{n} {what}" for n, what in counts if n]


def render_reconciliation(result: Reconciliation) -> str:
    """What `reconcile` found, library by library, then the assets without a photo."""
    libraries: dict[Library, tuple[list[Found], list[Missing], list[Gone]]] = {}
    for held in result.found:
        libraries.setdefault(held.photo.key.library, ([], [], []))[0].append(held)
    for lacking in result.missing:
        libraries.setdefault(lacking.photo.key.library, ([], [], []))[1].append(lacking)
    for left in result.gone:
        libraries.setdefault(left.photo.key.library, ([], [], []))[2].append(left)
    blocks = []
    for library in sorted(libraries, key=lambda lib: (lib.kind != "personal", lib.name)):
        found, all_missing, gone = libraries[library]
        missing = [item for item in all_missing if item.left_out is None]
        left_out = Counter(item.left_out for item in all_missing if item.left_out is not None)
        found.sort(key=lambda item: item.photo.taken_at, reverse=True)
        partial = [item for item in found if item.lacking]
        trashed = [item for item in found if item.trashed]
        elsewhere = [item for item in found if item.expected is not None]
        deleted = [item for item in gone if not item.locked]
        locked = len(gone) - len(deleted)
        name = (
            f"{library.name}, personal library" if library.kind == "personal" else "shared library"
        )
        parts = [
            f"{len(found) + len(all_missing) + len(gone)} in iCloud",
            f"{len(found)} in Immich",
        ]
        if partial:
            parts.append(f"{len(partial)} without every file")
        if trashed:
            parts.append(f"{len(trashed)} in its trash")
        if deleted:
            parts.append(f"{len(deleted)} deleted in Immich")
        if locked:
            parts.append(f"{locked} in the locked folder")
        if elsewhere:
            parts.append(f"{len(elsewhere)} held by another account than a pass would choose")
        parts.append(f"{len(missing)} missing")
        if left_out:
            reasons = ", ".join(f"{count} {why}" for why, count in left_out.most_common())
            parts.append(f"{left_out.total()} a pass leaves out ({reasons})")
        rows: list[Row] = [_missing(item) for item in missing]
        rows += [
            ("partial", *_told(item.photo), _labels(item.lacking), ["added by a pass once adopted"])
            for item in partial
        ]
        rows += [
            ("trashed", *_told(item.photo), "in Immich's trash", ["stays there once adopted"])
            for item in trashed
        ]
        rows += [
            ("deleted", *_told(item.photo), "from Immich", ["a pass leaves it out"])
            for item in deleted
        ]
        rows += [
            (
                "owner",
                *_told(item.photo),
                f"held by {item.owner}",
                [f"a pass would choose {item.expected}"],
            )
            for item in elsewhere
        ]
        blocks.append([f"{name}: {', '.join(parts)}", *_table(rows)])
    if result.extra:
        extra = ", ".join(f"{account} {count}" for account, count in result.extra.items())
        blocks.append([f"In Immich without a photo in iCloud: {extra}"])
    return "\n".join("\n".join(block) + "\n" for block in blocks)


def _missing(item: Missing) -> Row:
    roles = [resource.role for resource in item.photo.resources]
    return ("missing", *_told(item.photo), _labels(roles), [f"for {item.owner}"])


def _labels(roles: Iterable[Role]) -> str:
    return ", ".join(role.label for role in roles)


def header(account: str, library: LibraryPass) -> str:
    plan = library.plan
    actions = Counter(item.action for item in plan.items)
    parts = [f"{actions[action]} to {action}" for action in Action if actions[action]]
    if library.to_change:
        parts.append(f"{len(library.to_change)} to change")
    if library.restore:
        parts.append(f"{len(library.restore)} to restore")
    if library.trash:
        parts.append(f"{len(library.trash)} to trash")
    if plan.skipped:
        parts.append(f"{len(plan.skipped)} skipped")
    if plan.up_to_date:
        parts.append(f"{plan.up_to_date} up to date")
    if plan.size:
        parts.append(f"{human_size(plan.size)} to upload")
    return f"{account}, {plan.library.kind} library: {', '.join(parts) or 'nothing to do'}"


def progress(word: str, photo: Photo, detail: str) -> str:
    """One photo as a pass goes: what became of it, when it was taken, its file."""
    return line(word, photo.taken_at, photo.filename, detail)


def line(word: str, taken_at: datetime | None, filename: str, detail: str) -> str:
    return f"  {word:<{WIDTH}}  {_when(taken_at)}  {filename}  {detail}".rstrip()


def _when(taken_at: datetime | None) -> str:
    return f"{taken_at:%Y-%m-%d %H:%M}" if taken_at else " " * 16


def flag_changes(change: FlagChange) -> str:
    """What a change of flags does, in words."""
    parts = []
    if change.favorite is not None:
        parts.append("favourite" if change.favorite else "no longer favourite")
    if change.lock:
        parts.append("hidden: to the locked folder")
    if change.stays_locked:
        parts.append("shown again in Photos: stays in the locked folder")
    return ", ".join(parts)


def files(item: PlannedImport) -> str:
    if item.action is Action.REEDIT:
        return "edited again in Photos: the new edit on top"
    if item.action is Action.REVERT:
        return "edit undone in Photos: the original on top"
    return ", ".join(role.label for role in item.uploads) or "files already uploaded"


def human_size(count: int) -> str:
    """In decimal units, as file managers show sizes."""
    exponent = min((len(str(count)) - 1) // 3, len(UNITS) - 1)
    if exponent == 0:
        return f"{count} B"
    return f"{count / 1000**exponent:.1f} {UNITS[exponent]}"


def _why(account: AccountPass) -> str:
    if account.sign_in:
        return f"{account.unavailable}: sign in with `{PROGRAM} auth {account.account}`"
    return str(account.unavailable)


def _told(photo: Photo) -> tuple[datetime, str]:
    return photo.taken_at, photo.filename


def _row(item: PlannedImport) -> Row:
    notes = [f"to {item.owner}"] if item.photo.key.library.kind == "shared" else []
    if item.photo.favorite:
        notes.append("favourite")
    if item.locked:
        notes.append("locked folder")
    return (item.action, *_told(item.photo), files(item), notes)


def _table(rows: Iterable[Row]) -> list[str]:
    rows = list(rows)
    names = max((len(filename) for _, _, filename, _, _ in rows), default=0)
    width = max((len(text) for _, _, _, text, _ in rows), default=0)
    return [
        (
            f"  {word:<{WIDTH}}  {_when(taken_at)}  "
            f"{filename:<{names}}  {text:<{width}}  {', '.join(notes)}"
        ).rstrip()
        for word, taken_at, filename, text, notes in rows
    ]
