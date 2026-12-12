<!-- template-version: 2026-10-27.1 -->
# Commands

Run from the repo root. There are no migrations, build steps, or package installs.

## Setup

```sh
sh install.sh                          # copy skills and hooks into ~/.claude (wires the budget hook; add --agent-confine to wire the subagent-confinement hook)
sh orchestrator/autostart-install.sh   # as root, from the permanent checkout: enable venture-lead.timer (default instance)
sh orchestrator/autostart-install.sh <name>   # the same for instance <name>: venture-lead@<name>.timer
```

Config: copy `orchestrator/config.example.toml` to `~/.config/venture/orchestrator.toml` (instance `<name>`: `~/.config/venture/<name>.toml`, with only that project's repos in `[repos]`).

On Linux and WSL2 install `bubblewrap` and `socat` first; without them `venture sandbox-check` fails.

## Test

```sh
python3 -m unittest discover orchestrator/tests        # whole orchestrator suite
python3 -m unittest orchestrator.tests.test_runner     # one module
python3 -m unittest orchestrator.tests.test_instance   # instance names and paths, `venture paths`, the registry
python3 -m unittest orchestrator.tests.test_instances  # two instances in one HOME
bash skills/inspect/tests/read-only-bash-hook.test.sh
bash hooks/tests/orc-opus-reminder.test.sh
bash hooks/tests/orc-opus-budget.test.sh
bash hooks/tests/agent-confine.test.sh
bash hooks/tests/install.test.sh
bash -n <file.sh>                                      # syntax check of one script
```

`bash -n` reads only its first file argument, so run it once per script.

## Inspect the orchestrator

```sh
python3 -m orchestrator --help
python3 -m orchestrator status                  # also prints the sandbox check line
python3 -m orchestrator dry-run
python3 -m orchestrator report --days 7
python3 -m orchestrator sandbox-check           # canary per claude version; exit 0 passed, 1 failed, never ran or unknown
python3 -m orchestrator agent-settings <dir> [--bash]   # confined profile for a package in any project: settings path, then `flags: ...`
python3 -m orchestrator paths [--get KEY]       # the instance's names and paths as JSON, or one raw value
```

`venture paths` needs no loadable config. Keys: `instance`, `state`, `config`, `worktrees`, `shared`, `journal`, `pr`, `comments`, `findings`, `prs_json`, `workspace`, `lead_label`, `unit`, `state_rule`, `log_dir` (null when the config does not load); an unknown key exits 2.

## Run the lead

```sh
bash orchestrator/herdr-up.sh                 # idempotent start of the default instance
bash orchestrator/herdr-up.sh <name>          # idempotent start of instance <name> (workspace venture_<name>, pane lead_<name>)
touch ~/.local/state/venture/STOP             # stop before the next gate
touch ~/.local/state/venture/WAKE             # wake within one gate interval
```

The STOP and WAKE paths above are the default instance's; for instance `<name>` they are in `VENTURE_INSTANCE=<name> venture paths --get state` (`~/.local/state/venture-<name>/`).

`orchestrator/bin/venture <command>` is the lead's toolkit; `python3 -m orchestrator --help` lists the commands. Besides the task flow (`branch`, `spawn`, `wait-any`, `commit`, `pr`, `review`, `finish`, `merge`, `rebase`, ...), `venture run-outside --ref <VEN-n> --name <name>` runs a fixed command from the `[outside]` config table for a worker that asked for it (`QUESTION: outside: <name>`). `venture instance-register` (run once by `lead-pane.sh` after it holds `lead.lock`) records the instance's repos and board in the shared registry and exits 3 when they overlap another instance's. `venture repo add` runs the same repo checks against the other registered instances before it clones or writes the config.

## Environment variables

- `VENTURE_INSTANCE`: the instance name (default `venture`, which keeps the legacy paths and names). It is lower-cased, any character outside `[a-z0-9_-]` becomes `_`, it starts with a letter or digit, and `shared` and `orchestrator` are reserved. Instance `<n>`: state `~/.local/state/venture-<n>`, config `~/.config/venture/<n>.toml`, workspace `venture_<n>`, pane `lead_<n>`, unit `venture-lead@<n>`.
- `VENTURE_STATE_DIR`, `VENTURE_CONFIG`: explicit overrides of the instance's state dir and config path. The worktree root (`<state>/worktrees`) and the default log dir (`<state>/logs`) follow `VENTURE_STATE_DIR`; `[paths] log_dir` overrides the log dir.
- `VENTURE_SHARED_DIR`: the dir the instances share (`pause.json`, `instances.json`, `update.lock`, `herdr-server.lock`, their locks); default `venture-shared` next to the state dir (`~/.local/state/venture-shared`).
- `VENTURE_LEAD_PIN`: `instance|state|config|shared`, the four values above joined (`instance.pin()`); only `lead-pane.sh` exports it. Under `VENTURE_ROLE=lead`, `cli.lead_refusal` refuses a `venture` run whose own four differ from it. It catches an accidental mismatch only, not a directed lead (`safety-rules.md`).
- `lead-pane.sh` exports the four variables above and the pin, `herdr-up.sh` passes the four on `herdr pane run` (as `env VAR=… bash lead-pane.sh`, so the pane's shell need not be a POSIX one), `venture spawn` passes the four (not the pin) to the worker's tab; `runner.worker_env()` removes all five from every `claude` process.
