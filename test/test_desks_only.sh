#!/usr/bin/env bash
# Tests for issue #101: fleet desks up --only D[,D...] launches only the named desks, keeps placement, and leaves every
# other dead or missing desk down. Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude.
# DESKS_ONLY_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${DESKS_ONLY_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/dotest.XXXXXX")
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET=$(kit_0x "$FLEET" "$T")
export FLEET_TMUX_SOCKET=dotest-$$
export FLEET_TMUX_SESSION=dos
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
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

# stub claude: record argv per lane name (paths baked in: a tmux pane does not inherit this env), then idle
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '> '
sleep 600
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
win() { tm display-message -p -t "$(pane "$1")" '#{window_id}'; }
left() { tm display-message -p -t "$(pane "$1")" '#{pane_left}'; }
argsid() { awk 'p {print; exit} $0=="--resume" {p=1}' "$T/argv/$1" 2>/dev/null; }

# ---- (1) an unknown desk name FAILs before anything runs
out=$("$FLEET" desks up --no-proof --dir "$W" --only WATCH,NOPE 2>&1); rc=$?
t "--only with an unknown desk exits 1" test $rc -eq 1
t "it names the unknown desk" has "$out" "unknown desk NOPE"
t "nothing was launched (no tmux session)" bash -c '! tmux -L "$1" has-session -t "=$2" 2>/dev/null' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"

# ---- (2) a four-desk fleet from nothing, lower case names: no AUTH, no BROWSE
out=$("$FLEET" desks up --no-proof --dir "$W" --only route,decide,watch,learn 2>&1); rc=$?
t "desks up --only route,decide,watch,learn exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for d in ROUTE DECIDE WATCH LEARN; do t "$d is live" live "$d"; done
t "AUTH was not launched (no roster row)" test -z "$(pane AUTH)"
t "BROWSE was not launched (no roster row)" test -z "$(pane BROWSE)"
t "it says AUTH not in --only: left down" has "$out" "AUTH not in --only: left down"
t "it says BROWSE not in --only: left down" has "$out" "BROWSE not in --only: left down"
t "ROUTE and DECIDE share deskA" test "$(win ROUTE)" = "$(win DECIDE)"
t "WATCH and LEARN share deskB" test "$(win WATCH)" = "$(win LEARN)"
eq "deskA sits at window index 0" 0 "$(tm display-message -p -t "$(pane ROUTE)" '#{window_index}')"
eq "deskB sits at window index 1" 1 "$(tm display-message -p -t "$(pane WATCH)" '#{window_index}')"

# ---- (3) control: without --only, a dry run would launch AUTH and BROWSE on this fleet
dry=$("$FLEET" desks up --no-proof --dir "$W" --dry-run 2>&1)
t "control: plain desks up would launch AUTH" bash -c 'printf "%s" "$1" | grep -q "^would run: .* AUTH desk"' _ "$dry"
t "control: plain desks up would launch BROWSE" bash -c 'printf "%s" "$1" | grep -q "^would run: .* BROWSE desk"' _ "$dry"

# ---- (4) restart one left desk with --resume: WATCH comes back on its own session, left of LEARN, nothing else
wsid=$(sid WATCH)
printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$wsid.jsonl"
oldw=$(pane WATCH); learnwin=$(win LEARN)
"$FLEET" stop WATCH >/dev/null 2>&1
t "WATCH is down after fleet stop" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$oldw"
out=$("$FLEET" desks up --no-proof --dir "$W" --only WATCH --resume 2>&1); rc=$?
t "desks up --only WATCH --resume exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "WATCH is live on a new pane" bash -c 'test -n "$2" && test "$2" != "$3"' _ x "$(pane WATCH)" "$oldw"
live WATCH || echo "    WATCH not live"
eq "WATCH resumed its own session" "$wsid" "$(argsid WATCH)"
t "WATCH is back in LEARN's window" test "$(win WATCH)" = "$learnwin"
eq "WATCH is the left pane of deskB" 0 "$(left WATCH)"
sp=$(tm list-panes -t "$(pane WATCH)" -F '#{pane_id} #{@fleet-watch-status}' | awk '$2==1 {print $1; exit}')
t "the WATCH status pane is still there, under WATCH in the left column" bash -c 'test -n "$2" && test "$(tmux -L "$1" display-message -p -t "$2" "#{pane_left}")" = 0 && test "$(tmux -L "$1" display-message -p -t "$2" "#{pane_top}")" -gt 0' _ "$FLEET_TMUX_SOCKET" "$sp"
eq "deskB holds WATCH, its status pane and LEARN (3 panes)" 3 "$(tm list-panes -t "$(pane WATCH)" | wc -l | tr -d ' ')"
t "WATCH's pane is tagged @fleet-desk watch" test "$(tm show-options -pqv -t "$(pane WATCH)" @fleet-desk)" = watch
t "still no AUTH" test -z "$(pane AUTH)"
t "still no BROWSE" test -z "$(pane BROWSE)"
t "ROUTE, DECIDE, LEARN were left alone" bash -c 'printf "%s\n" "$1" | grep -cE "^(ROUTE|DECIDE|LEARN) already live" | grep -qx 3' _ "$out"

# ---- (5) a named desk whose partner is down: DECIDE alone opens in its own window, which becomes deskA at index 0
"$FLEET" stop ROUTE >/dev/null 2>&1; "$FLEET" stop DECIDE >/dev/null 2>&1
out=$("$FLEET" desks up --no-proof --dir "$W" --only DECIDE 2>&1); rc=$?
t "desks up --only DECIDE (ROUTE down) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "DECIDE is live" live DECIDE
t "ROUTE stayed down" bash -c '! printf "%s" "$1" | grep -q "would run\|^OK ROUTE"' _ "$out"
t "it says ROUTE not in --only: left down" has "$out" "ROUTE not in --only: left down"
eq "DECIDE's window is named deskA" deskA "$(tm display-message -p -t "$(pane DECIDE)" '#{window_name}')"
eq "DECIDE's window sits at index 0" 0 "$(tm display-message -p -t "$(pane DECIDE)" '#{window_index}')"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
