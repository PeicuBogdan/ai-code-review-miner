-- review-miner database schema (version 1, see SCHEMA_VERSION in db.py).
-- Raw tables mirror the GitHub REST API, one table per endpoint. GitHub ids are primary keys,
-- so re-runs update rows instead of duplicating them. Timestamps are ISO-8601 UTC text exactly
-- as GitHub sends them ("2026-11-04T09:15:00Z"); SQLite compares them as text and computes with julianday().

CREATE TABLE IF NOT EXISTS repos (
    id            INTEGER PRIMARY KEY,           -- GitHub repository id
    full_name     TEXT NOT NULL UNIQUE,          -- "owner/name"
    collected_at  TEXT                           -- end of the last successful collect run (UTC)
);

CREATE TABLE IF NOT EXISTS pull_requests (
    id                  INTEGER PRIMARY KEY,     -- GitHub PR id
    repo_id             INTEGER NOT NULL REFERENCES repos(id),
    number              INTEGER NOT NULL,
    title               TEXT NOT NULL,
    body                TEXT,                    -- needed for the body-marker signal
    author_login        TEXT,                    -- NULL for deleted accounts (API: null or "ghost")
    author_type         TEXT,                    -- "User" | "Bot"
    state               TEXT NOT NULL,           -- "open" | "closed"
    draft               INTEGER NOT NULL DEFAULT 0,
    head_ref            TEXT,                    -- branch name, e.g. "copilot/fix-handle-leak"
    labels              TEXT NOT NULL DEFAULT '[]',  -- JSON array of label names
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    merged_at           TEXT,
    closed_at           TEXT,
    commits_count       INTEGER,                 -- detail endpoint only; > 250 means the commit list is truncated
    additions           INTEGER,                 -- detail endpoint only: PR size for "comments per 100 lines"
    deletions           INTEGER,
    changed_files       INTEGER,
    html_url            TEXT NOT NULL,
    is_ai               INTEGER NOT NULL DEFAULT 0,  -- set by detect (0/1)
    ai_agent            TEXT,                    -- "copilot" | "claude" | NULL
    details_fetched_at  TEXT,                    -- our clock: last details fetch (NULL = list data only)
    details_updated_at  TEXT,                    -- GitHub's updated_at at that fetch; re-fetch when it differs
    UNIQUE (repo_id, number)
);

CREATE TABLE IF NOT EXISTS ai_signals (          -- WHY a PR counts as AI-written (audit trail)
    pr_id        INTEGER NOT NULL REFERENCES pull_requests(id),
    agent        TEXT NOT NULL,
    signal_type  TEXT NOT NULL,                  -- author | branch | body_marker
    matched      TEXT NOT NULL,                  -- the configured value that matched
    PRIMARY KEY (pr_id, signal_type, matched)
);

CREATE TABLE IF NOT EXISTS reviews (
    id                  INTEGER PRIMARY KEY,     -- GitHub review id
    pr_id               INTEGER NOT NULL REFERENCES pull_requests(id),
    author_login        TEXT,
    author_type         TEXT,
    author_is_bot       INTEGER NOT NULL,
    author_association  TEXT,                    -- MEMBER | OWNER | COLLABORATOR | CONTRIBUTOR | NONE
    state               TEXT NOT NULL,           -- APPROVED | CHANGES_REQUESTED | COMMENTED | DISMISSED | PENDING
    original_state      TEXT,                    -- DISMISSED reviews: state before dismissal (timeline review_dismissed)
    body                TEXT,                    -- often empty: the feedback sits in inline comments
    is_noise            INTEGER NOT NULL DEFAULT 0,
    submitted_at        TEXT,
    commit_id           TEXT,                    -- PR head when the review was submitted
    html_url            TEXT
);

