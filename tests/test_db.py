"""Tests for review_miner.db and schema.sql (in-memory or tmp_path databases only)."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from review_miner.db import SCHEMA_VERSION, StorageError, connect, upsert, utc_now

PR_AI, PR_HUMAN = 1, 2


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = connect(":memory:")
    upsert(connection, "repos", {"id": 1, "full_name": "o/r"})
    base = {"repo_id": 1, "state": "closed", "created_at": "t", "updated_at": "t"}
    upsert(
        connection,
        "pull_requests",
        {
            **base,
            "id": PR_AI,
            "number": 1,
            "title": "ai",
            "html_url": "u1",
            "author_login": "Copilot",
            "is_ai": 1,
        },
    )
    upsert(
        connection,
        "pull_requests",
        {
            **base,
            "id": PR_HUMAN,
            "number": 2,
            "title": "human",
            "html_url": "u2",
            "author_login": "alice",
            "is_ai": 0,
        },
    )
    yield connection
    connection.close()


def add_review_comment(
    conn: sqlite3.Connection, comment_id: int, **changes: object
) -> None:
    """Insert a review comment that counts as human feedback unless changed."""
    row = {
        "id": comment_id,
        "pr_id": PR_AI,
        "author_login": "bob",
        "author_is_bot": 0,
        "path": "a.py",
        "body": "please add a test",
        "is_noise": 0,
        "created_at": "t",
        "html_url": "u",
    }
    upsert(conn, "review_comments", {**row, **changes})


def feedback_ids(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    rows = conn.execute("SELECT source, source_id FROM human_feedback ORDER BY 1, 2")
    return [(r["source"], r["source_id"]) for r in rows]


def test_connect_creates_tables_view_and_version(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "x.sqlite"  # the parent folder is created too
    with closing(connect(path)) as connection:
        names = {
            r["name"] for r in connection.execute("SELECT name FROM sqlite_master")
        }
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    assert {"repos", "pull_requests", "reviews", "pr_events", "human_feedback"} <= names
    assert version == SCHEMA_VERSION
    assert foreign_keys == 1


def test_old_v1_database_gets_the_classifications_table(tmp_path: Path) -> None:
    """A database created before M2 gains the new table without a version bump."""
    path = tmp_path / "old.sqlite"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE repos (id INTEGER PRIMARY KEY, full_name TEXT)")
    raw.execute("PRAGMA user_version = 1")
    raw.close()
    with closing(connect(path)) as connection:
        columns = {
            r["name"] for r in connection.execute("PRAGMA table_info(classifications)")
        }
    assert {"source", "source_id", "method", "category", "matched"} <= columns


def test_classification_key_allows_one_label_per_method(
    conn: sqlite3.Connection,
) -> None:
    row = {"source": "review_comment", "source_id": 1, "category": "security"}
    row |= {"created_at": "t"}
    key = ("source", "source_id", "method", "prompt_version")
    upsert(
        conn, "classifications", {**row, "method": "rules", "prompt_version": ""}, key
    )
    upsert(
        conn, "classifications", {**row, "method": "human", "prompt_version": ""}, key
    )
    upsert(
        conn,
        "classifications",
        {**row, "method": "rules", "prompt_version": "", "category": "other"},
        key,
    )  # same key: updated, not duplicated
    rows = conn.execute("SELECT method, category FROM classifications ORDER BY 1")
    assert [(r["method"], r["category"]) for r in rows] == [
        ("human", "security"),
        ("rules", "other"),
    ]


def test_connect_twice_keeps_data(tmp_path: Path) -> None:
    path = tmp_path / "x.sqlite"
    with closing(connect(path)) as first:
        upsert(first, "repos", {"id": 1, "full_name": "o/r"})
        first.commit()
    with closing(connect(path)) as second:
        assert second.execute("SELECT COUNT(*) FROM repos").fetchone()[0] == 1


def test_parent_that_is_a_file_gives_storage_error(tmp_path: Path) -> None:
    blocker = tmp_path / "file.txt"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(StorageError, match="cannot open"):
        connect(blocker / "x.sqlite")


def test_other_schema_version_gives_clear_error(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(StorageError, match="schema version 99"):
        connect(path)


def test_unreadable_path_gives_storage_error(tmp_path: Path) -> None:
    with pytest.raises(StorageError, match="cannot open"):
        connect(tmp_path)  # a folder, not a database file


def test_foreign_keys_are_enforced(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        upsert(
            conn,
            "ai_signals",
            {"pr_id": 999, "agent": "a", "signal_type": "s", "matched": "m"},
            key=("pr_id", "signal_type", "matched"),
        )


def test_upsert_inserts_then_updates(conn: sqlite3.Connection) -> None:
    upsert(conn, "repos", {"id": 5, "full_name": "a/b"})
    upsert(conn, "repos", {"id": 5, "full_name": "a/renamed"})
    rows = conn.execute("SELECT full_name FROM repos WHERE id = 5").fetchall()
    assert [r["full_name"] for r in rows] == ["a/renamed"]


def test_partial_upsert_keeps_columns_it_does_not_mention(
    conn: sqlite3.Connection,
) -> None:
    required = {"repo_id": 1, "number": 1, "html_url": "u", "state": "open"}
    required |= {"created_at": "t", "updated_at": "t"}
    upsert(
        conn, "pull_requests", {"id": PR_AI, "title": "t", "additions": 42, **required}
    )
    # List data: has the required columns but no "additions" (only the detail endpoint has it).
    upsert(conn, "pull_requests", {"id": PR_AI, "title": "new title", **required})
    row = conn.execute(
        "SELECT title, additions, is_ai FROM pull_requests WHERE id = ?", (PR_AI,)
    ).fetchone()
    assert (row["title"], row["additions"], row["is_ai"]) == ("new title", 42, 1)


def test_upsert_with_composite_key_and_only_key_columns(
    conn: sqlite3.Connection,
) -> None:
    signal = {
        "pr_id": PR_AI,
        "agent": "copilot",
        "signal_type": "author",
        "matched": "Copilot",
    }
    key = ("pr_id", "signal_type", "matched")
    upsert(conn, "ai_signals", signal, key)
    upsert(conn, "ai_signals", signal, key)
    assert conn.execute("SELECT COUNT(*) FROM ai_signals").fetchone()[0] == 1


def test_upsert_with_only_key_columns_does_nothing_on_conflict(
    conn: sqlite3.Connection,
) -> None:
    conn.execute("CREATE TABLE tags (name TEXT PRIMARY KEY)")
    upsert(conn, "tags", {"name": "x"}, key=("name",))
    upsert(conn, "tags", {"name": "x"}, key=("name",))
    assert conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0] == 1


@pytest.mark.parametrize("table", ["repos; DROP TABLE repos", "1repos", "re pos"])
def test_upsert_rejects_bad_table_names(conn: sqlite3.Connection, table: str) -> None:
    with pytest.raises(ValueError, match="identifier"):
        upsert(conn, table, {"id": 1})


def test_upsert_requires_the_key_columns_in_the_row(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="key columns"):
        upsert(conn, "repos", {"full_name": "a/b"})


def test_upsert_rejects_bad_column_names(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="identifier"):
        upsert(conn, "repos", {"id": 1, "x) VALUES (1); --": 1})


def test_upsert_values_are_parameters_not_sql(conn: sqlite3.Connection) -> None:
    upsert(conn, "repos", {"id": 7, "full_name": "x'); DROP TABLE repos; --"})
    assert conn.execute("SELECT COUNT(*) FROM repos").fetchone()[0] == 2


def test_utc_now_looks_like_github_timestamps() -> None:
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", utc_now())


def test_view_keeps_a_human_review_comment(conn: sqlite3.Connection) -> None:
    add_review_comment(conn, 10)
    assert feedback_ids(conn) == [("review_comment", 10)]


@pytest.mark.parametrize(
    "changes",
    [
        {"author_is_bot": 1},
        {"is_noise": 1},
        {"author_login": "Copilot"},  # the PR author replying to reviewers
        {"pr_id": PR_HUMAN},  # a PR that is not AI-written
    ],
)
def test_view_excludes_review_comments(
    conn: sqlite3.Connection, changes: dict[str, object]
) -> None:
    add_review_comment(conn, 10, **changes)
    assert feedback_ids(conn) == []


def test_view_treats_a_deleted_author_as_human(conn: sqlite3.Connection) -> None:
    add_review_comment(conn, 10, author_login=None)
    assert feedback_ids(conn) == [("review_comment", 10)]


def test_view_keeps_deleted_commenter_even_if_pr_author_is_deleted_too(
    conn: sqlite3.Connection,
) -> None:
    conn.execute("UPDATE pull_requests SET author_login = NULL WHERE id = ?", (PR_AI,))
    add_review_comment(conn, 10, author_login=None)
    add_issue_comment(conn, 20, author_login=None)
    add_review(conn, 30, author_login=None)
    assert feedback_ids(conn) == [
        ("issue_comment", 20),
        ("review_body", 30),
        ("review_comment", 10),
    ]


@pytest.mark.parametrize("changes", [{"pr_id": PR_HUMAN}, {"author_login": "Copilot"}])
@pytest.mark.parametrize("is_noise_or_bot", [{}, {"is_noise": 1}, {"author_is_bot": 1}])
def test_view_excludes_issue_comments_and_review_bodies(
    conn: sqlite3.Connection,
    changes: dict[str, object],
    is_noise_or_bot: dict[str, object],
) -> None:
    """Non-AI PR, PR author replying, noise and bots are dropped (every source)."""
    add_issue_comment(conn, 20, **changes, **is_noise_or_bot)
    add_review(conn, 30, **changes, **is_noise_or_bot)
    assert feedback_ids(conn) == []


def test_view_keeps_the_body_of_a_dismissed_review(conn: sqlite3.Connection) -> None:
    add_review(conn, 30, state="DISMISSED")
    assert feedback_ids(conn) == [("review_body", 30)]


def test_view_uses_original_line_for_outdated_comments(
    conn: sqlite3.Connection,
) -> None:
    add_review_comment(conn, 10, line=None, original_line=7)
    add_review_comment(conn, 11, line=3, original_line=7)
    rows = conn.execute(
        "SELECT source_id, line FROM human_feedback ORDER BY 1"
    ).fetchall()
    assert [(r["source_id"], r["line"]) for r in rows] == [(10, 7), (11, 3)]


def add_issue_comment(
    conn: sqlite3.Connection, comment_id: int, **changes: object
) -> None:
    row = {
        "id": comment_id,
        "pr_id": PR_AI,
        "author_login": "bob",
        "author_is_bot": 0,
        "body": "@copilot keep it minimal",
        "is_noise": 0,
        "created_at": "t",
        "html_url": "u",
    }
    upsert(conn, "issue_comments", {**row, **changes})


def test_view_includes_human_issue_comments_and_excludes_noise(
    conn: sqlite3.Connection,
) -> None:
    add_issue_comment(conn, 20)
    add_issue_comment(conn, 21, is_noise=1)
    add_issue_comment(conn, 22, author_is_bot=1)
    assert feedback_ids(conn) == [("issue_comment", 20)]


def add_review(conn: sqlite3.Connection, review_id: int, **changes: object) -> None:
    row = {
        "id": review_id,
        "pr_id": PR_AI,
        "author_login": "bob",
        "author_is_bot": 0,
        "state": "CHANGES_REQUESTED",
        "body": "needs work",
        "is_noise": 0,
        "submitted_at": "t",
        "html_url": "u",
    }
    upsert(conn, "reviews", {**row, **changes})


def test_view_review_bodies_skip_pending_and_empty_reviews(
    conn: sqlite3.Connection,
) -> None:
    add_review(conn, 30)
    add_review(conn, 31, state="PENDING")
    add_review(conn, 32, body="")
    add_review(conn, 33, body="   \n")
    add_review(conn, 34, body=None)
    add_review(conn, 35, author_is_bot=1)
    assert feedback_ids(conn) == [("review_body", 30)]


def test_view_source_and_id_pair_is_unique(conn: sqlite3.Connection) -> None:
    add_review_comment(conn, 1)
    add_issue_comment(conn, 1)  # same id, different source
    add_review(conn, 1)
    pairs = feedback_ids(conn)
    assert len(pairs) == len(set(pairs)) == 3
