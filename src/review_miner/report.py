"""The Markdown report (reports/report.md): population, review metrics, top problems, findings.

render_report() is pure (data in, text out); write_report() reads the database and writes the
file. The output is deterministic: the date shown is the collection date, never "now", so
running it twice gives the same file. Comment text is untrusted and goes through quote().
"""

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from review_miner.evaluate import Evaluation, evaluate
from review_miner.metrics import (
    PrFacts,
    Problem,
    Ratio,
    ReviewMetrics,
    label_counts,
    load_pr_facts,
    summarize,
    top_problems,
)

QUOTE_CHARS = 160
MARKDOWN_SPECIAL = re.compile(r"([\\`*_\[\]<>|#!()~])")
# GitHub turns bare URLs, "www." and e-mail addresses into links: a zero-width space breaks them.
AUTOLINK = re.compile(r"(://|www\.|@)", re.IGNORECASE)
ZERO_WIDTH_SPACE = chr(0x200B)  # invisible; written as a code point on purpose
GITHUB_URL = re.compile(r"https://github\.com/[\w.\-/#]+")
AGENT_NAMES = {"copilot": "GitHub Copilot coding agent", "claude": "Claude Code"}


@dataclass(frozen=True)
class Baseline:
    """The first, blind evaluation of the regex rules (rules frozen before the labels)."""

    labelled: int
    noise: int
    evaluated: int
    covered: int
    covered_correct: int
    correct: int
    commit: str


# Frozen on purpose: if the rules are tuned later, this stays the blind result and the new
# numbers are shown next to it, never in its place. The prose about the labels (sample size,
# method, noise sources) is frozen with it: it describes this labelling round.
BLIND_BASELINE = Baseline(
    labelled=59,
    noise=18,
    evaluated=41,
    covered=28,
    covered_correct=16,
    correct=19,
    commit="a9dbd57",
)
SAMPLED = 60  # comments exported for labelling: 20 per repository, seed 42


def quote(text: str, limit: int = QUOTE_CHARS) -> str:
    """Untrusted comment text as one safe Markdown line: no HTML, links, tables or headings."""
    line = "".join(ch if ch.isprintable() else " " for ch in text)
    line = " ".join(line.split())
    if len(line) > limit:
        line = line[:limit].rstrip() + "..."
    line = MARKDOWN_SPECIAL.sub(r"\\\1", line)
    # "https:/<zwsp>/", "www<zwsp>.", "a<zwsp>@b.com": the pattern no longer matches
    return AUTOLINK.sub(
        lambda match: match.group(0)[:-1] + ZERO_WIDTH_SPACE + match.group(0)[-1], line
    )


def _ratio(r: Ratio) -> str:
    return f"{r.k}/{r.n} ({100 * r.k / r.n:.0f}%)" if r.n else "-"


def _format_hours(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.1f} h" if value < 48 else f"{value / 24:.1f} days"


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:g}"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return lines + ["| " + " | ".join(row) + " |" for row in rows]


def _population(
    facts: list[PrFacts],
    groups: dict[str, ReviewMetrics],
    window: tuple[str, str],
    cap: int,
) -> list[str]:
    total = groups["All"]
    agents: dict[str, int] = {}
    for f in facts:
        name = AGENT_NAMES.get(f.agent or "", f.agent or "unknown")
        agents[name] = agents.get(name, 0) + 1
    agent_text = ", ".join(f"{name} {n}" for name, n in sorted(agents.items()))
    rows = [
        [name, str(m.prs), str(m.merged), str(m.closed_unmerged), str(m.open)]
        for name, m in groups.items()
    ]
    short = [
        f"{name} had {m.prs}"
        for name, m in groups.items()
        if name != "All" and m.prs < cap
    ]
    short_text = f" ({', '.join(short)})" if short else ""
    return [
        "## 1. Population",
        "",
        f"**{total.prs} AI-written pull requests** with full details, created "
        f"{window[0]} to {window[1]} in {len(groups) - 1} public repositories, "
        f"up to the newest {cap} AI PRs per repository{short_text}. Agents: {agent_text}.",
        "",
        *_table(["", "PRs", "merged", "closed without merge", "open"], rows),
    ]


