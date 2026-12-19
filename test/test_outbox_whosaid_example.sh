#!/usr/bin/env bash
# Issue #593: the shipped docs/outbox.example.json must send a whosaid draft end to end. The example carries
# send.snapshot true and the env opt-in (WHOSAID_DRAFTS_SEND=1) that real whosaid demands before it presses send.
# A stub `whosaid` (the only one on PATH) checks the approval receipt like whosaid 1.64.0 does. OUTBOX_EXAMPLE
# overrides the example path, so a run against the old example goes red. Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

EXAMPLE=${OUTBOX_EXAMPLE:-$HERE/../docs/outbox.example.json}
SB=$T/stub
mkdir -p "$SB" "$T/drafts" "$T/press" "$T/fixture"
THREAD='19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2'
THREAD2='19:f1e2d3c4b5a60718293a4b5c6d7e8f90@thread.v2'

cat > "$SB/whosaid" <<EOS
#!/usr/bin/env bash
# stub whosaid: list and show read \$D/<id>.json; send behaves like whosaid 1.64.0 for the receipt checks
D="$T/drafts"; P="$T/press"; FX="$T/fixture"
[ "\${1:-}" = teams ] && exec python3 "$HERE/outbox_whosaid_teams.py" "\$@"
[ "\${1:-}" = drafts ] || exit 2
case "\${2:-}" in
  list) jq -s 'map(del(.text))' "\$D"/*.json; exit 0 ;;
  show) cat "\$D/\$3.json"; exit 0 ;;
  mark-sent) shift 2; echo "\$*" >> "\$FX/mark-sent.calls"; exit 0 ;;
  send) ;;
  *) exit 2 ;;
esac
id=\$3; shift 3
file=; dry=0
while [ \$# -gt 0 ]; do
  case "\$1" in
    --approval-file) file=\$2; shift 2 ;;
    --dry-run) dry=1; shift ;;
    *) exit 2 ;;
  esac
done
[ "\${WHOSAID_DRAFTS_SEND:-}" = 1 ] || { echo "whosaid: drafts send needs WHOSAID_DRAFTS_SEND=1" >&2; exit 1; }
[ -f "\$file" ] || exit 1
[ "\$dry" = 1 ] || cp "\$file" "\$FX/\$id.receipt.json"
draft="\$D/\$id.json"
[ -f "\$draft" ] || exit 1
body=\$(jq -r '.body_file // empty' "\$file")
[ -n "\$body" ] && [ -f "\$body" ] || { echo "whosaid: body_file missing" >&2; exit 1; }
want=\$(shasum -a 256 "\$body" | cut -d' ' -f1)
jq -e --slurpfile d "\$draft" --arg bh "\$want" '
  .id == \$d[0].id and .hash == \$d[0].content_hash and .threadId == \$d[0].thread_id and .bodyHash == \$bh
  and (.words|type=="string" and test("\\\\S")) and (.by|type=="string" and test("\\\\S"))
  and (.decision_id|type=="string" and test("\\\\S"))' "\$file" >/dev/null || { echo "whosaid: receipt mismatch" >&2; exit 1; }
if [ "\$dry" = 1 ]; then echo '{"dry_run":true,"ok":true}'; exit 0; fi
n=\$(ls "\$P" | wc -l | tr -d ' ')
: > "\$P/\$id.\$n"
jq -c --slurpfile d "\$draft" '{id:.id, chat:\$d[0].to, thread_id:\$d[0].thread_id, hash:\$d[0].content_hash,
  target:"teams-chat-window", title:"Test Person", ok:true, result:"sent", sent:true, box_emptied:true,
  message_shown:true, mid:null, attempt_at:(now|strftime("%Y-%m-%dT%H:%M:%SZ")), exit:0,
  approval:{by:.by, words:.words, decision_id:.decision_id}}' "\$file"
EOS
chmod +x "$SB/whosaid"
export PATH="$SB:$PATH"
eq "the only whosaid on PATH is the stub" "$SB/whosaid" "$(command -v whosaid)"

draft() { # id thread text hash
  jq -n --arg id "$1" --arg th "$2" --arg tx "$3" --arg h "$4" \
    '{id:$id,state:"staged",thread_id:$th,to:"Test Person",text:$tx,content_hash:$h,pages:[],mentions:[]}' > "$T/drafts/$1.json"
}
presses() { ls "$T/press" | wc -l | tr -d ' '; }
setcfg() { jq '.send.enabled=true | .switches.teams=true' "$EXAMPLE" > "$CFG"; }

# ---- (1) the example, with only the two switches flipped, is ready to send
setcfg
t "only send.enabled and switches.teams differ from the example" jq -e --slurpfile e "$EXAMPLE" \
  '(.send.enabled=false | .switches.teams=false) == $e[0]' "$CFG"
sw=$("$FLEET" outbox switches --json 2>&1)
eq "switches reports teams way send" send "$(jq -r '.[] | select(.app=="teams") | .way' <<<"$sw" 2>/dev/null)"

# ---- (2) the full flow
draft wsx1 "$THREAD" "Test message one." 0123456789abcdef
t "sync imports the whosaid draft" ob sync
eq "the draft is in the ledger" staged "$(state wsx1)"
t "preview as DECIDE" preview wsx1
t "approve with send NUMBER" approve wsx1
out=$(send wsx1 2>&1); rc=$?
eq "send as OUTBOX exits 0" 0 "$rc"
eq "ledger state is sent" sent "$(state wsx1)"
eq "the press marker exists once" 1 "$(presses)"
eq "the sent draft is closed in whosaid too (#608)" wsx1 "$(grep -v -- --check "$T/fixture/mark-sent.calls" 2>/dev/null)"
FX=$T/fixture/wsx1.receipt.json
want=$(printf '%s\n' approval id revision hash bodyHash app destination threadId attachments adapterHash mentions number label version fingerprint words by decision_id at used maskedCount body_file | sort)
got=$(jq -r 'keys[]' "$FX" 2>/dev/null | sort)
if [ "$want" = "$got" ]; then echo "PASS the snapshot receipt has the documented key set"
else echo "FAIL the snapshot receipt has the documented key set"; diff <(echo "$want") <(echo "$got") | sed 's/^/  /'; FAILS=$((FAILS+1)); fi

# ---- (3) dry run on the fixture
printf 'Test message one.\n' > "$T/fixture/body.txt"
jq --arg b "$T/fixture/body.txt" '.body_file=$b | .bodyHash="'"$(shasum -a 256 "$T/fixture/body.txt" | cut -d' ' -f1)"'"' "$FX" > "$T/fixture/dry.json"
before=$(presses)
WHOSAID_DRAFTS_SEND=1 whosaid drafts send wsx1 --approval-file "$T/fixture/dry.json" --dry-run >/dev/null 2>&1; rc=$?
eq "dry run on the fixture exits 0" 0 "$rc"
eq "dry run writes no press marker" "$before" "$(presses)"

# ---- (4) control: only the hash changes
last=$(jq -r .hash "$T/fixture/dry.json" | tail -c 2)
flip=a; [ "$last" = a ] && flip=b
jq --arg h "$(jq -r .hash "$T/fixture/dry.json" | sed "s/.\$/$flip/")" '.hash=$h' "$T/fixture/dry.json" > "$T/fixture/badhash.json"
t "the control differs from the fixture only in hash" jq -e --slurpfile f "$T/fixture/dry.json" '(.hash=$f[0].hash) == $f[0]' "$T/fixture/badhash.json"
WHOSAID_DRAFTS_SEND=1 whosaid drafts send wsx1 --approval-file "$T/fixture/badhash.json" >/dev/null 2>&1; rc=$?
eq "a changed hash makes the stub exit 1" 1 "$rc"
eq "a changed hash leaves the press count unchanged" "$before" "$(presses)"
WHOSAID_DRAFTS_SEND=1 whosaid drafts send wsx1 --approval-file "$T/fixture/dry.json" --dry-run >/dev/null 2>&1; rc=$?
eq "the unchanged fixture still passes the dry run" 0 "$rc"

# ---- (5) control: send.command without the env prefix
jq '.send.command |= .[2:]' "$CFG" > "$T/set-config" && mv "$T/set-config" "$CFG"
eq "the command now starts with whosaid" whosaid "$(jq -r '.send.command[0]' "$CFG")"
draft wsx2 "$THREAD2" "Test message two." fedcba9876543210
ob sync >/dev/null
preview wsx2; t "the second draft is approved" approve wsx2
before=$(presses)
send wsx2 >/dev/null 2>&1; rc=$?
eq "send without the env prefix exits 1" 1 "$rc"
eq "no press marker without the env prefix" "$before" "$(presses)"
eq "the kit spent the approval: delivery-unclear" delivery-unclear "$(state wsx2)"

# ---- (6) under format whosaid a draft added locally is not in whosaid's store: OUTBOX stages it with stage-file on
#      send N and sends it with --snapshot (issue #629; test_outbox_local_draft_sends_via_whosaid.sh runs the send)
setcfg
printf 'A local draft.\n' > "$T/local.txt"
t "a local teams draft is added" ob add wsx3 --app teams --chat "Test Person" --thread "$THREAD" --text-file "$T/local.txt"
sw=$(ob switches --json); way3=$(jq -r '.[] | select(.app=="teams") | .way' <<<"$sw")
eq "app-level way is still send" send "$way3"
ob verify wsx3 >/dev/null
as_decide preview wsx3 > "$T/card3.json" 2>&1
eq "the local draft's card says way send (#629)" send "$(jq -r .delivery.way "$T/card3.json" 2>/dev/null)"
t "the reason says OUTBOX stages it in whosaid" grep -q "stages this exact text in whosaid" "$T/card3.json"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
