#!/usr/bin/env bash
# Issue #711: one Teams chat open in two browser tabs, A opened by an agent (a cdp-toolkit origin record) and B with no
# record (it stands in for the human's tab, where they may be typing). OUTBOX must stage only into A, replace there in
# any ledger state, press Send only in A after a read-back of A's compose box, and refuse with the approval unspent
# when the tab or the box is wrong. A stub `whosaid` (the only one on PATH) keeps one compose box per tab and, like
# whosaid's stager, uses the first Teams tab when it gets no --tab. A stub DevTools endpoint (FLEET_CDP_URL) lists the
# tabs. OUTBOX_TEST_FLEET runs an older tree for the red run. Exit 1 on any FAIL.
# Issue #843: the stub prints no version, so the kit keeps this #711 tab rule (app first needs whosaid 1.73.0 or later;
# test_outbox_stage_app_first.py covers it).
. "$(dirname "$0")/outbox_common.sh"

SB=$T/stub FX=$T/fixture
mkdir -p "$SB" "$T/drafts" "$FX/box" "$FX/press" "$FX/cdp/json" "$CDP_ARTIFACT_DIR" "$T/home"
export HOME=$T/home WHOSAID_DRAFTS_DIR=$T/drafts
THREAD='19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2'
TAB_A=A0A0A0A0A0A0A0A0A0A0A0A0A0A0A0A0
TAB_B=B1B1B1B1B1B1B1B1B1B1B1B1B1B1B1B1
TAB_C=C2C2C2C2C2C2C2C2C2C2C2C2C2C2C2C2
HUMAN_TEXT=human-is-typing-here

cat > "$SB/whosaid" <<EOS
#!/usr/bin/env bash
# stub whosaid: one compose box per tab under \$FX/box/<tab>; no --tab means the first tab in \$FX/tabs
D="$T/drafts"; FX="$FX"
[ "\${1:-}" = teams ] && exec python3 "$HERE/outbox_whosaid_teams.py" "\$@"
[ "\${1:-}" = drafts ] || exit 2
echo "\$*" >> "\$FX/calls"
sha() { shasum -a 256 "\$1" | cut -d' ' -f1; }
verb=\${2:-}; shift 2
case "\$verb" in
  list) echo '[]'; exit 0 ;;
  stage-file)
    f=\$1; shift; tab=; rep=0
    while [ \$# -gt 0 ]; do case "\$1" in --tab) tab=\$2; shift 2 ;; --replace) rep=1; shift ;; *) exit 2 ;; esac; done
    [ -n "\$tab" ] || tab=\$(head -1 "\$FX/tabs")
    grep -qx "\$tab" "\$FX/tabs" || { echo '{"staged":false,"exit":1,"error":"no tab"}'; exit 1; }
    id=\$(jq -r .id "\$f"); body=\$(jq -r .body_file "\$f"); h=\$(sha "\$body")
    [ "\$h" = "\$(jq -r .bodyHash "\$f")" ] || { echo '{"staged":false,"exit":1,"error":"bodyHash mismatch"}'; exit 1; }
    k=\$FX/box/\$tab
    if [ -s "\$k" ] && [ "\$rep" = 0 ]; then
      jq -cn --arg n "\$(wc -c < "\$k" | tr -d ' ')" '{staged:false,exit:1,error:("compose box already holds "+\$n+" chars; rerun with --replace")}'
      exit 1
    fi
    echo "\$h" > "\$k"; echo "\$id \$tab \$h" >> "\$FX/staged"
    jq -cn --arg id "\$id" --arg h "\$h" '{id:\$id,to:"Test Person",thread_id:"t",bodyHash:\$h,staged:true,exit:0}'
    exit 0 ;;
  send) ;;
  *) exit 2 ;;
esac
id=\$1; shift; file=; tab=; dry=0
while [ \$# -gt 0 ]; do
  case "\$1" in
    --approval-file) file=\$2; shift 2 ;;
    --snapshot) shift ;;
    --tab) tab=\$2; shift 2 ;;
    --dry-run) dry=1; shift ;;
    *) exit 2 ;;
  esac
