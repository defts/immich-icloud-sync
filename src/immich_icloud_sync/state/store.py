"""What the tool remembers between passes, in one SQLite file."""

import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from immich_icloud_sync.icloud.model import Library, PhotoKey, Role
from immich_icloud_sync.state.errors import StateError
from immich_icloud_sync.state.migrations import MIGRATIONS, migrate, schema_version
from immich_icloud_sync.state.records import ImportState, PendingDeletion, RunRecord

RUNS_KEPT = 100


class StateStore:
    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    @classmethod
    def open(cls, path: Path) -> Self:
        """The state file, created and migrated as needed."""
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(_prepared(sqlite3.connect(path, autocommit=True), path))

    @classmethod
    def reader(cls, path: Path) -> Self:
        """The state file, read-only: what `status` and the API show while a pass writes."""
        if not path.exists():
            raise StateError(f"{path} does not exist: no pass has run yet")
        db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, autocommit=True)
        try:
            known = schema_version(db)
        except sqlite3.DatabaseError as error:
            db.close()
            raise StateError(f"{path}: {error}") from error
        if known != len(MIGRATIONS):
            db.close()
            raise StateError(f"{path}: schema {known}, this version reads {len(MIGRATIONS)}")
        return cls(db)

    @classmethod
    def snapshot(cls, path: Path) -> Self:
        """An in-memory copy of the state file: a dry run reads it and writes nothing to disk."""
        memory = sqlite3.connect(":memory:", autocommit=True)
        if path.exists():
            source = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
            try:
                source.backup(memory)
            except sqlite3.DatabaseError as error:
                memory.close()
                raise StateError(f"{path}: {error}") from error
            finally:
                source.close()
        return cls(_prepared(memory, path))

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Make the writes inside one transaction: all of them or none, in one write to disk."""
        self._db.execute("BEGIN")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def imports(self, library: Library) -> dict[str, ImportState]:
        """Every photo of `library` whose import has started, by record name."""
        where = (str(library),)
        rows = self._db.execute(
            "SELECT record, owner, imported_at, locking, favorite, hidden, trashed_at, filename, "
            "taken_at FROM photo WHERE library = ?",
            where,
        ).fetchall()
        files: dict[str, dict[Role, str]] = {}
        fingerprints: dict[str, dict[Role, str]] = {}
        for record, role, asset_id, fingerprint in self._db.execute(
            "SELECT record, role, asset_id, fingerprint FROM photo_file WHERE library = ?", where
        ):
            files.setdefault(record, {})[Role(role)] = asset_id
            fingerprints.setdefault(record, {})[Role(role)] = fingerprint
        old_edits: dict[str, list[str]] = {}
        for record, asset_id in self._db.execute(
            "SELECT record, asset_id FROM old_edit WHERE library = ? ORDER BY rowid", where
        ):
            old_edits.setdefault(record, []).append(asset_id)
        return {
            record: ImportState(
                owner=owner,
                files=files.get(record, {}),
                imported_at=datetime.fromisoformat(at) if at else None,
                locking=bool(locking),
                favorite=bool(favorite),
                hidden=bool(hidden),
                trashed_at=datetime.fromisoformat(trashed) if trashed else None,
                filename=filename,
                taken_at=datetime.fromisoformat(taken) if taken else None,
                fingerprints=fingerprints.get(record, {}),
                old_edits=tuple(old_edits.get(record, ())),
            )
            for record, owner, at, locking, favorite, hidden, trashed, filename, taken in rows
        }

    def all_imports(self) -> dict[PhotoKey, ImportState]:
        """Every photo whose import has started, in every library."""
        libraries = [
            Library.parse(name)
            for (name,) in self._db.execute("SELECT DISTINCT library FROM photo")
        ]
        return {
            PhotoKey(library, record): state
            for library in libraries
            for record, state in self.imports(library).items()
        }

    def start_import(
        self,
        key: PhotoKey,
        *,
        owner: str,
        favorite: bool = False,
        hidden: bool = False,
        filename: str = "",
        taken_at: datetime | None = None,
    ) -> None:
        """Record who a photo goes to, its flags, its file and date, before its first upload.

        A retry keeps what the first attempt recorded.
        """
        taken = taken_at.isoformat() if taken_at else None
        self._db.execute(
            "INSERT INTO photo (library, record, owner, favorite, hidden, filename, taken_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (str(key.library), key.record, owner, int(favorite), int(hidden), filename, taken),
        )

    def change_owner(self, key: PhotoKey, owner: str) -> None:
        """Record that a photo's files are in another account than the state said."""
        self._update(key, "owner = ?", owner)

    def save_flags(self, key: PhotoKey, *, favorite: bool, hidden: bool) -> None:
        """Record the flags a photo has in Photos, once they are applied."""
        self._update(key, "favorite = ?, hidden = ?", str(int(favorite)), str(int(hidden)))

    def record_file(self, key: PhotoKey, role: Role, *, asset_id: str, fingerprint: str) -> None:
        self._db.execute(
            "INSERT INTO photo_file (library, record, role, asset_id, fingerprint) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (library, record, role) "
            "DO UPDATE SET asset_id = excluded.asset_id, fingerprint = excluded.fingerprint",
            (str(key.library), key.record, role.value, asset_id, fingerprint),
        )

    def retire_edit(self, key: PhotoKey) -> None:
        """Keep the photo's edit as an old one, and reopen its import: a new edit, or none, takes
        its place on top of the stack before the import is finished again."""
        self._db.execute(
            "INSERT INTO old_edit (library, record, asset_id) "
            "SELECT library, record, asset_id FROM photo_file "
            "WHERE library = ? AND record = ? AND role = ? ON CONFLICT DO NOTHING",
            (str(key.library), key.record, Role.EDITED.value),
        )
        self._db.execute(
            "DELETE FROM photo_file WHERE library = ? AND record = ? AND role = ?",
            (str(key.library), key.record, Role.EDITED.value),
        )
        self._update(key, "imported_at = NULL")

    def start_locking(self, key: PhotoKey) -> None:
        """Remember, before asking Immich, that a photo's files go to the locked folder.

        Once locked, they are out of reach of an API key: a pass that resumes the import then only
        asks again for the lock.
        """
        self._update(key, "locking = 1")

    def finish_import(self, key: PhotoKey, *, at: datetime) -> None:
        self._update(key, "imported_at = ?", at.astimezone(UTC).isoformat())

    def cursor(self, library: Library) -> str | None:
        """Where the next read of `library` starts; None before its first full read."""
        row = self._db.execute(
            "SELECT token FROM cursor WHERE library = ?", (str(library),)
        ).fetchone()
        return str(row[0]) if row else None

    def fingerprints(self) -> set[str]:
        """The fingerprints of every file imported, in every library."""
        return {str(f) for (f,) in self._db.execute("SELECT DISTINCT fingerprint FROM photo_file")}

    def read_at(self) -> dict[str, datetime]:
        """When each library was last read to the end, by its name: personal:<account>…"""
        return {
            str(library): datetime.fromisoformat(at)
            for library, at in self._db.execute("SELECT library, read_at FROM cursor")
        }

    def save_cursor(self, library: Library, token: str, *, at: datetime) -> None:
        self._db.execute(
            "INSERT INTO cursor (library, token, read_at) VALUES (?, ?, ?) ON CONFLICT (library) "
            "DO UPDATE SET token = excluded.token, read_at = excluded.read_at",
            (str(library), token, at.astimezone(UTC).isoformat()),
        )

    def remember_contributor(self, account: str, contributor: str) -> None:
        """Keep an account's iCloud id, to tell its photos even while its session is expired."""
        self._db.execute(
            "INSERT INTO account (name, contributor) VALUES (?, ?) "
            "ON CONFLICT (name) DO UPDATE SET contributor = excluded.contributor",
            (account, contributor),
        )

    def contributors(self) -> dict[str, str]:
        """`{iCloud id: account name}` of every account seen so far."""
        return {
            str(contributor): str(name)
            for name, contributor in self._db.execute("SELECT name, contributor FROM account")
        }

    def published(self, library: Library, target: str) -> set[str]:
        """The records of `library` already published to `target`."""
        rows = self._db.execute(
            "SELECT record FROM published WHERE library = ? AND target = ?", (str(library), target)
        )
        return {str(record) for (record,) in rows}

    def mark_published(self, library: Library, records: Iterable[str], target: str) -> None:
        self._db.executemany(
            "INSERT INTO published (library, record, target) VALUES (?, ?, ?) "
            "ON CONFLICT DO NOTHING",
            [(str(library), record, target) for record in records],
        )

    def start_run(self, *, full: bool, reason: str, at: datetime) -> int:
        cursor = self._db.execute(
            "INSERT INTO run (started_at, full, reason) VALUES (?, ?, ?)",
            (at.astimezone(UTC).isoformat(), int(full), reason),
        )
        return int(cursor.lastrowid or 0)

    def finish_run(
        self, run: int, *, outcome: str, summary: Mapping[str, Any], at: datetime
    ) -> None:
        """Record how a pass ended, and keep the last passes only."""
        self._db.execute(
            "UPDATE run SET finished_at = ?, outcome = ?, summary = ? WHERE id = ?",
            (at.astimezone(UTC).isoformat(), outcome, json.dumps(summary), run),
        )
        self._db.execute(
            "DELETE FROM run WHERE id NOT IN (SELECT id FROM run ORDER BY id DESC LIMIT ?)",
            (RUNS_KEPT,),
        )

    def runs(self, limit: int = 20) -> list[RunRecord]:
        """The latest passes, the latest first."""
        rows = self._db.execute(
            "SELECT id, started_at, full, reason, finished_at, outcome, summary FROM run "
            "ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [
            RunRecord(
                id=run,
                started_at=datetime.fromisoformat(started),
                full=bool(full),
                reason=reason,
                finished_at=datetime.fromisoformat(finished) if finished else None,
                outcome=outcome,
                summary=json.loads(summary) if summary else {},
            )
            for run, started, full, reason, finished, outcome, summary in rows
        ]

    def note_deletions(self, library: Library, records: Iterable[str], *, at: datetime) -> None:
        """Remember the imported photos of `library` seen deleted in Photos, not trashed yet.

        A photo never imported, or noted before, is left as it is.
        """
        self._db.executemany(
            "INSERT INTO deletion (library, record, seen_at) "
            "SELECT library, record, ? FROM photo "
            "WHERE library = ? AND record = ? AND trashed_at IS NULL "
            "ON CONFLICT DO NOTHING",
            [(at.astimezone(UTC).isoformat(), str(library), record) for record in records],
        )

    def forget_deletions(self, library: Library, records: Iterable[str]) -> None:
        """Photos taken out of Recently Deleted: they are no longer to be trashed."""
        self._db.executemany(
            "DELETE FROM deletion WHERE library = ? AND record = ?",
            [(str(library), record) for record in records],
        )

    def pending_deletions(self) -> list[PendingDeletion]:
        """Every photo deleted in Photos and not trashed yet, the first seen first."""
        return [
            PendingDeletion(
                PhotoKey(Library.parse(library), record),
                datetime.fromisoformat(seen),
                bool(accepted),
            )
            for library, record, seen, accepted in self._db.execute(
                "SELECT library, record, seen_at, accepted FROM deletion ORDER BY seen_at, record"
            )
        ]

    def hold_deletions(self, keys: Iterable[PhotoKey]) -> None:
        """Mark the deletions the brake holds: the only ones `accept_deletions` accepts."""
        self._db.executemany(
            "UPDATE deletion SET held = 1 WHERE library = ? AND record = ?",
            [(str(key.library), key.record) for key in keys],
        )

    def accept_deletions(self) -> int:
        """Accept the deletions the brake holds; how many there are.

        A deletion still waiting for another reason, the delay of a personal library or a pass
        that reads every account, is not accepted: it meets the brake when its time comes.
        """
        return self._db.execute(
            "UPDATE deletion SET accepted = 1 WHERE held = 1 AND accepted = 0"
        ).rowcount

    def mark_trashed(self, key: PhotoKey, *, at: datetime) -> None:
        self._update(key, "trashed_at = ?", at.astimezone(UTC).isoformat())
        self.forget_deletions(key.library, [key.record])

    def mark_restored(self, key: PhotoKey) -> None:
        self._update(key, "trashed_at = NULL")

    def in_trash(self, asset_id: str) -> bool:
        """Whether an asset went to the trash with a photo deleted in Photos."""
        row = self._db.execute(
            "SELECT 1 FROM photo_file JOIN photo USING (library, record) "
            "WHERE photo_file.asset_id = ? AND photo.trashed_at IS NOT NULL LIMIT 1",
            (asset_id,),
        ).fetchone()
        return row is not None

    def trashed_since(self, moment: datetime) -> int:
        """How many photos went to the trash after `moment`."""
        row = self._db.execute(
            "SELECT count(*) FROM photo WHERE trashed_at > ?", (moment.astimezone(UTC).isoformat(),)
        ).fetchone()
        return int(row[0])

    def note_failure(self, key: PhotoKey, reason: str, *, at: datetime) -> int:
        """Count one more pass in a row a photo failed; how many there are now."""
        row = self._db.execute(
            "INSERT INTO failure (library, record, attempts, reason, last_at) "
            "VALUES (?, ?, 1, ?, ?) ON CONFLICT (library, record) DO UPDATE SET "
            "attempts = attempts + 1, reason = excluded.reason, last_at = excluded.last_at "
            "RETURNING attempts",
            (str(key.library), key.record, reason, at.astimezone(UTC).isoformat()),
        ).fetchone()
        return int(row[0])

    def clear_failures(self, library: Library, records: Iterable[str]) -> None:
        """Photos done at last: their next failure counts from one again."""
        self._db.executemany(
            "DELETE FROM failure WHERE library = ? AND record = ?",
            [(str(library), record) for record in records],
        )

    def last_warning(self, subject: str) -> datetime | None:
        """When a problem was last told, while it lasts."""
        row = self._db.execute(
            "SELECT sent_at FROM warning WHERE subject = ?", (subject,)
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def record_warning(self, subject: str, *, at: datetime) -> None:
        self._db.execute(
            "INSERT INTO warning (subject, sent_at) VALUES (?, ?) "
            "ON CONFLICT (subject) DO UPDATE SET sent_at = excluded.sent_at",
            (subject, at.astimezone(UTC).isoformat()),
        )

    def forget_warning(self, subject: str) -> None:
        """The problem is over: the next one is told at once."""
        self._db.execute("DELETE FROM warning WHERE subject = ?", (subject,))

    def _update(self, key: PhotoKey, assignment: str, *values: str) -> None:
        cursor = self._db.execute(
            f"UPDATE photo SET {assignment} WHERE library = ? AND record = ?",  # noqa: S608 — fixed text
            (*values, str(key.library), key.record),
        )
        if cursor.rowcount == 0:
            raise StateError(f"the import of {key} was never started")


def _prepared(db: sqlite3.Connection, path: Path) -> sqlite3.Connection:
    try:
        db.execute("PRAGMA foreign_keys = ON")
        migrate(db)
    except (sqlite3.DatabaseError, StateError) as error:
        db.close()
        raise StateError(f"{path}: {error}") from error
    return db
