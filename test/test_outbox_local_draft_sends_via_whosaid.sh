#!/usr/bin/env bash
# A Teams draft added with fleet outbox add (it lives only in this ledger) under the whosaid-format config
# (docs/outbox.example.json) used to be copy-only: its card said copy, so on send N the human had to paste it and press
# Send. Now, on send N, OUTBOX stages that exact approved text through `whosaid drafts stage-file` and sends it once with
# `whosaid drafts send ID --snapshot`, whose compose-box compare gate checks it. The approval rule is unchanged: one
# send N, that exact version, once. A stub `whosaid` (the only one on PATH) models the compose box: stage-file fills it,
# send --snapshot presses only when the box holds exactly the receipt's body. OUTBOX_TEST_FLEET runs an older tree for
# the red run. Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

EXAMPLE=$HERE/../docs/outbox.example.json
SB=$T/stub FX=$T/fixture
mkdir -p "$SB" "$T/drafts" "$FX/box" "$FX/press" "$T/home"
export HOME=$T/home WHOSAID_DRAFTS_DIR=$T/drafts
THREAD='19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2'
THREAD2='19:f1e2d3c4b5a60718293a4b5c6d7e8f90@thread.v2'
THREAD3='19:00112233445566778899aabbccddeeff@thread.v2'
THREAD4='19:ffeeddccbbaa99887766554433221100@thread.v2'
THREAD5='19:0f1e2d3c4b5a69788796a5b4c3d2e1f0@thread.v2'

