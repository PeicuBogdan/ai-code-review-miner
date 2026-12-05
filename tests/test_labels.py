"""Tests for review_miner.labels (small hand-made databases, files in tmp_path)."""

import csv
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_miner.db import connect, upsert
from review_miner.labels import (
    COLUMNS,
    LABELLING_DECISIONS,
    NOISE_LABEL,
    LabelError,
    export_sample,
    guide_text,
    import_labels,
    normalize,
)
from review_miner.taxonomy import CATEGORIES


def add_comment(
    conn: sqlite3.Connection, comment_id: int, pr_id: int, **kw: Any
) -> None:
    row = {
        "id": comment_id,
        "pr_id": pr_id,
        "author_login": "bob",
        "author_is_bot": 0,
        "body": f"unique comment {comment_id}",
        "is_noise": 0,
        "created_at": f"2026-10-{comment_id % 28 + 1:02d}T00:00:00Z",
        "html_url": f"https://example.com/{comment_id}",
    }
    upsert(conn, "issue_comments", {**row, **kw})


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    """Two repos: alpha (PRs 10) with 30 comments, beta (PR 20) with 5."""
    connection = connect(":memory:")
    for repo_id, name in ((1, "o/alpha"), (2, "o/beta")):
        upsert(connection, "repos", {"id": repo_id, "full_name": name})
    for pr_id, repo_id in ((10, 1), (20, 2)):
        upsert(
            connection,
            "pull_requests",
            {
                "id": pr_id,
                "repo_id": repo_id,
                "number": pr_id,
                "title": "t",
                "state": "closed",
                "created_at": "t",
                "updated_at": "t",
                "html_url": "u",
                "author_login": "Copilot",
                "is_ai": 1,
            },
        )
    for n in range(1, 31):
        add_comment(connection, n, 10)
    for n in range(101, 106):
        add_comment(connection, n, 20)
    yield connection
    connection.close()


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def test_normalize_ignores_case_mentions_and_spacing() -> None:
    assert normalize("@Copilot  The DIFF\nis too big") == "the diff is too big"
    assert normalize(None) == ""