CREATE TABLE IF NOT EXISTS review_comments (     -- inline comments on the diff, incl. thread replies
    id                  INTEGER PRIMARY KEY,
    pr_id               INTEGER NOT NULL REFERENCES pull_requests(id),
    review_id           INTEGER,                 -- pull_request_review_id (soft link to reviews.id)
    in_reply_to_id      INTEGER,                 -- NULL = first comment of a thread
    author_login        TEXT,
    author_type         TEXT,
    author_is_bot       INTEGER NOT NULL,
    author_association  TEXT,
    path                TEXT NOT NULL,
    line                INTEGER,                 -- NULL when the code changed since (outdated comment)
    original_line       INTEGER,
    diff_hunk           TEXT,                    -- the code the comment points at (context for M2)
    body                TEXT NOT NULL,
    is_noise            INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    html_url            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_comments (      -- general PR conversation comments
    id                  INTEGER PRIMARY KEY,
    pr_id               INTEGER NOT NULL REFERENCES pull_requests(id),
    author_login        TEXT,
    author_type         TEXT,
    author_is_bot       INTEGER NOT NULL,
    author_association  TEXT,
    body                TEXT NOT NULL,
    is_noise            INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    html_url            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commits (
    pr_id         INTEGER NOT NULL REFERENCES pull_requests(id),
    sha           TEXT NOT NULL,
    seq           INTEGER NOT NULL,              -- position in the PR's commit list (0 = first)
    author_login  TEXT,                          -- NULL if the commit email is not linked to an account
    authored_at   TEXT,
    committed_at  TEXT,                          -- committer date: proxy for push time
    is_merge      INTEGER NOT NULL,              -- more than one parent ("Merge branch 'main' into ...")
    message       TEXT NOT NULL,
    PRIMARY KEY (pr_id, sha)
);

CREATE TABLE IF NOT EXISTS pr_events (           -- selected timeline events only
    id            INTEGER PRIMARY KEY,           -- GitHub event id (verified present on Copilot events)
    pr_id         INTEGER NOT NULL REFERENCES pull_requests(id),
    event         TEXT NOT NULL,                 -- ready_for_review | review_requested | convert_to_draft |
                                                 -- copilot_work_started | copilot_work_finished |
                                                 -- copilot_work_finished_failure | head_ref_force_pushed
    actor_login   TEXT,                          -- who triggered it (e.g. the human who restarted the agent)
    created_at    TEXT NOT NULL
);
-- Not stored as events: committed / reviewed / commented (already in commits, reviews, *_comments).

-- SQLite does not index foreign keys automatically; the human_feedback view joins on these.
CREATE INDEX IF NOT EXISTS idx_reviews_pr ON reviews(pr_id);
CREATE INDEX IF NOT EXISTS idx_review_comments_pr ON review_comments(pr_id);
CREATE INDEX IF NOT EXISTS idx_issue_comments_pr ON issue_comments(pr_id);
CREATE INDEX IF NOT EXISTS idx_pr_events_pr ON pr_events(pr_id);

-- M2: one label per (comment, method). method is rules | human | llm (llm comes later);
-- prompt_version is '' for rules and human. The effective label is human > llm > rules.
-- (source, source_id) points at human_feedback; it is a view, so no foreign key.
CREATE TABLE IF NOT EXISTS classifications (
    source          TEXT NOT NULL,                  -- review_comment | issue_comment | review_body
    source_id       INTEGER NOT NULL,
    method          TEXT NOT NULL,
    prompt_version  TEXT NOT NULL DEFAULT '',
    category        TEXT NOT NULL,                  -- a taxonomy category (humans may also use 'noise')
    confidence      REAL,                           -- llm only
    model           TEXT,                           -- llm only
    matched         TEXT,                           -- rules only: the pattern that decided (audit trail)
    created_at      TEXT NOT NULL,
    PRIMARY KEY (source, source_id, method, prompt_version)
);

-- One definition of "human feedback on an AI PR". (source, source_id) is unique: the key for M2 labels.
DROP VIEW IF EXISTS human_feedback;
CREATE VIEW human_feedback AS
SELECT 'review_comment' AS source, c.id AS source_id, c.pr_id, c.author_login, c.author_association,
       c.body, c.path, COALESCE(c.line, c.original_line) AS line, c.in_reply_to_id, c.created_at, c.html_url
FROM review_comments c JOIN pull_requests p ON p.id = c.pr_id
WHERE p.is_ai = 1 AND c.author_is_bot = 0 AND c.is_noise = 0
  AND (c.author_login IS NULL OR c.author_login IS NOT p.author_login)  -- NULL = deleted account = human
UNION ALL
SELECT 'issue_comment', i.id, i.pr_id, i.author_login, i.author_association,
       i.body, NULL, NULL, NULL, i.created_at, i.html_url
FROM issue_comments i JOIN pull_requests p ON p.id = i.pr_id
WHERE p.is_ai = 1 AND i.author_is_bot = 0 AND i.is_noise = 0
  AND (i.author_login IS NULL OR i.author_login IS NOT p.author_login)
UNION ALL
SELECT 'review_body', r.id, r.pr_id, r.author_login, r.author_association,
       r.body, NULL, NULL, NULL, r.submitted_at, r.html_url
FROM reviews r JOIN pull_requests p ON p.id = r.pr_id
WHERE p.is_ai = 1 AND r.author_is_bot = 0 AND r.is_noise = 0 AND r.state <> 'PENDING'
  AND TRIM(COALESCE(r.body, ''), ' ' || char(9) || char(10) || char(13)) <> ''
  AND (r.author_login IS NULL OR r.author_login IS NOT p.author_login);
