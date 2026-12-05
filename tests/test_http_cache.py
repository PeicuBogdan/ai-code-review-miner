"""Tests for review_miner.http_cache (tmp_path files only)."""

import sqlite3
from pathlib import Path

import pytest

from review_miner.db import StorageError
from review_miner.http_cache import CachedResponse, HttpCache

URL = "https://api.example.com/repos/o/r/pulls?page=1&per_page=100"


def test_roundtrip(tmp_path: Path) -> None:
    with HttpCache(tmp_path / "c.sqlite") as cache:
        cache.put(URL, '"abc"', '<https://x/?page=2>; rel="next"', '[{"id": 1}]')
        assert cache.get(URL) == CachedResponse(
            '"abc"', '<https://x/?page=2>; rel="next"', '[{"id": 1}]'
        )


def test_unknown_url_gives_none(tmp_path: Path) -> None:
    with HttpCache(tmp_path / "c.sqlite") as cache:
        assert cache.get(URL) is None


def test_link_may_be_missing(tmp_path: Path) -> None:
    with HttpCache(tmp_path / "c.sqlite") as cache:
        cache.put(URL, '"abc"', None, "[]")
        cached = cache.get(URL)
    assert cached is not None
    assert cached.link is None


def test_put_replaces_the_previous_response(tmp_path: Path) -> None:
    with HttpCache(tmp_path / "c.sqlite") as cache:
        cache.put(URL, '"old"', None, "[1]")
        cache.put(URL, '"new"', None, "[2]")
        assert cache.get(URL) == CachedResponse('"new"', None, "[2]")


def test_query_strings_are_separate_entries(tmp_path: Path) -> None:
    with HttpCache(tmp_path / "c.sqlite") as cache:
        cache.put(URL, '"a"', None, "page1")
        cache.put(URL.replace("page=1", "page=2"), '"b"', None, "page2")
        page1 = cache.get(URL)
        page2 = cache.get(URL.replace("page=1", "page=2"))
    assert page1 is not None
    assert page2 is not None
    assert (page1.body, page2.body) == ("page1", "page2")


def test_utf8_body_with_emoji_survives(tmp_path: Path) -> None:
    body = '[{"body": "\U0001f916 Generated — café"}]'
    with HttpCache(tmp_path / "c.sqlite") as cache:
        cache.put(URL, '"abc"', None, body)
        cached = cache.get(URL)
    assert cached is not None
    assert cached.body == body


def test_data_persists_after_reopening(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "c.sqlite"  # the parent folder is created
    with HttpCache(path) as cache:
        cache.put(URL, '"abc"', None, "[]")
    with HttpCache(path) as reopened:
        assert reopened.get(URL) is not None


def test_schema_has_no_request_header_columns(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    with HttpCache(path) as cache:
        cache.put(URL, '"abc"', None, "[]")
    raw = sqlite3.connect(path)
    try:
        columns = [r[1] for r in raw.execute("PRAGMA table_info(http_cache)")]
    finally:
        raw.close()
    assert columns == [
        "url",
        "etag",
        "link",
        "body",
        "fetched_at",
    ]  # no request headers


def test_unusable_path_gives_storage_error(tmp_path: Path) -> None:
    with pytest.raises(StorageError, match="cannot open HTTP cache"):
        HttpCache(tmp_path)  # a folder, not a file


def test_closed_cache_gives_storage_error(tmp_path: Path) -> None:
    cache = HttpCache(tmp_path / "c.sqlite")
    cache.close()
    cache.close()  # closing twice is fine
    with pytest.raises(StorageError, match="closed"):
        cache.get(URL)


def test_broken_database_gives_storage_error_on_read_and_write(tmp_path: Path) -> None:
    cache = HttpCache(tmp_path / "c.sqlite")
    cache._connection().execute("DROP TABLE http_cache")  # simulate a damaged file
    with pytest.raises(StorageError, match="cannot read"):
        cache.get(URL)
    with pytest.raises(StorageError, match="cannot write"):
        cache.put(URL, '"abc"', None, "[]")
    cache.close()


def test_context_manager_closes_the_cache_even_after_an_error(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        with HttpCache(tmp_path / "c.sqlite") as cache:
            raise RuntimeError("boom")
    with pytest.raises(StorageError, match="closed"):
        cache.get(URL)
