#!/usr/bin/env bash
# Issue #1053: an approved send while the fleet is paused. It is refused before the adapter runs, neither pause nor
# resume touches an approval, nothing goes out by itself after the resume, and the usual checks count again: an old
# approval is refused, a fresh one goes out once. Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

config true true
A=$FLEET_STATE/outbox/approvals.jsonl
sum() { cksum < "$A"; }
for id in fresh old; do
  printf 'message %s\n' "$id" > "$T/$id.txt"
  ob add "$id" --app teams --chat "chat-$id" --thread "t-$id" --text-file "$T/$id.txt" >/dev/null; ob verify "$id" >/dev/null
  preview "$id"; t "DECIDE approves $id" approve "$id"
done
before=$(sum); ledger=$(cksum < "$L")

"$FLEET" pause --wait 0 --no-tell > "$T/pause.txt" 2>&1; eq "the pause is on" 0 "$?"
eq "pausing changed no approval" "$before" "$(sum)"
refused "a send is refused while paused" send fresh
t "it says why and what to do" grep -qF "the fleet is paused; nothing was sent and the approval still counts" "$T/refusal"
t "it says who ends the pause" grep -qF "after fleet resume (ROUTE or the human runs it)" "$T/refusal"
eq "the adapter never ran" 0 "$(invocations)"
eq "the draft is unchanged" "$ledger" "$(cksum < "$L")"
printf '{' > "$FLEET_STATE/pause.json"
refused "a half-written pause.json holds a send too" send fresh
eq "the adapter still never ran" 0 "$(invocations)"

"$FLEET" resume > "$T/resume.txt" 2>&1; eq "the resume works" 0 "$?"
eq "resuming changed no approval" "$before" "$(sum)"
eq "and sent nothing by itself" 0 "$(invocations)"

jq -c 'if .id == "old" then .at = "2000-01-01T00:00:00Z" else . end' "$A" > "$A.t" && mv "$A.t" "$A"
refused "an approval that got too old is refused after the resume" send old
eq "nothing went out for it" 0 "$(invocations)"
send fresh > "$T/out.txt" 2>&1; eq "a fresh one goes out" 0 "$?" || cat "$T/out.txt"
eq "once" 1 "$(invocations)"
refused "and never twice" send fresh
eq "still once" 1 "$(invocations)"
[ "$FAILS" = 0 ] || { echo "$FAILS FAILED"; exit 1; }
echo "ALL PASS"
