"""Collect the pull requests of one repository into the database.

Steps: list the PRs (newest first) -> detect which are AI-written -> for the newest
AI PRs in the date window fetch details, reviews, comments, commits and timeline.
Everything for one PR is fetched BEFORE anything is written, then stored in a single
transaction: a failure leaves no half-written PR, and the PR is retried next run.
"""

import logging
import sqlite3
from dataclasses import dataclass
from typing import Any

from review_miner import rows
from review_miner.config import REPO_NAME
from review_miner.db import upsert, utc_now
from review_miner.detect import Rules, run_detect
from review_miner.github import GitHubClient, GitHubError

log = logging.getLogger(__name__)

REQUESTS_PER_PR = (
    7  # estimate for the log: the detail and 5 lists (6 requests) plus extra pages
)
MAX_LISTED_COMMITS = 250  # GitHub returns at most 250 commits per pull request
CHILD_TABLES = ("pr_events", "commits", "review_comments", "issue_comments", "reviews")


@dataclass(frozen=True)
class RepoSummary:
    """What collect_repo did for one repository."""

    repo: str
    listed: int  # PRs stored from the list endpoint (everything not older than `since`)
    targets: int  # AI PRs in the window, after the max_ai_prs cap
    need_details: int  # of those, the ones that were new or changed
    fetched: int
    failed: int


@dataclass(frozen=True)
class PullRequestData:
    """Everything GitHub says about one pull request."""

    detail: dict[str, Any]
    reviews: list[Any]
    review_comments: list[Any]
    issue_comments: list[Any]
    commits: list[Any]
    timeline: list[Any]


def collect_repo(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    repo: str,
    *,
    since: str,
    until: str,
    max_ai_prs: int,
    per_page: int,
    list_only: bool = False,
) -> RepoSummary:
    """Collect one repository ("owner/name"). since/until are ISO dates, inclusive.

    The sample is the newest max_ai_prs AI PRs created in [since, until]; of those, only
    PRs that are new or changed since the last run are fetched (so unchanged PRs use up
    cap slots but cost no requests, and a rerun is free). A PR that drops out of the
    newest max_ai_prs keeps its stored data.

    repos.collected_at is set only when every PR succeeded, so "collected" means complete.
    Raises GitHubError if the repository itself or its PR list cannot be read;
    a failure on a single PR is logged and counted instead. ValueError for bad arguments.
    """
    if not REPO_NAME.fullmatch(repo):
        raise ValueError(f"repo must look like owner/name, got {repo!r}")
    if max_ai_prs < 1:
        raise ValueError(f"max_ai_prs must be at least 1, got {max_ai_prs}")
    repo_id = _store_repo(conn, client, repo)
    listed = _store_pull_request_list(conn, client, repo, since, per_page)
    run_detect(conn, rules, repo_id)
    targets = _select_targets(conn, repo_id, since, until, max_ai_prs)
    need = [t for t in targets if t["details_updated_at"] != t["updated_at"]]
    log.info(
        "%s: %d AI PRs in window, %d need details (~%d requests)",
        repo,
        len(targets),
        len(need),
        len(need) * REQUESTS_PER_PR,
    )
    summary = RepoSummary(repo, listed, len(targets), len(need), 0, 0)
    if list_only:
        return summary

    fetched = failed = 0
    try:
        for target in need:
            if _collect_pull_request(conn, client, repo, target["number"], per_page):
                fetched += 1
            else:
                failed += 1
    finally:
        # Even after an unexpected error: new comments must get their bot / noise flags.
        run_detect(conn, rules, repo_id)
    if failed == 0:
        with conn:
            conn.execute(
                "UPDATE repos SET collected_at = ? WHERE id = ?", (utc_now(), repo_id)
            )
    return RepoSummary(repo, listed, len(targets), len(need), fetched, failed)


def _store_repo(conn: sqlite3.Connection, client: GitHubClient, repo: str) -> int:
    """Read the repository itself, store it and return its id."""
    try:
        row = rows.repo_row(client.get(f"/repos/{repo}").data)
    except KeyError as error:
        raise GitHubError(
            f"unexpected answer for repository {repo}: no {error}"
        ) from None
    with conn:
        upsert(conn, "repos", row)
    return int(row["id"])


