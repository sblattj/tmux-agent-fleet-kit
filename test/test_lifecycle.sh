#!/usr/bin/env bash
# Tests for bin/fleet-lifecycle: goal state, tick, handoff, reopen, cleanup (park and side runs are in the other test_lifecycle_*.sh files). Private tmux server, temp state/claude/codex/kiro homes, fake fleet binary.
# Never touches the default tmux server, ~/.claude, ~/.codex or ~/.kiro. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=$HERE/../bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/lctest.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=lctest-$$
export FLEET_SIDE_WATCH_SPAWN=0  # park/cleanup checks drive sides.jsonl themselves; the watcher has its own suite
export FLEET_TMUX_SESSION=lcs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN
# issue #290: tick's PR-ledger backfill reads FLEET_CLAUDE_PROJECTS, not FLEET_CLAUDE_HOME; unset it scanned the real
# ~/.claude/projects (2 s per fresh state). Park's two C-c and its compact-record reads 0.1 s apart, not 1 s.
export FLEET_CLAUDE_PROJECTS=$FLEET_CLAUDE_HOME/projects FLEET_PARK_CC_GAP=0.1 FLEET_COMPACT_POLL=0.1
# issue #125: park checks the lane's CLI binary resolves before it stops anything; never depend on the host's CLIs
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
# never read the real Chrome: a closed port by default, a stub server in the chrome tabs section
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME/sessions/2026/11/18" "$KIRO_HOME/sessions" "$W"
SRVPID=
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  [ -z "$SRVPID" ] || kill "$SRVPID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

. "$HERE/lifecycle_common.sh"  # helpers, fake opencode server and codex goals db shared by the test_lifecycle*.sh files

# control: the harness really reports a failing check
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# ================================================================ 1. goal-state derivation per CLI
reset_state
cfix claude-achieved "$(uid 1)"; cfix claude-active "$(uid 2)"; cfix claude-stopped "$(uid 3)"; cfix claude-none "$(uid 4)"
addlane cA claude worker "$(uid 1)" %901; addlane cB claude worker "$(uid 2)" %901
addlane cC claude worker "$(uid 3)" %901; addlane cD claude worker "$(uid 4)" %901
addlane xA codex worker cx-a %901; addlane xB codex worker cx-b %901; addlane xC codex worker cx-c %901
addlane xD codex worker cx-none %901; addlane xE codex worker cx-e %901; addlane xF codex worker cx-f %901
for s in a b c d; do addlane "o$s" opencode worker "ses_o$s" %901 "{\"port\":$OCPORT}"; done
eq "claude achieved"  achieved "$(field cA goalState)"
eq "claude active"    active   "$(field cB goalState)"
eq "claude stopped (Goal paused)" stopped "$(field cC goalState)"
eq "claude none"      none     "$(field cD goalState)"
# issue #125: only a real goal marker counts, never a tool result or a user line that quotes "Goal set:"
cfix claude-quoted-marker "$(uid 5)"; cfix claude-localcmd-active "$(uid 6)"; cfix claude-localcmd-cleared "$(uid 7)"
addlane cE claude worker "$(uid 5)" %901 '{"mode":"prompt"}'; addlane cF claude worker "$(uid 6)" %901; addlane cG claude worker "$(uid 7)" %901
eq "claude prompt lane whose tool result quotes Goal set: -> none" none "$(field cE goalState)"
eq "claude /goal command output (local-command-stdout) -> active" active "$(field cF goalState)"
eq "claude Goal cleared command output -> stopped (a quoted Goal set: after it changes nothing)" stopped "$(field cG goalState)"
eq "codex complete -> achieved" achieved "$(field xA goalState)"
eq "codex active"     active   "$(field xB goalState)"
eq "codex paused -> stopped" stopped "$(field xC goalState)"
eq "codex no row -> none" none "$(field xD goalState)"
eq "codex blocked -> stopped" stopped "$(field xE goalState)"
eq "codex usage_limited -> stopped" stopped "$(field xF goalState)"
eq "opencode complete -> achieved" achieved "$(field oa goalState)"
eq "opencode active"  active   "$(field ob goalState)"
eq "opencode paused -> stopped" stopped "$(field oc goalState)"
eq "opencode no goal -> none" none "$(field od goalState)"
# issue #125: the plugin writes no session metadata; the title's leading icon is the goal state (the proof's rule)
for s in ti td tp tb tn oe tm old; do addlane "t$s" opencode worker "ses_$s" %901 "{\"port\":$OCPORT}"; done
eq "opencode title play icon, null metadata -> active" active "$(field tti goalState)"
eq "opencode title check icon -> achieved" achieved "$(field ttd goalState)"
eq "opencode title pause icon (paused) -> stopped" stopped "$(field ttp goalState)"
eq "opencode title blocked icon (blocked) -> stopped" stopped "$(field ttb goalState)"
eq "opencode plain title, null metadata -> none" none "$(field ttn goalState)"
eq "opencode metadata completed (the plugin's word) -> achieved" achieved "$(field toe goalState)"
eq "opencode icon not at the start -> none" none "$(field ttm goalState)"
eq "opencode session outside the /session list, title play icon -> active (GET /session/<id>)" active "$(field told goalState)"
kfix kiro-goal-achieved sess_ka >/dev/null; kfix kiro-goal-active sess_kb >/dev/null; kfix kiro-goal-failed sess_kc >/dev/null
kfix kiro-none sess_kd nosession >/dev/null
touch -t 202601020000 "$KIRO_HOME"/sessions/*/sess_kd/messages.jsonl
addlane kA kiro worker sess_ka %901; addlane kB kiro worker sess_kb %901; addlane kC kiro worker sess_kc %901
addlane kD kiro worker sess_kd %901; addlane kE kiro worker sess_knodir %901
eq "kiro run_start + run_complete(completed) -> achieved" achieved "$(field kA goalState)"
eq "kiro run_start only -> active" active "$(field kB goalState)"
eq "kiro run_complete(failed) -> stopped" stopped "$(field kC goalState)"
eq "kiro no goal markers -> none" none "$(field kD goalState)"
eq "kiro session dir missing -> none (roster fallback)" none "$(field kE goalState)"
eq "kiro stopped-since is the run_complete timestamp" "$(epoch 2026-01-01T10:04:30Z)" "$(field kC goalStoppedAt)"
kfix kiro-goal-paused sess_kp >/dev/null; kfix kiro-goal-resumed sess_kr >/dev/null  # issue #785
addlane kP kiro worker sess_kp %901; addlane kR kiro worker sess_kr %901
eq "kiro paused at its iteration limit (no run_complete) -> stopped" stopped "$(field kP goalState)"
eq "kiro paused stopped-since is the paused row timestamp" "$(epoch 2026-01-01T10:04:40Z)" "$(field kP goalStoppedAt)"
eq "kiro paused then resumed (loop_iteration) -> active" active "$(field kR goalState)"
kfix kiro-goal-paused-input sess_kq >/dev/null; addlane kQ kiro worker sess_kq %901  # issue #785, a real row shape
eq "kiro paused by a step's send_message (node_paused rows, no pause object) -> stopped" stopped "$(field kQ goalState)"
eq "kiro send_message pause stopped-since is the paused row timestamp" "$(epoch 2026-01-01T10:03:21Z)" "$(field kQ goalStoppedAt)"
eq "kiro last activity = session.json lastModifiedAt" "$(epoch 2026-01-01T10:05:00Z)" "$(field kA lastActive)"
t "kiro mtime fallback differs from a session.json lastModifiedAt (control)" test "$(field kD lastActive)" != "$(field kA lastActive)"
eq "kiro mtime fallback is what tick reports" "$(field kD lastActive)" "$(python3 -c 'import os,glob,sys;print(int(os.path.getmtime(glob.glob(sys.argv[1]+"/sessions/*/sess_kd/messages.jsonl")[0])))' "$KIRO_HOME")"
afix agy-goal-achieved "$(uid 61)" >/dev/null; afix agy-goal-active "$(uid 62)" >/dev/null
afix agy-goal-cancelled "$(uid 63)" >/dev/null; afix agy-none "$(uid 64)" >/dev/null
TZ=UTC touch -t 202601020000 "$FLEET_AGY_HOME/antigravity-cli/brain/$(uid 64)/.system_generated/logs/transcript_full.jsonl"
addlane aA agy worker "$(uid 61)" %901; addlane aB agy worker "$(uid 62)" %901; addlane aC agy worker "$(uid 63)" %901
addlane aD agy worker "$(uid 64)" %901; addlane aE agy worker "$(uid 65)" %901
eq "agy /goal then PLANNER_RESPONSE GOAL_COMPLETE -> achieved" achieved "$(field aA goalState)"
eq "agy /goal only (markers quoted in its own metadata) -> active" active "$(field aB goalState)"
eq "agy PLANNER_RESPONSE GOAL_CANCELLED -> stopped" stopped "$(field aC goalState)"
eq "agy no /goal -> none" none "$(field aD goalState)"
eq "agy transcript missing -> none (roster fallback)" none "$(field aE goalState)"
eq "agy stopped-since is the cancelling row's created_at" "$(epoch 2026-01-01T10:01:00Z)" "$(field aC goalStoppedAt)"
eq "agy last activity = transcript mtime" "$(epoch 2026-01-02T00:00:00Z)" "$(field aD lastActive)"
t "agy last activity differs between conversations (control)" test "$(field aD lastActive)" != "$(field aA lastActive)"
eq "claude stopped-since comes from the transcript record timestamp" 1767262200 "$(field cC goalStoppedAt)"
tick_txt=$("$LC" tick)
t "tick table has the header" has "$tick_txt" "NAME"
t "tick table header names every column" bash -c 'for c in NAME CLI ROLE TIER LAST-ACTIVE GOAL UNREAD ACTION; do printf "%s" "$1" | head -1 | grep -q "$c" || exit 1; done' _ "$tick_txt"

