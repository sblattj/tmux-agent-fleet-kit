#!/usr/bin/env bash
# Part 1 of issue #505 (desks-off.json damaged): section 1 (a fleet that never ran, each kind of damage) and section 2 (a worker's launch), both kit versions.
. "$(dirname "$0")/desks_off_damaged_common.sh"

for v in 0.74.0 1.0.0; do
  FLEET=$T/kit-$v/bin/fleet
  # ========================================================= 1. a fleet that never ran, each kind of damage
  for k in $KINDS; do
    fresh "$v-$k"; damage "$k"; before=$(sig)
    out=$(up); rc=$?
    eq "$v $k: desks up exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
    eq "$v $k: ROUTE and DECIDE start, nothing else" "DECIDE ROUTE " "$(live)"
    eq "$v $k: one WARN" 1 "$(warns "$out")"
    t "$v $k: it names the file" has "$out" "$F"
    t "$v $k: and shows valid content" has "$out" '"retired": true'
    out=$(status); rc=$?
    eq "$v $k: status exits 0 with one WARN" "0 1" "$rc $(warns "$out")"
    out=$("$FLEET" desks off-list); rc=$?
    eq "$v $k: off-list exits 0 with one WARN" "0 1" "$rc $(warns "$out")"
    t "$v $k: off-list doesn't say that no desk is off" bash -c '! grep -q "no desk is off" <<< "$1"' _ "$out"
    eq "$v $k: the file is as it was" "$before" "$(sig)"
    [ "$k" != mode000 ] || chmod 600 "$F"
  done

  # ========================================================= 2. a worker's launch brings up ROUTE and DECIDE
  fresh "$v-launch"; damage cut; echo hello > "$T/p.md"
  out=$("$FLEET" launch --dir "$W" --no-proof w1 prompt "$T/p.md" 2>&1 </dev/null); rc=$?
  eq "$v launch: exit 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out"
  eq "$v launch: one WARN" 1 "$(warns "$out")"
  eq "$v launch: ROUTE, DECIDE and the lane" "DECIDE ROUTE w1" "$(jq -r 'keys | join(" ")' "$FLEET_STATE/roster.json")"
done

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desks_off_damaged.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_off_damaged.sh: $FAILS failed"; exit 1
