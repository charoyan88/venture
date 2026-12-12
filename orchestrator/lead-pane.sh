#!/usr/bin/env bash
# Venture lead pane wrapper: run it in the lead pane of the instance's herdr workspace
# (instance `venture`: pane `lead` of workspace `venture`; any other VENTURE_INSTANCE <n>: `lead_<n>` of `venture_<n>`).
# Asks `venture gate` every 5 minutes and starts the lead (Claude Code on Opus,
# VENTURE_ROLE=lead, skill /venture-lead) only when there is work. A lead session ends
# by itself on handoff (lead_context_limit) or when there is nothing to do
# (`venture lead-idle` -> back to the gate). Wake by hand: touch <state dir>/WAKE.
# Stop: touch <state dir>/STOP (checked before each gate). The state dir is `venture paths --get state`
# (the default instance: ~/.local/state/venture).
# Only when the config has `[update] auto = true` (off by default): before each gate `venture update --auto` may move
# this checkout onto a newer main; then the wrapper execs itself.
# Not while a lead session of an earlier wrapper (an orphan) still runs: then there is no update, no gate and no start.
set -uo pipefail

here=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
bin="$here/orchestrator/bin"
model="${VENTURE_LEAD_MODEL:-opus}"
idle_sleep="${VENTURE_IDLE_SLEEP:-300}"
export PATH="$bin:$PATH" VENTURE_ROLE=lead

# A whole number >= 1 from the environment, else the default: 0 would make a wait a loop without a pause, and a word or
# a fraction would make `flock -w` fail on every turn.
posint() {  # $1: the value, $2: the default
  case "$1" in
    ''|*[!0-9]*) echo "$2" ;;
    *) if [ "$1" -ge 1 ] 2>/dev/null; then echo "$1"; else echo "$2"; fi ;;
  esac
}
lock_poll=$(posint "${VENTURE_LOCK_POLL:-60}" 60)         # slice of the wait for update.lock, seconds
lock_wait_max=$(posint "${VENTURE_LOCK_WAIT_MAX:-1800}" 1800)  # the whole wait for update.lock, seconds
pulse_sec=$(posint "${VENTURE_PULSE_SEC:-60}" 60)         # heartbeat period while there is no session, seconds

# The instance and its paths come from one place, so this script, `venture`, the claude lead and its hook agree.
# No `-e` here: an unanswered `venture paths` would leave $state empty and open /lead.lock, so each call checks.
instance=$(venture paths --get instance) || { echo "venture lead: venture paths failed"; exit 1; }
state=$(venture paths --get state) || { echo "venture lead: venture paths failed"; exit 1; }
config=$(venture paths --get config) || { echo "venture lead: venture paths failed"; exit 1; }
shared=$(venture paths --get shared) || { echo "venture lead: venture paths failed"; exit 1; }
rule=$(venture paths --get state_rule) || { echo "venture lead: venture paths failed"; exit 1; }
if [ -z "$instance" ] || [ -z "$state" ] || [ -z "$config" ] || [ -z "$shared" ] || [ -z "$rule" ]; then
  echo "venture lead: venture paths gave an empty value"
  exit 1
fi
export VENTURE_INSTANCE="$instance" VENTURE_STATE_DIR="$state" VENTURE_CONFIG="$config" VENTURE_SHARED_DIR="$shared"
# What `venture` under VENTURE_ROLE=lead holds these four to (instance.pin): the lead cannot swap in another config.
export VENTURE_LEAD_PIN="$instance|$state|$config|$shared"
mkdir -p "$state" "$shared"
head_at_start=$(git -C "$here" rev-parse HEAD 2>/dev/null)

# Held for the wrapper's whole life: one lead per state dir, and how herdr-up and `status` see it alive.
exec 9>"$state/lead.lock"
flock -n -E 75 9; rc=$?
if [ "$rc" -eq 75 ]; then
  echo "venture lead: another wrapper holds $state/lead.lock, exiting"
  exit 0
elif [ "$rc" -ne 0 ]; then
  echo "venture lead: flock failed (exit $rc; is flock installed?) on $state/lead.lock, exiting"
  exit 1
fi

# Which pane this wrapper is in, for herdr-up.sh: it closes the instance's other `lead` tabs (stale sessions) and
# must know which one is this one. Written under the lock, so the file is the live wrapper's; no herdr, no file.
if [ -n "${HERDR_PANE_ID:-}" ]; then printf '%s\n' "$HERDR_PANE_ID" >"$state/lead-pane"; else rm -f "$state/lead-pane"; fi

# Refused when this instance's repos or board overlap another instance's: two leads must never work one repo.
registered=$(venture instance-register) || { echo "venture lead: instance $VENTURE_INSTANCE refused: $registered"; exit 1; }

