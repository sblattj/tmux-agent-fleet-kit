#!/usr/bin/env bash
# Tests for issue #102: an opencode lane launched in resume mode keeps the session id it was given in the roster.
# Before the fix, the opencode proof re-detected "the newest session in the lane's dir", so two desks resumed in one
# dir both got that same (wrong) session id. Private tmux server, temp FLEET_STATE, a stub opencode that serves
# GET /session and GET /session/<id> on its --port (test/stubs/opencode-server). Exit 1 on any FAIL.
# OCR_TEST_FLEET: run against an older tree for a red run.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
export FLEET_OC_COMPACT_PLUGIN_DIR=${FLEET_OC_COMPACT_PLUGIN_DIR:-$HERE/stubs/opencode-compact-plugin}  # #803: alone (not via run_all.py), no compact plugin refuses every opencode launch (#704)
FLEET=${OCR_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/ocrtest.XXXXXX")
export FLEET_TMUX_SOCKET=ocrtest-$$
export FLEET_TMUX_SESSION=ocr
export FLEET_STATE=$T/state
export FLEET_NO_DESKS=1
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_PROOF_TIMEOUT=8
export FLEET_STOP_WAIT=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN
W=$T/work
mkdir -p "$FLEET_STATE" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$? p
  for p in $(cat "$T/pids" 2>/dev/null); do kill -KILL "$p" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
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

# the stub's store: ses_NEWEST (the newest session in every lane's dir), ses_PRE, the two old desk sessions, and on a
# fresh launch the session the lane makes, ses_MINE<port>
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q OC_STUB_KNOWN=ses_OLDA,ses_OLDB\nexec python3 %q "$@"\n' \
  "$FLEET_STATE" "$HERE/stubs/opencode-server" > "$T/bin/opencode"
chmod +x "$T/bin/opencode"
export FLEET_OPENCODE_BIN=$T/bin/opencode
R=$FLEET_STATE/roster.json
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }

# ---- (1) control: a NEW opencode lane records the session it created, not the newest in its dir (issue #104;
# ses_NEWEST belongs to OTHER, a live lane; test_opencode_fresh.sh covers the fresh path in full)
. "$(dirname "$0")/lane_pane.sh"
jq -n --arg p "$(tm new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" -n OTHER "$(lane_cmd "$FLEET_STATE" OTHER)")" \
  '{OTHER: {name:"OTHER", cli:"opencode", mode:"prompt", pane:$p, session_id:"ses_NEWEST"}}' > "$R"
printf 'work on it\n' > "$T/prompt.txt"
out=$("$FLEET" launch --cli opencode --dir "$W" NEWL prompt "$T/prompt.txt" 2>&1); rc=$?
t "new opencode lane launches with its proof (exit 0)" test $rc -eq 0 || printf '    %s\n' "$out"
eq "a new lane records the session it created" "ses_MINE$(jq -r .NEWL.port "$R")" "$(sid NEWL)"

# ---- (2) two lanes resumed in the SAME dir: each keeps the session it was given
# DESKA was a desk before (roster mode desk, pane long gone); DESKB has no row: the mode control
jq '.DESKA = {name:"DESKA", cli:"opencode", mode:"desk", pane:"%999999", session_id:"ses_OLDA"}' "$R" > "$R.t" && mv "$R.t" "$R"
out=$("$FLEET" launch --cli opencode --dir "$W" DESKA resume ses_OLDA 2>&1); rc=$?
t "resume DESKA ses_OLDA exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
out=$("$FLEET" launch --cli opencode --dir "$W" DESKB resume ses_OLDB 2>&1); rc=$?
t "resume DESKB ses_OLDB exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "DESKA's roster keeps its given session" ses_OLDA "$(sid DESKA)"
eq "DESKB's roster keeps its given session" ses_OLDB "$(sid DESKB)"
t "the two resumed lanes have distinct roster sessions" test "$(sid DESKA)" != "$(sid DESKB)"
t "DESKB's OK line names its own session" bash -c 'printf "%s" "$1" | grep -q "^OK DESKB .*session=ses_OLDB"' _ "$out"
eq "a resumed desk keeps roster mode desk" desk "$(jq -r .DESKA.mode "$R")"
t "a resumed lane is stamped resumedAt" test "$(jq -r '.DESKA.resumedAt // ""' "$R")" != ""
eq "control: a resumed lane with no earlier row has mode resume" resume "$(jq -r .DESKB.mode "$R")"
eq "control: a new lane has no resumedAt" null "$(jq -r .NEWL.resumedAt "$R")"
t "the stub really got -s ses_OLDB (the CLI was resumed on it)" bash -c 'grep -lx ses_OLDB "$1"/oc-argv/* | grep -q .' _ "$FLEET_STATE"

# ---- (3) a resume of a session the store does not have FAILs, and the roster is not pointed at another session
out=$("$FLEET" launch --cli opencode --dir "$W" GONE resume ses_GONE 2>&1); rc=$?
t "resume of an unknown session exits 1" test $rc -eq 1
t "it says FAIL ... never served session ses_GONE" bash -c 'printf "%s" "$1" | grep -q "^FAIL .*never served session ses_GONE"' _ "$out"
t "GONE's roster was not pointed at the newest session" test "$(sid GONE)" != ses_NEWEST

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