cat > "$SB/whosaid" <<EOS
#!/usr/bin/env bash
# stub whosaid: a store of \$D/<id>.json, a compose box per thread under \$FX/box, one press marker per send
D="$T/drafts"; FX="$FX"
[ "\${1:-}" = teams ] && exec python3 "$HERE/outbox_whosaid_teams.py" "\$@"
[ "\${1:-}" = drafts ] || exit 2
echo "\$*" >> "\$FX/calls"
sha() { shasum -a 256 "\$1" | cut -d' ' -f1; }
box() { printf '%s' "\$1" | shasum -a 256 | cut -d' ' -f1; }
case "\${2:-}" in
  list) if ls "\$D"/*.json >/dev/null 2>&1; then jq -s 'map(del(.text))' "\$D"/*.json; else echo '[]'; fi; exit 0 ;;
  show) cat "\$D/\$3.json"; exit 0 ;;
  mark-sent) shift 2; echo "\$*" >> "\$FX/mark-sent.calls"; exit 0 ;;
  stage-file)
    f=\$3; id=\$(jq -r .id "\$f"); th=\$(jq -r .threadId "\$f"); body=\$(jq -r .body_file "\$f")
    [ -f "\$D/\$id.json" ] && { echo '{"staged":false,"exit":1,"error":"id is also a whosaid draft"}'; exit 1; }
    [ -f "\$FX/stage-fails" ] && { echo '{"staged":false,"exit":1,"error":"the stager failed"}'; exit 1; }
    h=\$(sha "\$body")
    [ "\$h" = "\$(jq -r .bodyHash "\$f")" ] || { echo '{"staged":false,"exit":1,"error":"bodyHash mismatch"}'; exit 1; }
    k=\$FX/box/\$(box "\$th")
    # like whosaid's stager: a box that holds any text, this same text included, is refused without --replace
    [ -s "\$k" ] && { echo '{"staged":false,"exit":1,"error":"compose box already holds text"}'; exit 1; }
    echo "\$h" > "\$k"; echo "\$id \$h" >> "\$FX/staged"
    jq -cn --arg id "\$id" --arg th "\$th" --arg h "\$h" '{id:\$id,to:"Test Person",thread_id:\$th,bodyHash:\$h,staged:true,exit:0}'
    exit 0 ;;
  send) ;;
  *) exit 2 ;;
esac
id=\$3; shift 3; file=; snap=0
while [ \$# -gt 0 ]; do
  case "\$1" in
    --approval-file) file=\$2; shift 2 ;;
    --snapshot) snap=1; shift ;;
    *) exit 2 ;;
  esac
done
[ "\${WHOSAID_DRAFTS_SEND:-}" = 1 ] || { echo "whosaid: drafts send needs WHOSAID_DRAFTS_SEND=1" >&2; exit 1; }
[ -f "\$file" ] || exit 1
body=\$(jq -r '.body_file // empty' "\$file")
[ -n "\$body" ] && [ -f "\$body" ] || { echo "whosaid: body_file missing" >&2; exit 1; }
bh=\$(sha "\$body")
if [ "\$snap" = 1 ]; then
  [ -f "\$D/\$id.json" ] && { echo "whosaid: --snapshot refuses a whosaid draft id" >&2; exit 1; }
  jq -e --arg bh "\$bh" '.hash == \$bh and .bodyHash == \$bh and .app == "teams"' "\$file" >/dev/null \
    || { echo "whosaid: receipt mismatch" >&2; exit 1; }
  th=\$(jq -r .threadId "\$file"); to=\$(jq -r .destination "\$file"); hash=\$bh
else
  draft="\$D/\$id.json"
  [ -f "\$draft" ] || { echo "whosaid: no such draft" >&2; exit 1; }
  jq -e --slurpfile d "\$draft" --arg bh "\$bh" '.hash == \$d[0].content_hash and .threadId == \$d[0].thread_id
    and .bodyHash == \$bh' "\$file" >/dev/null || { echo "whosaid: receipt mismatch" >&2; exit 1; }
  th=\$(jq -r .thread_id "\$draft"); to=\$(jq -r .to "\$draft"); hash=\$(jq -r .content_hash "\$draft")
  echo "\$bh" > "\$FX/box/\$(box "\$th")"  # whosaid's own stage put its draft in the box earlier
fi
k=\$FX/box/\$(box "\$th")
# the compare gate: the compose box must hold exactly the approved body
[ -s "\$k" ] && [ "\$(cat "\$k")" = "\$bh" ] || { echo "whosaid: compose box does not hold the approved text" >&2; exit 1; }
# a refusal before the press: the box keeps the staged text
[ -f "\$FX/send-refuses" ] && { echo '{"ok":false,"sent":false,"exit":1,"error":"refused before the press"}'; exit 1; }
: > "\$k"
cp "\$file" "\$FX/\$id.receipt.json"
: > "\$FX/press/\$id.\$(ls "\$FX/press" | wc -l | tr -d ' ')"
jq -c --arg th "\$th" --arg to "\$to" --arg h "\$hash" '{id:.id, chat:\$to, thread_id:\$th, hash:\$h,
  target:"teams-chat-window", title:"Test Person", ok:true, result:"sent", sent:true, box_emptied:true,
  message_shown:true, mid:null, attempt_at:(now|strftime("%Y-%m-%dT%H:%M:%SZ")), exit:0,
  approval:{by:.by, words:.words, decision_id:.decision_id}}' "\$file"
EOS
chmod +x "$SB/whosaid"
printf '#!/bin/sh\ncat "$1" > "%s/clipboard"\n' "$FX" > "$SB/fake-copy"; chmod +x "$SB/fake-copy"
export PATH="$SB:$PATH"
eq "the only whosaid on PATH is the stub" "$SB/whosaid" "$(command -v whosaid)"

presses() { ls "$FX/press" | grep -c "^$1\." | tr -d ' '; }
stages() { if [ -f "$FX/staged" ]; then grep -c "^$1 " "$FX/staged" | tr -d ' '; else echo 0; fi; }
snapshot_sends() { if [ -f "$FX/calls" ]; then grep -c "^drafts send $1 .*--snapshot" "$FX/calls" | tr -d ' '; else echo 0; fi; }
setcfg() { jq --arg c "$SB/fake-copy" '.send.enabled=true | .switches.teams=true | .copy.command=[$c, "{body_file}"]' \
  "$EXAMPLE" > "$CFG"; }
local_draft() { # id thread text
  printf '%s\n' "$3" > "$T/$1.txt"
  ob add "$1" --app teams --chat "Test Person" --thread "$2" --text-file "$T/$1.txt" >/dev/null && ob verify "$1" >/dev/null
}
setcfg

# ---- (1) the repro: a local teams draft under format whosaid gets a send card and goes out through whosaid once
local_draft loc1 "$THREAD" "A local draft."
as_decide preview loc1 > "$T/card1.json" 2>&1
eq "the local draft's card says way send" send "$(jq -r .delivery.way "$T/card1.json" 2>/dev/null)"
preview loc1
t "approve with send NUMBER" approve loc1
out=$(send loc1 2>&1); rc=$?
eq "send as OUTBOX exits 0" 0 "$rc"
eq "ledger state is sent" sent "$(state loc1)"
eq "it was staged through stage-file once" 1 "$(stages loc1)"
eq "it was sent with --snapshot once" 1 "$(snapshot_sends loc1)"
eq "one press" 1 "$(presses loc1)"
want=$(shasum -a 256 "$FLEET_STATE/outbox/bodies/loc1.md" | cut -d' ' -f1)
eq "the staged text is the approved body" "loc1 $want" "$(grep '^loc1 ' "$FX/staged" 2>/dev/null)"
eq "the receipt binds the same body" "$want" "$(jq -r .bodyHash "$FX/loc1.receipt.json" 2>/dev/null)"
t "the stage ran before the press" awk '/stage-file/{s=NR} /^drafts send loc1/{p=NR} END{exit !(s && p && s<p)}' "$FX/calls"
t "nothing closes a local draft in whosaid's store" test ! -s "$FX/mark-sent.calls"

# ---- (2) once: a second send of the spent approval stages and presses nothing
refused "a second send is refused" send loc1
eq "still one stage" 1 "$(stages loc1)"
eq "still one press" 1 "$(presses loc1)"

# ---- (3) no approval: nothing is staged or pressed
local_draft loc2 "$THREAD2" "Another local draft."
preview loc2
refused "send without an approval is refused" send loc2
eq "no stage without an approval" 0 "$(stages loc2)"
eq "no press without an approval" 0 "$(presses loc2)"

# ---- (4) the text changed after the approval: nothing is staged or pressed
t "approve loc2" approve loc2
local_draft loc2 "$THREAD2" "Another local draft, changed."
refused "send after the text changed is refused" send loc2
eq "no stage after a change" 0 "$(stages loc2)"
eq "no press after a change" 0 "$(presses loc2)"

# ---- (5) the stage fails: nothing is pressed and the approval is not spent, so the same send N works again
preview loc2; t "approve the changed loc2" approve loc2
: > "$FX/stage-fails"
refused "send fails when the stage fails" send loc2
eq "no press when the stage fails" 0 "$(presses loc2)"
eq "the draft is not delivery-unclear" verified "$(state loc2)"
rm -f "$FX/stage-fails"
out=$(send loc2 2>&1); rc=$?
eq "the same approval sends once the stager works" 0 "$rc"
eq "loc2 is sent" sent "$(state loc2)"
eq "loc2 pressed once" 1 "$(presses loc2)"

# ---- (6) control: a whosaid draft still goes through whosaid's own send, with no stage-file and no --snapshot
jq -n --arg th "$THREAD" '{id:"wsd1",state:"staged",thread_id:$th,to:"Test Person",text:"A whosaid draft.",
  content_hash:"0123456789abcdef",pages:[],mentions:[]}' > "$T/drafts/wsd1.json"
ob sync >/dev/null
preview wsd1; t "approve the whosaid draft" approve wsd1
out=$(send wsd1 2>&1); rc=$?
eq "the whosaid draft sends" 0 "$rc"
eq "the whosaid draft is not staged through stage-file" 0 "$(stages wsd1)"
eq "the whosaid draft is sent without --snapshot" 0 "$(snapshot_sends wsd1)"
eq "the whosaid draft pressed once" 1 "$(presses wsd1)"

# ---- (7) control: with the teams switch off the local draft is still a copy
jq '.switches.teams=false' "$CFG" > "$T/c" && mv "$T/c" "$CFG"
local_draft loc3 "$THREAD3" "A third local draft."
as_decide preview loc3 > "$T/card3.json" 2>&1
eq "switch off: the card says way copy" copy "$(jq -r .delivery.way "$T/card3.json" 2>/dev/null)"
setcfg

# ---- (7b) whosaid refuses before the press (not delivered): the approval still counts, but the staged text is still in
#      the compose box, so the retry's stage is refused, presses nothing and says to clear the box. Cleared, it sends once.
local_draft loc5 "$THREAD4" "A fifth local draft."
preview loc5; t "approve loc5" approve loc5
: > "$FX/send-refuses"
refused "whosaid refuses before the press" send loc5
eq "loc5 is back to verified, not unclear" verified "$(state loc5)"
eq "loc5 was staged once" 1 "$(stages loc5)"
rm -f "$FX/send-refuses"
refused "the retry is refused while the box holds the staged text" send loc5
t "the refusal says to clear the box" grep -q "clear it in Teams" "$T/refusal"
eq "no press while the box is full" 0 "$(presses loc5)"
eq "still verified" verified "$(state loc5)"
: > "$FX/box/$(printf '%s' "$THREAD4" | shasum -a 256 | cut -d' ' -f1)"  # the human clears the box in Teams
out=$(send loc5 2>&1); rc=$?
eq "the same approval sends once the box is clear" 0 "$rc"
eq "loc5 is sent" sent "$(state loc5)"
eq "loc5 pressed once" 1 "$(presses loc5)"

# ---- (7c) issue #768: OUTBOX staged the local draft first (fleet outbox stage, as its role says), so the compose box
#      already holds exactly that text. Send N doesn't stage it again (whosaid would refuse a full box); it sends once,
#      and whosaid's compare gate checks the box holds the approved text.
local_draft loc6 "$THREAD5" "A sixth local draft, staged first."
t "OUTBOX stages loc6 first" as_outbox "$FLEET" outbox stage loc6
eq "loc6 is staged" staged "$(state loc6)"
eq "loc6 was staged once" 1 "$(stages loc6)"
preview loc6; t "approve loc6" approve loc6
out=$(send loc6 2>&1); rc=$?
eq "#768: send of a pre-staged local draft exits 0" 0 "$rc"
eq "and loc6 is sent" sent "$(state loc6)"
eq "and it was not staged a second time" 1 "$(stages loc6)"
eq "and pressed once" 1 "$(presses loc6)"

# ---- (8) control: a local draft with no thread is still refused before any card
printf 'No thread.\n' > "$T/loc4.txt"
ob add loc4 --app teams --chat "Test Person" --text-file "$T/loc4.txt" >/dev/null; ob verify loc4 >/dev/null
refused "a local draft with no thread gets no card" as_decide preview loc4
eq "no stage for the threadless draft" 0 "$(stages loc4)"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
