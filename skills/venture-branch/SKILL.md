---
name: venture-branch
description: Venture lead step - create the task/<VEN-n>-<slug> branch from a fresh origin/<base> (the base branch: main by default) and the worker's clone for a board task and register it, via `venture branch`. Load it only in the Venture lead session (VENTURE_ROLE=lead) when starting a task; never in a worker or subagent.
x-template-version: "2026-11-14.1"
---

# venture-branch

```
venture branch --ref <VEN-n> --title "<title>" --repo "<repo>" \
  --zone "<zone>" --depends-on "<depends_on>"
```

- `git fetch origin`, then a new branch `task/<VEN-n>-<slug>` from `origin/<base>` (the repo's
  `[repos_base_branch]` entry, `main` by default; a base other than `main` that origin lacks is
  created from `origin/main`) and a **clone** of it in `worktrees` of `venture paths` (outside the checkout), which is the
  only directory the confined worker sees. Reuses `orchestrator/runner.py` (`prepare_worktree`).
  Never open that clone in a shell and never read it: after the run the orchestrator copies
  its files into an intake worktree itself.
- An existing `task/<VEN-n>-*` with a WIP commit resumes instead: that branch, under
  its old name, rebased on fresh `origin/<base>`. The worker's prompt says what happened.
- `--title`, `--repo`, `--zone` and `--depends-on` are the `title`, `repo`, `zone` and `depends_on`
  of the task's row in `take` of `venture plan`. `--repo` is the task's `repo`, mapped to a local checkout in `[repos]` of
  the instance's config (`config` of `venture paths`); a path also works.
- Registers the task in `workers.json` of the state dir (`state` of `venture paths`) as `prepared`, with its
  branch, clone, base commit (`base`, `snap_base`) and log directory; `intake` is empty until
  the run is taken.
- Exit 3 with `"ok": false` is a refusal, the task stays Ready: a hold, `no_slot`, or
  `conflict` with a registered worker (`blocked_by`). No `--zone` means the whole repo.
- `open_pr` (exit 3): the repo already has an open PR on a `task/<VEN-n>-*` branch, so the
  board was stale and the task must not start again. `prs_needed` (exit 3): gh cannot list the
  repo's PRs; list them as for `venture plan` and pass `--prs-file <file>`.
- `{"error": ...}` (a branch without a WIP commit already exists, the rebase of a WIP
  branch failed, repo not mapped, git failure) means the task cannot start: Blocked
  with the error as the comment.

Next: `venture spawn --ref <VEN-n> --spec-file <spec>` starts the worker in its own
herdr tab (cwd = the run's log directory, never the clone; `VENTURE_ROLE=worker`), which
runs `claude -p` in the clone with the `/dev [HEADLESS]` prompt through the runner. It
refuses with `"reason": "sandbox"` (exit 3, the task stays prepared) while
`venture sandbox-check` has not passed.
