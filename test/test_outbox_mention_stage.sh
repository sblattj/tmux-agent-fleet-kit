#!/usr/bin/env bash
# Issue #731: a Teams draft whose text starts with an @mention picked from the chat's @ list.
# (1) `add --mention` carries the name to the stage file, onto the card and into the receipt; a stage into the agent's
#     tab is confirmed by a read-back of the compose box, mentions included.
# (2) the report's case: OUTBOX stages it by hand (mention picked), mark-staged's read-back passes, and the human's
#     send N presses Send, once, in that tab. Before the fix the receipt said no mentions, so the read-back failed.
# (3) a box whose mention isn't the card's (or text that isn't) is refused, nothing pressed, the approval unspent.
# (4) `hand-sent`: OUTBOX pressed Send by hand for the approved card. It spends that approval and records
#     delivery-unclear (never expired, never sent on OUTBOX's word); the chat look passes --mention to whosaid's
#     arrived and a proving post settles it sent. No live send N: refused, nothing recorded. Only OUTBOX may run it.
# (8) #736: a whosaid that reports 1.70.0 or later gets the mentions on posted too, so the Teams cache settles a mention
#     post without the open chat; (9) an older one keeps posted's argv as it was, and arrived still settles it.
# A stub `whosaid` (the only one on PATH) keeps one compose box per tab: the text's hash and the mentions picked. Like
# whosaid's stager it refuses an @Name no mention covers; like its sender it compares text and mentions with the
# receipt. A stub DevTools endpoint lists the tabs. Nothing reaches a real chat. Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

SB=$T/stub FX=$T/fixture
mkdir -p "$SB" "$T/drafts" "$FX/box" "$FX/press" "$FX/cdp/json" "$CDP_ARTIFACT_DIR" "$T/home"
export HOME=$T/home WHOSAID_DRAFTS_DIR=$T/drafts FX TEAMS_STUB=$HERE/outbox_whosaid_teams.py
THREAD='19:7c1d2e3f405162738495a6b7c8d9e0f1@thread.v2'
TAB_A=A7A7A7A7A7A7A7A7A7A7A7A7A7A7A7A7
TAB_B=B8B8B8B8B8B8B8B8B8B8B8B8B8B8B8B8
NAME='Alex Example'
OTHER='Alex Other'

cat > "$SB/whosaid" <<'EOS'
#!/usr/bin/env python3
"""stub whosaid drafts stage-file|send|posted|arrived for test_outbox_mention_stage.sh"""
import hashlib, json, os, re, sys, time
from pathlib import Path
fx = Path(os.environ["FX"])
args = sys.argv[1:]
if args == ["--version"]:  # $FX/version holds the version to report (#736); no file: no version, like an old build
    if not (fx / "version").exists():
        sys.exit(2)
    with (fx / "calls").open("a") as f:
        f.write(json.dumps(args) + "\n")
    v = (fx / "version").read_text().strip()
    print("whosaid %s (git v%s)" % (v, v))
    sys.exit(0)
if args[:1] == ["teams"]:
    os.execv(sys.executable, [sys.executable, os.environ["TEAMS_STUB"]] + args)
if args[:1] != ["drafts"]:
    sys.exit(2)
