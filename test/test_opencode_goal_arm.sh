#!/usr/bin/env bash
# Tests for issue #794: on OpenCode 1.19.0 a TUI `--prompt "/goal ..."` reaches the model as plain text, so the goal
# plugin never arms unless the model calls its goal tool itself, and the launch failed "goal not active after 90s"
# (truly: no goal). A fresh goal launch now sends the /goal once over the server's command route when no goal shows
# after FLEET_OC_ARM_AFTER seconds, and the proof also reads the plugin's per-session state file, since 1.19 can drop
# both the play-icon title and metadata.goal. Private tmux server, temp FLEET_STATE, the stub opencode
# (test/stubs/opencode-server) with OC_STUB_V119=1. Exit 1 on any FAIL. OCA_TEST_FLEET: run against an older tree.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${OCA_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/ocatest.XXXXXX")
export FLEET_TMUX_SOCKET=ocatest-$$
export FLEET_TMUX_SESSION=oca
export FLEET_STATE=$T/state
export FLEET_NO_DESKS=1
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_PROOF_TIMEOUT=8
export FLEET_OC_ARM_AFTER=2
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin  # #704: no compact plugin refuses an opencode launch
export FLEET_STOP_WAIT=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN OPENCODE_GOAL_STATE_PATH
W=$T/work
mkdir -p "$FLEET_STATE" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\nexec python3 %q "$@"\n' "$FLEET_STATE" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
CMDS=$FLEET_STATE/oc-command.jsonl
port() { jq -r --arg n "$1" '.[$n].port // ""' "$R"; }
stub() { printf '%s\n' "$1" > "$FLEET_STATE/oc-stub.json"; }
posts() { local n; n=$(grep -c "/session/ses_MINE$1/command" "$CMDS" 2>/dev/null) || n=0; echo "$n"; }  # grep -c prints 0 and fails on no match
printf '/goal finish what goal.json says; the file wins\nor stop after 3 turns\n' > "$T/goal.txt"
printf 'work on it\n' > "$T/prompt.txt"

# ---- (1) acceptance (#794): the 1.19.0 TUI never arms the goal from --prompt; the launch arms it over the command
# route, without waiting for that route's answer (it answers only when the turn ends), and the proof sees it.
stub '{"OC_STUB_V119": "1", "OC_STUB_CMD_BLOCK": "60"}'
s0=$(date +%s)
out=$("$FLEET" launch --cli opencode --dir "$W" ARMA goal "$T/goal.txt" 2>&1); rc=$?
s1=$(date +%s)
t "1.19.0 goal launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "its OK line says goal=active" bash -c 'printf "%s" "$1" | grep -q "^OK ARMA .*goal=active"' _ "$out"
p=$(port ARMA)
eq "the launch sent /goal once over POST /session/<id>/command" 1 "$(posts "$p")"
body=$(grep "/session/ses_MINE$p/command" "$CMDS" 2>/dev/null | head -1 | jq -r .body)
eq "the command is goal" goal "$(jq -r .command <<< "$body" 2>/dev/null)"
eq "its arguments are the whole condition after /goal" "$(printf 'finish what goal.json says; the file wins\nor stop after 3 turns')" "$(jq -r .arguments <<< "$body" 2>/dev/null)"
t "the launch did not wait for the command route's answer (60 s)" test $((s1 - s0)) -lt 40

# ---- (2) the model armed the goal itself: the proof reads the plugin's state file and sends nothing
stub '{"OC_STUB_V119": "1", "OC_STUB_SELFARM": "1"}'
out=$("$FLEET" launch --cli opencode --dir "$W" ARMB goal "$T/goal.txt" 2>&1); rc=$?
t "self-armed 1.19.0 launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "self-armed: goal=active from the plugin's state file alone (no play title, metadata null)" bash -c 'printf "%s" "$1" | grep -q "^OK ARMB .*goal=active"' _ "$out"
eq "self-armed: no command sent" 0 "$(posts "$(port ARMB)")"

# ---- (3) control: nothing arms the goal, so the launch still fails (the proof is not vacuous)
stub '{"OC_STUB_V119": "1", "OC_STUB_NOARM": "1"}'
out=$("$FLEET" launch --cli opencode --dir "$W" ARMC goal "$T/goal.txt" 2>&1); rc=$?
t "unarmed 1.19.0 launch fails" test $rc -ne 0
t "it fails with 'goal for ARMC not active'" bash -c 'printf "%s" "$1" | grep -q "opencode goal for ARMC not active"' _ "$out"
eq "unarmed: the arm was tried once" 1 "$(posts "$(port ARMC)")"

