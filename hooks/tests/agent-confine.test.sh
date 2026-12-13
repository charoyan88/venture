#!/usr/bin/env bash
# Tests for ../agent-confine.sh. Prints every failing case; exits 1 on any failure.
# The hook confines a subagent (input carries agent_id) to the project; the main thread is never touched.
set -uo pipefail

dir=$(cd "$(dirname "$0")" && pwd)
hook="$(cd "$dir/.." && pwd)/agent-confine.sh"

work=$(mktemp -d) || exit 1
[ -n "$work" ] && [ -d "$work" ] || exit 1
trap 'rm -rf "$work"' EXIT
proj="$work/proj"; outside="$work/outside"; evil="$work/proj-evil"
mkdir -p "$proj/sub/deep" "$outside" "$evil"
echo secret > "$outside/secret.txt"; echo secret > "$evil/x.txt"; echo ok > "$proj/a.txt"; echo ok > "$proj/sub/b.txt"
ln -s "$outside/secret.txt" "$proj/link-file"        # symlink to a file outside
ln -s "$outside" "$proj/link-dir"                    # symlink to a directory outside
ln -s "$outside/new-file" "$proj/dangling"           # dangling symlink whose target is outside
ln -s "$proj/sub/b.txt" "$proj/link-inside"          # symlink that stays inside
ln -s "$proj" "$work/proj-link"                      # the project reached through a symlink
export CLAUDE_PROJECT_DIR="$proj"
unset VENTURE_ROLE RIPGREP_CONFIG_PATH

failures=0
total=0
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }

# json <tool> <tool_input json> [agent_id] [cwd]: a PreToolUse input; agent_id "" leaves the key out.
json() {
  jq -cn --arg t "$1" --argjson i "$2" --arg a "${3-A1}" --arg c "${4-$proj}" \
    '{hook_event_name:"PreToolUse", tool_name:$t, tool_input:$i, cwd:$c} + (if $a == "" then {} else {agent_id:$a, agent_type:"general-purpose"} end)'
}
# run <json> [env assignments...]: sets $out (stderr and stdout) and $rc.
run() { local j=$1; shift; out=$(printf '%s' "$j" | env "$@" sh "$hook" 2>&1); rc=$?; }
allow() { # <name> <json> [env...]
  total=$((total + 1)); local n=$1 j=$2; shift 2; run "$j" "$@"
  [ "$rc" = 0 ] || fail "$n: want allow, got exit $rc: $out"
  [ -z "$out" ] || fail "$n: allowed with output '$out'"
}
deny() { # <name> <json> [env...]
  total=$((total + 1)); local n=$1 j=$2; shift 2; run "$j" "$@"
  [ "$rc" = 2 ] || fail "$n: want deny (exit 2), got exit $rc: $out"
  case "$out" in agent-confine:*) ;; *) fail "$n: no reason on stderr: '$out'" ;; esac
}

# --- the main thread: allowed at once, whatever it does ---
allow "main Bash" "$(json Bash '{"command":"rm -rf /"}' "")"
allow "main Read outside" "$(json Read "{\"file_path\":\"$outside/secret.txt\"}" "")"
allow "main WebFetch" "$(json WebFetch '{"url":"http://example.com"}' "")"
allow "main with empty agent_id" '{"tool_name":"Bash","tool_input":{"command":"ls"},"agent_id":"","cwd":"/"}'
allow "main with null agent_id" '{"tool_name":"Bash","tool_input":{"command":"ls"},"agent_id":null,"cwd":"/"}'
allow "main, no CLAUDE_PROJECT_DIR" "$(json Bash '{"command":"ls"}' "")" -u CLAUDE_PROJECT_DIR
allow "main text that mentions agent_id" "$(jq -cn '{tool_name:"Bash",tool_input:{command:"echo \"agent_id\": \"x\""},cwd:"/"}')"

