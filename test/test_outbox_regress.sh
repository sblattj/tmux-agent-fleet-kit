#!/usr/bin/env bash
# Issue #151, part 3 of 4: the crash and review-regression scripts, sync (whosaid format) and the adapter stage command.
# Exit 1 on any FAIL.
. "$(dirname "$0")/outbox_common.sh"

python3 "$HERE/outbox_crash.py" "$FLEET" "$HERE/fleet_as.py" || FAILS=$((FAILS+1))
python3 "$HERE/outbox_review_regressions.py" "$FLEET" || FAILS=$((FAILS+1))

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

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; exit 0; else echo "$FAILS FAILED"; exit 1; fi
