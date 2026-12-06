import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from immich_icloud_sync.state.errors import StateError
from immich_icloud_sync.state.migrations import MIGRATIONS, migrate, schema_version


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:", autocommit=True)
    yield connection
    connection.close()


def tables(db: sqlite3.Connection) -> list[str]:
    rows = db.execute("SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name")
    return [name for (name,) in rows]


def test_a_new_database_gets_every_migration(db: sqlite3.Connection) -> None:
    migrate(db)

    assert schema_version(db) == len(MIGRATIONS)
    assert tables(db) == [
        "account",
        "cursor",
        "deletion",
        "failure",
        "old_edit",
        "photo",
        "photo_file",
        "published",
        "run",
        "warning",
    ]


def test_migrations_run_once_and_in_order(db: sqlite3.Connection) -> None:
    first = ("CREATE TABLE a (x INTEGER) STRICT;",)
    both = (*first, "ALTER TABLE a ADD COLUMN y INTEGER;")

    migrate(db, first)
    migrate(db, both)
    migrate(db, both)

    assert schema_version(db) == 2
    assert [column[1] for column in db.execute("PRAGMA table_info(a)")] == ["x", "y"]


def test_a_failed_migration_changes_nothing(db: sqlite3.Connection) -> None:
    broken = ("CREATE TABLE a (x INTEGER) STRICT; INSERT INTO missing VALUES (1);",)

    with pytest.raises(sqlite3.OperationalError, match="no such table: missing"):
        migrate(db, broken)

    assert schema_version(db) == 0
    assert tables(db) == []
    assert not db.in_transaction


def test_a_state_locked_by_another_process_is_left_as_it_was(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    other = sqlite3.connect(path, autocommit=True)
    other.execute("BEGIN IMMEDIATE")
    db = sqlite3.connect(path, autocommit=True, timeout=0)
    try:
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            migrate(db)
        assert not db.in_transaction
    finally:
        db.close()
        other.close()


def test_a_state_written_by_a_newer_version_is_refused(db: sqlite3.Connection) -> None:
    db.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")

    with pytest.raises(StateError, match="written by a newer version"):
        migrate(db)
