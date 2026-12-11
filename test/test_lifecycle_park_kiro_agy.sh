#!/usr/bin/env bash
# Tests for bin/fleet-lifecycle park: kiro and agy lanes. Private tmux server, temp state/claude/codex/kiro homes, fake fleet binary.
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

# ================================================================ 3. park (kiro, agy)
reset_state
# kiro: tombstone(kind=summarization) in messages.jsonl
KD=$(kfix kiro-goal-achieved sess_kpk); KF=$KD/messages.jsonl
before_n=$(grep -c tombstone "$KF")
pane=$(mkwin kpk "python3 $HERE/stubs/compactor kiro $KF")
addlane kpk kiro worker sess_kpk "$pane"
out=$("$LC" park kpk 2>&1); rc=$?
eq "kiro park exits 0 after the tombstone" 0 "$rc"
t "kiro park typed /compact into the lane" grep -qx /compact "$KF.typed"
eq "kiro transcript gained exactly one summarization tombstone" "$((before_n+1))" "$(grep -c '"kind": "summarization"' "$KF")"
t "kiro park says it compacted" has "$out" "OK compacted kpk"
eq "kiro lane parked" parked "$(jq -r .kpk.status "$FLEET_STATE/roster.json")"
t "kiro park records compactedAt" test -n "$(jq -r '.kpk.compactedAt // empty' "$FLEET_STATE/roster.json")"
t "kiro park records parkedAt" test -n "$(jq -r '.kpk.parkedAt // empty' "$FLEET_STATE/roster.json")"
eq "kiro park records the resume command with --resume-id" "$HERE/stubs/kiro chat --agent-engine v3 --trust-all-tools --trust-workspace --resume-id sess_kpk" "$(jq -r .kpk.resume "$FLEET_STATE/roster.json")"
eq "kiro park records goalState" achieved "$(jq -r .kpk.goalState "$FLEET_STATE/roster.json")"
t "kiro park killed the stub window" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
# CONTROL: a kiro lane that never compacts must refuse to park
KD2=$(kfix kiro-goal-achieved sess_knc); KF2=$KD2/messages.jsonl
pane=$(mkwin knc "python3 $HERE/stubs/compactor never $KF2")
addlane knc kiro worker sess_knc "$pane"
out=$(FLEET_COMPACT_WAIT=3 "$LC" park knc 2>&1); rc=$?
t "kiro control: park refuses when no tombstone appears" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "compact of knc not confirmed"' _ "$rc" "$out"
t "kiro control: refused park left the pane alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "kiro control: refused park left the status unparked" live "$(jq -r '.knc.status // "live"' "$FLEET_STATE/roster.json")"
# a non-summarization tombstone does not count as a compact
printf '%s\n' '{"id":"x","timestamp":"2026-01-01T11:00:00Z","payload":{"type":"tombstone","kind":"other"}}' >> "$KF2"
out=$(FLEET_COMPACT_WAIT=3 "$LC" park knc 2>&1); rc=$?
t "kiro control: a tombstone of another kind is not a finished compact" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "compact of knc not confirmed"' _ "$rc" "$out"
# kiro transcript missing: refuse rather than park blind
pane=$(mkwin knt "python3 $HERE/stubs/compactor never $T/knt")
addlane knt kiro worker sess_nodir "$pane"
out=$("$LC" park knt 2>&1); rc=$?
t "kiro park refuses when the transcript can't be found" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "transcript of knt"' _ "$rc" "$out"
# issue #316: real Kiro answers a typed /compact with a command menu and moves the cursor onto it; park must select it
KD3=$(kfix kiro-goal-achieved sess_kmn); KF3=$KD3/messages.jsonl
before_n=$(grep -c '"kind": "summarization"' "$KF3")
pane=$(mkwin kmn "python3 $HERE/stubs/kiro_menu_compactor $KF3")
addlane kmn kiro worker sess_kmn "$pane"
# the stub's screen must classify like the real capture (test/fixtures/wake_screens.json kiro_compact_menu)
t "kiro menu stub is up" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "ask a question" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
tm send-keys -t "$pane" -l /compact
t "kiro menu stub draws the menu under /compact" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "Compact conversation history" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
cls=$(python3 - "$HERE/../lib" "$FLEET_TMUX_SOCKET" "$pane" <<'PY'
import subprocess, sys
sys.path.insert(0, sys.argv[1]); import fleet_mesh as m
sock, pane = sys.argv[2], sys.argv[3]
scr = subprocess.run(["tmux", "-L", sock, "capture-pane", "-p", "-e", "-t", pane], capture_output=True, text=True).stdout
cx, cy = map(int, subprocess.run(["tmux", "-L", sock, "display-message", "-p", "-t", pane, "#{cursor_x} #{cursor_y}"],
                                 capture_output=True, text=True).stdout.split())
print("%s %s" % (m.input_state(scr, cx, cy)[0], m.slash_menu(scr, cy, "/compact")))
PY
)
eq "kiro menu stub classifies like the real capture (busy, slash menu)" "busy True" "$cls"
tm send-keys -t "$pane" Escape
t "kiro menu stub: Escape empties the box" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "ask a question" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
out=$("$LC" park kmn 2>&1); rc=$?
echo "kiro menu park: rc=$rc out=$(printf '%s' "$out" | tail -1)"
eq "kiro menu: park exits 0 after selecting /compact in the menu" 0 "$rc"
t "kiro menu: park says it compacted" has "$out" "OK compacted kmn"
eq "kiro menu: the stub got /compact submitted once" 1 "$(grep -cx /compact "$KF3.typed")"
eq "kiro menu: exactly one new summarization tombstone" "$((before_n+1))" "$(grep -c '"kind": "summarization"' "$KF3")"
eq "kiro menu: lane parked" parked "$(jq -r .kmn.status "$FLEET_STATE/roster.json")"
# a menu still up from an earlier failed try (the issue's retry refusal) is selected, not refused
KD4=$(kfix kiro-goal-achieved sess_kmr); KF4=$KD4/messages.jsonl
before_n=$(grep -c '"kind": "summarization"' "$KF4")
pane=$(mkwin kmr "python3 $HERE/stubs/kiro_menu_compactor $KF4")
addlane kmr kiro worker sess_kmr "$pane"
t "kiro menu retry: stub is up" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "ask a question" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
tm send-keys -t "$pane" -l /compact
t "kiro menu retry: menu is up before park" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "Compact conversation history" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
out=$("$LC" park kmr 2>&1); rc=$?
echo "kiro menu retry park: rc=$rc out=$(printf '%s' "$out" | tail -1)"
eq "kiro menu retry: park exits 0 with the menu already up" 0 "$rc"
eq "kiro menu retry: exactly one new summarization tombstone" "$((before_n+1))" "$(grep -c '"kind": "summarization"' "$KF4")"
eq "kiro menu retry: lane parked" parked "$(jq -r .kmr.status "$FLEET_STATE/roster.json")"
# issue #604: Kiro answers a failed /compact with '• Compaction failed' on its pane and writes nothing to messages.jsonl;
# park fails at once with that reason instead of waiting out FLEET_COMPACT_WAIT (it sat the whole 600 s)
KD5=$(kfix kiro-goal-achieved sess_kcf); KF5=$KD5/messages.jsonl
pane=$(mkwin kcf "python3 $HERE/stubs/compactor kirofail $KF5")
addlane kcf kiro worker sess_kcf "$pane"
s0=$(date +%s)
out=$(FLEET_COMPACT_WAIT=60 "$LC" park kcf 2>&1); rc=$?
s1=$(date +%s)
echo "kiro compact failed park: rc=$rc in $((s1-s0))s out=$(printf '%s' "$out" | tail -1)"
t "kiro compact failed: the stub got /compact" grep -qx /compact "$KF5.typed"
t "kiro compact failed: park refuses" test "$rc" != 0
t "kiro compact failed: park names Kiro's own reason" has "$out" "compact of kcf failed: Compaction failed (kiro reported it)"
t "kiro compact failed: park did not wait out the bound" bash -c '! printf "%s" "$1" | grep -q "not confirmed"' _ "$out"
t "kiro compact failed: park returned well inside the 60 s bound" test "$((s1-s0))" -lt 30
t "kiro compact failed: the pane is still alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
eq "kiro compact failed: status not parked" live "$(jq -r '.kcf.status // "live"' "$FLEET_STATE/roster.json")"
t "kiro compact failed: fleet.log has the reason" grep -q "kcf compact failed: Compaction failed" "$FLEET_STATE/log/fleet.log"
# CONTROL: a failure row already on screen before /compact (and a line that only mentions one) does not stop a real compact
KD6=$(kfix kiro-goal-achieved sess_kcs); KF6=$KD6/messages.jsonl
before_n=$(grep -c '"kind": "summarization"' "$KF6")
pane=$(mkwin kcs "python3 $HERE/stubs/compactor kirostale $KF6")
addlane kcs kiro worker sess_kcs "$pane"
t "kiro stale failure: the old row is on screen" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "Compaction failed" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
out=$(FLEET_COMPACT_WAIT=30 "$LC" park kcs 2>&1); rc=$?
eq "kiro stale failure: park exits 0 after the tombstone" 0 "$rc"
t "kiro stale failure: park says it compacted" has "$out" "OK compacted kcs"
eq "kiro stale failure: exactly one new summarization tombstone" "$((before_n+1))" "$(grep -c '"kind": "summarization"' "$KF6")"
eq "kiro stale failure: lane parked" parked "$(jq -r .kcs.status "$FLEET_STATE/roster.json")"
# issue #604, the second park after a failure: real Kiro's failure row is a toast ('any key to dismiss') that the
# first typed key removes and the next failure draws again in the same place, so a count of rows on screen goes
# 1 -> 0 -> 1 and never rises above its baseline; park must still see the new failure (the stub's toast copies that)
KD7=$(kfix kiro-goal-achieved sess_kmf); KF7=$KD7/messages.jsonl
pane=$(mkwin kmf "python3 $HERE/stubs/kiro_menu_compactor $KF7 toast fail")
addlane kmf kiro worker sess_kmf "$pane"
t "kiro second failure: the first failure's toast is on screen" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "Compaction failed.*any key to dismiss" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
s0=$(date +%s)
out=$(FLEET_COMPACT_WAIT=60 "$LC" park kmf 2>&1); rc=$?
s1=$(date +%s)
echo "kiro second failure park: rc=$rc in $((s1-s0))s out=$(printf '%s' "$out" | tail -1)"
eq "kiro second failure: the stub got /compact submitted once" 1 "$(grep -cx /compact "$KF7.typed")"
t "kiro second failure: park refuses with Kiro's reason" has "$out" "compact of kmf failed: Compaction failed (kiro reported it)"
t "kiro second failure: park returned well inside the 60 s bound" test "$((s1-s0))" -lt 30
eq "kiro second failure: status not parked" live "$(jq -r '.kmf.status // "live"' "$FLEET_STATE/roster.json")"
# CONTROL: the same toast on screen before a compact that works: the key dismisses it, park waits for the tombstone
KD8=$(kfix kiro-goal-achieved sess_kmt); KF8=$KD8/messages.jsonl
before_n=$(grep -c '"kind": "summarization"' "$KF8")
pane=$(mkwin kmt "python3 $HERE/stubs/kiro_menu_compactor $KF8 toast")
addlane kmt kiro worker sess_kmt "$pane"
t "kiro old toast: the toast is on screen" bash -c 'for i in $(seq 1 50); do tmux -L "$1" capture-pane -p -t "$2" | grep -q "Compaction failed.*any key to dismiss" && exit 0; sleep 0.1; done; exit 1' _ "$FLEET_TMUX_SOCKET" "$pane"
out=$(FLEET_COMPACT_WAIT=30 "$LC" park kmt 2>&1); rc=$?
eq "kiro old toast: park exits 0 after the tombstone" 0 "$rc"
eq "kiro old toast: exactly one new summarization tombstone" "$((before_n+1))" "$(grep -c '"kind": "summarization"' "$KF8")"
eq "kiro old toast: lane parked" parked "$(jq -r .kmt.status "$FLEET_STATE/roster.json")"
# agy: SYSTEM CHECKPOINT "# Resuming from a compaction" in transcript_full.jsonl
AD=$(afix agy-goal-achieved "$(uid 66)"); AF=$AD/transcript_full.jsonl
pane=$(mkwin apk "python3 $HERE/stubs/compactor agy $AF")
addlane apk agy worker "$(uid 66)" "$pane"
out=$("$LC" park apk 2>&1); rc=$?
eq "agy park exits 0 after the CHECKPOINT row" 0 "$rc"
t "agy park typed /compact into the lane" grep -qx /compact "$AF.typed"
eq "agy transcript gained exactly one compaction CHECKPOINT" 1 "$(grep -c 'Resuming from a compaction' "$AF")"
t "agy park says it compacted" has "$out" "OK compacted apk"
eq "agy lane parked" parked "$(jq -r .apk.status "$FLEET_STATE/roster.json")"
eq "agy park records the resume command with --conversation" "$HERE/stubs/agy --dangerously-skip-permissions --conversation $(uid 66)" "$(jq -r .apk.resume "$FLEET_STATE/roster.json")"
eq "agy park records goalState" achieved "$(jq -r .apk.goalState "$FLEET_STATE/roster.json")"
t "agy park killed the stub window" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
# CONTROL: an agy lane whose transcript only gains a typed /compact USER_INPUT (no CHECKPOINT) must refuse to park
AD2=$(afix agy-goal-achieved "$(uid 67)"); AF2=$AD2/transcript_full.jsonl
pane=$(mkwin anc "python3 $HERE/stubs/compactor never $AF2")
addlane anc agy worker "$(uid 67)" "$pane"
printf '%s\n' '{"step_index":"9","source":"SYSTEM","type":"CHECKPOINT","status":"DONE","created_at":"2026-01-01T11:00:00Z","content":"# Checkpoint of another kind"}' >> "$AF2"
out=$(FLEET_COMPACT_WAIT=3 "$LC" park anc 2>&1); rc=$?
t "agy control: a CHECKPOINT that is not a compaction does not let park through" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "compact of anc not confirmed"' _ "$rc" "$out"
t "agy control: refused park left the pane alive" bash -c 'tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$pane"
pane=$(mkwin ant "python3 $HERE/stubs/compactor never $T/ant")
addlane ant agy worker "$(uid 68)" "$pane"
out=$("$LC" park ant 2>&1); rc=$?
t "agy park refuses when the transcript can't be found" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "transcript of ant"' _ "$rc" "$out"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
