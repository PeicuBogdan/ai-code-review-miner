"""Tests for review_miner.rules (the real config.yaml rules, hand-written example comments)."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from review_miner.config import load_config
from review_miner.db import connect, upsert
from review_miner.rules import (
    CategoryRule,
    build_category_rules,
    classify_text,
    prose,
    run_rules,
)
from review_miner.taxonomy import CATEGORIES


@pytest.fixture
def rules(root: Path) -> tuple[CategoryRule, ...]:
    return build_category_rules(load_config(root / "config.yaml"))


def category_of(body: str, rules: tuple[CategoryRule, ...]) -> str | None:
    match = classify_text(body, rules)
    return match.category if match else None


def test_every_category_except_other_has_rules_in_priority_order(
    rules: tuple[CategoryRule, ...],
) -> None:
    names = [rule.category for rule in rules]
    assert set(names) == set(CATEGORIES) - {"other"}
    assert names[0] == "security" and names[-1] == "question"  # question is the weakest


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("This is vulnerable to SQL injection.", "security"),
        (
            "The API key is hardcoded here, please load it from the environment.",
            "security",
        ),
        ("CI is still failing on Linux.", "ci_failure"),
        ("@copilot fix the build errors", "ci_failure"),
        ("Please add a unit test for this branch.", "missing_tests"),
        ("There is no test covering the empty list.", "missing_tests"),
        ("What happens on a timeout? Please handle the exception.", "error_handling"),
        ("You need a null check before dereferencing.", "error_handling"),
        ("This diff is still way too big.", "scope_creep"),
        (
            "These edits are unrelated to the issue, move them to a separate PR.",
            "scope_creep",
        ),
        ("This helper is unused now, remove it.", "dead_or_duplicate_code"),
        ("This duplicates the existing parser.", "dead_or_duplicate_code"),
        ("Please follow the existing style of the other files.", "ignores_convention"),
        ("We usually prefer explicit types in this repo.", "ignores_convention"),
        ("Rename this variable, the name is confusing.", "readability_docs"),
        ("Typo in the docs.", "readability_docs"),
        ("This is wrong: the condition is inverted.", "correctness"),
        ("This will crash when the list is empty.", "correctness"),
        ("Why did you choose a dictionary here?", "question"),
        ("Out of curiosity, is this used elsewhere?", "question"),
    ],
)
def test_one_example_per_rule_family(
    body: str, expected: str, rules: tuple[CategoryRule, ...]
) -> None:
    assert category_of(body, rules) == expected


def test_the_first_category_in_config_order_wins(
    rules: tuple[CategoryRule, ...],
) -> None:
    # Both a security word and a missing-test phrase: security has the higher priority.
    assert category_of("Add a test: this has an injection hole.", rules) == "security"


def test_the_matching_pattern_is_returned_for_the_audit_trail(
    rules: tuple[CategoryRule, ...],
) -> None:
    match = classify_text("Possible XSS here", rules)
    assert match is not None and "xss" in match.pattern


@pytest.mark.parametrize(
    "body", ["", None, "   ", "Looks fine to me.", "@copilot please take a look"]
)
def test_no_match_gives_none_never_other(
    body: str | None, rules: tuple[CategoryRule, ...]
) -> None:
    assert classify_text(body, rules) is None


@pytest.mark.parametrize(
    "body",
    [
        "Can you check the naming here?",  # a polite request, not a question
        "@copilot could you take another look?",
        "@copilot please can you recheck",  # no question mark
    ],
)
def test_a_polite_request_without_a_topic_is_not_a_question(
    body: str, rules: tuple[CategoryRule, ...]
) -> None:
    assert category_of(body, rules) != "question"


def test_a_polite_request_goes_to_its_topic(rules: tuple[CategoryRule, ...]) -> None:
    assert (
        category_of("@copilot can you add a test for this?", rules) == "missing_tests"
    )


def test_a_question_that_mentions_a_topic_goes_to_the_topic(
    rules: tuple[CategoryRule, ...],
) -> None:
    assert category_of("Why is there no test for this?", rules) == "missing_tests"


def test_code_blocks_and_quoted_lines_are_ignored(
    rules: tuple[CategoryRule, ...],
) -> None:
    body = (
        "Use this instead:\n```suggestion\nif (x == null) throw new Exception();\n```"
    )
    assert prose(body) == "Use this instead:"
    assert category_of(body, rules) is None
    assert category_of("> this is wrong\nok", rules) is None
    assert prose("see\n```unclosed fence\nnull check") == "see"


def test_matching_ignores_case(rules: tuple[CategoryRule, ...]) -> None:
    assert category_of("SECURITY RISK", rules) == "security"


def test_pathological_input_stays_fast(rules: tuple[CategoryRule, ...]) -> None:
    nasty = "a? " * 20000 + "ci " + "fail " * 5000
    assert classify_text(nasty, rules) is not None  # and the test does not hang


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = connect(":memory:")
    upsert(connection, "repos", {"id": 1, "full_name": "o/r"})
    upsert(
        connection,
        "pull_requests",
        {
            "id": 10,
            "repo_id": 1,
            "number": 1,
            "title": "t",
            "state": "closed",
            "created_at": "t",
            "updated_at": "t",
            "html_url": "u",
            "author_login": "Copilot",
            "is_ai": 1,
        },
    )
    for comment_id, body in (
        (1, "Please add a test."),
        (2, "Looks good."),
        (3, "Why?"),
    ):
        upsert(
            connection,
            "issue_comments",
            {
                "id": comment_id,
                "pr_id": 10,
                "author_login": "bob",
                "author_is_bot": 0,
                "body": body,
                "created_at": "t",
                "html_url": "u",
            },
        )
    yield connection
    connection.close()


def stored(conn: sqlite3.Connection, method: str = "rules") -> list[tuple[int, str]]:
    rows = conn.execute(
        "SELECT source_id, category FROM classifications WHERE method = ? ORDER BY 1",
        (method,),
    )
    return [(r["source_id"], r["category"]) for r in rows]


def test_run_rules_stores_labels_only_for_matches(
    conn: sqlite3.Connection, rules: tuple[CategoryRule, ...]
) -> None:
    summary = run_rules(conn, rules)
    assert stored(conn) == [(1, "missing_tests"), (3, "question")]
    assert (summary.comments, summary.matched) == (3, 2)
    assert summary.by_category == {"missing_tests": 1, "question": 1}
    row = conn.execute("SELECT * FROM classifications WHERE source_id = 1").fetchone()
    assert row["matched"] and row["prompt_version"] == "" and row["confidence"] is None


def test_run_rules_is_idempotent_and_replaces_stale_labels(
    conn: sqlite3.Connection, rules: tuple[CategoryRule, ...]
) -> None:
    run_rules(conn, rules)
    conn.execute("UPDATE issue_comments SET body = 'Looks good.' WHERE id = 1")
    run_rules(conn, rules)
    run_rules(conn, rules)
    assert stored(conn) == [(3, "question")]  # the label of comment 1 is gone


def test_run_rules_never_touches_human_labels(
    conn: sqlite3.Connection, rules: tuple[CategoryRule, ...]
) -> None:
    human = {"source": "issue_comment", "source_id": 2, "method": "human"}
    human |= {"prompt_version": "", "category": "noise", "created_at": "t"}
    upsert(
        conn,
        "classifications",
        human,
        ("source", "source_id", "method", "prompt_version"),
    )
    run_rules(conn, rules)
    assert stored(conn, "human") == [(2, "noise")]
