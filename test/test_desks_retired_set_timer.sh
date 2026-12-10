#!/usr/bin/env bash
# Part of issue #505, second half: sections 5-8 (during an update, the live-call watcher, the timer process,
# a 1.x kit whose VERSION can't be read). Setup and helpers: desks_retired_set_common.sh.
. "$(dirname "$0")/desks_retired_set_common.sh"

# =========================================================== 5. during an update: rows, then marks
fresh update; kit 0.74.0
up >/dev/null
kit 1.0.0
before=$(panes); out=$(up)
eq "1.x code, old desks live and unmarked: no pane moves" "$before" "$(panes)"
t "and INBOX is not started yet" hasnot "$(rows)" INBOX
t "and status still shows WATCH live" bash -c 'grep -q "^WATCH *live" <<< "$1"' _ "$(status)"
eq "and tick has no desks-down line" "" "$(down)"
p=$(jq -r .WATCH.pane "$FLEET_STATE/roster.json"); tm kill-pane -t "$p"
eq "an unmarked WATCH that is closed is down" "WARN desks down: deskB (WATCH dead); run fleet desks up" "$(down)"
out=$(up --only WATCH)
t "an unmarked WATCH with a row can still be started" bash -c 'grep -q "^WATCH *live" <<< "$1"' _ "$(status)"
for d in WATCH LEARN LISTEN BROWSE; do tm kill-pane -t "$(jq -r --arg d "$d" '.[$d].pane' "$FLEET_STATE/roster.json")"; done
retire WATCH LEARN LISTEN BROWSE
out=$(up)
t "marked: INBOX starts" bash -c 'grep -q "^INBOX *live" <<< "$1"' _ "$(status)"
eq "marked: status names no old desk" "" "$(old_names "$(status)")"
eq "marked: tick has no desks-down line" "" "$(down)"
t "marked: restore says WATCH is retired, not how to turn it on" bash -c 'grep -w WATCH <<< "$1" | grep retired | grep -qv "desks on"' _ "$(plan)"
t "marked: the rows stay for a rollback" has "$(rows)" WATCH
out=$(up --only WATCH --reopen WATCH --resume); rc=$?
eq "marked: a reopen of WATCH is refused" 1 "$rc"
t "marked: with the retired text, not 'desks on'" bash -c 'grep -q retired <<< "$1" && ! grep -q "desks on" <<< "$1"' _ "$out"

# =========================================================== 6. the live-call watcher belongs to INBOX, behind its switch
fresh nudge
echo '{"inbox": true}' > "$FLEET_STATE/live-nudge.json"
t "switch on: desks up starts the watcher" has "$(up --dry-run)" "watch live-nudge ensure"
echo '{"inbox": false}' > "$FLEET_STATE/live-nudge.json"
t "switch off: it does not" hasnot "$(up --dry-run)" "watch live-nudge ensure"

# =========================================================== 7. the timer process
unset FLEET_SCHEDULE_SPAWN
export FLEET_BIN=$T/bin/jobs FLEET_SCHEDULE_SCALE=0.01
bg() { tm has-session -t "=$FLEET_TMUX_SESSION-bg" 2>/dev/null; }
fresh timer0; kit 0.74.0
out=$(up --only ROUTE)
t "0.x: no timer process" hasnot "$out" "schedule: started"
t "0.x: no background session" bash -c '! tmux -L "$1" has-session -t "=$2-bg"' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
kit 1.0.0
echo '{"WATCH": {"cli": "claude", "status": "parked", "role": "watch"}}' > "$T/row"
jq -s '.[0] * .[1]' "$FLEET_STATE/roster.json" "$T/row" > "$T/r" && cp "$T/r" "$FLEET_STATE/roster.json"
out=$(up --only ROUTE)
t "1.x with an unmarked WATCH row: no timer process" hasnot "$out" "schedule: started"
retire WATCH
out=$(up --only ROUTE --dry-run)
t "1.x dry run: no timer process" bash -c '! tmux -L "$1" has-session -t "=$2-bg"' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
out=$(up --only ROUTE)
t "1.x: desks up starts it and says so" has "$out" "schedule: started"
t "1.x: in its own tmux session" bg
i=0; while [ ! -s "$T/jobs.log" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i+1)); done
t "1.x: it runs jobs" test -s "$T/jobs.log"
out=$(up --only ROUTE)
t "1.x: a second run starts no second one" hasnot "$out" "schedule: started"
t "schedule stop succeeds" "$FLEET" schedule stop
t "after a stop it is gone" bash -c '! "$1" schedule status' _ "$FLEET"
out=$(up --only ROUTE)
t "a stopped timer process stays down" hasnot "$out" "schedule: started"
schedule_procs() {
  ps -axww -o command= | SCHEDULE_SCRIPT="$T/kit-1.0.0/lib/fleet_schedule.py" \
    awk 'index($0, ENVIRON["SCHEDULE_SCRIPT"])'
}
# stop waits for the supervisor and job locks. The tmux wrapper still has to reap the supervisor.
i=0
while [ "$i" -lt 50 ] && [ -n "$(schedule_procs)" ]; do
  sleep 0.1
  i=$((i + 1))
done
eq "nothing of it is left running" "" "$(schedule_procs)"

# =========================================================== 8. a 1.x kit whose VERSION can't be read
kit 1.0.0; V=$T/kit-1.0.0/VERSION
for bad in missing empty v1.0.0 x byte mode000; do
  fresh "ver-$bad"
  case $bad in
    missing) rm -f "$V" ;;
    empty) : > "$V" ;;
    byte) printf '1.0.0\377\n' > "$V" ;;
    mode000) chmod 000 "$V" ;;
    *) echo "$bad" > "$V" ;;
  esac
  dry=$(up --dry-run)
  eq "VERSION $bad: the dry run names no old desk" "" "$(old_names "$dry")"
  out=$("$FLEET" launch --no-proof --dir "$W" WATCH prompt "wait" 2>&1); rc=$?
  eq "VERSION $bad: launch WATCH exit 1" 1 "$rc"
  t "VERSION $bad: launch WATCH says retired" has "$out" "retired"
  chmod 644 "$V" 2>/dev/null; echo 1.0.0 > "$V"
done
fresh lower
out=$("$FLEET" launch --no-proof --dir "$W" watch prompt "wait" 2>&1); rc=$?
eq "launch watch (lower case): exit 1" 1 "$rc"
t "launch watch (lower case): retired" has "$out" "retired"
eq "launch watch (lower case): no row" "" "$(rows)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desks_retired_set.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_retired_set.sh: $FAILS failed"; exit 1
