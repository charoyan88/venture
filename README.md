# Venture: Claude Code skills and orchestrator

This repository holds two things.

1. **Claude Code skills and hooks** for orchestrated work: `inspect` (writes project docs and a per-project `/dev` orchestrator), `docs-sync`, `domain-rules`, and `orc-opus` (a mode where one Claude session plans and judges while subagents do the work). `orc-opus` is a standalone skill, but dispatching work through herdr needs the orchestrator (`venture agent-settings`, a passed `venture sandbox-check`); outside herdr it needs `sh install.sh --agent-confine`.
2. **The Venture orchestrator** (`orchestrator/`): a standard-library Python tool that takes tasks from a local Markdown task board, runs each one through a Claude Code worker confined by Claude Code's sandbox, and opens a pull request. A lead Claude Code session, running in herdr (the herdr terminal multiplexer for coding agents), drives it.

## Who it is for, and status

It is for developers who already use Claude Code and want to hand well-specified tasks to sandboxed workers and review the resulting PRs.

Status: experimental. It is developed and used by a single maintainer. It targets Linux and WSL2; macOS is untested. Expect rough edges and read the code before you trust it with a repository you care about.

## Safety: read this before you run it

Venture starts autonomous Claude Code agents that write code, push branches and open pull requests, and it can merge them.

