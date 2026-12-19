#!/usr/bin/env bash
# test_hold_recheck.sh (issue #713): a hold on ROUTE (fleet-goal wait --on ROUTE) nobody answered is not left calm.
# fleet tick sends "RECHECK R<n> <lane>: <reason> (<age>)" to ROUTE for each open hold 2h old, DECIDE one HOLDS-DUE digest (#781) (parked lanes
# included, retired ones not), at most once per hold per 2h, never under FLEET_TICK_READONLY=1, with --json kept pure;
# --resource KEY tags a hold and tick lists each resource's waiters oldest first; view 1 pins a parked wait 2h old.
# Private tmux socket, temp FLEET_STATE and homes. One PASS/FAIL line per assertion.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
LC=$ROOT/bin/fleet-lifecycle
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
command -v tmux >/dev/null 2>&1 || { echo "FAIL tmux is required"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-holdrecheck.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=fleet-test-holdrecheck-$$ FLEET_TMUX_SESSION=holdrechecktest
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CLAUDE_PROJECTS=$T/claude/projects XDG_CONFIG_HOME=$T/xdg FLEET_CLAUDE_JSON=$T/claude.json
export FLEET_CONFIG_DIR=$T/cfg FLEET_ROLES_FILE=$T/roles.toml FLEET_OPENCODE_DATA=$T/opencode FLEET_INFO_ACH=
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
export FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
unset FLEET_ROLE FLEET_NAME TMUX FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_TICK_READONLY
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/goals"
. "$HERE/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
. "$HERE/lifecycle_common.sh"  # t, eq, addlane, mkwin, reset_state, uid, iso_ago

# control: the harness really reports a failing check
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/fakefleet"
export FLEET_BIN=$T/fakefleet

holdgoal() { # name secs-ago reason [resource] [on] -> path of a goal file with one open hold R1 (on ROUTE) that old
  jq -n --arg n "$1" --arg at "$(iso_ago "$2")" --arg r "$3" --arg k "${4:-}" --arg on "${5:-ROUTE}" \
    '{goal:("g "+$n), phases:[{id:"P1"}], done:[], openCalls:[{id:"R1", question:$r, status:"open", on:$on,
      blocks:["P1"], at:$at} + (if $k == "" then {} else {resource:$k} end)]}' > "$T/goals/$1.json"
  printf '%s' "$T/goals/$1.json"
}
marker() { # name goal secs-ago: a valid goal-wait marker on hold R1, written that long ago
  mkdir -p "$FLEET_STATE/goal-wait"
  jq -n --arg n "$1" --arg g "$2" --arg at "$(iso_ago "$3")" \
    --argjson m "$(python3 -c 'import os,sys;print(os.path.getmtime(sys.argv[1]))' "$2")" \
    '{lane:$n, goal:$g, goalMtime:$m, calls:["R1"], holds:{R1:"ROUTE"}, at:$at}' > "$FLEET_STATE/goal-wait/$1.json"
}
rechecks() { # desk -> the RECHECK lines in its inbox
  [ -f "$FLEET_STATE/inbox/$1.jsonl" ] || return 0
  jq -r 'select(.text|test("RECHECK")) | .text' "$FLEET_STATE/inbox/$1.jsonl"
}
count() { rechecks "$1" | grep -c . ; }

reset_state  # an empty roster and inbox dir
go=$(holdgoal ho 10800 "TEST SLOT GO" test-slot)   # parked, 3h: rechecked, pinned
gy=$(holdgoal hy 1800 "TEST SLOT GO" test-slot)    # parked, 30m: too young
gr=$(holdgoal hr 18000 "PUBLISH GO")               # retired (status done): never rechecked
gl=$(holdgoal hl 14400 "PUBLISH GO")               # live lane, 4h: rechecked too
gx=$(holdgoal hx 10800 "PR 12 gets a new push" "" outside)  # parked, 3h, on outside: listed, never rechecked (#962)
lvpane=$(mkwin hl)
addlane ho claude worker "$(uid 1)" %901 "$(jq -n --arg g "$go" '{status:"parked",goalFile:$g}')"
addlane hy claude worker "$(uid 2)" %902 "$(jq -n --arg g "$gy" '{status:"parked",goalFile:$g}')"
addlane hr claude worker "$(uid 3)" %903 "$(jq -n --arg g "$gr" '{status:"done",goalFile:$g,retiredAt:"x"}')"
addlane hl claude worker "$(uid 4)" "$lvpane" "$(jq -n --arg g "$gl" '{status:"live",goalFile:$g}')"
addlane hx claude worker "$(uid 5)" %905 "$(jq -n --arg g "$gx" '{status:"parked",goalFile:$g}')"
marker ho "$go" 10800; marker hy "$gy" 1800

