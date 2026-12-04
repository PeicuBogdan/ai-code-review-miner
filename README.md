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
| M1 | Collect PRs, reviews, comments and commits from GitHub into SQLite | planned |
| M2 | Classify feedback (regex rules + optional LLM, checked against hand-made labels) | planned |
| M3 | Metrics and report: top recurring problems | planned |
| M4 | Proposed pipeline fixes: rules files and CI checks | planned |
| M5 | Before/after experiment on a small Spring Boot project | planned |

Only M0 exists today. The only command is `check-config`.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```
uv sync
uv run review-miner --help
uv run review-miner check-config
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

- [config.yaml](config.yaml) holds the non-secret settings: model, prices, budget.
  `pricing.verified_by_human` stays `false` until a person has checked the prices; later paid runs
  refuse to start while it is `false`.
- Secrets are read only from environment variables, optionally from a local `.env` file (gitignored).
  Copy [.env.example](.env.example) to `.env` and fill it in:
  - `GITHUB_TOKEN`: a fine-grained token with read-only access to public repositories (needed from M1).
  - `ANTHROPIC_API_KEY`: needed from M2.
  - `MAX_COST_USD`: optional, overrides the budget cap from `config.yaml`.

`check-config` shows whether each secret is `set` or `missing`. It never prints a value.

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
