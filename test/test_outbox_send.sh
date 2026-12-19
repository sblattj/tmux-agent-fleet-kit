#!/usr/bin/env bash
# Issue #151, part 2 of 6: failed, unconfirmed, expired and dropped sends, malformed adapter output, torn journals and
# the whosaid card with typed-turn approval. Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

# part 1 left the adapter configured and ran one send; this part counts from there (invocations is 2 after its first send)
config true true
printf '{}\n' > "$T/sent.log"
LOGF=$FLEET_STATE/outbox/log.jsonl
printf 'third message\n' > "$T/m4.txt"
ob add m4 --app teams --chat sam --thread t-m4 --text-file "$T/m4.txt" >/dev/null; ob verify m4 >/dev/null
preview m4; t "DECIDE approves a separate draft" approve m4
: > "$T/send-fails"
refused "a failing adapter exits 1" send m4
# #600: the failure shows the adapter's exit code and stderr tail, never the message text
t "the failure shows the adapter's exit code and stderr" bash -c 'grep -qF "exit 1, stderr: adapter details must stay private" "$1"' _ "$T/refusal"
t "the failure shows no message text" bash -c '! grep -qF "third message" "$1"' _ "$T/refusal"
rm -f "$T/send-fails"
refused "a restarted OUTBOX cannot retry an ambiguous send" send m4
refused "replaying the human command cannot authorize another attempt" approve m4
eq "the failed attempt invoked the adapter exactly once" 2 "$(invocations)"
t "the log has a send-failed row" jq -se 'map(select(.event=="send-failed" and .id=="m4")) | length == 1' "$LOGF"
ob drop m4 >/dev/null
printf 'fifth message\n' > "$T/m10.txt"
ob add m10 --app teams --chat bo --thread t-m10 --text-file "$T/m10.txt" >/dev/null; ob verify m10 >/dev/null
preview m10; t "DECIDE approves the unconfirmed-exit fixture" approve m10
: > "$T/send-unconfirmed"
out=$(send m10 2>&1); rc=$?
eq "an unconfirmed send exits 0" 0 "$rc"
t "it warns that delivery is unclear" has "$out" "WARN m10 delivery unclear"
eq "an unconfirmed send is marked delivery-unclear" delivery-unclear "$(state m10)"
t "the log records the unconfirmed result" jq -se 'any(.[]; .event=="send-unconfirmed" and .id=="m10")' "$LOGF"
t "the default list shows unclear delivery for reconciliation" jq -e 'any(.[]; .id=="m10" and .state=="delivery-unclear")' <<<"$(ob ll --json)"
t "show reports unclear delivery too" jq -e '.state=="delivery-unclear"' <<<"$(ob show m10 --json)"
rm -f "$T/send-unconfirmed"
refused "an unconfirmed send is never replayed" send m10

# Expired and dropped approvals, and malformed adapter output.
add_fixture() {
  ob add "$1" --app teams --chat "chat-$1" --thread "t-$1" --text-file "$T/m4.txt" >/dev/null &&
    ob verify "$1" >/dev/null
}
add_fixture expiry
preview expiry
t "DECIDE can grant a time-bounded approval" approve expiry
expired_number=$number
expired_label=$send_label
AP=$FLEET_STATE/outbox/approvals.jsonl
jq -c 'if .id == "expiry" then .at = "2000-01-01T00:00:00Z" else . end' "$AP" > "$T/aged-history"
mv "$T/aged-history" "$AP"
refused "an approval expires at two hours" send expiry
preview expiry
eq "expiry keeps the preview number (#950)" "$expired_number" "$number"
t "expiry rotates the send words to the next letter" test "$send_label" != "$expired_label"
refused "expired words cannot authorize the replacement preview" as_decide approve expiry --version "$version" --words "send $expired_number"
t "fresh words authorize the replacement preview" approve expiry
t "the replacement approval dispatches" send expiry
add_fixture dropped
preview dropped
t "DECIDE can approve before the test drop" approve dropped
t "drop closes the draft" ob drop dropped
printf '[{"id":"dropped","chat":"chat-dropped","state":"verified"}]\n' > "$T/drop-list.json"
jq --arg f "$T/drop-list.json" '.adapter.list=["cat",$f]' "$CFG" > "$T/set-config"
mv "$T/set-config" "$CFG"
ob sync >/dev/null
eq "sync cannot revive a locally dropped draft" dropped "$(state dropped)"
refused "a dropped draft cannot spend its old approval" send dropped
for mode in invalid bad-bytes; do
  add_fixture "$mode"
  preview "$mode"; t "fixture $mode is approved" approve "$mode"
  : > "$T/send-$mode"
  refused "$mode adapter response leaves the send unclear" send "$mode"
  rm -f "$T/send-$mode"
  eq "$mode recorded delivery-unclear" delivery-unclear "$(state "$mode")"
  t "$mode recorded a failed dispatch" jq -se --arg id "$mode" 'any(.[]; .event=="send-failed" and .id==$id)' "$LOGF"
  refused "an unclear $mode send cannot be retried" send "$mode"
