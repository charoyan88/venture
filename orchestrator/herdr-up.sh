#!/usr/bin/env bash
# Brings up one Venture lead: herdr server, the instance's workspace and pane running lead-pane.sh.
# Usage: herdr-up.sh [instance]   (default: $VENTURE_INSTANCE, else `venture`: workspace `venture`, pane `lead`;
# instance <n>: workspace `venture_<n>`, pane `lead_<n>`). Names and paths come from `venture paths`.
# Idempotent: each step checks first, and a running wrapper (it holds lead.lock) means nothing to do. A session that
# outlived its wrapper is not seen here (lead.lock is free): the new wrapper finds it by lead-session.lock and waits.
# Runs at boot and every 5 minutes from venture-lead.timer (venture-lead@<n>.timer), so it also restarts a fallen
# herdr or lead.
# With <state dir>/STOP it brings up herdr but leaves the lead down.
set -uo pipefail

here=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
instance=${1:-${VENTURE_INSTANCE:-venture}}
wait_sec="${VENTURE_HERDR_WAIT:-30}"

paths=$(VENTURE_INSTANCE="$instance" "$here/orchestrator/bin/venture" paths) \
  || { echo "herdr-up: venture paths failed for instance '$instance'" >&2; exit 1; }
instance=$(printf '%s' "$paths" | jq -r '.instance // empty')
state=$(printf '%s' "$paths" | jq -r '.state // empty')
config=$(printf '%s' "$paths" | jq -r '.config // empty')
shared=$(printf '%s' "$paths" | jq -r '.shared // empty')
workspace_label=$(printf '%s' "$paths" | jq -r '.workspace // empty')
lead_label=$(printf '%s' "$paths" | jq -r '.lead_label // empty')
if [ -z "$instance" ] || [ -z "$state" ] || [ -z "$config" ] || [ -z "$shared" ] \
   || [ -z "$workspace_label" ] || [ -z "$lead_label" ]; then
  echo "herdr-up: venture paths gave an empty value for instance '${1:-${VENTURE_INSTANCE:-venture}}'" >&2
  exit 1
fi
mkdir -p "$state" "$shared"

# Timer and a manual run must not race into two workspaces.
exec 9>"$state/herdr-up.lock"
flock -n -E 75 9; rc=$?
if [ "$rc" -eq 75 ]; then
  echo "herdr-up: another run is in progress"
  exit 0
elif [ "$rc" -ne 0 ]; then
  echo "herdr-up: flock failed (exit $rc; is flock installed?) on $state/herdr-up.lock" >&2
  exit 1
fi

server_up() { herdr workspace list >/dev/null 2>&1; }
# herdr's own stderr (the reason of a failure) goes to the log line by line with the script's prefix: `2> >(herdr_stderr)`.
# jq's stderr is not passed on (`2>/dev/null`); a failing jq is logged by its caller.
herdr_stderr() { sed 's/^/herdr-up: herdr: /' >&2; }

if ! server_up; then
  # One herdr server per machine: the instances' runs take turns at starting it, and the later one finds it up.
  exec 8>"$shared/herdr-server.lock"
  flock -w 60 8 || { echo "herdr-up: could not get $shared/herdr-server.lock in 60s" >&2; exit 1; }
  if ! server_up; then
    echo "herdr-up: starting herdr server"
    unset CLAUDE_CODE_SUBPROCESS_ENV_SCRUB  # the variable silently drops Claude Code's sandbox
    # Detached, so the server outlives this script; 8>&- and 9>&- keep the two locks from being held by it, and
    # the server gets no instance's state: it serves every instance and its panes inherit nothing of this one.
    env -u VENTURE_INSTANCE -u VENTURE_STATE_DIR -u VENTURE_CONFIG -u VENTURE_SHARED_DIR \
      setsid nohup herdr server >>"$state/herdr-server.out" 2>&1 </dev/null 8>&- 9>&- &
    for _ in $(seq 1 "$wait_sec"); do
      server_up && break
      sleep 1
    done
    server_up || { echo "herdr-up: server did not answer in ${wait_sec}s, see $state/herdr-server.out" >&2; exit 1; }
  fi
  exec 8>&-
