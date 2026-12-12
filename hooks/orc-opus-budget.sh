#!/bin/sh
# orc-opus context budget (PostToolUse).
# A session that was switched on with /orc-opus (the mark orc-opus-reminder.sh writes) gets one
# handoff instruction once its context reaches the limit. Silent for: the Venture lead (VENTURE_ROLE=lead,
# `venture lead-hook` covers it), a subagent's call (the input carries agent_id), a session without the
# mode, and anything unreadable. Standalone: no orchestrator import, no `venture`, no project config.
#   ORC_OPUS_CONTEXT_LIMIT  tokens; default 250000. Anything but an integer of at least 100000 and at most 15 digits
#   (after leading zeros) falls back to the default: a session starts at 44-52k tokens, so a lower limit
#   would make every successor hand off at once, with no human left to stop the chain.
# At the limit the session writes the handoff, starts its successor itself (herdr) and stops once it is confirmed working; without herdr it gives the operator one command. The hook only tells; it starts nothing.
# The instruction is said once per session and limit (state: $dir/<session_id>.budget). Always exits 0.
input=$(cat 2>/dev/null)
[ "${VENTURE_ROLE:-}" = lead ] && exit 0
command -v jq >/dev/null 2>&1 || exit 0

limit=${ORC_OPUS_CONTEXT_LIMIT:-250000}
case "$limit" in
  ''|*[!0-9]*) limit=250000 ;;
  *) while [ "${limit#0}" != "$limit" ]; do limit=${limit#0}; done
     { [ -n "$limit" ] && [ "${#limit}" -le 15 ] && [ "$limit" -ge 100000 ]; } || limit=250000 ;;
esac

# One jq call for the fields; unit separator keeps empty fields in place.
fields=$(printf '%s' "$input" | jq -r '[(.agent_id // ""), (.session_id // ""), (.transcript_path // ""), (.scratchpad_dir // "")] | map(tostring) | join("\u001f")' 2>/dev/null) || exit 0
IFS=$(printf '\037') read -r agent sid transcript scratch <<EOF2
$fields
EOF2
[ -z "$agent" ] || exit 0
case "$sid" in ''|*/*|.*) exit 0 ;; esac
dir="${XDG_STATE_HOME:-$HOME/.local/state}/orc-opus"
[ -f "$dir/$sid" ] || exit 0
[ -f "$transcript" ] || exit 0
[ "$(cat "$dir/$sid.budget" 2>/dev/null)" = "$limit" ] && exit 0

# Context size = usage of the last main-thread assistant entry. Only the tail is read: this runs on every tool call.
tokens=$(tail -n 200 "$transcript" 2>/dev/null | jq -Rr '
  fromjson? | select(type == "object" and .type == "assistant" and (.isSidechain | not))
  | ((.message? | .usage?) // {}) | [.input_tokens, .cache_creation_input_tokens, .cache_read_input_tokens, .output_tokens]
  | (map(numbers) | add // 0) | select(. > 0)' 2>/dev/null | tail -n 1)
case "$tokens" in ''|*[!0-9]*) exit 0 ;; esac
[ "$tokens" -ge "$limit" ] || exit 0

printf '%s\n' "$limit" > "$dir/$sid.budget" 2>/dev/null
where="the memory directory of this session if it has one (add a pointer line to its MEMORY.md), otherwise the scratchpad directory"
[ -n "$scratch" ] && where="$where ($scratch)"
where="$where, and if the session has neither, $dir/handoff-$sid.md"
jq -cn --arg tokens "$tokens" --arg limit "$limit" --arg where "$where" '{hookSpecificOutput: {hookEventName: "PostToolUse", additionalContext:
  ("ORC-OPUS CONTEXT LIMIT: the context is " + $tokens + " tokens, at or over the limit of " + $limit + ". Take no new work and do not start further fan-outs. Finish what can be finished now and park what cannot: a running agent or worker is left running or stopped, not abandoned unrecorded. Then write a handoff file in " + $where + ", outside the project and its repository: what is done, what is running (names, branches, PRs, where each one reports), what is waiting and for whom, open decisions, and exactly how a new session continues. Complete the handoff yourself and do not ask the operator anything: starting the successor needs no approval. End the file with how the successor continues. If HERDR_ENV=1, start the successor in a new tab of this herdr workspace, in the same project directory, on the same model as this session, with a first prompt whose first line starts with /orc-opus and names the handoff file; the commands are in the orc-opus skill, section \"Running long, and finishing\". Then confirm it began working. If that fails, close the failed attempt and then retry once under the same name, lead_<name> as the skill says. Without herdr, or if the retry failed, starting is not possible: give the operator one command, cd \"<project dir>\" && claude --model <this model> \"/orc-opus Continue from the handoff: <path>\", and say what failed if it was a failure. Do not merge or push anything that was not already approved. Start nothing but the successor. Stop only after the successor is confirmed working or the one command is given, and end with one line naming its tab and the file.")}}' 2>/dev/null
exit 0
