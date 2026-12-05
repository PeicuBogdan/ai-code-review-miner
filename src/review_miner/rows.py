"""Turn GitHub API JSON into table rows (plain dicts with the columns of schema.sql).

Everything here is pure: no network, no database. Rows only contain columns the API
provides, so upserting a row never overwrites columns that other code fills in later
(is_ai, is_noise, original_state, details_fetched_at, ...).
"""

import json
from collections.abc import Iterable, Mapping
from typing import Any

# Timeline events worth keeping; "committed", "reviewed" and "commented" already
# have their own tables.
KEPT_EVENTS = frozenset(
    {
        "ready_for_review",
        "review_requested",
        "convert_to_draft",
        "copilot_work_started",
        "copilot_work_finished",
        "copilot_work_finished_failure",
        "head_ref_force_pushed",
    }
)

Json = Mapping[str, Any]
Row = dict[str, Any]


def is_bot_account(login: str | None, account_type: str | None) -> bool:
    """True for accounts GitHub itself marks as bots (type Bot or a '[bot]' login).

    Bots that GitHub types as "User" are added later from config (detect.py).
    """
    return account_type == "Bot" or (login or "").lower().endswith("[bot]")


def _login_and_type(user: Json | None) -> tuple[str | None, str | None]:
    """(login, type) of an account; deleted accounts (null or 'ghost') give (None, None)."""
    if not user or user.get("login") in (None, "ghost"):
        return None, None
    return user["login"], user.get("type")


def _author(user: Json | None) -> Row:
    """Author columns shared by reviews and comments."""
    login, account_type = _login_and_type(user)
    return {
        "author_login": login,
        "author_type": account_type,
        "author_is_bot": int(is_bot_account(login, account_type)),
    }


def repo_row(repo: Json) -> Row:
    """repos row from GET /repos/{owner}/{name} or the base.repo of a pull request."""
    return {"id": repo["id"], "full_name": repo["full_name"]}


def pull_request_row(pr: Json) -> Row:
    """pull_requests row from the list or the detail endpoint.

    The detail endpoint adds size fields; they are only included when present, so a
    later list row does not erase them.
    """
    login, account_type = _login_and_type(pr.get("user"))
    row: Row = {
        "id": pr["id"],
        "repo_id": pr["base"]["repo"]["id"],
        "number": pr["number"],
        "title": pr["title"],
        "body": pr.get("body"),
        "author_login": login,
        "author_type": account_type,
        "state": pr["state"],
        "draft": int(bool(pr.get("draft"))),
        "head_ref": pr["head"]["ref"],
        "labels": json.dumps(
            [label["name"] for label in pr["labels"]], ensure_ascii=False
        ),
        "created_at": pr["created_at"],
        "updated_at": pr["updated_at"],
        "merged_at": pr.get("merged_at"),
        "closed_at": pr.get("closed_at"),
        "html_url": pr["html_url"],
    }
    if "additions" in pr:  # detail endpoint only
        row["commits_count"] = pr["commits"]
        row["additions"] = pr["additions"]
        row["deletions"] = pr["deletions"]
        row["changed_files"] = pr["changed_files"]
    return row


def review_row(review: Json, pr_id: int) -> Row:
    """reviews row. original_state comes from the timeline (see dismissed_states)."""
    return {
        "id": review["id"],
        "pr_id": pr_id,
        **_author(review.get("user")),
        "author_association": review.get("author_association"),
        "state": review["state"],
        "body": review.get("body"),
        "submitted_at": review.get("submitted_at"),  # missing on PENDING reviews
        "commit_id": review.get("commit_id"),
        "html_url": review.get("html_url"),
    }


def review_comment_row(comment: Json, pr_id: int) -> Row:
    """review_comments row (inline comment on the diff)."""
    return {
        "id": comment["id"],
        "pr_id": pr_id,
        "review_id": comment.get("pull_request_review_id"),
        "in_reply_to_id": comment.get("in_reply_to_id"),
        **_author(comment.get("user")),
        "author_association": comment.get("author_association"),
        "path": comment["path"],
        "line": comment.get("line"),  # null when the code changed since
        "original_line": comment.get("original_line"),
        "diff_hunk": comment.get("diff_hunk"),
        "body": comment["body"],
        "created_at": comment["created_at"],
        "html_url": comment["html_url"],
    }


def issue_comment_row(comment: Json, pr_id: int) -> Row:
    """issue_comments row (conversation comment on the pull request)."""
    return {
        "id": comment["id"],
        "pr_id": pr_id,
        **_author(comment.get("user")),
        "author_association": comment.get("author_association"),
        "body": comment["body"],
        "created_at": comment["created_at"],
        "html_url": comment["html_url"],
    }


def commit_row(commit: Json, pr_id: int, seq: int) -> Row:
    """commits row; seq is the position in the PR's commit list (0 = first)."""
    login, _ = _login_and_type(commit.get("author"))  # null if the email is not linked
    git = commit["commit"]
    return {
        "pr_id": pr_id,
        "sha": commit["sha"],
        "seq": seq,
        "author_login": login,
        "authored_at": git["author"]["date"],
        "committed_at": git["committer"]["date"],
        "is_merge": int(len(commit.get("parents", [])) > 1),
        "message": git["message"],
    }


def event_rows(timeline: Iterable[Json], pr_id: int) -> list[Row]:
    """pr_events rows for the kept event types (events without an id are skipped)."""
    rows = []
    for event in timeline:
        if event.get("event") not in KEPT_EVENTS or event.get("id") is None:
            continue
        actor_login, _ = _login_and_type(event.get("actor"))
        rows.append(
            {
                "id": event["id"],
                "pr_id": pr_id,
                "event": event["event"],
                "actor_login": actor_login,
                "created_at": event["created_at"],
            }
        )
    return rows


def dismissed_states(timeline: Iterable[Json]) -> dict[int, str]:
    """Map review id -> the state it had before it was dismissed (from review_dismissed events)."""
    states = {}
    for event in timeline:
        dismissed = event.get("dismissed_review")
        if event.get("event") == "review_dismissed" and dismissed:
            states[dismissed["review_id"]] = str(dismissed["state"]).upper()
    return states