def _metrics(groups: dict[str, ReviewMetrics]) -> list[str]:
    names = list(groups)
    m = list(groups.values())
    rows = [
        ["PRs (N)", *[str(g.prs) for g in m]],
        ["changes requested (closed PRs with a human review)", *[_ratio(g.changes_requested) for g in m]],
        [">= 1 rework round (PRs with human feedback)", *[_ratio(g.with_rework) for g in m]],
        ["median rework rounds (same PRs)", *[_number(g.median_rounds) for g in m]],
        ["  of them with a force-push (rounds approximate)", *[str(g.force_pushed) for g in m]],
        ["Copilot restarted after human feedback", *[_ratio(g.agent_restarted) for g in m]],
        ["median time to first human review", *[_format_hours(g.median_hours_to_first_review) for g in m]],
        ["  N (negative values excluded)", *[f"{g.first_review_n} ({g.first_review_negative})" for g in m]],
        ["median time to merge (merged PRs)", *[_format_hours(g.median_hours_to_merge) for g in m]],
        ["merge rate (of closed PRs)", *[_ratio(g.merge_rate) for g in m]],
        ["median human comments per PR (all PRs, 0 included)", *[_number(g.median_feedback) for g in m]],
        ["PRs with no human comment", *[_ratio(g.no_feedback) for g in m]],
        ["human comments per 100 changed lines", *[_number(None if g.feedback_per_100_lines is None else round(g.feedback_per_100_lines, 2)) for g in m]],
    ]  # fmt: skip
    return [
        "## 2. Review metrics",
        "",
        "Medians, always with the N they are based on. A rework round is human feedback followed "
        "by at least one new non-merge commit. The time to first review starts at the first "
        "`ready_for_review` or `review_requested` event (otherwise at creation); negative values "
        "(comments on a draft before it was ready) are excluded and counted.",
        "",
        *_table(["", *names], rows),
        "",
        'Reviewers rarely press "request changes": they often comment and steer the agent '
        "instead (`@copilot ...`). That is why rework rounds are the better "
        "measure of how often the agent had to fix its work.",
    ]


def _problems(
    problems: list[Problem], counts: dict[str, int], evaluation: Evaluation
) -> list[str]:
    real = evaluation.evaluated
    lines = [
        f"## 3. Top {len(problems)} problems (human labels)",
        "",
        f"> **Small sample.** {SAMPLED} comments sampled (20 per repository, seed 42), "
        f"{SAMPLED - evaluation.labelled} skipped as empty, {evaluation.labelled} labelled; "
        f"{evaluation.noise} of them noise, so **n = {real}** real feedback comments: one comment "
        f"moves a share by about {100 / real if real else 0:.1f} points. Pre-labelled with "
        "ChatGPT and reviewed row by row by the author (3 labels changed).",
        "",
        *_table(
            ["category", "comments", "distinct PRs"],
            [[p.category, str(p.comments), str(p.prs)] for p in problems],
        ),
    ]
    for p in problems:
        lines += ["", f"**{p.category}**", ""]
        for q in p.quotes:
            link = f" ([comment]({q.url}))" if GITHUB_URL.fullmatch(q.url) else ""
            lines.append(f'- "{quote(q.body)}"{link}')
    if not counts:  # an empty pie does not render
        return lines
    lines += [
        "",
        "```mermaid",
        f"pie showData title Real feedback by category (human labels, n = {sum(counts.values())})",
        *[f'    "{category}" : {n}' for category, n in counts.items()],
        "```",
    ]
    return lines


