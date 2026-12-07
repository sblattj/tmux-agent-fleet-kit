#!/usr/bin/env bash
# #424: exercise the launcher against a TUI that treats a startup prompt as text.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
T=$(mktemp -d "${TMPDIR:-/tmp}/codex-goal.XXXXXX")
. "$HERE/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=codex-goal-$$ FLEET_TMUX_SESSION=codex-goal
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex
export FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=5 FLEET_WAKE_QUIET=0 FLEET_STOP_WAIT=0
export FLEET_GOAL_REARM_NOW_WAIT=4 FLEET_GOAL_REARM_CONFIRM=4 FLEET_GOAL_REARM_WAIT=4 FLEET_GOAL_REARM_POLL=0.1
export FLEET_CODEX_BIN=$HERE/stubs/codex-goal
FLEET=$HERE/../bin/fleet
mkdir -p "$CODEX_HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work"
goal="$T/codex.goal.json"
"$HERE/../bin/fleet-goal" new "$goal" --goal 'Codex goal regression' --report-to ROUTE >/dev/null
"$HERE/../bin/fleet-goal" condition "$goal" > "$T/condition.txt"

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}

check_active() {
  local lane=$1 condition=$2 sid
  sid=$(jq -er --arg n "$lane" '.[$n].session_id' "$FLEET_STATE/roster.json") || return 1
  python3 - "$sid" "$FLEET_STATE/$lane.sid" "$condition" <<'PY'
import os, pathlib, sqlite3, sys
sid, written, condition = sys.argv[1:]
assert sid == pathlib.Path(written).read_text()
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    row = db.execute("select status, objective from thread_goals where thread_id=?", (sid,)).fetchone()
assert row == ("active", pathlib.Path(condition).read_text().strip().removeprefix("/goal "))
PY
}
no_live_pane() {
  local pane
  pane=$(jq -r --arg lane "$1" '.[$lane].pane // empty' "$FLEET_STATE/roster.json")
  [ -z "$pane" ] || ! tmux -L "$FLEET_TMUX_SOCKET" list-panes -s -t "=$FLEET_TMUX_SESSION" -F '#{pane_id}' | grep -qx "$pane"
}

rc=0
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424 goal "$T/condition.txt" 2>&1) || rc=$?
verdict 'typed /goal activates the pane session with the complete condition' check_active CX424 "$T/condition.txt"
verdict 'launcher reports the verified session as active' grep -q '^OK CX424 .*goal=active$' <<< "$out"
if [ "$rc" -ne 0 ]; then printf '%s\n' "$out"; fi

out=$("$FLEET" launch --cli codex --dir "$T/work" CX424PROMPT prompt 'Echo ready.' 2>&1) || true
verdict 'prompt records its own session over a newer sibling in the same directory' \
  test "$(jq -r .CX424PROMPT.session_id "$FLEET_STATE/roster.json")" = "$(cat "$FLEET_STATE/CX424PROMPT.sid")"
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424NOSID prompt 'Echo ready.' 2>&1) || true
verdict 'prompt leaves id empty when only a sibling session can be found' \
  test "$(jq -r .CX424NOSID.session_id "$FLEET_STATE/roster.json")" = null
verdict 'prompt reports when the session id is pending' grep -q '^OK CX424NOSID .*session=pending ' <<< "$out"

# These launches share a directory and each starts before the other has finished.
"$FLEET" launch --cli codex --dir "$T/work" CX424PARPROMPT prompt 'Echo ready.' > "$T/parallel-prompt" 2>&1 &
prompt_pid=$!
"$FLEET" launch --cli codex --dir "$T/work" CX424PARGOAL goal "$T/condition.txt" > "$T/parallel-goal" 2>&1 &
goal_pid=$!
verdict 'simultaneous prompt launch succeeds' wait "$prompt_pid"
verdict 'simultaneous goal launch succeeds' wait "$goal_pid"
verdict 'simultaneous prompt records the pane session' \
  test "$(jq -r .CX424PARPROMPT.session_id "$FLEET_STATE/roster.json")" = "$(cat "$FLEET_STATE/CX424PARPROMPT.sid")"