done
[ "\${WHOSAID_DRAFTS_SEND:-}" = 1 ] || exit 1
[ -n "\$tab" ] || tab=\$(head -1 "\$FX/tabs")
bh=\$(sha "\$(jq -r .body_file "\$file")")
k=\$FX/box/\$tab
if ! { [ -s "\$k" ] && [ "\$(cat "\$k")" = "\$bh" ]; }; then
  echo '{"ok":false,"sent":false,"result":"not_sent","exit":1,"error":"the compose box is not the staged draft"}'; exit 1
fi
h=\$(jq -r .hash "\$file")
if [ "\$dry" = 1 ]; then
  echo "\$id \$tab" >> "\$FX/readbacks"
  jq -cn --arg id "\$id" --arg h "\$h" --arg t "\$tab" '{id:\$id,ok:true,result:"dry-run",sent:false,hash:\$h,target:\$t}'
  exit 0
fi
: > "\$k"
: > "\$FX/press/\$id.\$tab.\$(ls "\$FX/press" | wc -l | tr -d ' ')"
jq -c --arg h "\$h" --arg t "\$tab" '{id:.id, chat:"Test Person", thread_id:.threadId, hash:\$h, target:\$t,
  title:"Test Person", ok:true, result:"sent", sent:true, box_emptied:true, message_shown:true, mid:null,
  attempt_at:(now|strftime("%Y-%m-%dT%H:%M:%SZ")), exit:0, approval:{by:.by, words:.words, decision_id:.decision_id}}' "\$file"
EOS
chmod +x "$SB/whosaid"
export PATH="$SB:$PATH"
eq "the only whosaid on PATH is the stub" "$SB/whosaid" "$(command -v whosaid)"

# ---- the browser: a stub DevTools endpoint that lists the tabs in $FX/tabs, all on Teams
tabs() { # tab ids, first is what the stager picks with no --tab
  printf '%s\n' "$@" > "$FX/tabs"
  for i in "$@"; do printf '{"id":"%s","type":"page","url":"https://teams.microsoft.com/v2/","title":"Chat | Test Person"}\n' "$i"; done \
    | jq -s . > "$FX/cdp/json/list"
}
agent_tab() { jq -n --arg t "$1" '{backend:"chrome",targetId:$t,openedBy:"cli",kept:false,label:"outbox",createdAt:1,pid:1}' \
  > "$CDP_ARTIFACT_DIR/origin-chrome-$1.json"; }
echo '{"Browser":"stub"}' > "$FX/cdp/json/version"
PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
python3 "$(dirname "$0")/loopback_httpd.py" --port "$PORT" --directory "$FX/cdp" >/dev/null 2>&1 &  # no getfqdn at bind (#367, #727)
HTTP_PID=$!
trap 'rc=$?; kill $HTTP_PID 2>/dev/null; (exit "$rc"); cleanup' EXIT  # cleanup reads $?: hand it the run's code, not kill's
export FLEET_CDP_URL=http://127.0.0.1:$PORT
for _ in $(seq 1 100); do curl -sf "$FLEET_CDP_URL/json/version" >/dev/null && break; sleep 0.1; done
t "the stub browser answers" curl -sf "$FLEET_CDP_URL/json/version"
agent_tab "$TAB_A"
tabs "$TAB_B" "$TAB_A"

box() { cat "$FX/box/$1" 2>/dev/null; }
human_types() { echo "$HUMAN_TEXT" > "$FX/box/$TAB_B"; }
presses() { ls "$FX/press" | grep -c "^$1\.${2:-}" | tr -d ' '; }
sha_of() { shasum -a 256 "$FLEET_STATE/outbox/bodies/$1.md" | cut -d' ' -f1; }
ledger() { jq -r --arg i "$1" --arg k "$2" '.[$i][$k] // "none"' "$L"; }
setcfg() { jq '.send.enabled=true | .switches.teams=true' "$HERE/../docs/$1" > "$CFG"; }
draft() { # id text
  printf '%s\n' "$2" > "$T/$1.txt"
  ob add "$1" --app teams --chat "Test Person" --thread "$THREAD" --text-file "$T/$1.txt" >/dev/null && ob verify "$1" >/dev/null
}
clear_boxes() { rm -f "$FX/box/"*; human_types; }
setcfg outbox.whosaid-ledger.example.json  # the reporter's setup: adapter.stage is drafts stage-file {stage_file}
human_types

