"""Tests for review_miner.rows, mostly on recorded GitHub responses (no network)."""

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest

from review_miner import rows
from review_miner.db import connect, upsert

Fixture = Callable[[str], Any]
COPILOT_PR = 136949
PR_ID = 777  # any id: child rows only need it to point at a pull request


def list_item(github_fixture: Fixture, number: int) -> dict[str, Any]:
    return next(p for p in github_fixture("pulls_list") if p["number"] == number)


def test_list_row_for_a_copilot_pr(github_fixture: Fixture) -> None:
    row = rows.pull_request_row(list_item(github_fixture, COPILOT_PR))
    assert row["author_login"] == "Copilot"
    assert row["author_type"] == "Bot"
    assert row["head_ref"].startswith("copilot/")
    assert row["repo_id"] > 0
    assert row["draft"] in (0, 1)
    assert json.loads(row["labels"]) == ["area-VM-coreclr"]
    assert "additions" not in row  # list endpoint: no size fields
    assert "is_ai" not in row  # decided later by detect


def test_list_row_for_a_human_pr(github_fixture: Fixture) -> None:
    row = rows.pull_request_row(list_item(github_fixture, 137041))
    assert row["author_login"] == "alaricd"
    assert row["author_type"] == "User"


def test_detail_row_adds_size_fields(github_fixture: Fixture) -> None:
    row = rows.pull_request_row(github_fixture("pull_detail_copilot"))
    assert (row["commits_count"], row["additions"]) == (11, 126)
    assert {"deletions", "changed_files"} <= row.keys()


def test_labels_keep_non_ascii_characters_readable(github_fixture: Fixture) -> None:
    row = rows.pull_request_row(github_fixture("pull_detail_claude"))
    assert "Generated with [Claude Code]" in row["body"]
    assert "⚠️ Affects-Design-Time" in json.loads(row["labels"])
    assert "\\u26a0" not in row["labels"]


def test_ghost_or_missing_author_becomes_null(github_fixture: Fixture) -> None:
    pr = copy.deepcopy(github_fixture("pull_detail_copilot"))
    for user in ({"login": "ghost", "type": "User"}, None):
        pr["user"] = user
        row = rows.pull_request_row(pr)
        assert (row["author_login"], row["author_type"]) == (None, None)


def test_missing_draft_counts_as_not_draft(github_fixture: Fixture) -> None:
    pr = copy.deepcopy(github_fixture("pull_detail_copilot"))
    del pr["draft"]
    assert rows.pull_request_row(pr)["draft"] == 0


def test_repo_row(github_fixture: Fixture) -> None:
    pr = github_fixture("pull_detail_copilot")
    assert rows.repo_row(pr["base"]["repo"]) == {
        "id": pr["base"]["repo"]["id"],
        "full_name": "dotnet/runtime",
    }


@pytest.mark.parametrize(
    ("login", "account_type", "expected"),
    [
        ("Copilot", "Bot", True),
        ("dependabot[bot]", "User", True),
        ("Some-Bot[BOT]", None, True),
        ("alice", "User", False),
        ("robot", "User", False),
        (None, None, False),
    ],
)
def test_is_bot_account(
    login: str | None, account_type: str | None, expected: bool
) -> None:
    assert rows.is_bot_account(login, account_type) is expected


def test_review_rows_flag_bots_and_keep_human_bodies(github_fixture: Fixture) -> None:
    bot_rows = [rows.review_row(r, PR_ID) for r in github_fixture("reviews")]
    assert {r["author_is_bot"] for r in bot_rows} == {1}
    human = [rows.review_row(r, PR_ID) for r in github_fixture("reviews_claude")]
    first = human[0]
    assert (first["author_login"], first["author_is_bot"]) == ("T-Gro", 0)
    assert first["state"] == "CHANGES_REQUESTED"
    assert first["body"]
    assert first["pr_id"] == PR_ID
    assert human[3]["author_is_bot"] == 1  # copilot-pull-request-reviewer[bot]
    assert "is_noise" not in first  # decided later by detect


def test_review_comment_rows_keep_outdated_and_reply_information(
    github_fixture: Fixture,
) -> None:
    comments = [
        rows.review_comment_row(c, PR_ID) for c in github_fixture("review_comments")
    ]
    outdated, reply = comments[0], comments[1]
    assert outdated["line"] is None
    assert outdated["original_line"] == 2081
    assert outdated["in_reply_to_id"] is None
    assert reply["in_reply_to_id"] == outdated["id"]
    assert all(c["diff_hunk"] for c in comments)
    assert comments[-1]["author_login"] == "davidwrighton"
    assert comments[-1]["author_is_bot"] == 0


