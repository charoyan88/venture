---
name: venture-commit
description: Venture lead step - after a worker finished COMPLETE, check the task branch for junk and commit what the worker left uncommitted, via `venture commit`. Load it only in the Venture lead session (VENTURE_ROLE=lead); never in a worker or subagent.
x-template-version: "2026-12-13.1"
---

# venture-commit

```
venture commit --ref <VEN-n> --message "<VEN-n>: <title>"
```

- It works in the **intake** worktree: the orchestrator copied the worker's files out of its
  clone, built a snapshot from them and checked them out there as uncommitted changes. A
  worker's own commits are never taken. Without an intake (the run was not taken yet) the
  command says what is missing. Never open the clone. Anything under `.venture/` is junk
  (the orchestrator's own metadata): a pending or committed `.venture/x` refuses the commit.
- A headless worker cannot write to a path with a `.claude` segment, so it stages
  `.claude/<rest>` as `.venture-staged/dot-claude/<rest>` and `CLAUDE.md` as
  `.venture-staged/CLAUDE.md`. The junk check runs first, over everything the branch would
  carry (commits since the base, uncommitted and untracked files, and the paths about to
  be applied; the untracked staging directory itself is not looked at): `__pycache__/`,
  `*.pyc`, `.env`, `.env.*` (except `.env.example`), `*.log`, `logs/`, `CLAUDE.local.md`, a file or committed
  path under `.venture-staged`. Any hit → exit 3,
  `{"ok": false, "reason": "junk", "junk": [...]}`: nothing is applied or committed and the
  task goes to Blocked with that list. Junk in a commit stays on the branch, so a
  rerun hits the same refusal until a human removes it.
- Then it applies the staged files: `dot-claude/docs/<name>.md` → `.claude/docs/<name>.md` and
  `CLAUDE.md` are copied into place, for an `INSPECT-*` task any path under `.claude/` too
  (`.claude/hooks/*.sh` made executable). A symlink, a destination that is or sits under a
  symlink, a symlinked `.venture-staged` and a literal `.venture-staged/.claude/...` are not
  applied. `applied` lists what was copied; what was not is in `docs_rejected`:
  `[{"path", "reason"}]`. `staged_copy` is where the whole staging directory was copied
  (the run's log directory), so the rejected files are not lost.
- Then commits the leftovers and the applied files (force-added, so a global ignore of
  `.claude/` cannot drop them) on the task branch; the author is the repository's configured
  git user. A branch with WIP commits from a stopped run is then squashed into one commit
  with `--message`. `.venture-staged/` is deleted only after that: a refusal or a failed git
  step leaves it, and a rerun commits the same files.
- A branch with no commits at all → exit 3, `"reason": "empty"`: Blocked, "the
  worker produced no changes". `docs_rejected` and `staged_copy` are in this output too:
  put them in the comment.
- Success: `{"ok": true, "changed_files": [...], "commit_subjects": [...], "applied": [...],
  "docs_rejected": [...]}` — the material for the PR description. Next: `venture-pr`.
  `commit_subjects` lists only the subjects this command makes. Files the copy could not
  take (a hard link, a special file, one over the size cap) are "changes not taken" in the
  run's report and the PR body: say so in the comment when the report names any.