# ---- view 1: a parked wait 2h old leads the parked rows with its age, a younger one follows (#713, #886)
bp=$("$ROOT/bin/fleet" burn-pane --json 2>/dev/null)
eq "view 1 pins ho (parked, its wait 3h old)" "ho" "$(jq -r '[.pinned[].name] | join(",")' <<< "$bp")"
eq "the pinned row says parked" "true" "$(jq -r '.pinned[0].parked' <<< "$bp")"
t "the pinned row carries its age (marker time, no 24h use)" bash -c '[ "$(jq -r ".pinned[0].ageSecs" <<< "$1")" -ge 10700 ]' _ "$bp"
eq "hy (30m) stays under the count line, alone" "hy" "$(jq -r '[.parked.waits[].name] | join(",")' <<< "$bp")"
eq "shown counts the pinned parked lane too" "2" "$(jq -r '.parked.shown' <<< "$bp")"
eq "count = shown + hidden" "$(jq -r '.parked.count' <<< "$bp")" "$(jq -r '.parked.shown + .parked.hidden' <<< "$bp")"
txt=$("$ROOT/bin/fleet" burn-pane --width 100 2>/dev/null)
t "the text has ho first under the parked count, marked park, with its age" bash -c 'printf "%s\n" "$1" | grep -A1 "still waiting (shown)" | grep -q "ho .*park .*ROUTE 3h"' _ "$txt"
t "no parked lane is under WAITING ON SOMEONE" bash -c '! printf "%s\n" "$1" | grep -q "WAITING ON SOMEONE"' _ "$txt"

# ---- readonly tick sends nothing
FLEET_TICK_READONLY=1 "$LC" tick >/dev/null 2>&1
eq "FLEET_TICK_READONLY=1: no RECHECK to ROUTE" 0 "$(count ROUTE)"
t "FLEET_TICK_READONLY=1: no throttle file" test ! -e "$FLEET_STATE/hold-recheck.json"

# ---- one tick: RECHECK for the old holds to ROUTE, one HOLDS-DUE digest to DECIDE (#781)
out=$("$LC" tick 2>"$T/tick.err")
r=$(rechecks ROUTE)
t "ROUTE gets RECHECK for ho, with reason, age and its queue place" bash -c 'printf "%s\n" "$1" | grep -qx "RECHECK R1 ho: TEST SLOT GO (3h0[0-9]m) \[test-slot 1 of 2\]"' _ "$r"
t "ROUTE gets RECHECK for the live lane hl" bash -c 'printf "%s\n" "$1" | grep -qx "RECHECK R1 hl: PUBLISH GO (4h0[0-9]m)"' _ "$r"
t "no RECHECK for hy (30m old)" bash -c '! printf "%s\n" "$1" | grep -q " hy:"' _ "$r"
t "no RECHECK for the retired hr" bash -c '! printf "%s\n" "$1" | grep -q " hr:"' _ "$r"
t "no RECHECK for hx, a 3h hold on outside (#962)" bash -c '! printf "%s\n" "$1" | grep -q " hx:"' _ "$r"
t "the HOLDS-DUE digest leaves hx out (#962)" bash -c '! grep -q "hx R1" "$1"' _ "$FLEET_STATE/inbox/DECIDE.jsonl"
eq "DECIDE gets no per-hold RECHECK line (#781)" 0 "$(count DECIDE)"
eq "DECIDE gets one HOLDS-DUE digest naming both" 1 "$(jq -r 'select(.text|test("^HOLDS-DUE 2 holds on ROUTE")) | .text' "$FLEET_STATE/inbox/DECIDE.jsonl" | grep -c 'hl R1' )"
t "the RECHECK is a plain line, not a quiet one (it wakes)" bash -c '[ "$(jq -r "select(.text|test(\"RECHECK\")) | .quiet // false" "$1" | sort -u)" = false ]' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
t "the HOLDS-DUE digest is passive: quiet record-only, no wake (#920)" bash -c '[ "$(jq -r "select(.text|test(\"^HOLDS-DUE\")) | .quiet // false" "$1" | sort -u)" = record-only ]' _ "$FLEET_STATE/inbox/DECIDE.jsonl"
t "tick prints what it sent (stderr)" grep -q "^sent RECHECK R1 ho" "$T/tick.err"
t "tick lists test-slot's waiters, oldest first" bash -c 'printf "%s\n" "$1" | grep -qx "QUEUE test-slot: ho R1 (3h0[0-9]m), hy R1 (30m)"' _ "$out"
t "text tick lists hx's outside wait (#962)" bash -c 'printf "%s\n" "$1" | grep -qx "OUTSIDE hx R1: PR 12 gets a new push (3h0[0-9]m), not rechecked"' _ "$out"
t "no reopen was asked for (FLEET_BIN not called with reopen)" bash -c '! grep -q reopen "$1" 2>/dev/null' _ "$T/fake.log"

