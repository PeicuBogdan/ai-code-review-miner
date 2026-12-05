"""A text summary of what is stored: counts per repository, top commenters, a sample.

Everything printed that came from GitHub (logins, comment text) is untrusted: control
characters are replaced so a comment cannot rewrite the terminal.
"""

import random
import sqlite3

SAMPLE_CHARS = 100
TOP_COMMENTERS = 10
NO_DATA = "no data yet - run `review-miner collect` first"


def _clean(text: str | None, limit: int | None = None) -> str:
    """One printable line: control characters (including newlines) become spaces."""
    line = "".join(ch if ch.isprintable() else " " for ch in (text or ""))
    line = " ".join(line.split())
    return line[:limit] if limit else line


def _repo_section(conn: sqlite3.Connection, repo: sqlite3.Row) -> list[str]:
    repo_id = repo["id"]
    total = conn.execute(
        "SELECT COUNT(*) FROM pull_requests WHERE repo_id = ?", (repo_id,)
    ).fetchone()[0]
    agents = conn.execute(
        "SELECT ai_agent, COUNT(*) AS n FROM pull_requests "
        "WHERE repo_id = ? AND is_ai = 1 GROUP BY ai_agent ORDER BY n DESC, ai_agent",
        (repo_id,),
    ).fetchall()
    with_details = conn.execute(
        "SELECT COUNT(*) FROM pull_requests "
        "WHERE repo_id = ? AND is_ai = 1 AND details_fetched_at IS NOT NULL",
        (repo_id,),
    ).fetchone()[0]
    weak = conn.execute(
        "SELECT COUNT(*) FROM pull_requests p WHERE p.repo_id = ? AND p.is_ai = 1 "
        "AND NOT EXISTS (SELECT 1 FROM ai_signals s WHERE s.pr_id = p.id AND s.signal_type <> 'branch')",
        (repo_id,),
    ).fetchone()[0]
    sources = conn.execute(
        "SELECT hf.source, COUNT(*) AS n FROM human_feedback hf "
        "JOIN pull_requests p ON p.id = hf.pr_id WHERE p.repo_id = ? "
        "GROUP BY hf.source ORDER BY hf.source",
        (repo_id,),
    ).fetchall()

    ai_total = sum(row["n"] for row in agents)
    by_agent = ", ".join(f"{_clean(row['ai_agent'])} {row['n']}" for row in agents)
    collected = repo["collected_at"] or "not complete yet"
    feedback = ", ".join(f"{row['source']} {row['n']}" for row in sources) or "none"
    return [
        f"{repo['full_name']} (collected: {collected})",
        f"  pull requests stored: {total} | AI-written: {ai_total}"
        + (f" ({by_agent})" if by_agent else "")
        + f" | with details: {with_details}",
        f"  AI by branch name only (weak signal): {weak}",
        f"  human feedback: {feedback}",
    ]


def _noise_count(conn: sqlite3.Connection) -> int:
    """Noise rows that would otherwise count as human feedback (same rules as the view)."""
    total = 0
    # The table names are fixed in this tuple (never input), so interpolating them is safe.
    for table in ("review_comments", "issue_comments", "reviews"):
        total += conn.execute(
            f"SELECT COUNT(*) FROM {table} t JOIN pull_requests p ON p.id = t.pr_id "
            "WHERE p.is_ai = 1 AND t.author_is_bot = 0 AND t.is_noise = 1 "
            "AND (t.author_login IS NULL OR t.author_login IS NOT p.author_login)"
        ).fetchone()[0]
    return total


def summarize(
    conn: sqlite3.Connection, sample: int = 0, seed: int | None = None
) -> str:
    """The status text. sample > 0 adds that many random human comments (seed: repeatable)."""
    repos = conn.execute(
        "SELECT id, full_name, collected_at FROM repos ORDER BY full_name"
    ).fetchall()
    if not repos:
        return NO_DATA
    lines: list[str] = []
    for repo in repos:
        lines += _repo_section(conn, repo)
    total = conn.execute("SELECT COUNT(*) FROM human_feedback").fetchone()[0]
    lines.append(
        f"human feedback in total: {total} | filtered out as noise: {_noise_count(conn)}"
    )

    commenters = conn.execute(
        "SELECT author_login, COUNT(*) AS n FROM human_feedback "
        "GROUP BY author_login ORDER BY n DESC, author_login LIMIT ?",
        (TOP_COMMENTERS,),
    ).fetchall()
    lines.append(f"top {TOP_COMMENTERS} 'human' commenters (look for bots here):")
    for row in commenters:
        lines.append(
            f"  {row['n']:5d}  {_clean(row['author_login']) or '(deleted account)'}"
        )

    if sample > 0:
        rows = conn.execute(
            "SELECT source, author_login, body FROM human_feedback ORDER BY source, source_id"
        ).fetchall()
        picked = random.Random(seed).sample(rows, min(sample, len(rows)))
        lines.append(f"random sample of {len(picked)} comments:")
        for row in picked:
            who = _clean(row["author_login"]) or "(deleted account)"
            lines.append(
                f"  [{row['source']}] {who}: {_clean(row['body'], SAMPLE_CHARS)}"
            )
    return "\n".join(lines)