def test_issue_comment_rows(github_fixture: Fixture) -> None:
    comments = [
        rows.issue_comment_row(c, PR_ID) for c in github_fixture("issue_comments")
    ]
    assert [c["author_is_bot"] for c in comments] == [1, 1, 0, 1, 0]
    assert comments[2]["body"].startswith("@copilot")


def test_commit_rows(github_fixture: Fixture) -> None:
    commits = [
        rows.commit_row(c, PR_ID, i) for i, c in enumerate(github_fixture("commits"))
    ]
    assert [c["seq"] for c in commits] == [0, 1, 2, 3, 4]
    assert commits[0]["author_login"] == "Copilot"
    assert commits[0]["is_merge"] == 0
    assert commits[0]["committed_at"].endswith("Z")
    assert commits[0]["message"]


def test_commit_with_two_parents_is_a_merge_and_unlinked_author_is_null(
    github_fixture: Fixture,
) -> None:
    commit = copy.deepcopy(github_fixture("commits")[0])
    commit["parents"] = [{"sha": "a"}, {"sha": "b"}]
    commit["author"] = None
    row = rows.commit_row(commit, PR_ID, 3)
    assert (row["is_merge"], row["author_login"], row["seq"]) == (1, None, 3)


def test_event_rows_keep_only_selected_events(github_fixture: Fixture) -> None:
    timeline = github_fixture("timeline")
    result = rows.event_rows(timeline, PR_ID)
    kept = {e["event"] for e in result}
    assert {"copilot_work_started", "copilot_work_finished"} <= kept
    assert kept <= rows.KEPT_EVENTS
    assert {"committed", "commented", "reviewed", "labeled"}.isdisjoint(kept)
    expected = [e for e in timeline if e["event"] in rows.KEPT_EVENTS and e["id"]]
    assert len(result) == len(expected)
    assert all(r["pr_id"] == PR_ID for r in result)


def test_event_without_id_is_skipped_and_missing_actor_is_null() -> None:
    timeline = [
        {"event": "ready_for_review", "created_at": "t"},
        {"id": 5, "event": "ready_for_review", "actor": None, "created_at": "t"},
    ]
    assert rows.event_rows(timeline, PR_ID) == [
        {
            "id": 5,
            "pr_id": PR_ID,
            "event": "ready_for_review",
            "actor_login": None,
            "created_at": "t",
        }
    ]


def test_dismissed_states_maps_review_id_to_the_original_state() -> None:
    timeline = [
        {
            "event": "review_dismissed",
            "dismissed_review": {"review_id": 9, "state": "changes_requested"},
        },
        {"event": "review_dismissed", "dismissed_review": None},
        {
            "event": "reviewed",
            "dismissed_review": {"review_id": 1, "state": "approved"},
        },
    ]
    assert rows.dismissed_states(timeline) == {9: "CHANGES_REQUESTED"}


def test_every_recorded_row_fits_the_schema(github_fixture: Fixture) -> None:
    """Insert rows built from all fixtures into the real schema (types, NOT NULLs, foreign keys)."""
    conn = connect(":memory:")
    try:
        detail = github_fixture("pull_detail_copilot")
        upsert(conn, "repos", rows.repo_row(detail["base"]["repo"]))
        for item in github_fixture("pulls_list"):
            upsert(conn, "pull_requests", rows.pull_request_row(item))
        upsert(conn, "pull_requests", rows.pull_request_row(detail))
        pr_id = detail["id"]
        for review in github_fixture("reviews"):
            upsert(conn, "reviews", rows.review_row(review, pr_id))
        for comment in github_fixture("review_comments"):
            upsert(conn, "review_comments", rows.review_comment_row(comment, pr_id))
        for comment in github_fixture("issue_comments"):
            upsert(conn, "issue_comments", rows.issue_comment_row(comment, pr_id))
        for seq, commit in enumerate(github_fixture("commits")):
            upsert(
                conn,
                "commits",
                rows.commit_row(commit, pr_id, seq),
                key=("pr_id", "sha"),
            )
        for event in rows.event_rows(github_fixture("timeline"), pr_id):
            upsert(conn, "pr_events", event)
        # The list row came after the detail row in real runs too: size fields must survive.
        upsert(
            conn,
            "pull_requests",
            rows.pull_request_row(list_item(github_fixture, COPILOT_PR)),
        )
        additions = conn.execute(
            "SELECT additions FROM pull_requests WHERE id = ?", (pr_id,)
        ).fetchone()[0]
        assert additions == 126
        assert conn.execute("SELECT COUNT(*) FROM pr_events").fetchone()[0] > 0
    finally:
        conn.close()
