#!/usr/bin/env bash
# Tests for issue #389: opencode lanes on OpenCode v2. Before the fix the launch passed v1's --port, --agent and -m, which
# v2 refuses, so the lane never started; proof, goal state, wakes, handoff and the compaction count read v1 routes that v2
# answers with an HTML page. Private tmux server, temp FLEET_STATE, a stub that refuses every flag the real v2 refuses
# (test/stubs/opencode-v2). No real CLI and no model. Exit 1 on any FAIL. OC2_TEST_FLEET: run against an older tree for a
# red run.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${OC2_TEST_FLEET:-$HERE/../bin/fleet}
LIB=$HERE/../lib/fleet_opencode.py
T=$(mktemp -d "${TMPDIR:-/tmp}/oc2test.XXXXXX"); T=$(cd "$T" && pwd -P)
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=oc2test-$$ FLEET_TMUX_SESSION=oc2 FLEET_STATE=$T/state
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_PROOF_TIMEOUT=20 FLEET_STOP_WAIT=1 XDG_CONFIG_HOME=$T/xdg
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin  # #704: no compact plugin refuses an opencode launch
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN OPENCODE_CONFIG OPENCODE_CONFIG_CONTENT OPENCODE_PASSWORD FLEET_ACP_AGENT_CMD
W=$T/work; OC=$T/oc
mkdir -p "$FLEET_STATE" "$W" "$OC" "$T/bin" "$XDG_CONFIG_HOME/opencode"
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
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { case $1 in *"$2"*) return 0 ;; esac; return 1; }
until_ok() { local i=0; while [ $i -lt 100 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; i=$((i+1)); done; return 1; }  # 10 s bound
R=$FLEET_STATE/roster.json
row() { jq -r --arg n "$1" --arg k "$2" '.[$n][$k] // ""' "$R"; }
ses() { jq -r --arg s "$1" "$2" "$OC/store.json"; }
srvpid() { jq -r '.serverPid // ""' "$FLEET_STATE/opencode/$1/lane.json"; }

# a pane does not inherit this shell's env, so the wrapper carries the stub's dir
printf '#!/usr/bin/env bash\nexport OC2_DIR=%q\nexec python3 %q "$@"\n' "$OC" "$HERE/stubs/opencode-v2" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
P='"permission":{"bash":{"x*":"deny"}}'
echo "{\"agent\":{\"fleet-worker\":{$P},\"fleet-learn\":{$P},\"fleet-watch\":{$P}}}" > "$XDG_CONFIG_HOME/opencode/opencode.json"
# the server loaded fleet-worker with its denies, fleet-learn without them (only a deny v2 adds to every
# agent), and never loaded fleet-watch
echo '[{"id":"fleet-worker","permissions":[{"action":"*","resource":"*","effect":"allow"},{"action":"shell","resource":"x*","effect":"deny"}]},
 {"id":"fleet-learn","permissions":[{"action":"*","resource":"*","effect":"allow"},{"action":"browser","resource":"*","effect":"deny"}]}]' > "$OC/agents.json"

# ---- (1) control: the stub refuses what the real v2 refuses
out=$("$FLEET_OPENCODE_BIN" --port 1 --agent fleet-worker -m p/m "$W" 2>&1); rc=$?
eq "control: the stub exits 1 on v1's flags" 1 "$rc"
for f in --port --agent -m; do t "control: the stub refuses $f the way v2 does" has "$out" "Unrecognized flag: $f in command opencode"; done

# ---- (2) which generation, from --help
eq "detect: v2" v2 "$(python3 "$LIB" detect "$FLEET_OPENCODE_BIN" 2>&1)"
eq "detect: v1" v1 "$(python3 "$LIB" detect "$HERE/stubs/opencode" 2>&1)"
printf '#!/usr/bin/env bash\necho "  --colour"\n' > "$T/bin/other"; chmod +x "$T/bin/other"
out=$(FLEET_OPENCODE_BIN=$T/bin/other "$FLEET" launch --cli opencode --dir "$W" ODD2 prompt hi 2>&1); rc=$?
eq "a binary that is neither is refused" 1 "$rc"
t "and the message says what is supported" has "$out" "supports OpenCode v1 and v2"