# Only what the lead needs: its scripts, herdr reads, sleep, its own state files (journal, PR and comment texts,
# findings, prs.json), the board through `venture board` (never its files) and PRs.
# dontAsk denies everything else instead of prompting, so the lead never hangs on a dialog. No deploy and no
# secret handling here, ever (docs/operator-guide.md, "What only a human does"): `deny` keeps the secrets file out of the bare Read.
settings=$(cat <<EOF
{
  "env": {"BASH_MAX_TIMEOUT_MS": "8700000", "BASH_DEFAULT_TIMEOUT_MS": "600000"},
  "permissions": {"allow": [
    "Skill", "Read", "Glob", "Grep",
    "Write($rule/lead-journal.md)", "Edit($rule/lead-journal.md)",
    "Write($rule/pr/**)", "Edit($rule/pr/**)",
    "Write($rule/findings/**)", "Edit($rule/findings/**)",
    "Write($rule/comments/**)", "Edit($rule/comments/**)",
    "Write($rule/prs.json)", "Edit($rule/prs.json)",
    "Bash(venture:*)", "Bash(sleep:*)", "Bash(date:*)",
    "Bash(herdr pane list:*)", "Bash(herdr pane get:*)", "Bash(herdr agent list:*)", "Bash(herdr tab list:*)",
    "mcp__github__create_pull_request", "mcp__github__list_pull_requests", "mcp__github__pull_request_read",
    "mcp__github__add_issue_comment"
  ], "deny": ["Read(~/.config/venture/.env)"]},
  "hooks": {"PostToolUse": [{"hooks": [{"type": "command", "command": "$bin/venture lead-hook", "timeout": 20}]}]}
}
EOF
)

# The heartbeat in the background while a cycle has no session yet, so that a long `venture update`, `sandbox-check` (which may
# start `claude`) or gate is not taken for a dead wrapper: supervision alarms after 20 minutes. It stops with
# the wrapper too: a pulse that outlived a killed wrapper would show a dead lead as alive.
# A beat is written to a file of its own and moved over lead-heartbeat: two writers (the loop and the pulse) never
# truncate it, so a reader never finds it empty. The name carries $BASHPID: the pulse's subshell shares $$ with the
# loop.
beat() {
  local tmp="$state/.lead-heartbeat.$BASHPID"
  { date -u +%FT%TZ >"$tmp" && mv -f "$tmp" "$state/lead-heartbeat"; } 2>/dev/null || rm -f "$tmp"
}
pulse_pid=
pulse_stop() {
  [ -z "$pulse_pid" ] || { kill "$pulse_pid" 2>/dev/null; wait "$pulse_pid" 2>/dev/null; }
  pulse_pid=
}
pulse_start() {
  pulse_stop
  (
    sleeper=  # set before the loop: a TERM before the first sleep must not hit an unbound variable in the trap
    # A TERM that comes while `date` writes the temp file runs the trap only after `date`, so the `mv` and the `rm -f`
    # of `beat` never run: the trap removes the temp file itself ($BASHPID is this subshell's pid, as in `beat`).
    trap 'kill "$sleeper" 2>/dev/null; rm -f "$state/.lead-heartbeat.$BASHPID"; exit 0' TERM
    while true; do  # not the idiom of the main loop below: test_update patches the script's first one
      sleep "$pulse_sec" & sleeper=$!
      wait "$sleeper"
      kill -0 "$wrapper_pid" 2>/dev/null || exit 0  # the wrapper is gone: no more beats
      beat
    done
  ) >/dev/null 2>&1 7>&- 9>&- &
  pulse_pid=$!
}
wrapper_pid=$$
trap pulse_stop EXIT

