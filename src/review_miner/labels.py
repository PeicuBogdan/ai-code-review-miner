"""Export a sample of comments for manual labelling (import of the labels comes later).

The sample is stratified by repository and made of *distinct* comments: templated reviews
("the diff is still way too big") would otherwise fill it with copies. The CSV never contains
the rules' guess, so the human labels stay independent and the accuracy number is honest.
Comment text comes from GitHub and is untrusted: it is only written into files as data.
"""

import csv
import random
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from review_miner.taxonomy import DESCRIPTIONS

# A human-only label: "not real feedback" (a command, a thank-you, an off-topic reply).
# It is not a taxonomy category, so rules and the LLM can never produce it.
NOISE_LABEL = "noise"

GUIDE_NAME = "GUIDE.md"
COLUMNS = (
    "source",
    "source_id",
    "repo",
    "pr_number",
    "author",
    "path",
    "html_url",
    "body",
    "label",
    "note",
)
_MENTION = re.compile(r"@[\w\-\[\]]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Spreadsheets run text that starts with one of these as a formula.
_FORMULA_START = ("=", "+", "-", "@")


class LabelError(Exception):
    """A labelling file cannot be written or read. The message says what to do."""


@dataclass(frozen=True)
class ExportSummary:
    """What export_sample wrote."""

    path: Path
    guide_path: Path
    distinct: int  # distinct comments available (all repos)
    per_repo: dict[str, int]  # rows written per repository


def normalize(body: str | None) -> str:
    """Text used to find copies: lower case, no @mentions, single spaces."""
    text = _MENTION.sub("", (body or "").lower())
    return " ".join(text.split())


def _cell(value: object) -> object:
    """A CSV cell that is safe to open in a spreadsheet (untrusted text)."""
    if not isinstance(value, str):
        return value
    text = _CONTROL.sub(" ", value.replace("\r\n", "\n").replace("\r", "\n"))
    if text.lstrip().startswith(_FORMULA_START):
        return "'" + text  # the usual spreadsheet convention: force plain text
    return text


def _distinct_comments(conn: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
    """Human comments grouped by repo, oldest copy of each text only.

    Copies are removed across all repositories (a text counts once in the whole sample).
    """
    rows = conn.execute(
        "SELECT hf.source, hf.source_id, r.full_name AS repo, p.number AS pr_number, "
        "hf.author_login AS author, hf.path, hf.html_url, hf.body "
        "FROM human_feedback hf "
        "JOIN pull_requests p ON p.id = hf.pr_id JOIN repos r ON r.id = p.repo_id "
        "ORDER BY COALESCE(hf.created_at, ''), hf.source, hf.source_id"
    ).fetchall()
    seen: set[str] = set()
    by_repo: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        key = normalize(row["body"]) or (row["body"] or "").strip().lower()
        if key in seen:
            continue
        seen.add(key)
        by_repo.setdefault(row["repo"], []).append(row)
    return by_repo


def guide_text() -> str:
    """The labelling guide, generated from the taxonomy so it cannot drift from the code."""
    lines = [
        "# Labelling guide",
        "",
        "Put exactly one value in the `label` column of the CSV. `note` is free text (optional).",
        "Pick the *main* thing the reviewer asks for. If unsure, write why in `note`.",
        "",
        "## Categories",
        "",
    ]
    lines += [f"- `{name}`: {text}" for name, text in DESCRIPTIONS.items()]
    lines += [
        "",
        "## Special label",
        "",
        f"- `{NOISE_LABEL}`: not real feedback: a bot-style command, a thank-you, a reply that is "
        "not about the code. It is left out of the accuracy numbers and reported separately.",
        "",
        "Leave `label` empty to skip a row. Do not edit the other columns.",
        "A leading `'` in `body` was added by the export so spreadsheets show the text as text.",
        "",
    ]
    return "\n".join(lines)


def export_sample(
    conn: sqlite3.Connection,
    path: Path,
    *,
    per_repo: int = 20,
    seed: int = 42,
    force: bool = False,
) -> ExportSummary:
    """Write a CSV of up to per_repo random distinct comments per repository, plus the guide.

    The same seed and data give the same rows. An existing file is never overwritten
    without force: it may hold hours of manual labels.
    """
    if path.exists() and not force:
        raise LabelError(
            f"{path} already exists and may contain your labels. "
            "Use --force to overwrite it, or --out to write elsewhere."
        )
    by_repo = _distinct_comments(conn)
    chosen: dict[str, list[sqlite3.Row]] = {}
    for repo in sorted(by_repo):
        rows = sorted(by_repo[repo], key=lambda r: (r["source"], r["source_id"]))
        picked = random.Random(f"{seed}/{repo}").sample(rows, min(per_repo, len(rows)))
        chosen[repo] = sorted(picked, key=lambda r: (r["source"], r["source_id"]))

    guide_path = path.with_name(GUIDE_NAME)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # The guide first: it can be regenerated. If the CSV write fails afterwards, no
        # half-written CSV is left behind that the next run would refuse to replace.
        guide_path.write_text(guide_text(), encoding="utf-8")
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(COLUMNS)
            for rows in chosen.values():
                for row in rows:
                    writer.writerow([_cell(row[c]) for c in COLUMNS[:-2]] + ["", ""])
    except OSError as error:
        raise LabelError(f"cannot write {path}: {error}") from error
    return ExportSummary(
        path=path,
        guide_path=guide_path,
        distinct=sum(len(rows) for rows in by_repo.values()),
        per_repo={repo: len(rows) for repo, rows in chosen.items()},
    )