# ---- throttle, and --json stays JSON
"$LC" tick --json > "$T/tick.json" 2>/dev/null
t "tick --json stdout is pure JSON" jq -e . "$T/tick.json"
t "tick --json stdout has no OUTSIDE line (#962)" bash -c '! grep -q "^OUTSIDE" "$1"' _ "$T/tick.json"
eq "a second tick within 2h sends nothing more" 2 "$(count ROUTE)"
python3 - "$FLEET_STATE/hold-recheck.json" <<'PY'
import json, sys, time
p = sys.argv[1]; d = json.load(open(p))
json.dump({k: time.time() - 7300 for k in d}, open(p, "w"))
PY
"$LC" tick >/dev/null 2>&1
eq "once 2h passed since the last send, it is sent again" 4 "$(count ROUTE)"
eq "the throttle keeps only open holds" "2" "$(jq 'length' "$FLEET_STATE/hold-recheck.json")"

# ---- an answered hold stops
jq '.openCalls[0].status = "answered"' "$gl" > "$T/x" && mv "$T/x" "$gl"
python3 - "$FLEET_STATE/hold-recheck.json" <<'PY'
import json, sys, time
p = sys.argv[1]; d = json.load(open(p))
json.dump({k: time.time() - 7300 for k in d}, open(p, "w"))
PY
"$LC" tick >/dev/null 2>&1
eq "an answered hold is not rechecked (only ho again)" 5 "$(count ROUTE)"

# ---- fleet-goal wait --resource
gw=$T/goals/fw.json
"$ROOT/bin/fleet-goal" new "$gw" --goal "g fw" --report-to ROUTE >/dev/null 2>&1
t "control: the fixture goal file passes its check" "$ROOT/bin/fleet-goal" check "$gw"
out=$("$ROOT/bin/fleet-goal" wait "$gw" --on ROUTE --reason "TEST SLOT GO" --resource test-slot 2>&1)
eq "wait --resource records the resource on the hold" test-slot "$(jq -r '.openCalls[0].resource' "$gw")"
eq "the hold is R1 on ROUTE" "R1 ROUTE" "$(jq -r '.openCalls[0] | "\(.id) \(.on)"' "$gw")"
out=$("$ROOT/bin/fleet-goal" wait "$gw" --resource test-slot 2>&1); rc=$?
t "--resource without --on is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "go with --on ROUTE"' _ "$rc" "$out"
out=$("$ROOT/bin/fleet-goal" wait "$gw" --on ROUTE --reason x --resource 'a b' 2>&1); rc=$?
t "a resource key with a space is refused" bash -c '[ "$1" != 0 ] && printf "%s" "$2" | grep -q "takes a key"' _ "$rc" "$out"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