while :; do
  if [ -e "$state/STOP" ]; then
    echo "venture lead: $state/STOP exists, wrapper exits"
    break
  fi
  beat  # read by `venture status`
  pulse_start
  # lead.lock says that a wrapper is alive, not that no session is: if only the wrapper died (killed, crashed) the
  # session it started goes on, and this one must not start a second lead on the same board beside it. The session
  # holds lead-session.lock through the `flock` that starts it (below), until it ends. The check comes before
  # `venture update`: nobody holds update.lock for such an orphan session, so this wrapper must not run an update that
  # moves the checkout under it; it holds update.lock shared itself for as long as it waits (see below). After a
  # successful check nothing starts a session but this wrapper (under lead.lock), so the check is not repeated before
  # the start.
  flock -n -E 75 "$state/lead-session.lock" true; session_rc=$?
  # A failed update means the old code goes on: only a clear `restart` replaces the wrapper. With
  # `[update] auto = false` (the default) `--auto` does nothing and prints an empty reason: no line, no restart.
  update=
  [ "$session_rc" -ne 0 ] || update=$(venture update --auto)
  update_reason=$(printf '%s\n' "$update" | sed -n 's/.*"reason": "\(.*\)"$/\1/p')
  [ -z "$update_reason" ] || echo "== update: $update_reason"
  # A shared lock on update.lock from here until the session ends, dropped before every sleep except the one while an
  # orphan session runs: `venture update` (any instance) takes it exclusively without waiting, so the checkout is never
  # moved under a lead session that runs `venture` commands from it. It is taken before the HEAD check, so that an
  # instance whose update is still testing a new commit holds this one back: it never starts on a commit that the other
  # instance's tests have not passed (or rolled back). Taken before `lead-start` too, which consumes WAKE: a start that
  # never happens must not lose it. The wait is in slices of VENTURE_LOCK_POLL seconds (60, a whole number >= 1),
  # VENTURE_LOCK_WAIT_MAX seconds (1800) at most, and the heartbeat is rewritten after each slice: a wrapper that waits
  # for another instance's update is alive (supervision alarms after 20 minutes). A slice that ends busy is exit 75; any
  # other failure of flock ends the wait at once, so it cannot spin.
  exec 7>"$shared/update.lock"
  lock_from=$SECONDS
  while :; do
    flock -s -w "$lock_poll" -E 75 7; lock_rc=$?
    [ "$lock_rc" -eq 75 ] || break
    beat
    [ $(( SECONDS - lock_from )) -lt "$lock_wait_max" ] || break
  done
  if [ "$lock_rc" -ne 0 ]; then
    echo "== the shared update.lock was not taken (busy for ${lock_wait_max}s, or flock failed):" \
      "not starting a session now"
    exec 7>&-
    pulse_stop
    sleep 60  # an immediate flock or exec failure must not spin
    continue
  fi
  # Another instance's update moves this checkout too, and its `update` says "nothing to do" here: so the wrapper
  # also restarts itself when the checkout's HEAD is no longer the one it started with.
  head_now=$(git -C "$here" rev-parse HEAD 2>/dev/null)
  if printf '%s\n' "$update" | grep -q '"restart": true' || [ "$head_now" != "$head_at_start" ]; then
    exec 7>&-  # the new wrapper's own `venture update` needs the lock free
    pulse_stop
    exec bash "$here/orchestrator/lead-pane.sh"  # the new wrapper takes over lead.lock on its own
  fi
  if [ "$session_rc" -ne 0 ]; then
    pulse_stop
    if [ "$session_rc" -eq 75 ]; then
      echo "== a lead session of an earlier wrapper is still running ($state/lead-session.lock is held):" \
        "not starting another, next gate in ${idle_sleep}s"
      # The orphan session holds no update.lock: this wrapper keeps its shared one through the sleep (the sleep itself
      # does not inherit it), so that no instance's `venture update` moves the checkout under that session. The lock is
      # let go for the instant between two cycles (the next one opens it afresh): an update that lands exactly there is
      # the one gap, and the next cycle waits for it like for any other update.
      sleep "$idle_sleep" 7>&-
    else
      # flock itself failed: no session is known, so nothing is held off and the lock is let go before the sleep.
      exec 7>&-
      echo "== flock failed (exit $session_rc) on $state/lead-session.lock:" \
        "not starting a session, next gate in ${idle_sleep}s"
      sleep "$idle_sleep"
    fi
    exec 7>&-
    continue
  fi
  if ! sandbox=$(venture sandbox-check 2>&1); then
    echo "== sandbox-check failed: $(printf '%s' "$sandbox" | tr '\n' ' ')"
  fi
  # A failed gate means wait: only a clear `start` may spend Opus.
  verdict=$(venture gate)
  gate_reason=$(printf '%s\n' "$verdict" | sed -n 's/.*"reason": "\(.*\)"$/\1/p')
  if ! printf '%s\n' "$verdict" | grep -q '"decision": "start"'; then
    exec 7>&-
    pulse_stop
    echo "== gate: wait (${gate_reason:-gate failed: $verdict}), next in ${idle_sleep}s"
    sleep "$idle_sleep"
    continue
  fi
  pulse_stop  # from here the session's own output is the sign of life
  echo "== gate: start ($gate_reason)"
  venture lead-start >/dev/null
  started=$(date +%s)
  echo "== venture lead session starting $(date -u +%FT%TZ) (model $model)"
  # 7>&- 9>&- (update.lock, lead.lock): neither the session, what it starts, nor `venture lead-log` on its pipe
  # inherits them, so a long-lived descendant holds neither; only this wrapper and its short `venture` steps do.
  # `flock -o` holds lead-session.lock in its own process for as long as `claude` runs (and closes it for `claude`, so
  # a descendant cannot keep it): if this wrapper dies first, the next one sees the session alive. -n: never wait.
  flock -n -E 75 -o "$state/lead-session.lock" \
    claude -p "/venture-lead" --model "$model" --permission-mode dontAsk --settings "$settings" \
    --output-format stream-json --verbose 7>&- 9>&- | venture lead-log 7>&- 9>&-
  code=${PIPESTATUS[0]}
  exec 7>&-
  reason=$(venture lead-end --exit-code "$code" | sed -n 's/.*"reason": "\([a-z]*\)".*/\1/p')
  if [ "$reason" = idle ]; then
    echo "== nothing to do: next gate in ${idle_sleep}s"
    sleep "$idle_sleep"
  elif [ "$code" -ne 0 ] && [ $(( $(date +%s) - started )) -lt 60 ]; then
    echo "== lead exited with $code within a minute: backing off 60s"
    sleep 60
  else
    echo "== lead session ended ($reason, exit $code): starting the next one"
    sleep 3
  fi
done
