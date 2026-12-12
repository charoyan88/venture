#!/usr/bin/env bash
# Tests for ../orc-opus-budget.sh. Prints every failing case; exits 1 on any failure.
# The budget applies only to a main-thread session with /orc-opus on and no VENTURE_ROLE=lead.
set -uo pipefail

dir=$(cd "$(dirname "$0")" && pwd)
hook="$(cd "$dir/.." && pwd)/orc-opus-budget.sh"

work=$(mktemp -d) || exit 1
[ -n "$work" ] && [ -d "$work" ] || exit 1
trap 'rm -rf "$work"' EXIT
proj="$work/proj"; mkdir -p "$proj"          # a project with no orchestrator/ and no Venture config
export HOME="$work/home"; mkdir -p "$HOME"
export XDG_STATE_HOME="$work/state"
unset VENTURE_ROLE ORC_OPUS_CONTEXT_LIMIT

failures=0
total=0
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }

# usage_line <input> <cache_read> <output> [sidechain]: one assistant transcript entry.
usage_line() {
  jq -cn --argjson i "$1" --argjson c "$2" --argjson o "$3" --argjson s "${4:-false}" \
    '{type:"assistant",isSidechain:$s,message:{usage:{input_tokens:$i,cache_creation_input_tokens:0,cache_read_input_tokens:$c,output_tokens:$o}}}'
}
# transcript <name> <lines...>: writes $work/<name>.jsonl and prints its path.
transcript() { local n=$1; shift; printf '%s\n' "$@" > "$work/$n.jsonl"; echo "$work/$n.jsonl"; }
mark() { mkdir -p "$XDG_STATE_HOME/orc-opus" && : > "$XDG_STATE_HOME/orc-opus/$1"; }
input() { # <sid> <transcript> [extra json]
  jq -cn --arg s "$1" --arg t "$2" --argjson x "${3:-{\}}" \
    '{hook_event_name:"PostToolUse",session_id:$s,transcript_path:$t,tool_name:"Bash"} + $x'
}
# run <json>: sets $out and $rc; runs in the project dir.
run() { out=$(cd "$proj" && printf '%s' "$1" | sh "$hook" 2>&1); rc=$?; }
# expect <loud|silent> <name> <json>
expect() {
  total=$((total + 1)); run "$3"
  [ "$rc" = 0 ] || fail "$1/$2: exit $rc, want 0"
  if [ "$1" = loud ]; then
    case "$out" in *handoff*) ;; *) fail "$2: expected the handoff instruction, got '${out}'" ;; esac
  else
    [ -z "$out" ] || fail "$2: expected silence, got '${out}'"
  fi
}

over=$(transcript over "$(usage_line 10 249990 5)")      # 250005
at=$(transcript at "$(usage_line 0 249990 10)")          # exactly 250000
under=$(transcript under "$(usage_line 10 249000 5)")    # 249015

# Over the limit, mode on: one JSON object with the instruction as additionalContext.
mark s1
total=$((total + 1)); run "$(input s1 "$over")"
[ "$rc" = 0 ] || fail "over: exit $rc"
printf '%s' "$out" | jq -e '.hookSpecificOutput.hookEventName == "PostToolUse" and (.hookSpecificOutput.additionalContext | test("handoff"))' >/dev/null 2>&1 \
  || fail "over: not a PostToolUse additionalContext object: '${out}'"
ctx=$(printf '%s' "$out" | jq -r '.hookSpecificOutput.additionalContext' 2>/dev/null)
for word in "new work" "done" "running" "waiting" "open decisions" "outside the project" "successor" "herdr" "same model" "/orc-opus" "merge or push" "already approved" \
  "do not ask the operator" "confirm it began working" "retry once" "claude --model" "Stop only after" "first line starts with /orc-opus" "orc-opus skill" "Start nothing but the successor"; do
  case "$ctx" in *"$word"*) ;; *) fail "instruction lacks '$word'" ;; esac
done
for word in "launch" "no automatic restart" "the path of the file and how to continue" "start a new session and point it"; do
  case "$ctx" in *"$word"*) fail "instruction still says '$word'" ;; esac
done
case "$ctx" in *"250000"*) ;; *) fail "instruction does not name the limit" ;; esac
case "$ctx" in *venture*|*Venture*) fail "instruction mentions Venture" ;; esac
expect silent "once per session: second call"            "$(input s1 "$over")"