done

add_fixture damaged
preview damaged; t "fixture for torn history is approved" approve damaged
AP=$FLEET_STATE/outbox/approvals.jsonl
cp "$AP" "$T/clean-history"
printf '{"torn":' >> "$AP"
before=$(invocations)
refused "a torn approval journal refuses dispatch" send damaged
eq "the torn approval journal ran no adapter" "$before" "$(invocations)"
mv "$T/clean-history" "$AP"
t "the complete approval journal can dispatch" send damaged

# whosaid show returns an opaque content hash plus the current staged text.
printf 'report attachment\n' > "$T/page.html"
jq -n --arg f "$T/page.html" '{id:"w-send",to:"5551234",state:"staged",thread_id:"19:example@thread.v2",
  content_hash:"cafedadebafedade",text:"Send this report.",pages:[$f],mentions:["Pat"]}' > "$T/w-show.json"
jq -s 'map(del(.text))' "$T/w-show.json" > "$T/w-list.json"
jq --arg ls "$T/w-list.json" --arg show "$T/w-show.json" \
  '.adapter={format:"whosaid",list:["cat",$ls],show:["cat",$show]} | .send.require_typed_turn=true' "$CFG" > "$T/set-config"
mv "$T/set-config" "$CFG"
t "sync imports the whosaid-format draft" ob sync
preview w-send
t "the whosaid card shows exact destination, thread, mentions, text and pages" jq -e \
  '.app=="teams" and .destination=="5551234" and .threadId=="19:example@thread.v2" and .mentions==["Pat"]
   and .text=="Send this report." and .attachments==["page.html"]' <<<"$card"
refused "typed-turn enforcement rejects approval without a record" approve w-send
TURN_LOG=$FLEET_STATE/outbox/decide-turns.jsonl
stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
refused "typed-turn enforcement refuses a missing journal" approve w-send --turn typed-turn
t "the missing journal failure is explicit" grep -qF "cannot read the complete human DECIDE turn journal" "$T/refusal"
jq -cn --arg at "$stamp" --arg words "send $number" '{id:"peer-turn",text:$words,at:$at,human:false}' > "$TURN_LOG"
refused "a relayed turn with exact words cannot approve" approve w-send --turn peer-turn
jq -cn --arg at "$stamp" --arg words "send $number" '{id:"typed-turn",text:$words,at:$at,human:true}' >> "$TURN_LOG"
cp "$TURN_LOG" "$T/complete-turns"
printf '{"torn":' >> "$TURN_LOG"
refused "a torn DECIDE journal refuses a previously intact matching turn" approve w-send --turn typed-turn
mv "$T/complete-turns" "$TURN_LOG"
t "the recorded human turn approves the displayed whosaid card" approve w-send --turn typed-turn
jq '.thread_id="19:changed@thread.v2"' "$T/w-show.json" > "$T/w-changed.json"
mv "$T/w-show.json" "$T/w-original.json"
mv "$T/w-changed.json" "$T/w-show.json"
refused "whosaid destination changes invalidate a matching opaque hash" send w-send
mv "$T/w-original.json" "$T/w-show.json"
t "the whosaid draft dispatches from its approved snapshot" send w-send
t "the snapshot adapter got both hashes and the exact whosaid routing" jq -se \
  'last | .id=="w-send" and .hash=="cafedadebafedade" and .bodyHash!=.hash and .destination=="5551234"
   and .threadId=="19:example@thread.v2" and .turn=="typed-turn"' "$T/sent.log"
t "the whosaid attachment snapshot has its exact bytes" cmp "$T/page.html" "$T/snapshot-attachment"
jq '.adapter.format="fleet"' "$CFG" > "$T/set-config"
mv "$T/set-config" "$CFG"
add_fixture reused
preview reused
refused "an earlier valid typed turn cannot authorize another card" approve reused --turn typed-turn
rm -f "$TURN_LOG"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
