---
name: venture-pr
description: Venture lead step - push the task branch, open the PR into the base branch (`base` in the output; `main` by default; gh, or GitHub MCP when gh is not authenticated), then set the board's PR field, status Review and a summary comment through `venture board set`. Load it only in the Venture lead session (VENTURE_ROLE=lead); never in a worker or subagent.
x-template-version: "2026-12-12.2"
---

# venture-pr

1. Write the PR body to `<pr>/<VEN-n>.md` (`pr` of `venture paths`): the task as `<VEN-n>: <title>`
   (no link and no local path), what was done, how it was verified (DEV_RESULT; UNVERIFIED said plainly), the
   run's cost, and the line `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
2. ```
   venture pr --ref <VEN-n> --title "<VEN-n>: <title>" --body-file <pr>/<VEN-n>.md
   ```
   Pushes `task/<VEN-n>-<slug>` and, when `gh auth status` passes, opens the PR with
   `gh` (`"pr": "<url>"`) into the repo's base branch (`base` in the output: `main`, or the
   `[repos_base_branch]` entry of the config). The command appends the worker's report ("Worker report") to
   the body by itself; do not read or write it.
3. `"pr": null` → open it with GitHub MCP `create_pull_request` using `owner`, `repo`,
   `head`, `base` from the output and the same title; the body is the file `body_file`
   from the output, passed as is without reading it. Then
   `venture set-pr --ref <VEN-n> --url <url>`.
4. Board: `venture board set --ref <VEN-n> --status Review --pr <url> --comment-file <file>`, the
   file holding a short summary (what was done, verified or UNVERIFIED, cost).
5. `venture review --ref <VEN-n>` (Bash `timeout` 8400000), then act on its result as in
   step 4 of `venture-lead`: post `comments_pending` with GitHub MCP `add_issue_comment`,
   `outcome` Review → `venture board set --ref <VEN-n> --comment "review GO"`, Blocked →
   `venture board set --ref <VEN-n> --status Blocked --comment-file <file>` with `findings`, `reason`.
6. Never merge at this step.

Then `venture finish --ref <VEN-n> --outcome <outcome>`.