# Threshold edges.
mark s2; expect loud   "exactly at the limit"            "$(input s2 "$at")"
mark s3; expect silent "just under the limit"            "$(input s3 "$under")"

# The mode must be on for this session.
expect silent "no mode: session without /orc-opus"       "$(input s4 "$over")"
mark s5; expect silent "mode on for another session only" "$(input s4 "$over")"

# Lead, workers' siblings: VENTURE_ROLE=lead gets nothing from this hook (venture lead-hook covers it).
mark s6
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s6 "$over")" | VENTURE_ROLE=lead sh "$hook" 2>&1); rc=$?
{ [ "$rc" = 0 ] && [ -z "$out" ]; } || fail "lead: expected silence, got rc=$rc '${out}'"
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s6 "$over")" | VENTURE_ROLE=worker sh "$hook" 2>&1); rc=$?
[ "$rc" = 0 ] && case "$out" in *handoff*) ;; *) false ;; esac || fail "worker role with the mode on: want the instruction, got '${out}'"

# A subagent's call carries agent_id and stays silent, and does not use up the once-per-session state.
mark s7
expect silent "subagent call (agent_id)"                 "$(input s7 "$over" '{"agent_id":"a1b2c3","agent_type":"Explore"}')"
expect loud   "main call after a subagent call"          "$(input s7 "$over")"
mark s7b; expect loud "empty agent_id is the main thread" "$(input s7b "$over" '{"agent_id":""}')"

# Tokens come from the last main-thread usage entry only.
mark s8; expect silent "after compaction: last entry is small"   "$(input s8 "$(transcript compacted "$(usage_line 0 300000 5)" "$(usage_line 0 40000 5)")")"
mark s9; expect silent "sidechain entry with big usage ignored"  "$(input s9 "$(transcript side "$(usage_line 0 1000 5)" "$(usage_line 0 400000 5 true)")")"
mark s10; expect loud  "non-assistant lines after the usage entry" \
  "$(input s10 "$(transcript tail "$(usage_line 0 300000 5)" '{"type":"user","message":{"content":"hi"}}' '{"type":"system"}')")"
long=(); long+=("$(usage_line 0 300000 5)"); for _ in $(seq 150); do long+=('{"type":"user","message":{"content":"x"}}'); done
mark s11; expect loud  "usage entry 150 lines from the end"     "$(input s11 "$(transcript long "${long[@]}")")"

# Missing or malformed input: silent, exit 0.
mark s12
expect silent "missing transcript file"                  "$(input s12 "$work/nope.jsonl")"
expect silent "no transcript_path"                       '{"hook_event_name":"PostToolUse","session_id":"s12"}'
expect silent "empty transcript"                         "$(input s12 "$(transcript empty '')")"
expect silent "malformed transcript"                     "$(input s12 "$(transcript junk 'not json' '{"type":"assis' '[1,2')")"
expect silent "assistant entry without usage"            "$(input s12 "$(transcript nousage '{"type":"assistant","message":{}}')")"
expect silent "garbage stdin"                            'not json'
expect silent "empty stdin"                              ''
expect silent "transcript_path is a directory"           "$(input s12 "$work")"

# Limit override by environment variable.
mark s13
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s13 "$under")" | ORC_OPUS_CONTEXT_LIMIT=100000 sh "$hook" 2>&1)
case "$out" in *100000*) ;; *) fail "override 100000: expected the instruction naming 100000, got '${out}'" ;; esac
mark s14
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s14 "$over")" | ORC_OPUS_CONTEXT_LIMIT=900000 sh "$hook" 2>&1)
[ -z "$out" ] || fail "override 900000: expected silence, got '${out}'"
for bad in abc -5 0 00 000 '' 12k 1.5 ' ' 99999999999999999999999999 1000000000000000; do
  mark s15; rm -f "$XDG_STATE_HOME/orc-opus/s15.budget"
  total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s15 "$over")" | ORC_OPUS_CONTEXT_LIMIT="$bad" sh "$hook" 2>"$work/err"); [ ! -s "$work/err" ] || fail "bad override '$bad': stderr noise: $(cat "$work/err")"
  case "$out" in *250000*) ;; *) fail "bad override '$bad': expected the 250000 default, got '${out}'" ;; esac
