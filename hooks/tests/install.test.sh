#!/usr/bin/env bash
# Tests for ../../install.sh: wiring the budget hook into settings.json. HOME is a temp dir throughout.
set -uo pipefail

dir=$(cd "$(dirname "$0")" && pwd)
install="$(cd "$dir/../.." && pwd)/install.sh"
work=$(mktemp -d) || exit 1
[ -n "$work" ] && [ -d "$work" ] || exit 1
trap 'rm -rf "$work"' EXIT
export HOME="$work/home"
failures=0; total=0
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }
settings="$HOME/.claude/settings.json"
reset() { case "$HOME" in "$work"/?*) ;; *) echo "refusing to reset HOME=$HOME" >&2; exit 1 ;; esac; rm -rf "$HOME"; mkdir -p "$HOME/.claude"; }
run_install() { out=$(sh "$install" "$@" 2>&1); rc=$?; }
count() { jq '[.hooks.PostToolUse[]?.hooks[]? | select(.command | endswith("orc-opus-budget.sh"))] | length' "$settings"; }
count_pre() { jq '[.hooks.PreToolUse[]?.hooks[]? | select(.command | endswith("agent-confine.sh"))] | length' "$settings"; }
both='{"hooks":{"PostToolUse":[{"hooks":[{"type":"command","command":"~/.claude/hooks/orc-opus-budget.sh"}]}],"PreToolUse":[{"hooks":[{"type":"command","command":"~/.claude/hooks/agent-confine.sh"}]}]}}'

# No flag, no settings file: only the budget hook is wired, agent-confine is installed as a file and a line says how to wire it.
reset; total=$((total + 1)); run_install
[ "$rc" = 0 ] || fail "no flag: exit $rc: $out"
[ -x "$HOME/.claude/hooks/agent-confine.sh" ] || fail "no flag: agent-confine hook file not installed or not executable"
[ "$(count)" = 1 ] || fail "no flag: want 1 budget entry, got $(count)"
[ "$(count_pre)" = 0 ] || fail "no flag: agent-confine must not be wired, got $(count_pre)"
case "$out" in *"install.sh --agent-confine"*) ;; *) fail "no flag: no line on how to wire agent-confine: $out" ;; esac

# Already wired, run without the flag: stays wired, exactly 1 entry, no hint line.
reset; total=$((total + 1)); echo "$both" > "$settings"
run_install; run_install
[ "$rc" = 0 ] || fail "wired, no flag: exit $rc: $out"
[ "$(count_pre)" = 1 ] || fail "wired, no flag: want 1 agent-confine entry, got $(count_pre)"
case "$out" in *"not wired"*) fail "wired, no flag: says not wired: $out" ;; esac

# Unknown argument: usage on stderr, exit 2, nothing changed (no hook files, settings untouched).
reset; total=$((total + 1)); echo '{"model":"opus"}' > "$settings"
err=$(sh "$install" --bogus 2>&1 >/dev/null); rc=$?
[ "$rc" = 2 ] || fail "unknown argument: exit $rc"
case "$err" in *usage*) ;; *) fail "unknown argument: no usage on stderr: $err" ;; esac
[ "$(cat "$settings")" = '{"model":"opus"}' ] || fail "unknown argument: settings.json changed"
[ ! -e "$HOME/.claude/hooks" ] && [ ! -e "$HOME/.claude/skills" ] || fail "unknown argument: files were installed"

# With --agent-confine and no settings file: created with both hooks, the hook files are installed and executable.
reset; total=$((total + 1)); run_install --agent-confine
[ "$rc" = 0 ] || fail "fresh install: exit $rc: $out"
[ -x "$HOME/.claude/hooks/orc-opus-budget.sh" ] || fail "budget hook not installed or not executable"
[ -x "$HOME/.claude/hooks/agent-confine.sh" ] || fail "agent-confine hook not installed or not executable"
[ "$(count)" = 1 ] || fail "fresh install: want 1 budget entry, got $(count)"
[ "$(count_pre)" = 1 ] || fail "fresh install: want 1 agent-confine entry, got $(count_pre)"
# The agent-confine entry is registered without a matcher, so it sees every tool.
jq -e '.hooks.PreToolUse | length == 1 and (.[0] | has("matcher") | not) and .[0].hooks[0].type == "command" and .[0].hooks[0].command == "~/.claude/hooks/agent-confine.sh"' "$settings" >/dev/null || fail "fresh install: agent-confine entry has a matcher or the wrong command"

# Rerun: no duplicate.
total=$((total + 1)); run_install --agent-confine; run_install --agent-confine
[ "$(count)" = 1 ] || fail "rerun: want 1 budget entry, got $(count)"
[ "$(count_pre)" = 1 ] || fail "rerun: want 1 agent-confine entry, got $(count_pre)"

