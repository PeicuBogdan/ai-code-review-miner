"""Tests for review_miner.taxonomy."""

from review_miner.taxonomy import CATEGORIES, DESCRIPTIONS, is_category

CONFIRMED = {
    "missing_tests",
    "error_handling",
    "correctness",
    "ignores_convention",
    "scope_creep",
    "dead_or_duplicate_code",
    "readability_docs",
    "security",
    "ci_failure",
    "question",
    "other",
}


def test_the_confirmed_eleven_categories() -> None:
    assert set(CATEGORIES) == CONFIRMED
    assert len(CATEGORIES) == 11


def test_every_category_has_a_description() -> None:
    assert all(DESCRIPTIONS[name].strip() for name in CATEGORIES)


def test_is_category() -> None:
    assert is_category("security")
    assert not is_category("noise")  # a human-only label, not a category
    assert not is_category("")
