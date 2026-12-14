#!/usr/bin/env bash
# Tests for issue #784: Claude Code's resume-size dialog ("Resume from summary (instant, recommended)" / "Resume full
# session as-is" / "Don't ask again") left a resumed desk stalled, and `fleet desks restart` still said done with
# ROLE-CURRENT ok. It also came up when a message was typed into an old, idle session.
#   (A) proof on, the resumed stub shows the dialog: the launch proof picks Resume full session as-is; the restart is
#       done with ROLE-CURRENT ok, and the stub recorded Enter on the full row only.
#   (B) --no-proof: desks restart's own check picks it; done, full only.
#   (C) roles.toml resume_dialog = off: nothing is pressed, the restart FAILS naming the dialog, no ROLE-CURRENT ok, and
#       fleet tick warns for the pane.
#   (D) the typed-message path: a message to a live desk at an empty prompt brings the dialog up; the kit's typed
#       wake picks full. (D2) a line a person typed brings it up: tick warns, and with the watcher running for another
#       setting (account_dialog), its resume-dialog rider picks full; tick is quiet again.
#   (E) control: no dialog, done with ROLE-CURRENT ok and no key pressed.
# Private tmux server, temp FLEET_STATE, HOME and FLEET_CLAUDE_HOME, a stub claude that draws the dialog, moves its
# cursor on Up/Down and records the row Enter took. Every wait is a bounded poll.
# RESUME_DIALOG_TEST_FLEET: run against an older tree (its bin/fleet) for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${RESUME_DIALOG_TEST_FLEET:-$HERE/../bin/fleet}
TREE=$(cd "$(dirname "$FLEET")/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/rsdlg.XXXXXX")
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=rsdlg-$$
export FLEET_TMUX_SESSION=rsdlg
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_ROLES_FILE=$T/roles.toml
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_SIDE_POLL=0.2
export FLEET_STOP_WAIT=0
export FLEET_BG_SESSION=rsdlgbg
export FLEET_DESK_PASSTHROUGH=0
export FLEET_PROOF_TIMEOUT=20
export FLEET_WAKE_QUIET=0
export FLEET_ACCOUNT_DIALOG_POLL=1
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_DESKS_LOCK_HOLDER FLEET_DESKS_LOCK_WAIT
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm new-session -d -s keep "sleep 100000"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
ctl=$(FAILS=0; t "inner" false; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude (Python: the launcher's env proof reads `ps eww`). A resume registers like Claude, then shows the
# resume-size dialog when $T/dialog exists (option strings from the 2.1.347 bundle, made-up age and size), cursor on
# the summary row. $T/late (made while it runs) holds a text: the dialog once a submitted line has that text in it. Up/Down move the cursor; Enter
# appends the chosen row (summary, full, never) to $T/picked and shows an empty prompt.
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env python3
import json, os, sys, termios, time, tty
a = sys.argv[1:]
T = "$T"
if "--resume" in a:
    with open(os.path.join("$FLEET_CLAUDE_HOME", "sessions", "%d.json" % os.getpid()), "w") as fh:
        json.dump({"pid": os.getpid(), "sessionId": a[a.index("--resume") + 1]}, fh)
OPTS = [("summary", "Resume from summary (instant, recommended)"), ("full", "Resume full session as-is"),
        ("never", "Don’t ask again")]
fd = 0
try:
    tty.setraw(fd)
except termios.error:
    pass
def out(s):
    sys.stdout.write(s.replace("\n", "\r\n"))
    sys.stdout.flush()
def prompt():
    out("\033[2J\033[H> ")
def dialog(cur):
    rows = ["", " This session is 2d 4h old and 180.4k tokens.",
            " Resuming the full session uses a lot of your usage limits. Resuming from a summary uses less.", ""]
    rows += [(" ❯ " if i == cur else "   ") + "%d. %s" % (i + 1, t) for i, (_, t) in enumerate(OPTS)]
    rows += ["", " enter to confirm · esc to cancel"]
    out("\033[2J\033[H" + "\n".join(rows))
cur, up = 0, os.path.exists(T + "/dialog") and "--resume" in a
dialog(cur) if up else prompt()
buf = line = b""
while True:
    c = os.read(fd, 64)
    if not c:
        time.sleep(300)
        break
    buf += c
    while buf:
        if up:
            if buf.startswith(b"\x1b[A"):
                cur, buf = max(cur - 1, 0), buf[3:]
                dialog(cur)
            elif buf.startswith(b"\x1b[B"):
                cur, buf = min(cur + 1, 2), buf[3:]
                dialog(cur)
            elif buf[:1] == b"\r":
                with open(T + "/picked", "a") as fh:
                    fh.write(OPTS[cur][0] + "\n")
                up, buf = False, buf[1:]
                prompt()
            elif buf[:1] == b"\x1b" and len(buf) < 3:
                break
            else:
                with open(T + "/stray", "a") as fh:
                    fh.write(repr(buf[:1]) + "\n")
                buf = buf[1:]
        else:
            i = buf.find(b"\r")
            if i < 0:
                out(buf.decode("utf-8", "replace"))
                line += buf
                buf = b""
                break
            line, buf = line + buf[:i], buf[i + 1:]
            try:  # read at each submit: the marker is made while the stub runs
                want = open(T + "/late", "rb").read().strip()
            except OSError:
                want = b""
            got, line = line, b""
            if want and want in got:
                os.remove(T + "/late")
                up, cur = True, 0
                dialog(cur)
            else:
                prompt()
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
LOG=$FLEET_STATE/log/desk-restart-OUTBOX.log
IN=$FLEET_STATE/inbox/ROUTE.jsonl
screen() { tm capture-pane -p -t "$(pane OUTBOX)"; }
on_dialog() { screen | grep -q "Resume full session as-is"; }
out=$("$FLEET" desks up --no-proof --dir "$W" --only outbox 2>&1); rc=$?
t "setup: OUTBOX is up" test $rc -eq 0 || printf '    %s\n' "$out"
printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid OUTBOX).jsonl"
fresh() { # back to a live OUTBOX at an empty prompt, clean log, inbox and key record
  rm -f "$T/dialog" "$T/late" "$T/picked" "$T/stray" "$FLEET_ROLES_FILE"
  "$FLEET" stop OUTBOX >/dev/null 2>&1
  "$FLEET" desks up --no-proof --dir "$W" --only outbox --resume >/dev/null 2>&1
  rm -f "$LOG" "$IN"
  until_ok 40 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^> "' _ "$FLEET_TMUX_SOCKET" "$(pane OUTBOX)"
}
watcher_poll() { # N: the account-dialog watcher again, now looking each N seconds (its first look is at once)
  tm set-environment -g FLEET_ACCOUNT_DIALOG_POLL "$1"
  tm kill-window -t "=${FLEET_TMUX_SESSION}-bg:account-dialog" >/dev/null 2>&1
  until_ok 40 bash -c '! FLEET_STATE=$1 python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import fleet_account_dialog as a; sys.exit(not a.running())" "$2"' _ "$FLEET_STATE" "$TREE/lib"
  "$FLEET" account-dialog ensure
}
picked_full_only() { [ "$(cat "$T/picked" 2>/dev/null)" = full ] && [ ! -s "$T/stray" ]; }
done_ok() { # label
  t "$1: the restart exits 0" test "$rc" -eq 0 || printf '    %s\n' "$(tail -8 "$LOG")"
  t "$1: ROUTE hears done with ROLE-CURRENT ok" grep -q "desk restart of OUTBOX done.*ROLE-CURRENT ok" "$IN" || sed 's/^/    inbox: /' "$IN" 2>/dev/null
  t "$1: no FAILED" bash -c '! grep -q FAILED "$1"' _ "$IN"
  t "$1: the pane is off the dialog" bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "Resume full session as-is"' _ "$FLEET_TMUX_SOCKET" "$(pane OUTBOX)"
}

echo "== (A) proof on: the launch proof picks Resume full session as-is"
fresh; : > "$T/dialog"
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
done_ok A
t "A: Enter went to the full row only (keys: $(cat "$T/picked" 2>/dev/null | tr '\n' ' '))" picked_full_only
t "A: the launcher logged its answer" grep -q "OUTBOX resume-size dialog: .*picked" "$FLEET_STATE/log/fleet.log" || grep -i "resume" "$FLEET_STATE/log/fleet.log" | sed "s/^/    log: /"

echo "== (B) --no-proof: desks restart's own check picks it"
fresh; : > "$T/dialog"
out=$("$FLEET" desks restart OUTBOX --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
done_ok B
t "B: Enter went to the full row only (keys: $(cat "$T/picked" 2>/dev/null | tr '\n' ' '))" picked_full_only

echo "== (C) resume_dialog = off: nothing pressed, the restart FAILS, tick warns"
fresh; : > "$T/dialog"; printf 'resume_dialog = "off"\n' > "$FLEET_ROLES_FILE"
out=$("$FLEET" desks restart OUTBOX --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "C: the restart exits 1" test "$rc" -eq 1 || printf '    %s\n' "$(tail -8 "$LOG")"
t "C: ROUTE hears FAILED naming the resume-size dialog" bash -c 'grep "desk restart of OUTBOX FAILED" "$1" | grep -q "resume-size dialog"' _ "$IN" || sed 's/^/    inbox: /' "$IN" 2>/dev/null
t "C: ROUTE never hears done" bash -c '! grep -q "desk restart of OUTBOX done" "$1"' _ "$IN"
t "C: the log has no ROLE-CURRENT ok" bash -c '! grep -q "ROLE-CURRENT ok" "$1"' _ "$LOG"
t "C: no key was pressed" test ! -e "$T/picked"
t "C: the pane is still on the dialog" on_dialog
tick=$("$FLEET" tick 2>&1)
t "C: tick warns for OUTBOX on the dialog" bash -c 'printf "%s" "$1" | grep -q "^WARN OUTBOX: pane .* sits on Claude.s resume-size dialog.*resume_dialog is off"' _ "$tick" || printf '%s\n' "$tick" | grep -i "resume\|WARN" | sed 's/^/    /'

echo "== (D) a message to a live desk brings the dialog up: the kit's typed wake picks full"
fresh; printf 'message from' > "$T/late"
out=$("$FLEET" send OUTBOX "resume dialog check" 2>&1)
t "D: the message went out" bash -c 'grep -q "resume dialog check" "$1"' _ "$FLEET_STATE/inbox/OUTBOX.jsonl" || printf '    %s\n' "$out"
t "D: the typed wake brought the dialog up" until_ok 40 test ! -e "$T/late"
t "D: the wake's follow-up picked it" until_ok 40 grep -q "resume-dialog .*: after a typed wake: picked" "$FLEET_STATE/log/fleet.log" || { screen | sed 's/^/    pane: /'; grep -i "resume\|wake" "$FLEET_STATE/log/fleet.log" | tail -5 | sed 's/^/    log: /'; }
t "D: Enter went to the full row only" until_ok 20 picked_full_only
t "D: the pane is off the dialog" until_ok 20 bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "Resume full session as-is"' _ "$FLEET_TMUX_SOCKET" "$(pane OUTBOX)"

echo "== (D2) a line a person typed brings it up: tick warns, the watcher's rider picks full"
fresh; printf 'typed-by-hand' > "$T/late"
tick=$("$FLEET" tick 2>&1)
t "D2: control: no watcher with every watcher setting off" bash -c '! tmux -L "$1" has-session -t "=${2}-bg" 2>/dev/null || ! tmux -L "$1" list-windows -t "=${2}-bg" -F "#W" | grep -qx account-dialog' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"
tm send-keys -t "$(pane OUTBOX)" -l "typed-by-hand"; tm send-keys -t "$(pane OUTBOX)" Enter
t "D2: the dialog came up after the typed line" until_ok 40 on_dialog || screen | sed 's/^/    pane: /'
tick=$("$FLEET" tick 2>&1)
t "D2: tick warns while it sits there" bash -c 'printf "%s" "$1" | grep -q "^WARN OUTBOX: pane .* sits on Claude.s resume-size dialog"' _ "$tick"
t "D2: nothing picked it yet" test ! -e "$T/picked"
printf 'account_dialog = "continue"\n' > "$FLEET_ROLES_FILE"
w=$(watcher_poll 1 2>&1)
t "D2: the watcher runs ($w)" bash -c 'printf "%s" "$1" | grep -q "account-dialog: \(started\|already running\)"' _ "$w"
t "D2: the watcher's rider picked it" until_ok 80 grep -q "resume-dialog OUTBOX: picked" "$FLEET_STATE/log/fleet.log"
t "D2: Enter went to the full row only" until_ok 20 picked_full_only
t "D2: the pane is off the dialog" until_ok 20 bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "Resume full session as-is"' _ "$FLEET_TMUX_SOCKET" "$(pane OUTBOX)"
tick=$("$FLEET" tick 2>&1)
t "D2: tick is quiet about it now" bash -c '! printf "%s" "$1" | grep -q "resume-size dialog"' _ "$tick"
tm kill-window -t "=${FLEET_TMUX_SESSION}-bg:account-dialog" >/dev/null 2>&1

echo "== (E) control: no dialog"
fresh
out=$("$FLEET" desks restart OUTBOX --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
done_ok E
t "E: no key was pressed" test ! -e "$T/picked"

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