# Existing settings survive: other keys, other hooks, other PostToolUse entries, file mode.
reset; total=$((total + 1))
cat > "$settings" <<'JSON'
{"model":"opus","permissions":{"allow":["Bash(ls)"]},
 "hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"~/.claude/hooks/orc-opus-reminder.sh","timeout":10}]}],
          "PostToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"/usr/local/bin/audit","timeout":5}]}],
          "PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"/usr/local/bin/guard","timeout":5}]}]}}
JSON
chmod 600 "$settings"
run_install --agent-confine; run_install --agent-confine
[ "$rc" = 0 ] || fail "existing settings: exit $rc: $out"
[ "$(count)" = 1 ] || fail "existing settings: want 1 budget entry, got $(count)"
[ "$(count_pre)" = 1 ] || fail "existing settings: want 1 agent-confine entry, got $(count_pre)"
jq -e '.hooks.PreToolUse[0].matcher == "Bash" and (.hooks.PreToolUse[0].hooks[0].command == "/usr/local/bin/guard")' "$settings" >/dev/null || fail "other PreToolUse entry lost or reordered"
jq -e '.model == "opus" and .permissions.allow == ["Bash(ls)"]' "$settings" >/dev/null || fail "other keys lost"
jq -e '.hooks.SessionStart[0].hooks[0].command | endswith("orc-opus-reminder.sh")' "$settings" >/dev/null || fail "SessionStart hook lost"
jq -e '.hooks.PostToolUse[0].matcher == "Bash" and (.hooks.PostToolUse[0].hooks[0].command == "/usr/local/bin/audit")' "$settings" >/dev/null || fail "other PostToolUse entry lost or reordered"
[ "$(stat -c %a "$settings")" = 600 ] || fail "settings.json mode changed to $(stat -c %a "$settings")"

# A hand-written entry (any path ending in orc-opus-budget.sh) counts as installed.
reset; total=$((total + 1))
echo '{"hooks":{"PostToolUse":[{"hooks":[{"type":"command","command":"/opt/x/orc-opus-budget.sh"}]}],"PreToolUse":[{"matcher":"*","hooks":[{"type":"command","command":"/opt/x/agent-confine.sh"}]}]}}' > "$settings"
run_install
[ "$(count)" = 1 ] || fail "manual entry: want 1 budget entry, got $(count)"
[ "$(count_pre)" = 1 ] || fail "manual entry: want 1 agent-confine entry, got $(count_pre)"

# Wiring never fails the install (`venture update` rolls back on a nonzero install.sh):
# malformed JSON, unexpected shape, several documents, a non-object: warning on stderr, exit 0, file untouched.
for bad in '{"hooks": ' 'not json' '[1,2]' '"x"' 'null' '{"hooks":"x"}' '{"hooks":{"PostToolUse":{}}}' '{"hooks":{"PostToolUse":"x"}}' '{"hooks":{"PostToolUse":[5]}}' '{"hooks":{"PostToolUse":[null,"x"]}}' '{"a":1}{"b":2}' '{}
{}'; do
  reset; total=$((total + 1)); printf '%s' "$bad" > "$settings"
  err=$(sh "$install" --agent-confine 2>&1 >/dev/null); rc=$?
  [ "$rc" = 0 ] || fail "malformed '$bad': install exited $rc"
  # A file that is not one object stays byte for byte. An object whose PostToolUse is the odd part still gets
  # the agent-confine entry (a security control, and PreToolUse is fine); nothing else in it changes.
  if [ "$(cat "$settings")" != "$bad" ]; then
    printf '%s' "$bad" | jq -e --slurpfile now "$settings" 'length >= 0 and ($now[0] | del(.hooks.PreToolUse)) == .' >/dev/null 2>&1 \
      && [ "$(count_pre)" = 1 ] || fail "malformed '$bad': settings.json was modified beyond adding agent-confine"
  fi
  case "$err" in *settings.json*) ;; *) fail "malformed '$bad': no warning on stderr naming settings.json: '$err'" ;; esac
  [ -x "$HOME/.claude/hooks/orc-opus-budget.sh" ] || fail "malformed '$bad': hook file not installed"
  [ -x "$HOME/.claude/hooks/agent-confine.sh" ] || fail "malformed '$bad': agent-confine hook file not installed"
  ls "$HOME/.claude" | grep -q 'settings.json\.' && fail "malformed '$bad': temp file left behind"
done

# An empty or whitespace-only settings.json is a missing one: wired.
for blank in '' '   ' $'\n\n' $'\t \n'; do
  reset; total=$((total + 1)); printf '%s' "$blank" > "$settings"
  run_install
  [ "$rc" = 0 ] || fail "blank settings: exit $rc: $out"
  [ "$(count 2>/dev/null)" = 1 ] || fail "blank settings ('$blank'): hook not wired"
done