verdict 'simultaneous goal activates the pane session' check_active CX424PARGOAL "$T/condition.txt"

rc=0
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424UPDATE goal "$T/condition.txt" 2>&1) || rc=$?
verdict 'launch reports the update menu' grep -q '^FAIL .*Codex shows its update menu$' <<< "$out"
verdict 'update menu receives no input' test ! -s "$FLEET_STATE/CX424UPDATE.keys"
verdict 'failed activation leaves no live pane' no_live_pane CX424UPDATE
if [ "$rc" -ne 0 ]; then printf '%s\n' "$out"; fi
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424TRUST goal "$T/condition.txt" 2>&1) || true
verdict 'trust question receives no input' test ! -s "$FLEET_STATE/CX424TRUST.keys"
verdict 'launch reports workspace trust' grep -q '^FAIL .*workspace trust' <<< "$out"

out=$("$FLEET" launch --cli codex --dir "$T/work" CX424MISSING goal "$T/condition.txt" 2>&1) || true
verdict 'an unrelated active goal cannot prove this pane' grep -q '^FAIL .*not recorded in the pane session' <<< "$out"
verdict 'a pane with an unproven goal is closed' no_live_pane CX424MISSING

if [ -s "$FLEET_STATE/CX424.sid" ] && ! no_live_pane CX424; then
  original=$(cat "$FLEET_STATE/CX424.sid")
  pane=$(jq -r .CX424.pane "$FLEET_STATE/roster.json")
  tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$pane"
  mkdir -p "$FLEET_STATE/handoff"
  printf 'Test handoff\n' > "$FLEET_STATE/handoff/CX424.md"
  cp "$T/condition.txt" "$FLEET_STATE/handoff/CX424.goal.txt"
  out=$("$FLEET" reopen CX424 --fresh --with-goal 2>&1) || true
  verdict 'fresh reopen sets an active goal in its new pane' grep -q '^OK CX424 .*goal=active$' <<< "$out"
  current=$(cat "$FLEET_STATE/CX424.sid")
  verdict 'fresh reopen has a new session' test "$current" != "$original"
  verdict 'fresh reopen proves the new session own goal' check_active CX424 "$T/condition.txt"

  mark_complete() {
    python3 - "$current" <<'PY_DB'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    db.execute("update thread_goals set status='complete' where thread_id=?", (sys.argv[1],))
PY_DB
  }
  mark_complete
  "$HERE/../bin/fleet-goal" condition "$goal" --turns 11 > "$T/rearm.txt"
  out=$("$FLEET" goal-rearm CX424 --turns 11 2>&1) || true
  verdict 'manual re-arm proves it set the goal on the same session' grep -q "^OK goal-rearm CX424: .*$current" <<< "$out"
  verdict 'manual re-arm stores the regenerated condition' check_active CX424 "$T/rearm.txt"

  mark_complete
  FLEET_NAME=CX424 "$HERE/../bin/fleet-goal" wait "$goal" --on ROUTE --reason "PUBLISH GO" > "$T/wait.txt"
  verdict 'Codex lane registered its wait' grep -q '^GOAL WAIT' "$T/wait.txt"
  FLEET_NAME=ROUTE "$FLEET" send CX424 'PUBLISH GO' > "$T/wake.txt"
  for ((i=0; i<50; i++)); do
    [ -e "$FLEET_STATE/goal-wait/CX424.json" ] || break
    sleep 0.1
  done
  verdict 'answer re-arms and clears the wait marker' test ! -e "$FLEET_STATE/goal-wait/CX424.json"
  verdict 'answer restores goal in the same session with its turn bound' check_active CX424 "$T/rearm.txt"
else
  verdict 'reopen and re-arm checks require a live baseline lane' false
fi
[ "$fails" -eq 0 ]
