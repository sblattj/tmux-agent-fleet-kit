#!/usr/bin/env bash
# Tests for issue #345: the INBOX desk (role inbox), opt-in. A default `fleet desks up` leaves it down and prints
# nothing new about it; a roles.toml desks line (or --only) that names INBOX opens it in deskB under LEARN (LEARN 60%
# over INBOX 40% in the right column, WATCH and its status pane on the left); with LEARN down it opens beside WATCH,
# and alone it gets its own deskB window. Its fresh brief carries the kit's cron:15m wake. Private tmux server, temp
# FLEET_STATE, FLEET_CONFIG_DIR and FLEET_CLAUDE_HOME, a stub claude; never the live fleet.
# DESKS_INBOX_TEST_ROOT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_INBOX_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/ditest.XXXXXX")
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
ROOT=$(kit_0x "$ROOT" "$T")
FLEET=$ROOT/bin/fleet
export FLEET_TMUX_SOCKET=ditest-$$
export FLEET_TMUX_SESSION=dis
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_LIVE_GLOB=$T/live/*.jsonl
export FLEET_COST_MODE=off
unset TMUX
W=$T/work
mkdir -p "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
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
R() { printf '%s' "$FLEET_STATE/roster.json"; }
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$(R)" 2>/dev/null; }
wins() { tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_index}:#{window_name}' 2>/dev/null | LC_ALL=C sort -n | tr '\n' ' '; }
desks_in() { tm list-panes -t "=$FLEET_TMUX_SESSION:$1" -F '#{@fleet-desk}' 2>/dev/null | grep . | tr '\n' ' '; }
geo() { tm display-message -p -t "$(pane "$1")" "#{$2}"; }
fresh() { # case-name: a new FLEET_STATE and a fresh private tmux server for the next case
  kill_own_tmux "$FLEET_TMUX_SOCKET" >/dev/null 2>&1 || true
  export FLEET_STATE=$T/state-$1
  mkdir -p "$FLEET_STATE"
}
up() { "$FLEET" desks up --no-proof --dir "$W" "$@" 2>&1; }
RF=$FLEET_CONFIG_DIR/roles.toml

# =========================================================== 1. default: INBOX stays down, output unchanged
fresh default
rm -f "$RF"
out=$(up); rc=$?
t "default desks up exits 0" test "$rc" = 0
t "default: no INBOX roster row" bash -c '! jq -e "has(\"INBOX\")" "$1" >/dev/null' _ "$(R)"
eq "default: deskB holds WATCH and LEARN only" "watch learn " "$(desks_in deskB)"
t "default: desks up says nothing about INBOX (today's output)" bash -c '! printf "%s" "$1" | grep -q INBOX' _ "$out"
dry=$("$FLEET" desks up --no-proof --dir "$W" --dry-run 2>&1)
t "default dry run: no INBOX launch" bash -c '! printf "%s" "$1" | grep -q "INBOX"' _ "$dry"
st=$("$FLEET" desks status 2>&1)
t "desks status has an INBOX line naming the opt-in" bash -c 'printf "%s\n" "$1" | grep "^INBOX " | grep -q "opt-in"' _ "$st"
out=$("$FLEET" desks up --no-proof --dir "$W" --only NOPE 2>&1)
t "--only error lists INBOX among the desks" has "$out" "INBOX"

# =========================================================== 2. desks names INBOX: deskB, LEARN over INBOX
fresh full
cat > "$RF" <<'TOML'
desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN", "OUTBOX", "INBOX"]
TOML
out=$(up); rc=$?
t "desks with INBOX: desks up exits 0" test "$rc" = 0
t "INBOX is a desk lane with role inbox" bash -c 'jq -e ".INBOX.role == \"inbox\" and .INBOX.mode == \"desk\"" "$1"' _ "$(R)"
eq "windows: deskA 0, deskB 1, deskC 2 (no extra window for INBOX)" "0:deskA 1:deskB 2:deskC " "$(wins)"
eq "deskB holds WATCH, LEARN and INBOX" "watch learn inbox " "$(desks_in deskB)"
t "deskB: INBOX sits under LEARN in one column" bash -c 'test "$1" = "$2" && test "$3" -lt "$4"' _ \
  "$(geo LEARN pane_left)" "$(geo INBOX pane_left)" "$(geo LEARN pane_top)" "$(geo INBOX pane_top)"
t "deskB: LEARN is taller than INBOX (60/40)" bash -c 'test "$1" -gt "$2"' _ "$(geo LEARN pane_height)" "$(geo INBOX pane_height)"
t "deskB: the right column is right of WATCH" bash -c 'test "$1" -gt "$2"' _ "$(geo INBOX pane_left)" "$(geo WATCH pane_left)"
t "deskB: the WATCH status pane stays under WATCH" bash -c 'tmux -L "$1" list-panes -t "=$2:deskB" -F "#{@fleet-watch-status}" | grep -qx 1' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
t "deskB tidy names LEARN over INBOX" has "$out" "OK deskB layout: WATCH | LEARN over INBOX"
t "the OK line names INBOX" has "$out" "INBOX=$(pane INBOX)"
t "INBOX's launch brief carries the kit's cron:15m wake" bash -c 'grep -qF "Wake (kit default): cron:15m." "$1"' _ "$FLEET_STATE/launch/INBOX.txt"
t "INBOX's launch brief names fleet inbox poll and DECIDE" bash -c 'grep -qF "fleet inbox poll" "$1" && grep -qF DECIDE "$1"' _ "$FLEET_STATE/launch/INBOX.txt"
st=$("$FLEET" desks status 2>&1)
t "desks status: INBOX live" bash -c 'printf "%s\n" "$1" | grep -q "^INBOX *live (pane %"' _ "$st"
out=$(up)
t "rerun: INBOX already live, nothing launched" bash -c 'printf "%s" "$1" | grep -q "^INBOX already live" && ! printf "%s" "$1" | grep -q "^OK INBOX "' _ "$out"
eq "rerun: deskB unchanged" "watch learn inbox " "$(desks_in deskB)"

# =========================================================== 3. LEARN left out: INBOX beside WATCH
fresh nolearn
cat > "$RF" <<'TOML'
desks = ["ROUTE", "DECIDE", "WATCH", "INBOX"]
TOML
out=$(up)
eq "no LEARN: deskB holds WATCH and INBOX" "watch inbox " "$(desks_in deskB)"
t "no LEARN: INBOX is right of WATCH" bash -c 'test "$1" -gt "$2"' _ "$(geo INBOX pane_left)" "$(geo WATCH pane_left)"
t "no LEARN: LEARN left down by the file" has "$out" "LEARN not in roles.toml desks: left down"

# =========================================================== 4. INBOX alone: its own deskB window
fresh alone
cat > "$RF" <<'TOML'
desks = ["ROUTE", "DECIDE", "INBOX"]
TOML
out=$(up)
eq "alone: deskB holds INBOX" "inbox " "$(desks_in deskB)"
eq "alone: windows deskA 0, deskB 1" "0:deskA 1:deskB " "$(wins)"

# =========================================================== 5. --only INBOX beats a desks line without it
fresh only
cat > "$RF" <<'TOML'
desks = ["ROUTE", "DECIDE", "WATCH", "LEARN"]
TOML
out=$(up)
t "desks without INBOX: left down by the file" has "$out" "INBOX not in roles.toml desks: left down"
t "desks without INBOX: no INBOX roster row" bash -c '! jq -e "has(\"INBOX\")" "$1" >/dev/null' _ "$(R)"
out=$(up --only INBOX)
eq "--only INBOX: it opens under LEARN" "watch learn inbox " "$(desks_in deskB)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desks_inbox.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_inbox.sh: $FAILS failed"; exit 1
