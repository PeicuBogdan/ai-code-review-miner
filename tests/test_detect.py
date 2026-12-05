"""Tests for review_miner.detect (rules from the real config.yaml, data from fixtures)."""

import copy
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from review_miner import rows
from review_miner.config import load_config
from review_miner.db import connect, upsert
from review_miner.detect import (
    Rules,
    Signal,
    build_rules,
    find_signals,
    is_bot,
    is_noise,
    run_detect,
)

Fixture = Callable[[str], Any]
COPILOT_PR = 136949


@pytest.fixture
def config(root: Path) -> dict[str, Any]:
    return load_config(root / "config.yaml")


@pytest.fixture
def rules(config: dict[str, Any]) -> Rules:
    return build_rules(config)


@pytest.mark.parametrize(
    "body",
    [
        "@bugbot run",
        "/azp run",
        "/AZP run runtime-extra-platforms",
        "@copilot run pr-finisher skill",
        "Fixed in e2a8671.",
        "Addressed in e2a8671abcdef",
        "LGTM!",
        "  lgtm  ",
        "Thanks.",
        "thank you",
        "+1",
    ],
)
def test_noise_phrases(rules: Rules, body: str) -> None:
    assert is_noise(body, rules) is True


@pytest.mark.parametrize(
    "body",
    [
        "@copilot keep it minimal",
        "@copilot simplify these changes to a minimalistic update",
        "@copilot+gpt-6.1-sol:high address the open issue",
        "LGTM, but please add a test",
        "Thanks, but this misses a null check",
        "Please run the tests locally first",
        "This was fixed in e2a8671 but the test is still missing",
    ],
)
def test_real_feedback_is_not_noise(rules: Rules, body: str) -> None:
    assert is_noise(body, rules) is False


def test_empty_body_is_not_noise(rules: Rules) -> None:
    assert is_noise("", rules) is False
    assert is_noise(None, rules) is False


@pytest.mark.parametrize(
    ("login", "account_type", "expected"),
    [
        ("Copilot", "Bot", True),
        ("copilot-pull-request-reviewer[bot]", "Bot", True),
        ("dependabot[bot]", "User", True),
        ("CLAassistant", "User", True),  # GitHub types it as User; listed in the config
        ("claassistant", "User", True),
        ("alice", "User", False),
        (None, None, False),
    ],
)
def test_is_bot(
    rules: Rules, login: str | None, account_type: str | None, expected: bool
) -> None:
    assert is_bot(login, account_type, rules) is expected


def test_find_signals_by_author_is_case_insensitive(rules: Rules) -> None:
    assert find_signals("copilot", None, None, rules) == [
        Signal("copilot", "author", "Copilot")
    ]
    assert find_signals("COPILOT-SWE-AGENT[BOT]", None, None, rules) == [
        Signal("copilot", "author", "copilot-swe-agent[bot]")
    ]


def test_find_signals_by_branch_prefix_only_matches_the_start(rules: Rules) -> None:
    assert find_signals("alice", "copilot/fix-leak", None, rules) == [
        Signal("copilot", "branch", "copilot/")
    ]
    assert find_signals("alice", "fix/copilot/leak", None, rules) == []


def test_find_signals_by_body_marker(rules: Rules) -> None:
    body = "Fixes it.\n\n\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"
    assert find_signals("alice", "feature/x", body, rules) == [
        Signal("claude", "body_marker", "Generated with [Claude Code]")
    ]
    assert find_signals("alice", "feature/x", "GENERATED WITH CLAUDE CODE", rules) == [
        Signal("claude", "body_marker", "Generated with Claude Code")
    ]


def test_find_signals_returns_every_signal_in_priority_order(rules: Rules) -> None:
    signals = find_signals("Copilot", "copilot/x", "Generated with Claude Code", rules)
    assert [(s.agent, s.signal_type) for s in signals] == [
        ("copilot", "author"),
        ("claude", "body_marker"),
        ("copilot", "branch"),
    ]


@pytest.mark.parametrize("author", [None, "", "alice"])
def test_find_signals_ignores_missing_values_and_humans(
    rules: Rules, author: str | None
) -> None:
    assert find_signals(author, None, None, rules) == []


