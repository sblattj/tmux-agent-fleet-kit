#!/usr/bin/env bash
# Issue #567: a codex desk restarted twice in a row. Codex 0.174 draws a working composer before a new or resumed
# session is ready and can drop an Enter typed there, keeping the text in the box (test/stubs/codex-goal, the
# stub-codex.startup-draft mode, cites the codex source). The kit types /rename NAME on every codex start, resumes
# included, and never checked that Enter took, so `/rename INBOX` stayed in the box and the next fleet desks restart
# waited on it as typed text. With the fix the kit clears only its own exact command and types it once more.
# The launch proof runs (no --no-proof): only the proof types the /rename. Private tmux server, temp state and CLI
# homes (desks_restart_clis_common.sh). DESKS_RESTART_TEST_FLEET: run against an older tree for a red run.
# Exit 1 on any FAIL.
. "$(dirname "$0")/desks_restart_clis_common.sh"
KITLIB=$(cd "$(dirname "$FLEET")/../lib" && pwd -P)
printf '#!/usr/bin/env bash\nexport FLEET_STATE=%q CODEX_HOME=%q\nexec python3 %q "$@"\n' \
  "$FLEET_STATE" "$CODEX_HOME" "$HERE/stubs/codex-goal" > "$T/bin/codex-composer"
chmod +x "$T/bin/codex-composer"
export FLEET_CODEX_BIN=$T/bin/codex-composer FLEET_PROOF_TIMEOUT=20 FLEET_CODEX_UI_WAIT=10 FLEET_GOAL_REARM_LAND=2
export FLEET_WAKE_QUIET=0
echo 1 > "$FLEET_STATE/stub-codex.startup-draft"  # the first Enter of every start is dropped, as Codex can
idle() { python3 "$KITLIB/fleet_mesh.py" restart-idle "$(pane INBOX)" INBOX; }
box_empty() { local i; for i in $(seq 1 40); do idle >/dev/null 2>&1 && return 0; sleep 0.25; done; return 1; }
box_has() { local i; for i in $(seq 1 40); do tm capture-pane -p -t "$(pane INBOX)" | grep -qF -- "$1" && return 0; sleep 0.25; done; return 1; }
keys_since() { tail -c +"$(( $1 + 1 ))" "$FLEET_STATE/INBOX.keys"; }
keys_len() { wc -c < "$FLEET_STATE/INBOX.keys" | tr -d ' '; }

ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

install_roles codex "$KIT/roles"
out=$("$FLEET" desks up --dir "$W" --cli codex --only inbox 2>&1); rc=$?
t "setup: INBOX is up on codex with the launch proof" test "$rc:$(pane INBOX | cut -c1)" = "0:%" || printf '    %s\n' "$out" | tail -5
t "control: the stub dropped the first /rename Enter, as Codex can" grep -qx "/rename INBOX" "$FLEET_STATE/INBOX.dropped-enter"
t "after desks up: the box holds no text the kit typed" box_empty || printf '    %s\n' "$(idle 2>&1)"

# issue #701: a resume of a session that already has its name types nothing (test_codex_resume_no_rename.sh). The
# restarts here drop the name first, as for an old session or one renamed elsewhere, so the resume still types
# /rename and #567's path runs.
unname() { rm -f "${CODEX_HOME:?}/session_index.jsonl"; }
for n in 1 2; do
  p0=$(pane INBOX); : > "$FLEET_STATE/INBOX.dropped-enter"; unname
  out=$("$FLEET" desks restart INBOX --poll 0.2 --timeout 15 --wait 2>&1); rc=$?
  t "restart $n: exits 0, not blocked by the box" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
  t "restart $n: never waited on the box" bash -c '! printf "%s" "$1" | grep -qE "still busy|typed text in the input|more input lines"' _ "$out"
  t "restart $n: INBOX came back on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane INBOX)" "$p0"
  t "restart $n: control: the resume's /rename Enter was dropped again" grep -qx "/rename INBOX" "$FLEET_STATE/INBOX.dropped-enter"
  t "restart $n: the resumed box holds no text the kit typed" box_empty || printf '    %s\n' "$(idle 2>&1)"