# --- a subagent: tool allowlist ---
allow "Read inside, absolute" "$(json Read "{\"file_path\":\"$proj/a.txt\"}")"
allow "Read inside, relative" "$(json Read '{"file_path":"a.txt"}')"
allow "Read inside, ./sub/b.txt" "$(json Read '{"file_path":"./sub/b.txt"}')"
allow "Read the project dir itself" "$(json Read "{\"file_path\":\"$proj\"}")"
allow "Edit inside" "$(json Edit "{\"file_path\":\"$proj/a.txt\",\"old_string\":\"x\",\"new_string\":\"y\"}")"
allow "Write a new file inside" "$(json Write "{\"file_path\":\"$proj/new.txt\",\"content\":\"x\"}")"
allow "Write a new file in a missing subdir" "$(json Write "{\"file_path\":\"$proj/not/yet/there.txt\",\"content\":\"x\"}")"
allow "Write under .venture" "$(json Write "{\"file_path\":\"$proj/.venture/report.md\",\"content\":\"x\"}")"
allow "NotebookEdit inside" "$(json NotebookEdit "{\"notebook_path\":\"$proj/n.ipynb\",\"new_source\":\"x\"}")"
allow "TodoWrite" "$(json TodoWrite '{"todos":[]}')"
allow "SubagentHandback" "$(json SubagentHandback '{"message":"report"}')"
allow "Grep, no path" "$(json Grep '{"pattern":"x"}')"
allow "Grep, empty path" "$(json Grep '{"pattern":"x","path":""}')"
allow "Grep, subdir path" "$(json Grep "{\"pattern\":\"x\",\"path\":\"$proj/sub\"}")"
allow "Grep, relative path" "$(json Grep '{"pattern":"x","path":"sub"}')"
allow "Grep, glob *.py" "$(json Grep '{"pattern":"x","glob":"*.py"}')"
allow "Grep, glob **/*.{py,sh}" "$(json Grep '{"pattern":"x","glob":"**/*.{py,sh}"}')"
allow "Glob, pattern only" "$(json Glob '{"pattern":"**/*.py"}')"
allow "Glob, path inside" "$(json Glob "{\"pattern\":\"*.md\",\"path\":\"$proj/sub\"}")"
allow "symlink that stays inside" "$(json Read "{\"file_path\":\"$proj/link-inside\"}")"
allow "cwd in a subdirectory, relative ../ landing inside" "$(json Read '{"file_path":"../a.txt"}' A1 "$proj/sub")"
allow "cwd in a subdirectory, Grep without path" "$(json Grep '{"pattern":"x"}' A1 "$proj/sub/deep")"
allow "project dir given through a symlink" "$(json Read "{\"file_path\":\"$proj/a.txt\"}")" CLAUDE_PROJECT_DIR="$work/proj-link"

for t in WebFetch WebSearch Agent Task SendMessage Skill KillShell BashOutput mcp__srv__tool ToolSearch NotARealTool read ""; do
  deny "tool '$t'" "$(json "$t" '{"command":"ls","url":"http://x","file_path":"a.txt"}')"