def _percent(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "-"


def _findings(evaluation: Evaluation, baseline: Baseline) -> list[str]:
    b = baseline
    rows = [
        ["coverage (a rule matched)", _percent(b.covered, b.evaluated)],
        ["precision on matched comments", _percent(b.covered_correct, b.covered)],
        ["accuracy (no match counted as `other`)", _percent(b.correct, b.evaluated)],
    ]
    header = ["", f"blind baseline, rules frozen before labels (commit {b.commit})"]
    live = (
        evaluation.labelled,
        evaluation.noise,
        evaluation.evaluated,
        evaluation.covered,
        evaluation.covered_correct,
        evaluation.correct,
    )
    frozen = (b.labelled, b.noise, b.evaluated, b.covered, b.covered_correct, b.correct)
    if live != frozen:
        e = evaluation
        header.append("current (rules or labels changed)")
        rows[0].append(_percent(e.covered, e.evaluated))
        rows[1].append(_percent(e.covered_correct, e.covered))
        rows[2].append(_percent(e.correct, e.evaluated))
    return [
        "## 4. Findings",
        "",
        "**Regex rules are a weak baseline.** The rules were written from general review language "
        "and committed before any label existed, then measured once against the human labels:",
        "",
        *_table(header, rows),
        "",
        f"**Noise survives the filters.** {_percent(b.noise, b.labelled)} of the labelled "
        "comments were not real feedback, even after the noise filters. Two sources stood out:",
        "",
        "- AI-generated reviews posted from human accounts (a person runs an AI reviewer and "
        "posts its output as their own comment);",
        "- humans replying to bot reviews (answers to an automated reviewer, not feedback on "
        "the agent's code).",
        "",
        "Both look human to every account-based filter, so they need content-based rules or a "
        "classifier with a `noise` class.",
    ]


def _limits(window: tuple[str, str], cap: int, labels_real: int) -> list[str]:
    return [
        "## 5. Limits",
        "",
        "- A PR counts as AI-written by its author, branch or a marker in its body. Signals can "
        "be removed afterwards, so the AI PR count is a lower bound.",
        f"- The sample is up to the newest {cap} AI PRs per repository created {window[0]} to "
        f"{window[1]}, not a random sample; slow PRs had about a month to finish.",
        "- One reviewer writes most of the comments in each repository, so the categories "
        "mostly reflect those people's habits.",
        "- Commit times are committer dates, a proxy for push times. After a force-push the "
        "commit history can be rewritten, so rework rounds on those PRs are approximate.",
        f"- The labels are few (n = {labels_real} real comments), stratified by repository and made by one "
        "person with LLM pre-labelling.",
    ]


def render_report(
    facts: list[PrFacts],
    problems: list[Problem],
    counts: dict[str, int],
    evaluation: Evaluation,
    *,
    window: tuple[str, str],
    cap: int,
    collected_on: str,
    baseline: Baseline = BLIND_BASELINE,
) -> str:
    """The whole report as Markdown text (pure: same input, same output)."""
    groups = {"All": summarize(facts)}
    for repo in sorted({f.repo for f in facts}):
        groups[repo] = summarize([f for f in facts if f.repo == repo])
    sections = [
        [
            "# What humans fix in AI-written pull requests",
            "",
            f"Generated by `review-miner report` from data collected on {collected_on}.",
        ],
        _population(facts, groups, window, cap),
        _metrics(groups),
        _problems(problems, counts, evaluation),
        _findings(evaluation, baseline),
        _limits(window, cap, evaluation.evaluated),
    ]
    return "\n\n".join("\n".join(section) for section in sections) + "\n"


def write_report(conn: sqlite3.Connection, config: dict[str, Any], path: Path) -> Path:
    """Compute everything from the database and write the report file."""
    collected = conn.execute("SELECT MAX(collected_at) FROM repos").fetchone()[0]
    collection = config["collection"]
    text = render_report(
        load_pr_facts(conn),
        top_problems(conn),
        label_counts(conn),
        evaluate(conn),
        window=(collection["since"], collection["until"]),
        cap=collection["max_ai_prs_per_repo"],
        collected_on=collected[:10] if collected else "unknown",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path