# ---- (4) older OpenCode: the play title shows at once, so nothing is sent; a prompt lane never sends one
stub '{}'
out=$("$FLEET" launch --cli opencode --dir "$W" ARMD goal "$T/goal.txt" 2>&1); rc=$?
t "titled goal launch exits 0 with goal=active" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK ARMD .*goal=active"' _ "$out" "$rc"
eq "titled goal launch sent no command" 0 "$(posts "$(port ARMD)")"
stub '{"OC_STUB_V119": "1"}'
out=$("$FLEET" launch --cli opencode --dir "$W" ARME prompt "$T/prompt.txt" 2>&1); rc=$?
t "prompt launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "prompt launch sent no command" 0 "$(posts "$(port ARME)")"

# ---- (4b) issue #801: OpenCode 1.19.0 knows /goal on the command route only from opencode.json's command map. The
# entry install/opencode.sh writes (test_installs checks it byte for byte) lets the arm through; without it the route
# answers 500 and the launch fails (live 1.19.0: the same 500, no model request)
mkdir -p "$T/occfg"
printf '%s\n' '{"command":{"goal":{"description":"Set a session-scoped goal and auto-continue until complete.","template":"$ARGUMENTS","agent":"build"}}}' > "$T/occfg/with.json"
printf '%s\n' '{"plugin":[]}' > "$T/occfg/without.json"
stub "$(jq -nc --arg c "$T/occfg/with.json" '{OC_STUB_V119: "1", OC_STUB_NEED_CMD: $c}')"
out=$("$FLEET" launch --cli opencode --dir "$W" ARMF goal "$T/goal.txt" 2>&1); rc=$?
t "with install's /goal command entry: the 1.19.0 goal launch exits 0 with goal=active" bash -c '[ "$2" = 0 ] && printf "%s" "$1" | grep -q "^OK ARMF .*goal=active"' _ "$out" "$rc" || printf '    %s\n' "$out"
eq "with the entry: the arm was sent once" 1 "$(posts "$(port ARMF)")"
stub "$(jq -nc --arg c "$T/occfg/without.json" '{OC_STUB_V119: "1", OC_STUB_NEED_CMD: $c}')"
out=$("$FLEET" launch --cli opencode --dir "$W" ARMG goal "$T/goal.txt" 2>&1); rc=$?
t "control: without the entry the route refuses /goal and the launch fails" bash -c '[ "$2" != 0 ] && printf "%s" "$1" | grep -q "opencode goal for ARMG not active"' _ "$out" "$rc"

# ---- (4c) issue #981: the box's goal command pins agent build and it beats the request's agent, so the lane's own
# config has to name the lane's agent; otherwise the armed turn loses the role's prompt, tool cuts and rules
mkdir -p "$T/xdg/opencode"
jq '. + {agent: {"fleet-worker": {mode: "primary"}, "fleet-probe": {mode: "primary"}}}' "$T/occfg/with.json" > "$T/xdg/opencode/opencode.json"
stub "$(jq -nc --arg c "$T/occfg/with.json" '{OC_STUB_V119: "1", OC_STUB_NEED_CMD: $c}')"
ran_as() { grep "/session/ses_MINE$(port "$1")/command" "$CMDS" 2>/dev/null | head -1 | jq -r .agent; }
out=$(XDG_CONFIG_HOME=$T/xdg "$FLEET" launch --cli opencode --dir "$W" ARMH goal "$T/goal.txt" 2>&1); rc=$?
t "role agent installed: the goal launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "the armed /goal turn runs as the lane's agent, not the box's build" fleet-worker "$(ran_as ARMH)"
mkdir -p "$FLEET_STATE/decide"; printf '{"id":"ARMJ","lane":"ARMJ","status":"queued","target":"ACME/widgets"}\n' >> "$FLEET_STATE/decide/probes.jsonl"
out=$(XDG_CONFIG_HOME=$T/xdg "$FLEET" launch --cli opencode --role probe --dir "$W" ARMJ goal "$T/goal.txt" 2>&1); rc=$?
t "probe: the goal launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "a probe's armed turn keeps its read-only agent" fleet-probe "$(ran_as ARMJ)"
out=$(XDG_CONFIG_HOME=$T/noroles "$FLEET" launch --cli opencode --dir "$W" ARMI goal "$T/goal.txt" 2>&1); rc=$?
t "no role agent installed: the goal launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "control: that lane's armed turn keeps the box's agent" build "$(ran_as ARMI)"

