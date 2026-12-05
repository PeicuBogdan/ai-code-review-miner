"""Tests for review_miner.evaluate (numbers worked out by hand)."""

import sqlite3
from collections.abc import Iterator

import pytest

from review_miner.db import connect, upsert
from review_miner.evaluate import evaluate, format_evaluation
from review_miner.labels import LabelError

KEY = ("source", "source_id", "method", "prompt_version")


def label(conn: sqlite3.Connection, source_id: int, method: str, category: str) -> None:
    row = {"source": "issue_comment", "source_id": source_id, "method": method}
    row |= {"prompt_version": "", "category": category, "created_at": "t"}
    upsert(conn, "classifications", row, KEY)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    """10 human labels: 2 noise, 8 real. Rules matched ids 1-5 and 9 (noise)."""
    connection = connect(":memory:")
    human = {
        1: "security", 2: "security", 3: "missing_tests", 4: "correctness",
        5: "question", 6: "correctness", 7: "other", 8: "readability_docs",
        9: "noise", 10: "noise",
    }  # fmt: skip
    rules = {1: "security", 2: "correctness", 3: "missing_tests", 4: "correctness",
             5: "readability_docs", 9: "question"}  # fmt: skip
    for source_id, category in human.items():
        label(connection, source_id, "human", category)
    for source_id, category in rules.items():
        label(connection, source_id, "rules", category)
    yield connection
    connection.close()


def test_counts_noise_separately_and_excludes_it(conn: sqlite3.Connection) -> None:
    ev = evaluate(conn)
    assert (ev.labelled, ev.noise, ev.noise_matched, ev.evaluated) == (10, 2, 1, 8)


def test_coverage_precision_and_accuracy(conn: sqlite3.Connection) -> None:
    ev = evaluate(conn)
    # matched among the 8 real: ids 1-5 -> 5; agreeing: 1, 3, 4 -> 3
    assert (ev.covered, ev.covered_correct) == (5, 3)
    # accuracy: ids 1, 3, 4 agree; id 7 is human "other" and unmatched -> counts as agreement
    assert ev.correct == 4


def test_per_category_numbers(conn: sqlite3.Connection) -> None:
    stats = {c.category: c for c in evaluate(conn).per_category}
    sec = stats["security"]
    assert (sec.support, sec.predicted, sec.correct) == (2, 1, 1)
    assert (sec.precision, sec.recall) == (1.0, 0.5)
    corr = stats["correctness"]  # human 4, 6; rules 2, 4
    assert (corr.support, corr.predicted, corr.correct) == (2, 2, 1)
    assert (corr.precision, corr.recall) == (0.5, 0.5)
    other = stats["other"]  # human 7; rules: unmatched 6, 7, 8
    assert (other.support, other.predicted, other.correct) == (1, 3, 1)
    assert (
        stats["question"].precision is None
    )  # the rules never said "question" on real rows
    assert "noise" not in stats


def test_confusions_are_ranked_and_exclude_agreements(conn: sqlite3.Connection) -> None:
    confusions = evaluate(conn).confusions
    assert ("security", "correctness", 1) in confusions
    assert ("correctness", "other", 1) in confusions
    assert all(human != rules for human, rules, _ in confusions)
    assert [n for _, _, n in confusions] == sorted(
        (n for _, _, n in confusions), reverse=True
    )


def test_text_report_mentions_every_number_block(conn: sqlite3.Connection) -> None:
    text = format_evaluation(evaluate(conn))
    assert "noise (excluded below): 2 (20%)" in text
    assert "coverage (a rule matched): 5/8 (62%)" in text
    assert "precision on matched: 3/5 (60%)" in text
    assert "accuracy (no match = other): 4/8 (50%)" in text
    assert "human -> rules" in text


def test_only_noise_has_no_division_by_zero() -> None:
    connection = connect(":memory:")
    label(connection, 1, "human", "noise")
    label(connection, 1, "rules", "question")
    text = format_evaluation(evaluate(connection))
    assert "evaluated: 0 real comments" in text and "(-)" in text
    connection.close()


def test_missing_rules_or_labels_give_a_clear_error() -> None:
    connection = connect(":memory:")
    with pytest.raises(LabelError, match="classify --rules"):
        evaluate(connection)
    label(connection, 1, "rules", "security")
    with pytest.raises(LabelError, match="import-labels"):
        evaluate(connection)
    connection.close()


def test_only_the_top_confusions_are_kept_most_frequent_first() -> None:
    connection = connect(":memory:")
    source_id = 1
    # Five different disagreements once each, and a sixth one twice.
    humans = ["security", "ci_failure", "question", "scope_creep", "correctness"]
    for human in [*humans, "readability_docs", "readability_docs"]:
        label(connection, source_id, "human", human)
        label(connection, source_id, "rules", "missing_tests")
        source_id += 1
    confusions = evaluate(connection).confusions
    connection.close()
    assert len(confusions) == 5  # 6 distinct disagreements, the last one is cut
    assert confusions[0] == ("readability_docs", "missing_tests", 2)
    # ties are broken alphabetically, so "security" is the one that falls off
    assert [c[0] for c in confusions[1:]] == [
        "ci_failure",
        "correctness",
        "question",
        "scope_creep",
    ]
