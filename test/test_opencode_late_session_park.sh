#!/usr/bin/env bash
# issue #479, park half: (3) park records the session and reopen resumes it, (4) no session of its own,
# (5) two sessions with the lane's prompt. Exit 1 on any FAIL.
. "$(dirname "$0")/opencode_late_session_common.sh"

# ---- (3) park records it too, and reopen resumes exactly that one
stub '{"OC_STUB_DELAY": "8", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1"}'
launch PARKL "park me late"
eq "PARKL starts with no id" "1/" "$rc/$(row PARKL session_id)"
made PARKL; want=ses_MINE$(row PARKL port)
out=$("$FLEET" park PARKL --no-compact 2>&1); rc=$?
t "park exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
eq "park records the lane's own session first" "$want" "$(row PARKL session_id)"
t "its resume command names that session" has "$(row PARKL resume)" "-s $want"
printf '%s' "$want" > "$T/known"
# what an earlier park could not end: its pids can be any process once the lane starts again
left() { jq --arg n "$1" '.[$n] = ((.[$n] // {name:$n, cli:"opencode", status:"parked"}) + {parkLeft:"999999\tx\tsleep 250"})' "$R" > "$R.t" && mv "$R.t" "$R"; }
left PARKL
out=$("$FLEET" reopen PARKL 2>&1); rc=$?
t "reopen exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "reopen resumed that session" grep -qx "$want" "$FLEET_STATE/oc-argv/$(row PARKL port)"
eq "and the row still holds it" "$want" "$(row PARKL session_id)"
eq "a reopen forgets what an earlier park could not end" "" "$(row PARKL parkLeft)"

# ---- (4) no session of its own: park and reopen say so and guess nothing
stub '{"OC_STUB_NOMINE": "1", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1"}'
launch NONE "never starts"
out=$("$FLEET" park NONE --no-compact 2>&1); rc=$?
t "a lane with no session still parks" test $rc -eq 0 || printf '    %s\n' "$out"
t "park says it has no session id" has "$out" "NONE has no session id" || printf '    %s\n' "$out"
eq "park records no id" "" "$(row NONE session_id)"
out=$("$FLEET" reopen NONE 2>&1); rc=$?
t "reopen refuses and names --fresh" bash -c '[ "$1" -ne 0 ] && printf "%s" "$2" | grep -q "no session id; use: fleet reopen NONE --fresh"' _ "$rc" "$out"
eq "reopen records no id" "" "$(row NONE session_id)"

# ---- (5) two sessions with the lane's prompt, or one a parked lane holds: not this lane's to take
stub '{"OC_STUB_DELAY": "6", "OC_STUB_STATUS": "0", "OC_STUB_EARLY": "1", "OC_STUB_SAME": "EARLY"}'
printf 'two of them\n' > "$T/TWO.txt"
left TWO
"$FLEET" launch --cli opencode --no-proof --dir "$W" TWO prompt "$T/TWO.txt" >/dev/null 2>&1
made TWO; p=$(row TWO port)
eq "and so does a launch" "live/" "$(row TWO status)/$(row TWO parkLeft)"
"$FLEET" tick >/dev/null 2>&1
eq "two sessions with its prompt: no guess" "" "$(row TWO session_id)"
jq --arg s "ses_EARLY$p" '.GONE = {name:"GONE", cli:"opencode", status:"parked", pane:"%999999", session_id:$s, dir:"x"}' "$R" > "$R.t" && mv "$R.t" "$R"
"$FLEET" tick >/dev/null 2>&1
eq "one of them is a parked lane's: the other is this lane's (also a --no-proof launch)" "ses_MINE$p" "$(row TWO session_id)"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