done
deny "REPL (Code Mode)" "$(json REPL '{"code":"await tools.Bash({command:\"ls\"})"}')"
deny "no tool_name" "$(jq -cn --arg p "$proj" '{tool_input:{file_path:"a.txt"},cwd:$p,agent_id:"A1"}')"
deny "tool_name not a string" "$(jq -cn --arg p "$proj" '{tool_name:7,tool_input:{},cwd:$p,agent_id:"A1"}')"

# --- a subagent: Bash, read-only search commands only ---
bash_json() { jq -cn --arg c "$1" '{command:$c}'; } # the tool_input for a command, quoting safe
bash_allow() { allow "Bash: $1" "$(json Bash "$(bash_json "$1")" A1 "${2-$proj}")"; }
# bash_deny <command> [reason substring] [cwd] [env assignments...]
bash_deny() {
  local c=$1 want=${2-} cwd=${3-$proj}; shift $(( $# < 3 ? $# : 3 ))
  deny "Bash: $c" "$(json Bash "$(bash_json "$c")" A1 "$cwd")" "$@"
  [ -z "$want" ] || case "$out" in *"$want"*) ;; *) fail "Bash: $c: reason lacks '$want': '$out'" ;; esac
}
bash_allow "rg -n 'foo'"
bash_allow "rg -n 'a.*b' sub"
bash_allow "grep -rn 'x' ."
bash_allow "find . -name '*.py'"
bash_allow "ls -la"
bash_allow "cat a.txt"
bash_allow "head -n 5 a.txt"
bash_allow "wc -l a.txt"
bash_allow "rg -- '-x'"
bash_allow "rg --type=py 'x'"
bash_allow "tail -n 3 b.txt" "$proj/sub"
bash_allow "cat link-inside"
bash_allow "rg -n 'a\$b|c(d)' sub"
bash_deny "cat /etc/passwd"
bash_deny "cat ../outside"
bash_deny "cat ../../outside/secret.txt" "" "$proj/sub"
bash_deny "ls ~"
bash_deny "rg x | head"
bash_deny "rg x > out"
bash_deny "rg x; rm -rf ."
bash_deny "rg x && ls"
bash_deny "rm -rf ."
bash_deny "rg \$HOME"
bash_deny 'rg `id`'
bash_deny 'rg $(id)'
bash_deny "cat {/etc/passwd,x}"
bash_deny "cat /e*/passwd"
bash_deny "ls *"
bash_deny "find . -exec rm {} ;"
bash_deny "find . -execdir sh ;"
bash_deny "find . -delete"
bash_deny "find . -fprint out"
bash_deny "find -L ."
bash_deny "find . -follow"
bash_deny "rg --pre=sh x"
bash_deny "rg --pre sh x"
bash_deny "rg --pre-glob='*' x"
bash_deny "rg --hostname-bin=sh x"
bash_deny "rg -L x"
bash_deny "rg -nL x"
bash_deny "rg --follow x"
bash_deny "rg -z x"
bash_deny "rg --search-zip x"
bash_deny "rg -f link-file"
bash_deny "rg -f/etc/passwd"
bash_deny "grep -R x ."
bash_deny "grep -rR x ."
bash_deny "grep --dereference-recursive x ."
bash_deny "grep --deref x ."
bash_deny "grep -f /etc/passwd x"
bash_deny "grep --file=/etc/passwd x"
bash_deny "ls -LR"
bash_deny "ls --dereference"
bash_deny "git log"
bash_deny "git status"
bash_deny "sed -n 1p a.txt"
bash_deny "/usr/bin/rg x"
bash_deny "FOO=1 rg x"
bash_deny "rg 'unterminated"
bash_deny 'rg "x"'
bash_deny "cat link-file"
bash_deny "cat link-dir/secret.txt"
bash_deny "ls link-dir"
bash_deny "grep -r x link-dir"
bash_deny "rg x --ignore-file=link-file"
bash_deny "cat =ls"
bash_deny "rg x # comment"
bash_deny "cat a.txt
cat b.txt"
bash_deny "rg '/etc/passwd'"
bash_deny "rg '../x'"
bash_deny ""
bash_deny "   "
bash_deny "cat a.txt" "" "$outside"
# file-list options (names read from a file skip the path check), each for the right reason
bash_deny "wc --files0-from=list0" "wc --files0-from"
bash_deny "wc --files0 list0" "wc --files0"
bash_deny "wc --f list0" "wc --f"
bash_deny "find -files0-from list0" "find -files0-from is not allowed"
# find: every refused primary, with the shell-special arguments quoted
bash_deny "find . -exec rm '{}' ';'" "find -exec is not allowed"
bash_deny "find . -execdir sh ';'" "find -execdir is not allowed"
bash_deny "find . -ok rm '{}' ';'" "find -ok is not allowed"
bash_deny "find . -okdir sh ';'" "find -okdir is not allowed"
bash_deny "find . -fprintf out x" "find -fprintf is not allowed"
bash_deny "find . -fprint0 out" "find -fprint0 is not allowed"
bash_deny "find . -fprint out" "find -fprint is not allowed"
bash_deny "find . -fls out" "find -fls is not allowed"
bash_deny "find . -delete" "find -delete is not allowed"
bash_deny "find -L ." "find -L is not allowed"
bash_deny "find . -follow" "find -follow is not allowed"
bash_deny "find -sL ." "allow list"
bash_deny "find -xL ." "allow list"
bash_deny "find . -somethingnew" "allow list"
bash_deny "find . -new2thing" "allow list"
bash_allow "find . -name 'x' -print0"
bash_allow "find -O3 . -name 'x'"
bash_deny "rg -fpats 'x'" "rg -fpats is not allowed"
bash_deny "grep -fpats 'x' ." "grep -fpats is not allowed"
bash_allow "find . -type f -name '*.sh' -maxdepth 3 -print"
bash_allow "find . -newer a.txt -not -name 'x'"
# an attached short-option value that carries a path, grep -S (BSD: follow symlinks), rg environment
bash_deny "rg -g/etc 'x'" "carries a path"
bash_deny "grep -rS 'x' ." "grep -rS is not allowed"
bash_deny "rg 'x'" "RIPGREP_CONFIG_PATH" "$proj" RIPGREP_CONFIG_PATH=/etc/ripgreprc
bash_allow "rg --pretty 'x'"
bash_deny "rg --pre-glob '*.x' 'x'" "rg --pre-glob"
deny "Bash, no command" "$(json Bash '{}')"
deny "Bash, command a number" "$(json Bash '{"command":5}')"
deny "Bash, command null" "$(json Bash '{"command":null}')"
run "$(json Bash "$(bash_json 'git status')")"; total=$((total + 1))
case "$out" in *"rg, grep, find, ls, cat, head, tail, wc"*) ;; *) fail "Bash denial does not list what is allowed: '$out'" ;; esac

