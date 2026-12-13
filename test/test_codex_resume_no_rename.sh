#!/usr/bin/env bash
# Issue #701: a codex desk resumed on a known session id types nothing into its input box when the session already
# has its name. Codex keeps the name per thread id in $CODEX_HOME/session_index.jsonl (and its state db), so a resume
# by id needs no /rename; the stub (test/stubs/codex-goal) writes the index on /rename as Codex does. Cases: a named
# resume with an empty box, a named resume while a person types a draft (kept as they typed it), a resume of a
# session with no name (still named, #567's checks), a fresh launch (named). The launch proof runs: only it types
# /rename. Private tmux server, temp state and CLI homes (desks_restart_clis_common.sh). DESKS_RESTART_TEST_FLEET:
# run against an older tree for a red run. Exit 1 on any FAIL.
. "$(dirname "$0")/desks_restart_clis_common.sh"
KITLIB=$(cd "$(dirname "$FLEET")/../lib" && pwd -P)
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q CODEX_HOME=%q\nexec python3 %q "$@"\n' \
  "$FLEET_STATE" "$CODEX_HOME" "$HERE/stubs/codex-goal" > "$T/bin/codex-rnr"
chmod +x "$T/bin/codex-rnr"
export FLEET_CODEX_BIN=$T/bin/codex-rnr FLEET_PROOF_TIMEOUT=20 FLEET_CODEX_UI_WAIT=10 FLEET_GOAL_REARM_LAND=4
export FLEET_WAKE_QUIET=0
IDX=$CODEX_HOME/session_index.jsonl
touch "$FLEET_STATE/stub-codex.footer-gap"  # Codex's blank row above the footer, so the restart's box check reads it as one
idle() { python3 "$KITLIB/fleet_mesh.py" restart-idle "$(pane INBOX)" INBOX; }
box_empty() { local i; for i in $(seq 1 40); do idle >/dev/null 2>&1 && return 0; sleep 0.25; done; return 1; }
box_line() { tm capture-pane -p -t "$(pane INBOX)" | sed -n 's/^› //p' | head -1; }
box_is() { local i; for i in $(seq 1 40); do [ "$(box_line)" = "$1" ] && return 0; sleep 0.25; done; return 1; }
keys_since() { tail -c +"$(( $1 + 1 ))" "$FLEET_STATE/INBOX.keys" 2>/dev/null; }
keys_len() { wc -c < "$FLEET_STATE/INBOX.keys" 2>/dev/null | tr -d ' ' || echo 0; }
no_rename_since() { ! printf '%s' "$(keys_since "$1")" | grep -q "/rename"; }
named() { jq -e --arg s "$(cat "$FLEET_STATE/INBOX.sid")" --arg n INBOX 'select(.id==$s and .thread_name==$n)' "$IDX" >/dev/null 2>&1; }
wait_file() { local i; for i in $(seq 1 40); do [ -s "$1" ] && return 0; sleep 0.25; done; return 1; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

install_roles codex "$KIT/roles"
out=$("$FLEET" desks up --dir "$W" --cli codex --only inbox 2>&1); rc=$?
t "setup: INBOX is up on codex with the launch proof" test "$rc:$(pane INBOX | cut -c1)" = "0:%" || printf '    %s\n' "$out" | tail -5
t "fresh launch: the kit named the session" grep -qx INBOX "$FLEET_STATE/INBOX.renamed"
t "fresh launch: Codex's index has the name for the session" named
t "fresh launch: the box holds no text the kit typed" box_empty

# 1. a named resume with an empty box: nothing typed
k0=$(keys_len); p0=$(pane INBOX)
out=$("$FLEET" desks restart INBOX --poll 0.2 --timeout 15 --wait 2>&1); rc=$?
t "named resume: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
t "named resume: INBOX came back on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane INBOX)" "$p0"
t "named resume: same session id" test "$(jq -r '.INBOX.session_id // ""' "$R")" = "$(cat "$FLEET_STATE/INBOX.sid")"
t "control: the keys log can see a /rename (fresh launch typed one)" bash -c 'head -c "$1" "$2" | grep -q /rename' _ "$k0" "$FLEET_STATE/INBOX.keys"
t "named resume: the kit typed no /rename" no_rename_since "$k0"
t "named resume: the kit typed nothing at all into the box" test -z "$(keys_since "$k0")"
t "named resume: the kit logged the skip" grep -q "already named INBOX; no /rename typed" "$FLEET_STATE/log/fleet.log"
t "named resume: the box is empty" box_empty

# 2. a named resume while a person types: the first Enter of the start would be dropped (#567), and the person's
# draft lands right after start. The kit types nothing, so the box holds exactly what they typed.
echo 1 > "$FLEET_STATE/stub-codex.startup-draft"
echo "my own note" > "$FLEET_STATE/stub-codex.person-draft"
echo 1.5 > "$FLEET_STATE/stub-codex.person-draft-delay"
k0=$(keys_len); rm -f "$FLEET_STATE/INBOX.person-typed"
out=$("$FLEET" desks restart INBOX --poll 0.2 --timeout 15 --wait 2>&1); rc=$?
t "draft: the person's text landed in the new box" wait_file "$FLEET_STATE/INBOX.person-typed"
t "draft: the box holds exactly the person's draft" box_is "my own note" || printf '    box: %s\n' "$(box_line)"
t "draft: the kit typed no /rename" no_rename_since "$k0"
t "draft: the kit sent no C-u" bash -c 'test "$(printf "%s" "$1" | tr -dc "\025" | wc -c | tr -d " ")" = 0' _ "$(keys_since "$k0")"
rm -f "$FLEET_STATE/stub-codex.person-draft" "$FLEET_STATE/stub-codex.startup-draft"
tm send-keys -t "$(pane INBOX)" C-u  # the person clears their own note
t "setup: the person cleared their draft" box_empty

# 3. a resume of a session with no name (an old session, or renamed elsewhere): the kit still names it
rm -f "${CODEX_HOME:?}/session_index.jsonl"
t "setup: the session has no name now" bash -c '! test -e "$1"' _ "$IDX"
k0=$(keys_len); r0=$(wc -l < "$FLEET_STATE/INBOX.renamed" | tr -d ' ')
out=$("$FLEET" desks restart INBOX --poll 0.2 --timeout 15 --wait 2>&1); rc=$?
t "unnamed resume: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
t "unnamed resume: the kit typed /rename INBOX" bash -c 'printf "%s" "$1" | grep -q "/rename INBOX"' _ "$(keys_since "$k0")"
t "unnamed resume: Codex took it" test "$(wc -l < "$FLEET_STATE/INBOX.renamed" | tr -d ' ')" -gt "$r0"
t "unnamed resume: the index has the name again" named
t "unnamed resume: the box holds no text the kit typed" box_empty
"$FLEET" stop INBOX >/dev/null 2>&1

# unit: _rename skips on a named thread, types otherwise; _check_named notes a name Codex did not record
t "unit: _rename and _check_named" env PYTHONPATH="$KITLIB" FLEET_STATE="$FLEET_STATE" CODEX_HOME="$T/unitcodex" python3 - <<'PY_UNIT'
import json, os, pathlib
from unittest.mock import patch
import fleet_codex_goal as goal
home = pathlib.Path(os.environ["CODEX_HOME"]); home.mkdir(parents=True, exist_ok=True)
(home / "session_index.jsonl").write_text(json.dumps({"id": "s1", "thread_name": "LANE", "updated_at": "x"}) + "\n")
ok = lambda: True
with patch.object(goal, "_submit") as sub, patch.object(goal, "_note") as note:
    assert goal._rename("%t", "LANE", 1, 1, ok, sid="s1") is False and not sub.called
    assert "no /rename typed" in note.call_args[0][0]
with patch.object(goal, "_submit") as sub:
    assert goal._rename("%t", "LANE", 1, 1, ok, sid="s2") is True and sub.call_args[0][1] == "/rename LANE"
    assert goal._rename("%t", "LANE", 1, 1, ok) is True and sub.call_count == 2
with patch.object(goal, "_note") as note:
    goal._check_named("%t", "LANE", "s1", 0.2)
    assert not note.called
    goal._check_named("%t", "LANE", "s9", 0.2)
    assert "does not have that name" in note.call_args[0][0]
# Codex's state db row wins over the index when it has a name or title; an empty row or no row falls back to the index
import sqlite3
db = sqlite3.connect(home / "state_5.sqlite")
db.execute("create table threads (id text primary key, name text, title text)")
db.execute("insert into threads values ('s1', null, 'OTHER')")
db.execute("insert into threads values ('s4', '', '')")
db.commit(); db.close()
with open(home / "session_index.jsonl", "a") as f:
    f.write(json.dumps({"id": "s4", "thread_name": "LANE", "updated_at": "x"}) + "\n")
assert not goal.already_named("LANE", "s1") and goal.already_named("OTHER", "s1")
assert goal.already_named("LANE", "s4")
assert not goal.already_named("LANE", "s9") and not goal.already_named("LANE", None)
PY_UNIT

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
