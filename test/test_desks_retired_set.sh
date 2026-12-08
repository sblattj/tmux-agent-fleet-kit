#!/usr/bin/env bash
# Part of issue #505: the desks of a 1.x fleet. Every case runs the real `fleet desks` from a copy of the kit with its own
# VERSION (0.74.0 or 1.0.0), on a private tmux server with temp state and a stub claude; never the live fleet.
# WATCH, LEARN, LISTEN and BROWSE are gone on 1.x when they are marked retired or have no roster row; one with a row and
# no mark works as on 0.x. INBOX is a default desk. `desks up` starts the timer process on 1.x only.
# DESKS_SET_TEST_ROOT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_SET_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
T=$(mktemp -d "${TMPDIR:-/tmp}/dskset.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=dskset-$$ FLEET_TMUX_SESSION=dks FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_COST_MODE=off FLEET_TICK_NO_MESH_SCAN=1
export FLEET_LIVE_GLOB=$T/live/*.jsonl FLEET_STATE=$T/state-none
unset TMUX FLEET_ROLES_FILE
W=$T/work RF=$FLEET_CONFIG_DIR/roles.toml
mkdir -p "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! has "$1" "$2"; }
old_names() { printf '%s\n' "$1" | grep -E 'WATCH|LEARN|LISTEN|BROWSE'; }

cat > "$T/bin/claude" <<'EOS'
#!/usr/bin/env bash
printf '> '
sleep 600
EOS
# the timer process runs its jobs through this one: it only writes down which were started
cat > "$T/bin/jobs" <<EOS
#!/usr/bin/env bash
echo "\$*" >> "$T/jobs.log"
EOS
for c in codex kiro-cli agy; do
  printf '#!/usr/bin/env bash\n[ "${1:-}" != queue ] || exit 0\nprintf "> "\nwhile IFS= read -r _; do clear; printf "> "; done\nsleep 600\n' > "$T/bin/$c"
done
export XDG_CONFIG_HOME=$T/xdg/config XDG_DATA_HOME=$T/xdg/data; mkdir -p "$XDG_CONFIG_HOME/opencode" "$XDG_DATA_HOME"
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q XDG_DATA_HOME=%q\nexec python3 %q "$@"\n' \
  "$T/state-cli-opencode" "$XDG_DATA_HOME" "$HERE/stubs/opencode-desk" > "$T/bin/opencode"
chmod +x "$T/bin/"*
export FLEET_CLAUDE_BIN=$T/bin/claude FLEET_CODEX_BIN=$T/bin/codex FLEET_KIRO_BIN=$T/bin/kiro-cli
export FLEET_AGY_BIN=$T/bin/agy FLEET_OPENCODE_BIN=$T/bin/opencode

for v in 0.74.0 1.0.0; do
  mkdir -p "$T/kit-$v"
  (cd "$ROOT" && tar cf - --exclude ./.git --exclude ./test --exclude __pycache__ .) | tar xf - -C "$T/kit-$v"
  echo "$v" > "$T/kit-$v/VERSION"
done
kit() { FLEET=$T/kit-$1/bin/fleet; }
fresh() { # case name: new state and a new tmux server
  kill_own_tmux "$FLEET_TMUX_SOCKET" >/dev/null 2>&1 || true
  reap_run_procs "$T/state-"
  export FLEET_STATE=$T/state-$1
  mkdir -p "$FLEET_STATE"; rm -f "$RF"
}
up() { "$FLEET" desks up --no-proof --dir "$W" "$@" 2>&1; }
status() { "$FLEET" desks status 2>&1; }
rows() { jq -r 'keys | join(" ")' "$FLEET_STATE/roster.json" 2>/dev/null; }
wins() { tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_name}' 2>/dev/null | LC_ALL=C sort | tr '\n' ' '; }
panes() { tm list-panes -s -t "=$FLEET_TMUX_SESSION" -F '#{window_name} #{pane_id} #{pane_left} #{pane_top}' | LC_ALL=C sort; }
down() { FLEET_TICK_NO_UNREAD=1 "$FLEET" tick --no-hooks 2>/dev/null | grep '^WARN desks down' || true; }
plan() { "$FLEET" restore --dry-run --no-proof 2>&1; }
drop() { tm kill-pane -t "$(jq -r --arg d "$1" '.[$d].pane' "$FLEET_STATE/roster.json")"; }
retire() { # desks: the mark `fleet update` writes
  local d f=$FLEET_STATE/desks-off.json
  [ -s "$f" ] || echo '{}' > "$f"
  for d in "$@"; do
    jq --arg d "$d" '.[$d] = {since: 1, by: "update", retired: true, prior: null}' "$f" > "$f.n" && mv "$f.n" "$f"
  done
}

# =========================================================== 1. the same fresh fleet on 0.x and on 1.x
fresh v0; kit 0.74.0
out=$(up); rc=$?
eq "0.x: exit 0" 0 "$rc"
eq "0.x: every old desk, no INBOX" "AUTH BROWSE DECIDE LEARN LISTEN OUTBOX ROUTE WATCH" "$(rows)"
t "0.x: status says INBOX is opt-in" bash -c 'grep "^INBOX " <<< "$1" | grep -q opt-in' _ "$(status)"

fresh v1; kit 1.0.0
dry=$(up --dry-run)
eq "1.x dry run: no old desk is named" "" "$(old_names "$dry")"
t "1.x dry run: INBOX and OUTBOX are" bash -c 'grep -q INBOX <<< "$1" && grep -q OUTBOX <<< "$1"' _ "$dry"
out=$(up); rc=$?
eq "1.x: exit 0" 0 "$rc"
eq "1.x: the new set, with INBOX" "AUTH DECIDE INBOX OUTBOX ROUTE" "$(rows)"
eq "1.x: windows" "deskA deskB deskC " "$(wins)"
eq "1.x: the run names no old desk" "" "$(old_names "$out")"
t "1.x: no live-call watcher without the switch" hasnot "$out" "live-nudge"
eq "1.x: status names no old desk" "" "$(old_names "$(status)")"
t "1.x: status has INBOX live" bash -c 'grep -q "^INBOX *live (pane %" <<< "$1"' _ "$(status)"
t "INBOX's start text says what to do with a live call" grep -qF "fleet watch live-nudge follow" "$FLEET_STATE/launch/INBOX.txt"
before=$(panes); out=$(up)
eq "1.x: a second run moves no pane" "$before" "$(panes)"
eq "1.x: tick has no desks-down line" "" "$(down)"
drop INBOX
eq "1.x: a closed INBOX is the only desk down" "WARN desks down: deskB (INBOX dead); run fleet desks up" "$(down)"
jq 'del(.INBOX)' "$FLEET_STATE/roster.json" > "$T/r" && cp "$T/r" "$FLEET_STATE/roster.json"
eq "1.x: so is one that never ran" "WARN desks down: deskB (INBOX missing); run fleet desks up" "$(down)"

# =========================================================== 1b. every CLI starts the same set
for c in codex opencode kiro agy; do
  fresh "cli-$c"; want="AUTH DECIDE INBOX OUTBOX ROUTE" n=5
  if [ "$c" = codex ]; then  # codex can't run OUTBOX, on any version: an old desks line that leaves it out
    echo 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH"]' > "$RF"; want="AUTH DECIDE INBOX ROUTE" n=4
  fi
  out=$(up --cli "$c"); rc=$?
  eq "1.x with $c: exit 0" 0 "$rc" ; [ "$rc" = 0 ] || printf '    %s\n' "$out"
  eq "1.x with $c: the new set" "$want" "$(rows)"
  eq "1.x with $c: every desk runs on it and is live" "$c $n" \
    "$(jq -r '[.[].cli] | unique | join(" ")' "$FLEET_STATE/roster.json") $(status | grep -c ' live (pane %')"
done
fresh v1b; up >/dev/null  # claude again, for the next part

# =========================================================== 2. naming a retired desk
for pair in WATCH:ROUTE LEARN:DECIDE LISTEN:INBOX BROWSE:ROUTE; do
  d=${pair%:*} to=${pair#*:}
  out=$(up --only "$d"); rc=$?
  eq "--only $d: exit 1" 1 "$rc"
  t "--only $d: retired, and $to does its work" bash -c 'grep "^$1 " <<< "$3" | grep retired | grep -q "$2"' _ "$d" "$to" "$out"
done
out=$("$FLEET" desks restart WATCH 2>&1); rc=$?
eq "restart WATCH: exit 1" 1 "$rc"
t "restart WATCH: retired" has "$out" "retired"
out=$("$FLEET" desks on WATCH 2>&1); rc=$?
eq "desks on WATCH: exit 1" 1 "$rc"
t "desks on WATCH: retired" has "$out" "retired"
for d in WATCH LEARN LISTEN BROWSE; do
  out=$("$FLEET" launch --no-proof --dir "$W" "$d" prompt "wait" 2>&1); rc=$?
  eq "launch $d: exit 1" 1 "$rc"
  t "launch $d: retired" has "$out" "retired"
done
eq "none of them started a desk" "AUTH DECIDE INBOX OUTBOX ROUTE" "$(rows)"
fresh mixed
out=$(up --only WATCH,ROUTE); rc=$?
eq "--only WATCH,ROUTE: exit 0, ROUTE only" "0 ROUTE" "$rc $(rows)"
t "--only WATCH,ROUTE: says WATCH is retired" bash -c 'grep "^WATCH " <<< "$1" | grep -q retired' _ "$out"

# =========================================================== 3. an old roles.toml
fresh oldfile
echo 'desks = ["ROUTE", "DECIDE", "WATCH", "LEARN"]' > "$RF"; cp "$RF" "$T/rf.before"
out=$(up); rc=$?
eq "old desks line: exit 0, INBOX in place of WATCH" "0 DECIDE INBOX ROUTE" "$rc $(rows)"
eq "old desks line: one line about it" 1 "$(grep -c "roles.toml desks names WATCH, LEARN: retired" <<< "$out")"
t "old desks line: the file is not changed" cmp "$RF" "$T/rf.before"
eq "old desks line: tick has no desks-down line" "" "$(down)"
drop INBOX
eq "old desks line: tick misses a closed INBOX" "WARN desks down: deskB (INBOX dead); run fleet desks up" "$(down)"
t "old desks line: restore brings INBOX back" bash -c 'grep -w INBOX <<< "$1" | grep -q "desk pane dead"' _ "$(plan)"
fresh noinbox
echo 'desks = ["ROUTE", "DECIDE"]' > "$RF"
out=$(up)
eq "a desks line without WATCH, LISTEN or INBOX: INBOX stays down" "DECIDE ROUTE" "$(rows)"
eq "and tick doesn't miss it" "" "$(down)"
t "and the run says how to start it" has "$out" "INBOX not in roles.toml desks: left down (add INBOX to that line"

# =========================================================== 4. a desk the human turned off
fresh off
echo '{"INBOX": {"since": 1, "by": "human"}, "OUTBOX": {"since": 1, "by": "human"}}' > "$FLEET_STATE/desks-off.json"
out=$(up)
eq "INBOX and OUTBOX off: they stay down" "AUTH DECIDE ROUTE" "$(rows)"
t "INBOX off: the line says how to turn it on" has "$out" "fleet desks on INBOX"
t "OUTBOX off: the same" has "$out" "fleet desks on OUTBOX"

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