done
# A limit below 100000 is ignored: a session starts at 44-52k tokens, a low limit would hand off at once, again and again.
mark s20
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s20 "$under")" | ORC_OPUS_CONTEXT_LIMIT=99999 sh "$hook" 2>&1); [ -z "$out" ] || fail "limit 99999: expected the default (silent under 250000), got '${out}'"
mark s21
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s21 "$at")" | ORC_OPUS_CONTEXT_LIMIT=99999 sh "$hook" 2>&1)
case "$out" in *"limit of 250000"*) ;; *) fail "limit 99999: expected the instruction naming the limit 250000, got '${out}'" ;; esac
# A new threshold is announced again in the same session.
mark s16
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s16 "$over")" | ORC_OPUS_CONTEXT_LIMIT=200000 sh "$hook" 2>&1); [ -n "$out" ] || fail "threshold 200000: expected the instruction"
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s16 "$over")" | ORC_OPUS_CONTEXT_LIMIT=200000 sh "$hook" 2>&1); [ -z "$out" ] || fail "threshold 200000 twice: expected silence"
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s16 "$over")" | ORC_OPUS_CONTEXT_LIMIT=240000 sh "$hook" 2>&1); [ -n "$out" ] || fail "threshold 240000: expected the instruction"

# Handoff location: the scratchpad directory from the hook input, never the project.
mark s17
total=$((total + 1)); run "$(input s17 "$over" "$(jq -cn --arg d "$work/scratch" '{scratchpad_dir:$d}')")"
case "$out" in *"$work/scratch"*) ;; *) fail "scratchpad_dir not named in the instruction: '${out}'" ;; esac
mark s18; expect loud "no scratchpad_dir: still instructs" "$(input s18 "$over")"
case "$out" in *"$XDG_STATE_HOME/orc-opus/handoff-s18.md"*) ;; *) fail "no memory or scratchpad: no fallback path outside the project in '${out}'" ;; esac
case "$out" in *"$proj"*) fail "fallback path is inside the project" ;; esac
[ -z "$(ls -A "$proj")" ] || fail "hook wrote into the project directory: $(ls -A "$proj")"

# Session ids that could escape the state dir are ignored.
mkdir -p "$XDG_STATE_HOME/orc-opus"; : > "$XDG_STATE_HOME/x"
expect silent "path-like session id"                     "$(input ../x "$over")"
[ ! -e "$XDG_STATE_HOME/x.budget" ] || fail "path-like session id wrote outside the state dir"

# The skill carries the commands the instruction points at.
skill="$(cd "$dir/../.." && pwd)/skills/orc-opus/SKILL.md"
skilltext=$(cat "$skill" 2>/dev/null)
for word in '--until working --until blocked --timeout' '--workspace' '"/orc-opus Continue from the handoff:' 'HERDR_WORKSPACE_ID' 'Never leave two attempts alive' 'stop that attempt' 'a prompt with nothing under it is a failed start' 'forward it to the successor' 'below 100000'; do
  total=$((total + 1))
  case "$skilltext" in *"$word"*) ;; *) fail "skill lacks '$word'" ;; esac
done
total=$((total + 1))
case "$skilltext" in *'Do not use `agent wait` for this'*) fail "skill still bans agent wait for the confirmation" ;; esac

# Independent of Venture: no orchestrator import, no venture call, no config read.
total=$((total + 1))
if grep -v '^[[:space:]]*#' "$hook" | grep -Eq 'orchestrator|venture |\.config/venture'; then fail "hook refers to orchestrator or venture"; fi

# No jq: silent.
nojq="$work/nojq"; mkdir -p "$nojq"
for tool in sh cat grep head tail mkdir printf tr sed; do p=$(command -v "$tool") && ln -sf "$p" "$nojq/$tool"; done
mark s19
total=$((total + 1)); out=$(cd "$proj" && printf '%s' "$(input s19 "$over")" | PATH="$nojq" "$nojq/sh" "$hook" 2>&1); rc=$?
{ [ "$rc" = 0 ] && [ -z "$out" ]; } || fail "no jq: expected silence, got rc=$rc '${out}'"

if [ "$failures" -eq 0 ]; then echo "OK: all $total checks passed"; else echo "$failures failure(s)"; fi
[ "$failures" -eq 0 ]
