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
#   (E) the relay agent, a side run of the restarted desk, runs again after the restart, and ROUTE hears so.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude, a relay.json whose endpoint is a
# loopback port nobody listens on. Every wait is a bounded poll.
# DESKS_RESTART_TEST_FLEET: run against an older tree (its bin/fleet) for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${DESKS_RESTART_TEST_FLEET:-$HERE/../bin/fleet}
TREE=$(cd "$(dirname "$FLEET")/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/drad.XXXXXX")
export FLEET_TMUX_SOCKET=drad-$$
export FLEET_TMUX_SESSION=drad
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_SIDE_POLL=0.2
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends the stub CLI as a leftover pid after the grace: skip it (#290)
export FLEET_BG_SESSION=dradbg
export FLEET_DESK_PASSTHROUGH=0
export FLEET_PROOF_TIMEOUT=20
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_DESKS_LOCK_HOLDER FLEET_DESKS_LOCK_WAIT
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  "$FLEET" relay stop >/dev/null 2>&1
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
# keep the private server up while OUTBOX is its only pane
tm new-session -d -s keep "sleep 100000"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude (Python: the launcher's env proof reads `ps eww`, which macOS hides for /bin/bash). A fresh start shows
# an empty prompt. A resume registers like Claude (<claude home>/sessions/<pid>.json, written live while the dialog
# shows too), then shows the account dialog when $T/dialog exists (strings from the 2.1.337 bundle, made-up address),
# else an empty prompt.
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env python3
import json, os, sys, time
a = sys.argv[1:]
if "--resume" in a and not os.path.exists("$T/noreg"):
    with open(os.path.join("$FLEET_CLAUDE_HOME", "sessions", "%d.json" % os.getpid()), "w") as fh:
        json.dump({"pid": os.getpid(), "sessionId": a[a.index("--resume") + 1]}, fh)
    if os.path.exists("$T/dialog"):
        print(" " + "▔" * 60 + "\n This session belongs to another account\n\n Started as    another account\n"
              " Logged in as  new@example.com\n\n ❯ Exit Claude Code\n   Change login\n"
              "   Copy to new@example.com and continue\n\n Enter to confirm · Esc to exit")
        sys.stdout.flush()
        time.sleep(300)
        sys.exit(0)
sys.stdout.write("> ")
sys.stdout.flush()
# like a REPL, take each submitted line (an outcome message's typed wake) and show an empty prompt again, so the next
# restart's idle check (#179) sees one
for _ in sys.stdin:
    sys.stdout.write("\033[2J\033[H> ")
    sys.stdout.flush()
time.sleep(300)
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
LOG=$FLEET_STATE/log/desk-restart-OUTBOX.log
IN=$FLEET_STATE/inbox/ROUTE.jsonl
out=$("$FLEET" desks up --no-proof --dir "$W" --only outbox 2>&1); rc=$?
t "setup: OUTBOX is up" test $rc -eq 0 || printf '    %s\n' "$out"
printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid OUTBOX).jsonl"
fresh() { # back to a live OUTBOX at an empty prompt, clean log and inbox
  rm -f "$T/dialog"
  "$FLEET" stop OUTBOX >/dev/null 2>&1
  "$FLEET" desks up --no-proof --dir "$W" --only outbox --resume >/dev/null 2>&1
  rm -f "$LOG" "$IN"
  until_ok 40 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^> "' _ "$FLEET_TMUX_SOCKET" "$(pane OUTBOX)"
}
verdict_failed() { # label: the restart's verdict is FAILED at the account dialog
  t "$1: the restart exits 1" test "$rc" -eq 1 || printf '    %s\n' "$(tail -6 "$LOG")"
  t "$1: ROUTE hears FAILED" grep -q "desk restart of OUTBOX FAILED" "$IN" || sed 's/^/    inbox: /' "$IN"
  t "$1: the outcome names the account dialog and AUTH" bash -c 'grep "desk restart of OUTBOX FAILED" "$1" | grep "belongs to another account" | grep -q "fleet auth ask"' _ "$IN"
  t "$1: ROUTE never hears done" bash -c '! grep -q "desk restart of OUTBOX done" "$1"' _ "$IN"
  t "$1: the log has no ROLE-CURRENT ok" bash -c '! grep -q "ROLE-CURRENT ok" "$1"' _ "$LOG"
  t "$1: the log has no OK restarted" bash -c '! grep -q "OK restarted OUTBOX" "$1"' _ "$LOG"
  t "$1: the new pane is left at the dialog for AUTH (still live)" bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "belongs to another account"' _ "$FLEET_TMUX_SOCKET" "$(pane OUTBOX)"
}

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

echo "== (D) control (#228): desks up exits 1 after OUTBOX printed its own OK line"
fresh
C=$T/tree
mkdir -p "$C"
(cd "$TREE" && tar cf - --exclude ./.git --exclude ./ui --exclude ./test .) | (cd "$C" && tar xf -)
mv "$C/bin/fleet-desks" "$C/bin/fleet-desks.real"
cat > "$C/bin/fleet-desks" <<'EOS'
#!/usr/bin/env bash
bash "$(dirname "$0")/fleet-desks.real" "$@"; rc=$?
if [ "${1:-}" = up ]; then echo "can't find pane: %9999"; exit 1; fi
exit $rc
EOS
chmod +x "$C/bin/fleet-desks"
out=$("$C/bin/fleet" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "D: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -6 "$LOG")"
t "D: ROUTE hears done with the desks up WARN" bash -c 'grep "desk restart of OUTBOX done" "$1" | grep -q "WARN desks up exit 1"' _ "$IN"

echo "== (F) proof on, the resume never registers (no dialog, no OK line)"
fresh; : > "$T/noreg"
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
rm -f "$T/noreg"
t "F: the restart exits 1" test "$rc" -eq 1 || printf '    %s\n' "$(tail -6 "$LOG")"
t "F: ROUTE hears FAILED, a live pane whose launch proof failed" grep -q "desk restart of OUTBOX FAILED.*live but its launch proof failed" "$IN" || sed 's/^/    inbox: /' "$IN"
t "F: ROUTE never hears done" bash -c '! grep -q "desk restart of OUTBOX done" "$1"' _ "$IN"
t "F: the log has no ROLE-CURRENT ok and no OK restarted" bash -c '! grep -qE "ROLE-CURRENT ok|OK restarted OUTBOX" "$1"' _ "$LOG"

echo "== (E) the relay agent, a side run of OUTBOX, runs again after the restart"
fresh
mkdir -p "$T/sec"; chmod 700 "$T/sec"
( umask 077; head -c 32 /dev/urandom | base64 > "$T/sec/key"; printf 'tok-made-up-%s\n' "$$" > "$T/sec/token" )
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
jq -n --arg k "$T/sec/key" --arg tk "$T/sec/token" --arg e "http://127.0.0.1:$port" \
  '{self:{name:"alpha",key_file:$k},relay:{kind:"http",endpoint:$e,token_file:$tk},peers:{}}' > "$FLEET_STATE/relay.json"
out=$("$FLEET" relay start --wait 1 --bound 10m --parent OUTBOX 2>&1); rc=$?
t "E: setup: the relay agent starts as a side run of OUTBOX" test $rc -eq 0 || printf '    %s\n' "$out"
relay_id() { jq -r '.id // ""' "$FLEET_STATE/relay/agent/side.json" 2>/dev/null; }
t "E: setup: fleet relay ls says alive" until_ok 80 bash -c '"$1" relay ls | grep -q alive' _ "$FLEET"
s0=$(relay_id)
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "E: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -6 "$LOG")"
t "E: the restart stopped the old relay side run" grep -q "stopped 1 side run of OUTBOX ($s0)" "$LOG"
t "E: the relay agent is alive again after the restart" until_ok 80 bash -c '"$1" relay ls | grep -q alive' _ "$FLEET" \
  || "$FLEET" relay ls | sed 's/^/    /'
t "E: on a new side run" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(relay_id)" "$s0"
t "E: ROUTE hears the relay agent was started again" bash -c 'grep "desk restart of OUTBOX done" "$1" | grep -q "relay agent"' _ "$IN"
"$FLEET" relay stop >/dev/null 2>&1

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