- **Merging.** Venture's own code merges only through `venture merge`, which squash-merges a PR when review, tests and CI all pass. It is off by default (`[automerge] enabled = false`) and never merges a PR that touches a path in `[automerge] sensitive` or fails a check. A refused PR either goes to the operator (a sensitive path, no tests configured in `[automerge.tests]`, a diff changed since review, a wrong base and similar) or stays in Review (tests or CI pending; failing tests or CI are retried after the base branch moves). Nothing merges into a repo's `main` through the GitHub MCP route. You may instead run a supervising Claude Code session in `orc-opus` mode (`skills/orc-opus/SKILL.md`, rules 5 and 10-12): it reviews, tests and merges those PRs itself, sensitive ones included. That is your choice of setup; Venture does not do it unless you run that session.
- **Autostart.** `orchestrator/autostart-install.sh` installs systemd units (a timer that keeps the lead running). Run it only if you want that. The shipped units run as `root`. The script copies them from the checkout into `/etc/systemd/system`; to run as another user, use a `systemctl edit venture-lead.service` drop-in (`venture-lead@<n>.service` for a named instance, or `venture-lead@.service` for all of them) that sets `User`, `HOME` and `PATH`. It survives re-running `autostart-install.sh`; do not edit the checkout, since local changes there block `venture update`.
- **Sessions it starts.** `orc-opus` mode starts Claude sessions on its own: herdr worker sessions, and a successor lead session when it reaches its context budget, without asking you. The budget hook itself starts nothing.
- **Your user.** Everything runs as the user who starts it, with that user's `claude` login and Git credentials.
- **Cost.** Every worker, reviewer, planner and merge run spends your Claude usage (see Cost below).
- **Skill replacement.** `install.sh` deletes and recopies every skill directory it ships in `~/.claude/skills/` (`rm -rf` of each same-named directory, so local edits to those skills are lost). It also removes a retired `orc-fable` skill and hook if present.
- **Self-update is off by default.** The lead only pulls new code from `origin/main` and restarts on it when you set `[update] auto = true`. `venture update`, typed by hand, always runs. With `[update] auto = true` it pulls and runs upstream `main` (`install.sh` and the tests) as the lead's user. Several instances share one checkout, so another instance's update can still move this one (see [Self-update](docs/operator-guide.md#self-update-venture-update)).
- **Confinement has limits.** Workers run under Claude Code's sandbox with a stripped environment and no secrets, in a throwaway clone. This is not a guarantee against a hostile model; see [SECURITY.md](SECURITY.md) and the "Worker confinement" section of the [operator guide](docs/operator-guide.md).

## Requirements

- Linux or WSL2 (macOS untested).
- Claude Code CLI (`claude`), logged in. Tested with Claude Code 2.1.322.
- Python 3.11 or newer; the orchestrator uses only the standard library (`tomllib`).
- git 2.39.4, 2.40.2, 2.41.1, 2.42.2, 2.43.4, 2.44.1, 2.45.1 or newer (`venture sandbox-check` checks it).
- `bubblewrap` and `socat` on Linux/WSL2, for the worker sandbox.
- [herdr](https://github.com/ogulcancelik/herdr), a terminal multiplexer for coding agents (Linux and macOS; see its README for install options), to run the lead.
- GitHub access: a `github` MCP server connected in Claude Code is required (`claude mcp list` shows `github`; see the [operator guide](docs/operator-guide.md#how-to-run-the-lead-in-herdr)). The lead has no `gh`: its Review sweep and merged-PR checks go through the MCP server.
- `jq`, for the hooks and `orchestrator/herdr-up.sh`.
- `flock`, `setsid` and `nohup` (util-linux and coreutils), used by the shell scripts.
- `gh`, optional: `venture branch`, `plan`, `conflicts`, `pr`, `review`, `merge` and `prune` use it when you are logged in; without it `venture merge` can work through the GitHub MCP server for repos listed in `[automerge] github_mcp`.

## Install

```sh
git clone https://github.com/charoyan88/venture.git
cd venture
sh install.sh
```

`install.sh` changes only `~/.claude`:

- copies every directory under `skills/` to `~/.claude/skills/`, replacing a same-named one;
- copies `orc-opus-reminder.sh`, `orc-opus-budget.sh` and `agent-confine.sh` to `~/.claude/hooks/`;
- with `jq` present, adds the `orc-opus-budget.sh` hook (`PostToolUse`) to `~/.claude/settings.json` once, keeping other entries; if the file is not a single JSON object it warns and leaves it alone;
- removes a retired `~/.claude/skills/orc-fable` skill and its `orc-fable-reminder.sh` hook if present.

`sh install.sh --agent-confine` also wires the `agent-confine.sh` hook (`PreToolUse`). It takes Bash and MCP tools away from every Agent-tool subagent in every project, except one read-only search command. Without the flag the hook file is copied but not wired. Once wired it stays wired.

Add the reminder hooks to `~/.claude/settings.json` yourself (`install.sh` does not):

```json
{
  "hooks": {
    "SessionStart":     [{ "hooks": [{ "type": "command", "command": "~/.claude/hooks/orc-opus-reminder.sh", "timeout": 10 }] }],
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "~/.claude/hooks/orc-opus-reminder.sh", "timeout": 10 }] }]
  }
}
```

The reminder prints only when the environment has `VENTURE_ROLE=lead` (set by the Venture lead pane), where it points the session at the `venture-lead` skill and away from `orc-opus`, or after you typed `/orc-opus` in that session, where it keeps the session in orchestrator mode. The budget hook tells a `/orc-opus` session, once at 250000 tokens (`ORC_OPUS_CONTEXT_LIMIT` overrides; values below 100000 are ignored), to take no new work and write a handoff file; it starts nothing itself.

Typical skills flow: `/inspect`, then `/domain-rules`, then the generated `/dev`, then `/docs-sync` after pulls.

## Quick start (orchestrator)

1. Copy `orchestrator/config.example.toml` to `~/.config/venture/orchestrator.toml` and map your repos in `[repos]`. Every key is optional. Venture needs no secrets of its own: `gh` and `claude` keep their own logins. Never put tokens in `orchestrator.toml` or a task body. Nothing loads `~/.config/venture/.env`; the lead's and planner's profiles deny reading it, and the worker, reviewer and merge-test profiles read only their own directory (plus system paths and `[repos_read]`).
2. Call `venture` as `orchestrator/bin/venture` (or put `orchestrator/bin` on your `PATH`; the lead's wrapper does the latter). Below, `venture …` means that; `python3 -m orchestrator …` is the same tool and must run from the checkout root. Run `venture sandbox-check`. Nothing is started until it passes.
3. Create the board and add a task: `venture board init --next-id 1`, then set zones and add goals and tasks as described in [The board](docs/operator-guide.md#the-board). These are human-only commands; the lead is refused them.
4. Start the lead with `bash orchestrator/herdr-up.sh`, then check it with `venture status`.

Next: [Your first task](docs/operator-guide.md#your-first-task). To remove Venture, see [Uninstall](docs/operator-guide.md#uninstall).

The operator guide covers each step: [How to run the lead in herdr](docs/operator-guide.md#how-to-run-the-lead-in-herdr), [The board](docs/operator-guide.md#the-board), [Automerge: `venture merge`](docs/operator-guide.md#automerge-venture-merge), [Self-update](docs/operator-guide.md#self-update-venture-update), [Autostart in WSL](docs/operator-guide.md#autostart-in-wsl), [Planner](docs/operator-guide.md#planner-venture-planner), [Limits and cost accounting](docs/operator-guide.md#limits-and-cost-accounting), [Idle: `venture gate`](docs/operator-guide.md#idle-venture-gate). Start from the [Orchestrator](docs/operator-guide.md#orchestrator) section.

## Cost

Venture runs Claude models through your own Claude Code login; usage is billed to your Claude account or plan. Defaults: workers on `sonnet` at effort `high`, the PR reviewer on `opus`, the lead session on `opus` (`VENTURE_LEAD_MODEL` overrides), planner runs on `opus` (the planner itself at effort `xhigh`), up to 2 workers in parallel, at most 20 runs per day, 45 minutes and 60 turns per task, and the lead session hands off at 250000 tokens of context. Raise limits only on the data in `runs.csv`. Board polling is plain code and spends no model quota.

## Tests

```sh
python3 -m unittest discover orchestrator/tests
python3 -m unittest orchestrator.tests.test_runner
python3 -m unittest orchestrator.tests.test_board
bash skills/inspect/tests/read-only-bash-hook.test.sh
bash hooks/tests/orc-opus-reminder.test.sh
bash hooks/tests/orc-opus-budget.test.sh
bash hooks/tests/agent-confine.test.sh
bash hooks/tests/install.test.sh
```

The `agent-confine` test needs `jq` and `python3`. The first command runs all orchestrator tests; the second and third run one module each.

## License

MIT, see [LICENSE](LICENSE).
