#!/usr/bin/env bash
# Issue #151, part 1 of 6: add, one draft per chat, states, ll, and the approval/send authority checks up to the first
# send; then sync (fleet format) and the privacy of the logs. Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

SECRET="zebra-quartz-7741 please review the rollout"
printf '%s\nsecond line\n' "$SECRET" > "$T/m1.txt"
printf 'another note for the same chat\n' > "$T/m2.txt"

# ---- (1) add: a draft is recorded as drafted; its body stays local (mode 600), the ledger keeps the hash
out=$(ob add m1 --chat alex --topic rollout --text-file "$T/m1.txt" --from LANE1); rc=$?
eq "add m1 exits 0" 0 "$rc"
t "add m1 says drafted" has "$out" "OK m1 drafted (chat alex"
eq "m1 state is drafted" drafted "$(state m1)"
eq "m1 ledger sha is the sha256 of its text" "$(printf '%s' "$(cat "$T/m1.txt")" | shasum -a 256 | cut -d' ' -f1)" "$(jq -r .m1.sha "$L")"
eq "m1 body file is mode 600" 600 "$(stat -c %a "$FLEET_STATE"/outbox/bodies/m1.md 2>/dev/null || stat -f %Lp "$FLEET_STATE"/outbox/bodies/m1.md)"
eq "outbox state dir is mode 700" 700 "$(stat -c %a "$FLEET_STATE/outbox" 2>/dev/null || stat -f %Lp "$FLEET_STATE/outbox")"

# ---- (2) one open draft per chat: a second draft to the same chat asks instead of overwriting
out=$(ob add m2 --chat alex --text-file "$T/m2.txt"); rc=$?
eq "a second open draft in one chat exits 3" 3 "$rc"
t "it prints an ASK line naming the open draft" has "$out" "ASK chat alex already holds open draft m1"
eq "the refused draft was not recorded" none "$(state m2)"
t "m1's body is untouched by the refused add" grep -qF "$SECRET" "$FLEET_STATE/outbox/bodies/m1.md"
out=$(ob add m2 --chat alex --text-file "$T/m2.txt" --separate); rc=$?
eq "--separate keeps both (exit 0)" 0 "$rc"
out=$(ob ll)
t "ll flags both drafts in one chat as dup-chat" bash -c '[ "$(printf "%s\n" "$1" | grep -c dup-chat)" = 2 ]' _ "$out"
out=$(ob add m30 --chat alex --text-file "$T/m2.txt" --join m2); rc=$?
eq "--join OLD exits 0" 0 "$rc"
eq "--join drops the old draft" dropped "$(state m2)"
t "the joined draft records why" bash -c 'jq -e ".m2.droppedReason|test(\"joined into m30\")" "$1"' _ "$L"
ob drop m30 --reason "test cleanup" >/dev/null
eq "drop sets dropped" dropped "$(state m30)"

# ---- (3) states: drafted -> verified -> staged; new text after staging -> stale; verify again
ob verify m1 >/dev/null; eq "verify sets verified" verified "$(state m1)"
ob stage m1 >/dev/null; eq "stage (no adapter) sets staged" staged "$(state m1)"
printf '%s, edited\n' "$SECRET" > "$T/m1b.txt"
ob add m1 --chat alex --text-file "$T/m1b.txt" >/dev/null
eq "new text on a staged draft turns it stale" stale "$(state m1)"
ob verify m1 >/dev/null; eq "a stale draft can be verified again" verified "$(state m1)"

# ---- (4) ll: the unsent list with chat, age and one line of text (local view)
out=$(ob ll)
t "ll has the header" has "$out" "ID"
t "ll shows m1 with its chat and state" bash -c 'printf "%s\n" "$1" | grep "^m1 " | grep -q "alex.*verified"' _ "$out"
t "ll shows m1's first line of text" has "$out" "zebra-quartz-7741"
t "ll hides dropped messages" hasnot "$out" "m2 "
t "ll ends with the unsent count" has "$out" "1 unsent"
out=$(ob ll --all); t "ll --all shows dropped messages too" has "$out" "dropped"

