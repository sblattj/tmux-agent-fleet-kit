#!/usr/bin/env bash
# Part of issue #505 (desks-off.json damaged): section 3 (a fleet that ran, AUTH off when the file broke), kit 0.74.0.
. "$(dirname "$0")/desks_off_damaged_common.sh"

for v in 0.74.0; do
  FLEET=$T/kit-$v/bin/fleet

  # ========================================================= 3. a fleet that ran, with AUTH off when the file broke
  fresh "$v-ran"
  out=$(up)
  if [ "$v" = 1.0.0 ]; then  # rows of old desks that were retired
    jq '. + ([("WATCH", "LEARN", "LISTEN", "BROWSE") as $d | {($d): {name: $d, role: ($d | ascii_downcase), cli: "claude", status: "parked", session_id: "s", dir: "/"}}] | add)' \
      "$FLEET_STATE/roster.json" > "$T/r" && cp "$T/r" "$FLEET_STATE/roster.json"
  fi
  "$FLEET" desks off AUTH --no-compact --yes >/dev/null 2>&1
  t "$v ran: AUTH was turned off" jq -e 'has("AUTH")' "$F"
  kill_desks; cp "$F" "$T/good.json"; damage cut; before=$(sig)
  out=$(tick)
  eq "$v ran: tick lists ROUTE and DECIDE as down" "WARN desks down: deskA (ROUTE dead, DECIDE dead); run fleet desks up" "$(grep '^WARN desks down' <<< "$out")"
  eq "$v ran: tick has the WARN once" 1 "$(warns "$out")"
  out=$("$FLEET" restore --dry-run --no-proof 2>&1)
  t "$v ran: the restore plan leaves AUTH alone and says why" bash -c 'grep -w AUTH <<< "$1" | grep -q "may be off or retired"' _ "$out"
  out=$("$FLEET" restore --no-proof 2>&1 </dev/null)
  eq "$v ran: restore brings back ROUTE and DECIDE" "DECIDE ROUTE " "$(live)"
  eq "$v ran: then tick lists no desk" "" "$(tick | grep '^WARN desks down')"
  out=$(up --resume)
  eq "$v ran: so does desks up --resume" "DECIDE ROUTE " "$(live)"
  echo 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "INBOX"]' > "$RF"
  out=$(up)
  eq "$v ran: a roles.toml desks line starts no other desk" "DECIDE ROUTE " "$(live)"
  t "$v ran: and the run promises no INBOX" bash -c '! grep -q "INBOX starts" <<< "$1"' _ "$out"
  rm -f "$RF"
  out=$("$FLEET" send AUTH hello 2>&1 </dev/null)
  eq "$v ran: a message to AUTH doesn't bring it back" "DECIDE ROUTE " "$(live)"
  eq "$v ran: it waits in AUTH's inbox" 1 "$(grep -c '"hello"' "$FLEET_STATE/inbox/AUTH.jsonl")"
  refused "$v reopen AUTH" "$FLEET" reopen AUTH --no-proof
  refused "$v restart AUTH" "$FLEET" desks restart AUTH
  refused "$v --reopen AUTH" up --only AUTH --reopen AUTH --resume
  for d in WATCH LEARN LISTEN BROWSE; do
    refused "$v --only $d" up --only "$d"
    refused "$v reopen $d" "$FLEET" reopen "$d" --no-proof
  done
  out=$(up --only AUTH,WATCH); rc=$?
  eq "$v ran: the human's own --only AUTH starts it, and not WATCH" "0 AUTH DECIDE ROUTE " "$rc $(live)"
  eq "$v ran: the file is as it was" "$before" "$(sig)"
  for k in deep cut; do  # part of #505: every reader of the file, with one nested too deep for json.load too
    damage "$k"; before=$(sig)
    out=$(FLEET_TICK_NO_UNREAD=1 "$FLEET" tick 2>&1); rc=$?
    eq "$v $k: tick exits 0" 0 "$rc"; t "$v $k: tick shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    out=$("$FLEET" restore --dry-run --no-proof 2>&1); rc=$?
    eq "$v $k: restore --dry-run exits 0" 0 "$rc"; t "$v $k: restore shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    out=$("$FLEET" night on --dry-run 2>&1)
    t "$v $k: night on --dry-run shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    out=$(python3 "$T/kit-$v/lib/fleet_desks_off.py" is-off WATCH 2>&1)
    t "$v $k: the desks-off helper shows no traceback" bash -c '! grep -q Traceback <<< "$1"' _ "$out"
    eq "$v $k: the file is as it was" "$before" "$(sig)"
  done
  cp "$T/good.json" "$F"
  t "$v ran: control: with the file repaired there is no WARN" test "$(warns "$(status; up --dry-run; tick)")" = 0
done

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desks_off_damaged.sh: all assertions"; exit 0; fi
echo "FAIL test_desks_off_damaged.sh: $FAILS failed"; exit 1
