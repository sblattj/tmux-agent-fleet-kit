#!/usr/bin/env bash
# Tests for issue #151: the OUTBOX desk (`fleet outbox`, role outbox, opt-in in `fleet desks up`). Temp FLEET_STATE,
# FLEET_CONFIG_DIR and tmux socket; every adapter and send command is a fake script under $T that writes a local file,
# so no chat app is ever touched. OUTBOX_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${OUTBOX_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/obtest.XXXXXX")
export FLEET_TMUX_SOCKET=obtest-$$
export FLEET_TMUX_SESSION=obs
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_DESK_PASSTHROUGH=0
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_OUTBOX_CONFIG FLEET_ROLES_FILE FLEET_COST_MODE
unset CODEX_THREAD_ID CODEX_SESSION_ID  # issue #175: a run from inside codex must still look like the human's shell
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
ob() { "$FLEET" outbox "$@" 2>&1; }
# issue #165: approve/send read the caller from its process ancestry, not FLEET_ROLE, so "as OUTBOX" means a real
# detached parent registered in the roster with role outbox (test/fleet_as.py), not just an env var
as_outbox() { python3 "$HERE/fleet_as.py" lane:outbox:OUTBOX -- "$@"; }
L=$FLEET_STATE/outbox/ledger.json
state() { jq -r --arg i "$1" '.[$i].state // "none"' "$L" 2>/dev/null || echo none; }
CFG=$FLEET_CONFIG_DIR/outbox.json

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
eq "m1 ledger sha is the sha256 of its text" "$(shasum -a 256 "$T/m1.txt" | cut -d' ' -f1)" "$(jq -r .m1.sha "$L")"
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
out=$(ob add m3 --chat alex --text-file "$T/m2.txt" --join m2); rc=$?
eq "--join OLD exits 0" 0 "$rc"
eq "--join drops the old draft" dropped "$(state m2)"
t "the joined draft records why" bash -c 'jq -e ".m2.droppedReason|test(\"joined into m3\")" "$1"' _ "$L"
ob drop m3 --reason "test cleanup" >/dev/null
eq "drop sets dropped" dropped "$(state m3)"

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
as_decide() { python3 "$HERE/fleet_as.py" lane:decide:DECIDE -- "$FLEET" outbox "$@"; }
send() { as_outbox "$FLEET" outbox send "$@"; }
preview() {
  card=$(as_decide preview "$1") || { printf '%s\n' "$card" >&2; return 1; }
  number=$(jq -er .number <<<"$card") || return
  version=$(jq -er .version <<<"$card")
}
approve() { local id=$1; shift; as_decide approve "$id" --version "$version" --words "send $number" "$@"; }
refused() {
  local label=$1 rc=0; shift
  "$@" >"$T/refusal" 2>&1 || rc=$?
  eq "$label" 1 "$rc"
}
changed() {
  local label=$1 rc=0; shift
  "$@" >"$T/refusal" 2>&1 || rc=$?
  eq "$label" 4 "$rc"
}
approvals() { wc -l < "$FLEET_STATE/outbox/approvals.jsonl" | tr -d ' '; }
invocations() { if [ -f "$T/sent.log" ]; then wc -l < "$T/sent.log" | tr -d ' '; else echo 0; fi; }
refused "send is off with no config" send m1
cat > "$T/bin/fake-send" <<EOS
#!/usr/bin/env bash
set -eu
jq -ce 'del(.body_file) | .attachments |= map(del(.path))' "\$2" >> "$T/sent.log"
cp "\$(jq -er .body_file "\$2")" "$T/snapshot-body"
attachment=\$(jq -r '.attachments[0].path // empty' "\$2")
if [ -n "\$attachment" ]; then cp "\$attachment" "$T/snapshot-attachment"; fi
[ -f "$T/send-fails" ] && { echo 'adapter details must stay private' >&2; exit 1; }
[ -f "$T/send-invalid" ] && { printf '{broken'; exit 0; }
[ -f "$T/send-bad-bytes" ] && { printf '\\377'; exit 0; }
echo '{"sent": true, "mid": "mid-42"}'
[ ! -f "$T/send-unconfirmed" ] || exit 3
EOS
chmod +x "$T/bin/fake-send"
config() { printf '{"switches":{"teams":true,"messages":true},"send":{"apps":["teams","messages"],"enabled":%s,"snapshot":%s,"command":["%s","{id}","{approval_file}"],"unconfirmed_exit":[3]}}\n' "$1" "$2" "$T/bin/fake-send" > "$CFG"; }
config '"true"' true
refused "send.enabled as a string leaves sending off" send m1
config true false
refused "legacy adapter configuration cannot dispatch" send m1
config true true
printf 'First line.\nPassword: example-secret9 please store it\nYour security code is 813297\nWifi password hunter2, use this tonight\npasscode: 4821\nYour code 4821\ntoken: ghp_abcd1234EFGH\napi key: sk-example9876543\nPassword:\n\n    hello123\nThe code is garbage and so is your team.\nBudget is 1500000 dollars. Call 5551234.\nLast line.\n' > "$T/m1c.txt"
printf old > "$T/note.txt"
ob add m1 --app teams --chat 5551234 --text-file "$T/m1c.txt" --attachment "$T/note.txt" >/dev/null
ob verify m1 >/dev/null
changed "DECIDE cannot approve before preview" as_decide approve m1 --version unseen --words 'send 1'
preview m1
first_number=$number
old_version=$version
t "DECIDE card masks only eight credential values and preserves every other field" jq -e \
  '.app=="teams" and .destination=="5551234" and .attachments==["note.txt"] and .maskedCount==8
   and .text=="First line.\nPassword: [masked password, 15 characters] please store it\nYour security code is [masked code, 6 characters]\nWifi password [masked password, 8 characters] use this tonight\npasscode: [masked passcode, 4 characters]\nYour code [masked code, 4 characters]\ntoken: [masked token, 16 characters]\napi key: [masked api key, 17 characters]\nPassword:\n\n    [masked password, 8 characters]\nThe code is garbage and so is your team.\nBudget is 1500000 dollars. Call 5551234.\nLast line.\n"' <<<"$card"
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
t "a changed preview gets a new send number" test "$number" -gt "$first_number"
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
t "the adapter received exactly the approved unmasked text" cmp "$T/m1c.txt" "$T/snapshot-body"
t "the adapter received exactly the approved attachment bytes" cmp "$T/note.txt" "$T/snapshot-attachment"
refused "a restarted OUTBOX call cannot replay the send" send m1
eq "the adapter still ran once after restart" 1 "$(invocations)"

