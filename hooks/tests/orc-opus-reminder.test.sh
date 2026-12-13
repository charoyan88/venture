#!/usr/bin/env bash
# Tests for ../orc-opus-reminder.sh. Prints every failing case; exits 1 on any failure.
# orc-opus must switch on only by an explicit /orc-opus (VENTURE_ROLE=lead gets the
# venture-lead reminder), never by model: an Opus worker without the variable stays silent.
set -uo pipefail

dir=$(cd "$(dirname "$0")" && pwd)
hook="$(cd "$dir/.." && pwd)/orc-opus-reminder.sh"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

failures=0
total=0
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }

# run_hook <VENTURE_ROLE or -> <json>: sets $out and $rc. State is isolated in $work.
run_hook() {
  local role=$1 json=$2
  if [ "$role" = - ]; then
    out=$(printf '%s' "$json" | env -u VENTURE_ROLE XDG_STATE_HOME="$work/state" sh "$hook" 2>&1); rc=$?
  else
    out=$(printf '%s' "$json" | VENTURE_ROLE="$role" XDG_STATE_HOME="$work/state" sh "$hook" 2>&1); rc=$?
  fi
}

start() { printf '{"hook_event_name":"SessionStart","session_id":"%s","source":"%s","model":"%s"}' "$1" "$2" "$3"; }
prompt() { jq -cn --arg s "$1" --arg p "$2" '{hook_event_name:"UserPromptSubmit",session_id:$s,prompt:$p}'; }

# expect <loud|silent> <name> <role> <json>
expect() {
  local want=$1 name=$2
  total=$((total + 1))
  run_hook "$3" "$4"
  [ "$rc" = 0 ] || fail "$name: exit $rc, want 0"
  if [ "$want" = loud ]; then
    case "$out" in *orc-opus*) ;; *) fail "$name: expected the reminder, got '${out}'" ;; esac
  else
    [ -z "$out" ] || fail "$name: expected silence, got '${out}'"
  fi
}

# Lead by environment variable.
expect loud   "lead: SessionStart on Opus"             lead "$(start s1 startup claude-opus-5-5)"
expect loud   "lead: SessionStart, model unknown"      lead "$(start s1 startup '')"
expect loud   "lead: UserPromptSubmit"                 lead "$(prompt s1 'fix the bug')"
expect loud   "lead: works without valid input"        lead "not json"
total=$((total + 1))
run_hook lead "$(start s1 startup claude-opus-5-5)"
case "$out" in *VENTURE_ROLE=lead*) ;; *) fail "lead: message should name VENTURE_ROLE=lead" ;; esac
total=$((total + 1))
case "$out" in *"follow the venture-lead skill"*) ;; *) fail "lead: message should point at the venture-lead skill" ;; esac
total=$((total + 1))
case "$out" in *"do not load orc-opus"*) ;; *) fail "lead: message should say not to load orc-opus" ;; esac

# No variable: silent whatever the model.
expect silent "no role: SessionStart on Opus"          -    "$(start s2 startup claude-opus-5-5)"
expect silent "no role: SessionStart on Opus object"   -    '{"hook_event_name":"SessionStart","session_id":"s2","model":{"id":"claude-opus-5-5","display_name":"Opus"}}'
expect silent "no role: SessionStart on Fable"         -    "$(start s2 startup claude-fable-5-1)"
expect silent "no role: UserPromptSubmit"              -    "$(prompt s2 'implement the brief')"
expect silent "worker role: SessionStart on Opus"      worker "$(start s2 startup claude-opus-5-5)"
expect silent "empty role: UserPromptSubmit"           ''   "$(prompt s2 'hello')"
expect silent "no role: /orc-opus not on first line"   -    "$(prompt s2 $'please\n/orc-opus')"
expect silent "no role: similar command"               -    "$(prompt s2 '/orc-opusx go')"
expect silent "no role: empty input"                   -    ''
expect silent "no role: garbage input"                 -    'not json'

# Explicit /orc-opus marks only its own session.
expect loud   "explicit: /orc-opus"                    -    "$(prompt s3 '/orc-opus refactor the parser')"
expect loud   "explicit: bare /orc-opus"               -    "$(prompt s4 '  /orc-opus')"
expect loud   "explicit: later prompt same session"    -    "$(prompt s3 'next request')"
expect loud   "explicit: SessionStart after compact"   -    "$(start s3 compact claude-opus-5-5)"
expect silent "explicit: other session stays silent"   -    "$(prompt s5 'next request')"
expect silent "explicit: path-like session id ignored" -    "$(prompt ../x '/orc-opus go')"
[ ! -e "$work/x" ] || fail "path-like session id wrote outside the state dir"

# No jq: the variable still works, everything else is silent.
nojq="$work/nojq"; mkdir -p "$nojq"
for tool in sh cat grep head mkdir printf; do
  p=$(command -v "$tool") && ln -sf "$p" "$nojq/$tool"
done
total=$((total + 1))
out=$(printf '%s' "$(prompt s6 '/orc-opus go')" | PATH="$nojq" VENTURE_ROLE=lead XDG_STATE_HOME="$work/state" "$nojq/sh" "$hook" 2>&1); rc=$?
[ "$rc" = 0 ] && [ -n "$out" ] || fail "no jq + lead: expected the reminder, got rc=$rc '${out}'"
total=$((total + 1))
out=$(printf '%s' "$(prompt s6 '/orc-opus go')" | PATH="$nojq" XDG_STATE_HOME="$work/state" "$nojq/sh" "$hook" 2>&1); rc=$?
[ "$rc" = 0 ] && [ -z "$out" ] || fail "no jq, no role: expected silence, got rc=$rc '${out}'"

if [ "$failures" -eq 0 ]; then echo "OK: all $total checks passed"; else echo "$failures failure(s)"; fi
[ "$failures" -eq 0 ]
