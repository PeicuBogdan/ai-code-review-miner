"""Tests for review_miner.metrics (small hand-made databases, numbers worked out by hand)."""

import sqlite3
from collections.abc import Iterator
from typing import Any

import pytest

from review_miner.db import connect, upsert
from review_miner.metrics import (
    Ratio,
    label_counts,
    load_pr_facts,
    rework_rounds,
    summarize,
    top_problems,
)

LABEL_KEY = ("source", "source_id", "method", "prompt_version")


def at(hour: int, day: int = 1) -> str:
    return f"2026-09-{day:02d}T{hour:02d}:00:00Z"


def add_pr(conn: sqlite3.Connection, pr_id: int, **changes: Any) -> None:
    row = {
        "id": pr_id,
        "repo_id": 1,
        "number": pr_id,
        "title": "t",
        "state": "closed",
        "created_at": at(10),
        "updated_at": at(10),
        "html_url": f"https://github.com/o/r/pull/{pr_id}",
        "author_login": "Copilot",
        "is_ai": 1,
        "ai_agent": "copilot",
        "details_fetched_at": "x",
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
        "created_at": at(12),
        "html_url": f"https://github.com/o/r/pull/{pr_id}#c{comment_id}",
    }
    upsert(conn, "issue_comments", {**row, **changes})


def add_review(
    conn: sqlite3.Connection, review_id: int, pr_id: int, **changes: Any
) -> None:
    row = {
        "id": review_id,
        "pr_id": pr_id,
        "author_login": "bob",
        "author_is_bot": 0,
        "state": "COMMENTED",
        "body": "",
        "submitted_at": at(11),
    }
    upsert(conn, "reviews", {**row, **changes})


def add_commit(
    conn: sqlite3.Connection, pr_id: int, sha: str, time: str, merge: int = 0
) -> None:
    row = {"pr_id": pr_id, "sha": sha, "seq": 0, "committed_at": time}
    upsert(
        conn, "commits", {**row, "is_merge": merge, "message": "m"}, ("pr_id", "sha")
    )


def add_event(
    conn: sqlite3.Connection, event_id: int, pr_id: int, event: str, time: str
) -> None:
    upsert(
        conn,
        "pr_events",
        {"id": event_id, "pr_id": pr_id, "event": event, "created_at": time},
    )


def label(conn: sqlite3.Connection, source_id: int, category: str) -> None:
    row = {"source": "issue_comment", "source_id": source_id, "method": "human"}
    row |= {"prompt_version": "", "category": category, "created_at": "t"}
    upsert(conn, "classifications", row, LABEL_KEY)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = connect(":memory:")
    upsert(connection, "repos", {"id": 1, "full_name": "o/r"})
    yield connection
    connection.close()


@pytest.mark.parametrize(
    ("events", "rounds"),
    [
        ([], 0),
        ([(at(9), "commit")], 0),  # commits without feedback are not rework
        ([(at(9), "feedback")], 0),  # feedback nobody answered
        ([(at(9), "feedback"), (at(10), "commit")], 1),
        ([(at(9), "feedback"), (at(10), "feedback"), (at(11), "commit")], 1),
        ([(at(9), "feedback"), (at(10), "commit"), (at(11), "commit")], 1),
        (
            [
                (at(9), "feedback"),
                (at(10), "commit"),
                (at(11), "feedback"),
                (at(12), "commit"),
            ],
            2,
        ),
        ([(at(12), "commit"), (at(9), "feedback")], 1),  # input order does not matter
        ([(at(9), "commit"), (at(9), "feedback")], 0),  # same time: commit first
    ],
)
def test_rework_rounds(events: list[tuple[str, str]], rounds: int) -> None:
    assert rework_rounds(events) == rounds


def test_pr_without_comments_counts_in_the_median(conn: sqlite3.Connection) -> None:
    """The LEFT JOIN trap: PRs with 0 comments must not disappear."""
    add_pr(conn, 1, additions=150, deletions=50)
    add_pr(conn, 2, additions=0, deletions=0)
    add_pr(conn, 3)
    for comment_id in (1, 2, 3, 4):
        add_comment(conn, comment_id, 1)
    metrics = summarize(load_pr_facts(conn))
    assert metrics.prs == 3
    assert metrics.median_feedback == 0  # [4, 0, 0]
    assert metrics.no_feedback == Ratio(2, 3)
    assert metrics.feedback_per_100_lines == 2.0  # 4 comments / 200 lines


def test_population_states_and_merge_time(conn: sqlite3.Connection) -> None:
    add_pr(conn, 1, merged_at=at(16))  # 6 hours
    add_pr(conn, 2, merged_at=at(12, day=2))  # 26 hours
    add_pr(conn, 3)  # closed without merge
    add_pr(conn, 4, state="open")
    add_pr(conn, 5, details_fetched_at=None)  # no details: not in the population
    add_pr(conn, 6, is_ai=0)  # not AI
    metrics = summarize(load_pr_facts(conn))
    assert (metrics.prs, metrics.merged, metrics.closed_unmerged, metrics.open) == (
        4,
        2,
        1,
        1,
    )
    assert metrics.median_hours_to_merge == 16.0
    assert metrics.merge_rate == Ratio(2, 3)


