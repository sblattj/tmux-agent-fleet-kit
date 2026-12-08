#!/usr/bin/env bash
# own-tmux: tmux here is a stub script on PATH, no real server
# Issue #190 follow-up: every pane the kit opens outside fleet launch rides out a pty pool that runs dry for a moment.
# tmux then fails new-window / split-window / new-session with "fork failed: Device not configured" or "create pty
# failed". A fake tmux on PATH (no real tmux server, no load, serial) fails the next K pane-creating calls with that
# text, then answers like tmux. Covers fleet listen (lib/fleet_listen.py), fleet desks restart (bin/fleet-desks-restart)
# and the shared shell helper (lib/fleet_tmux_pane.sh); fleet watch live-nudge is in test_live_nudge.py and fleet
# launch in test_restore.sh (9). Each burst must be ridden out; the must-fail control keeps the pool dry past
# FLEET_PANE_RETRY and must end within its bound, naming tmux's error.
# PANE_RETRY_TEST_ROOT: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${PANE_RETRY_TEST_ROOT:-$HERE/..}
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/paneretry.XXXXXX")
trap 'rm -rf "${T:?}"' EXIT
export FLEET_TMUX_SOCKET=prtest-$$ FLEET_TMUX_SESSION=prs FLEET_BG_SESSION=prbg FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude XDG_CONFIG_HOME=$T/xdg FLEET_CONFIG_DIR=$T/config
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_PANE_RETRY
mkdir -p "$FLEET_STATE" "$T/bin" "$T/claude/projects"

FAILS=0
t() { local d=$1; shift; if "$@"; then echo "PASS $d"; else echo "FAIL $d"; FAILS=$((FAILS + 1)); return 1; fi; }
has() { case $1 in *"$2"*) return 0 ;; esac; return 1; }

# the fake tmux: $1 $2 are -uL <socket>, $3 the command. Pane-creating calls fail while $T/ptyfail > 0 (text from
# $T/ptyerr when set); has-session fails while $T/nosession exists; every pane-creating call is counted in $T/calls.
# With $T/slowfail present, the next pane-creating call waits for the clock's second to tick over, then fails once
# (issue #365: a failure that comes back in the next second).
cat > "$T/bin/tmux" <<EOF
#!/usr/bin/env bash
case "\$3" in
  new-window|new-session|split-window)
    echo "\$3" >> "$T/calls"
    if [ -f "$T/slowfail" ]; then
      rm -f "$T/slowfail"; s=\$(date +%s)
      while [ "\$(date +%s)" = "\$s" ]; do sleep 0.02; done
      echo "create window failed: fork failed: Device not configured" >&2; exit 1
    fi
    k=\$(cat "$T/ptyfail" 2>/dev/null || echo 0)
    if [ "\$k" -gt 0 ]; then
      echo \$((k - 1)) > "$T/ptyfail"
      if [ -f "$T/ptyerr" ]; then cat "$T/ptyerr" >&2; else echo "create window failed: fork failed: Device not configured" >&2; fi
      exit 1
    fi
    case " \$* " in *" -P "*) echo "%77" ;; esac ;;
  has-session) [ ! -f "$T/nosession" ] || exit 1 ;;
  list-panes) printf '%%%s\\t0\\t1\\t0\\t"bash %s.sh"\\n' 3 "$FLEET_STATE/launch/LANEA" 5 "$FLEET_STATE/launch/DECIDE" ;;  # issue #388
esac
exit 0
EOF
chmod +x "$T/bin/tmux"
export PATH="$T/bin:$PATH"
setk() { echo "$1" > "$T/ptyfail"; rm -f "$T/ptyerr" "$T/calls"; [ -z "${2:-}" ] || echo "$2" > "$T/ptyerr"; }
left() { cat "$T/ptyfail"; }
ncalls() { if [ -f "$T/calls" ]; then wc -l < "$T/calls" | tr -d ' '; else echo 0; fi; }

cat > "$FLEET_STATE/roster.json" <<'EOF'
{"LANEA": {"name": "LANEA", "cli": "claude", "mode": "worker", "pane": "%3", "status": "live"},
 "DECIDE": {"name": "DECIDE", "cli": "codex", "mode": "desk", "pane": "%5", "status": "live", "session_id": "s-decide"}}
EOF
echo '{"speaker":"A","text":"hi","final":true}' > "$T/call.jsonl"

# ---- (1) fleet listen --pane-right-of: split-window
setk 3
out=$("$FLEET" listen --source replay "$T/call.jsonl" --pane-right-of LANEA 2>&1); rc=$?
t "listen: a burst of 3 pty fork failures is ridden out (rc $rc)" test $rc -eq 0 || printf '    %s\n' "$out"
t "listen: it prints the new pane" has "$out" "OK listener"
t "listen: the burst was used up and the 4th split made the pane" test "$(left)/$(ncalls)" = 0/4

# ---- (2) fleet listen with no lane: new-window when the session exists, new-session when it doesn't
setk 2 "create pty failed"
out=$("$FLEET" listen --source replay "$T/call.jsonl" 2>&1); rc=$?
t "listen window: rides out 2 'create pty failed' (rc $rc)" test $rc -eq 0 || printf '    %s\n' "$out"
t "listen window: it was new-window, 3 tries" test "$(sort -u "$T/calls")/$(ncalls)" = "new-window/3"
touch "$T/nosession"; setk 2
out=$("$FLEET" listen --source replay "$T/call.jsonl" 2>&1); rc=$?
t "listen session: rides out 2 failures of new-session (rc $rc)" test $rc -eq 0 || printf '    %s\n' "$out"
t "listen session: it was new-session, 3 tries" test "$(sort -u "$T/calls")/$(ncalls)" = "new-session/3"
rm -f "$T/nosession"

