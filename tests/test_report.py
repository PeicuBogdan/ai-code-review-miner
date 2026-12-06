"""Tests for review_miner.report (pure rendering, no database)."""

import pytest

from review_miner.evaluate import Evaluation
from review_miner.metrics import PrFacts, Problem, Quote
from review_miner.report import BLIND_BASELINE, ZERO_WIDTH_SPACE, quote, render_report

Z = ZERO_WIDTH_SPACE


def facts(pr_id: int, repo: str, **changes: object) -> PrFacts:
    row: dict[str, object] = {
        "pr_id": pr_id,
        "repo": repo,
        "agent": "copilot",
        "state": "merged",
        "hours_to_merge": 5.0,
        "feedback": 1,
        "lines_changed": 100,
        "has_human_review": True,
        "changes_requested": False,
        "rounds": 1,
        "force_pushed": False,
        "agent_restarted": False,
        "hours_to_first_review": 2.0,
    }
    return PrFacts(**{**row, **changes})  # type: ignore[arg-type]


def evaluation(**changes: int) -> Evaluation:
    b = BLIND_BASELINE
    numbers = {
        "labelled": b.labelled,
        "noise": b.noise,
        "noise_matched": 7,
        "evaluated": b.evaluated,
        "covered": b.covered,
        "covered_correct": b.covered_correct,
        "correct": b.correct,
    }
    return Evaluation(**{**numbers, **changes}, per_category=(), confusions=())


PROBLEMS = [
    Problem(
        "scope_creep",
        10,
        10,
        (
            Quote("keep it minimal", "https://github.com/o/a/pull/1#c1"),
            Quote("<b>evil</b>", "javascript:alert(1)"),
            Quote("sneaky", "https://github.com/x) [a](http://evil"),
        ),
    ),
]
COUNTS = {"scope_creep": 10, "other": 5}


def render(ev: Evaluation | None = None, counts: dict[str, int] | None = None) -> str:
    return render_report(
        [
            facts(1, "o/a"),
            facts(2, "o/b", agent="claude", state="open", hours_to_merge=None),
        ],
        PROBLEMS,
        COUNTS if counts is None else counts,
        ev or evaluation(),
        window=("2026-08-01", "2026-11-05"),
        cap=100,
        collected_on="2026-12-05",
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("plain text", "plain text"),
        ("two\nlines\t here", "two lines here"),
        ("<script>alert(1)</script>", r"\<script\>alert\(1\)\</script\>"),
        ("a | b", r"a \| b"),
        ("[click](https://evil)", r"\[click\]\(https:/" + Z + r"/evil\)"),
        ("# heading **bold** `code`", r"\# heading \*\*bold\*\* \`code\`"),
        ("![img](x) ~~gone~~", r"\!\[img\]\(x\) \~\~gone\~\~"),
        # bare URLs, www. and e-mail addresses would become links on GitHub
        ("see https://evil.example", "see https:/" + Z + "/evil.example"),
        ("go to WWW.evil.com", "go to WWW" + Z + ".evil.com"),
        ("mail a@b.com", "mail a" + Z + "@b.com"),
    ],
)
def test_quote_neutralizes_markdown(text: str, expected: str) -> None:
    assert quote(text) == expected


def test_quote_cuts_long_text() -> None:
    assert quote("x" * 200, limit=10) == "x" * 10 + "..."


def test_report_has_every_section_and_the_numbers() -> None:
    text = render()
    for heading in (
        "## 1. Population",
        "## 2. Review metrics",
        "## 3. Top 1 problems",
        "## 4. Findings",
        "## 5. Limits",
    ):
        assert heading in text
    assert "**2 AI-written pull requests**" in text
    assert "Claude Code 1, GitHub Copilot coding agent 1" in text
    assert "| All | 2 | 1 | 0 | 1 |" in text
    assert "n = 41" in text
    assert "up to the newest 100 AI PRs per repository (o/a had 1, o/b had 1)." in text
    assert (
        "60 comments sampled (20 per repository, seed 42), 1 skipped as empty, 59 labelled;"
        in text
    )
    assert "collected on 2026-12-05" in text


def test_quotes_are_escaped_and_only_github_links_are_kept() -> None:
    text = render()
    assert '- "keep it minimal" ([comment](https://github.com/o/a/pull/1#c1))' in text
    assert '- "\\<b\\>evil\\</b\\>"\n' in text
    assert "javascript:" not in text
    assert '- "sneaky"\n' in text  # github.com prefix but not a clean URL: no link
    assert "http://evil" not in text


def test_mermaid_pie_lists_real_feedback() -> None:
    text = render()
    assert "```mermaid\npie showData title Real feedback by category" in text
    assert '    "scope_creep" : 10\n    "other" : 5\n```' in text


def test_blind_baseline_alone_when_the_rules_are_unchanged() -> None:
    text = render()
    assert "blind baseline, rules frozen before labels (commit a9dbd57)" in text
    assert "28/41 (68%)" in text and "16/28 (57%)" in text and "19/41 (46%)" in text
    assert "current (rules or labels changed)" not in text


def test_tuned_rules_are_shown_next_to_the_baseline_never_instead() -> None:
    text = render(evaluation(covered=35, covered_correct=30, correct=31))
    assert "current (rules or labels changed)" in text
    assert "| coverage (a rule matched) | 28/41 (68%) | 35/41 (85%) |" in text
    assert (
        "| accuracy (no match counted as `other`) | 19/41 (46%) | 31/41 (76%) |" in text
    )


def test_no_real_labels_and_no_counts_do_not_crash() -> None:
    text = render(evaluation(labelled=3, noise=3, evaluated=0), counts={})
    assert "n = 0" in text
    assert "```mermaid" not in text  # an empty pie does not render


def test_same_input_gives_the_same_text() -> None:
    assert render() == render()
