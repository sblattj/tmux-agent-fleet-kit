#!/usr/bin/env bash
# Tests for bin/fleet-lifecycle park: claude, codex and opencode lanes, the kill fallback and the role guard. Private tmux server, temp state/claude/codex/kiro homes, fake fleet binary.
# Never touches the default tmux server, ~/.claude, ~/.codex or ~/.kiro. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
LC=$HERE/../bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/lctest.XXXXXX")
export FLEET_TMUX_SOCKET=lctest-$$
export FLEET_SIDE_WATCH_SPAWN=0  # park/cleanup checks drive sides.jsonl themselves; the watcher has its own suite
export FLEET_TMUX_SESSION=lcs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN
# issue #290: park's two C-c and its compact-record reads 0.1 s apart, not 1 s (the stubs need no gap)
export FLEET_PARK_CC_GAP=0.1 FLEET_COMPACT_POLL=0.1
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

# ================================================================ 3. park
reset_state
cfix claude-achieved "$(uid 31)"
CF=$FLEET_CLAUDE_HOME/projects/slug/$(uid 31).jsonl
pane=$(mkwin pk "python3 $HERE/stubs/compactor claude $CF")
addlane pk claude worker "$(uid 31)" "$pane"
t "park setup: stub window is alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
out=$("$LC" park pk 2>&1); rc=$?
eq "park exits 0" 0 "$rc"
t "park killed the stub window" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "park sets status parked" parked "$(jq -r .pk.status "$FLEET_STATE/roster.json")"
t "park records parkedAt" test -n "$(jq -r '.pk.parkedAt // empty' "$FLEET_STATE/roster.json")"
t "park records a resume command with the session id" has "$(jq -r .pk.resume "$FLEET_STATE/roster.json")" "--resume $(uid 31)"
eq "park records goalState" achieved "$(jq -r .pk.goalState "$FLEET_STATE/roster.json")"
t "park prints OK" has "$out" "OK parked pk"
t "park typed /compact into the lane" grep -qx /compact "$CF.typed"
t "park waited for the compact record (transcript has compact_boundary)" grep -q compact_boundary "$CF"
t "park says it compacted" has "$out" "OK compacted pk"
t "park records compactedAt" test -n "$(jq -r '.pk.compactedAt // empty' "$FLEET_STATE/roster.json")"
t "compact finished before the park was recorded (boundary ts <= compactedAt <= parkedAt)" python3 -c '
import json,sys
b=[json.loads(l) for l in open(sys.argv[1]) if "compact_boundary" in l][-1]["timestamp"]
e=json.load(open(sys.argv[2]))["pk"]
assert b <= e["compactedAt"] <= e["parkedAt"], (b, e)' "$CF" "$FLEET_STATE/roster.json"
t "issue #349: a finished park leaves no parking signal" test ! -e "$FLEET_STATE/parking/pk"
# a lane that never compacts: park refuses, the pane stays, status unchanged
cfix claude-achieved "$(uid 32)"
CF2=$FLEET_CLAUDE_HOME/projects/slug/$(uid 32).jsonl
pane=$(mkwin nc "python3 $HERE/stubs/compactor never $CF2")
addlane nc claude worker "$(uid 32)" "$pane"
lane_parking() { python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh; sys.exit(0 if fleet_mesh.lane_parking(sys.argv[2]) else 1)' "$HERE/../lib" "$1"; }
FLEET_COMPACT_WAIT=3 "$LC" park nc > "$T/nc.out" 2>&1 & ncpid=$!
seen=1; for _ in $(seq 1 50); do if lane_parking nc; then seen=0; break; fi; sleep 0.05; done
t "issue #349: a park waiting on its /compact holds a live parking signal" test "$seen" = 0
wait "$ncpid"; rc=$?; out=$(cat "$T/nc.out")
lane_parking nc; held=$?
eq "issue #349: a refused park's signal names a dead pid, so it holds nothing" 1 "$held"
t "park refuses when the compact is never confirmed" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "compact of nc not confirmed"' _ "$rc" "$out"
t "refused park left the pane alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "refused park left the status unparked" live "$(jq -r '.nc.status // "live"' "$FLEET_STATE/roster.json")"
out=$("$LC" park nc --no-compact 2>&1); rc=$?
eq "park --no-compact parks it" parked "$(jq -r .nc.status "$FLEET_STATE/roster.json")"
t "park --no-compact records no compactedAt" test -z "$(jq -r '.nc.compactedAt // empty' "$FLEET_STATE/roster.json")"
eq "park --no-compact typed /compact once only (from the refused run)" 1 "$(grep -cx /compact "$CF2.typed")"
# someone is typing in the lane's box: park never splices /compact into it (Q158), refuses, and leaves the text
cfix claude-achieved "$(uid 34)"
CF3=$FLEET_CLAUDE_HOME/projects/slug/$(uid 34).jsonl
pane=$(mkwin ty "python3 $HERE/stubs/compactor claude $CF3")
addlane ty claude worker "$(uid 34)" "$pane"
poll_box() { for _ in $(seq 1 50); do tm capture-pane -p -t "$pane" | grep -Eq "^> ?$1\$" && return 0; sleep 0.1; done; return 1; }
t "typed-box setup: stub prompt drawn" poll_box ""
tm send-keys -t "$pane" -l "good morni"
t "typed-box setup: the human's text shows" poll_box "good morni"
out=$("$LC" park ty 2>&1); rc=$?
t "park refuses while the box holds typed text" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "can.t type /compact into ty (busy"' _ "$rc" "$out"
t "refused park typed nothing into the box" poll_box "good morni"
t "refused park submitted nothing" test ! -s "$CF3.typed"
eq "refused park left ty unparked" live "$(jq -r '.ty.status // "live"' "$FLEET_STATE/roster.json")"
tm send-keys -t "$pane" C-u
out=$("$LC" park ty 2>&1); rc=$?
eq "control: with the box cleared, park compacts and parks" "0 parked" "$rc $(jq -r .ty.status "$FLEET_STATE/roster.json")"
t "control: the cleared box got /compact" grep -qx /compact "$CF3.typed"
# transcript missing: refuse rather than park blind
pane=$(mkwin nt "python3 $HERE/stubs/compactor never $T/nt")
addlane nt claude worker "$(uid 33)" "$pane"
out=$("$LC" park nt 2>&1); rc=$?
t "park refuses when the transcript can't be found" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "transcript of nt"' _ "$rc" "$out"
t "park with no transcript typed nothing" test ! -e "$T/nt.typed"
# issue #359: the lane's live Claude now runs another session id than the roster's (Claude's 'Copy to <account> and
# continue'). The /compact lands in the new session, so the roster's old transcript never shows it: park used to wait
# out the whole compact bound with nothing on screen. It refuses at once instead, names both ids and --no-compact.
cfix claude-achieved "$(uid 35)"
cfix claude-achieved "$(uid 36)"
CFOLD=$FLEET_CLAUDE_HOME/projects/slug/$(uid 35).jsonl
CFNEW=$FLEET_CLAUDE_HOME/projects/slug/$(uid 36).jsonl
pane=$(mkwin sw "python3 $HERE/stubs/compactor claude $CFNEW")
swpid=$(tm display-message -p -t "$pane" '#{pane_pid}')
mkdir -p "$FLEET_CLAUDE_HOME/sessions"
printf '{"pid": %s, "sessionId": "%s"}\n' "$swpid" "$(uid 36)" > "$FLEET_CLAUDE_HOME/sessions/$swpid.json"
addlane sw claude worker "$(uid 35)" "$pane" "{\"pid\": $swpid}"
s0=$(date +%s)
out=$(FLEET_COMPACT_WAIT=8 "$LC" park sw 2>&1); rc=$?
s1=$(date +%s)
t "issue #359: park refuses a lane whose Claude runs another session (exit != 0)" test "$rc" != 0
t "issue #359: the refusal names the session change and both ids" bash -c 'printf "%s" "$1" | grep -q "session changed" && printf "%s" "$1" | grep -q "$2" && printf "%s" "$1" | grep -q "$3"' _ "$out" "$(uid 36)" "$(uid 35)"
t "issue #359: the refusal suggests --no-compact" has "$out" "fleet park sw --no-compact"
t "issue #359: the refusal comes at once, not after the compact bound ($((s1 - s0))s)" test $((s1 - s0)) -lt 5
t "issue #359: refused park typed no /compact" test ! -s "$CFNEW.typed"
t "issue #359: refused park left the pane alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "issue #359: refused park left sw unparked" live "$(jq -r '.sw.status // "live"' "$FLEET_STATE/roster.json")"
t "issue #359: refused park leaves no parking signal holding" bash -c '! [ -e "$1" ] || ! kill -0 "$(cat "$1" 2>/dev/null)" 2>/dev/null' _ "$FLEET_STATE/parking/sw"
out=$("$LC" park sw --no-compact 2>&1); rc=$?
eq "issue #359: control: park --no-compact parks the swapped lane" "0 parked" "$rc $(jq -r .sw.status "$FLEET_STATE/roster.json")"
# control: the same lane shape with a matching sessions file compacts and parks as before
cfix claude-achieved "$(uid 37)"
CFM=$FLEET_CLAUDE_HOME/projects/slug/$(uid 37).jsonl
pane=$(mkwin sm "python3 $HERE/stubs/compactor claude $CFM")
smpid=$(tm display-message -p -t "$pane" '#{pane_pid}')
printf '{"pid": %s, "sessionId": "%s"}\n' "$smpid" "$(uid 37)" > "$FLEET_CLAUDE_HOME/sessions/$smpid.json"
addlane sm claude worker "$(uid 37)" "$pane" "{\"pid\": $smpid}"
out=$("$LC" park sm 2>&1); rc=$?
eq "issue #359: control: a lane on its roster session still compacts and parks" "0 parked" "$rc $(jq -r .sm.status "$FLEET_STATE/roster.json")"
t "issue #359: control: it compacted" has "$out" "OK compacted sm"

# ---- codex and opencode
# codex: compacted record in the rollout
RO=$CODEX_HOME/sessions/2026/11/18/rollout-2026-11-18T09-00-00-cx-pk.jsonl
sed 's/CODEX_SID/cx-pk/' "$FIX/codex-rollout.jsonl" > "$RO"
pane=$(mkwin cpk "python3 $HERE/stubs/compactor codex $RO")
addlane cpk codex worker cx-pk "$pane"
out=$("$LC" park cpk 2>&1); rc=$?
eq "codex park exits 0 after the compacted record" 0 "$rc"
t "codex rollout gained a compacted record" grep -q '"type": "compacted"' "$RO"
eq "codex lane parked" parked "$(jq -r .cpk.status "$FLEET_STATE/roster.json")"
# opencode: completed summary message from the server
pane=$(mkwin opk "python3 $HERE/stubs/compactor touch $T/oc_port.compacted")
addlane opk opencode worker ses_ocomp "$pane" "{\"port\":$OCPORT}"
out=$("$LC" park opk 2>&1); rc=$?
eq "opencode park exits 0 after the summary message completes" 0 "$rc"
eq "opencode lane parked" parked "$(jq -r .opk.status "$FLEET_STATE/roster.json")"
t "opencode park says it compacted" has "$out" "OK compacted opk"
# issue #604: an aborted OpenCode compact is a summary message with time.completed AND error set; park used to count it
# as a finished compact and park. It fails at once now, naming the error
pane=$(mkwin opf "python3 $HERE/stubs/compactor touch $T/oc_port.failed")
addlane opf opencode worker ses_ocfail "$pane" "{\"port\":$OCPORT}"
out=$(FLEET_COMPACT_WAIT=60 "$LC" park opf 2>&1); rc=$?
echo "opencode aborted compact park: rc=$rc out=$(printf '%s' "$out" | tail -1)"
t "opencode aborted compact: park refuses" test "$rc" != 0
t "opencode aborted compact: park names the error" has "$out" "compact of opf failed: compaction MessageAbortedError (opencode reported it)"
t "opencode aborted compact: park never says it compacted" bash -c '! printf "%s" "$1" | grep -q "OK compacted"' _ "$out"
eq "opencode aborted compact: status not parked" live "$(jq -r '.opf.status // "live"' "$FLEET_STATE/roster.json")"
# issue #604: Claude refuses /compact with a local_command 'Not enough messages to compact.' in its transcript
cfix claude-achieved "$(uid 38)"
CFR=$FLEET_CLAUDE_HOME/projects/slug/$(uid 38).jsonl
pane=$(mkwin cnf "python3 $HERE/stubs/compactor claudefail $CFR")
addlane cnf claude worker "$(uid 38)" "$pane"
out=$(FLEET_COMPACT_WAIT=60 "$LC" park cnf 2>&1); rc=$?
echo "claude refused compact park: rc=$rc out=$(printf '%s' "$out" | tail -1)"
t "claude refused compact: park refuses" test "$rc" != 0
t "claude refused compact: park names Claude's reason" has "$out" "compact of cnf failed: Not enough messages to compact. (claude reported it)"
t "claude refused compact: park did not wait out the bound" bash -c '! printf "%s" "$1" | grep -q "not confirmed"' _ "$out"
eq "claude refused compact: status not parked" live "$(jq -r '.cnf.status // "live"' "$FLEET_STATE/roster.json")"
# issue #125: park records the goal state the plugin shows (title icon), not none
pane=$(mkwin opt)
addlane opt opencode worker ses_ti "$pane" "{\"port\":$OCPORT}"
out=$("$LC" park opt --no-compact 2>&1); rc=$?
eq "opencode park (title play icon) exits 0" 0 "$rc"
eq "opencode park writes the real goal state (active) into the roster" active "$(jq -r .opt.goalState "$FLEET_STATE/roster.json")"
t "opencode park prints goal=active" has "$out" "goal=active"
# issue #125: a park whose lane could not be reopened (no opencode binary) fails before it stops anything
PB=$T/pathbin; mkdir -p "$PB" "$T/nohome"
for b in jq python3 curl; do ln -sf "$(command -v "$b")" "$PB/$b"; done
# issue #286: inside a lane `command -v tmux` is the tmux guard (lib/pr-shim); linked into this scrubbed PATH it finds
# no real tmux after it and exits 127, so link the real tmux, found past every pr-shim dir as the guard itself does
_p=; _ifs=$IFS; IFS=:
for _d in $PATH; do case ${_d%/} in *pr-shim) continue ;; esac; _p=${_p:+$_p:}$_d; done
IFS=$_ifs; ln -sf "$(PATH=$_p; command -v tmux)" "$PB/tmux"; unset _p _d _ifs  # a real PATH= drops the hashed guard
nb_path=$PB:/usr/bin:/bin
t "control: the scrubbed PATH has no opencode" env PATH="$nb_path" bash -c '! command -v opencode'
pane=$(mkwin onb)
addlane onb opencode worker ses_ti "$pane" "{\"port\":$OCPORT}"
out=$(env -u FLEET_OPENCODE_BIN HOME="$T/nohome" PATH="$nb_path" "$LC" park onb --no-compact 2>&1); rc=$?
neq "park with no opencode binary exits nonzero" 0 "$rc"
t "park with no opencode binary names the binary" has "$out" "opencode binary not found"
t "park with no opencode binary leaves the pane alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx -- "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
neq "park with no opencode binary leaves the lane unparked" parked "$(jq -r .onb.status "$FLEET_STATE/roster.json")"
# the standard install dir (~/.opencode/bin, the official installer's) is found without PATH or FLEET_OPENCODE_BIN
mkdir -p "$T/ochome/.opencode/bin"; cp "$HERE/stubs/opencode" "$T/ochome/.opencode/bin/opencode"
out=$(env -u FLEET_OPENCODE_BIN HOME="$T/ochome" PATH="$nb_path" "$LC" park onb --no-compact 2>&1); rc=$?
eq "park finds opencode in ~/.opencode/bin off PATH" 0 "$rc"
eq "the recorded resume command uses the resolved binary" "$T/ochome/.opencode/bin/opencode -s ses_ti $W" "$(jq -r .onb.resume "$FLEET_STATE/roster.json")"

# stubborn process: ignores C-c, so park must fall through to the kill path
pane=$(mkwin stub "bash -c 'trap \"\" INT; sleep 300'")
addlane stub claude worker "$(uid 31)" "$pane"
FLEET_PARK_WAIT=2 "$LC" park stub --no-compact >/dev/null 2>&1
t "park falls back to kill-pane for a process that ignores C-c" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "stubborn lane is parked too" parked "$(jq -r .stub.status "$FLEET_STATE/roster.json")"
out=$(FLEET_ROLE=worker "$LC" park pk 2>&1); rc=$?
t "role guard: a worker cannot park" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "role worker can.t park"' _ "$rc" "$out"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