# the kit's cdp-toolkit CLI (FLEET_CDP_CLI), a stub: `new_page` opens tab TAB_D the way the toolkit does (an origin record,
# the tab listed on Teams, a call logged); it fails while $FX/cdp_down exists. Never the real toolkit or a real browser.
TAB_D=D3D3D3D3D3D3D3D3D3D3D3D3D3D3D3D3
cat > "$SB/cdp" <<EOS
#!/usr/bin/env bash
echo "\$*" >> "$FX/cdp_calls"
[ "\${1:-}" = new_page ] || exit 2
[ ! -e "$FX/cdp_down" ] || { echo "Error: browser did not answer" >&2; exit 1; }
echo "$TAB_D" >> "$FX/tabs"
jq -c '. + [{"id":"$TAB_D","type":"page","url":"https://teams.microsoft.com/v2/","title":"Teams"}]' "$FX/cdp/json/list" > "$FX/cdp/json/list.new" \
  && mv "$FX/cdp/json/list.new" "$FX/cdp/json/list"
jq -n '{backend:"chrome",targetId:"$TAB_D",openedBy:"cli",kept:false,label:"outbox",createdAt:1,pid:1}' > "$CDP_ARTIFACT_DIR/origin-chrome-$TAB_D.json"
echo '{"targetId":"$TAB_D"}'
EOS
chmod +x "$SB/cdp"
export FLEET_CDP_CLI="$SB/cdp"
: > "$FX/cdp_down"  # down until (8)

# ---- (1) stage lands only in the agent tab, and the tab is recorded
draft demo-1 "First text."
out=$(ob stage demo-1 --tab "$TAB_A"); rc=$?
eq "(1) stage --tab A exits 0" 0 "$rc"
eq "(1) tab A holds the draft" "$(sha_of demo-1)" "$(box "$TAB_A")"
eq "(1) tab B is untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"
eq "(1) the ledger records stagedTab A" "$TAB_A" "$(ledger demo-1 stagedTab)"
eq "(1) the staged event carries stagedTab A" "$TAB_A" \
  "$(jq -rs 'map(select(.event=="staged" and .id=="demo-1"))|last|.stagedTab // "none"' "$FLEET_STATE/outbox/log.jsonl")"

# ---- (2) no --tab with both tabs showing the thread: only an agent tab is used, never B
clear_boxes
draft demo-2 "Second text."
ob stage demo-2 >"$T/out2" 2>&1
eq "(2) tab B is untouched by a stage with no --tab" "$HUMAN_TEXT" "$(box "$TAB_B")"
eq "(2) the stage went to agent tab A" "$(sha_of demo-2)" "$(box "$TAB_A")"
eq "(2) stagedTab is A" "$TAB_A" "$(ledger demo-2 stagedTab)"
clear_boxes; tabs "$TAB_B"
draft demo-2b "Second text, only the human's tab open."
refused "(2) only the human's tab open: refused" ob stage demo-2b
t "(2) the refusal names tab B" grep -q "$TAB_B" "$T/refusal"
eq "(2) tab B is still untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"
agent_tab "$TAB_C"; tabs "$TAB_B" "$TAB_A" "$TAB_C"
refused "(2) two agent tabs: refused" ob stage demo-2b
t "(2) the refusal names both agent tabs" grep -q "$TAB_A, $TAB_C" "$T/refusal"
eq "(2) tab B untouched with two agent tabs" "$HUMAN_TEXT" "$(box "$TAB_B")"
tabs "$TAB_B" "$TAB_A"

