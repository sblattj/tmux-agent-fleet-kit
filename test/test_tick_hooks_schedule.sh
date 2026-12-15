#!/usr/bin/env bash
# Issue #787: the timed tick hooks (cron and expiry wakes, register_renew, the overdue WARN, hold rechecks on ROUTE, the
# relay restart) run on `fleet schedule`'s timer while nobody runs `fleet tick`, and never wake a desk twice when a tick
# runs too.
# The box: INBOX parked by idle_park (roles.toml idle_park inbox 15m, wake inbox cron:15m), its last wake 30 minutes
# ago, and nobody ticking. The real supervisor (lib/fleet_schedule.py run, FLEET_SCHEDULE_SCALE=0.01) runs every job
# through a stub FLEET_BIN that passes `tick` to the kit and does nothing for the other verbs. The mesh send is the
# FLEET_TICK_HOOKS_SEND seam, so nothing reopens and no tmux server is started (FLEET_TMUX_SOCKET names a private one).
# TSH_KIT runs another tree (the red run against v1.0.22). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${TSH_KIT:-$HERE/..}
T=$(mktemp -d "${TMPDIR:-/tmp}/tkhs.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
. "$HERE/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=tkhs-$$
export FLEET_TMUX_SESSION=tkhs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1 FLEET_COST_MODE=off
export FLEET_ROLES_FILE=$T/roles.toml
export FLEET_SCHEDULE_SCALE=0.01
unset FLEET_ROLE FLEET_NAME TMUX FLEET_NO_DESKS FLEET_COST_MODE_PARTS FLEET_TICK_HOOKS_RENEW FLEET_TICK_READONLY
mkdir -p "$FLEET_STATE/logs" "$FLEET_CLAUDE_HOME" "$CODEX_HOME" "$KIRO_HOME" "$FLEET_AGY_HOME" "$FLEET_CONFIG_DIR" "$T/bin"

SUP=
stop_schedule() {
  [ -n "$SUP" ] || return 0
  python3 "$KIT/lib/fleet_schedule.py" stop >/dev/null 2>&1
  local i=0
  while kill -0 "$SUP" 2>/dev/null && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
  kill "$SUP" 2>/dev/null
  SUP=
}
cleanup() {
  local rc=$?
  stop_schedule
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

until_t() { # label secs cmd...: poll the condition, never a fixed wait
  local label=$1 secs=$2 end; shift 2
  end=$(( $(date +%s) + secs ))
  while [ "$(date +%s)" -le "$end" ]; do "$@" >/dev/null 2>&1 && { echo "PASS $label"; return 0; }; sleep 0.2; done
  echo "FAIL $label (not within ${secs}s)"; FAILS=$((FAILS+1)); return 1
}

NOW=1800000000
iso() { python3 -c 'import sys,time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(sys.argv[1]))))' "$1"; }
export FLEET_NOW=$NOW
SENT=$T/send.log
FAILTO=$T/send-fails  # names the send stub refuses, one per line
: > "$FAILTO"
cat > "$T/bin/send" <<EOF
#!/bin/sh
grep -qx "\$2" "$FAILTO" && exit 1
printf '%s|%s|%s\n' "\$1" "\$2" "\$3" >> "$SENT"
EOF
chmod +x "$T/bin/send"
export FLEET_TICK_HOOKS_SEND=$T/bin/send
# the timer's FLEET_BIN: `tick` goes to the kit, every other job (pr, learn, calendar, ...) does nothing here
cat > "$T/bin/fleet" <<EOF
#!/bin/sh
case "\$1" in tick) exec "$KIT/bin/fleet" "\$@" ;; *) exit 0 ;; esac
EOF
chmod +x "$T/bin/fleet"

