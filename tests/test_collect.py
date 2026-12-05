"""Tests for review_miner.collect: a full collection run offline, on recorded fixtures."""

import copy
import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeResponse, FakeSession

from review_miner.collect import RepoSummary, collect_repo
from review_miner.config import load_config
from review_miner.db import connect
from review_miner.detect import Rules, build_rules
from review_miner.github import GitHubClient, GitHubError
from review_miner.http_cache import HttpCache

Fixture = Callable[[str], Any]
API = "https://api.example.com"
REPO = "dotnet/runtime"
BASE = f"{API}/repos/{REPO}"
LIST_URL = f"{BASE}/pulls?direction=desc&per_page=100&sort=created&state=all"
SINCE, UNTIL = "2026-08-01", "2026-11-05"
COPILOT_NUMBER = 136949


@pytest.fixture
def rules(root: Path) -> Rules:
    return build_rules(load_config(root / "config.yaml"))


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def client(tmp_path: Path, fake_session: FakeSession) -> Iterator[GitHubClient]:
    with HttpCache(tmp_path / "cache.sqlite") as cache:
        yield GitHubClient(
            "fake-token-value-123",
            cache,
            api_url=API,
            api_version="2022-11-28",
            timeout_s=5,
            max_retries=0,
            session=fake_session,
            sleep=lambda seconds: None,
        )


def run(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    **changes: Any,
) -> RepoSummary:
    settings: dict[str, Any] = {
        "since": SINCE,
        "until": UNTIL,
        "max_ai_prs": 100,
        "per_page": 100,
        "list_only": False,
    }
    return collect_repo(conn, client, rules, REPO, **{**settings, **changes})


def script_repo(
    session: FakeSession, github_fixture: Fixture, items: list[Any]
) -> None:
    """The repository answer and its PR list."""
    session.add(
        BASE, FakeResponse(body=github_fixture("pull_detail_copilot")["base"]["repo"])
    )
    session.add(LIST_URL, FakeResponse(body=items))


def script_details(
    session: FakeSession,
    number: int,
    detail: dict[str, Any],
    *,
    reviews: Sequence[Any] = (),
    review_comments: Sequence[Any] = (),
    issue_comments: Sequence[Any] = (),
    commits: Sequence[Any] = (),
    timeline: Sequence[Any] = (),
) -> None:
    """The six requests collect makes for one PR."""
    page = "?per_page=100"
    session.add(f"{BASE}/pulls/{number}", FakeResponse(body=detail))
    session.add(
        f"{BASE}/pulls/{number}/reviews{page}", FakeResponse(body=list(reviews))
    )
    session.add(
        f"{BASE}/pulls/{number}/comments{page}",
        FakeResponse(body=list(review_comments)),
    )
    session.add(
        f"{BASE}/issues/{number}/comments{page}",
        FakeResponse(body=list(issue_comments)),
    )
    session.add(
        f"{BASE}/pulls/{number}/commits{page}", FakeResponse(body=list(commits))
    )
    session.add(
        f"{BASE}/issues/{number}/timeline{page}", FakeResponse(body=list(timeline))
    )


def script_copilot_pr(session: FakeSession, github_fixture: Fixture) -> None:
    script_details(
        session,
        COPILOT_NUMBER,
        github_fixture("pull_detail_copilot"),
        reviews=github_fixture("reviews"),
        review_comments=github_fixture("review_comments"),
        issue_comments=github_fixture("issue_comments"),
        commits=github_fixture("commits"),
        timeline=github_fixture("timeline"),
    )


def fake_ai_pr(github_fixture: Fixture, number: int, created_at: str) -> dict[str, Any]:
    """A list item (Copilot author) copied from the fixture with another number and date."""
    item = copy.deepcopy(github_fixture("pulls_list")[0])
    item.update(
        id=number * 10, number=number, created_at=created_at, updated_at=created_at
    )
    return item