def _store_pull_request_list(
    conn: sqlite3.Connection, client: GitHubClient, repo: str, since: str, per_page: int
) -> int:
    """Store PRs from the list endpoint until one is older than since. Returns how many."""
    params = {
        "state": "all",
        "sort": "created",
        "direction": "desc",
        "per_page": per_page,
    }
    try:
        # Network first: no write transaction stays open while pages are being fetched.
        items = []
        for item in client.get_all(f"/repos/{repo}/pulls", params):
            if item["created_at"][:10] < since:
                break  # the list is newest first, so everything after is older too
            items.append(item)
        with conn:
            for item in items:
                upsert(conn, "pull_requests", rows.pull_request_row(item))
    except KeyError as error:
        raise GitHubError(f"unexpected pull request in {repo}: no {error}") from None
    return len(items)


def _select_targets(
    conn: sqlite3.Connection, repo_id: int, since: str, until: str, max_ai_prs: int
) -> list[sqlite3.Row]:
    """The newest AI PRs created inside [since, until]."""
    return conn.execute(
        "SELECT id, number, updated_at, details_updated_at FROM pull_requests "
        "WHERE repo_id = ? AND is_ai = 1 AND substr(created_at, 1, 10) BETWEEN ? AND ? "
        "ORDER BY created_at DESC LIMIT ?",
        (repo_id, since, until, max_ai_prs),
    ).fetchall()


def _collect_pull_request(
    conn: sqlite3.Connection,
    client: GitHubClient,
    repo: str,
    number: int,
    per_page: int,
) -> bool:
    """Fetch and store one PR. Returns False (after a warning) if it could not be done."""
    try:
        data = _fetch_pull_request(client, repo, number, per_page)
        _store_pull_request(conn, data)
    except GitHubError as error:
        log.warning("%s#%d skipped, will be retried next run: %s", repo, number, error)
        return False
    except KeyError as error:
        # Normally a field GitHub did not send; if it repeats for every PR, suspect rows.py.
        log.error("%s#%d skipped: unexpected API answer, no %s", repo, number, error)
        return False
    return True


def _fetch_pull_request(
    client: GitHubClient, repo: str, number: int, per_page: int
) -> PullRequestData:
    """All network requests for one PR (nothing is written here)."""
    pulls = f"/repos/{repo}/pulls/{number}"
    issues = f"/repos/{repo}/issues/{number}"
    page = {"per_page": per_page}
    return PullRequestData(
        detail=client.get(pulls).data,
        reviews=list(client.get_all(f"{pulls}/reviews", page)),
        review_comments=list(client.get_all(f"{pulls}/comments", page)),
        issue_comments=list(client.get_all(f"{issues}/comments", page)),
        commits=list(client.get_all(f"{pulls}/commits", page)),
        timeline=list(client.get_all(f"{issues}/timeline", page)),
    )


def _store_pull_request(conn: sqlite3.Connection, data: PullRequestData) -> None:
    """Replace everything stored for one PR, in one transaction (rolled back on any error)."""
    pr = rows.pull_request_row(data.detail)
    pr_id = pr["id"]
    if (pr.get("commits_count") or 0) > MAX_LISTED_COMMITS:
        log.warning(
            "PR %s has %d commits: GitHub lists only the first %d",
            data.detail.get("html_url"),
            pr["commits_count"],
            MAX_LISTED_COMMITS,
        )
    dismissed = rows.dismissed_states(data.timeline)
    with conn:
        upsert(
            conn,
            "pull_requests",
            {
                **pr,
                "details_fetched_at": utc_now(),
                "details_updated_at": pr["updated_at"],
            },
        )
        for table in CHILD_TABLES:  # names come from our constant, never from input
            conn.execute(f"DELETE FROM {table} WHERE pr_id = ?", (pr_id,))
        for review in data.reviews:
            row = rows.review_row(review, pr_id)
            if row["id"] in dismissed:
                row["original_state"] = dismissed[row["id"]]
            upsert(conn, "reviews", row)
        for comment in data.review_comments:
            upsert(conn, "review_comments", rows.review_comment_row(comment, pr_id))
        for comment in data.issue_comments:
            upsert(conn, "issue_comments", rows.issue_comment_row(comment, pr_id))
        for seq, commit in enumerate(data.commits):
            upsert(
                conn,
                "commits",
                rows.commit_row(commit, pr_id, seq),
                key=("pr_id", "sha"),
            )
        for event in rows.event_rows(data.timeline, pr_id):
            upsert(conn, "pr_events", event)