printf '[idle_park]\ninbox = "15m"\n[wake]\ninbox = "cron:15m"\n' > "$FLEET_ROLES_FILE"
R=$FLEET_STATE/roster.json
printf '{"INBOX": {"name": "INBOX", "cli": "claude", "role": "inbox", "mode": "desk", "status": "parked", "idleParked": true, "session_id": "00000000-0000-4000-8000-000000000787", "at": "2026-01-01T00:00:00Z"}}\n' > "$R"
printf '{"INBOX": "%s"}\n' "$(iso $((NOW - 1800)))" > "$FLEET_STATE/wake.json"
wakes() { cat "$SENT" 2>/dev/null | grep -c '|INBOX|WAKE'; }
rechecks() { jq -r .text "$FLEET_STATE/inbox/ROUTE.jsonl" 2>/dev/null | grep -c '^RECHECK R1 W787'; }

# 1. nobody ticks: the timer alone wakes INBOX (red on v1.0.22: its schedule has no job for the tick hooks)
FLEET_BIN=$T/bin/fleet python3 "$KIT/lib/fleet_schedule.py" run > "$T/sup.out" 2>&1 &
SUP=$!
until_t "no fleet tick for 30 min: the schedule wakes the cron:15m INBOX" 20 grep -q '|INBOX|WAKE (roles.toml wake cron:15m)' "$SENT"
until_t "the timer job recorded a good run" 10 bash -c 'grep -q "\"result\": \"ok\"" "$1"' _ "$FLEET_STATE/schedule/tick-hooks.json"
eq "wake.json holds the timer's wake" "$(iso $NOW)" "$(jq -r .INBOX "$FLEET_STATE/wake.json" 2>/dev/null)"
# the job keeps running on its interval (1.2 s here): the same clock, so no second wake
until_t "the job ran again" 10 bash -c '[ "$(jq -r ".startedAt" "$1")" != "$2" ]' _ "$FLEET_STATE/schedule/tick-hooks.json" "$(jq -r .startedAt "$FLEET_STATE/schedule/tick-hooks.json" 2>/dev/null)"
stop_schedule
eq "one wake for one interval while the timer keeps running" 1 "$(wakes)"

# 2. ROUTE ticks too, inside the same interval: no second wake
FLEET_NOW=$((NOW + 60)) "$KIT/bin/fleet" tick > "$T/tick.out" 2>&1
eq "a fleet tick in the same interval sends no second wake" 1 "$(wakes)"
t "the tick still printed its table" grep -q INBOX "$T/tick.out"

# 3. a tick and the job at once: the one that finds the hooks lock held skips, so still one wake
printf '{"INBOX": "%s"}\n' "$(iso $((NOW - 1800)))" > "$FLEET_STATE/wake.json"
python3 - "$FLEET_STATE/tick-hooks.lock" "$T/locked" <<'PY' &
import fcntl, os, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f.fileno(), fcntl.LOCK_EX)
open(sys.argv[2], "w").close()
end = time.time() + 30
while os.path.exists(sys.argv[2]) and time.time() < end:
    time.sleep(0.05)
PY
LOCKER=$!
until_t "a stand-in tick holds the hooks lock" 10 test -f "$T/locked"
"$KIT/bin/fleet" tick --hooks-only > "$T/ho1.out" 2>&1
eq "--hooks-only with the lock held sends nothing" 1 "$(wakes)"
rm -f "$T/locked"; wait "$LOCKER" 2>/dev/null
"$KIT/bin/fleet" tick --hooks-only > "$T/ho2.out" 2>&1
eq "--hooks-only once the lock is free sends the wake" 2 "$(wakes)"
t "--hooks-only prints the wake line" grep -q '^WAKE INBOX (cron:15m' "$T/ho2.out"
t "--hooks-only prints no table" bash -c '! grep -q "LAST-ACTIVE" "$1"' _ "$T/ho2.out"

