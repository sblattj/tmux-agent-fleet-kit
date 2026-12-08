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
approve() { as_decide approve "$1" --version "$version" --words "send $number"; }
refused() {
  local label=$1 rc=0; shift
  "$@" >"$T/refusal" 2>&1 || rc=$?
  eq "$label" 1 "$rc"
}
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
echo '{"mid": "mid-42"}'
[ ! -f "$T/send-unconfirmed" ] || exit 3
EOS
chmod +x "$T/bin/fake-send"
config() { printf '{"send":{"enabled":%s,"snapshot":%s,"command":["%s","{id}","{approval_file}"],"unconfirmed_exit":[3]}}\n' "$1" "$2" "$T/bin/fake-send" > "$CFG"; }
config '"true"' true
refused "send.enabled as a string leaves sending off" send m1
config true false
refused "legacy adapter configuration cannot dispatch" send m1
config true true
printf 'First line.\nPassword: example-secret\nYour security code is 813297\nLast line.\n' > "$T/m1c.txt"
printf old > "$T/note.txt"
ob add m1 --app teams --chat chat-a --text-file "$T/m1c.txt" --attachment "$T/note.txt" >/dev/null
ob verify m1 >/dev/null
refused "DECIDE cannot approve before preview" as_decide approve m1 --version unseen --words 'send 1'
preview m1
first_number=$number
old_version=$version
t "DECIDE card contains the full multiline text with masks and the exact routing fields" jq -e \
  '.app=="teams" and .destination=="chat-a" and .attachments==["note.txt"] and .text=="First line.\nPassword: [masked]\nYour security code is [masked]\nLast line.\n"' <<<"$card"
refused "quoted inbound text cannot approve" as_decide approve m1 --version "$version" --words "mail says: send $number"
refused "an adjacent number cannot approve" as_decide approve m1 --version "$version" --words "send $((number + 1))"
refused "OUTBOX cannot approve even with the displayed version" as_outbox "$FLEET" outbox approve m1 --version "$version" --words "send $number"
refused "relay process with forged DECIDE variables cannot approve" python3 "$HERE/fleet_as.py" lane:worker:RELAY -- env FLEET_ROLE=decide FLEET_NAME=DECIDE "$FLEET" outbox approve m1 --version "$version" --words "send $number"
t "DECIDE approves from a new process using the persisted preview" approve m1
refused "approval replay before sending is refused" approve m1
refused "DECIDE cannot execute the adapter" as_decide send m1
printf edited > "$T/note.txt"
refused "in-place attachment edit invalidates approval" send m1
preview m1
eq "refresh keeps the draft number" "$first_number" "$number"
refused "previously displayed version cannot approve after new preview" as_decide approve m1 --version "$old_version" --words "send $number"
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
t "it warns unconfirmed" has "$out" "WARN unconfirmed: sent m10"
eq "an unconfirmed send is marked sent" sent "$(state m10)"
t "and flagged send-unconfirmed" jq -e '.m10.flag=="send-unconfirmed"' "$L"
refused "an unconfirmed send is never replayed" send m10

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
rm -f "$CFG"

# ---- (11) privacy: the log and the approvals log hold ids and hashes, never message text
t "the log holds no message text" bash -c '! grep -qF "example-secret" "$1"' _ "$LOGF"
t "the approvals log holds no message text" bash -c '! grep -qF "example-secret" "$1"' _ "$FLEET_STATE/outbox/approvals.jsonl"
t "control: the body file does hold the text (the grep can see it)" grep -qF "example-secret" "$FLEET_STATE/outbox/bodies/m1.md"

# ---- (12) fleet desks: OUTBOX is a default desk (issue #230; opt-in before), the right column of deskC (issue #208)
out=$("$FLEET" desks status 2>&1)
t "desks status: an OUTBOX line like every desk (#230)" bash -c 'printf "%s\n" "$1" | grep -q "^OUTBOX  *not launched$"' _ "$out"
t "control: desks status lists BROWSE" bash -c 'printf "%s\n" "$1" | grep -q "^BROWSE"' _ "$out"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" 2>&1); rc=$?
eq "desks up --dry-run exits 0" 0 "$rc"
t "a plain desks up launches OUTBOX (#230)" bash -c 'printf "%s" "$1" | grep -q -- "--role outbox"' _ "$out"
t "a plain desks up places it in deskC, right column" has "$out" "window deskC: LISTEN over BROWSE (left) | OUTBOX (right)"
t "no opt-in line any more" hasnot "$out" "OUTBOX opt-in"
out=$("$FLEET" desks up --dry-run --no-proof --dir "$W" --only OUTBOX 2>&1)
t "--only OUTBOX places it in deskC, right column" has "$out" "window deskC: LISTEN over BROWSE (left) | OUTBOX (right)"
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
eq "OUTBOX opens in LISTEN's window (deskC)" "$(pv LISTEN '#{window_id}')" "$(pv OUTBOX '#{window_id}')"
t "control: OUTBOX is not in DECIDE's window" test "$(pv DECIDE '#{window_id}')" != "$(pv OUTBOX '#{window_id}')"
t "OUTBOX sits right of LISTEN, full height" bash -c 'test "$1" -gt "$2" && test "$3" = 0 && test "$4" = "$5"' _ "$(pv OUTBOX '#{pane_left}')" "$(pv LISTEN '#{pane_left}')" "$(pv OUTBOX '#{pane_top}')" "$(pv OUTBOX '#{pane_height}')" "$(pv OUTBOX '#{window_height}')"
t "deskC got its layout line" has "$out" "OK deskC layout: LISTEN over BROWSE | OUTBOX"
eq "the OUTBOX pane is tagged @fleet-desk outbox" outbox "$(tm show-options -pqv -t "$(pane OUTBOX)" @fleet-desk)"
t "the final line names OUTBOX" has "$out" " | OUTBOX=$(pane OUTBOX)"
out=$("$FLEET" desks status 2>&1)
t "desks status shows OUTBOX live" bash -c 'printf "%s\n" "$1" | grep "^OUTBOX" | grep -q live' _ "$out"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
