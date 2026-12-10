#!/usr/bin/env bash
# Part of issue #505, first half: sections 1-4 (the same fresh fleet on 0.x and 1.x, every CLI, naming a retired desk,
# an old roles.toml, a desk the human turned off). Setup and helpers: desks_retired_set_common.sh.
. "$(dirname "$0")/desks_retired_set_common.sh"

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

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desks_retired_set.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_retired_set.sh: $FAILS failed"; exit 1