def test_changes_requested_counts_dismissed_reviews_and_only_humans(
    conn: sqlite3.Connection,
) -> None:
    add_pr(conn, 1)
    add_review(conn, 1, 1, state="DISMISSED", original_state="CHANGES_REQUESTED")
    add_pr(conn, 2)
    add_review(conn, 2, 2, state="APPROVED")
    add_pr(conn, 3)  # a bot and the PR author do not make a human review
    add_review(conn, 3, 3, state="CHANGES_REQUESTED", author_is_bot=1)
    add_review(conn, 4, 3, state="CHANGES_REQUESTED", author_login="Copilot")
    add_pr(conn, 4, state="open")  # open PRs are left out
    add_review(conn, 5, 4, state="CHANGES_REQUESTED")
    add_pr(conn, 5)
    add_review(conn, 6, 5, state="PENDING")  # pending reviews do not count
    assert summarize(load_pr_facts(conn)).changes_requested == Ratio(1, 2)


def test_rework_is_counted_over_prs_with_feedback(conn: sqlite3.Connection) -> None:
    add_pr(conn, 1)
    add_comment(conn, 1, 1, created_at=at(12))
    add_commit(conn, 1, "a", at(13))
    add_event(conn, 1, 1, "head_ref_force_pushed", at(14))
    add_event(conn, 2, 1, "copilot_work_started", at(12, day=2))
    add_pr(conn, 2)
    add_comment(conn, 2, 2, created_at=at(12))
    add_commit(conn, 2, "b", at(13), merge=1)  # merge commits are not rework
    add_event(conn, 3, 2, "copilot_work_started", at(11))  # before the feedback
    add_pr(conn, 3)  # no feedback: not in the denominator
    add_commit(conn, 3, "c", at(13))
    metrics = summarize(load_pr_facts(conn))
    assert metrics.with_rework == Ratio(1, 2)
    assert metrics.median_rounds == 0.5
    assert metrics.force_pushed == 1
    assert metrics.agent_restarted == Ratio(1, 2)


def test_time_to_first_review(conn: sqlite3.Connection) -> None:
    add_pr(conn, 1)  # created 10:00, review 11:00 -> 1 h
    add_review(conn, 1, 1, submitted_at=at(11))
    add_pr(conn, 2)  # ready at 12:00, comment 15:00 -> 3 h (the clock starts at ready)
    add_event(conn, 1, 2, "ready_for_review", at(12))
    add_comment(conn, 1, 2, created_at=at(15))
    add_pr(conn, 3)  # comment on the draft before ready: negative, excluded and counted
    add_event(conn, 2, 3, "ready_for_review", at(14))
    add_comment(conn, 2, 3, created_at=at(13))
    add_pr(conn, 4)  # never reviewed: no value
    metrics = summarize(load_pr_facts(conn))
    assert metrics.median_hours_to_first_review == 2.0
    assert metrics.first_review_n == 2
    assert metrics.first_review_negative == 1


def test_empty_group_has_no_medians() -> None:
    metrics = summarize([])
    assert metrics.prs == 0
    assert metrics.median_feedback is None
    assert metrics.feedback_per_100_lines is None
    assert metrics.changes_requested == Ratio(0, 0)


def test_top_problems_rank_count_prs_and_pick_quotes(conn: sqlite3.Connection) -> None:
    for pr_id in (1, 2, 3):
        add_pr(conn, pr_id)
    comments = {
        1: (1, "scope_creep", "keep it minimal please"),
        2: (1, "scope_creep", "too much"),  # shortest, PR 1
        3: (2, "scope_creep", "revert the unrelated changes here"),
        4: (1, "correctness", "wrong condition"),
        5: (2, "ci_failure", "tests fail"),
        6: (3, "other", "x"),
        7: (3, "other", "y"),
        8: (3, "other", "z"),
        9: (3, "noise", "/azp run please"),
        10: (3, "noise", "thanks"),
        11: (3, "noise", "ok"),
        12: (3, "noise", "ok!"),
    }
    for comment_id, (pr_id, category, body) in comments.items():
        add_comment(conn, comment_id, pr_id, body=body)
        label(conn, comment_id, category)
    problems = top_problems(conn)
    assert [(p.category, p.comments, p.prs) for p in problems] == [
        ("scope_creep", 3, 2),
        ("ci_failure", 1, 1),  # tie with correctness: sorted by name
        ("correctness", 1, 1),
    ]
    quotes = problems[0].quotes
    assert [q.body for q in quotes] == ["too much", "revert the unrelated changes here"]
    assert quotes[0].url.endswith("#c2")


def test_label_counts_leave_out_noise(conn: sqlite3.Connection) -> None:
    for comment_id, category in enumerate(
        ["noise", "other", "scope_creep", "scope_creep"]
    ):
        label(conn, comment_id, category)
    assert label_counts(conn) == {"scope_creep": 2, "other": 1}