# 4. hooks only wake, remind and warn: a worker due to park is not parked, and the roster is not rewritten
cp "$R" "$T/roster.before"
jq '.W787 = {name:"W787",cli:"claude",role:"worker",mode:"goal",status:"live",session_id:"00000000-0000-4000-8000-000000000788",at:"2026-01-01T00:00:00Z"}' "$R" > "$R.t" && mv "$R.t" "$R"
cp "$R" "$T/roster.before"
FLEET_NOW=$((NOW + 3600)) "$KIT/bin/fleet" tick --hooks-only > "$T/ho3.out" 2>&1
t "--hooks-only leaves the roster as it was" cmp -s "$R" "$T/roster.before"

# 5. a desk whose wake keeps failing: the WARN reaches ROUTE once per streak (the timer's output has no reader)
: > "$SENT"; echo INBOX > "$FAILTO"
printf '{"INBOX": "%s"}\n' "$(iso $((NOW - 5 * 900)))" > "$FLEET_STATE/wake.json"
"$KIT/bin/fleet" tick --hooks-only > "$T/ho4.out" 2>&1
t "the failed wake prints the overdue WARN" grep -q '^WARN wake INBOX: cron:15m is overdue' "$T/ho4.out"
eq "--hooks-only tells ROUTE about the overdue desk" 1 "$(grep -c '|ROUTE|WARN wake INBOX' "$SENT")"
FLEET_NOW=$((NOW + 120)) "$KIT/bin/fleet" tick --hooks-only > "$T/ho5.out" 2>&1
t "the next run still prints the WARN" grep -q '^WARN wake INBOX' "$T/ho5.out"
eq "ROUTE is told once per streak, not every 2 minutes" 1 "$(grep -c '|ROUTE|WARN wake INBOX' "$SENT")"
FLEET_NOW=$((NOW + 1200)) "$KIT/bin/fleet" tick > "$T/tick2.out" 2>&1
eq "a plain fleet tick prints the WARN to ROUTE's own pane and sends no copy" 1 "$(grep -c '|ROUTE|WARN wake INBOX' "$SENT")"
: > "$FAILTO"
FLEET_NOW=$((NOW + 2400)) "$KIT/bin/fleet" tick --hooks-only > "$T/ho6.out" 2>&1
eq "the wake works again" 1 "$(grep -c '|INBOX|WAKE' "$SENT")"
echo INBOX > "$FAILTO"
FLEET_NOW=$((NOW + 2400 + 5 * 900)) "$KIT/bin/fleet" tick --hooks-only > "$T/ho7.out" 2>&1
eq "a new streak tells ROUTE again" 2 "$(grep -c '|ROUTE|WARN wake INBOX' "$SENT")"
: > "$FAILTO"

# 6. a hold on ROUTE 3h old gets its RECHECK from the timer, once, also with a tick right after
G=$T/w787.goal.json
printf '{"goal": "x", "openCalls": [{"id": "R1", "on": "ROUTE", "status": "open", "question": "PUBLISH GO", "at": "%s"}], "done": []}\n' \
  "$(python3 -c 'import time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 3600)))')" > "$G"
jq --arg g "$G" '.W787 += {status:"parked", goalFile:$g}' "$R" > "$R.t" && mv "$R.t" "$R"
"$KIT/bin/fleet" tick --hooks-only > "$T/ho8.out" 2>&1
eq "--hooks-only sends ROUTE the RECHECK" 1 "$(rechecks)"
"$KIT/bin/fleet" tick > "$T/tick3.out" 2>&1
eq "a fleet tick right after sends no second RECHECK" 1 "$(rechecks)"

# 7. `fleet schedule status` lists the job
python3 "$KIT/lib/fleet_schedule.py" status > "$T/status.out" 2>&1
t "fleet schedule status lists tick-hooks" grep -q tick-hooks "$T/status.out"

[ "$FAILS" = 0 ] || { echo "FAILS=$FAILS"; for f in sup.out tick.out ho2.out ho4.out ho8.out; do echo "--- $f"; cat "$T/$f" 2>/dev/null; done; exit 1; }
echo "ALL PASS"