# ---- (3) a goal lane starts, in its role, on its model, with its goal set
printf '/goal finish the widget as goal.json says; the file wins; or stop after 3 turns\n' > "$T/cond.txt"
out=$("$FLEET" launch --cli opencode --model acme/small --dir "$W" OCG2 goal "$T/cond.txt" 2>&1); rc=$?
t "goal lane launches with its proof (exit 0)" test $rc -eq 0 || { printf '    %s\n' "$out"; tm capture-pane -p -t "$(row OCG2 pane)" | sed 's/^/    /' | grep -v '^ *$'; }
SID=$(row OCG2 session_id)
eq "roster marks the v2 API" v2 "$(row OCG2 opencodeApi)"
eq "the session has the role agent" fleet-worker "$(ses "$SID" '.[$s].info.agent')"
eq "the session has the model" acme/small "$(ses "$SID" '.[$s].info.model | .providerID + "/" + .id')"
eq "the session is in the lane's dir" "$W" "$(ses "$SID" '.[$s].info.location.directory')"
t "the first message is the /goal line" has "$(ses "$SID" '.[$s].messages[0].text')" "/goal finish the widget"
t "the TUI is attached to that session" until_ok grep -qx -- "$SID" "$OC"/argv.tui.*
gstate() { "$FLEET" tick --json 2>/dev/null | jq -r --arg n "$1" '[.. | objects | select(.name? == $n) | .goalState // empty] | first // ""'; }
eq "tick reads the goal as active" active "$(gstate OCG2)"

# ---- (4) the server's password: one 0600 file, nowhere else; the server is on loopback
SVC=$FLEET_STATE/opencode/OCG2/opencode/service.json
PW=$(jq -r .password "$SVC" 2>/dev/null)
t "a password was made" test "${#PW}" -ge 32
eq "service.json is readable by the user only" 600 "$(python3 -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777)[2:])' "$SVC")"
eq "its dir too" 700 "$(python3 -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777)[2:])' "$FLEET_STATE/opencode/OCG2")"
printf '%s' "$PW" > "$T/pw"  # patterns come from a file, so the check's own argv never holds it
eq "no other file under FLEET_STATE has it" "$SVC" "$(grep -rlFf "$T/pw" "$FLEET_STATE")"
t "no process has it in its argv" bash -c '! ps -axww -o args= | grep -qFf "$1"' _ "$T/pw"
t "the pane does not show it" bash -c '! tmux -L "$1" capture-pane -p -S -200 -t "$2" | grep -qFf "$3"' _ "$FLEET_TMUX_SOCKET" "$(row OCG2 pane)" "$T/pw"
t "control: the stub recorded the environment of the agent's shell" grep -qx 'PATH' "$OC/shellenv.$(srvpid OCG2)"
t "the agent's shell does not get it" bash -c 'test -s "$1" && ! grep -q HOLDS-PASSWORD "$1"' _ "$OC/shellenv.$(srvpid OCG2)"
t "the server was told to listen on 127.0.0.1" grep -qx 127.0.0.1 "$OC"/argv.serve.*
eq "control: the API refuses a call without it" 401 "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$(row OCG2 port)/api/info")"

# ---- (5) a message wakes the lane through the v2 route
out=$("$FLEET" send OCG2 "ping from the test" 2>&1); rc=$?
eq "send exits 0" 0 "$rc"
t "the message reached the session" has "$(ses "$SID" '[.[$s].messages[].text] | join("|")')" "ping from the test"

# ---- (6) handoff and the compaction count read v2 messages, over more than one page
jq --arg s "$SID" '.[$s].messages += [
  {"id":"a1","type":"assistant","time":{"created":2,"completed":3},"content":[{"type":"text","text":"Widget half done"},
    {"type":"tool","id":"c1","name":"edit","state":{"status":"completed","input":{"path":"/work/widget.c"},"content":[]},"time":{"created":2}}]},
  {"id":"k0","type":"compaction","status":"running","reason":"manual","time":{"created":4}},
  {"id":"a2","type":"assistant","time":{"created":5},"content":[{"type":"text","text":"Widget on the last page"}]}]' "$OC/store.json" > "$OC/s.t" && mv "$OC/s.t" "$OC/store.json"
"$FLEET" handoff OCG2 >/dev/null 2>&1
H=$FLEET_STATE/handoff/OCG2.md
for s in "Widget half done" "Widget on the last page" /work/widget.c; do t "handoff has: $s" grep -qF "$s" "$H"; done