# A wired entry after a bad element: not duplicated, file untouched, install exits 0.
reset; total=$((total + 1))
mixed='{"hooks":{"PostToolUse":[5,{"hooks":[{"type":"command","command":"~/.claude/hooks/orc-opus-budget.sh"}]}],"PreToolUse":[null,{"hooks":[{"type":"command","command":"~/.claude/hooks/agent-confine.sh"}]}]}}'
printf '%s' "$mixed" > "$settings"
run_install; run_install
[ "$rc" = 0 ] || fail "wired after a bad element: exit $rc"
[ "$(cat "$settings")" = "$mixed" ] || fail "wired after a bad element: settings.json was modified"
[ "$(jq '[.hooks.PostToolUse[]? | objects | .hooks[]? | select(.command | endswith("orc-opus-budget.sh"))] | length' "$settings")" = 1 ] || fail "wired after a bad element: duplicated"

# Only the budget hook wired (an install from before agent-confine existed): agent-confine is added, the budget entry is not duplicated.
reset; total=$((total + 1))
printf '%s' '{"hooks":{"PostToolUse":[{"hooks":[{"type":"command","command":"~/.claude/hooks/orc-opus-budget.sh"}]}]}}' > "$settings"
run_install --agent-confine
[ "$rc" = 0 ] || fail "budget wired, confine missing: exit $rc"
[ "$(count)" = 1 ] && [ "$(count_pre)" = 1 ] || fail "budget wired, confine missing: counts $(count)/$(count_pre)"

# Already wired: no write at all (inode and mtime unchanged), whatever the formatting.
reset; total=$((total + 1))
echo "$both" > "$settings"
touch -d '2020-01-01 00:00:00' "$settings"; before=$(stat -c '%i %Y' "$settings")
run_install; run_install
[ "$(stat -c '%i %Y' "$settings")" = "$before" ] || fail "already wired: settings.json was written"

# A symlinked settings.json (dotfile manager) stays a symlink; the target is updated; its mode is kept.
reset; total=$((total + 1))
mkdir -p "$work/dotfiles"; echo '{"model":"opus"}' > "$work/dotfiles/settings.json"; chmod 640 "$work/dotfiles/settings.json"
ln -s "$work/dotfiles/settings.json" "$settings"
run_install --agent-confine
[ -L "$settings" ] || fail "symlink replaced by a regular file"
[ "$(readlink "$settings")" = "$work/dotfiles/settings.json" ] || fail "symlink target changed"
jq -e '.model == "opus"' "$work/dotfiles/settings.json" >/dev/null || fail "symlink target lost its keys"
[ "$(count)" = 1 ] || fail "symlink: hook not wired in the target"
[ "$(count_pre)" = 1 ] || fail "symlink: agent-confine not wired in the target"
[ "$(stat -c %a "$work/dotfiles/settings.json")" = 640 ] || fail "symlink target mode changed"
[ -z "$(ls "$work/dotfiles" | grep -v '^settings.json$')" ] || fail "temp file left in the target directory"

# Unwritable target: warning, exit 0. A dangling symlink into a missing directory; a read-only directory when not root.
reset; total=$((total + 1)); ln -s "$work/missing-dir/settings.json" "$settings"
err=$(sh "$install" 2>&1 >/dev/null); rc=$?
{ [ "$rc" = 0 ] && case "$err" in *settings.json*) true ;; *) false ;; esac; } || fail "dangling symlink: rc=$rc err='$err'"
if [ "$(id -u)" != 0 ]; then
  reset; total=$((total + 1)); echo '{}' > "$settings"; chmod 555 "$HOME/.claude"
  err=$(sh "$install" 2>&1 >/dev/null); rc=$?; chmod 755 "$HOME/.claude"
  [ "$rc" = 0 ] || fail "read-only directory: rc=$rc err='$err'"
fi
# settings.json is a directory.
reset; total=$((total + 1)); mkdir "$settings"
err=$(sh "$install" 2>&1 >/dev/null); rc=$?
{ [ "$rc" = 0 ] && case "$err" in *settings.json*) true ;; *) false ;; esac; } || fail "settings.json is a directory: rc=$rc err='$err'"

# Without jq: install still succeeds, settings.json untouched, the message says what to do.
reset; total=$((total + 1)); echo '{"model":"opus"}' > "$settings"
nojq="$work/nojq"; mkdir -p "$nojq"
for tool in sh cat cp rm mkdir chmod grep basename dirname mv mktemp tr readlink; do p=$(command -v "$tool") && ln -sf "$p" "$nojq/$tool"; done
out=$(PATH="$nojq" "$nojq/sh" "$install" 2>&1); rc=$?
[ "$rc" = 0 ] || fail "no jq: exit $rc: $out"
[ "$(cat "$settings")" = '{"model":"opus"}' ] || fail "no jq: settings.json was modified"
case "$out" in *jq*) ;; *) fail "no jq: no message about jq: $out" ;; esac
case "$out" in *agent-confine*) ;; *) fail "no jq: message does not name the agent-confine hook: $out" ;; esac

if [ "$failures" -eq 0 ]; then echo "OK: all $total checks passed"; else echo "$failures failure(s)"; fi
[ "$failures" -eq 0 ]
