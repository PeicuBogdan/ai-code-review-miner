"""Numbers for the report: review metrics per AI PR and the top problems from human labels.

The population is every AI PR whose details were fetched. Facts are loaded once per PR
(load_pr_facts), then summarize() turns any subset of them into medians and ratios, so the
total and the per-repository rows use the same code.
Definitions follow the design (section 3.5); medians always come with the N they are based on.
"""

import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import NamedTuple

from review_miner.labels import NOISE_LABEL

START_EVENTS = (
    "ready_for_review",
    "review_requested",
)  # review clock starts at the first one
NOT_PROBLEMS = (NOISE_LABEL, "other")  # labels left out of the top problems


class Ratio(NamedTuple):
    """k of n (n can be 0: then there is no percentage)."""

    k: int
    n: int


@dataclass(frozen=True)
class PrFacts:
    """What the metrics need to know about one AI PR."""

    pr_id: int
    repo: str
    agent: str | None
    state: str  # merged | closed (without merge) | open
    hours_to_merge: float | None
    feedback: int  # human feedback comments (0 included)
    lines_changed: int
    has_human_review: bool  # a non-bot review by someone other than the author
    changes_requested: bool  # one of those reviews is or was CHANGES_REQUESTED
    rounds: int  # rework rounds, see rework_rounds()
    force_pushed: bool  # commit order may be rewritten: rounds are approximate
    agent_restarted: bool  # copilot_work_started after the first human feedback
    hours_to_first_review: float | None  # negative = feedback while still a draft


@dataclass(frozen=True)
class ReviewMetrics:
    """Medians and ratios of one group of PRs."""

    prs: int
    merged: int
    closed_unmerged: int
    open: int
    changes_requested: Ratio  # of closed PRs with a human review
    with_rework: Ratio  # of PRs with human feedback
    median_rounds: float | None  # over PRs with human feedback
    force_pushed: int  # of PRs with human feedback (their rounds are approximate)
    agent_restarted: Ratio  # Copilot PRs with human feedback
    median_hours_to_first_review: float | None
    first_review_n: int
    first_review_negative: int  # excluded from the median, counted here
    median_hours_to_merge: float | None
    merge_rate: Ratio  # merged of all closed
    median_feedback: float | None
    no_feedback: Ratio
    feedback_per_100_lines: float | None


@dataclass(frozen=True)
class Quote:
    """A human comment to show in the report (untrusted text: escape before printing)."""

    body: str
    url: str


@dataclass(frozen=True)
class Problem:
    """One category of the top problems."""

    category: str
    comments: int
    prs: int  # distinct PRs
    quotes: tuple[Quote, ...]


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)  # Python 3.11 accepts GitHub's trailing "Z"


def _hours(start: str, end: str) -> float:
    return (_time(end) - _time(start)).total_seconds() / 3600


def rework_rounds(events: list[tuple[str, str]]) -> int:
    """Count rounds in (time, kind) events, kind 'feedback' or 'commit'.

    A round is human feedback followed by at least one new commit. Several comments before
    the next commit are one round. Events are sorted here; at the same time a commit sorts
    before feedback, so it does not count as an answer to it.
    """
    rounds = 0
    waiting = False  # feedback seen that no commit has answered yet
    for _, kind in sorted(events):
        if kind == "feedback":
            waiting = True
        elif waiting:
            rounds += 1
            waiting = False
    return rounds


def _grouped(conn: sqlite3.Connection, sql: str) -> dict[int, list[sqlite3.Row]]:
    groups: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in conn.execute(sql):
        groups[row["pr_id"]].append(row)
    return groups


def load_pr_facts(conn: sqlite3.Connection) -> list[PrFacts]:
    """One PrFacts per AI PR with details, ordered by PR id."""
    prs = conn.execute(
        "SELECT p.id, r.full_name AS repo, p.ai_agent, p.state, p.created_at, p.merged_at, "
        "COALESCE(p.additions, 0) + COALESCE(p.deletions, 0) AS lines "
        "FROM pull_requests p JOIN repos r ON r.id = p.repo_id "
        "WHERE p.is_ai = 1 AND p.details_fetched_at IS NOT NULL ORDER BY p.id"
    ).fetchall()
    feedback = _grouped(conn, "SELECT pr_id, created_at FROM human_feedback")
    commits = _grouped(
        conn,
        "SELECT pr_id, committed_at FROM commits "
        "WHERE is_merge = 0 AND committed_at IS NOT NULL",
    )
    # A review's state is a human action even when its text was filtered as noise.
    reviews = _grouped(
        conn,
        "SELECT r.pr_id, r.state, r.original_state, r.submitted_at "
        "FROM reviews r JOIN pull_requests p ON p.id = r.pr_id "
        "WHERE r.author_is_bot = 0 AND r.state <> 'PENDING' "
        "AND r.author_login IS NOT p.author_login",
    )
    events = _grouped(conn, "SELECT pr_id, event, created_at FROM pr_events")
    return [
        _facts(
            pr,
            feedback[pr["id"]],
            commits[pr["id"]],
            reviews[pr["id"]],
            events[pr["id"]],
        )
        for pr in prs
    ]


