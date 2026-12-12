# Venture: Claude Code skills and orchestrator

## Project Overview

Two things share this repo. `skills/` and `hooks/` are Claude Code skills (`/inspect`, `/docs-sync`, `/domain-rules`, `orc-opus`, `venture-*`) that `install.sh` copies into `~/.claude`. `orchestrator/` is the Venture dispatcher: a standard-library Python tool that a Claude Code lead session in herdr uses to take tasks from the local Markdown board (files under `~/.local/state/venture/board/`, edited only through `venture board …`), run each through a worker (`claude -p` confined by Claude Code's sandbox, in a per-run clone), and open a PR that `venture merge` merges when every check passes and a human or a supervising Claude Code session the human runs merges otherwise.

## Quick Start

```sh
sh install.sh                                                # copy skills and the hook into ~/.claude
python3 -m unittest discover orchestrator/tests              # orchestrator tests
python3 -m unittest orchestrator.tests.test_runner           # one test module
python3 -m unittest orchestrator.tests.test_board            # the board: format, store, queries, FileBoard
bash skills/inspect/tests/read-only-bash-hook.test.sh        # read-only hook tests
bash hooks/tests/orc-opus-reminder.test.sh                   # orc-opus hook tests
bash hooks/tests/orc-opus-budget.test.sh                     # orc-opus context budget hook tests
bash hooks/tests/agent-confine.test.sh                       # agent-confine hook tests (need jq and python3)
bash hooks/tests/install.test.sh                             # install.sh settings wiring tests
python3 -m orchestrator status                               # is herdr up, is the lead alive
```

## Documentation

- `.claude/docs/stack.md`, `architecture.md`, `conventions.md`, `commands.md`, `testing.md`, `safety-rules.md`
- `.claude/docs/domain/` — human-ratified invariants (`_TEMPLATE.md` explains the format)
- `README.md` — install, tests, entry page; `docs/operator-guide.md` — operator guide for the lead, the board, the gate, confinement, self-update and autostart

## Critical Rules

- Use `python3`, not `python`: some hosts have no `python` binary, and the worker allowlist covers both spellings only for the test commands.
- `orchestrator/` imports the standard library only: there is no manifest and `venture update` installs nothing, so a third-party import fails the tests `venture update` runs and the update is rolled back.
- A worker never receives `VENTURE_ROLE=lead`: the worker pane is created with `VENTURE_ROLE=worker`, and every `claude` process started for a worker goes through `runner.worker_env()`, which drops the variable, every `HERDR_*`, every secret-named variable (`GH_*`, `GITHUB_*`, `*_TOKEN`, `*_API_KEY`, `SECRET`, `PASSWORD`), the instance variables (`VENTURE_INSTANCE`, `VENTURE_STATE_DIR`, `VENTURE_CONFIG`, `VENTURE_SHARED_DIR`, `VENTURE_LEAD_PIN`) and every `CLAUDE*` except the login's two, above all `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` (it silently turns the sandbox off). The `orc-opus` mode and the lead's context hook key on it.
- Every `claude` start (worker, reviewer, planner, merge tests, merge MCP run, canary, `agent-settings`) builds its settings with `runner.profile_settings` and its flags with `runner.profile_flags`: no hand-written `--settings`, `--allowedTools` or permission flag, and no `--dangerously-skip-permissions`.
- Every Git call on worker content (a clone, the private copy, the snapshot, the intake, a branch's files) goes through `runner.wgit`, which scrubs the environment and config; `runner._git` is for refs, fetch and push only. Every Git call on the board (`orchestrator/board.py`) goes through `runner.wgit` too.
- The orchestrator never reads a clone by path and never opens its `.git`: a clone is data the worker may have corrupted, and only the snapshot of the private copy leaves it. Nothing of ours uses a clone, an intake or a kept directory as the cwd of a shell or a herdr tab.
- The board files are written only by `orchestrator/board.py` (through `venture board …`, the planner and `venture finding`): never edit them by hand or give the lead a Write or Edit rule for `board/`. `VENTURE_ROLE=lead` is refused every human-only write (creating epics and tasks, titles, bodies, priorities, zones, dependencies, Backlog status changes, executor `Claude Code`, `zones --set`, `init`). `board.py` is in `[automerge] sensitive`.
- One lead per project: every path and name that belongs to a lead (state dir, config, worktrees, default log dir, shared dir, herdr workspace and pane label, systemd unit) comes from `orchestrator/instance.py` (`VENTURE_INSTANCE`, default `venture` = the legacy paths); never write `~/.local/state/venture` or `~/.config/venture/orchestrator.toml` in code or in a lead skill (shell and skills ask `venture paths`). Instances share only the shared dir (`pause.json`, `instances.json`, `update.lock`, …); a new shared file needs a reason and a line in `.claude/docs/architecture.md`.
- Run the lead toolkit through `orchestrator/bin/venture` (it uses `python3 -P`): a process whose cwd is a worktree would otherwise import that worktree's older `orchestrator/`.
- A test never lets a fake `claude` run with a real worktree as cwd: the fake would write files into that checkout. Every fake answers `--version` and exits at once in a cwd that has `orchestrator/tests`.
- Tests must isolate state: a test whose code path uses a default state, log, worktree or shared location sets `VENTURE_STATE_DIR` to a subdirectory of a temp dir (the worktree root and the default log dir live under it, and the shared dir with `pause.json` is its sibling `venture-shared`: a state dir directly in `/tmp` would share it with every other test) and `HOME` to a temp dir (the config path comes from it), and pops `VENTURE_INSTANCE`, `VENTURE_CONFIG` and `VENTURE_SHARED_DIR` unless it sets them (see `LeadTestBase`). A test that passes explicit temp paths and `claude=` to the runner needs neither. Put a fake first on `PATH` for each of `claude` and `herdr` that the code path actually starts.
- A red test suite on `main` blocks the running lead's update: `venture update` rolls back to the previous commit and does not retry that commit.
- Venture reads no secrets: `gh` and `claude` keep their own logins, and `~/.config/venture/.env` is only a path agent profiles are denied reading. A PR is merged by `venture merge` when every check passes (for a repo in `[automerge] github_mcp`, through the GitHub MCP, into its base branch and never into its `main`), otherwise by a human or a supervising Claude Code session the human runs: no other code here merges.

## Behavioral Discipline

Apply to every task, before and during implementation:

**Think before coding.** State your assumptions. If the task has multiple plausible interpretations, present them — do not pick silently. If something is unclear, stop and ask (a subagent returns the question to its orchestrator instead). Do not hide confusion.

**Simplicity first.** Minimum code that solves the problem. No features beyond what was asked. No abstractions for single-use code. No "flexibility" or "configurability" that wasn't requested. No error handling for impossible scenarios. Senior engineer test: would they say this is overcomplicated? If yes, simplify.

**Surgical changes.** Touch only what the task requires. Match existing style, even if you would have done it differently. Do not "improve" adjacent code, comments, or formatting. Do not refactor things that aren't broken. Every changed line must trace directly to the task. If you notice unrelated issues, flag them in your report — do not fix them.

**Goal-driven execution.** Transform the task into a verifiable goal before implementing:
- "Add validation" → "Write tests for invalid inputs, make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan with a verification check per step before starting.

**Reuse before invent.** Before creating a new file, service, or abstraction, search the codebase for existing implementations of the same capability. Extend existing code rather than creating parallel implementations. If you must create new code, be ready to justify why existing code did not fit.

Last inspected: 2026-10-31 · Mode: full · Domain-sensitivity: no · Template: 2026-10-27.1