LOGF=$FLEET_STATE/outbox/log.jsonl
printf 'third message\n' > "$T/m4.txt"
ob add m4 --app teams --chat sam --text-file "$T/m4.txt" >/dev/null; ob verify m4 >/dev/null
preview m4; t "DECIDE approves a separate draft" approve m4
: > "$T/send-fails"
refused "a failing adapter exits 1" send m4
t "the failure suppresses adapter stderr" bash -c '! grep -qF "adapter details must stay private" "$1"' _ "$T/refusal"
rm -f "$T/send-fails"
refused "a restarted OUTBOX cannot retry an ambiguous send" send m4
refused "replaying the human command cannot authorize another attempt" approve m4
eq "the failed attempt invoked the adapter exactly once" 2 "$(invocations)"
t "the log has a send-failed row" jq -se 'map(select(.event=="send-failed" and .id=="m4")) | length == 1' "$LOGF"
ob drop m4 >/dev/null
printf 'fifth message\n' > "$T/m10.txt"
ob add m10 --app teams --chat bo --text-file "$T/m10.txt" >/dev/null; ob verify m10 >/dev/null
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
  ob add "$1" --app teams --chat "chat-$1" --text-file "$T/m4.txt" >/dev/null &&
    ob verify "$1" >/dev/null
}
add_fixture expiry
preview expiry
t "DECIDE can grant a time-bounded approval" approve expiry
expired_number=$number
AP=$FLEET_STATE/outbox/approvals.jsonl
jq -c 'if .id == "expiry" then .at = "2000-01-01T00:00:00Z" else . end' "$AP" > "$T/aged-history"
mv "$T/aged-history" "$AP"
refused "an approval expires at two hours" send expiry
preview expiry
t "expiry rotates the preview number" test "$number" -gt "$expired_number"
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

