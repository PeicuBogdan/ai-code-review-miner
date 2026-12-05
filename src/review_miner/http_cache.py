"""A tiny ETag cache for GitHub responses, stored in its own SQLite file.

GitHub answers a request that carries `If-None-Match: <etag>` with "304 Not Modified"
when nothing changed, and a 304 does not count against the rate limit. To use that we
remember, per URL, the last 200 response: its ETag, its Link header (pagination) and
its body. Only those columns are stored, never request headers (so no token).
"""

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Self

from review_miner.db import StorageError, utc_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS http_cache (
    url         TEXT PRIMARY KEY,
    etag        TEXT NOT NULL,
    link        TEXT,                -- the Link response header (rel="next" ...), if any
    body        TEXT NOT NULL,
    fetched_at  TEXT NOT NULL        -- UTC, our clock
)
"""


@dataclass(frozen=True)
class CachedResponse:
    """What we remember about one URL."""

    etag: str
    link: str | None
    body: str


class HttpCache:
    """Maps a full request URL (with its query string) to its last cached response."""

    def __init__(self, path: Path | str) -> None:
        self._conn: sqlite3.Connection | None = None
        try:
            if str(path) != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(path)
            self._conn.execute(SCHEMA)
        except (sqlite3.Error, OSError) as error:
            self.close()
            raise StorageError(f"cannot open HTTP cache {path}: {error}") from error

    def get(self, url: str) -> CachedResponse | None:
        """The cached response for url, or None."""
        conn = self._connection()
        try:
            row = conn.execute(
                "SELECT etag, link, body FROM http_cache WHERE url = ?", (url,)
            ).fetchone()
        except sqlite3.Error as error:
            raise StorageError(f"cannot read the HTTP cache: {error}") from error
        return CachedResponse(*row) if row else None

    def put(self, url: str, etag: str, link: str | None, body: str) -> None:
        """Store (or replace) the response for url."""
        conn = self._connection()
        try:
            with conn:  # commits, so a crash keeps what was saved so far
                conn.execute(
                    "INSERT OR REPLACE INTO http_cache (url, etag, link, body, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (url, etag, link, body, utc_now()),
                )
        except sqlite3.Error as error:
            raise StorageError(f"cannot write to the HTTP cache: {error}") from error

    def close(self) -> None:
        """Close the database file (safe to call twice)."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StorageError("HTTP cache is closed")
        return self._conn