# ================================================================ 2. tick ACTION
reset_state
cfix claude-achieved "$(uid 11)"; cfix claude-achieved "$(uid 12)"; cfix claude-achieved "$(uid 13)"; cfix claude-achieved "$(uid 14)"
cfix claude-achieved "$(uid 15)"; cfix claude-achieved "$(uid 16)"; cfix claude-achieved "$(uid 17)"; cfix claude-none "$(uid 18)"
cfix claude-stopped "$(uid 19)"; cfix claude-stopped "$(uid 20)"; cfix claude-stopped "$(uid 21)"; cfix claude-active "$(uid 22)"
addlane wPark claude worker "$(uid 11)" %901
addlane orch claude orchestrator "$(uid 12)" %901
addlane desk claude desk "$(uid 13)" %901
addlane lstn claude listener "$(uid 14)" %901
addlane wNew claude worker "$(uid 15)" %901;   inbox_line wNew 600
addlane wOld claude worker "$(uid 16)" %901;   inbox_line wOld 7200
addlane wRead claude worker "$(uid 17)" %901;  inbox_line wRead 600; printf '1\n' > "$FLEET_STATE/inbox/wRead.cursor"
addlane wNone claude worker "$(uid 18)" %901
addlane wStopTs claude worker "$(uid 19)" %901
addlane wStopNew claude worker "$(uid 20)" %901 "{\"goalStoppedAt\":$(ago 100)}"
addlane wStopOld claude worker "$(uid 21)" %901 "{\"goalStoppedAt\":$(ago 1000)}"
addlane wActive claude worker "$(uid 22)" %901
kfix kiro-goal-achieved sess_t1 >/dev/null; kfix kiro-goal-failed sess_t2 >/dev/null; kfix kiro-goal-active sess_t3 >/dev/null
addlane kPark kiro worker sess_t1 %901; addlane kFail kiro worker sess_t2 %901; addlane kAct kiro worker sess_t3 %901
addlane kOrch kiro orchestrator sess_t1 %901
eq "tick: worker with achieved goal -> park" park "$(field wPark action)"
neq "tick: orchestrator with achieved goal -> not park" park "$(field orch action)"
neq "tick: desk with achieved goal -> not park" park "$(field desk action)"
neq "tick: listener with achieved goal -> not park" park "$(field lstn action)"
eq "tick: unread line 10 min old blocks park" "-" "$(field wNew action)"
eq "tick: control, only a 2 h old unread -> park" park "$(field wOld action)"
eq "tick: young line already read (cursor) -> park" park "$(field wRead action)"
eq "tick: unread counts total/young" "1 1" "$(field wNew unread) $(field wNew unreadYoung)"
eq "tick: goal-less worker -> orchestrator-decides" orchestrator-decides "$(field wNone action)"
eq "tick: stopped 100 s (goalStoppedAt override) -> no park" "-" "$(field wStopNew action)"
eq "tick: stopped 1000 s (goalStoppedAt override) -> park" park "$(field wStopOld action)"
eq "tick: stopped, no override, old transcript timestamp -> park" park "$(field wStopTs action)"
eq "tick: active goal -> no action" "-" "$(field wActive action)"
eq "tick: kiro worker with achieved goal -> park" park "$(field kPark action)"
eq "tick: kiro worker with a failed goal (stopped long ago) -> park" park "$(field kFail action)"
eq "tick: kiro worker with an active goal -> no action" "-" "$(field kAct action)"
neq "tick: kiro orchestrator with achieved goal -> not park" park "$(field kOrch action)"
# a retired-role row: forget only when its pane is dead (%901 is no pane here); a live one is left alone
eq "tick: a dead retired orchestrator row -> forget" forget "$(field orch action)"
pLive=$(mkwin orchLive); addlane orchLive claude orchestrator "$(uid 12)" "$pLive"
eq "tick: control: a retired orchestrator row with a live pane -> -" "-" "$(field orchLive action)"
t "tick text row shows park for wPark" bash -c '"$1" tick | grep "^wPark" | grep -q "park$"' _ "$LC"
before=$(cksum "$FLEET_STATE/roster.json"); ticks >/dev/null; "$LC" tick >/dev/null
eq "tick is read-only (roster unchanged)" "$before" "$(cksum "$FLEET_STATE/roster.json")"

