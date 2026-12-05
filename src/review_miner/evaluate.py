"""How well the regex rules agree with the human labels.

Rows the human labelled `noise` are not real feedback: they are left out of every accuracy
number and reported on their own. For the rest, a comment no rule matched counts as "other"
(that is what an unclassified real comment is), so coverage, precision and accuracy are all
visible and none can hide a weak spot.
"""

import sqlite3
from collections import Counter
from dataclasses import dataclass

from review_miner.labels import NOISE_LABEL, LabelError
from review_miner.taxonomy import CATEGORIES

FALLBACK = "other"  # the label of a comment that no rule matched
TOP_CONFUSIONS = 5


@dataclass(frozen=True)
class CategoryStats:
    """Agreement for one category (precision/recall are None when undefined)."""

    category: str
    support: int  # how many the human put here
    predicted: int  # how many the rules put here
    correct: int  # both agree
    precision: float | None
    recall: float | None


@dataclass(frozen=True)
class Evaluation:
    """All numbers of one comparison."""

    labelled: int  # human labels, noise included
    noise: int
    noise_matched: int  # noise rows on which a rule still matched a category
    evaluated: int  # labelled - noise
    covered: int  # evaluated rows where a rule matched
    covered_correct: int
    correct: int  # evaluated rows where the rules agree (no match = "other")
    per_category: tuple[CategoryStats, ...]
    # (human, rules, count), most frequent first, at most TOP_CONFUSIONS
    confusions: tuple[tuple[str, str, int], ...]


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def evaluate(conn: sqlite3.Connection) -> Evaluation:
    """Compare method='human' with method='rules' on the rows the human labelled."""
    if not conn.execute(
        "SELECT 1 FROM classifications WHERE method = 'rules' LIMIT 1"
    ).fetchone():
        raise LabelError(
            "no rule-based labels yet: run `review-miner classify --rules`"
        )
    rows = conn.execute(
        "SELECT h.category AS human, r.category AS rules "
        "FROM classifications h LEFT JOIN classifications r "
        "ON r.source = h.source AND r.source_id = h.source_id "
        "AND r.method = 'rules' AND r.prompt_version = '' "
        "WHERE h.method = 'human' AND h.prompt_version = ''"
    ).fetchall()
    if not rows:
        raise LabelError("no human labels yet: run `review-miner import-labels FILE`")

    noise = [r for r in rows if r["human"] == NOISE_LABEL]
    real = [r for r in rows if r["human"] != NOISE_LABEL]
    pairs = [(r["human"], r["rules"] or FALLBACK) for r in real]
    covered = [r for r in real if r["rules"] is not None]

    support = Counter(human for human, _ in pairs)
    predicted = Counter(rules for _, rules in pairs)
    agree = Counter(human for human, rules in pairs if human == rules)
    stats = tuple(
        CategoryStats(
            category=category,
            support=support[category],
            predicted=predicted[category],
            correct=agree[category],
            precision=_ratio(agree[category], predicted[category]),
            recall=_ratio(agree[category], support[category]),
        )
        for category in CATEGORIES
        if support[category] or predicted[category]
    )
    confusions = Counter((h, r) for h, r in pairs if h != r)
    ranked = sorted(confusions.items(), key=lambda item: (-item[1], item[0]))
    return Evaluation(
        labelled=len(rows),
        noise=len(noise),
        noise_matched=sum(r["rules"] is not None for r in noise),
        evaluated=len(real),
        covered=len(covered),
        covered_correct=sum(r["human"] == r["rules"] for r in covered),
        correct=sum(agree.values()),
        per_category=stats,
        confusions=tuple((h, r, n) for (h, r), n in ranked[:TOP_CONFUSIONS]),
    )


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{100 * value:.0f}%"


def format_evaluation(ev: Evaluation) -> str:
    """The comparison as plain text."""
    noise_share = _percent(_ratio(ev.noise, ev.labelled))
    lines = [
        f"human labels: {ev.labelled} | noise (excluded below): {ev.noise} ({noise_share}), "
        f"on {ev.noise_matched} of them a rule still matched a category",
        f"evaluated: {ev.evaluated} real comments",
        f"coverage (a rule matched): {ev.covered}/{ev.evaluated} "
        f"({_percent(_ratio(ev.covered, ev.evaluated))})",
        f"precision on matched: {ev.covered_correct}/{ev.covered} "
        f"({_percent(_ratio(ev.covered_correct, ev.covered))})",
        f"accuracy (no match = other): {ev.correct}/{ev.evaluated} "
        f"({_percent(_ratio(ev.correct, ev.evaluated))})",
        "",
        f"{'category':24s} {'human':>5s} {'rules':>5s} {'precision':>9s} {'recall':>7s}",
    ]
    for c in ev.per_category:
        lines.append(
            f"{c.category:24s} {c.support:5d} {c.predicted:5d} "
            f"{_percent(c.precision):>9s} {_percent(c.recall):>7s}"
        )
    if ev.confusions:
        lines += ["", "most frequent disagreements (human -> rules):"]
        lines += [f"  {n:3d}  {h} -> {r}" for h, r, n in ev.confusions]
    return "\n".join(lines)
