<!-- template-version: 2026-10-27.1 -->
# Conventions

- **Layout:** plain functions and module-level constants; dataclasses for records (`Config`, `Limits`, `RunResult`, `Task`, `Facts`; `Epic`, `Task` and `Comment` in `board.py`). No classes for behaviour except `board.FileBoard`, the planner's board seam.
- **Types:** hints on signatures with built-in generics and `X | None`. No type checker is configured.
- **Lines:** up to 120 columns, not enforced by a tool.
- **Paths:** `pathlib.Path`; config and env override paths go through `.expanduser()`.
- **Errors:** one exception per module (`LeadError`, `RunnerError`, `ConfigError`, `SchemaError`, `SandboxError`, `BoardError`, a `LeadError`). `cli._lead` turns `LeadError`, `RunnerError` and `OSError` into `{"error": ...}` with exit 1.
- **Lead commands:** `cmd_<name>(config, ...)` in `lead.py` returns a dict; the `LEAD_COMMANDS` table in `cli.py` wires it. `{"ok": false, ...}` means a refusal the lead acts on and gives exit 3. `venture board <action>` is one table entry whose handlers are `board.cmd_<action>(config, ...)`; a refusal there is the returned dict `{"ok": false, "reason", "detail"}`, any other failure a raised `BoardError`.
- **Decisions separated from effects:** `conflicts.select_tasks`, `selfupdate.decide` and `lead.select_branches` are pure and take plain data.
- **Uncertainty fails safe:** unknown PR state counts as open, an unreachable repo is skipped, a verdict that is not clean is no verdict, a failed gate means wait, a sandbox check that did not pass or is unknown starts nothing, a merge-test run that did not clearly pass is `tests_not_run`, a board file the parser does not fully understand stops every board operation. Comments say which side is the safe one.
- **State files:** `lead._write_json` writes through a temp file and a replace; `lead.state_lock()` guards the registry and is not reentrant. The board has its own lock, `board.lock` (`flock`, shared for a read, exclusive for a write), and `board.py` writes bytes through a temp file and `os.replace`.
- **Subprocess:** argument lists; `runner._git` is the git helper for refs, fetch and push; `runner.wgit` for anything that touches worker content and for every Git call on the board.
- **Comments:** few, explaining why. Module docstrings describe the module's job.
- **Skills:** YAML frontmatter with `name`, `description` and `x-template-version`.
- **Shell:** `set -uo pipefail` in bash scripts. `orchestrator/lead-pane.sh` deliberately has no `-e`: a failed step must not kill the loop.

Docs, the CLI and scripts spell `python3`; the worker allowlist in `runner.py` accepts both spellings for test commands.