def test_export_is_stratified_and_has_the_expected_columns(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    summary = export_sample(conn, tmp_path / "s.csv", per_repo=10)
    rows = read_rows(tmp_path / "s.csv")
    assert summary.per_repo == {"o/alpha": 10, "o/beta": 5}  # beta has fewer than 10
    assert summary.distinct == 35
    assert [r["repo"] for r in rows].count("o/alpha") == 10
    assert tuple(rows[0]) == COLUMNS
    assert all(r["label"] == "" and r["note"] == "" for r in rows)


def test_export_removes_copies_and_keeps_the_oldest(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    add_comment(
        conn, 201, 20, body="The diff is still too big", created_at="2026-09-01"
    )
    add_comment(
        conn,
        202,
        10,
        body="@copilot the  diff is STILL too big",
        created_at="2026-09-02",
    )
    export_sample(conn, tmp_path / "s.csv", per_repo=100)
    copies = [
        r for r in read_rows(tmp_path / "s.csv") if "too big" in r["body"].lower()
    ]
    assert [r["source_id"] for r in copies] == ["201"]


def test_same_seed_gives_the_same_rows(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    def ids(name: str, seed: int) -> list[str]:
        export_sample(conn, tmp_path / name, per_repo=5, seed=seed)
        return [r["source_id"] for r in read_rows(tmp_path / name)]

    first = ids("a.csv", 42)
    assert first == ids("b.csv", 42)
    # alpha has 30 comments: two seeds picking the same 5 has chance 1 in 142506
    assert first != ids("c.csv", 7)


def test_existing_file_is_not_overwritten_without_force(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "s.csv"
    path.write_text("my precious labels", encoding="utf-8")
    with pytest.raises(LabelError, match="--force"):
        export_sample(conn, path)
    assert path.read_text(encoding="utf-8") == "my precious labels"
    export_sample(conn, path, force=True)
    assert read_rows(path)


def test_spreadsheet_formulas_and_control_characters_are_neutralised(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    add_comment(conn, 301, 10, body='=HYPERLINK("http://evil","x")')
    add_comment(conn, 302, 10, body="bell\x07 and\r\nnewline")
    export_sample(conn, tmp_path / "s.csv", per_repo=100)
    bodies = {r["source_id"]: r["body"] for r in read_rows(tmp_path / "s.csv")}
    assert bodies["301"].startswith("'=")
    assert bodies["302"] == "bell  and\nnewline"


def test_the_csv_keeps_emoji_and_never_shows_a_rules_guess(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    add_comment(conn, 303, 10, body="nice \U0001f44d")
    export_sample(conn, tmp_path / "s.csv", per_repo=100)
    assert "nice \U0001f44d" in {r["body"] for r in read_rows(tmp_path / "s.csv")}
    assert "category" not in COLUMNS and "rules" not in COLUMNS


def test_guide_lists_every_category_and_the_noise_label(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    summary = export_sample(conn, tmp_path / "labels" / "s.csv")
    text = summary.guide_path.read_text(encoding="utf-8")
    assert summary.guide_path == tmp_path / "labels" / "GUIDE.md"
    assert all(f"`{name}`" in text for name in CATEGORIES)
    assert f"`{NOISE_LABEL}`" in text and text == guide_text()


def test_unwritable_target_gives_label_error(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    blocker = tmp_path / "file.txt"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(LabelError, match="cannot write"):
        export_sample(conn, blocker / "s.csv")


# ---- import_labels ------------------------------------------------------------------


def write_csv(path: Path, rows: list[list[str]], delimiter: str = ",") -> Path:
    header = ["source", "source_id", "repo", "body", "label", "note"]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, delimiter=delimiter)
        writer.writerow(header)
        for source, source_id, label, *note in rows:
            writer.writerow(
                [source, source_id, "o/alpha", "text", label, *(note or [""])]
            )
    return path


def human_labels(conn: sqlite3.Connection) -> dict[int, str]:
    rows = conn.execute(
        "SELECT source_id, category FROM classifications WHERE method = 'human'"
    )
    return {r["source_id"]: r["category"] for r in rows}


def test_import_stores_labels_skips_empty_and_counts_noise_and_changes(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    path = write_csv(
        tmp_path / "l.csv",
        [
            ("issue_comment", "1", "missing_tests"),
            ("issue_comment", "2", " NOISE "),  # spaces and case are tolerated
            ("issue_comment", "3", ""),
            ("issue_comment", "4", "security", "Changed by me"),
        ],
    )
    summary = import_labels(conn, path)
    assert human_labels(conn) == {1: "missing_tests", 2: "noise", 4: "security"}
    assert (summary.imported, summary.noise, summary.skipped_empty) == (3, 1, 1)
    assert summary.changed == 1


def test_import_accepts_semicolons_and_reimport_updates(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    import_labels(
        conn, write_csv(tmp_path / "a.csv", [("issue_comment", "1", "other")], ";")
    )
    import_labels(
        conn, write_csv(tmp_path / "b.csv", [("issue_comment", "1", "question")])
    )
    assert human_labels(conn) == {1: "question"}


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([("issue_comment", "1", "typo")], "row 3: unknown label 'typo'"),
        (
            [("issue_comment", "999", "other")],
            "row 3: issue_comment 999 is not a stored",
        ),
        ([("pr_comment", "1", "other")], "row 3: pr_comment 1 is not a stored"),
        ([("issue_comment", "x", "other")], "row 3: source_id is not a number"),
        (
            [("issue_comment", "1", "other"), ("issue_comment", "1", "security")],
            "row 4: issue_comment 1 appears twice",
        ),
    ],
)
def test_a_bad_row_raises_with_its_number_and_nothing_is_written(
    conn: sqlite3.Connection, tmp_path: Path, rows: list[list[str]], message: str
) -> None:
    good_then_bad = [("issue_comment", "2", "security"), *rows]
    path = write_csv(tmp_path / "l.csv", good_then_bad)
    with pytest.raises(LabelError, match=message):
        import_labels(conn, path)
    assert human_labels(conn) == {}


def test_import_error_for_missing_file_missing_column_and_bad_encoding(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    with pytest.raises(LabelError, match="not found"):
        import_labels(conn, tmp_path / "nope.csv")
    no_label = tmp_path / "x.csv"
    no_label.write_text("source,source_id\nissue_comment,1\n", encoding="utf-8")
    with pytest.raises(LabelError, match="missing column.*label"):
        import_labels(conn, no_label)
    latin = tmp_path / "y.csv"
    latin.write_bytes(
        "source,source_id,label\nissue_comment,1,caf\xe9\n".encode("cp1252")
    )
    with pytest.raises(LabelError, match="CSV UTF-8"):
        import_labels(conn, latin)
    empty = tmp_path / "z.csv"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(LabelError, match="missing column"):
        import_labels(conn, empty)


def test_the_exported_csv_can_be_labelled_and_imported(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    export_sample(conn, tmp_path / "s.csv", per_repo=2)
    rows = read_rows(tmp_path / "s.csv")
    for row in rows:
        row["label"] = "other"
    with (tmp_path / "s.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    assert import_labels(conn, tmp_path / "s.csv").imported == len(rows)


def test_guide_lists_the_labelling_decisions() -> None:
    text = guide_text()
    assert "## Labelling decisions" in text
    assert all(decision in text for decision in LABELLING_DECISIONS)
    assert len(LABELLING_DECISIONS) == 3
