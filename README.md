# ai-code-review-miner

AI coding agents now write a lot of pull requests, and humans review them. The same review comments
come back again and again ("add tests", "this is out of scope", "follow our conventions").

`review-miner` is a small CLI that mines public GitHub repositories for pull requests written by AI
agents, collects the human review feedback and the follow-up fixes, groups the feedback into
categories, reports the top recurring problems and proposes pipeline fixes (AI rules files and CI
checks) that stop them at the source.

## Status

| Milestone | What | State |
|---|---|---|
| M0 | Repo setup, config loader, CLI skeleton, CI | done |
| M1 | Collect PRs, reviews, comments and commits from GitHub into SQLite | done |
| M2 | Classify feedback (regex rules + optional LLM, checked against reviewed labels) | rules and evaluation done, LLM planned |
| M3 | Metrics and report: top recurring problems | done ([report](reports/report.md)) |
| M4 | Proposed pipeline fixes: rules files and CI checks | planned |
| M5 | Before/after experiment on a small Spring Boot project | planned |

M0, M1, the rule-based part of M2 and M3 exist today. Commands: `check-config`, `collect`,
`detect`, `status` (see [Collecting data](#collecting-data-m1)), `export-sample`,
`classify --rules`, `import-labels`, `evaluate` (see [Classification](#classification-m2)) and
`report` (see [Findings](#findings-m3)).

## Findings (M3)

Full report with every number and its N: [reports/report.md](reports/report.md), written by
`uv run review-miner report` (offline). Data: 285 AI-written pull requests (GitHub Copilot coding
agent and Claude Code) in 3 public repositories, created August to November 2026.

- **Reviewers steer instead of blocking.** Only 13 of 110 closed, human-reviewed PRs got
  "request changes" (all in one repository), but 68% of PRs with human feedback (115 of 169) got
  new commits after it, and Copilot was restarted after the feedback in 67 of the 105 Copilot PRs that got some.
- **Top problems in the labelled sample:** scope creep (10 comments), CI failures (6) and
  correctness (6). The sample is small (n = 41 real comments), so these are a direction, not a
  ranking.
- **Regex rules are a weak baseline:** written blind and frozen before the labels, they reach 68%
  coverage, 57% precision and 46% accuracy. That is the number an LLM classifier has to beat.
- **Noise survives account-based filters:** 31% of labelled comments were not real feedback,
  mostly AI-generated reviews posted from human accounts and humans replying to bot reviews.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```
uv sync
uv run review-miner --help
uv run review-miner check-config
uv run review-miner status          # offline: what is stored ("no data yet" at first)
```

Without uv:

```
python -m venv .venv
.venv/bin/pip install -e .      # Windows: .venv\Scripts\pip install -e .
.venv/bin/review-miner check-config
```

Run the checks (tests need no network and no tokens):

```
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

## Configuration

- [config.yaml](config.yaml) holds the non-secret settings: GitHub API, repositories, date window,
  AI-agent detection rules, noise filters, model, prices, budget.
  `pricing.verified_by_human` stays `false` until a person has checked the prices; later paid runs
  refuse to start while it is `false`.
- Secrets are read only from environment variables, optionally from a local `.env` file (gitignored).
  Copy [.env.example](.env.example) to `.env` and fill it in:
  - `GITHUB_TOKEN`: a fine-grained token with read-only access to public repositories (needed from M1).
  - `ANTHROPIC_API_KEY`: needed from M2.
  - `MAX_COST_USD`: optional, overrides the budget cap from `config.yaml`.

`check-config` shows whether each secret is `set` or `missing`. It never prints a value.

## Collecting data (M1)

```
uv run review-miner collect --list-only                  # list PRs, detect AI ones (~125 requests)
uv run review-miner collect --repo dotnet/fsharp --limit 10   # small pilot
uv run review-miner collect                              # everything in config.yaml
uv run review-miner detect                               # offline: re-apply the rules in config.yaml
uv run review-miner status --sample 20                   # offline: counts, top commenters, a sample
```

`collect` needs `GITHUB_TOKEN` (exit code 1 with a hint if it is missing). Invalid options exit with 2.

**What it does for each repository** (`src/review_miner/collect.py`): list the pull requests newest
first until `collection.since`, detect which are AI-written, then for the newest
`max_ai_prs_per_repo` AI PRs inside the date window fetch the details, reviews, inline comments,
conversation comments, commits and timeline. All of one PR is fetched before anything is written,
then stored in a single transaction, so a failure never leaves a half-written PR and the PR is simply
retried on the next run.

**Repositories** (checked by hand before choosing them; window 2026-08-01 to 2026-11-05, so that slow
PRs had a month to finish):

| Repository | AI agent | Why it is useful |
|---|---|---|
| dotnet/runtime | GitHub Copilot coding agent (PR author) | C#, many maintainers review the agent |
| github/gh-aw | Copilot coding agent (PR author) | Go, one maintainer steers the agent with `@copilot ...` comments |
| dotnet/fsharp | Claude Code ("Generated with Claude Code" in the PR body) | F#, PRs opened by humans, many review bodies |

**How a PR counts as AI-written.** Three cheap signals from the PR list, matched case-insensitively
with plain equality / prefix / substring (never regex on untrusted text): the author login, the branch
prefix and a marker text in the PR body. Every matching signal is stored in `ai_signals`, so you can
always see why a PR was included. `status` counts PRs that match only by branch name separately (a
weak signal, for example a human who took over a `copilot/...` branch).

**What counts as human feedback.** The SQL view `human_feedback` is the single definition: review
comments, conversation comments and review bodies on AI PRs, written by someone who is not a bot, not
the PR author, and not matching `feedback.ignore_patterns` (CI commands such as `/azp run`, pure
"LGTM", agent replies like "Fixed in abc1234", and AI reviews that a human account posts with a robot
emoji). Bots are accounts GitHub marks as `Bot`, logins ending in `[bot]`, and the accounts listed in
`detection.extra_bot_logins` (some bots are typed `User`).

```mermaid
erDiagram
  repos ||--o{ pull_requests : has
  pull_requests ||--o{ ai_signals : "why it is AI"
  pull_requests ||--o{ reviews : has
  pull_requests ||--o{ review_comments : "inline comments"
  pull_requests ||--o{ issue_comments : "conversation"
  pull_requests ||--o{ commits : has
  pull_requests ||--o{ pr_events : "timeline subset"
```

GitHub ids are the primary keys, so a re-run updates rows instead of duplicating them. The schema is
in [schema.sql](src/review_miner/schema.sql). Data lives in `data/` (gitignored): the analysis
database and a separate HTTP cache that can be deleted without losing anything important.

**Rate limits and caching.** GitHub allows 5,000 authenticated requests per hour. The client stores
each response with its ETag and sends `If-None-Match` next time; a `304 Not Modified` does not count
against the limit. It waits when the limit is used up, retries server errors with growing pauses, and
never sends the token anywhere but `api.github.com` (a `Link` header pointing elsewhere is refused).
Measured on the real run: the first full collection used about 2,000 requests (about 20 minutes);
a second run used about 100, because unchanged PRs are not fetched again and only list pages whose
content changed are charged.

**Result of the first collection (2026-12-05).** 285 AI pull requests with details
(100 + 100 + 85) and 636 human feedback comments after filtering. The AI PR counts per repository
matched GitHub's own search results (249 / 2,997 / 82 by author or marker).

Four noise filters added afterwards (commit `fec58db`) remove 66 more comments: merge-conflict
commands to the agent (16), `/ba-g` CI overrides (25), "LGTM ... unrelated" (2) and "Accepted"
replies to bot review comments (23). That leaves **570** human feedback comments, the number used
by classification and the report.

**Known limits.**
- A signal can be removed afterwards (an edited PR body, a renamed branch), so the AI PR count is a
  lower bound.
- The sample is up to the newest 100 AI PRs per repository (dotnet/fsharp had 85) in a
  three-month window, not a random sample.
- One reviewer dominates each repository: 172 of 389 comments in dotnet/runtime, 68 of 111 in
  github/gh-aw and 96 of 136 in dotnet/fsharp come from a single person each, so category shares
  mostly reflect those people's habits.
- Some AI-written reviews and agent commands from human accounts still get through (for example
  "@copilot resolve the merge conflicts"); the classification step (M2) is where they are handled.
- GitHub lists at most 250 commits per PR; longer PRs are logged with a warning.

## Classification (M2)

Each human comment gets one of 11 categories: `missing_tests`, `error_handling`, `correctness`,
`ignores_convention`, `scope_creep`, `dead_or_duplicate_code`, `readability_docs`, `security`,
`ci_failure`, `question` and `other` (descriptions in [taxonomy.py](src/review_miner/taxonomy.py)).
So far this is the rule-based part; an optional LLM classifier is planned.

```
uv run review-miner classify --rules      # label every stored comment with the regex rules (offline)
uv run review-miner export-sample         # 20 distinct comments per repository -> data/labels/sample.csv
uv run review-miner import-labels         # read the filled-in CSV as human labels
uv run review-miner evaluate              # how well do the rules agree with the human labels?
```

**The rules** are regular expressions per category in the `classification.rules` section of
[config.yaml](config.yaml). The order is the priority: the first category with a matching pattern
wins, and the winning pattern is stored so every label can be explained. A comment that no rule
matches stays unlabelled; it is never guessed as `other`. Code blocks and quoted lines are ignored.

**How the labels were made.** `export-sample` picks 60 comments (20 per repository, seed 42) from
the distinct comments (copies of templated reviews are removed first). The CSV does not show the
rules' guess. The labels were pre-filled with ChatGPT, and the author then reviewed all of them row
by row and changed 3. So they are LLM-assisted and human-reviewed, not fully hand-made. A human-only
label `noise` marks "not real feedback" (a command, a thank-you); noise rows are left out of every
accuracy number and reported on their own.

**Labelling decisions.** Borderline cases were decided like this (also in `data/labels/GUIDE.md`):

- `noise` includes AI-generated reviews, even when posted from a human account.
- `ci_failure` includes reports of tests failing in CI, even when the comment also explains the
  technical root cause.
- `ci_failure` includes requests to investigate a failing test, even when the comment is only a link
  to the result.

These are labelling guidance only. They are not encoded in the regex rules, which stay frozen.

**Blind evaluation.** The rules were written from general review language, without access to the
labels, and committed (`a9dbd57`) before the labels were imported. The numbers below are the first
measurement of those frozen rules.

| First evaluation (59 labels, 1 row left empty) | |
|---|---|
| Noise rows (not real feedback) | 18 of 59 (31%) |
| Real comments evaluated | 41 |
| Coverage: a rule matched | 28 of 41 (68%) |
| Precision on the matched comments | 16 of 28 (57%) |
| Accuracy, no match counted as `other` | 19 of 41 (46%) |

The 46% is an honest baseline for blind regex rules, not a polished result. It is the number to
beat, and it is what an LLM classifier has to improve on. What the table shows:

- Rules fire on about two thirds of real comments, and a bit more than half of those are right.
- `scope_creep` works best (86% precision). `readability_docs` is the weakest (0% precision), and
  `correctness` catches only 1 of 6 (17% recall): it is the broadest category and the hardest one
  to describe with keywords.
- 31% of the sample is noise that the M1 filters let through (likely candidates for new filters:
  AI-written reviews and replies to bot reviews). On 7 of those 18 a rule still matched a category.

**Limits.** 41 evaluated comments are few: one comment moves a percentage by about 2 points, so read
the numbers as a rough level, not as exact values. The sample is stratified by repository, not
random over all comments, and the labels come from one reviewer. Tuning the rules and filters
comes next; its results will be reported separately as "after tuning", never in place of the numbers above.

## How AI is used in this project

The code was written with an AI coding assistant under written rules and enforced permissions:

- [CLAUDE.md](CLAUDE.md) holds the working rules, decision rights and code standards.
- [.claude/settings.json](.claude/settings.json) enforces them: `.env` cannot be read, and commits,
  pushes and installs always need a human's approval.
- [.claude/agents/](.claude/agents/) defines two read-only helper agents (a reviewer and an explorer).
- A human decides architecture, the data model, the category taxonomy and every commit.

## Planned architecture

```mermaid
flowchart LR
  GH[GitHub REST API] -->|collect| C[collector + HTTP cache]
  C --> DB[(SQLite)]
  DB -->|detect| D[AI-PR detection]
  DB -->|classify| R[regex rules]
  DB -->|classify --llm| L[Claude Haiku 5.5 - cached, budget-capped]
  R --> M[metrics]
  L --> M
  M --> REP[reports: Markdown + charts]
  REP --> FIX[pipeline fixes: rules files + CI checks]
```

## License

MIT, see [LICENSE](LICENSE).
