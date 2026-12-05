"""Export a sample of comments for manual labelling, and import the labels back.

The sample is stratified by repository and made of *distinct* comments: templated reviews
("the diff is still way too big") would otherwise fill it with copies. The CSV never contains
the rules' guess, so the human labels stay independent and the accuracy number is honest.
Comment text comes from GitHub and is untrusted: it is only written into files as data.
"""

import csv
import io
import random
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from review_miner.db import upsert, utc_now
from review_miner.taxonomy import DESCRIPTIONS, is_category

# A human-only label: "not real feedback" (a command, a thank-you, an off-topic reply).
# It is not a taxonomy category, so rules and the LLM can never produce it.
NOISE_LABEL = "noise"

GUIDE_NAME = "GUIDE.md"
# Decisions about borderline comments (Bogdan, 2026-12-05). Documentation for the labeller:
# they are not encoded in the regex rules, which stay frozen.
LABELLING_DECISIONS = (
    "`noise` includes AI-generated reviews, even when posted from a human account.",
    "`ci_failure` includes reports of tests failing in CI, even when the comment also "
    "explains the technical root cause.",
    "`ci_failure` includes requests to investigate a failing test, even when the comment "
    "is only a link to the result.",
)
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
    """A labelling file cannot be written, read or used. The message says what to do."""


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
        "## Labelling decisions",
        "",
        *[f"- {decision}" for decision in LABELLING_DECISIONS],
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


CHANGED_MARK = "changed by me"  # in `note`: the human corrected a pre-filled label


@dataclass(frozen=True)
class ImportSummary:
    """What import_labels stored."""

    imported: int
    noise: int  # of the imported rows, labelled `noise`
    skipped_empty: int
    changed: int  # imported rows whose note says the pre-filled label was changed


def _read_label_rows(path: Path) -> list[dict[str, str]]:
    """The CSV rows. Excel in some locales saves with ';' instead of ','."""
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            text = handle.read()
    except FileNotFoundError:
        raise LabelError(f"labels file not found: {path}") from None
    except UnicodeDecodeError:
        raise LabelError(
            f"{path} is not UTF-8. In Excel use 'Save as: CSV UTF-8'."
        ) from None
    except OSError as error:
        raise LabelError(f"cannot read {path}: {error}") from error
    header = text.splitlines()[0] if text.strip() else ""
    delimiter = ";" if header.count(";") > header.count(",") else ","
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    missing = {"source", "source_id", "label"} - set(reader.fieldnames or ())
    if missing:
        raise LabelError(f"{path}: missing column(s): {', '.join(sorted(missing))}")
    return list(reader)


def import_labels(conn: sqlite3.Connection, path: Path) -> ImportSummary:
    """Store the human labels of a CSV written by export_sample (method='human').

    Everything is checked first and nothing is written if any row is wrong. An empty
    label skips the row; `noise` is accepted (a human-only label); re-importing updates.
    """
    known = {
        (r["source"], r["source_id"])
        for r in conn.execute("SELECT source, source_id FROM human_feedback")
    }
    labels: dict[tuple[str, int], str] = {}
    skipped = changed = 0
    for number, row in enumerate(_read_label_rows(path), start=2):  # row 1 = header
        label = (row.get("label") or "").strip().lower()
        if not label:
            skipped += 1
            continue
        if label != NOISE_LABEL and not is_category(label):
            raise LabelError(f"row {number}: unknown label {label!r} (see GUIDE.md)")
        source = (row.get("source") or "").strip()
        try:
            source_id = int((row.get("source_id") or "").strip())
        except ValueError:
            raise LabelError(f"row {number}: source_id is not a number") from None
        if (source, source_id) not in known:
            raise LabelError(
                f"row {number}: {source} {source_id} is not a stored human comment"
            )
        if (source, source_id) in labels:
            raise LabelError(f"row {number}: {source} {source_id} appears twice")
        labels[(source, source_id)] = label
        if CHANGED_MARK in (row.get("note") or "").lower():
            changed += 1

    now = utc_now()
    key = ("source", "source_id", "method", "prompt_version")
    with conn:
        for (source, source_id), label in labels.items():
            row = {
                "source": source,
                "source_id": source_id,
                "method": "human",
                "prompt_version": "",
                "category": label,
                "created_at": now,
            }
            upsert(conn, "classifications", row, key)
    return ImportSummary(
        imported=len(labels),
        noise=sum(label == NOISE_LABEL for label in labels.values()),
        skipped_empty=skipped,
        changed=changed,
    )