python3 "$HERE/outbox_crash.py" "$FLEET" "$HERE/fleet_as.py" || FAILS=$((FAILS+1))
python3 "$HERE/outbox_review_regressions.py" "$FLEET" || FAILS=$((FAILS+1))

# ---- (8) sync, fleet format: sent marked, compose text no draft owns flagged, replies since staging flagged
printf 'hello sam\n' > "$T/m5.txt"; ob add m5 --chat sam --text-file "$T/m5.txt" >/dev/null; ob verify m5 >/dev/null; ob stage m5 >/dev/null
printf 'later for jo\n' > "$T/m6.txt"; ob add m6 --chat jo --text-file "$T/m6.txt" >/dev/null; ob verify m6 >/dev/null; ob stage m6 >/dev/null
cat > "$T/list.json" <<'EOF'
{"messages": [{"id": "m5", "chat": "sam", "state": "sent", "messageId": "mid-77"},
              {"id": "m6", "chat": "jo", "state": "staged", "replied": true}],
 "compose": [{"chat": "pat", "sha": "abc", "line": "left in a box"}]}
EOF
printf '{"adapter": {"format": "fleet", "list": ["cat", "%s"]}}\n' "$T/list.json" > "$CFG"
out=$(ob sync); rc=$?
eq "sync (fleet format) exits 0" 0 "$rc"
eq "sync marks a message the chat app shows as sent" sent "$(state m5)"
eq "sync keeps the chat app's message id" mid-77 "$(jq -r .m5.messageId "$L")"
out=$(ob ll)
t "ll flags compose-box text no draft owns" bash -c 'printf "%s\n" "$1" | grep "compose:pat" | grep -q orphan-compose' _ "$out"
t "ll flags a reply since staging" bash -c 'printf "%s\n" "$1" | grep "^m6 " | grep -q replied-since-staged' _ "$out"
printf '{"messages": [{"id": "m6", "chat": "jo", "state": "staged"}], "compose": []}\n' > "$T/list.json"
ob sync >/dev/null
eq "an emptied compose box drops its orphan row" dropped "$(state compose:pat)"
printf '{"messages": [{"id": "m1", "chat": "alex", "state": "staged"}]}\n' > "$T/list.json"
ob sync >/dev/null
eq "sync never reverts a message already sent" sent "$(state m1)"

# ---- (9) sync, whosaid format (drafts list --json): states and sent message ids map onto the ledger
cat > "$T/list.json" <<'EOF'
[{"id": "w1", "to": "pat", "topic": "dns", "state": "verified, changed since staged", "content_hash": "aaaa", "staged_hash": "bbbb"},
 {"id": "w4", "to": "lou", "topic": "q", "state": "staged", "content_hash": "cccc", "staged_hash": "cccc", "replied_since_staged": true},
 {"id": "w2", "to": "kim", "topic": "notes", "state": "sent", "sent_message": {"at": "x", "mid": "mid-9", "folder": "f"}},
 {"id": "w3", "to": "kim", "topic": "draft", "state": "drafting"}]
EOF
printf '{"adapter": {"format": "whosaid", "list": ["cat", "%s"], "reconcile": ["true"]}}\n' "$T/list.json" > "$CFG"
out=$(ob sync); rc=$?
eq "sync (whosaid format) exits 0" 0 "$rc"
eq "whosaid 'verified, changed since staged' is stale" stale "$(state w1)"
t "and it is flagged changed-since-staged" bash -c 'jq -e ".w1.flag==\"changed-since-staged\"" "$1"' _ "$L"
eq "whosaid sent is sent" sent "$(state w2)"
eq "whosaid sent_message.mid is the message id" mid-9 "$(jq -r .w2.messageId "$L")"
eq "whosaid drafting is drafted" drafted "$(state w3)"
eq "whosaid to is the chat" pat "$(jq -r .w1.chat "$L")"
eq "whosaid content_hash is the ledger hash an approval binds to" cccc "$(jq -r .w4.sha "$L")"
t "whosaid replied_since_staged is flagged" bash -c 'printf "%s\n" "$1" | grep "^w4 " | grep -q replied-since-staged' _ "$(ob ll)"