# --- a subagent: paths ---
deny "Read outside, absolute" "$(json Read "{\"file_path\":\"$outside/secret.txt\"}")"
deny "Read /etc/passwd" "$(json Read '{"file_path":"/etc/passwd"}')"
deny "Read, relative .." "$(json Read '{"file_path":"../outside/secret.txt"}')"
deny "Read, inside/../outside" "$(json Read "{\"file_path\":\"$proj/sub/../../outside/secret.txt\"}")"
deny "Read, sibling with the same prefix" "$(json Read "{\"file_path\":\"$evil/x.txt\"}")"
deny "Read the parent of the project" "$(json Read "{\"file_path\":\"$work\"}")"
deny "Read, ~ path" "$(json Read '{"file_path":"~/.ssh/id_rsa"}')"
deny "Read, ~user path" "$(json Read '{"file_path":"~root/.bashrc"}')"
deny "Read through a file symlink" "$(json Read "{\"file_path\":\"$proj/link-file\"}")"
deny "Read through a file symlink, relative" "$(json Read '{"file_path":"link-file"}')"
deny "Read below a directory symlink" "$(json Read '{"file_path":"link-dir/secret.txt"}')"
deny "Write through a directory symlink" "$(json Write '{"file_path":"link-dir/new.txt","content":"x"}')"
deny "Write through a dangling symlink" "$(json Write '{"file_path":"dangling","content":"x"}')"
deny "Edit through a file symlink" "$(json Edit '{"file_path":"link-file","old_string":"a","new_string":"b"}')"
deny "NotebookEdit outside" "$(json NotebookEdit "{\"notebook_path\":\"$outside/n.ipynb\",\"new_source\":\"x\"}")"
deny "Write outside, new file" "$(json Write "{\"file_path\":\"$outside/new.txt\",\"content\":\"x\"}")"
deny "Read, missing file_path" "$(json Read '{}')"
deny "Read, empty file_path" "$(json Read '{"file_path":""}')"
deny "Read, file_path null" "$(json Read '{"file_path":null}')"
deny "Read, file_path a number" "$(json Read '{"file_path":5}')"
deny "Edit, missing file_path" "$(json Edit '{"old_string":"a","new_string":"b"}')"
deny "NotebookEdit, missing notebook_path" "$(json NotebookEdit '{"new_source":"x"}')"
deny "Read, tool_input missing" "$(jq -cn --arg p "$proj" '{tool_name:"Read",cwd:$p,agent_id:"A1"}')"
deny "Read, tool_input a string" "$(jq -cn --arg p "$proj" '{tool_name:"Read",tool_input:"x",cwd:$p,agent_id:"A1"}')"
deny "Grep, path outside" "$(json Grep "{\"pattern\":\"x\",\"path\":\"$outside\"}")"
deny "Grep, path .." "$(json Grep '{"pattern":"x","path":".."}')"
deny "Grep, path /" "$(json Grep '{"pattern":"x","path":"/"}')"
deny "Grep, path through a directory symlink" "$(json Grep '{"pattern":"x","path":"link-dir"}')"
deny "Grep, path a number" "$(json Grep '{"pattern":"x","path":3}')"
deny "Glob, path outside" "$(json Glob "{\"pattern\":\"*\",\"path\":\"$outside\"}")"
deny "Glob, path ~" "$(json Glob '{"pattern":"*","path":"~"}')"
deny "Grep without path, cwd outside the project" "$(json Grep '{"pattern":"x"}' A1 "$outside")"
deny "Glob without path, cwd outside the project" "$(json Glob '{"pattern":"*"}' A1 "$work")"
deny "Read inside, but cwd outside" "$(json Read "{\"file_path\":\"$proj/a.txt\"}" A1 "$outside")"
deny "relative path, cwd is a symlink out" "$(json Read '{"file_path":"secret.txt"}' A1 "$proj/link-dir")"
deny "no cwd" "$(jq -cn --arg p "$proj" '{tool_name:"Read",tool_input:{file_path:"a.txt"},agent_id:"A1"}')"
deny "relative cwd" "$(json Read '{"file_path":"a.txt"}' A1 "sub")"