# ---- (7) park compacts, stops the server and drops the password; reopen resumes the same session with its role
SP=$(srvpid OCG2)
t "control: the server is up before the park" kill -0 "$SP"
printf '{"%s":{"type":"running"}}' "$SID" > "$OC/active.json"
out=$(FLEET_COMPACT_WAIT=15 "$FLEET" park OCG2 2>&1); rc=$?
t "park refuses a lane in the middle of a turn" test $rc -ne 0
t "the refusal says why" has "$out" "busy: a turn is running"
eq "nothing was compacted" 0 "$(ses "$SID" '[.[$s].messages[] | select(.id=="k1")] | length')"
rm -f "$OC/active.json"
out=$(FLEET_COMPACT_WAIT=15 "$FLEET" park OCG2 2>&1); rc=$?
t "park exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "park saw the compaction finish" has "$out" "OK compacted OCG2"
eq "the lane is parked" parked "$(row OCG2 status)"
t "the server stopped with the lane" until_ok bash -c '! kill -0 "$1"' _ "$SP"
t "the password file is gone" until_ok test ! -e "$SVC"
"$FLEET" handoff OCG2 >/dev/null 2>&1
t "a parked lane's handoff comes from session export" grep -qF "Widget on the last page" "$H"
jq --arg s "$SID" '.[$s].info.agent = "build"' "$OC/store.json" > "$OC/s.t" && mv "$OC/s.t" "$OC/store.json"
out=$("$FLEET" reopen OCG2 2>&1); rc=$?
t "reopen exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "reopen kept the session" "$SID" "$(row OCG2 session_id)"
eq "reopen put the session back in its role" fleet-worker "$(ses "$SID" '.[$s].info.agent')"
t "the new start has a new password" bash -c 'test "$(jq -r .password "$1")" != "$(cat "$2")"' _ "$SVC" "$T/pw"

# ---- (8) never a lane without its role's limits, and never a made-up session on resume
out=$("$FLEET" launch --cli opencode --role watch --dir "$W" OCW2 prompt hi 2>&1 < /dev/null) & wp=$!
out=$("$FLEET" launch --cli opencode --role learn --dir "$W" OCL2 prompt hi 2>&1); rc=$?
eq "an agent the server loaded without its denies: launch fails" 1 "$rc"
t "and says why" has "$out" "does not enforce 1 of its 1 deny rules (first: shell x*)"
wait "$wp"; eq "an agent the server never loaded: launch fails" 1 "$?"
eq "neither made a session" 1 "$(jq length "$OC/store.json")"
out=$("$FLEET" launch --cli opencode --dir "$W" OCM2 resume ses_GONE 2>&1); rc=$?
eq "resume of a missing session fails" 1 "$rc"
t "and names it" has "$out" "never served session ses_GONE"

# ---- (9) an ACP lane on v2 (issue #801): v2's `opencode acp` takes no --port and reaches the server its
# $XDG_STATE_HOME/opencode/service.json names, so the kit starts the server and points the agent at it
out=$("$FLEET" launch --transport acp --cli opencode --dir "$W" OCA2 goal "$T/cond.txt" 2>&1); rc=$?
t "an ACP goal lane on v2 launches with its proof (exit 0)" test $rc -eq 0 || { printf '    %s\n' "$out"; tail -5 "$FLEET_STATE/acp/OCA2.host.log" 2>/dev/null | sed 's/^/    /'; }
t "and reports its goal active" has "$out" "goal=active"
ASID=$(row OCA2 session_id)
eq "roster marks the v2 API" v2 "$(row OCA2 opencodeApi)"
eq "roster marks the ACP transport" acp "$(row OCA2 transport)"
eq "the session has the role agent" fleet-worker "$(ses "$ASID" '.[$s].info.agent')"
t "the first message is the /goal line" has "$(ses "$ASID" '.[$s].messages[0].text')" "/goal finish the widget"
t "the agent ran as v2's acp, with no v1 flag" grep -qx acp "$OC"/argv.acp.*
t "no TUI for an ACP lane" bash -c '! grep -lx -- "$1" "$2"/argv.tui.* >/dev/null 2>&1' _ "$ASID" "$OC"
ASVC=$FLEET_STATE/opencode/OCA2/opencode/service.json
eq "its service.json is readable by the user only" 600 "$(python3 -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777)[2:])' "$ASVC")"
out=$("$FLEET" send OCA2 "ping over acp" 2>&1); rc=$?
eq "a message to the ACP lane exits 0" 0 "$rc"
# an ACP wake queues the inbox pointer as the prompt, never the text (#698)
t "its inbox pointer reached the session" until_ok bash -c 'jq -e --arg s "$1" "[.[\$s].messages[].text] | any(contains(\"run peer_inbox\"))" "$2"' _ "$ASID" "$OC/store.json"
ASP=$(srvpid OCA2)
t "control: its server is up" kill -0 "$ASP"
out=$("$FLEET" stop OCA2 2>&1); rc=$?
eq "stop exits 0" 0 "$rc"
t "the server stopped with the lane" until_ok bash -c '! kill -0 "$1"' _ "$ASP"
t "the password file is gone" until_ok test ! -e "$ASVC"

# ---- (10) a killed pane takes its server with it
SP=$(srvpid OCG2)
tm kill-pane -t "$(row OCG2 pane)"
t "a killed pane stops the server" until_ok bash -c '! kill -0 "$1"' _ "$SP"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