with (fx / "calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
verb, rest = args[1], args[2:]
def opt(name):
    return rest[rest.index(name) + 1] if name in rest else None
def opts(name):
    return [rest[i + 1] for i, w in enumerate(rest) if w == name]
def tab():
    return opt("--tab") or (fx / "tabs").read_text().split()[0]
def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def bare(text, mentions):
    for name in mentions:  # the stager types the picked mention, then the rest of the text without its @Name
        text = re.sub(r"@%s\b\s*" % re.escape(name), "", text, count=1)
    return text
def say(obj, rc):
    print(json.dumps(obj))
    sys.exit(rc)
if verb == "stage-file":
    f = json.loads(Path(rest[0]).read_text())
    t, mentions = tab(), f.get("mentions") or []
    if t not in (fx / "tabs").read_text().split():
        say({"staged": False, "exit": 1, "error": "no tab"}, 1)
    if sha(f["body_file"]) != f["bodyHash"]:
        say({"staged": False, "exit": 1, "error": "bodyHash mismatch"}, 1)
    text = Path(f["body_file"]).read_text()
    first = {m.split()[0] for m in mentions}
    loose = [w for w in re.findall(r"@([A-Z][\w'-]*)", text) if w not in first]
    if loose:
        say({"staged": False, "exit": 1, "error": "unlisted @mention: @%s; pass --mention" % loose[0]}, 1)
    box = fx / "box" / t
    if box.exists() and box.read_text() and "--replace" not in rest:
        say({"staged": False, "exit": 1, "error": "compose box already holds text; rerun with --replace"}, 1)
    picked = [] if (fx / "drop-mentions").exists() else mentions  # a stager that typed the text but lost the pick
    box.write_text(json.dumps({"text": hashlib.sha256(bare(text, mentions).encode()).hexdigest(), "mentions": picked}))
    with (fx / "stagefiles").open("a") as g:
        g.write(json.dumps(f) + "\n")
    say({"id": f["id"], "bodyHash": f["bodyHash"], "staged": True, "exit": 0}, 0)
if verb == "send":
    if os.environ.get("WHOSAID_DRAFTS_SEND") != "1":
        sys.exit(1)
    receipt = json.loads(Path(opt("--approval-file")).read_text())
    t, mentions = tab(), receipt.get("mentions") or []
    box = fx / "box" / t
    held = json.loads(box.read_text()) if box.exists() and box.read_text() else {}
    want = hashlib.sha256(bare(Path(receipt["body_file"]).read_text(), mentions).encode()).hexdigest()
    if held.get("text") != want:
        say({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "error": "compose box text differs"}, 1)
    if held.get("mentions") != mentions:
        say({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
             "error": "mentions differ: staged %d, box %d" % (len(mentions), len(held.get("mentions") or []))}, 1)
    if "--dry-run" in rest:
        with (fx / "readbacks").open("a") as g:
            g.write("%s %s\n" % (rest[0], t))
        say({"id": rest[0], "ok": True, "result": "dry-run", "sent": False, "hash": receipt["hash"], "target": t}, 0)
    box.write_text("")
    n = len(os.listdir(fx / "press"))
    (fx / "press" / ("%s.%s.%d" % (rest[0], t, n))).touch()
    say({"id": receipt["id"], "chat": "Test Person", "thread_id": receipt.get("threadId"), "title": "Test Person",
         "hash": receipt["hash"], "target": t, "ok": True, "result": "sent",
         "sent": True, "box_emptied": True, "message_shown": True, "mid": None,
         "attempt_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "exit": 0,
         "approval": {"by": receipt.get("by"), "words": receipt.get("words"),
                      "decision_id": receipt.get("decision_id")}}, 0)
if verb in ("posted", "arrived"):
    # the chat holds the posts in $FX/chat: {mid, text (the typed form), mentions}; posted without --mention (whosaid
    # before 1.70.0) compares the whole body and misses a mention post. $FX/arrived-blind: the open chat can't tell
    body = Path(opt("--body-file")).read_text()
    names = opts("--mention")
    if verb == "arrived" and (fx / "arrived-blind").exists():
        say({"result": "unknown", "exit": 4}, 4)
    posts = [json.loads(x) for x in (fx / "chat").read_text().splitlines()] if (fx / "chat").exists() else []
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rows = []
    for p in posts:
        same = (p["text"] == body if verb == "posted" and not names
                else p["mentions"] == names and p["text"] == bare(body, names))
        rows.append({"mid": p["mid"], "message_id": p["mid"], "mine": True, "matches": same, "at": now, "text": "x"})
    matched = [r["mid"] for r in rows if r["matches"]]
    out = {"posts": rows, "match": {"matched": matched, "count": len(matched), "near": []},
           "exit": 0 if len(matched) == 1 else 1}
    if verb == "arrived" and not matched:
        out["result"] = "not_found"
    say(out, out["exit"])
sys.exit(2)
EOS
chmod +x "$SB/whosaid"
export PATH="$SB:$PATH"
eq "the only whosaid on PATH is the stub" "$SB/whosaid" "$(command -v whosaid)"

# ---- the browser: a stub DevTools endpoint; tab A an agent opened, tab B the human's
tabs() {
  printf '%s\n' "$@" > "$FX/tabs"
  for i in "$@"; do printf '{"id":"%s","type":"page","url":"https://teams.microsoft.com/v2/","title":"Chat | Test Person"}\n' "$i"; done \
    | jq -s . > "$FX/cdp/json/list"
}
agent_tab() { jq -n --arg t "$1" '{backend:"chrome",targetId:$t,openedBy:"cli",kept:false,label:"outbox",createdAt:1,pid:1}' \
  > "$CDP_ARTIFACT_DIR/origin-chrome-$1.json"; }
echo '{"Browser":"stub"}' > "$FX/cdp/json/version"
PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
python3 "$(dirname "$0")/loopback_httpd.py" --port "$PORT" --directory "$FX/cdp" >/dev/null 2>&1 &
HTTP_PID=$!
trap 'rc=$?; kill $HTTP_PID 2>/dev/null; (exit $rc); cleanup' EXIT  # cleanup exits with the status it finds
export FLEET_CDP_URL=http://127.0.0.1:$PORT
for _ in $(seq 1 100); do curl -sf "$FLEET_CDP_URL/json/version" >/dev/null && break; sleep 0.1; done
t "the stub browser answers" curl -sf "$FLEET_CDP_URL/json/version"
agent_tab "$TAB_A"
tabs "$TAB_B" "$TAB_A"

ledger() { jq -c --arg i "$1" --arg k "$2" '.[$i][$k] // "none"' "$L"; }
sha_of() { shasum -a 256 "$FLEET_STATE/outbox/bodies/$1.md" | cut -d' ' -f1; }
presses() { ls "$FX/press" | grep -c "^$1\.${2:-}" | tr -d ' '; }
mentions_in_box() { jq -c .mentions "$FX/box/$1" 2>/dev/null || echo none; }
status_of() { as_decide status --json | jq -r --arg i "$1" '.drafts[] | select(.id==$i) | .state'; }
draft() { # id text [add flags]
  local id=$1 text=$2; shift 2
  printf '%s\n' "$text" > "$T/$id.txt"
  ob add "$id" --app teams --chat "Test Person" --thread "$THREAD" --text-file "$T/$id.txt" --separate "$@" >"$T/add.out" \
    && ob verify "$id" >/dev/null
}
hand_stage() { # id tab mention...: OUTBOX's own `whosaid drafts stage-file FILE --tab T`, mentions picked by hand
  local id=$1 tab=$2; shift 2
  jq -n --arg id "$id" --arg b "$FLEET_STATE/outbox/bodies/$id.md" --arg h "$(sha_of "$id")" '$ARGS.positional as $m |
    {id:$id, app:"teams", destination:"Test Person", body_file:$b, bodyHash:$h, attachments:[], mentions:$m}' \
    --args "$@" > "$T/hand-$id.json"
  whosaid drafts stage-file "$T/hand-$id.json" --tab "$tab" --replace >/dev/null
}
jq '.send.enabled=true | .switches.teams=true' "$HERE/../docs/outbox.whosaid-ledger.example.json" > "$CFG"
TEXT="@$NAME can you check the build?"

# ---- (0) controls: the stub refuses what whosaid refuses
draft m0 "$TEXT"
t "(0) add with no --mention warns about @$NAME" grep -q "WARN m0: the text has @Alex but no --mention" "$T/add.out"
refused "(0) stage with no mention is refused by the stager" ob stage m0 --tab "$TAB_A"
t "(0) the refusal is the stager's unlisted mention" grep -q "unlisted @mention" "$T/refusal"
eq "(0) m0 stays verified" verified "$(jq -r '.m0.state' "$L")"
refused "(0) --mention with an @ is refused" ob add m0 --chat "Test Person" --mention "@$NAME"
refused "(0) the same --mention twice is refused" ob add m0 --chat "Test Person" --mention "$NAME" --mention "$NAME"

# ---- (1) --mention reaches the stage file, the card and the read-back
draft m1 "$TEXT" --mention "$NAME"
t "(1) no WARN once the mention covers @Alex" hasnot "$(cat "$T/add.out")" "WARN"
eq "(1) the ledger keeps the mention" "[\"$NAME\"]" "$(ledger m1 mentions)"
out=$(ob stage m1 --tab "$TAB_A"); rc=$?
eq "(1) stage --tab A exits 0" 0 "$rc"
eq "(1) the stage file carried the mention" "[\"$NAME\"]" "$(tail -1 "$FX/stagefiles" | jq -c .mentions)"
eq "(1) tab A holds the mention" "[\"$NAME\"]" "$(mentions_in_box "$TAB_A")"
eq "(1) the stage was read back in tab A" "m1 $TAB_A" "$(tail -1 "$FX/readbacks")"
eq "(1) m1 is staged" staged "$(jq -r '.m1.state' "$L")"
preview m1
eq "(1) the card's preview names the mention" "[\"$NAME\"]" "$(jq -c .mentions <<<"$card")"
t "(1) the printed card shows Mentions" grep -q "Mentions.*$NAME" <(as_decide preview m1 --card)
t "(1) approve m1" approve m1
eq "(1) the approval records the mention" "[\"$NAME\"]" \
  "$(jq -sc 'map(select(.id=="m1"))|last|.mentions' "$FLEET_STATE/outbox/approvals.jsonl")"
out=$(send m1 2>&1); rc=$?
eq "(1) send exits 0" 0 "$rc"
eq "(1) one press in tab A" 1 "$(presses m1 "$TAB_A")"
eq "(1) m1 is sent" sent "$(jq -r '.m1.state' "$L")"

# ---- (1b) a stage the read-back can't confirm is no stage; a mention-only change voids the card
rm -f "$FX/box/"*
draft m1b "$TEXT" --mention "$NAME"
touch "$FX/drop-mentions"
refused "(1b) a stage whose box lost the mention is refused" ob stage m1b --tab "$TAB_A"
t "(1b) the refusal names the read-back" grep -q "mentions differ" "$T/refusal"
eq "(1b) m1b stays verified" verified "$(jq -r '.m1b.state' "$L")"
rm -f "$FX/drop-mentions"
t "(1b) the same stage passes once the pick holds" ob stage m1b --replace --tab "$TAB_A"
eq "(1b) m1b is staged" staged "$(jq -r '.m1b.state' "$L")"
preview m1b; t "(1b) approve m1b" approve m1b
ob add m1b --chat "Test Person" --mention "$OTHER" >/dev/null
eq "(1b) another person, same text: stale" stale "$(jq -r '.m1b.state' "$L")"
eq "(1b) the card is no longer approved" "not verified" "$(status_of m1b)"
ob drop m1b >/dev/null
# with sending off the stage runs no read-back (nothing is pressed from that box)
jq '.send.enabled=false' "$CFG" > "$T/cfg" && cp "$CFG" "$T/cfg.on" && mv "$T/cfg" "$CFG"
rm -f "$FX/box/"*
draft m1c "$TEXT" --mention "$NAME"
n=$(wc -l < "$FX/readbacks" | tr -d ' ')
t "(1c) stage --tab with sending off" ob stage m1c --tab "$TAB_A"
eq "(1c) m1c is staged" staged "$(jq -r '.m1c.state' "$L")"
eq "(1c) no read-back ran" "$n" "$(wc -l < "$FX/readbacks" | tr -d ' ')"
mv "$T/cfg.on" "$CFG"
ob drop m1c >/dev/null

# ---- (2) the report's case: a hand stage with the mention picked, mark-staged, then send N
rm -f "$FX/box/"*
draft m2 "$TEXT" --mention "$NAME"
hand_stage m2 "$TAB_A" "$NAME"
eq "(2) the hand stage put the mention in tab A" "[\"$NAME\"]" "$(mentions_in_box "$TAB_A")"
out=$(ob mark-staged m2 --tab "$TAB_A" --sha "$(sha_of m2)"); rc=$?
eq "(2) mark-staged's read-back passes" 0 "$rc"
eq "(2) m2 is staged by hand" '"hand"' "$(ledger m2 stagedBy)"
preview m2; t "(2) approve m2" approve m2
out=$(send m2 2>&1); rc=$?
eq "(2) send N sends the hand-staged draft" 0 "$rc"
t "(2) no stage-before-sending refusal" hasnot "$out" "before sending it"
eq "(2) one press, in tab A" 1 "$(presses m2 "$TAB_A")"
eq "(2) none in tab B" 0 "$(presses m2 "$TAB_B")"
eq "(2) m2 is sent" sent "$(jq -r '.m2.state' "$L")"

# ---- (3) mismatches are refused: nothing pressed, the approval unspent
rm -f "$FX/box/"*
draft m30 "$TEXT" --mention "$NAME"
hand_stage m30 "$TAB_A" "$OTHER" 2>/dev/null || jq -n --arg o "$OTHER" '{text:"x", mentions:[$o]}' > "$FX/box/$TAB_A"
refused "(3) mark-staged with another person mentioned is refused" ob mark-staged m30 --tab "$TAB_A" --sha "$(sha_of m30)"
t "(3) the refusal says the mentions or text differ" grep -q "differ" "$T/refusal"
eq "(3) m30 stays verified" verified "$(jq -r '.m30.state' "$L")"
hand_stage m30 "$TAB_A" "$NAME"
t "(3) mark-staged once the box is right" ob mark-staged m30 --tab "$TAB_A" --sha "$(sha_of m30)"
preview m30; t "(3) approve m30" approve m30
before=$(approvals)
hand_stage m30 "$TAB_A" "$OTHER" 2>/dev/null || jq -n --arg o "$OTHER" '{text:"x", mentions:[$o]}' > "$FX/box/$TAB_A"
refused "(3) send with the wrong mention in the box is refused" send m30
eq "(3) nothing pressed" 0 "$(presses m30)"
eq "(3) the approval is unspent" "$before" "$(approvals)"
eq "(3) m30 still staged" staged "$(jq -r '.m30.state' "$L")"
eq "(3) the card still says approved" approved "$(status_of m30)"

# ---- (4) hand-sent: the press OUTBOX made by hand, for the approved card
rm -f "$FX/box/"* "$FX/chat"
draft early "@$NAME can you check the draft?" --mention "$NAME"
refused "(4) hand-sent with no card shown is refused" as_outbox "$FLEET" outbox hand-sent early
preview early
refused "(4) hand-sent before send N is refused" as_outbox "$FLEET" outbox hand-sent early
t "(4) the refusal says it isn't recorded as sent" grep -q "it isn't recorded as sent" "$T/refusal"
t "(4) the refusal names the hold and answer" grep -q "its text is held.*not sent $send_label in DECIDE" "$T/refusal"
eq "(4) early stays verified" verified "$(jq -r '.early.state' "$L")"
refused "(4) the reported press holds approval" approve early
t "(4) the refusal names the held text" grep -q "this text is held" "$T/refusal"
answer=$("$FLEET" decisions queue input -- "not sent $send_label")
hold=$(jq -er '.run | select(.[2:6] == ["hold-answer","early","not-sent","--hold"]) | .[6]' <<<"$answer")
t "(4) not sent ends the hold" as_decide hold-answer early not-sent --hold "$hold"
preview early
t "(4) a new card can now be approved" approve early
draft m4 "@$NAME can you check the release notes?" --mention "$NAME"
preview m4
eq "(4) m4 stays verified" verified "$(jq -r '.m4.state' "$L")"
t "(4) approve m4" approve m4
refused "(4) DECIDE can't run hand-sent" as_decide hand-sent m4
eq "(4) the card still says approved" approved "$(status_of m4)"
# OUTBOX pressed Send by hand; the post isn't in the chat yet
out=$(as_outbox "$FLEET" outbox hand-sent m4 2>&1); rc=$?
eq "(4) hand-sent exits 0" 0 "$rc"
eq "(4) m4 is delivery-unclear, not sent" delivery-unclear "$(jq -r '.m4.state' "$L")"
eq "(4) the card says unclear, never expired" unclear "$(status_of m4)"
eq "(4) the approval is spent, marked a hand send" "true true" \
  "$(jq -rs 'map(select(.id=="m4"))|last|"\(.used) \(.handSent)"' "$FLEET_STATE/outbox/approvals.jsonl")"
t "(4) DECIDE was told unclear" grep -q "m4.*unclear" "$FLEET_STATE/inbox/DECIDE.jsonl"
t "(4) the chat look passed the mention to arrived" grep -q "\"arrived\".*\"--mention\", \"$NAME\"" "$FX/calls"
refused "(4) a second hand-sent finds no live send N" as_outbox "$FLEET" outbox hand-sent m4
eq "(4) nothing pressed by the kit" 0 "$(presses m4)"
# the post shows up: the next chat look settles it sent
jq -cn --arg n "$NAME" '{mid:"1765400000731", text:"can you check the release notes?", mentions:[$n]}' > "$FX/chat"
ob sync >/dev/null
eq "(4) sync settles m4 as sent from the post" sent "$(jq -r '.m4.state' "$L")"
eq "(4) the post is its proof" '"1765400000731"' "$(ledger m4 messageId)"
# and at once, when the post is already there
draft m50 "@$NAME the deploy is green." --mention "$NAME"
preview m50; t "(5) approve m50" approve m50
jq -cn --arg n "$NAME" '{mid:"1765400000732", text:"the deploy is green.", mentions:[$n]}' > "$FX/chat"
out=$(as_outbox "$FLEET" outbox hand-sent m50 2>&1); rc=$?
eq "(5) hand-sent exits 0" 0 "$rc"
eq "(5) the chat look settles m50 sent at once" sent "$(jq -r '.m50.state' "$L")"
eq "(5) sent by the chat's proof, not OUTBOX's word" '"sync"' "$(ledger m50 sentBy)"
# a plain draft: the look right after the press may miss the post; that never reopens it (no second send invited)
rm -f "$FX/chat"
draft m7 "Plain text for a hand send."
preview m7; t "(7) approve m7" approve m7
out=$(as_outbox "$FLEET" outbox hand-sent m7 2>&1); rc=$?
eq "(7) hand-sent exits 0" 0 "$rc"
eq "(7) an empty chat leaves m7 delivery-unclear" delivery-unclear "$(jq -r '.m7.state' "$L")"
eq "(7) the approval stays spent" true "$(jq -rs 'map(select(.id=="m7"))|last|.used' "$FLEET_STATE/outbox/approvals.jsonl")"
t "(7) the look ran" grep -q '"arrived"' "$FX/calls"
t "(7) no --version file: the posted look carried no --mention" hasnot "$(grep '"posted"' "$FX/calls")" "--mention"

# ---- (8) #736: whosaid 1.70.0 takes --mention on posted, so the cache settles a mention post at once (open chat blind)
echo 1.70.0 > "$FX/version"; touch "$FX/arrived-blind"; : > "$FX/calls"
draft m8 "@$NAME the tag is pushed." --mention "$NAME"
preview m8; t "(8) approve m8" approve m8
jq -cn --arg n "$NAME" '{mid:"1765400000736", text:"the tag is pushed.", mentions:[$n]}' > "$FX/chat"
out=$(as_outbox "$FLEET" outbox hand-sent m8 2>&1); rc=$?
eq "(8) hand-sent exits 0" 0 "$rc"
t "(8) the posted look passed the mention" grep -q "\"posted\".*\"--mention\", \"$NAME\"" "$FX/calls"
eq "(8) posted alone settles m8 sent at once" sent "$(jq -r '.m8.state' "$L")"
eq "(8) the post is its proof" '"1765400000736"' "$(ledger m8 messageId)"
eq "(8) whosaid --version was read once" 1 "$(grep -c '"--version"' "$FX/calls" | tr -d ' ')"

# ---- (9) an older whosaid (1.69.0): posted keeps today's argv, arrived still settles it
echo 1.69.0 > "$FX/version"; rm -f "$FX/arrived-blind"; : > "$FX/calls"
draft m9 "@$NAME the notes are out." --mention "$NAME"
preview m9; t "(9) approve m9" approve m9
jq -cn --arg n "$NAME" '{mid:"1765400000737", text:"the notes are out.", mentions:[$n]}' > "$FX/chat"
out=$(as_outbox "$FLEET" outbox hand-sent m9 2>&1); rc=$?
eq "(9) hand-sent exits 0" 0 "$rc"
t "(9) posted ran" grep -q '"posted"' "$FX/calls"
t "(9) the posted look carried no --mention" hasnot "$(grep '"posted"' "$FX/calls")" "--mention"
t "(9) arrived got the mention" grep -q "\"arrived\".*\"--mention\", \"$NAME\"" "$FX/calls"
eq "(9) arrived settles m9 sent" sent "$(jq -r '.m9.state' "$L")"
rm -f "$FX/version" "$FX/chat"

# control: mark-sent stays closed to OUTBOX
draft m6 "Plain text, no mention."
preview m6; t "(6) approve m6" approve m6
refused "(6) OUTBOX still can't mark-sent" as_outbox "$FLEET" outbox mark-sent m6 --version "$version"
eq "(6) m6 still approved" approved "$(status_of m6)"
eq "(6) a draft with no mention has no mentions key on its card" null "$(jq -c .mentions <<<"$card")"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