# ---- (3) fleet desks restart: the runner's window in the bg session (new-window, or new-session with no bg session)
setk 3
out=$("$FLEET" desks restart DECIDE 2>&1); rc=$?
t "desks restart: a burst of 3 is ridden out (rc $rc)" test $rc -eq 0 || printf '    %s\n' "$out"
t "desks restart: it names the runner's pane" has "$out" "(window desk-restart-DECIDE, pane %77)"
t "desks restart: 4 tries of new-window" test "$(sort -u "$T/calls")/$(ncalls)" = "new-window/4"
rm -rf "${FLEET_STATE:?}/locks"
touch "$T/nosession"; setk 2
out=$("$FLEET" desks restart DECIDE 2>&1); rc=$?
t "desks restart new-session: rides out 2 (rc $rc)" test $rc -eq 0 || printf '    %s\n' "$out"
t "desks restart new-session: 3 tries of new-session" test "$(sort -u "$T/calls")/$(ncalls)" = "new-session/3"
rm -rf "${FLEET_STATE:?}/locks"; rm -f "$T/nosession"

# ---- (4) the shared shell helper: a taken index and a missing target are never retried
STATE=$T/state
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
if [ -f "$ROOT/lib/fleet_tmux_pane.sh" ]; then
  . "$ROOT/lib/fleet_tmux_pane.sh"
  setk 100000 "create window failed: index 2 in use"
  rc=0; tm_new_pane new-window -d -P -F '#{pane_id}' -t "=prs:2" || rc=$?
  t "helper: a taken index returns 2 at once, one try" test "$rc/$(ncalls)" = "2/1"
  setk 100000 "can't find pane: %3"
  rc=0; tm_new_pane split-window -d -P -t %3 || rc=$?
  t "helper: a missing target returns 1 at once, with tmux's text" test "$rc/$(ncalls)/$TMERR" = "1/1/can't find pane: %3"
  setk 1
  rc=0; tm_new_pane new-session -d -s prs || rc=$?
  t "helper: new-session is retried too" test "$rc/$(ncalls)" = "0/2"
  # issue #365: the bound is whole seconds, so a failure that comes back after the second ticks over must still be
  # retried under FLEET_PANE_RETRY=1 (the old helper gave up after 1 try). Start just after a tick, so the helper's
  # own deadline and the stub's wait share one second.
  setk 0; touch "$T/slowfail"
  s=$(date +%s); while [ "$(date +%s)" = "$s" ]; do sleep 0.02; done
  rc=0; FLEET_PANE_RETRY=1 tm_new_pane new-window -d -P -F '#{pane_id}' -t "=prs:" || rc=$?
  t "helper: a failure that ends after the second ticks over is retried under FLEET_PANE_RETRY=1 (#365)" \
    test "$rc/$(ncalls)/$PANE" = "0/2/%77"
  # FLEET_PANE_RETRY=0 still means no retry at all
  setk 100000
  rc=0; FLEET_PANE_RETRY=0 tm_new_pane new-window -d -P -F '#{pane_id}' -t "=prs:" || rc=$?
  t "helper: FLEET_PANE_RETRY=0 tries once and gives up" test "$rc/$(ncalls)" = "1/1"
else
  t "helper: lib/fleet_tmux_pane.sh exists" false
fi

# ---- (5) must-fail control: the pool stays dry past the bound (FLEET_PANE_RETRY=2): each call site gives up within
# its bound, says why in tmux's own words, and leaves nothing behind. A 2 s bound and a small backoff scale leave room
# for several tries even when a loaded CI runner makes the first tmux call slow (issue #365).
setk 100000
s=$(date +%s)
out=$(FLEET_PANE_RETRY=2 FLEET_PANE_RETRY_BACKOFF_SCALE=0.1 "$FLEET" listen --source replay "$T/call.jsonl" --pane-right-of LANEA 2>&1); rc=$?
el=$(( $(date +%s) - s ))
t "control listen: fails when the pool stays dry (rc $rc)" test $rc -ne 0
t "control listen: names tmux's error" has "$out" "FAIL tmux: create window failed: fork failed: Device not configured"
t "control listen: retried, then gave up within its bound (${el}s, $(ncalls) tries)" test "$el" -lt 10 -a "$(ncalls)" -gt 1
setk 100000
s=$(date +%s)
out=$(FLEET_PANE_RETRY=2 FLEET_PANE_RETRY_BACKOFF_SCALE=0.1 "$FLEET" desks restart DECIDE 2>&1); rc=$?
el=$(( $(date +%s) - s ))
t "control restart: fails when the pool stays dry (rc $rc)" test $rc -ne 0
t "control restart: names tmux's error" has "$out" "could not open a window in tmux session prbg: create window failed: fork failed"
t "control restart: retried, then gave up within its bound (${el}s, $(ncalls) tries)" test "$el" -lt 10 -a "$(ncalls)" -gt 1
t "control restart: its lock is released" test ! -e "$FLEET_STATE/locks/desk-restart-DECIDE"

echo
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
