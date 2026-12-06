"""The schema of the state file, built by numbered migrations.

Migration n is `MIGRATIONS[n - 1]`; the file's `user_version` is the last one applied. A migration
is never edited once released: a change is a new migration.
"""

import sqlite3
from collections.abc import Sequence

from immich_icloud_sync.state.errors import StateError

MIGRATIONS: tuple[str, ...] = (
    # 1: photos whose import has started, the Immich asset each of their files became, how far
    # each library has been read, who each account is in iCloud, what was published, the passes of
    # late, the photos deleted in Photos, the photos that keep failing, when each problem was last
    # told, and the edits Photos no longer shows.
    """
    CREATE TABLE photo (
        library     TEXT NOT NULL,  -- personal:<account> or shared:<zone>
        record      TEXT NOT NULL,  -- asset record name in iCloud
        owner       TEXT NOT NULL,  -- account whose Immich user holds the files
        filename    TEXT NOT NULL DEFAULT '',  -- of its original, and when it was taken, to tell it
        taken_at    TEXT,
        locking     INTEGER NOT NULL DEFAULT 0,  -- 1 once its files are sent to the locked folder
        favorite    INTEGER NOT NULL DEFAULT 0,  -- its flags in Photos when last applied
        hidden      INTEGER NOT NULL DEFAULT 0,
        imported_at TEXT,           -- UTC, ISO 8601; NULL until the import is finished
        trashed_at  TEXT,           -- UTC, ISO 8601: when its files went to the Immich trash
        PRIMARY KEY (library, record)
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE photo_file (
        library     TEXT NOT NULL,
        record      TEXT NOT NULL,
        role        TEXT NOT NULL,
        asset_id    TEXT NOT NULL,
        fingerprint TEXT NOT NULL,  -- iCloud's fingerprint of the file uploaded
        PRIMARY KEY (library, record, role),
        FOREIGN KEY (library, record) REFERENCES photo (library, record) ON DELETE CASCADE
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE old_edit (  -- edits Photos no longer shows, kept in their photo's stack
        library  TEXT NOT NULL,
        record   TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        PRIMARY KEY (library, record, asset_id),
        FOREIGN KEY (library, record) REFERENCES photo (library, record) ON DELETE CASCADE
    ) STRICT;  -- its rowid keeps the order the edits were retired in

    CREATE TABLE cursor (
        library TEXT PRIMARY KEY,
        token   TEXT NOT NULL,  -- where the next read of the library's changes starts
        read_at TEXT NOT NULL   -- UTC, ISO 8601
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE account (
        name        TEXT PRIMARY KEY,
        contributor TEXT NOT NULL  -- its id among the contributors of Shared Library photos
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE published (
        library      TEXT NOT NULL,
        record       TEXT NOT NULL,
        target       TEXT NOT NULL,  -- space:<name> or album:<name>
        PRIMARY KEY (library, record, target),
        FOREIGN KEY (library, record) REFERENCES photo (library, record) ON DELETE CASCADE
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE run (
        id          INTEGER PRIMARY KEY,
        started_at  TEXT NOT NULL,     -- UTC, ISO 8601
        finished_at TEXT,              -- NULL while it runs, or when it was stopped
        full        INTEGER NOT NULL,  -- 1 when it read every photo
        reason      TEXT NOT NULL,     -- why it ran: command, schedule, weekly, request
        outcome     TEXT,              -- ok, failed (some photo or account), error (no pass)
        summary     TEXT               -- JSON: what each account's libraries became
    ) STRICT;

    CREATE TABLE deletion (  -- imported photos deleted in Photos, not trashed yet
        library  TEXT NOT NULL,
        record   TEXT NOT NULL,
        seen_at  TEXT NOT NULL,              -- UTC, ISO 8601: when a pass first saw it deleted
        held     INTEGER NOT NULL DEFAULT 0, -- 1 once the brake held it
        accepted INTEGER NOT NULL DEFAULT 0, -- 1 once accepted despite the brake
        PRIMARY KEY (library, record),
        FOREIGN KEY (library, record) REFERENCES photo (library, record) ON DELETE CASCADE
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE failure (  -- photos a pass could not import, change or restore
        library  TEXT NOT NULL,
        record   TEXT NOT NULL,
        attempts INTEGER NOT NULL,  -- passes in a row it failed
        reason   TEXT NOT NULL,
        last_at  TEXT NOT NULL,     -- UTC, ISO 8601
        PRIMARY KEY (library, record)
    ) STRICT, WITHOUT ROWID;

    CREATE TABLE warning (
        subject TEXT PRIMARY KEY,  -- run_failed, or session_expired:<account>
        sent_at TEXT NOT NULL      -- UTC, ISO 8601: when it was last told
    ) STRICT, WITHOUT ROWID;
    """,
)


def schema_version(db: sqlite3.Connection) -> int:
    (version,) = db.execute("PRAGMA user_version").fetchone()
    return int(version)


def migrate(db: sqlite3.Connection, migrations: Sequence[str] = MIGRATIONS) -> None:
    """Apply the missing migrations, each in its own transaction. `db` is in autocommit mode."""
    current = schema_version(db)
    if current > len(migrations):
        raise StateError(
            f"written by a newer version of immich-icloud-sync "
            f"(schema {current}, this version knows up to {len(migrations)})"
        )
    for number, script in enumerate(migrations[current:], start=current + 1):
        try:
            db.executescript(
                f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;"
            )
        except sqlite3.Error:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