fi

# A failing list is not "no workspace": creating one then would give a second workspace with the same label.
workspaces=$(herdr workspace list 2> >(herdr_stderr)) \
  || { echo "herdr-up: herdr workspace list failed" >&2; exit 1; }
workspace=$(printf '%s' "$workspaces" | jq -r --arg label "$workspace_label" \
  '[.result.workspaces[] | select(.label == $label)][0].workspace_id // empty' 2>/dev/null) \
  || { echo "herdr-up: herdr workspace list gave output that is not the expected JSON" >&2; exit 1; }
if [ -z "$workspace" ]; then
  echo "herdr-up: creating workspace $workspace_label"
  created=$(herdr workspace create --cwd "$here" --label "$workspace_label" --no-focus 2> >(herdr_stderr)) \
    || { echo "herdr-up: herdr workspace create failed" >&2; exit 1; }
  workspace=$(printf '%s' "$created" | jq -r '.result.workspace.workspace_id' 2>/dev/null)
fi

# Stale lead sessions: herdr resumes the old lead's agent (`claude --resume`) in a restored pane, and below a
# new tab is opened beside it, so every restart or replaced lead would leave one more idle `lead` tab behind.
# A tab is the lead's when its own label or the label of a pane in it is this instance's lead label: only this
# workspace counts (asked of herdr, and checked again on every tab and pane), and only that exact label, so another
# project's lead (`lead_other`), a worker's tab and a tab that Venture did not label are never touched. A tab whose
# session is working or blocked is left alone. Taken before any rename, so that it sees the labels as the last run
# left them. The status is read once, from the list. An idle session is closed even if the operator is typing a prompt
# in it (typing does not change `agent_status` from `idle`; an `idle` resumed session is the one this exists for), and a
# session that starts working in the seconds between the list and the close is closed anyway.
# Sets `stale` to lines "<tab> <status>", the status being the first working/blocked one seen on the tab or its
# panes, else `ok`. If jq fails, it logs that and leaves `stale` empty: nothing is closed.
stale_lead_tabs() {  # $1: the workspace's pane list (JSON)
  local tabs out
  tabs=$(herdr tab list --workspace "$workspace" 2>/dev/null | jq -ec '.result.tabs | arrays' 2>/dev/null) || tabs=
  [ -n "$tabs" ] || echo "herdr-up: tab list failed, sweeping by pane labels only"
  stale=()
  # The two lists go in as files, not as arguments: one argument of ~128 KB or more keeps jq from starting.
  out=$(jq -nr --arg ws "$workspace" --arg label "$lead_label" --slurpfile panes <(printf '%s' "$1") \
    --slurpfile tabs <(printf '%s' "${tabs:-[]}") '
    def busy: . == "working" or . == "blocked";
    ($panes[0].result.panes // []) as $p
    | ($tabs[0] // []) as $t
    | ([$t[] | select(.workspace_id == $ws and .label == $label) | .tab_id]
       + [$p[] | select(.workspace_id == $ws and .label == $label) | .tab_id])
    | map(select(. != null)) | unique[] | . as $id
    | (([$t[] | select(.tab_id == $id) | .agent_status] + [$p[] | select(.tab_id == $id) | .agent_status])
       | map(select(busy))[0]) // "ok"
    | "\($id) \(.)"' 2>/dev/null) \
    || { echo "herdr-up: stale lead tab sweep failed (jq), nothing closed"; return 0; }
  [ -z "$out" ] || mapfile -t stale <<<"$out"
}
close_stale_lead_tabs() {  # $1: the tab of the wrapper's pane, $2...: "<tab> <status>". An unknown $1 closes nothing.
  local keep=$1 item tab status
  shift
  [ -n "$keep" ] || return 0
  for item in "$@"; do
    tab=${item%% *} status=${item#* }
    [ "$tab" = "$keep" ] && continue
    if [ "$status" != ok ]; then
      echo "herdr-up: stale lead tab $tab is $status, left open"
      continue
    fi
    echo "herdr-up: closing stale lead tab $tab"
    herdr tab close "$tab" >/dev/null 2>&1
  done
}
drop_new_tab() {  # the run opened a tab and does not start the lead in it: closed when its id is known, else left open
  if [ -n "$new_tab" ]; then
    echo "herdr-up: closing the new tab $new_tab, the lead is not started" >&2
    herdr tab close "$new_tab" >/dev/null 2> >(herdr_stderr) \
      || echo "herdr-up: closing the new tab $new_tab failed" >&2
  else
    echo "herdr-up: the new tab's id is unknown, it is left open, the lead is not started" >&2
  fi
}

if [ -e "$state/STOP" ]; then
  echo "herdr-up: $state/STOP exists, lead stays down"
  exit 0
fi
# Exit 75 is "another wrapper holds it"; any other failure (no flock, a bad path) is not a running lead, and is not
# reported as one: as with herdr-up.lock above and in lead-pane.sh, the run fails loudly.
flock -n -E 75 "$state/lead.lock" true; lock_rc=$?
if [ "$lock_rc" -ne 0 ] && [ "$lock_rc" -ne 75 ]; then
  echo "herdr-up: flock failed (exit $lock_rc; is flock installed?) on $state/lead.lock" >&2
  exit 1
fi
if [ "$lock_rc" -eq 75 ]; then
  echo "herdr-up: lead is already running"
  # The wrapper wrote its own pane id (lead-pane.sh); trusted only while that pane still has the lead label.
  running=$(herdr pane list --workspace "$workspace" 2>/dev/null) || running=
  if [ -n "$running" ]; then
    recorded=$(cat "$state/lead-pane" 2>/dev/null)
    keep_tab=$(printf '%s' "$running" | jq -r --arg ws "$workspace" --arg label "$lead_label" --arg id "$recorded" \
      '[.result.panes[]? | select(.workspace_id == $ws and .pane_id == $id and .label == $label)][0].tab_id // empty' 2>/dev/null)
    if [ -z "$keep_tab" ]; then
      # Nothing is closed, and the log says why (the record is expected to equal herdr's `pane_id`; a line here
      # means it does not). The id is printed as a JSON string, so that it stays on one line.
      why=$(printf '%s' "$running" | jq -r --arg ws "$workspace" --arg label "$lead_label" --arg id "$recorded" --arg file "$state/lead-pane" '
        if $id == "" then "no pane id is recorded in \($file)"
        elif ([.result.panes[]? | select(.workspace_id == $ws and .pane_id == $id)] | length) == 0
          then "the id \($id | @json) recorded in \($file) is not a pane of workspace \($ws)"
        else "the pane \($id | @json) recorded in \($file) does not have the label \($label)" end' 2>/dev/null) \
        || why="the pane list could not be read"
      echo "herdr-up: the lead's own tab is not known ($why), stale lead tabs are not closed"
    fi
    stale_lead_tabs "$running"
    close_stale_lead_tabs "$keep_tab" ${stale[@]+"${stale[@]}"}
  fi
  exit 0
fi

# After a restart herdr restores the workspace without the wrapper, possibly without the pane label.
# The lead's pane is, in this workspace, a pane with the lead label and no agent (a free one: when an old tab stays
# open, two panes carry the label, and the one without an agent is the wrapper that a run just started, which must
# not be answered with one more tab; the start command is typed into it again, in the second or so before
# lead-pane.sh takes lead.lock), else any pane with the label, else the first pane: worker tabs always come after it.
# A start command typed twice stays in the pane's tty input and the shell runs it when the first wrapper exits; that is
# harmless today (STOP, a second lead-pane.sh refusing to register, restarts by exec).
panes=$(herdr pane list --workspace "$workspace" 2> >(herdr_stderr)) || { echo "herdr-up: herdr pane list failed" >&2; exit 1; }
pane=$(printf '%s' "$panes" | jq -c --arg ws "$workspace" --arg label "$lead_label" '
  [.result.panes[]? | select(.workspace_id == $ws)] as $p
  | [$p[] | select(.label == $label)] as $lead
  | ($lead | map(select((.agent // "") == ""))[0]) // $lead[0] // $p[0] // empty' 2>/dev/null)
pane_id=$(printf '%s' "$pane" | jq -r '.pane_id // empty' 2>/dev/null)
keep_tab=$(printf '%s' "$pane" | jq -r '.tab_id // empty' 2>/dev/null)
tab_opened=   # set once `tab create` succeeded: whether this run opened a tab does not depend on what its output holds
new_tab=      # that tab's id, empty when the output of `tab create` did not give one
stale_lead_tabs "$panes"
# herdr can resume an agent in a restored pane; typing there would be a prompt, not a command.
if [ -z "$pane_id" ] || [ -n "$(printf '%s' "$pane" | jq -r '.agent // empty' 2>/dev/null)" ]; then
  echo "herdr-up: no free pane, opening a new tab"
  created=$(herdr tab create --workspace "$workspace" --cwd "$here" --label "$lead_label" --no-focus 2> >(herdr_stderr)) \
    || { echo "herdr-up: herdr tab create failed" >&2; exit 1; }
  tab_opened=1
  pane_id=$(printf '%s' "$created" | jq -r '.result.root_pane.pane_id // empty' 2>/dev/null)
  keep_tab=$(printf '%s' "$created" | jq -r '.result.tab.tab_id // .result.root_pane.tab_id // empty' 2>/dev/null)
  new_tab=$keep_tab
  # An empty id would reach `pane rename` and `pane run` as an argument herdr may read as "the current pane".
  if [ -z "$pane_id" ]; then
    echo "herdr-up: herdr tab create gave no pane id" >&2
    drop_new_tab
    exit 1
  fi
fi

# The stale tabs go first (none is closed when keep_tab is empty). No pane's label is cleared: a pane in a stale tab
# goes with the tab, or stays with its label when the tab is left open (working, blocked, the close failed) and the next
# run finds it by that, and a pane outside the stale tabs (the fallback first pane) may carry a label that is not ours.
close_stale_lead_tabs "$keep_tab" ${stale[@]+"${stale[@]}"}
# A new tab whose pane could not be labelled is closed and nothing is started in it: the next run would not take that
# pane for the wrapper (no label), would open one more tab and would close this one, with the wrapper running in it.
# This holds whenever the run opened a tab (tab_opened); the tab is closed only when its id is known.
if ! herdr pane rename "$pane_id" "$lead_label" >/dev/null 2> >(herdr_stderr); then
  echo "herdr-up: renaming pane $pane_id to $lead_label failed" >&2
  if [ -n "$tab_opened" ]; then
    drop_new_tab
    exit 1
  fi
fi
echo "herdr-up: starting lead in $pane_id"
# The pane's shell is the server's child: it gets this instance's names and dirs from the command line.
herdr pane run "$pane_id" "$(printf 'env VENTURE_INSTANCE=%q VENTURE_STATE_DIR=%q VENTURE_CONFIG=%q VENTURE_SHARED_DIR=%q bash %q' \
  "$instance" "$state" "$config" "$shared" "$here/orchestrator/lead-pane.sh")" >/dev/null 2> >(herdr_stderr) \
  || { echo "herdr-up: herdr pane run $pane_id failed" >&2; exit 1; }