def count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def detail_urls(session: FakeSession) -> list[str]:
    return [
        c["url"]
        for c in session.calls
        if "/pulls/" in c["url"] or "/issues/" in c["url"]
    ]


def test_full_run_stores_the_ai_pr_with_everything_attached(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_copilot_pr(fake_session, github_fixture)

    summary = run(conn, client, rules)

    # Listed: the Copilot PR and the human PR; the July PR is older than `since`.
    assert summary == RepoSummary(REPO, 2, 1, 1, 1, 0)
    assert count(conn, "pull_requests") == 2
    pr = conn.execute(
        "SELECT * FROM pull_requests WHERE number = ?", (COPILOT_NUMBER,)
    ).fetchone()
    assert (pr["is_ai"], pr["ai_agent"]) == (1, "copilot")
    assert pr["additions"] == 126
    assert pr["details_updated_at"] == pr["updated_at"]
    assert count(conn, "reviews") == 5
    assert count(conn, "review_comments") == 5
    assert count(conn, "issue_comments") == 5
    assert count(conn, "commits") == 5
    assert count(conn, "pr_events") > 0
    assert conn.execute("SELECT collected_at FROM repos").fetchone()[0] is not None
    # Flags set after the comments arrived: only the humans are feedback.
    authors = {
        r["author_login"]
        for r in conn.execute("SELECT author_login FROM human_feedback")
    }
    assert "davidwrighton" in authors
    assert "Copilot" not in authors


def test_listing_stops_at_the_first_pr_older_than_since(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    page2 = f"{BASE}/pulls?page=2"
    fake_session.add(
        BASE, FakeResponse(body=github_fixture("pull_detail_copilot")["base"]["repo"])
    )
    fake_session.add(
        LIST_URL,
        FakeResponse(
            body=github_fixture("pulls_list"),
            headers={"Link": f'<{page2}>; rel="next"'},
        ),
    )
    # Page 2 is not scripted: asking for it would fail the test.
    run(conn, client, rules, list_only=True)
    assert [c["url"] for c in fake_session.calls] == [BASE, LIST_URL]


def test_list_only_fetches_no_details(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    summary = run(conn, client, rules, list_only=True)
    assert (summary.targets, summary.need_details, summary.fetched) == (1, 1, 0)
    assert detail_urls(fake_session) == []
    assert count(conn, "reviews") == 0
    assert conn.execute("SELECT collected_at FROM repos").fetchone()[0] is None


def test_only_ai_prs_inside_the_window_get_details(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    summary = run(conn, client, rules, until="2026-11-03", list_only=True)
    assert summary.targets == 0  # the Copilot PR is from 2026-11-04: after `until`
    assert count(conn, "pull_requests") == 2  # still stored, just not fetched in detail


def test_limit_keeps_the_newest_ai_prs(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    items = [
        fake_ai_pr(github_fixture, 901, "2026-10-01T10:00:00Z"),
        fake_ai_pr(github_fixture, 903, "2026-10-03T10:00:00Z"),
        fake_ai_pr(github_fixture, 902, "2026-10-02T10:00:00Z"),
    ]
    script_repo(fake_session, github_fixture, items)
    for number in (903, 902):  # the two newest; 901 must not be requested
        detail = {**items[0], "number": number, "id": number * 10, "commits": 1}
        detail.update(additions=1, deletions=0, changed_files=1)
        script_details(fake_session, number, detail)
    summary = run(conn, client, rules, max_ai_prs=2)
    assert (summary.targets, summary.fetched) == (2, 2)
    fetched = {
        r["number"]
        for r in conn.execute(
            "SELECT number FROM pull_requests WHERE details_fetched_at IS NOT NULL"
        )
    }
    assert fetched == {902, 903}


def test_rerun_with_unchanged_updated_at_makes_no_detail_requests(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_copilot_pr(fake_session, github_fixture)
    run(conn, client, rules)
    calls_before = len(fake_session.calls)

    # No details are scripted: asking for them would fail the test.
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    summary = run(conn, client, rules)

    new_calls = len(fake_session.calls) - calls_before
    assert (summary.need_details, summary.fetched) == (0, 0)
    assert new_calls == 2  # the repository and the list, nothing else


def test_changed_pr_replaces_its_children(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_copilot_pr(fake_session, github_fixture)
    run(conn, client, rules)
    assert count(conn, "review_comments") == 5

    items = copy.deepcopy(github_fixture("pulls_list"))
    items[0]["updated_at"] = "2026-11-20T00:00:00Z"
    detail = copy.deepcopy(github_fixture("pull_detail_copilot"))
    detail["updated_at"] = "2026-11-20T00:00:00Z"
    script_repo(fake_session, github_fixture, items)
    script_details(
        fake_session,
        COPILOT_NUMBER,
        detail,
        review_comments=github_fixture("review_comments")[
            :2
        ],  # three were deleted on GitHub
        commits=github_fixture("commits")[:1],
    )
    summary = run(conn, client, rules)

    assert summary.fetched == 1
    assert count(conn, "review_comments") == 2
    assert count(conn, "commits") == 1
    assert count(conn, "reviews") == 0
    assert count(conn, "issue_comments") == 0


def test_failure_on_one_pr_warns_and_writes_nothing_for_it(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    items = [
        fake_ai_pr(github_fixture, 901, "2026-10-01T10:00:00Z"),
        fake_ai_pr(github_fixture, 902, "2026-10-02T10:00:00Z"),
    ]
    script_repo(fake_session, github_fixture, items)
    # 902 (newest) fails half way: its reviews arrive, then the comments endpoint answers 404.
    fake_session.add(
        f"{BASE}/pulls/902",
        FakeResponse(
            body={
                **items[1],
                "commits": 1,
                "additions": 1,
                "deletions": 0,
                "changed_files": 1,
            }
        ),
    )
    fake_session.add(
        f"{BASE}/pulls/902/reviews?per_page=100",
        FakeResponse(body=github_fixture("reviews")),
    )
    fake_session.add(
        f"{BASE}/pulls/902/comments?per_page=100",
        FakeResponse(404, body={"message": "Not Found"}),
    )
    detail = {
        **items[0],
        "commits": 1,
        "additions": 1,
        "deletions": 0,
        "changed_files": 1,
    }
    script_details(fake_session, 901, detail, reviews=github_fixture("reviews_claude"))

    with caplog.at_level(logging.WARNING):
        summary = run(conn, client, rules)

    assert (summary.fetched, summary.failed) == (1, 1)
    assert "902 skipped" in caplog.text
    failed = conn.execute(
        "SELECT details_fetched_at FROM pull_requests WHERE number = 902"
    ).fetchone()
    assert failed["details_fetched_at"] is None
    # Only PR 901 has reviews: none of 902's half-fetched data was written.
    owners = {r["pr_id"] for r in conn.execute("SELECT pr_id FROM reviews")}
    assert owners == {9010}
    # A run with a failure is not "complete": collected_at stays empty.
    assert conn.execute("SELECT collected_at FROM repos").fetchone()[0] is None


def test_a_failed_pr_is_fetched_again_on_the_next_run(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    fake_session.add(
        f"{BASE}/pulls/{COPILOT_NUMBER}",
        FakeResponse(404, body={"message": "Not Found"}),
    )
    assert run(conn, client, rules).failed == 1

    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_copilot_pr(fake_session, github_fixture)
    summary = run(conn, client, rules)
    assert (summary.need_details, summary.fetched, summary.failed) == (1, 1, 0)


def test_dismissed_review_keeps_its_original_state(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    reviews = github_fixture("reviews_claude")
    dismissed_id = reviews[0]["id"]
    timeline = [
        {
            "id": 1,
            "event": "review_dismissed",
            "created_at": "t",
            "dismissed_review": {
                "review_id": dismissed_id,
                "state": "changes_requested",
            },
        },
    ]
    reviews[0] = {**reviews[0], "state": "DISMISSED"}
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_details(
        fake_session,
        COPILOT_NUMBER,
        github_fixture("pull_detail_copilot"),
        reviews=reviews,
        timeline=timeline,
    )
    run(conn, client, rules)
    row = conn.execute(
        "SELECT state, original_state FROM reviews WHERE id = ?", (dismissed_id,)
    ).fetchone()
    assert (row["state"], row["original_state"]) == ("DISMISSED", "CHANGES_REQUESTED")
    others = conn.execute(
        "SELECT COUNT(*) FROM reviews WHERE original_state IS NOT NULL"
    ).fetchone()[0]
    assert others == 1


def test_pr_with_more_than_250_commits_warns(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    detail = {**github_fixture("pull_detail_copilot"), "commits": 300}
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_details(fake_session, COPILOT_NUMBER, detail)
    with caplog.at_level(logging.WARNING):
        run(conn, client, rules)
    assert "300 commits" in caplog.text
    assert "250" in caplog.text


def test_unexpected_api_shape_in_one_pr_is_skipped_with_a_warning(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    broken_review = {"id": 1}  # no state, no user
    script_details(
        fake_session,
        COPILOT_NUMBER,
        github_fixture("pull_detail_copilot"),
        reviews=[broken_review],
    )
    with caplog.at_level(logging.WARNING):
        summary = run(conn, client, rules)
    assert (summary.fetched, summary.failed) == (0, 1)
    assert "unexpected API answer" in caplog.text
    assert count(conn, "reviews") == 0


def test_repository_that_cannot_be_read_is_an_error(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
) -> None:
    fake_session.add(BASE, FakeResponse(404, body={"message": "Not Found"}))
    with pytest.raises(GitHubError, match="404"):
        run(conn, client, rules)


def test_list_item_with_missing_fields_gives_a_clear_error(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, [{"created_at": "2026-10-01T00:00:00Z"}])
    with pytest.raises(GitHubError, match="unexpected pull request"):
        run(conn, client, rules)


def sized(item: dict[str, Any]) -> dict[str, Any]:
    """A list item turned into a detail answer (adds the size fields)."""
    return {**item, "commits": 1, "additions": 1, "deletions": 0, "changed_files": 1}


def test_failed_refetch_keeps_the_old_data_and_the_old_marker(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_copilot_pr(fake_session, github_fixture)
    run(conn, client, rules)
    marker = conn.execute(
        "SELECT details_updated_at FROM pull_requests WHERE number = ?",
        (COPILOT_NUMBER,),
    ).fetchone()[0]

    changed = copy.deepcopy(github_fixture("pulls_list"))
    changed[0]["updated_at"] = "2026-11-20T00:00:00Z"
    script_repo(fake_session, github_fixture, changed)
    fake_session.add(
        f"{BASE}/pulls/{COPILOT_NUMBER}", FakeResponse(500)
    )  # the refetch fails
    summary = run(conn, client, rules)

    assert summary.failed == 1
    assert count(conn, "review_comments") == 5  # nothing was deleted
    row = conn.execute(
        "SELECT details_updated_at FROM pull_requests WHERE number = ?",
        (COPILOT_NUMBER,),
    ).fetchone()
    assert (
        row[0] == marker
    )  # still marked as older than GitHub's version: retried next time


def test_pr_that_stops_looking_like_ai_is_not_refetched_and_loses_its_signals(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    script_repo(fake_session, github_fixture, github_fixture("pulls_list"))
    script_copilot_pr(fake_session, github_fixture)
    run(conn, client, rules)
    assert count(conn, "ai_signals") > 0

    renamed = copy.deepcopy(github_fixture("pulls_list"))
    renamed[0]["user"] = {"login": "alice", "type": "User"}
    renamed[0]["head"] = {"ref": "alice/fix"}
    script_repo(fake_session, github_fixture, renamed)
    summary = run(conn, client, rules)

    assert summary.targets == 0
    assert count(conn, "ai_signals") == 0
    assert (
        conn.execute(
            "SELECT is_ai FROM pull_requests WHERE number = ?", (COPILOT_NUMBER,)
        ).fetchone()[0]
        == 0
    )


def test_window_boundaries_are_inclusive_and_later_prs_are_stored_but_not_fetched(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    items = [
        fake_ai_pr(github_fixture, 903, "2026-11-06T00:00:00Z"),  # after `until`
        fake_ai_pr(
            github_fixture, 902, "2026-11-05T23:59:59Z"
        ),  # last second of `until`
        fake_ai_pr(
            github_fixture, 901, "2026-08-01T00:00:00Z"
        ),  # first second of `since`
        fake_ai_pr(github_fixture, 900, "2026-07-31T23:59:59Z"),  # before `since`
    ]
    script_repo(fake_session, github_fixture, items)
    for number, item in ((902, items[1]), (901, items[2])):
        script_details(fake_session, number, sized(item))
    summary = run(conn, client, rules)

    assert (summary.listed, summary.targets, summary.fetched) == (3, 2, 2)
    stored = {r["number"] for r in conn.execute("SELECT number FROM pull_requests")}
    assert stored == {901, 902, 903}  # 900 is older than `since`: not stored


def test_cap_counts_unchanged_prs_too(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    old = fake_ai_pr(github_fixture, 901, "2026-10-01T10:00:00Z")
    new = fake_ai_pr(github_fixture, 902, "2026-10-02T10:00:00Z")
    script_repo(fake_session, github_fixture, [old])
    script_details(fake_session, 901, sized(old))
    run(conn, client, rules, max_ai_prs=1)

    script_repo(fake_session, github_fixture, [new, old])  # a newer PR appeared
    script_details(fake_session, 902, sized(new))  # 901 is not requested again
    summary = run(conn, client, rules, max_ai_prs=1)

    assert (summary.targets, summary.need_details, summary.fetched) == (1, 1, 1)
    assert count(conn, "pull_requests") == 2
    assert (
        conn.execute(
            "SELECT details_fetched_at FROM pull_requests WHERE number = 901"
        ).fetchone()[0]
        is not None
    )


def test_error_while_listing_stores_nothing(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    github_fixture: Fixture,
) -> None:
    page2 = f"{BASE}/pulls?page=2"
    fake_session.add(
        BASE, FakeResponse(body=github_fixture("pull_detail_copilot")["base"]["repo"])
    )
    fake_session.add(
        LIST_URL,
        FakeResponse(
            body=github_fixture("pulls_list")[:1],
            headers={"Link": f'<{page2}>; rel="next"'},
        ),
    )
    fake_session.add(page2, FakeResponse(500))
    with pytest.raises(GitHubError):
        run(conn, client, rules)
    assert count(conn, "pull_requests") == 0  # page 1 was not written either


@pytest.mark.parametrize(
    ("changes", "message"),
    [({"max_ai_prs": 0}, "max_ai_prs"), ({"max_ai_prs": -1}, "max_ai_prs")],
)
def test_bad_arguments_are_rejected_before_any_request(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
    changes: dict[str, Any],
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        run(conn, client, rules, **changes)
    assert fake_session.calls == []


def test_repo_name_is_validated(
    conn: sqlite3.Connection,
    client: GitHubClient,
    rules: Rules,
    fake_session: FakeSession,
) -> None:
    with pytest.raises(ValueError, match="owner/name"):
        collect_repo(
            conn,
            client,
            rules,
            "../etc/passwd",
            since=SINCE,
            until=UNTIL,
            max_ai_prs=1,
            per_page=100,
        )
    assert fake_session.calls == []
