"""Tests for review_miner.status (small hand-made databases)."""

import sqlite3
from collections.abc import Iterator
from typing import Any

import pytest

from review_miner.db import connect, upsert
from review_miner.status import NO_DATA, summarize


def add_pr(conn: sqlite3.Connection, pr_id: int, repo_id: int, **changes: Any) -> None:
    row = {
        "id": pr_id,
        "repo_id": repo_id,
        "number": pr_id,
        "title": "t",
        "state": "closed",
        "created_at": "t",
        "updated_at": "t",
        "html_url": "u",
        "author_login": "Copilot",
        "is_ai": 1,
        "ai_agent": "copilot",
    }
    upsert(conn, "pull_requests", {**row, **changes})


def add_comment(
    conn: sqlite3.Connection, comment_id: int, pr_id: int, **changes: Any
) -> None:
    row = {
        "id": comment_id,
        "pr_id": pr_id,
        "author_login": "bob",
        "author_is_bot": 0,
        "body": "please add a test",
        "created_at": "t",
        "html_url": "u",
    }
    upsert(conn, "issue_comments", {**row, **changes})


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = connect(":memory:")
    upsert(
        connection,
        "repos",
        {"id": 1, "full_name": "o/alpha", "collected_at": "2026-12-05T10:00:00Z"},
    )
    upsert(connection, "repos", {"id": 2, "full_name": "o/beta"})
    add_pr(connection, 10, 1, details_fetched_at="x")
    add_pr(connection, 11, 1, author_login="alice", ai_agent="claude")
    add_pr(connection, 12, 1, is_ai=0, ai_agent=None)
    add_pr(connection, 20, 2)
    yield connection
    connection.close()


def add_signal(conn: sqlite3.Connection, pr_id: int, signal_type: str) -> None:
    row = {"pr_id": pr_id, "agent": "x", "signal_type": signal_type, "matched": "m"}
    upsert(conn, "ai_signals", row, key=("pr_id", "signal_type", "matched"))


def test_empty_database_says_to_run_collect() -> None:
    with_nothing = connect(":memory:")
    try:
        assert summarize(with_nothing) == NO_DATA
    finally:
        with_nothing.close()


def test_counts_per_repository(conn: sqlite3.Connection) -> None:
    add_signal(conn, 10, "author")
    add_signal(conn, 11, "branch")  # weak: only the branch name
    add_comment(conn, 1, 10)
    add_comment(conn, 2, 10)
    text = summarize(conn)
    alpha, beta = text.split("o/beta")[0], text.split("o/beta")[1]
    assert "o/alpha (collected: 2026-12-05T10:00:00Z)" in alpha
    assert (
        "pull requests stored: 3 | AI-written: 2 (claude 1, copilot 1) | with details: 1"
        in alpha
    )
    assert "weak signal): 1" in alpha  # PR 11 only has a branch signal
    assert "human feedback: issue_comment 2" in alpha
    assert "(collected: not complete yet)" in text
    assert "human feedback: none" in beta


def test_bots_noise_the_pr_author_and_non_ai_prs_are_not_human_feedback(
    conn: sqlite3.Connection,
) -> None:
    add_comment(conn, 1, 10)
    add_comment(conn, 2, 10, author_is_bot=1)
    add_comment(conn, 3, 10, is_noise=1)
    add_comment(conn, 4, 10, author_login="Copilot")  # the PR author replying
    add_comment(conn, 5, 12)  # PR 12 is not AI-written
    text = summarize(conn)
    assert "human feedback in total: 1 | filtered out as noise: 1" in text


def test_top_commenters_are_ordered_by_count_then_name(
    conn: sqlite3.Connection,
) -> None:
    for i, login in enumerate(["zed", "amy", "amy", "bob", "bob", "bob"]):
        add_comment(conn, i + 1, 10, author_login=login)
    add_comment(conn, 99, 10, author_login=None)
    lines = summarize(conn).splitlines()
    start = next(i for i, line in enumerate(lines) if "commenters" in line)
    ranking = [line.split()[-1] for line in lines[start + 1 : start + 5]]
    # Ties are ordered by name and SQLite puts NULL (deleted account) first;
    # "(deleted account)" is printed, so its last word is "account)".
    assert ranking == ["bob", "amy", "account)", "zed"]


def test_only_ten_commenters_are_listed(conn: sqlite3.Connection) -> None:
    for i in range(15):
        add_comment(conn, i + 1, 10, author_login=f"user{i:02d}")
    lines = summarize(conn).splitlines()
    start = next(i for i, line in enumerate(lines) if "commenters" in line)
    assert len(lines[start + 1 :]) == 10


def test_sample_has_the_requested_size_and_is_repeatable_with_a_seed(
    conn: sqlite3.Connection,
) -> None:
    for i in range(30):
        add_comment(conn, i + 1, 10, body=f"comment number {i}")
    first = summarize(conn, sample=5, seed=1)
    assert "random sample of 5 comments:" in first
    assert first.count("[issue_comment]") == 5
    assert summarize(conn, sample=5, seed=1) == first
    assert summarize(conn, sample=5, seed=2) != first


def test_sample_larger_than_the_data_shows_everything(conn: sqlite3.Connection) -> None:
    add_comment(conn, 1, 10)
    assert "random sample of 1 comments:" in summarize(conn, sample=50, seed=0)


def test_no_sample_by_default(conn: sqlite3.Connection) -> None:
    add_comment(conn, 1, 10)
    assert "random sample" not in summarize(conn)


def test_comment_text_cannot_inject_terminal_control_characters(
    conn: sqlite3.Connection,
) -> None:
    evil = "\x1b[2J\x1b]0;pwned\x07 hello\r\nsecond line\x00"
    add_comment(conn, 1, 10, body=evil, author_login="bo\x1b[31mb")
    text = summarize(conn, sample=1, seed=0)
    assert "\x1b" not in text
    assert "\x07" not in text
    assert "\x00" not in text
    assert "\r" not in text
    assert "hello second line" in text


def test_sample_text_is_cut_to_100_characters(conn: sqlite3.Connection) -> None:
    add_comment(conn, 1, 10, body="x" * 500)
    line = next(
        line
        for line in summarize(conn, sample=1, seed=0).splitlines()
        if "[issue_comment]" in line
    )
    assert line.endswith("x" * 100)
    assert "x" * 101 not in line


def test_noise_is_counted_in_every_table_but_not_for_the_pr_author(
    conn: sqlite3.Connection,
) -> None:
    add_comment(conn, 1, 10, is_noise=1)
    upsert(
        conn,
        "review_comments",
        {
            "id": 2,
            "pr_id": 10,
            "author_login": "bob",
            "author_is_bot": 0,
            "path": "a.py",
            "body": "@bugbot run",
            "is_noise": 1,
            "created_at": "t",
            "html_url": "u",
        },
    )
    upsert(
        conn,
        "reviews",
        {
            "id": 3,
            "pr_id": 10,
            "author_login": "bob",
            "author_is_bot": 0,
            "state": "COMMENTED",
            "body": "LGTM!",
            "is_noise": 1,
        },
    )
    add_comment(
        conn, 4, 10, is_noise=1, author_login="Copilot"
    )  # the PR author: not counted
    assert "filtered out as noise: 3" in summarize(conn)
