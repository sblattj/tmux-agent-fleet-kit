#!/usr/bin/env bash
# Tests for issue #208: the LISTEN desk and window deskC. `fleet desks up` brings up deskA unchanged (AUTH over ROUTE |
# DECIDE), deskB = WATCH | LEARN, and deskC = LISTEN over BROWSE (left column) | OUTBOX (whole right column, opt-in);
# lanes open from window index 3. A fleet from before deskC gets its live BROWSE (and OUTBOX) moved into deskC with the
# same pane ids. WATCH's role text no longer carries the live-call duty; LISTEN's does. Private tmux server, temp
# FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude; never the live fleet.
# DESKS_LISTEN_TEST_ROOT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_LISTEN_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/dltest.XXXXXX")
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
ROOT=$(kit_0x "$ROOT" "$T")
FLEET=$ROOT/bin/fleet
export FLEET_TMUX_SOCKET=dltest-$$
export FLEET_TMUX_SESSION=dls
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_LIVE_GLOB=$T/live/*.jsonl
unset TMUX
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
printf '> '
sleep 600
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
wins() { tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_index}:#{window_name}' 2>/dev/null | LC_ALL=C sort -n | tr '\n' ' '; }
# the desks in one window, by their @fleet-desk tag, in pane order (the WATCH status pane has no tag)
desks_in() { tm list-panes -t "=$FLEET_TMUX_SESSION:$1" -F '#{@fleet-desk}' 2>/dev/null | grep . | tr '\n' ' '; }
geo() { tm display-message -p -t "$(pane "$1")" "#{$2}"; }

# =========================================================== 1. a fresh fleet: three desk windows
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "desks up exits 0" test "$rc" = 0
eq "windows: deskA at 0, deskB at 1, deskC at 2" "0:deskA 1:deskB 2:deskC " "$(wins)"
eq "deskA holds AUTH, ROUTE, DECIDE (unchanged)" "auth route decide " "$(desks_in deskA)"
eq "deskB holds WATCH and LEARN" "watch learn " "$(desks_in deskB)"
eq "deskC holds LISTEN, BROWSE and OUTBOX (#230)" "listen browse outbox " "$(desks_in deskC)"
t "deskC: LISTEN sits above BROWSE in one column" bash -c 'test "$1" = "$2" && test "$3" -lt "$4"' _ \
  "$(geo LISTEN pane_left)" "$(geo BROWSE pane_left)" "$(geo LISTEN pane_top)" "$(geo BROWSE pane_top)"
t "deskB: the WATCH status pane stays under WATCH" bash -c 'tmux -L "$1" list-panes -t "=$2:deskB" -F "#{@fleet-watch-status}" | grep -qx 1' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
t "LISTEN is a desk lane with role listen" bash -c 'jq -e ".LISTEN.role == \"listen\" and .LISTEN.mode == \"desk\"" "$1"' _ "$R"
t "the OK line names deskC" has "$out" "deskC LISTEN="
st=$("$FLEET" desks status 2>&1)
t "desks status has a LISTEN line" bash -c 'printf "%s\n" "$1" | grep -q "^LISTEN *live (pane %"' _ "$st"

# lanes open from index 3
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
"$FLEET" launch --no-proof --dir "$W" W1 prompt "$T/prompt.txt" >/dev/null 2>&1
eq "a lane opens at index 3" "0:deskA 1:deskB 2:deskC 3:W1 " "$(wins)"

# rerun: idempotent
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1)
t "rerun: LISTEN already live, nothing launched" bash -c 'printf "%s" "$1" | grep -q "^LISTEN already live" && ! printf "%s" "$1" | grep -q "^OK LISTEN "' _ "$out"

# =========================================================== 2. role text: live-call duty is LISTEN's, not WATCH's
LIVE_RE='live-nudge|live_nudge|probe hear|problem probe|live-call|PROBE-REQUEST|fleet listen'
for f in watch.md watch.codex.toml watch.claude.json watch.agy.md; do
  t "roles/$f no longer mentions live-follow or problem probes" bash -c '! grep -qiE "$1" "$2"' _ "$LIVE_RE" "$ROOT/roles/$f"
done
t "WATCH's launch brief no longer mentions the live-call watch" bash -c '! grep -qiE "$1" "$2"' _ "$LIVE_RE" "$FLEET_STATE/launch/WATCH.txt"
for f in listen.md listen.codex.toml; do
  t "roles/$f carries the live-call watch and problem probes" bash -c 'grep -q "live-nudge" "$1" && grep -q "problem probe" "$1" && grep -q "accepted" "$1"' _ "$ROOT/roles/$f"
done
t "listen.claude.json has the live-nudge SessionStart hook" bash -c 'jq -e ".hooks.SessionStart[0].hooks[0].command | test(\"fleet_live_nudge\")" "$1"' _ "$ROOT/roles/listen.claude.json"
for c in agy.json agy.md claude.json codex.toml guard.json kiro.json opencode.json; do
  t "roles/listen.$c exists" test -s "$ROOT/roles/listen.$c"
done

# =========================================================== 3. OUTBOX opted in: the whole right column of deskC
tm kill-server >/dev/null 2>&1; reap_run_procs "$T"; rm -rf "$FLEET_STATE"; mkdir -p "$FLEET_STATE"
printf 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN", "OUTBOX"]\n' > "$FLEET_CONFIG_DIR/roles.toml"
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "desks up with OUTBOX in roles.toml desks exits 0" test "$rc" = 0
eq "deskA still holds only AUTH, ROUTE, DECIDE" "auth route decide " "$(desks_in deskA)"
eq "deskC holds LISTEN, BROWSE, OUTBOX" "listen browse outbox " "$(desks_in deskC)"
t "OUTBOX is right of the LISTEN/BROWSE column, full height" bash -c 'test "$1" -gt "$2" && test "$3" = 0 && test "$4" = "$5"' _ \
  "$(geo OUTBOX pane_left)" "$(geo LISTEN pane_left)" "$(geo OUTBOX pane_top)" "$(geo OUTBOX pane_height)" "$(geo OUTBOX window_height)"
rm -f "$FLEET_CONFIG_DIR/roles.toml"

# =========================================================== 4. a fleet from before deskC: BROWSE moves, same pane id
tm kill-server >/dev/null 2>&1; reap_run_procs "$T"; rm -rf "$FLEET_STATE"; mkdir -p "$FLEET_STATE"
"$FLEET" desks up --no-proof --dir "$W" >/dev/null 2>&1
bp=$(pane BROWSE); lp=$(pane LEARN)
# rebuild the old shape: BROWSE under LEARN in deskB, LISTEN gone
tm join-pane -d -v -s "$bp" -t "$lp"
tm kill-pane -t "$(pane LISTEN)"
eq "setup: BROWSE now sits in deskB" "watch learn browse " "$(desks_in deskB)"
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
t "desks up on the old shape exits 0" test "$rc" = 0
eq "after: deskB holds WATCH and LEARN" "watch learn " "$(desks_in deskB)"
eq "after: deskC holds LISTEN, BROWSE and OUTBOX" "listen browse outbox " "$(desks_in deskC)"
eq "BROWSE kept its pane id" "$bp" "$(pane BROWSE)"
eq "windows after the move" "0:deskA 1:deskB 2:deskC " "$(wins)"
t "it says BROWSE moved" has "$out" "BROWSE moved to deskC"

if [ "$FAILS" = 0 ]; then echo "PASS test_desks_listen.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_listen.sh: $FAILS failed"; exit 1
