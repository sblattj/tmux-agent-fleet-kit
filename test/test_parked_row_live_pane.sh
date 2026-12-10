#!/usr/bin/env bash
# Issue #337: a desk whose roster row says parked while its pane is alive. `fleet cleanup --apply` marks a dead desk
# parked; `fleet desks up` brings it back through the launcher, which used to merge the row without a status, so the
# row stayed parked. A message then ran `fleet reopen`, the launcher died on "already live" and the desk was never
# woken ("reopen FAILED"). (1) desks up over a parked desk row leaves it live; (2) a message to a live desk whose row
# still says parked (an older kit wrote it) wakes it with no FAILED and heals the row, with no reopen; (3) control: a
# parked row whose pane is really gone is still reopened; (4) issue #556: `fleet tick` heals a desk row that says parked over
# its live pane, with no message, but not a desk turned off (4b); (5) control: a parked desk whose pane is gone stays parked through a tick. Real `fleet desks up`, `fleet cleanup` and `fleet send` on a
# private tmux server with a stub claude, temp state and homes. PARKED_LIVE_TEST_KIT runs another tree (a red run
# against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${PARKED_LIVE_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/pklive.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=pklive-$$
export FLEET_TMUX_SESSION=pkl
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CLAUDE_CONFIG_DIR=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_ROLES_FILE=$T/absent/roles.toml
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_WAKE_SPAWN=0 FLEET_WAKE_QUIET=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN CLAUDECODE
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude (paths baked in: a tmux window does not inherit this shell's env): record argv per lane, then idle
cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" >> "$T/argv/\$n"
printf '\342\235\257 '
exec sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
alive() { tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
launches() { [ -f "$T/argv/ROUTE" ] && grep -c -x -- '-n' "$T/argv/ROUTE" || echo 0; }
# the message's reopen runs $FLEET_BIN; this wrapper adds --no-proof to it (a stub claude has no session to prove)
cat > "$T/bin/fleet-np" <<EOF
#!/usr/bin/env bash
if [ "\$1" = reopen ]; then exec "$FLEET" "\$@" --no-proof; fi
exec "$FLEET" "\$@"
EOF
chmod +x "$T/bin/fleet-np"
export FLEET_BIN=$T/bin/fleet-np
# the result line only (stdout); the mesh log lines go to stderr, into $T/send.err
send() { FLEET_NAME=tester "$FLEET" send ROUTE "$1" 2>>"$T/send.err"; }

out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE 2>&1); rc=$?
t "desks up ROUTE,DECIDE (stub claude) exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
for n in ROUTE DECIDE; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
P0=$(rget ROUTE pane)
t "ROUTE's first pane is alive" alive "$P0"

# ---- (1) cleanup parks the dead desk; desks up brings it back live
tm kill-pane -t "$P0"
out=$("$LC" cleanup --apply 2>&1); rc=$?
t "cleanup --apply exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "(1) control: cleanup marked the dead ROUTE parked" parked "$(rget ROUTE status)"
out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE 2>&1); rc=$?
t "(1) desks up again exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
P1=$(rget ROUTE pane)
t "(1) ROUTE's new pane is alive" alive "$P1"
eq "(1) desks up over a parked desk row leaves it live" live "$(rget ROUTE status)"
eq "(1) and clears parkedAt" "" "$(rget ROUTE parkedAt)"

# ---- (2) a live desk whose row still says parked (an older kit's launch) is woken, healed, never reopened
jq '.ROUTE.status = "parked" | .ROUTE.parkedAt = "2026-11-30T10:00:00Z"' "$R" > "$R.t" && mv "$R.t" "$R"
n0=$(launches)
res=$(send "hello from the other box")
echo "    (2) result: $res"
t "(2) the message is delivered" has "$res" "delivered tester -> ROUTE"
t "(2) no FAILED in the result" hasnot "$res" "FAILED"
t "(2) no reopen in the result" hasnot "$res" "reopen"
eq "(2) the row is healed to live" live "$(rget ROUTE status)"
eq "(2) same pane, nothing relaunched" "$P1" "$(rget ROUTE pane)"
eq "(2) the stub claude was not launched again" "$n0" "$(launches)"
t "(2) the inbox holds the message" grep -qF "hello from the other box" "$FLEET_STATE/inbox/ROUTE.jsonl"

# ---- (3) control: a parked row whose pane is gone is still reopened
tm kill-pane -t "$P1"
jq '.ROUTE.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
res=$(send "back to work")
echo "    (3) result: $res"
t "(3) a parked desk with its pane gone is reopened" has "$res" "reopened ROUTE"
t "(3) no FAILED" hasnot "$res" "FAILED"
P3=$(rget ROUTE pane)
t "(3) ROUTE has a new live pane" alive "$P3"
eq "(3) and its row is live" live "$(rget ROUTE status)"

# ---- (4) issue #556: fleet tick heals a desk row that says parked over its live pane, with no message and no relaunch
PD=$(rget DECIDE pane)
t "(4) DECIDE's pane is alive" alive "$PD"
jq '.DECIDE.status = "parked" | .DECIDE.parkedAt = "2026-11-30T10:00:00Z"' "$R" > "$R.t" && mv "$R.t" "$R"
eq "(4) control: the row says parked before the tick" parked "$(rget DECIDE status)"
out=$("$FLEET" tick 2>"$T/tick.err"); rc=$?
err=$(cat "$T/tick.err")
t "(4) fleet tick exits 0" test $rc -eq 0 || printf '    %s\n' "$out" "$err"
eq "(4) tick heals the desk row to live" live "$(rget DECIDE status)"
eq "(4) and clears parkedAt" "" "$(rget DECIDE parkedAt)"
eq "(4) same pane, nothing relaunched" "$PD" "$(rget DECIDE pane)"
t "(4) tick says what it healed, on stderr" has "$err" "healed DECIDE"
t "(4) and not on stdout" hasnot "$out" "healed DECIDE"
# the same heal under --json: stdout stays one JSON document
jq '.DECIDE.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
jsn=$("$FLEET" tick --json 2>"$T/tick.err")
eq "(4) tick --json heals it too" live "$(rget DECIDE status)"
t "(4) tick --json says so on stderr" grep -qF "healed DECIDE" "$T/tick.err"
t "(4) and its stdout stays JSON" jq -e . <<< "$jsn"

# ---- (4b) a desk turned off with fleet desks off is left as it is, as deliver leaves it
jq '.DECIDE.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
printf '{"DECIDE":{}}\n' > "$FLEET_STATE/desks-off.json"
"$FLEET" tick >/dev/null 2>&1
eq "(4b) tick leaves an off desk's parked row alone" parked "$(rget DECIDE status)"
rm -f "$FLEET_STATE/desks-off.json"

# ---- (5) control: a desk row that says parked over a dead pane stays parked through a tick
tm kill-pane -t "$PD"
jq '.DECIDE.status = "parked"' "$R" > "$R.t" && mv "$R.t" "$R"
"$FLEET" tick >/dev/null 2>&1
eq "(5) a parked desk with its pane gone stays parked" parked "$(rget DECIDE status)"

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "FAILS=$FAILS"; exit 1; }
