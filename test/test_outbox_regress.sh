#!/usr/bin/env bash
# Issue #151, part 3 of 6: the crash script, sync (whosaid format), the adapter stage command and restage (Q793).
# Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

python3 "$HERE/outbox_crash.py" "$FLEET" "$HERE/fleet_as.py" || FAILS=$((FAILS+1))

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
# issue #767: the ledger says verified (a refused send reopened it) but whosaid still has it staged: --replace reaches
# whosaid once its plain stage skips with "already staged with this content"
printf 'whosaid keeps it staged\n' > "$T/m10.txt"; ob add m10 --chat rue --text-file "$T/m10.txt" >/dev/null; ob verify m10 >/dev/null
printf '{"adapter": {"format": "whosaid", "stage": ["%s", "{id}"]}}\n' "$T/bin/fake-whosaid-stage" > "$CFG"
: > "$T/restage.log"
out=$(ob stage m10); rc=$?
eq "#767: a plain stage whosaid skips still exits 1" 1 "$rc"
eq "and runs only the plain stage" "m10" "$(cat "$T/restage.log")"
: > "$T/restage.log"
out=$(ob stage m10 --replace); rc=$?
eq "#767: --replace on a draft whosaid still has staged exits 0" 0 "$rc"
eq "and runs the plain stage, then the same with --replace" "m10
m10 --replace" "$(cat "$T/restage.log")"
eq "and m10 is staged" staged "$(state m10)"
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

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
