#!/usr/bin/env bash
# Shared setup for the test_desks_restart_account_dialog*.sh parts (sourced, not run; not discovered by run_all.py).
# Env, private tmux server, cleanup trap, check helpers, the stub claude and a live OUTBOX desk.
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
# issue #926: never the runner's own roles.toml (a lane's FLEET_CONFIG_DIR is the box's config, where account_dialog
# may be on): an empty file here is the kit default, account_dialog off
export FLEET_CONFIG_DIR=$T/config FLEET_ROLES_FILE=$T/roles.toml
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_DESKS_LOCK_HOLDER FLEET_DESKS_LOCK_WAIT FLEET_ROLES_DIR
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin"
: > "$FLEET_ROLES_FILE"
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