def _facts(
    pr: sqlite3.Row,
    feedback: list[sqlite3.Row],
    commits: list[sqlite3.Row],
    reviews: list[sqlite3.Row],
    events: list[sqlite3.Row],
) -> PrFacts:
    feedback_times = [row["created_at"] for row in feedback]
    first_feedback = min(feedback_times, default=None)

    timeline = [(t, "feedback") for t in feedback_times]
    timeline += [(row["committed_at"], "commit") for row in commits]

    starts = [row["created_at"] for row in events if row["event"] in START_EVENTS]
    start = min(starts, default=pr["created_at"])
    review_times = [row["submitted_at"] for row in reviews if row["submitted_at"]]
    end = min(review_times + feedback_times, default=None)

    restarted = first_feedback is not None and any(
        row["event"] == "copilot_work_started" and row["created_at"] > first_feedback
        for row in events
    )
    if pr["merged_at"]:
        state = "merged"
    else:
        state = "open" if pr["state"] == "open" else "closed"
    return PrFacts(
        pr_id=pr["id"],
        repo=pr["repo"],
        agent=pr["ai_agent"],
        state=state,
        hours_to_merge=_hours(pr["created_at"], pr["merged_at"])
        if pr["merged_at"]
        else None,
        feedback=len(feedback),
        lines_changed=pr["lines"],
        has_human_review=bool(reviews),
        changes_requested=any(
            "CHANGES_REQUESTED" in (row["state"], row["original_state"])
            for row in reviews
        ),
        rounds=rework_rounds(timeline),
        force_pushed=any(row["event"] == "head_ref_force_pushed" for row in events),
        agent_restarted=restarted,
        hours_to_first_review=_hours(start, end) if end else None,
    )


def _median(values: list[float] | list[int]) -> float | None:
    return median(values) if values else None


def summarize(facts: list[PrFacts]) -> ReviewMetrics:
    """Medians and ratios of a group of PRs (pure: no database)."""
    merged = [f for f in facts if f.state == "merged"]
    closed = [f for f in facts if f.state != "open"]
    reviewed_closed = [f for f in closed if f.has_human_review]
    with_feedback = [f for f in facts if f.feedback > 0]
    copilot = [f for f in with_feedback if f.agent == "copilot"]
    waits = [
        f.hours_to_first_review for f in facts if f.hours_to_first_review is not None
    ]
    lines = sum(f.lines_changed for f in facts)
    return ReviewMetrics(
        prs=len(facts),
        merged=len(merged),
        closed_unmerged=len(closed) - len(merged),
        open=len(facts) - len(closed),
        changes_requested=Ratio(
            sum(f.changes_requested for f in reviewed_closed), len(reviewed_closed)
        ),
        with_rework=Ratio(sum(f.rounds > 0 for f in with_feedback), len(with_feedback)),
        median_rounds=_median([f.rounds for f in with_feedback]),
        force_pushed=sum(f.force_pushed for f in with_feedback),
        agent_restarted=Ratio(sum(f.agent_restarted for f in copilot), len(copilot)),
        median_hours_to_first_review=_median([w for w in waits if w >= 0]),
        first_review_n=sum(w >= 0 for w in waits),
        first_review_negative=sum(w < 0 for w in waits),
        median_hours_to_merge=_median(
            [f.hours_to_merge for f in merged if f.hours_to_merge is not None]
        ),
        merge_rate=Ratio(len(merged), len(closed)),
        median_feedback=_median([f.feedback for f in facts]),
        no_feedback=Ratio(sum(f.feedback == 0 for f in facts), len(facts)),
        feedback_per_100_lines=(
            100 * sum(f.feedback for f in facts) / lines if lines else None
        ),
    )


def top_problems(
    conn: sqlite3.Connection, n: int = 3, quotes: int = 2
) -> list[Problem]:
    """The n most frequent human-labelled categories (noise and 'other' left out).

    Ranked by comments, then distinct PRs, then name. Quotes are the shortest comments,
    one per distinct PR, so the choice is repeatable.
    """
    placeholders = ", ".join("?" for _ in NOT_PROBLEMS)
    rows = conn.execute(
        "SELECT c.category, f.pr_id, f.source, f.source_id, f.body, f.html_url "
        "FROM classifications c JOIN human_feedback f "
        "ON f.source = c.source AND f.source_id = c.source_id "
        "WHERE c.method = 'human' AND c.prompt_version = '' "
        f"AND c.category NOT IN ({placeholders})",
        NOT_PROBLEMS,
    ).fetchall()
    by_category: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_category[row["category"]].append(row)

    problems = []
    for category, comments in by_category.items():
        shortest = sorted(
            comments,
            key=lambda r: (
                len(" ".join(r["body"].split())),
                r["source"],
                r["source_id"],
            ),
        )
        picked: list[Quote] = []
        seen: set[int] = set()
        for row in shortest:
            if row["pr_id"] not in seen and len(picked) < quotes:
                seen.add(row["pr_id"])
                picked.append(Quote(row["body"], row["html_url"]))
        prs = len({row["pr_id"] for row in comments})
        problems.append(Problem(category, len(comments), prs, tuple(picked)))
    problems.sort(key=lambda p: (-p.comments, -p.prs, p.category))
    return problems[:n]


def label_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Human labels of real feedback per category (noise left out), most frequent first."""
    rows = conn.execute(
        "SELECT category, COUNT(*) AS n FROM classifications "
        "WHERE method = 'human' AND prompt_version = '' AND category <> ? "
        "GROUP BY category ORDER BY n DESC, category",
        (NOISE_LABEL,),
    ).fetchall()
    return {row["category"]: row["n"] for row in rows}
