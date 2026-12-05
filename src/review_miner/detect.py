"""Detect AI-agent pull requests, bot accounts and noise comments in the stored data.

Offline and free: it only reads and updates the database, so it can be re-run after
the rules in config.yaml change. Text from GitHub is untrusted input: detection uses
plain equality / prefix / substring matching, and only the patterns from our own
config.yaml are regular expressions.
"""

import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from review_miner.config import PATTERN_FLAGS
from review_miner.db import upsert
from review_miner.rows import is_bot_account

# Signal types in priority order: the first signal decides PullRequest.ai_agent.
SIGNAL_TYPES = ("author", "body_marker", "branch")

COMMENT_TABLES = ("reviews", "review_comments", "issue_comments")


@dataclass(frozen=True)
class AgentRules:
    """What identifies one coding agent (values exactly as written in config.yaml)."""

    name: str
    author_logins: tuple[str, ...]
    branch_prefixes: tuple[str, ...]
    body_markers: tuple[str, ...]


@dataclass(frozen=True)
class Rules:
    """All detection rules, built once from the config."""

    agents: tuple[AgentRules, ...]
    extra_bot_logins: frozenset[str]  # lower case
    ignore_patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class Signal:
    """One reason why a pull request counts as AI-written."""

    agent: str
    signal_type: str
    matched: str  # the configured value that matched


@dataclass(frozen=True)
class DetectSummary:
    """What run_detect looked at."""

    prs: int
    ai_prs: int


def build_rules(config: Mapping[str, Any]) -> Rules:
    """Build the rules from a validated config (see config.validate_config)."""
    detection = config["detection"]
    agents = tuple(
        AgentRules(
            name=name,
            author_logins=tuple(rules["author_logins"]),
            branch_prefixes=tuple(rules["branch_prefixes"]),
            body_markers=tuple(rules["body_markers"]),
        )
        for name, rules in detection["agents"].items()
    )
    return Rules(
        agents=agents,
        extra_bot_logins=frozenset(
            login.lower() for login in detection["extra_bot_logins"]
        ),
        ignore_patterns=tuple(
            re.compile(pattern, PATTERN_FLAGS)
            for pattern in config["feedback"]["ignore_patterns"]
        ),
    )


def is_bot(login: str | None, account_type: str | None, rules: Rules) -> bool:
    """A GitHub bot account, or a "User" account listed in detection.extra_bot_logins."""
    return (
        is_bot_account(login, account_type)
        or (login or "").lower() in rules.extra_bot_logins
    )


def is_noise(body: str | None, rules: Rules) -> bool:
    """True if the (stripped) text matches an ignore pattern, e.g. '@bugbot run'."""
    text = (body or "").strip()
    return any(pattern.search(text) for pattern in rules.ignore_patterns)


def find_signals(
    author_login: str | None, head_ref: str | None, body: str | None, rules: Rules
) -> list[Signal]:
    """All AI signals of a pull request, in priority order (author, body_marker, branch)."""
    login = (author_login or "").lower()
    branch = (head_ref or "").lower()
    text = (body or "").lower()
    signals = []
    for signal_type in SIGNAL_TYPES:
        for agent in rules.agents:
            if signal_type == "author":
                matches = [
                    v for v in agent.author_logins if login and v.lower() == login
                ]
            elif signal_type == "body_marker":
                matches = [v for v in agent.body_markers if v.lower() in text]
            else:
                matches = [
                    v for v in agent.branch_prefixes if branch.startswith(v.lower())
                ]
            signals.extend(Signal(agent.name, signal_type, value) for value in matches)
    return signals


def _pr_scope(repo_id: int | None) -> tuple[str, list[int]]:
    """SQL condition and parameters limiting a query to one repository (or all)."""
    if repo_id is None:
        return "1 = 1", []
    return "repo_id = ?", [repo_id]


def _detect_pull_requests(
    conn: sqlite3.Connection, rules: Rules, repo_id: int | None
) -> tuple[int, int]:
    """Recompute is_ai, ai_agent and ai_signals. Returns (PRs seen, AI PRs)."""
    where, params = _pr_scope(repo_id)
    prs = conn.execute(
        f"SELECT id, author_login, head_ref, body FROM pull_requests WHERE {where}",
        params,
    ).fetchall()
    ai_count = 0
    for pr in prs:
        signals = find_signals(pr["author_login"], pr["head_ref"], pr["body"], rules)
        if signals:
            ai_count += 1
        conn.execute(
            "UPDATE pull_requests SET is_ai = ?, ai_agent = ? WHERE id = ?",
            (int(bool(signals)), signals[0].agent if signals else None, pr["id"]),
        )
        conn.execute("DELETE FROM ai_signals WHERE pr_id = ?", (pr["id"],))
        for signal in signals:
            row = {
                "pr_id": pr["id"],
                "agent": signal.agent,
                "signal_type": signal.signal_type,
                "matched": signal.matched,
            }
            upsert(conn, "ai_signals", row, key=("pr_id", "signal_type", "matched"))
    return len(prs), ai_count


def _detect_comments(
    conn: sqlite3.Connection, rules: Rules, repo_id: int | None
) -> None:
    """Recompute author_is_bot and is_noise in reviews and both kinds of comments."""
    where, params = _pr_scope(repo_id)
    for table in COMMENT_TABLES:  # names come from our constant, never from input
        rows = conn.execute(
            f"SELECT id, author_login, author_type, body FROM {table} "
            f"WHERE pr_id IN (SELECT id FROM pull_requests WHERE {where})",
            params,
        ).fetchall()
        updates = [
            (
                int(is_bot(r["author_login"], r["author_type"], rules)),
                int(is_noise(r["body"], rules)),
                r["id"],
            )
            for r in rows
        ]
        conn.executemany(
            f"UPDATE {table} SET author_is_bot = ?, is_noise = ? WHERE id = ?", updates
        )


def run_detect(
    conn: sqlite3.Connection, rules: Rules, repo_id: int | None = None
) -> DetectSummary:
    """Recompute every detected column from the stored data (one transaction, idempotent).

    repo_id limits the work to one repository; None means all of them.
    """
    with conn:
        prs, ai_prs = _detect_pull_requests(conn, rules, repo_id)
        _detect_comments(conn, rules, repo_id)
    return DetectSummary(prs=prs, ai_prs=ai_prs)
