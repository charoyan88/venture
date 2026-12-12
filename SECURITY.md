# Security

## Reporting a vulnerability

Open a private security advisory on the GitHub repository (Security tab, "Report a vulnerability"). Do not file a public issue for a vulnerability. If the "Report a vulnerability" button is not available, open an issue asking for a private contact, without any details. There is no email address for reports.

This is an experimental, single-maintainer project; there is no response-time guarantee.

## Threat model

Venture runs autonomous Claude Code agents on your machine, as the user who starts them. The details are in the "Worker confinement" section of [docs/operator-guide.md](docs/operator-guide.md); this is a summary of what it claims.

**What the confinement does**

- Every `claude` run uses one permission profile, built in one place (`runner.profile_settings`, `runner.profile_flags`): `dontAsk` mode, reads blocked outside the working directories, hooks and auto memory off. No `--dangerously-skip-permissions`.
- Runs that have a shell (workers, the merge tests, the sandbox canary) also run under Claude Code's sandbox: sandbox on and required, no unsandboxed commands, strict network allowlist, reads denied outside the run's directory (system paths and `[repos_read]` excepted), edits allowed only inside it.
- The reviewer and the planner run with no shell: read-only tools, and the read rule that blocks reads outside their working directory. They have no sandbox block, because no command runs.
- A worker runs in a throwaway clone with no `origin` and no hooks, and never sees the repository's own `.git`. The orchestrator copies the clone's files out without following links and never opens the clone's `.git`.
- A worker's environment is stripped: `GH_*`, `GITHUB_*`, `*_TOKEN`, `*_API_KEY`, anything with `SECRET` or `PASSWORD`, `HERDR_*`, the Venture instance variables and `CLAUDE*` variables (except the login's `CLAUDE_CODE_OAUTH_TOKEN` and `CLAUDE_CONFIG_DIR`) are removed.
- `venture sandbox-check` runs a canary through the worker's own profile and nothing starts until it passes.
- Venture's own code merges only through `venture merge`, which is off by default and never merges a PR that touches a sensitive path or fails a check. A refused PR either goes to the operator (a sensitive path, no tests configured in `[automerge.tests]`, a diff changed since review, a wrong base and similar) or stays in Review (tests or CI pending; failing tests or CI are retried after the base branch moves). You may instead run a supervising Claude Code session in `orc-opus` mode (`skills/orc-opus/SKILL.md`, rules 5 and 10-12), which reviews, tests and merges those PRs itself, sensitive ones included. That is the operator's choice of setup.

**What it does not do**

- It is not a security boundary beyond what Claude Code's sandbox provides. If that sandbox fails on your machine or has a bug, the confinement fails with it. The canary does not cover the network, a subagent, macOS Keychain or hard links.
- Residual risk named in the guide: when your Claude login is the `CLAUDE_CODE_OAUTH_TOKEN` environment variable, sandboxed test code can read it. Log in through the credentials file under `CLAUDE_CONFIG_DIR` instead.
- Agent-tool subagents of the lead session are confined only if you installed with `sh install.sh --agent-confine`.
- macOS is untested.
- The lead session, the autostart units and `venture run-outside` commands run with your user's full access; the shipped systemd units run as `root`.
- Review what Venture's workers produce. A PR it opens is code written by a model.

## Secrets

Venture itself reads no secrets. `gh` and `claude` keep their own logins. Never commit tokens, or put them in `orchestrator.toml` or in a task body. Nothing loads `~/.config/venture/.env`. The lead's profile denies reading it (`orchestrator/lead-pane.sh`, a fixed path) and the planner's does too (through `env_path()`); workers, the reviewer and merge tests are confined to their own directories (plus system paths and `[repos_read]`) by their profiles anyway; other sessions, such as a supervising session or unconfined Agent subagents, are not restricted.
