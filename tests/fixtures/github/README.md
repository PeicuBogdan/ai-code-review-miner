# Recorded GitHub responses

Public data only, recorded on 2026-12-05 with read-only `gh api` calls and
`-H "X-GitHub-Api-Version: 2022-11-28"`. A `--jq` filter keeps only the fields that
`review_miner.rows` reads (same JSON shape as the API, just fewer fields).
Re-record when `rows.py` starts reading a new field.

| File | Request |
|---|---|
| `pulls_list.json` | `repos/dotnet/runtime/pulls?state=all&sort=created&direction=desc&per_page=100&page=12`: PR 136949 (Copilot) and the first human PR on that page; plus the first item of `...&page=46` (created before the 2026-08-01 window start) |
| `pull_detail_copilot.json` | `repos/dotnet/runtime/pulls/136949` (adds `commits`, `additions`, `deletions`, `changed_files`) |
| `reviews.json` | `repos/dotnet/runtime/pulls/136949/reviews?per_page=5` |
| `review_comments.json` | `repos/dotnet/runtime/pulls/136949/comments?per_page=5` |
| `issue_comments.json` | `repos/dotnet/runtime/issues/136949/comments?per_page=5` |
| `commits.json` | `repos/dotnet/runtime/pulls/136949/commits?per_page=5` |
| `timeline.json` | `repos/dotnet/runtime/issues/136949/timeline?per_page=40` |
| `pull_detail_claude.json` | `repos/dotnet/fsharp/pulls/20536` (Claude Code marker in the PR body; found with the search API) |
| `reviews_claude.json` | `repos/dotnet/fsharp/pulls/20536/reviews?per_page=5` (human reviews with bodies) |

Notes:
- Tests assert on the exact contents of these files (counts, authors, line numbers), so re-recording means updating the tests too.
- In `commits.json` a contributor's noreply e-mail address (from a `Co-authored-by` trailer) was replaced by `0+user@users.noreply.github.com`. Nothing reads it.