def test_body_markers_are_plain_text_not_regex(config: dict[str, Any]) -> None:
    config = copy.deepcopy(config)
    config["detection"]["agents"]["claude"]["body_markers"] = [".*"]
    rules = build_rules(config)
    assert find_signals("alice", "x", "no marker here", rules) == []


@pytest.fixture
def conn(github_fixture: Fixture) -> Iterator[sqlite3.Connection]:
    """Database with the recorded PRs: Copilot (author), human, old human, Claude (marker)."""
    connection = connect(":memory:")
    for pr in github_fixture("pulls_list"):
        upsert(connection, "repos", rows.repo_row(pr["base"]["repo"]))
        upsert(connection, "pull_requests", rows.pull_request_row(pr))
    claude = github_fixture("pull_detail_claude")
    upsert(connection, "repos", rows.repo_row(claude["base"]["repo"]))
    upsert(connection, "pull_requests", rows.pull_request_row(claude))
    yield connection
    connection.close()


def pr_state(conn: sqlite3.Connection) -> dict[int, tuple[Any, ...]]:
    query = "SELECT number, is_ai, ai_agent FROM pull_requests ORDER BY number"
    return {r["number"]: (r["is_ai"], r["ai_agent"]) for r in conn.execute(query)}


def test_run_detect_marks_ai_prs_and_records_why(
    conn: sqlite3.Connection, rules: Rules
) -> None:
    summary = run_detect(conn, rules)
    assert (summary.prs, summary.ai_prs) == (4, 2)
    assert pr_state(conn) == {
        131322: (0, None),
        COPILOT_PR: (1, "copilot"),
        137041: (0, None),
        20536: (1, "claude"),
    }
    signals = conn.execute(
        "SELECT p.number, s.signal_type, s.matched FROM ai_signals s "
        "JOIN pull_requests p ON p.id = s.pr_id ORDER BY 1, 2"
    ).fetchall()
    found = {(r["number"], r["signal_type"], r["matched"]) for r in signals}
    assert (COPILOT_PR, "author", "Copilot") in found
    assert (COPILOT_PR, "branch", "copilot/") in found
    assert (20536, "body_marker", "Generated with [Claude Code]") in found


def test_run_detect_is_idempotent(conn: sqlite3.Connection, rules: Rules) -> None:
    run_detect(conn, rules)
    first = (
        pr_state(conn),
        conn.execute("SELECT COUNT(*) FROM ai_signals").fetchone()[0],
    )
    run_detect(conn, rules)
    assert (
        pr_state(conn),
        conn.execute("SELECT COUNT(*) FROM ai_signals").fetchone()[0],
    ) == first


def test_changed_rules_remove_old_signals(
    conn: sqlite3.Connection, config: dict[str, Any]
) -> None:
    run_detect(conn, build_rules(config))
    config = copy.deepcopy(config)
    config["detection"]["agents"].pop("copilot")
    summary = run_detect(conn, build_rules(config))
    assert summary.ai_prs == 1
    assert pr_state(conn)[COPILOT_PR] == (0, None)
    left = conn.execute("SELECT DISTINCT agent FROM ai_signals").fetchall()
    assert [r["agent"] for r in left] == ["claude"]


def test_run_detect_can_be_limited_to_one_repository(
    conn: sqlite3.Connection, rules: Rules
) -> None:
    fsharp_id = conn.execute(
        "SELECT id FROM repos WHERE full_name = 'dotnet/fsharp'"
    ).fetchone()["id"]
    summary = run_detect(conn, rules, repo_id=fsharp_id)
    assert (summary.prs, summary.ai_prs) == (1, 1)
    assert pr_state(conn)[COPILOT_PR] == (0, None)  # runtime was not touched


