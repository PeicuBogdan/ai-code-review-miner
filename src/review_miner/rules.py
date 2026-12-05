"""Classify human comments with the regex rules of config.yaml (offline, free, no LLM).

The rules are plain data: the first category (in config order) with a matching pattern wins,
and the winning pattern is stored so every label can be explained. A comment that nothing
matches gets no row at all: we never guess "other". Comment text is untrusted; only our own
patterns are regular expressions, and they use bounded gaps (.{0,N}) so they stay fast.
"""

import re
import sqlite3
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from review_miner.config import PATTERN_FLAGS
from review_miner.db import upsert, utc_now

METHOD = "rules"
# A fenced code block (an unclosed one runs to the end) and quoted lines are not the
# reviewer's own words about the code: "null" inside a snippet must not mean error_handling.
_CODE_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_QUOTED_LINE = re.compile(r"^[ \t]*>.*$", re.MULTILINE)


@dataclass(frozen=True)
class CategoryRule:
    """The patterns of one category, in the order written in config.yaml."""

    category: str
    patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class RuleMatch:
    """The category that won and the pattern text that decided it."""

    category: str
    pattern: str


@dataclass(frozen=True)
class RulesSummary:
    """What run_rules did."""

    comments: int
    matched: int
    by_category: dict[str, int]


def build_category_rules(config: Mapping[str, Any]) -> tuple[CategoryRule, ...]:
    """Build the rules from a validated config; config order is the priority order."""
    return tuple(
        CategoryRule(category, tuple(re.compile(p, PATTERN_FLAGS) for p in patterns))
        for category, patterns in config["classification"]["rules"].items()
    )


def prose(body: str | None) -> str:
    """The comment without code blocks and quoted lines."""
    return _QUOTED_LINE.sub("", _CODE_BLOCK.sub(" ", body or "")).strip()


def classify_text(
    body: str | None, rules: tuple[CategoryRule, ...]
) -> RuleMatch | None:
    """The first matching category, or None if no rule matches."""
    text = prose(body)
    for rule in rules:
        for pattern in rule.patterns:
            if pattern.search(text):
                return RuleMatch(rule.category, pattern.pattern)
    return None


def run_rules(
    conn: sqlite3.Connection, rules: tuple[CategoryRule, ...]
) -> RulesSummary:
    """Rewrite every method='rules' label from the stored comments (one transaction, idempotent).

    Human labels are never touched.
    """
    rows = conn.execute(
        "SELECT source, source_id, body FROM human_feedback ORDER BY source, source_id"
    ).fetchall()
    now = utc_now()
    counts: Counter[str] = Counter()
    key = ("source", "source_id", "method", "prompt_version")
    with conn:
        conn.execute("DELETE FROM classifications WHERE method = ?", (METHOD,))
        for row in rows:
            match = classify_text(row["body"], rules)
            if match is None:
                continue
            counts[match.category] += 1
            label = {
                "source": row["source"],
                "source_id": row["source_id"],
                "method": METHOD,
                "prompt_version": "",
                "category": match.category,
                "matched": match.pattern,
                "created_at": now,
            }
            upsert(conn, "classifications", label, key)
    return RulesSummary(
        comments=len(rows), matched=sum(counts.values()), by_category=dict(counts)
    )