# ---- (5) the helper: state file rules and OPENCODE_GOAL_STATE_PATH
H=$HERE/../lib/fleet_oc_goal_state.py
D=$T/sf; mkdir -p "$D"
sf() { local f; f=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_oc_goal_state as g; print(g.state_file(sys.argv[2], sys.argv[3]))' "$HERE/../lib" "$D" "$1"); mkdir -p "$(dirname "$f")"; printf '%s\n' "$2" > "$f"; }
sf ses_a '{"goals":[{"sessionID":"ses_a"}]}'
sf ses_p '{"goals":[{"sessionID":"ses_p","stopped":true}]}'
sf ses_b '{"goals":[{"sessionID":"ses_b","blockedReason":"x"}]}'
sf ses_c '{"goals":[],"results":[{"sessionID":"ses_c","terminalState":"completed"}]}'
sf ses_r '{"goals":[],"results":[{"sessionID":"ses_r","state":"achieved","lastStatus":"Goal completed."}]}'
sf ses_u '{"goals":[],"results":[{"sessionID":"ses_u","state":"achieved"},{"sessionID":"ses_u","state":"blocked"}]}'
sf ses_e '{"version":1,"goals":[],"results":[],"archives":[]}'
sf ses_x 'not json'
eq "state: an open goal is active" active "$(python3 "$H" state "$D" ses_a)"
eq "state: a paused goal is stopped" stopped "$(python3 "$H" state "$D" ses_p)"
eq "state: a blocked goal is stopped" stopped "$(python3 "$H" state "$D" ses_b)"
eq "state: a completed result is achieved" achieved "$(python3 "$H" state "$D" ses_c)"
eq "state: a result the plugin wrote on 1.19.0 (state achieved) is achieved" achieved "$(python3 "$H" state "$D" ses_r)"
eq "state: the last result wins (blocked after achieved is stopped)" stopped "$(python3 "$H" state "$D" ses_u)"
eq "state: the empty file (the #794 probe's) is none" none "$(python3 "$H" state "$D" ses_e)"
eq "state: a bad file is none" none "$(python3 "$H" state "$D" ses_x)"
eq "state: no file is none" none "$(python3 "$H" state "$D" ses_zz)"
mkdir -p "$T/alt"
f=$(OPENCODE_GOAL_STATE_PATH=$T/alt/g.json python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_oc_goal_state as g; print(g.state_file(sys.argv[2], "ses_q"))' "$HERE/../lib" "$D")
case $f in "$T/alt/g.json.sessions/"*/state.json) echo "PASS OPENCODE_GOAL_STATE_PATH moves the file"; ;; *) echo "FAIL OPENCODE_GOAL_STATE_PATH moves the file (got $f)"; FAILS=$((FAILS+1)) ;; esac

# ---- (6) fleet-lifecycle's opencode_goal (tick, park) reads the state file when the title and metadata say nothing
lc() { # sid title -> what opencode_goal returns for a session in $D with that title and metadata null
  FLEET_KIT_LIB=$HERE/../lib FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex python3 -I - "$HERE/../bin/fleet-lifecycle" "$D" "$1" "$2" <<'PY'
import sys
text = open(sys.argv[1]).read()
start = text.index("\n", text.index("PYLIB <<'PY'")) + 1
g = {"__name__": "fleet_lifecycle_pylib"}
exec(compile(text[start:text.index("\nPY\n", start)], "PYLIB", "exec"), g)
d, sid, title = sys.argv[2], sys.argv[3], sys.argv[4]
g["opencode_session"] = lambda port, s: {"id": s, "title": title, "metadata": None, "directory": d, "time": {}}
print(g["opencode_goal"]({"port": 1, "session_id": sid})[0])
PY
}
eq "lifecycle: 1.19 session with an active goal in the state file is active" active "$(lc ses_a 'Working goal file')"
eq "lifecycle: a paused one is stopped" stopped "$(lc ses_p 'Working goal file')"
eq "lifecycle: the #794 probe's empty file is none" none "$(lc ses_e 'Working goal file')"
eq "lifecycle: the play title still wins" active "$(lc ses_e '▶ goal')"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