def test_run_detect_flags_bots_and_noise_in_comments(
    conn: sqlite3.Connection, rules: Rules, github_fixture: Fixture
) -> None:
    pr_id = github_fixture("pull_detail_copilot")["id"]
    for comment in github_fixture("issue_comments"):
        upsert(conn, "issue_comments", rows.issue_comment_row(comment, pr_id))
    extra = {
        "id": 9001,
        "user": {"login": "CLAassistant", "type": "User"},
        "body": "CLA signed",
        "created_at": "t",
        "html_url": "u",
    }
    upsert(conn, "issue_comments", rows.issue_comment_row(extra, pr_id))
    noise = {
        **extra,
        "id": 9002,
        "user": {"login": "VSadov", "type": "User"},
        "body": "@bugbot run",
    }
    upsert(conn, "issue_comments", rows.issue_comment_row(noise, pr_id))
    for review in github_fixture("reviews_claude"):
        upsert(conn, "reviews", rows.review_row(review, pr_id))

    run_detect(conn, rules)

    comments = {
        r["id"]: (r["author_is_bot"], r["is_noise"])
        for r in conn.execute("SELECT * FROM issue_comments")
    }
    assert comments[9001] == (1, 0)
    assert comments[9002] == (0, 1)
    human_keep = [
        c for c in github_fixture("issue_comments") if c["user"]["login"] == "VSadov"
    ]
    assert all(comments[c["id"]] == (0, 0) for c in human_keep)
    reviews = conn.execute("SELECT author_login, author_is_bot FROM reviews").fetchall()
    assert {(r["author_login"], r["author_is_bot"]) for r in reviews} == {
        ("T-Gro", 0),
        ("abonie", 0),
        ("xperiandri", 0),
        ("copilot-pull-request-reviewer[bot]", 1),
    }


def test_human_feedback_view_after_detect(
    conn: sqlite3.Connection, rules: Rules, github_fixture: Fixture
) -> None:
    """End to end: only the human comment on the Copilot PR reaches human_feedback."""
    pr_id = github_fixture("pull_detail_copilot")["id"]
    for comment in github_fixture("review_comments"):
        upsert(conn, "review_comments", rows.review_comment_row(comment, pr_id))
    run_detect(conn, rules)
    authors = {
        r["author_login"]
        for r in conn.execute("SELECT author_login FROM human_feedback")
    }
    assert authors == {"davidwrighton"}


def test_run_detect_handles_missing_author_branch_and_body(
    conn: sqlite3.Connection, rules: Rules
) -> None:
    conn.execute(
        "UPDATE pull_requests SET author_login = NULL, head_ref = NULL, body = NULL "
        "WHERE number = ?",
        (137041,),
    )
    run_detect(conn, rules)
    assert pr_state(conn)[137041] == (0, None)


def test_comments_of_other_repositories_stay_untouched_when_scoped(
    conn: sqlite3.Connection, rules: Rules, github_fixture: Fixture
) -> None:
    runtime_pr = github_fixture("pull_detail_copilot")["id"]
    comment = {
        "id": 9100,
        "user": {"login": "bob", "type": "User"},
        "body": "@bugbot run",
        "created_at": "t",
        "html_url": "u",
    }
    upsert(conn, "issue_comments", rows.issue_comment_row(comment, runtime_pr))
    fsharp_id = conn.execute(
        "SELECT id FROM repos WHERE full_name = 'dotnet/fsharp'"
    ).fetchone()["id"]

    run_detect(conn, rules, repo_id=fsharp_id)
    query = "SELECT is_noise FROM issue_comments WHERE id = 9100"
    assert conn.execute(query).fetchone()["is_noise"] == 0  # runtime was out of scope

    run_detect(conn, rules)
    assert conn.execute(query).fetchone()["is_noise"] == 1


@pytest.mark.parametrize(
    "body",
    [
        "\U0001f916 Re-reviewed all recent changes as of abc123; LGTM",
        "  \U0001f916\U0001f575\ufe0f AI review \u2014 verify independently.",
        "\U0001f916 [P2] String identity still changes through `Clone`",
    ],
)
def test_ai_reviews_posted_from_a_human_account_are_noise(
    rules: Rules, body: str
) -> None:
    assert is_noise(body, rules) is True


def test_robot_emoji_later_in_a_comment_is_still_feedback(rules: Rules) -> None:
    assert is_noise("Please remove the \U0001f916 emoji from the title", rules) is False


def test_gh_aw_bot_is_a_bot_although_github_calls_it_a_user(rules: Rules) -> None:
    assert is_bot("gh-aw-bot", "User", rules) is True
    assert is_bot("pelikhan", "User", rules) is False