# ---- (3) replace from verified leaves only the new text, with no "compose box already holds" error
clear_boxes
draft demo-3 "Third text."
ob stage demo-3 --tab "$TAB_A" >/dev/null
draft demo-3 "Third text, edited."
eq "(3) the edited draft is verified again" verified "$(state demo-3)"
out=$(ob stage demo-3 --replace --tab "$TAB_A"); rc=$?
eq "(3) stage --replace --tab A from verified exits 0" 0 "$rc"
t "(3) no compose box already holds error" hasnot "$out" "already holds"
eq "(3) tab A holds only the new text" "$(sha_of demo-3)" "$(box "$TAB_A")"
eq "(3) demo-3 is staged" staged "$(state demo-3)"
eq "(3) tab B untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"

# ---- (5) send refuses a tab no agent opened; nothing pressed, the approval unspent
clear_boxes
draft demo-5 "Fifth text."
ob stage demo-5 --tab "$TAB_A" >/dev/null
preview demo-5; t "(5) approve demo-5" approve demo-5
echo "$(sha_of demo-5)" > "$FX/box/$TAB_B"  # the same text sits in B, so only the tab check can stop it
jq --arg t "$TAB_B" '."demo-5".stagedTab=$t' "$L" > "$T/l" && mv "$T/l" "$L"
refused "(5) send with stagedTab B is refused" send demo-5
eq "(5) nothing pressed" 0 "$(presses demo-5)"
eq "(5) demo-5 is still staged, not unclear" staged "$(state demo-5)"
jq --arg t "$TAB_A" '."demo-5".stagedTab=$t' "$L" > "$T/l" && mv "$T/l" "$L"
out=$(send demo-5 2>&1); rc=$?
eq "(5) the same approval sends from tab A" 0 "$rc"
eq "(5) one press, in tab A" 1 "$(presses demo-5 "$TAB_A")"
eq "(5) no press in tab B" 0 "$(presses demo-5 "$TAB_B")"

# ---- (6) send refuses a read-back mismatch; nothing pressed, the approval unspent
clear_boxes
draft demo-6 "Sixth text."
ob stage demo-6 --tab "$TAB_A" >/dev/null
preview demo-6; t "(6) approve demo-6" approve demo-6
echo "one-character-changed" > "$FX/box/$TAB_A"
refused "(6) send after the box changed is refused" send demo-6
eq "(6) nothing pressed" 0 "$(presses demo-6)"
eq "(6) demo-6 still staged" staged "$(state demo-6)"
t "(6) the refusal says the approval still counts" grep -q "approval still counts" "$T/refusal"
ob stage demo-6 --replace --tab "$TAB_A" >/dev/null
out=$(send demo-6 2>&1); rc=$?
eq "(6) the same approval sends after a restage" 0 "$rc"
eq "(6) one press in tab A" 1 "$(presses demo-6 "$TAB_A")"

# ---- (7) mark-staged records a hand stage only after the read-back, then send presses in that tab only
clear_boxes
draft demo-7 "Seventh text."
S7=$(sha_of demo-7)
echo "$S7" > "$FX/box/$TAB_A"  # staged by hand: whosaid drafts stage-file FILE --tab A
refused "(7) mark-staged with a wrong --sha is refused" ob mark-staged demo-7 --tab "$TAB_A" --sha 0000000000000000000000000000000000000000000000000000000000000000
refused "(7) mark-staged in tab B is refused" ob mark-staged demo-7 --tab "$TAB_B" --sha "$S7"
eq "(7) still verified after the refusals" verified "$(state demo-7)"
out=$(ob mark-staged demo-7 --tab "$TAB_A" --sha "$S7"); rc=$?
eq "(7) mark-staged in tab A exits 0" 0 "$rc"
eq "(7) demo-7 is staged" staged "$(state demo-7)"
eq "(7) stagedTab is A" "$TAB_A" "$(ledger demo-7 stagedTab)"
preview demo-7; t "(7) approve demo-7" approve demo-7
out=$(send demo-7 2>&1); rc=$?
eq "(7) send exits 0" 0 "$rc"
eq "(7) one press, in tab A" 1 "$(presses demo-7 "$TAB_A")"
eq "(7) tab B untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"