# ---- (10) stage runs the adapter's stage command with the id; a failing stage leaves the state alone
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$1" >> "%s/staged.log"\n' "$T" > "$T/bin/fake-stage"; chmod +x "$T/bin/fake-stage"
printf '{"adapter": {"stage": ["%s", "{id}"]}}\n' "$T/bin/fake-stage" > "$CFG"
printf 'stage me\n' > "$T/m7.txt"; ob add m7 --chat lee --text-file "$T/m7.txt" >/dev/null; ob verify m7 >/dev/null
out=$(ob stage m7); rc=$?
eq "stage with an adapter exits 0" 0 "$rc"
eq "the stage command got the id" m7 "$(cat "$T/staged.log" 2>/dev/null)"
eq "m7 is staged" staged "$(state m7)"
printf '{"adapter": {"stage": ["false"]}}\n' > "$CFG"
printf 'stage me too\n' > "$T/m8.txt"; ob add m8 --chat max --text-file "$T/m8.txt" >/dev/null; ob verify m8 >/dev/null
out=$(ob stage m8); rc=$?
eq "a failing stage command exits 1" 1 "$rc"
eq "and leaves the draft verified" verified "$(state m8)"

# ---- (10b) Q793: stage on an already-staged draft said OK and did nothing. A plain stage now says "already staged"
# and exits 1 without running the adapter; --replace runs the adapter's replace command and puts it back
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$*" >> "%s/restage.log"\n' "$T" > "$T/bin/fake-restage"; chmod +x "$T/bin/fake-restage"
printf '{"adapter": {"stage": ["%s", "{id}"], "replace": ["%s", "{id}", "again"]}}\n' "$T/bin/fake-restage" "$T/bin/fake-restage" > "$CFG"
out=$(ob stage m7); rc=$?
eq "stage on a staged draft exits 1" 1 "$rc"
t "and says it is already staged" has "$out" "already staged"
t "and names --replace" has "$out" "--replace"
t "and does not print OK" hasnot "$out" "OK m7"
eq "and runs no adapter command" "" "$(cat "$T/restage.log" 2>/dev/null)"
eq "and m7 stays staged" staged "$(state m7)"
before=$(jq -r '.m7.stagedAt' "$L")
sleep 1
out=$(ob stage m7 --replace); rc=$?
eq "stage --replace on a staged draft exits 0" 0 "$rc"
eq "and runs the adapter's replace command" "m7 again" "$(cat "$T/restage.log" 2>/dev/null)"
t "and records a new stagedAt" bash -c '[ "$(jq -r .m7.stagedAt "$1")" != "$2" ]' _ "$L" "$before"
printf '{"adapter": {"stage": ["%s", "{id}"]}}\n' "$T/bin/fake-restage" > "$CFG"
: > "$T/restage.log"
out=$(ob stage m7 --replace); rc=$?
eq "--replace with a fleet adapter that has no replace command exits 1" 1 "$rc"
t "and says the adapter has no replace command" has "$out" "adapter.replace"
eq "and runs nothing" "" "$(cat "$T/restage.log")"
# whosaid format: --replace is the stage command plus --replace; a whosaid "skip," line is not a stage
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$*" >> "%s/restage.log"\ncase " $* " in *" --replace "*) printf "%%s: staged in lee. stager\\n" "$1" ;; *) printf "%%s: skip, already staged with this content; stage it with --replace (MCP replace=true) to open its chat and put it back\\n" "$1" ;; esac\n' "$T" > "$T/bin/fake-whosaid-stage"; chmod +x "$T/bin/fake-whosaid-stage"
printf '{"adapter": {"format": "whosaid", "stage": ["%s", "{id}"]}}\n' "$T/bin/fake-whosaid-stage" > "$CFG"
: > "$T/restage.log"
out=$(ob stage m7 --replace); rc=$?
eq "whosaid stage --replace exits 0" 0 "$rc"
eq "and passes --replace to whosaid" "m7 --replace" "$(cat "$T/restage.log")"
printf 'ledger says verified\n' > "$T/m9.txt"; ob add m9 --chat kai --text-file "$T/m9.txt" >/dev/null; ob verify m9 >/dev/null
out=$(ob stage m9); rc=$?
eq "a whosaid skip line on stage exits 1" 1 "$rc"
t "and relays whosaid's reason" has "$out" "already staged"
t "and does not print OK" hasnot "$out" "OK m9"
eq "and the ledger is not moved to staged" verified "$(state m9)"
# review findings: --replace on a draft that isn't staged runs the plain stage (whosaid keeps its double-send guards);
# a whosaid skip for another reason under --replace, or exit 0 with no staged line, is not a stage
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$*" >> "%s/restage.log"\nprintf "%%s: staged in kai. stager\\n" "$1"\n' "$T" > "$T/bin/fake-whosaid-ok"; chmod +x "$T/bin/fake-whosaid-ok"
printf '{"adapter": {"format": "whosaid", "stage": ["%s", "{id}"]}}\n' "$T/bin/fake-whosaid-ok" > "$CFG"
: > "$T/restage.log"
out=$(ob stage m9 --replace); rc=$?
eq "--replace on a verified draft exits 0" 0 "$rc"
eq "and runs the plain stage command, without --replace" "m9" "$(cat "$T/restage.log")"
eq "and m9 is staged" staged "$(state m9)"
printf '#!/usr/bin/env bash\nprintf "%%s: skip, already in lee as your message at 2026-12-09T10:00; run mark-sent --check\\n" "$1"\n' > "$T/bin/fake-whosaid-sent"; chmod +x "$T/bin/fake-whosaid-sent"
printf '{"adapter": {"format": "whosaid", "stage": ["%s", "{id}"]}}\n' "$T/bin/fake-whosaid-sent" > "$CFG"
before=$(jq -r '.m7.stagedAt' "$L")
out=$(ob stage m7 --replace); rc=$?
eq "--replace that whosaid skips for another reason exits 1" 1 "$rc"
t "and relays that reason" has "$out" "as your message"
eq "and leaves stagedAt alone" "$before" "$(jq -r .m7.stagedAt "$L")"
printf '{"adapter": {"format": "whosaid", "stage": ["true"]}}\n' > "$CFG"
out=$(ob stage m7 --replace); rc=$?
eq "whosaid exit 0 without a staged line exits 1" 1 "$rc"
t "and says whosaid did not say it staged it" has "$out" "without saying it staged"
printf '{"adapter": {"replace": ["true"]}}\n' > "$CFG"
out=$(ob stage m7 --replace); rc=$?
eq "adapter.replace without adapter.stage is a config error" 1 "$rc"
t "and names it" has "$out" "adapter.replace needs adapter.stage"
# no adapter: a staged draft needs --replace too, and --replace re-records it
rm -f "$CFG"
out=$(ob stage m7); rc=$?
eq "no adapter: stage on a staged draft exits 1" 1 "$rc"
out=$(ob stage m7 --replace); rc=$?
eq "no adapter: stage --replace exits 0" 0 "$rc"
rm -f "$CFG"