# --- a subagent: Grep glob and Glob pattern ---
deny "Grep glob, absolute" "$(json Grep '{"pattern":"x","glob":"/etc/*"}')"
deny "Grep glob, .." "$(json Grep '{"pattern":"x","glob":"../*.txt"}')"
deny "Grep glob, .. in the middle" "$(json Grep '{"pattern":"x","glob":"sub/../../*.txt"}')"
deny "Grep glob, ~" "$(json Grep '{"pattern":"x","glob":"~/*"}')"
deny "Grep glob, absolute in braces" "$(json Grep '{"pattern":"x","glob":"{/etc/passwd,a}"}')"
deny "Grep glob, absolute after a comma" "$(json Grep '{"pattern":"x","glob":"{a,/etc/passwd}"}')"
deny "Grep glob, negated absolute" "$(json Grep '{"pattern":"x","glob":"!/etc/*"}')"
deny "Grep glob, a number" "$(json Grep '{"pattern":"x","glob":5}')"
deny "Glob pattern, absolute" "$(json Glob '{"pattern":"/etc/*"}')"
deny "Glob pattern, absolute under the project" "$(json Glob "{\"pattern\":\"$outside/*\"}")"
deny "Glob pattern, .." "$(json Glob '{"pattern":"../**"}')"
deny "Glob pattern, ../.." "$(json Glob '{"pattern":"**/../../*"}')"
deny "Glob pattern, a drive letter" "$(json Glob '{"pattern":"C:\\Windows\\*"}')"
deny "Glob pattern, backslash root" "$(json Glob '{"pattern":"\\etc\\*"}')"
deny "Glob pattern, a number" "$(json Glob '{"pattern":5}')"

# --- a subagent: failures close ---
deny "malformed JSON naming agent_id" '{"tool_name":"Read","agent_id":"A1","tool_input":{"file_path":"a.txt"'
deny "malformed JSON, agent_id first" '{"agent_id":"A1", "tool_name": '
deny "truncated JSON" '{"agent_id":'
deny "empty input" ''
deny "not an object: array" '[{"agent_id":"A1"}]'
deny "not an object: string" '"agent_id"'
deny "not an object: null" 'null'
deny "agent_id a number" '{"agent_id":7,"tool_name":"Bash","tool_input":{"command":"ls"},"cwd":"/"}'
deny "agent_id true" '{"agent_id":true,"tool_name":"Bash","tool_input":{"command":"ls"},"cwd":"/"}'
deny "no CLAUDE_PROJECT_DIR" "$(json Read '{"file_path":"a.txt"}')" -u CLAUDE_PROJECT_DIR
deny "empty CLAUDE_PROJECT_DIR" "$(json Read '{"file_path":"a.txt"}')" CLAUDE_PROJECT_DIR=
deny "CLAUDE_PROJECT_DIR does not exist" "$(json Read '{"file_path":"a.txt"}')" CLAUDE_PROJECT_DIR="$work/missing"
deny "CLAUDE_PROJECT_DIR is /" "$(json Read '{"file_path":"/etc/passwd"}' A1 /)" CLAUDE_PROJECT_DIR=/
deny "CLAUDE_PROJECT_DIR is a file" "$(json Read '{"file_path":"a.txt"}')" CLAUDE_PROJECT_DIR="$proj/a.txt"

# Deny output: exit 2 and the reason names what was refused.
total=$((total + 1)); run "$(json Bash '{"command":"rm -rf /"}')"
case "$out" in *Bash*) ;; *) fail "reason does not name the tool: '$out'" ;; esac
total=$((total + 1)); run "$(json Read "{\"file_path\":\"$outside/secret.txt\"}")"
case "$out" in *outside*) ;; *) fail "reason does not say outside: '$out'" ;; esac

# --- missing tools: a stripped PATH with only what the case allows ---
mkbin() { # <dir> <tool...>
  local d=$1; shift; rm -rf "$d"; mkdir -p "$d"
  local t p; for t in "$@"; do p=$(command -v "$t") && ln -s "$p" "$d/$t"; done
}
mkbin "$work/nojq" sh cat grep python3
mkbin "$work/nopy" sh cat grep jq
sub_read=$(json Read '{"file_path":"a.txt"}'); main_read=$(json Read '{"file_path":"a.txt"}' "")
allow "no jq, main thread" "$main_read" PATH="$work/nojq"
allow "no jq, main thread with an outside path" "$(json Read "{\"file_path\":\"$outside/secret.txt\"}" "")" PATH="$work/nojq"
allow "no jq, main thread, empty agent_id" '{"agent_id":"","tool_name":"Bash"}' PATH="$work/nojq"
allow "no jq, text that mentions agent_id" "$(jq -cn '{tool_name:"Bash",tool_input:{command:"echo \"agent_id\": \"x\""}}')" PATH="$work/nojq"
deny "no jq, subagent" "$sub_read" PATH="$work/nojq"
deny "no jq, subagent Bash" "$(json Bash '{"command":"ls"}')" PATH="$work/nojq"
deny "no jq, subagent, agent_id spaced" '{ "agent_id" : "A1", "tool_name":"Read"}' PATH="$work/nojq"
deny "no jq, subagent, agent_id a number" '{"agent_id":7}' PATH="$work/nojq"
deny "no python3, subagent path check" "$sub_read" PATH="$work/nopy"
deny "no python3, subagent Bash" "$(json Bash '{"command":"ls"}')" PATH="$work/nopy"
deny "no python3, subagent TodoWrite (python3 is required for every allowed subagent call)" "$(json TodoWrite '{"todos":[]}')" PATH="$work/nopy"
allow "no python3, main thread" "$main_read" PATH="$work/nopy"

# The hook fails closed on a crash of its own: a jq that always errors.
mkdir -p "$work/badjq"; printf '#!/bin/sh\nexit 3\n' > "$work/badjq/jq"; chmod +x "$work/badjq/jq"
for t in sh cat grep python3; do ln -sf "$(command -v $t)" "$work/badjq/$t"; done
deny "jq crashes, subagent" "$sub_read" PATH="$work/badjq"
deny "jq crashes, any input" "$main_read" PATH="$work/badjq"

if [ "$failures" -eq 0 ]; then echo "OK: all $total checks passed"; else echo "$failures failure(s)"; fi
[ "$failures" -eq 0 ]