# ---- (4) stage-on-send (whosaid format, docs/outbox.example.json) with an earlier text left in tab A: replaced there
setcfg outbox.example.json
clear_boxes
draft loc4 "Fourth text."
ob stage loc4 --tab "$TAB_A" >/dev/null
eq "(4) loc4 staged in tab A through stage-file" "$(sha_of loc4)" "$(box "$TAB_A")"
draft loc4 "Fourth text, edited after the stage."
eq "(4) loc4 is verified again, the old text still in tab A" verified "$(state loc4)"
preview loc4; t "(4) approve loc4" approve loc4
out=$(send loc4 2>&1); rc=$?
eq "(4) send exits 0" 0 "$rc"
eq "(4) loc4 is sent" sent "$(state loc4)"
eq "(4) one press, in tab A" 1 "$(presses loc4 "$TAB_A")"
t "(4) the stage on send replaced tab A" grep -q "stage-file .* --replace --tab $TAB_A" "$FX/calls"
eq "(4) tab B untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"

# ---- (8) only the human's tab is open and OUTBOX has no browser tool: the kit opens its own agent tab and stages there
setcfg outbox.whosaid-ledger.example.json
clear_boxes; tabs "$TAB_B"; rm -f "$CDP_ARTIFACT_DIR/origin-chrome-$TAB_D.json"; : > "$FX/cdp_calls"
draft demo-8 "Eighth text."
refused "(8) the toolkit down: a stage with only the human's tab is refused" ob stage demo-8
t "(8) the refusal says the kit could not open its own tab" grep -q "could not open its own tab" "$T/refusal"
eq "(8) tab B untouched when the open failed" "$HUMAN_TEXT" "$(box "$TAB_B")"
rm -f "$FX/cdp_down"; : > "$FX/cdp_calls"
out=$(ob stage demo-8); rc=$?
eq "(8) the toolkit up: the stage exits 0" 0 "$rc"
eq "(8) one new_page, on the Teams site root" 1 "$(grep -c '^new_page' "$FX/cdp_calls" | tr -d ' ')"
t "(8) the new tab opened on the Teams site, not the human's chat" grep -q 'https://teams.microsoft.com/' "$FX/cdp_calls"
eq "(8) the draft is in the kit's own tab" "$(sha_of demo-8)" "$(box "$TAB_D")"
eq "(8) the human's tab B is untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"
eq "(8) stagedTab is the new tab" "$TAB_D" "$(ledger demo-8 stagedTab)"
refused "(8) send with no approval is refused" send demo-8
eq "(8) nothing pressed without the human's send N" 0 "$(presses demo-8)"
preview demo-8; t "(8) approve demo-8" approve demo-8
out=$(send demo-8 2>&1); rc=$?
eq "(8) the approved send exits 0" 0 "$rc"
eq "(8) one press, in the kit's tab" 1 "$(presses demo-8 "$TAB_D")"
eq "(8) no press in the human's tab" 0 "$(presses demo-8 "$TAB_B")"
eq "(8) the human's box still untouched" "$HUMAN_TEXT" "$(box "$TAB_B")"
clear_boxes; draft demo-8b "Eighth text, again."
: > "$FX/cdp_calls"; ob stage demo-8b >/dev/null
eq "(8) a second stage reuses the agent tab, no new_page" 0 "$(grep -c '^new_page' "$FX/cdp_calls" | tr -d ' ')"
eq "(8) the second draft is in the kit's tab" "$(sha_of demo-8b)" "$(box "$TAB_D")"

setcfg outbox.example.json

# ---- control: with no Teams tab in the browser (the Teams app), stage and send run as before, with no --tab
tabs; echo "$TAB_B" > "$FX/tabs"; rm -f "$FX/box/"*  # the Teams app's one chat window, its box empty
draft loc9 "Ninth text."
before=$(wc -l < "$FX/calls" | tr -d ' ')
preview loc9; t "control: approve loc9" approve loc9
out=$(send loc9 2>&1); rc=$?
eq "control: a send with no browser tabs exits 0" 0 "$rc"
eq "control: loc9 pressed once" 1 "$(presses loc9)"
eq "control: no --tab and no read-back when no tab is known" 0 "$(tail -n +$((before+1)) "$FX/calls" | grep -c -- '--tab\|--dry-run' | tr -d ' ')"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