# ---- (11) privacy: the log and the approvals log hold ids and hashes, never message text
t "the log holds no message text" bash -c '! grep -qF "example-secret" "$1"' _ "$LOGF"
t "the approvals log holds no message text" bash -c '! grep -qF "example-secret" "$1"' _ "$FLEET_STATE/outbox/approvals.jsonl"
t "control: the body file does hold the text (the grep can see it)" grep -qF "example-secret" "$FLEET_STATE/outbox/bodies/m1.md"

case $(cat "$(dirname "$FLEET")/../VERSION") in
  0.*) DESKC="window deskC: LISTEN over BROWSE (left) | OUTBOX (right)" ;;
  *) DESKC="window deskC: OUTBOX" ;;
esac
# ---- (12) fleet desks: OUTBOX is a default desk (issue #230; opt-in before), the right column of deskC (issue #208)
out=$("$FLEET" desks status 2>&1)
t "desks status: an OUTBOX line like every desk (#230)" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX  *not launched$"' _ "$out"
t "control: desks status lists AUTH" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH"' _ "$out"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1); rc=$?
eq "desks up --dry-run exits 0" 0 "$rc"
t "a plain desks up launches OUTBOX (#230)" bash -c 'printf "%s" "$1" | grep -q -- "--role outbox"' _ "$out"
t "a plain desks up places it in deskC" has "$out" "$DESKC"
t "no opt-in line any more" hasnot "$out" "OUTBOX opt-in"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" --only OUTBOX 2>&1)
t "--only OUTBOX places it in deskC" has "$out" "$DESKC"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" --only outbox,decide,route 2>&1); rc=$?
eq "--only accepts outbox in any case" 0 "$rc"
printf 'desks = ["ROUTE", "DECIDE", "OUTBOX"]\n' > "$FLEET_CONFIG_DIR/roles.toml"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1)
t "roles.toml desks naming OUTBOX brings it up" bash -c 'printf "%s" "$1" | grep -q -- "--role outbox"' _ "$out"
printf 'desks = ["ROUTE", "DECIDE", "AUTH"]\n' > "$FLEET_CONFIG_DIR/roles.toml"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1)
t "roles.toml desks leaving OUTBOX out leaves it down" has "$out" "OUTBOX not in roles.toml desks: left down"
t "control: that run launches no OUTBOX lane" hasnot "$out" "--role outbox"
rm -f "$FLEET_CONFIG_DIR/roles.toml"

