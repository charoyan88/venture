#!/bin/sh
# Usage: sh install.sh [--agent-confine]
# Copies skills to ~/.claude/skills and the hooks to ~/.claude/hooks; wires the budget hook (PostToolUse) into
# settings.json. The agent-confine hook (PreToolUse, no matcher) is copied too but wired only with --agent-confine
# (it takes Bash and MCP away from every Agent-tool subagent in every project); once wired it stays wired.
set -e
wire_confine=0
for arg in "$@"; do
  case "$arg" in
    --agent-confine) wire_confine=1 ;;
    *) echo "usage: sh install.sh [--agent-confine]" >&2; exit 2 ;;
  esac
done
here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$HOME/.claude/skills" "$HOME/.claude/hooks"
# orc-opus replaces orc-fable: remove the old mode so only one orchestrator mode exists.
rm -rf "$HOME/.claude/skills/orc-fable"
rm -f "$HOME/.claude/hooks/orc-fable-reminder.sh"
for s in "$here"/skills/*/; do
  n=$(basename "$s"); rm -rf "$HOME/.claude/skills/$n"; cp -r "$s" "$HOME/.claude/skills/$n"
done
cp "$here/hooks/orc-opus-reminder.sh" "$here/hooks/orc-opus-budget.sh" "$here/hooks/agent-confine.sh" "$HOME/.claude/hooks/"
chmod +x "$HOME/.claude/hooks/orc-opus-reminder.sh" "$HOME/.claude/hooks/orc-opus-budget.sh" "$HOME/.claude/hooks/agent-confine.sh" "$HOME"/.claude/skills/inspect/*.sh
echo "Installed. Add the orc-opus reminder hook to ~/.claude/settings.json (see README.md)."
if grep -qs 'orc-fable-reminder' "$HOME/.claude/settings.json"; then
  echo "Note: ~/.claude/settings.json still references orc-fable-reminder.sh; point it at orc-opus-reminder.sh."
fi

# Wire a hook into settings.json once, keeping every other entry. Wiring never fails
# the install (`venture update` rolls back on a nonzero exit): any problem is a warning on stderr and the
# settings file stays as it was. Written through a temp file in the same directory, only when a change is needed.
# wire_hook <event> <script file name in ~/.claude/hooks> [check]: an entry with no matcher; any command ending in the file name counts as wired.
# With a third argument it only checks: status 0 when wired, 1 otherwise, nothing written.
wire_hook() {
  settings=$(readlink -f "$HOME/.claude/settings.json" 2>/dev/null)
  if [ -z "$settings" ]; then
    [ ! -L "$HOME/.claude/settings.json" ] || return 1   # a symlink we cannot resolve: never replace it
    settings="$HOME/.claude/settings.json"
  fi
  body=
  if [ -e "$settings" ]; then body=$(cat "$settings") || return 1; fi
  case "$body" in *[![:space:]]*) ;; *) body='{}' ;; esac
  printf '%s' "$body" | jq -es 'length == 1 and (.[0] | type == "object")' >/dev/null 2>&1 || return 1
  printf '%s' "$body" | jq -e --arg ev "$1" --arg f "$2" 'any((.hooks[$ev] // [])[]?; any(.hooks[]?; (.command? // "" | tostring) | endswith($f)))' >/dev/null 2>&1
  case $? in 0) return 0 ;; 1) ;; *) return 1 ;; esac   # 1 = not wired; any other status is a jq error
  [ -z "${3:-}" ] || return 1
  new=$(printf '%s' "$body" | jq --arg ev "$1" --arg f "$2" '
    .hooks //= {} | .hooks[$ev] //= []
    | .hooks[$ev] += [{hooks: [{type: "command", command: ("~/.claude/hooks/" + $f), timeout: 10}]}]
  ') || return 1
  tmp=$(mktemp "$settings.XXXXXX") || return 1
  if [ -e "$settings" ]; then cp -p "$settings" "$tmp" || { rm -f "$tmp"; return 1; }; else chmod 644 "$tmp" || { rm -f "$tmp"; return 1; }; fi
  { printf '%s\n' "$new" > "$tmp" && mv -f "$tmp" "$settings"; } || { rm -f "$tmp"; return 1; }
}
if ! command -v jq >/dev/null 2>&1; then
  echo "Warning: jq not found; add the PostToolUse hook ~/.claude/hooks/orc-opus-budget.sh and, if you want subagents confined, the PreToolUse hook ~/.claude/hooks/agent-confine.sh (no matcher) to ~/.claude/settings.json yourself (see README.md). The hooks need jq." >&2
else
  if ! wire_hook PostToolUse orc-opus-budget.sh; then
    echo "Warning: could not add the orc-opus budget hook to ~/.claude/settings.json (not a single JSON object of the expected shape, or not writable); the file was left as it was. Fix it or add the PostToolUse hook ~/.claude/hooks/orc-opus-budget.sh by hand (see README.md)." >&2
  fi
  if [ "$wire_confine" = 1 ]; then
    if ! wire_hook PreToolUse agent-confine.sh; then
      echo "Warning: could not add the agent-confine hook to ~/.claude/settings.json (not a single JSON object of the expected shape, or not writable); the file was left as it was. Fix it or add the PreToolUse hook ~/.claude/hooks/agent-confine.sh (no matcher) by hand: without it the lead's subagents are not confined." >&2
    fi
  elif ! wire_hook PreToolUse agent-confine.sh check; then
    echo "The agent-confine hook is installed but not wired: Agent-tool subagents are not confined. Run 'sh install.sh --agent-confine' to wire it."
  fi
fi
