---
name: venture-rebase
description: Venture lead step - after a merge, move an open PR branch that conflicts with its base branch (main by default) onto the fresh base through a worker on the same branch, then push, via `venture rebase`. Load it only in the Venture lead session (VENTURE_ROLE=lead) when `venture conflicts` lists a PR; never in a worker or subagent.
x-template-version: "2026-12-12.2"
---

# venture-rebase

```
venture rebase --ref <VEN-n> --repo "<repo from venture conflicts>" --branch <branch>
```

Use the `repo`, `ref` and `branch` of an entry of `venture conflicts`. Skip an entry whose
task is already Blocked (`venture board show --ref <ref>`): a person has it. An `INSPECT-*`
entry has no board row: do not check it, never write it. Set the Bash `timeout` to 4200000.

- `git fetch`, then a new clone of the branch at its origin head. A confined worker there runs
  `git rebase origin/main`, resolves the conflicts and runs the tests. Never open the clone. In the
  clone `origin/main` is the repo's base branch (`[repos_base_branch]`, `main` by default).
- The orchestrator makes the pushed commit itself from the worker's files (parent: `origin/main`
  as it was when the clone was made, the branch's own commit message). It pushes only after a
  `COMPLETE` run whose files keep the base branch's changes, hold no new conflict markers and no junk. It
  uses a lease on the commit the run started from. For a repo with `sandbox_tests = false` (its
  tests need Docker or localhost) `COMPLETE_UNVERIFIED` is accepted too, with every other check
  unchanged: `"outcome": "Review"` then comes with an `unverified` note, and its tests run
  through `venture run-outside` after review.
- `"outcome": "Review"` → pushed. Status stays Review; `venture board set --ref <ref> --comment
  "rebased onto <base branch>"`. The earlier review verdict was on the old base, say so in that comment. If
  resolving the conflicts changed the diff, the next `venture merge` refuses with `stale_go`
  and the task goes to a human or the orchestrator session (`next: human`).
- `"outcome": "Blocked"` → `venture board set --ref <ref> --status Blocked --comment-file <file>`, the
  comment with `reason` and `log_dir`. A non-null
  `staged_copy` is docs the worker staged and the rebase could not apply: put its path in the comment.
- Exit 3 with `"ok": false` is no verdict: `reason` is `paused`, `day_limit`, `no_slot` or
  `busy` (the branch is in a worktree or a live clone). Status stays as it is; the next Reconcile retries.
  A run the sandbox check refuses (`venture sandbox-check` has not passed) ends `Blocked` with that reason.
  After `paused` the gate starts a lead for it as soon as the pause ends.
- `{"error": ...}` → `venture board set --ref <ref> --status Blocked --comment-file <file>`, the error as
  the comment.

The worker never pushes, and it does not fetch: the push is checked against the base branch it got.