done
t "the retyped /rename went through" grep -qx INBOX "$FLEET_STATE/INBOX.renamed"
t "the kit logged clearing its own command" grep -q "Codex left our /rename unsent; cleared it" "$FLEET_STATE/log/fleet.log"

# text a person typed is never cleared: the restart waits on it and leaves it in the box
tm send-keys -t "$(pane INBOX)" -l -- "my own note"
t "setup: a person's text is in the box" box_has "my own note"
out=$("$FLEET" desks restart INBOX --poll 0.2 --timeout 3 --wait 2>&1); rc=$?
t "a person's text: the restart does not go on" test $rc -ne 0
t "a person's text: it waited on typed text" has "$out" "typed text in the input"
t "a person's text: still in the box" box_has "my own note"

# the box holds more than the kit's own command after its Enter (a key that landed there): the kit leaves it,
# sends no C-u, and says so in fleet.log. The person's text above is theirs to clear; the test clears it as them.
tm send-keys -t "$(pane INBOX)" C-u
t "setup: the person cleared their text" box_empty
echo " and more" > "$FLEET_STATE/stub-codex.startup-draft-extra"
k0=$(keys_len); unname
out=$("$FLEET" desks restart INBOX --poll 0.2 --timeout 15 --wait 2>&1); rc=$?
t "other text: the restart itself goes on" test $rc -eq 0 || printf '    %s\n' "$out" | tail -5
t "other text: still in the box" box_has "/rename INBOX and more"
cu_count() { printf '%s' "$1" | tr -dc '\025' | wc -c | tr -d ' '; }
t "control: the C-u count sees the kit's own clears before this restart" bash -c 'test "$1" -ge 3' _ "$(cu_count "$(head -c "$k0" "$FLEET_STATE/INBOX.keys")")"
t "other text: the kit sent no C-u after the restart" test "$(cu_count "$(keys_since "$k0")")" = 0
t "control: the kit's /rename did reach this pane" bash -c 'printf "%s" "$1" | grep -q "/rename INBOX"' _ "$(keys_since "$k0")"
t "other text: the kit noted it left the box as it is" grep -q "holds other text after our /rename; left as it is" "$FLEET_STATE/log/fleet.log"
"$FLEET" stop INBOX >/dev/null 2>&1

# _wait_taken never clears or claims a box a person is typing in, and other text is "other", not ours
t "unit: _wait_taken leaves a box a person is typing in and other text" env PYTHONPATH="$KITLIB" FLEET_STATE="$FLEET_STATE" python3 - <<'PY_UNIT'
from unittest.mock import patch
import fleet_codex_goal as goal
# _draft returns the box text squashed (lib/fleet_codex_goal.py _draft), so the mocks do too
ok = lambda: True
with patch.object(goal.mesh, "human_active", return_value=True), patch.object(goal, "_screen") as screen:
    assert goal._wait_taken("%t", "/rename X", ok, 1) == "human"
    assert not screen.called
with patch.object(goal.mesh, "human_active", return_value=False), \
     patch.object(goal, "_screen", return_value=("other", ["› /rename X more"], 0, 0)), \
     patch.object(goal, "_draft", return_value=(goal.mesh._squash("/rename X more"), False)), patch.object(goal, "_note") as note:
    assert goal._wait_taken("%t", "/rename X", ok, 1) == "other"
    assert "left as it is" in note.call_args[0][0]
with patch.object(goal.mesh, "human_active", return_value=False), \
     patch.object(goal, "_screen", return_value=("other", ["› /rename X"], 0, 0)), \
     patch.object(goal, "_draft", return_value=(goal.mesh._squash("/rename X"), False)):
    try:
        goal._wait_taken("%t", "/rename X", ok, 0.3)
        raise SystemExit("our own text left in the box did not raise")
    except RuntimeError as err:
        assert "unsent" in str(err)
PY_UNIT

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
