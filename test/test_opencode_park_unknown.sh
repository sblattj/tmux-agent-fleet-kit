#!/usr/bin/env bash
# issue #479: park goes on without an OpenCode lane's session id only when a complete, valid answer proves the lane has no
# session of its own. Every other answer refuses and leaves the lane running. Private tmux server, temp state, the stub
# opencode with bad answers (oc-bad). Exit 1 on any FAIL. OPU_TEST_FLEET runs it against an older tree.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
export FLEET_OC_COMPACT_PLUGIN_DIR=${FLEET_OC_COMPACT_PLUGIN_DIR:-$HERE/stubs/opencode-compact-plugin}  # #803: alone (not via run_all.py), no compact plugin refuses every opencode launch (#704)
FLEET=${OPU_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/oputest.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=oputest-$$ FLEET_TMUX_SESSION=opu FLEET_STATE=$T/state FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_PROOF_TIMEOUT=3 FLEET_STOP_WAIT=1 FLEET_PARK_CC_GAP=0.1 FLEET_PARK_WAIT=5 FLEET_OPENCODE_SID_WAIT=0
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN
W=$T/work
mkdir -p "$FLEET_STATE" "$W" "$T/bin" "$FLEET_CLAUDE_HOME/projects" "$CODEX_HOME" "$KIRO_HOME"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
FAILS=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
row() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
change() { jq "$1" "$R" > "$R.t" && mv "$R.t" "$R"; }
start() { # name prompt: a lane whose session is there and whose row has no id
  local i p
  printf '%s\n' "$2" > "$T/$1.txt"
  "$FLEET" launch --cli opencode --no-proof --dir "$W" "$1" prompt "$T/$1.txt" >/dev/null 2>&1
  p=$(row "$1" port)
  for i in $(seq 1 60); do curl -s --max-time 2 "http://127.0.0.1:$p/session" | grep -q "ses_${3:-MINE$p}" && break; sleep 0.5; done
  eq "control: $1 runs, its row has no id" "live/" "$(row "$1" status)/$(row "$1" session_id)"
}
park() { out=$("$FLEET" park "$@" --no-compact 2>&1); rc=$?; }
refused() { # label name why
  eq "$1: park refuses" "1/live/" "$rc/$(row "$2" status)/$(row "$2" session_id)" || printf '    %s\n' "$out"
  t "  it says why and names --force" bash -c 'printf "%s" "$1" | grep -F -- "$2" | grep -qF -- "--force"' _ "$out" "$3" || printf '    %s\n' "$out"
}
printf '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0"}\n' > "$FLEET_STATE/oc-stub.json"

# ---- (1) answers that prove nothing
start ONE "the first one"; p=$(row ONE port)
bad() { printf '%s' "$2" > "$FLEET_STATE/oc-bad"; park ONE; rm -f "$FLEET_STATE/oc-bad"; refused "$1" ONE "$3"; }
bad "HTTP error for the list" "500 /session" "didn't answer"
bad "a web page for the list" "html /session" "no readable session list"
bad "an object for the list" '{"data":1} /session' "no readable session list"
bad "a damaged entry in the list" '[{"id":"ses_x","directory":7,"time":{"created":1}}] /session' "no readable session list"
bad "HTTP error for the status" "500 /session/status" "didn't answer"
bad "a web page for the status" "html /session/status" "no readable session status"
bad "a list of numbers for the status" "[1] /session/status" "no readable session status"
bad "HTTP error for the messages" "500 /message" "can't be read yet"
bad "a web page for the messages" "html /message" "can't be read yet"
bad "no user message yet" "[] /message" "can't be read yet"
printf '/session/status' > "$FLEET_STATE/oc-stall"; park ONE; rm -f "$FLEET_STATE/oc-stall"
refused "a status that never comes" ONE "didn't answer"
full=$(jq -nc '[range(100) | {id:"ses_F\(.)", directory:"/elsewhere", time:{created:9999999999999}}]')
bad "a full list that doesn't reach back to the launch" "$full /session" "lists only newer sessions"
mv "$FLEET_STATE/launch/ONE.txt" "$T/ONE.kept"; park ONE; mv "$T/ONE.kept" "$FLEET_STATE/launch/ONE.txt"
refused "the lane's own prompt is gone" ONE "can't be told apart"

# ---- (2) the id is found but can't be written: tried again, then refused
lock() { mkdir "$FLEET_STATE/roster.lock.d"; printf '%s\n' "$$" > "$FLEET_STATE/roster.lock.d/pid"; }
unlock() { rm -f "$FLEET_STATE/roster.lock.d/pid"; rmdir "$FLEET_STATE/roster.lock.d"; }
export FLEET_ROSTER_LOCK=mkdir
lock; FLEET_ROSTER_LOCK_TIMEOUT=1 park ONE; unlock
refused "a roster that can't be written" ONE "could not lock"

# ---- (3) two live lanes with one prompt
start TWIN "the first one"
park ONE; refused "another live lane has the same prompt" ONE "can't be told apart"
park TWIN --force
eq "--force parks one without its id" "0/parked/" "$rc/$(row TWIN status)/$(row TWIN session_id)" || printf '    %s\n' "$out"
printf '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0", "OC_STUB_SAME": "ses_NEWEST"}\n' > "$FLEET_STATE/oc-stub.json"
start PAIR "two sessions start with this"
park PAIR; refused "two sessions start with its prompt" PAIR "2 sessions start with its prompt"
printf '{"OC_STUB_DELAY": "0", "OC_STUB_STATUS": "0"}\n' > "$FLEET_STATE/oc-stub.json"

# ---- (4) a row from before this change: no launch time
since=$(row ONE sidSince); change '.ONE.sidSince = null'
FLEET_OPENCODE_SID_WAIT=60; s=$(date +%s); park ONE; s=$(( $(date +%s) - s )); FLEET_OPENCODE_SID_WAIT=0
refused "a row with no launch time" ONE "an older launch"
t "  at once, not after the wait (${s}s)" test "$s" -lt 50
change ".ONE.sidSince = $since"

# ---- (5) a damaged row of another lane decides nothing, and a lock that is free again in time costs nothing
change '.AAA = "junk" | .BBB = {cli:"opencode", dir:[1], session_id:{a:1}}'
lock; ( sleep 4; unlock ) &
FLEET_OPENCODE_SID_WAIT=60 FLEET_ROSTER_LOCK_TIMEOUT=1 park ONE; wait $!
eq "control: good answers park it with its own id" "0/parked/ses_MINE$p" "$rc/$(row ONE status)/$(row ONE session_id)" || printf '    %s\n' "$out"

# ---- (6) the pane is gone: nothing is left to ask
start GONE "its pane closes"
tm kill-pane -t "$(row GONE pane)"
park GONE
eq "a lane whose pane is gone parks" "0/parked/" "$rc/$(row GONE status)/$(row GONE session_id)" || printf '    %s\n' "$out"
t "and says the reopen needs --fresh" has "$out" "fleet reopen GONE needs --fresh" || printf '    %s\n' "$out"

# ---- (7) a probe is disposable: it is parked without its id after one look. The role counts, not the name
export FLEET_OPENCODE_SID_WAIT=60
quick() { local s; s=$(date +%s); park "$1"; s=$(( $(date +%s) - s )); t "  after one look, not the wait (${s}s)" test "$s" -lt 50; }
for why in silent older; do
  n=probe-$why; start "$n" "look at $why"; p=$(row "$n" port); pid=$(tm display-message -p -t "$(row "$n" pane)" '#{pane_pid}')
  case $why in silent) printf '500 /session' > "$FLEET_STATE/oc-bad" ;; older) change ".\"$n\".sidSince = null" ;; esac
  FLEET_OPENCODE_SID_WAIT=0 park "$n"; refused "a worker named $n ($why)" "$n" "session of $n is unknown"
  change ".\"$n\".role = \"probe\""
  quick "$n"
  eq "a probe ($why) parks without its id" "0/parked/" "$rc/$(row "$n" status)/$(row "$n" session_id)" || printf '    %s\n' "$out"
  t "  it says the id is unknown and the reopen needs --fresh" has "$out" "parking it without its session id, so fleet reopen $n needs --fresh" || printf '    %s\n' "$out"
  t "  its process is gone" bash -c '! kill -0 "$1"' _ "$pid"
  t "  its server is gone" bash -c '! curl -s --max-time 2 "http://127.0.0.1:$1/session"' _ "$p"
  rm -f "$FLEET_STATE/oc-bad"
done
start probe-done "a finished probe"; p=$(row probe-done port); change '."probe-done".role = "probe"'
park probe-done
eq "control: a probe whose server answers keeps its id" "0/parked/ses_MINE$p" "$rc/$(row probe-done status)/$(row probe-done session_id)" || printf '    %s\n' "$out"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