# ---------------------------------------------------------------- tick: chrome tabs line (read-only, fail open)
tabs_txt=$("$LC" tick); rc=$?
eq "tick with Chrome down exits 0" 0 "$rc"
t "tick with Chrome down says unavailable" has "$tabs_txt" "chrome tabs: unavailable"
t "tick with Chrome down still prints the table" has "$tabs_txt" "NAME"
mkdir -p "$T/cdpsrv/json" "$CDP_ARTIFACT_DIR"
python3 -c 'import json,sys
pages=[{"id":"P%d"%i,"type":"page","url":"about:blank"} for i in range(3)]
pages+=[{"id":"B1","type":"browser_ui"},{"id":"W1","type":"service_worker"}]
json.dump(pages,open(sys.argv[1],"w"))' "$T/cdpsrv/json/list"
: > "$CDP_ARTIFACT_DIR/origin-chrome-P0.json"
: > "$CDP_ARTIFACT_DIR/origin-chrome-GONE.json"
CDPPORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
python3 "$HERE/loopback_httpd.py" --port "$CDPPORT" --directory "$T/cdpsrv" >/dev/null 2>&1 &  # no getfqdn at bind (#367)
CDPPID=$!
for _ in $(seq 50); do curl -s -m 1 "http://127.0.0.1:$CDPPORT/json/list" >/dev/null 2>&1 && break; sleep 0.1; done
tabs_txt=$(FLEET_CDP_URL=http://127.0.0.1:$CDPPORT "$LC" tick)
t "tick counts page targets only, agent by origin record" has "$tabs_txt" "chrome tabs: 3 (agent 1, other 2)"
t "tick: no WARN at or under the default 50" hasnt "$tabs_txt" "WARN chrome tabs"
tabs_txt=$(FLEET_CDP_URL=http://127.0.0.1:$CDPPORT FLEET_TAB_WARN=2 "$LC" tick)
t "tick: WARN when tabs > FLEET_TAB_WARN" has "$tabs_txt" "WARN chrome tabs 3 > 2"
t "tick: the tab WARN says to close agent-origin tabs only" has "$tabs_txt" "close only tabs you opened yourself (origin agent); never an unknown-origin tab"
tabs_txt=$(FLEET_CDP_URL=http://127.0.0.1:$CDPPORT FLEET_TAB_WARN=3 "$LC" tick)
t "tick: no WARN when tabs == FLEET_TAB_WARN" hasnt "$tabs_txt" "WARN chrome tabs"
tabs_txt=$(FLEET_CDP_URL=http://127.0.0.1:$CDPPORT CDP_ARTIFACT_DIR=$T/nosuch "$LC" tick)
t "tick: no origin dir -> just the count" bash -c 'printf "%s\n" "$1" | grep -qx "chrome tabs: 3"' _ "$tabs_txt"
tabs_txt=$(env -u FLEET_CDP_URL -u CDP_ENDPOINTS -u CDP_ENDPOINTS_FILE CDP_BASE=http://127.0.0.1:$CDPPORT "$LC" tick)
t "#379 tick counts the tabs at CDP_BASE when FLEET_CDP_URL is unset" has "$tabs_txt" "chrome tabs: 3 (agent 1, other 2)"
j=$(FLEET_CDP_URL=http://127.0.0.1:$CDPPORT "$LC" tick --json)
t "tick --json stays a pure lane list" bash -c 'printf "%s" "$1" | jq -e "type==\"array\"" >/dev/null' _ "$j"
kill "$CDPPID" 2>/dev/null; wait "$CDPPID" 2>/dev/null

# ================================================================ 4. handoff
reset_state
cfix claude-achieved "$(uid 41)"
mkdir -p "$CODEX_HOME/sessions/2026/11/18"
sed 's/CODEX_SID/cx-h/' "$FIX/codex-rollout.jsonl" > "$CODEX_HOME/sessions/2026/11/18/rollout-2026-11-18T10-00-00-cx-h.jsonl"
addlane h1 claude worker "$(uid 41)" %901 "{\"status\":\"parked\"}"
addlane h2 codex worker cx-h %901 "{\"status\":\"parked\"}"
addlane h3 opencode worker ses_oa %901 "{\"status\":\"parked\",\"port\":$OCPORT}"
"$LC" handoff h1 >/dev/null 2>&1; HF=$FLEET_STATE/handoff/h1.md
t "handoff (claude) wrote handoff/NAME.md" test -s "$HF"
eq "handoff (claude) first line is 'Was: h1'" "Was: h1" "$(head -1 "$HF")"
t "handoff (claude) carries the last goal" grep -q 'make the retry loop stop after 3 attempts' "$HF"
t "handoff (claude) carries assistant text" grep -q 'Tests pass, retry cap verified.' "$HF"
t "handoff (claude) lists files touched" grep -q '/work/src/retry.py' "$HF"
"$LC" handoff h2 >/dev/null 2>&1
eq "handoff (codex) first line" "Was: h2" "$(head -1 "$FLEET_STATE/handoff/h2.md")"
t "handoff (codex) goal, assistant text and file" bash -c 'f=$1; grep -q "Port the parser" "$f" && grep -q "Parser ported" "$f" && grep -q "src/parser.py" "$f"' _ "$FLEET_STATE/handoff/h2.md"
"$LC" handoff h3 >/dev/null 2>&1
eq "handoff (opencode) first line" "Was: h3" "$(head -1 "$FLEET_STATE/handoff/h3.md")"
t "handoff (opencode) goal, assistant text and file" bash -c 'f=$1; grep -q "Add dark mode" "$f" && grep -q "Dark mode added" "$f" && grep -q "/work/ui.css" "$f"' _ "$FLEET_STATE/handoff/h3.md"
addlane h4 kiro worker sess_kh %901 '{"status":"parked"}'
kfix kiro-goal-achieved sess_kh >/dev/null
"$LC" handoff h4 >/dev/null 2>&1
eq "handoff (kiro) first line" "Was: h4" "$(head -1 "$FLEET_STATE/handoff/h4.md")"
t "handoff (kiro) goal and assistant text" bash -c 'f=$1; grep -q "rename the widget module to gadget" "$f" && grep -q "Renamed widget to gadget" "$f"' _ "$FLEET_STATE/handoff/h4.md"
t "handoff (kiro) leaves workflow markers out" bash -c '! grep -q "_kiro/workflow" "$1"' _ "$FLEET_STATE/handoff/h4.md"
addlane h5 kiro worker sess_kh5 %901 '{"status":"parked"}'
kfix kiro-none sess_kh5 >/dev/null
"$LC" handoff h5 >/dev/null 2>&1
t "handoff (kiro, list content blocks) carries the assistant text" grep -q "Hello from the fixture." "$FLEET_STATE/handoff/h5.md"
addlane h6 kiro worker sess_missing %901 '{"status":"parked"}'
out=$("$LC" handoff h6 2>&1); rc=$?
t "handoff (kiro) with no session dir fails loud" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "^FAIL"' _ "$rc" "$out"
addlane h7 agy worker "$(uid 71)" %901 '{"status":"parked"}'
afix agy-goal-achieved "$(uid 71)" >/dev/null
"$LC" handoff h7 >/dev/null 2>&1
eq "handoff (agy) first line" "Was: h7" "$(head -1 "$FLEET_STATE/handoff/h7.md")"
t "handoff (agy) goal is the /goal text without the command" bash -c 'grep -qx "rename the widget module to gadget and stop after 5 turns" "$1"' _ "$FLEET_STATE/handoff/h7.md"
t "handoff (agy) assistant text without the GOAL_COMPLETE marker" bash -c 'grep -q "Renamed widget to gadget" "$1" && ! grep -q "GOAL_COMPLETE" "$1"' _ "$FLEET_STATE/handoff/h7.md"
t "handoff (agy) lists written and edited files, not read ones" bash -c 'grep -q /work/src/gadget.py "$1" && grep -q /work/src/app.py "$1" && ! grep -q /work/src/widget.py "$1"' _ "$FLEET_STATE/handoff/h7.md"
addlane h8 agy worker "$(uid 72)" %901 '{"status":"parked"}'
afix agy-none "$(uid 72)" >/dev/null
"$LC" handoff h8 >/dev/null 2>&1
t "handoff (agy) user requests kept, fleet wake pointers dropped" bash -c 'grep -q "Say hello." "$1" && ! grep -q "run peer_inbox to read it" "$1"' _ "$FLEET_STATE/handoff/h8.md"
addlane h9 agy worker "$(uid 73)" %901 '{"status":"parked"}'
out=$("$LC" handoff h9 2>&1); rc=$?
t "handoff (agy) with no transcript fails loud" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "^FAIL"' _ "$rc" "$out"
out=$("$LC" handoff nosuch 2>&1); rc=$?
t "handoff of an unknown lane fails loud" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "^FAIL"' _ "$rc" "$out"

# ================================================================ 5. reopen
reset_state
cat > "$T/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/fakefleet"
export FLEET_BIN=$T/fakefleet
cfix claude-achieved "$(uid 51)"
addlane rc claude worker "$(uid 51)" %901 '{"status":"parked"}'
addlane rx codex route cx-r %901 '{"status":"parked"}'
addlane ro opencode worker ses_oa %901 '{"status":"done","model":null}'
rlpane=$(mkwin rl)   # a live pane: reopen must refuse it
addlane rl claude worker "$(uid 51)" "$rlpane" '{"status":"live"}'
addlane rs claude worker "$(uid 51)" %999 '{"status":"live"}'   # issue #129: fleet stop left the row live, pane gone
"$LC" reopen rc >/dev/null 2>&1
# issue #147: these are legacy rows (no modelSource) on claude's mode-off model (opus), so reopen passes no --model and
# fleet launch resolves it again; the codex, kiro and agy rows' opus differs from their (empty) lookup and is kept
eq "reopen claude runs fleet launch ... resume <id>" "launch --cli claude --role worker --dir $W --keep-tools all rc resume $(uid 51)" "$(tail -1 "$T/fake.log")"
# issue #4: the --env set of the lane's last launch record is passed again on reopen, resume and --fresh
# issue #1024: as --saved-env, never the values on a command line (test_mcp_env_argv.sh checks that the launch has them)
addlane re claude worker "$(uid 52)" %901 '{"status":"parked"}'
mkdir -p "$FLEET_STATE/launch" "$FLEET_STATE/handoff"
printf '%s\n' '{"name":"re","env":{"A":"1","B":"x y"}}' > "$FLEET_STATE/launch/re.launch.json"
"$LC" reopen re >/dev/null 2>&1
eq "reopen passes the stored --env set (resume)" "launch --cli claude --role worker --dir $W --keep-tools all --saved-env re resume $(uid 52)" "$(tail -1 "$T/fake.log")"
printf 'Was: re\n' > "$FLEET_STATE/handoff/re.md"
addlane re claude worker "$(uid 52)" %901 '{"status":"parked"}'   # the reopen above flipped it to live
"$LC" reopen re --fresh >/dev/null 2>&1
eq "reopen --fresh passes the stored --env set" "launch --cli claude --role worker --dir $W --keep-tools all --saved-env re prompt $FLEET_STATE/handoff/re.md" "$(tail -1 "$T/fake.log")"
"$LC" reopen rx >/dev/null 2>&1
eq "reopen codex keeps the role and resumes the thread" "launch --cli codex --model opus --role route --dir $W --keep-tools all rx resume cx-r" "$(tail -1 "$T/fake.log")"
addlane rk kiro worker sess_rk %901 '{"status":"parked"}'
"$LC" reopen rk >/dev/null 2>&1
eq "reopen kiro resumes the session id through fleet launch" "launch --cli kiro --model opus --role worker --dir $W --keep-tools all rk resume sess_rk" "$(tail -1 "$T/fake.log")"
eq "reopen kiro flips the roster status to live" live "$(jq -r .rk.status "$FLEET_STATE/roster.json")"
addlane ra agy worker "$(uid 74)" %901 '{"status":"parked"}'
"$LC" reopen ra >/dev/null 2>&1
eq "reopen agy resumes the conversation id through fleet launch" "launch --cli agy --model opus --role worker --dir $W --keep-tools all ra resume $(uid 74)" "$(tail -1 "$T/fake.log")"
"$LC" reopen ro >/dev/null 2>&1
eq "reopen opencode (status done, model null: no --model) resumes the ses_ id" "launch --cli opencode --role worker --dir $W --keep-tools all ro resume ses_oa" "$(tail -1 "$T/fake.log")"
eq "reopen flips the roster status to live" live "$(jq -r .rc.status "$FLEET_STATE/roster.json")"
n=$(wc -l < "$T/fake.log" | tr -d ' ')
out=$("$LC" reopen rl 2>&1); rc=$?
t "reopen refuses a live lane and launches nothing" bash -c '[ "$1" != 0 ] && [ "$2" = "$3" ]' _ "$rc" "$n" "$(wc -l < "$T/fake.log" | tr -d ' ')"
t "#129 the refusal names a live pane" bash -c 'printf "%s" "$1" | grep -q "its pane is alive"' _ "$out"
out=$("$LC" reopen rs 2>&1); rc=$?
eq "#129 reopen of a stopped lane (live row, pane gone) exits 0" 0 "$rc"
eq "#129 reopen of a stopped lane resumes its session id" "launch --cli claude --role worker --dir $W --keep-tools all rs resume $(uid 51)" "$(tail -1 "$T/fake.log")"
eq "#129 reopen of a stopped lane keeps the row live" live "$(jq -r .rs.status "$FLEET_STATE/roster.json")"
addlane ry claude worker "$(uid 51)" %999 '{"status":"archived"}'
n=$(wc -l < "$T/fake.log" | tr -d ' ')
out=$("$LC" reopen ry 2>&1); rc=$?
t "#129 an archived lane is still refused" bash -c '[ "$1" != 0 ] && [ "$2" = "$3" ]' _ "$rc" "$n" "$(wc -l < "$T/fake.log" | tr -d ' ')"
# issue #64: a message-driven reopen (--for-message) works for any sender role while a fresh message waits unread;
# a manual reopen stays ROUTE-only, and the launch it runs never carries the sender's role
printf '%s\n' '#!/usr/bin/env bash' "printf '%s role=%s\\n' \"\$*\" \"\${FLEET_ROLE:-}\" >> '$T/fake.log'" > "$T/fakefleet"
addlane rm claude worker "$(uid 51)" %901 '{"status":"parked"}'
n=$(wc -l < "$T/fake.log" | tr -d ' ')
out=$(FLEET_ROLE=decide "$LC" reopen rm 2>&1); rc=$?
t "#64 manual reopen by role decide is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role decide can.t reopen"' _ "$rc" "$out"
out=$(FLEET_ROLE=decide "$LC" reopen rm --for-message 2>&1); rc=$?
t "#64 --for-message with no waiting message is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "no unread message"' _ "$rc" "$out"
mkdir -p "$FLEET_STATE/inbox"
printf '{"id":"m1","at":"%s","from":"DECIDE","to":"rm","text":"[answer Q1] a"}\n' "$(date -u -v-2H +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '-2 hour' +%Y-%m-%dT%H:%M:%SZ)" > "$FLEET_STATE/inbox/rm.jsonl"
out=$(FLEET_ROLE=decide "$LC" reopen rm --for-message 2>&1); rc=$?
t "#64 an old unread message does not open the gate" bash -c '[ "$1" != 0 ]' _ "$rc"
eq "#64 refused reopens launched nothing" "$n" "$(wc -l < "$T/fake.log" | tr -d ' ')"
printf '{"id":"m2","at":"%s","from":"DECIDE","to":"rm","text":"[answer Q2] b"}\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$FLEET_STATE/inbox/rm.jsonl"
out=$(FLEET_ROLE=decide FLEET_NAME=DECIDE "$LC" reopen rm --for-message 2>&1); rc=$?
eq "#64 reopen for a fresh message from role decide succeeds" 0 "$rc"
eq "#64 its launch runs without the sender's role" "launch --cli claude --role worker --dir $W --keep-tools all rm resume $(uid 51) role=" "$(tail -1 "$T/fake.log")"
eq "#64 the lane is live again" live "$(jq -r .rm.status "$FLEET_STATE/roster.json")"
addlane rm claude worker "$(uid 51)" %901 '{"status":"parked"}'
printf '1\n' > "$FLEET_STATE/inbox/rm.cursor"; printf '2\n' > "$FLEET_STATE/inbox/rm.cursor"
out=$(FLEET_ROLE=decide "$LC" reopen rm --for-message 2>&1); rc=$?
t "#64 a message already read does not open the gate" bash -c '[ "$1" != 0 ]' _ "$rc"
out=$(FLEET_ROLE=decide bash "$HERE/../bin/fleet" reopen rm 2>&1); rc=$?
t "#64 bin/fleet still guards a manual reopen" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role decide can.t reopen"' _ "$rc" "$out"
printf '%s\n' '#!/usr/bin/env bash' "printf '%s\\n' \"\$*\" >> '$T/fake.log'" 'exit 0' > "$T/fakefleet"
addlane rw claude worker "$(uid 51)" %901 '{"status":"parked","keepTools":"Workflow","blockedTools":"ScheduleWakeup,ReportFindings"}'
"$LC" reopen rw >/dev/null 2>&1
eq "reopen keeps a lane's recorded keepTools" "launch --cli claude --role worker --dir $W --keep-tools Workflow rw resume $(uid 51)" "$(tail -1 "$T/fake.log")"
addlane rb claude worker "$(uid 51)" %901 '{"status":"parked","keepTools":"","blockedTools":"Workflow,ScheduleWakeup,ReportFindings"}'
"$LC" reopen rb >/dev/null 2>&1
eq "reopen of a lane launched with the full worker block passes no --keep-tools" "launch --cli claude --role worker --dir $W rb resume $(uid 51)" "$(tail -1 "$T/fake.log")"
roster_set() { jq --arg n "$1" '.[$n].status="parked"' "$FLEET_STATE/roster.json" > "$T/r.tmp" && mv "$T/r.tmp" "$FLEET_STATE/roster.json"; }
roster_set rc
rm -f "$FLEET_STATE/handoff/rc.md"
"$LC" reopen rc --fresh >/dev/null 2>&1
eq "reopen --fresh launches with prompt <handoff file>" "launch --cli claude --role worker --dir $W --keep-tools all rc prompt $FLEET_STATE/handoff/rc.md" "$(tail -1 "$T/fake.log")"
eq "reopen --fresh generated the missing handoff (Was: rc)" "Was: rc" "$(head -1 "$FLEET_STATE/handoff/rc.md" 2>/dev/null)"
roster_set rc
out=$(FLEET_ROLE=desk "$LC" reopen rc 2>&1); rc=$?
t "role guard: a desk cannot reopen" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role desk can.t reopen"' _ "$rc" "$out"
unset FLEET_BIN

# ================================================================ 6. cleanup
reset_state
cfix claude-achieved "$(uid 61)"; cfix claude-none "$(uid 62)"
p1=$(mkwin live1); addlane live1 claude worker "$(uid 61)" "$p1"
p2=$(mkwin quiet1 "python3 $HERE/stubs/compactor claude $FLEET_CLAUDE_HOME/projects/slug/$(uid 62).jsonl"); addlane quiet1 claude worker "$(uid 62)" "$p2"
p3=$(mkwin deskl); addlane deskl claude decide "$(uid 62)" "$p3"
addlane ghost claude worker "$(uid 61)" %9999
mkwin stray >/dev/null
pL=$(mkwin oldlisten); tm set-option -p -t "$pL" @fleet-listener 1   # retired tag (pre-four-desks fleet listen): no longer skipped
pW=$(mkwin WATCH); tm set-option -p -t "$pW" @fleet-desk watch      # new tag (fleet listen, fleet desks up)
mkdir -p "$FLEET_STATE/launch"
printf '#!/usr/bin/env bash\nsleep 300\n:\n' > "$FLEET_STATE/launch/ghost.sh"
bash "$FLEET_STATE/launch/ghost.sh" >/dev/null 2>&1 &
GPID=$!
# issue #304: a second fleet on the same box with a same-named lane: its wrapper and its claude are never this fleet's orphans
OS=$T/otherfleet; mkdir -p "$OS/launch"
cp "$FLEET_STATE/launch/ghost.sh" "$OS/launch/ghost.sh"
bash "$OS/launch/ghost.sh" >/dev/null 2>&1 &
OPID=$!
# each process runs under a wrapper in its own fleet's launch/ dir that exports that fleet's FLEET_STATE, as the real
# lane wrapper does (issue #330: without the export the other fleet's processes inherited this suite's FLEET_STATE, and
# where the OS shows a process's env (Linux, CI macOS) the kit rightly took them for ours)
for st in "$OS" "$FLEET_STATE"; do
  printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q\n"$@" &\nwait\n' "$st" > "$st/launch/run.sh"
done
inwrap() { # STATE CMD... -> pid of CMD, a child of STATE/launch/run.sh
  local st=$1 w c i; shift
  bash "$st/launch/run.sh" "$@" >/dev/null 2>&1 &
  w=$!
  for i in 1 2 3 4 5 6 7 8 9 10; do c=$(pgrep -P "$w" | head -1); [ -n "$c" ] && break; sleep 0.2; done
  echo "$c"
}
OCPID=$(inwrap "$OS" bash -c 'exec -a claude sh -c "sleep 300; :" -n ghost')
# and this fleet's own wrapper started through a symlinked state path still counts as ours
ln -s "$FLEET_STATE" "$T/statelink"
bash "$T/statelink/launch/ghost.sh" >/dev/null 2>&1 &
LPID=$!
# a name held only through <claude home>/sessions/<pid>.json (issue #5): ours is an orphan, the other fleet's is not
SPID=$(inwrap "$FLEET_STATE" sleep 300)
OSPID=$(inwrap "$OS" sleep 300)
# issue #330: one other-fleet holder with FLEET_STATE stripped from its own env, so only the ancestor wrapper can tell
# the fleets apart, on every OS (the path a host that hides process env always takes)
OAPID=$(inwrap "$OS" env -u FLEET_STATE sleep 300)
mkdir -p "$FLEET_CLAUDE_HOME/sessions"
printf '{"pid":%s,"name":"ghost"}\n' "$SPID" > "$FLEET_CLAUDE_HOME/sessions/$SPID.json"
printf '{"pid":%s,"name":"ghost"}\n' "$OSPID" > "$FLEET_CLAUDE_HOME/sessions/$OSPID.json"
printf '{"pid":%s,"name":"ghost"}\n' "$OAPID" > "$FLEET_CLAUDE_HOME/sessions/$OAPID.json"
# issue #290: wait for each process's argv to show what cleanup matches on, then cross the 1 s quiet threshold with a
# clock 5 s ahead (FLEET_NOW) instead of sleeping past it
argv_has() { local i; for i in $(seq 100); do ps -p "$1" -o args= 2>/dev/null | grep -qF -- "$2" && return 0; sleep 0.05; done; return 1; }
argv_has "$GPID" "launch/ghost.sh"; argv_has "$OPID" "launch/ghost.sh"; argv_has "$LPID" "statelink/launch/ghost.sh"
argv_has "$OCPID" "-n ghost"; argv_has "$SPID" "sleep 300"; argv_has "$OSPID" "sleep 300"; argv_has "$OAPID" "sleep 300"
# cleanup --apply parks quiet1 with a compact, typed only into a drawn prompt: wait for the stub's "> " row
for _ in $(seq 100); do tm capture-pane -p -t "$p2" | grep -Eq '^> ?$' && break; sleep 0.05; done
LATER=$(( $(date +%s) + 5 ))
snap() { (cd "$FLEET_STATE" && find . -type f | sort | while read -r f; do cksum "$f"; done); tm list-windows -t "$FLEET_TMUX_SESSION" -F '#{window_name}' | sort; }
before=$(snap)
dry=$(FLEET_NOW=$LATER FLEET_QUIET_SECS=1 "$LC" cleanup 2>&1)
t "cleanup dry run lists the orphan tmux window" has "$dry" "ORPHAN-WINDOW stray"
t "cleanup dry run lists the roster entry whose pane is gone" has "$dry" "DEAD-LANE ghost pane=%9999"
t "cleanup dry run lists a goal-less worker quiet beyond the threshold" has "$dry" "QUIET quiet1"
t "cleanup dry run lists a cli process whose argv names a pane-less lane" has "$dry" "ORPHAN-PROC pid=$GPID lane=ghost"
t "cleanup dry run lists this fleet's wrapper started through a symlinked state path (#304)" has "$dry" "ORPHAN-PROC pid=$LPID lane=ghost"
t "cleanup dry run: another fleet's same-named lane wrapper is not an orphan (#304)" hasnt "$dry" "ORPHAN-PROC pid=$OPID "
t "cleanup dry run: another fleet's same-named claude is not an orphan (#304)" hasnt "$dry" "ORPHAN-PROC pid=$OCPID "
t "cleanup dry run lists this fleet's process named ghost by a session file" has "$dry" "ORPHAN-PROC pid=$SPID lane=ghost"
t "cleanup dry run: another fleet's process named ghost by a session file is not an orphan (#304)" hasnt "$dry" "ORPHAN-PROC pid=$OSPID "
t "cleanup dry run: another fleet's holder with no FLEET_STATE env is told apart by its ancestor wrapper (#330)" hasnt "$dry" "ORPHAN-PROC pid=$OAPID "
t "cleanup dry run: control, a healthy lane is not reported" hasnt "$dry" "live1"
t "cleanup dry run: control, a quiet desk is never reported" hasnt "$dry" "deskl"
t "cleanup dry run: control, the home window is not an orphan" hasnt "$dry" "ORPHAN-WINDOW home"
t "cleanup dry run: a window whose only pane has the retired @fleet-listener tag is an orphan" has "$dry" "ORPHAN-WINDOW oldlisten"
t "cleanup dry run: a window with an @fleet-desk pane is not an orphan" hasnt "$dry" "ORPHAN-WINDOW WATCH"
eq "cleanup dry run writes nothing (state files and windows unchanged)" "$before" "$(snap)"
t "cleanup dry run created no archive" test ! -d "$FLEET_STATE/archive"
cp "$FLEET_STATE/roster.json" "$T/roster.before"
FLEET_NOW=$LATER FLEET_QUIET_SECS=1 "$LC" cleanup --apply >/dev/null 2>&1
ARC=$(ls "$FLEET_STATE"/archive/roster-*.json 2>/dev/null | head -1)
t "cleanup --apply archived the roster" test -s "${ARC:-/nonexistent}"
t "cleanup archive is the pre-apply roster (dead entry still live in it)" bash -c 'cmp -s "$1" "$2" && [ "$(jq -r ".ghost.status // \"live\"" "$2")" = live ]' _ "$T/roster.before" "${ARC:-/nonexistent}"
eq "cleanup --apply marked the dead entry parked" parked "$(jq -r .ghost.status "$FLEET_STATE/roster.json")"
t "cleanup --apply recorded parkedAt for it" test -n "$(jq -r '.ghost.parkedAt // empty' "$FLEET_STATE/roster.json")"
eq "cleanup --apply parked the quiet goal-less worker" parked "$(jq -r .quiet1.status "$FLEET_STATE/roster.json")"
t "cleanup --apply closed the quiet worker's window" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$p2"
eq "cleanup --apply left the healthy lane live" live "$(jq -r '.live1.status // "live"' "$FLEET_STATE/roster.json")"
t "cleanup --apply left the desk lane's window" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$p3"
t "cleanup --apply without --kill-orphans keeps the orphan window" bash -c 'tmux -L "$1" list-windows -t "$2" -F "#{window_name}" | grep -qx stray' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
t "cleanup --apply without --kill-orphans keeps the orphan process" kill -0 "$GPID"
"$LC" cleanup --apply --kill-orphans >/dev/null 2>&1
t "cleanup --apply --kill-orphans kills the orphan window" bash -c '! tmux -L "$1" list-windows -t "$2" -F "#{window_name}" | grep -qx stray' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
for _ in $(seq 100); do kill -0 "$GPID" 2>/dev/null || break; sleep 0.05; done  # bounded wait for the kill to land
t "cleanup --apply --kill-orphans kills the orphan process" bash -c '! kill -0 "$1" 2>/dev/null' _ "$GPID"
t "cleanup --apply --kill-orphans kills this fleet's wrapper started through a symlinked state path (#304)" bash -c '! kill -0 "$1" 2>/dev/null' _ "$LPID"
t "cleanup --apply --kill-orphans leaves another fleet's same-named lane wrapper alive (#304)" kill -0 "$OPID"
t "cleanup --apply --kill-orphans leaves another fleet's same-named claude alive (#304)" kill -0 "$OCPID"
t "cleanup --apply --kill-orphans leaves another fleet's session-file holder alive (#304)" kill -0 "$OSPID"
t "cleanup --apply --kill-orphans leaves another fleet's env-less holder alive (#330)" kill -0 "$OAPID"
out=$(FLEET_ROLE=listener "$LC" cleanup --apply 2>&1); rc=$?
t "role guard: a listener cannot cleanup --apply" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role listener can.t cleanup"' _ "$rc" "$out"
kill "$GPID" "$OPID" "$OCPID" "$LPID" "$SPID" "$OSPID" "$OAPID" 2>/dev/null
pkill -f "${OS:?}/launch/run.sh" 2>/dev/null; pkill -f "${FLEET_STATE:?}/launch/run.sh" 2>/dev/null  # :? (#646): never an empty prefix

# ---- cleanup (7) STALE (#97): finished worker rows whose pane is gone and that went quiet are forgotten
reset_state
cfix claude-achieved "$(uid 71)"; cfix claude-active "$(uid 72)"; cfix claude-achieved "$(uid 73)"; cfix claude-achieved "$(uid 74)"; cfix claude-achieved "$(uid 75)"
OLD=$(iso_ago 200000); NEW=$(iso_ago 600)
addlane stale1 claude worker "$(uid 71)" %9998 "{\"status\":\"parked\",\"lastActive\":\"$OLD\"}"
addlane fresh1 claude worker "$(uid 73)" %9997 "{\"status\":\"parked\",\"lastActive\":\"$NEW\"}"
addlane running1 claude worker "$(uid 72)" %9996 "{\"status\":\"parked\",\"lastActive\":\"$OLD\"}"
addlane deskold claude decide "$(uid 74)" %9995 "{\"status\":\"parked\",\"lastActive\":\"$OLD\"}"
ps1=$(mkwin live2); addlane live2 claude worker "$(uid 75)" "$ps1" "{\"lastActive\":\"$OLD\"}"
mkdir -p "$FLEET_STATE/inbox"; : > "$FLEET_STATE/inbox/stale1.jsonl"
cp "$FLEET_STATE/roster.json" "$T/roster.stale.before"
dry=$("$LC" cleanup 2>&1)
t "cleanup (7) dry run lists the stale parked worker" has "$dry" "STALE stale1 status=parked"
t "cleanup (7) control: a fresh parked worker is not listed" hasnt "$dry" "STALE fresh1"
t "cleanup (7) control: a parked worker whose goal is still running is not listed" hasnt "$dry" "STALE running1"
t "cleanup (7) control: a parked desk is never listed" hasnt "$dry" "STALE deskold"
t "cleanup (7) control: a live lane is not listed" hasnt "$dry" "STALE live2"
t "cleanup (7) dry run leaves the roster byte-identical" cmp -s "$T/roster.stale.before" "$FLEET_STATE/roster.json"
t "cleanup (7) dry run created no archive" test ! -d "$FLEET_STATE/archive"
out7=$("$LC" cleanup --apply 2>&1); rc7=$?
# issue #860: keep the apply's output and rc, so a failure names its cause instead of only its missing effects
eq "cleanup (7) --apply exits 0" 0 "$rc7" || true
if [ "$rc7" != 0 ] || jq -e '.stale1' "$FLEET_STATE/roster.json" >/dev/null 2>&1; then printf '%s\n' "$out7" | sed 's/^/  cleanup (7) --apply said: /'; fi
eq "cleanup (7) --apply forgot the stale row" null "$(jq -r '.stale1 // "null"' "$FLEET_STATE/roster.json")"
eq "cleanup (7) --apply kept every other row" "deskold fresh1 live2 running1" "$(jq -r 'keys|join(" ")' "$FLEET_STATE/roster.json")"
t "cleanup (7) --apply left an archived roster copy that still holds the row" bash -c 'jq -e ".stale1" "$(ls "$1"/archive/roster-*.json | head -1)" >/dev/null' _ "$FLEET_STATE"
t "cleanup (7) --apply archived the forgotten row like fleet forget" bash -c 'ls "$1"/archive/forgotten/stale1-*/roster-entry.json >/dev/null' _ "$FLEET_STATE"

# ---- exact session targeting: a session whose name only STARTS with the fleet session name is never touched
tm new-session -d -s "nosuch-$$decoy" -n prefixwin "sleep 300"
t "control: an unpinned tmux target prefix-matches the decoy session" bash -c 'tmux -L "$1" list-panes -s -t "nosuch-$2" -F "#W" 2>/dev/null | grep -qx prefixwin' _ "$FLEET_TMUX_SOCKET" "$$"
dry=$(FLEET_TMUX_SESSION=nosuch-$$ "$LC" cleanup --apply --kill-orphans 2>&1)
t "cleanup with a missing session does not report a prefix-matching session's window" bash -c '! printf "%s" "$1" | grep -q prefixwin' _ "$dry"
t "cleanup with a missing session does not kill a prefix-matching session's window" bash -c 'tmux -L "$1" list-windows -t "=nosuch-$2decoy" -F "#W" | grep -qx prefixwin' _ "$FLEET_TMUX_SOCKET" "$$"
tm kill-session -t "=nosuch-$$decoy" 2>/dev/null


echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
