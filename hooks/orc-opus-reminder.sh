#!/bin/sh
# orc-opus reminder (SessionStart + UserPromptSubmit).
# Orchestrator mode is switched on explicitly, never by model: workers and
# reviewers may run on Opus too and must not turn into orchestrators.
#   VENTURE_ROLE=lead in the environment (set by the Venture `lead` pane wrapper)
#     -> on every SessionStart and UserPromptSubmit, send it to the venture-lead skill, not orc-opus.
#   A prompt starting with /orc-opus -> mark this session and remind; later
#     prompts (and SessionStart after compact/resume) in that session remind too.
# Anything else -> silent. Always exits 0.
lead_msg="Venture lead session (VENTURE_ROLE=lead): follow the venture-lead skill for every request, and do not load orc-opus, which is for sessions started with /orc-opus. If venture-lead has not been loaded in this session yet, invoke it with the Skill tool before any other tool call; if it is already loaded, keep following it. Exception: a subagent, fork or worker executing a brief just executes."
explicit_msg="Orchestrator mode was switched on with /orc-opus in this session: keep following the orc-opus skill for every request. If it has not been loaded yet, invoke it with the Skill tool before any other tool call. Exception: a subagent, fork or worker executing a brief just executes."

input=$(cat 2>/dev/null)
if [ "${VENTURE_ROLE:-}" = lead ]; then
  printf '%s\n' "$lead_msg"
  exit 0
fi

command -v jq >/dev/null 2>&1 || exit 0
field() { printf '%s' "$input" | jq -r --arg k "$1" '.[$k] // empty | strings' 2>/dev/null; }
event=$(field hook_event_name); sid=$(field session_id)
case "$sid" in ''|*/*|.*) exit 0 ;; esac
dir="${XDG_STATE_HOME:-$HOME/.local/state}/orc-opus"; mark="$dir/$sid"

case "$event" in
  UserPromptSubmit)
    prompt=$(field prompt)
    if printf '%s\n' "$prompt" | head -n 1 | grep -Eq '^[[:space:]]*/orc-opus([[:space:]]|$)'; then
      mkdir -p "$dir" && : > "$mark"
    fi
    [ -f "$mark" ] && printf '%s\n' "$explicit_msg" ;;
  SessionStart)
    [ -f "$mark" ] && printf '%s\n' "$explicit_msg" ;;
esac
exit 0
