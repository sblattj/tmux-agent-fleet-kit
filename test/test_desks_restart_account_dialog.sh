#!/usr/bin/env bash
# Tests for issue #361: `fleet desks restart` said `done` and `ROLE-CURRENT ok` while the resumed desk sat at Claude's
# 'This session belongs to another account' dialog (#353). desks up exited 1 with the launcher's dialog FAIL, but the
# #228 verdict took "new live pane, same session" in the roster as "back", and the launcher writes those before its
# resume proof. A ROUTE restart also ended the relay agent (a side run of ROUTE) and nothing started it again.
#   (A) proof on, the resumed stub shows the account dialog: the restart exits 1, ROUTE hears FAILED naming the dialog
#       and AUTH, and the log has no ROLE-CURRENT ok and no OK restarted.
#   (B) --no-proof (desks up exits 0 at the dialog): the same verdict, read from the new pane itself.
#   (C) control, proof on, no dialog: the restart is done with ROLE-CURRENT ok.
#   (D) control, #228: desks up exits 1 after the desk printed its own OK line: still done, with a WARN.
#   (F) proof on, the resume never registers (no dialog): FAILED as a live pane whose launch proof failed, not done.
#   (G) issue #926: account_dialog on in the test's own roles.toml: NOT DONE, the account-dialog watcher takes it.
#   (E) the relay agent, a side run of the restarted desk, runs again after the restart, and ROUTE hears so.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude, a relay.json whose endpoint is a
# loopback port nobody listens on. Every wait is a bounded poll.
# DESKS_RESTART_TEST_FLEET: run against an older tree (its bin/fleet) for a red run. Exit 1 on any FAIL.
# Part 1: scenarios A, B, C and G (the account dialog with proof on and --no-proof, and the no-dialog control).
. "$(dirname "$0")/desks_restart_account_dialog_common.sh"
echo "== (A) proof on, the resume sits at the account dialog"
fresh; : > "$T/dialog"
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "A: desks up itself exited 1 with the launcher's dialog FAIL" grep -q "^FAIL .*belongs to another account" "$FLEET_STATE/log/desk-restart-OUTBOX.up.out"
verdict_failed A

echo "== (B) --no-proof: desks up exits 0 at the dialog"
fresh; : > "$T/dialog"
out=$("$FLEET" desks restart OUTBOX --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
verdict_failed B

echo "== (C) control: proof on, no dialog"
fresh
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "C: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -6 "$LOG")"
t "C: ROUTE hears done with ROLE-CURRENT ok" grep -q "desk restart of OUTBOX done.*ROLE-CURRENT ok" "$IN"
t "C: no FAILED" bash -c '! grep -q FAILED "$1"' _ "$IN"

echo "== (G) issue #926: account_dialog on, the watcher takes the dialog: NOT DONE, not FAILED"
fresh; : > "$T/dialog"
printf 'account_dialog = "copy"\n' > "$FLEET_ROLES_FILE"
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
: > "$FLEET_ROLES_FILE"
t "G: the restart exits 1" test "$rc" -eq 1 || printf '    %s\n' "$(tail -6 "$LOG")"
t "G: ROUTE hears NOT DONE naming the account-dialog watcher" bash -c 'grep "desk restart of OUTBOX NOT DONE" "$1" | grep -q "account-dialog watcher takes it"' _ "$IN" || sed 's/^/    inbox: /' "$IN"
t "G: no FAILED and no done" bash -c '! grep -q -e "OUTBOX FAILED" -e "desk restart of OUTBOX done" "$1"' _ "$IN"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