# live: stub claude desks; a default run, then --only OUTBOX as deskC's right column (issue #208)
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
printf '> '
sleep 600
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
pv() { tm display-message -p -t "$(pane "$1")" "$2"; }
out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE,AUTH 2>&1); rc=$?
eq "desks up ROUTE DECIDE AUTH exits 0" 0 "$rc"
t "no OUTBOX roster row after it" bash -c '! jq -e "has(\"OUTBOX\")" "$1"' _ "$R"
out=$("$FLEET" desks up --no-proof --dir "$W" 2>&1); rc=$?
eq "a plain rerun exits 0" 0 "$rc"
t "a plain rerun brings OUTBOX up (#230)" bash -c 'jq -e "has(\"OUTBOX\")" "$1"' _ "$R"
eq "OUTBOX runs as role outbox" outbox "$(jq -r .OUTBOX.role "$R")"
if [ "$DESKC" != "window deskC: OUTBOX" ]; then  # 1.x has no LISTEN: OUTBOX has deskC to itself
eq "OUTBOX opens in LISTEN's window (deskC)" "$(pv LISTEN '#{window_id}')" "$(pv OUTBOX '#{window_id}')"
t "control: OUTBOX is not in DECIDE's window" test "$(pv DECIDE '#{window_id}')" != "$(pv OUTBOX '#{window_id}')"
t "OUTBOX sits right of LISTEN, full height" bash -c 'test "$1" -gt "$2" && test "$3" = 0 && test "$4" = "$5"' _ "$(pv OUTBOX '#{pane_left}')" "$(pv LISTEN '#{pane_left}')" "$(pv OUTBOX '#{pane_top}')" "$(pv OUTBOX '#{pane_height}')" "$(pv OUTBOX '#{window_height}')"
t "deskC got its layout line" has "$out" "OK deskC layout: LISTEN over BROWSE | OUTBOX"
else eq "OUTBOX opens in deskC" deskC "$(pv OUTBOX '#{window_name}')"
fi
eq "the OUTBOX pane is tagged @fleet-desk outbox" outbox "$(tm show-options -pqv -t "$(pane OUTBOX)" @fleet-desk)"
t "the final line names OUTBOX" has "$out" " OUTBOX=$(pane OUTBOX)"
out=$("$FLEET" desks status 2>&1)
t "desks status shows OUTBOX live" bash -c 'printf "%s\n" "$1" | grep "^OUTBOX" | grep -q live' _ "$out"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