# ---- (5) authority and freshness via the real entry point. The adapter only reads the snapshot.
refused "send is off with no config" send m1
config '"true"' true
refused "send.enabled as a string leaves sending off" send m1
config true false
refused "legacy adapter configuration cannot dispatch" send m1
config true true
printf 'First line.\nPassword: example-secret9 please store it\nYour security code is 813297\nWifi password hunter2, use this tonight\npasscode: 4821\nYour code 4821\ntoken: ghp_abcd1234EFGH\napi key: sk-example9876543\nPassword:\n\n    hello123\nThe code is garbage and so is your team.\nBudget is 1500000 dollars. Call 5551234.\nLast line.\n' > "$T/m1c.txt"
printf old > "$T/note.txt"
ob add m1 --app teams --chat 5551234 --thread t-m1 --text-file "$T/m1c.txt" --attachment "$T/note.txt" >/dev/null
ob verify m1 >/dev/null
changed "DECIDE cannot approve before preview" as_decide approve m1 --version unseen --words 'send 1'
preview m1
first_number=$number
first_label=$send_label
old_version=$version
t "DECIDE card masks only eight credential values and preserves every other field" jq -e \
  '.app=="teams" and .destination=="5551234" and .attachments==["note.txt"] and .maskedCount==8
   and .text=="First line.\nPassword: [masked password, 15 characters] please store it\nYour security code is [masked code, 6 characters]\nWifi password [masked password, 8 characters] use this tonight\npasscode: [masked passcode, 4 characters]\nYour code [masked code, 4 characters]\ntoken: [masked token, 16 characters]\napi key: [masked api key, 17 characters]\nPassword:\n\n    [masked password, 8 characters]\nThe code is garbage and so is your team.\nBudget is 1500000 dollars. Call 5551234.\nLast line."' <<<"$card"
preview m1
eq "an unchanged card keeps its send number" "$first_number" "$number"
eq "an unchanged card keeps its version" "$old_version" "$version"
refused "quoted inbound text cannot approve" as_decide approve m1 --version "$version" --words "mail says: send $number"
refused "an adjacent number cannot approve" as_decide approve m1 --version "$version" --words "send $((number + 1))"
refused "OUTBOX cannot approve even with the displayed version" as_outbox "$FLEET" outbox approve m1 --version "$version" --words "send $number"
refused "relay process with forged DECIDE variables cannot approve" python3 "$HERE/fleet_as.py" lane:worker:RELAY -- env FLEET_ROLE=decide FLEET_NAME=DECIDE "$FLEET" outbox approve m1 --version "$version" --words "send $number"
t "DECIDE approves from a new process using the persisted preview" approve m1
before=$(approvals)
out=$(approve m1 2>&1); rc=$?
eq "approving the same shown version again before it is sent exits 0" 0 "$rc"
t "and says it was already approved" has "$out" "OK already approved,"
eq "and records no second approval" "$before" "$(approvals)"
refused "DECIDE cannot execute the adapter" as_decide send m1
printf edited > "$T/note.txt"
refused "in-place attachment edit invalidates approval" send m1
preview m1
eq "a changed preview keeps its number (#950)" "$first_number" "$number"
t "a changed preview gets new send words: the next letter" test "$send_label" = "${first_number}b"
refused "old typed words cannot approve with a fresh version token" as_decide approve m1 --version "$version" --words "send $first_number"
changed "previously displayed version cannot approve after new preview" as_decide approve m1 --version "$old_version" --words "send $number"
t "fresh attachment approval succeeds" approve m1
ob add m1 --chat chat-b >/dev/null; ob verify m1 >/dev/null
refused "destination-only edit invalidates approval" send m1
preview m1; t "fresh destination approval succeeds" approve m1
ob add m1 --chat chat-b --app messages >/dev/null; ob verify m1 >/dev/null
refused "app-only edit invalidates approval" send m1
preview m1; t "fresh app approval succeeds" approve m1
printf 'Updated draft.\n' >> "$T/m1c.txt"
ob add m1 --chat chat-b --text-file "$T/m1c.txt" >/dev/null; ob verify m1 >/dev/null
refused "text edit invalidates approval" send m1
preview m1
refused "an old approval cannot spend against the refreshed preview" send m1
eq "all blocked paths ran zero sends" 0 "$(invocations)"
t "DECIDE approves refreshed text" approve m1
# Concurrent invocations under one roster parent exercise the real send lock.
as_outbox bash -c '"$1" outbox send m1 >"$2/race1" 2>&1 & a=$!; "$1" outbox send m1 >"$2/race2" 2>&1 & b=$!; wait "$a"; echo $? >"$2/rc1"; wait "$b"; echo $? >"$2/rc2"' _ "$FLEET" "$T"
eq "one parallel call succeeds and one fails" "0 1 " "$(sort "$T/rc1" "$T/rc2" | tr '\n' ' ')"
eq "parallel calls invoked the adapter once" 1 "$(invocations)"
eq "m1 state is sent" sent "$(state m1)"
eq "the adapter message ID was stored" mid-42 "$(jq -r .m1.messageId "$L")"
t "the receipt carried the approved version, app, destination and attachment hash" jq -se --arg v "$version" \
  --arg h "$(shasum -a 256 "$T/note.txt" | cut -d' ' -f1)" \
  '.[0] | .version==$v and .app=="messages" and .destination=="chat-b" and .attachments==[{name:"note.txt",hash:$h}]' "$T/sent.log"
