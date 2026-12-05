"""SQLite storage: open the database, apply the schema, insert-or-update rows."""

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Bump on every change to a table definition: CREATE TABLE IF NOT EXISTS never alters
# an existing table (only the view is recreated each time).
SCHEMA_VERSION = 1
SCHEMA_FILE = Path(__file__).with_name("schema.sql")


class StorageError(Exception):
    """The database cannot be opened or has an unexpected version. The message says what to do."""


def utc_now() -> str:
    """Current time as GitHub-style UTC text, e.g. '2026-12-05T09:15:00Z'."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path | str) -> sqlite3.Connection:
    """Open the database (creating it if needed) and make sure the schema is applied."""
    conn = None
    try:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")  # per connection, not per file
        _apply_schema(conn, path)
    except (sqlite3.Error, OSError, StorageError) as error:
        if conn is not None:
            conn.close()  # otherwise Windows keeps the file locked
        if isinstance(error, StorageError):
            raise
        raise StorageError(f"cannot open database {path}: {error}") from error
    return conn


def _apply_schema(conn: sqlite3.Connection, path: Path | str) -> None:
    """Create missing tables; refuse a database written with another schema version."""
    found = conn.execute("PRAGMA user_version").fetchone()[0]
    # 0 = a new file (IF NOT EXISTS makes reusing an unversioned file safe)
    if found not in (0, SCHEMA_VERSION):
        raise StorageError(
            f"{path} has schema version {found}, this program needs {SCHEMA_VERSION}. "
            "Delete the file and run collect again (the HTTP cache makes that almost free)."
        )
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def upsert(
    conn: sqlite3.Connection,
    table: str,
    row: Mapping[str, Any],
    key: Sequence[str] = ("id",),
) -> None:
    """Insert row, or update the existing row with the same key.

    Only the columns present in row are written, so a partial row (for example PR data
    from the list endpoint) never erases columns filled by another endpoint.
    Table and column names must come from our own code; values always go through '?'.
    Does not commit: the caller commits (or uses `with conn:`).
    """
    columns = list(row)
    if not set(key) <= set(columns):
        raise ValueError(f"row must contain the key columns {tuple(key)}")
    for name in (table, *columns, *key):
        if not name.isidentifier():
            raise ValueError(f"not a valid SQL identifier: {name!r}")
    updates = [f"{c} = excluded.{c}" for c in columns if c not in key]
    action = f"DO UPDATE SET {', '.join(updates)}" if updates else "DO NOTHING"
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)}) "
        f"ON CONFLICT({', '.join(key)}) {action}"
    )
    conn.execute(sql, [row[c] for c in columns])