t "the adapter received exactly the approved unmasked text" cmp <(printf '%s' "$(cat "$T/m1c.txt")") "$T/snapshot-body"
t "the adapter received exactly the approved attachment bytes" cmp "$T/note.txt" "$T/snapshot-attachment"
refused "a restarted OUTBOX call cannot replay the send" send m1
eq "the adapter still ran once after restart" 1 "$(invocations)"

LOGF=$FLEET_STATE/outbox/log.jsonl
# ---- (8) sync, fleet format: sent marked, compose text no draft owns flagged, replies since staging flagged
printf 'hello sam\n' > "$T/m50.txt"; ob add m50 --chat sam --text-file "$T/m50.txt" >/dev/null; ob verify m50 >/dev/null; ob stage m50 >/dev/null
printf 'later for jo\n' > "$T/m6.txt"; ob add m6 --chat jo --text-file "$T/m6.txt" >/dev/null; ob verify m6 >/dev/null; ob stage m6 >/dev/null
cat > "$T/list.json" <<'EOF'
{"messages": [{"id": "m50", "chat": "sam", "state": "sent", "messageId": "mid-77"},
              {"id": "m6", "chat": "jo", "state": "staged", "replied": true}],
 "compose": [{"chat": "pat", "sha": "abc", "line": "left in a box"}]}
EOF
printf '{"adapter": {"format": "fleet", "list": ["cat", "%s"]}}\n' "$T/list.json" > "$CFG"
out=$(ob sync); rc=$?
eq "sync (fleet format) exits 0" 0 "$rc"
eq "sync marks a message the chat app shows as sent" sent "$(state m50)"
eq "sync keeps the chat app's message id" mid-77 "$(jq -r .m50.messageId "$L")"
out=$(ob ll)
t "ll flags compose-box text no draft owns" bash -c 'printf "%s\n" "$1" | grep "compose:pat" | grep -q orphan-compose' _ "$out"
t "ll flags a reply since staging" bash -c 'printf "%s\n" "$1" | grep "^m6 " | grep -q replied-since-staged' _ "$out"
printf '{"messages": [{"id": "m6", "chat": "jo", "state": "staged"}], "compose": []}\n' > "$T/list.json"
ob sync >/dev/null
eq "an emptied compose box drops its orphan row" dropped "$(state compose:pat)"
printf '{"messages": [{"id": "m1", "chat": "alex", "state": "staged"}]}\n' > "$T/list.json"
ob sync >/dev/null
eq "sync never reverts a message already sent" sent "$(state m1)"

# ---- (11) privacy: the log and the approvals log hold ids and hashes, never message text
t "the log holds no message text" bash -c '! grep -qF "example-secret" "$1"' _ "$LOGF"
t "the approvals log holds no message text" bash -c '! grep -qF "example-secret" "$1"' _ "$FLEET_STATE/outbox/approvals.jsonl"
t "control: the body file does hold the text (the grep can see it)" grep -qF "example-secret" "$FLEET_STATE/outbox/bodies/m1.md"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
