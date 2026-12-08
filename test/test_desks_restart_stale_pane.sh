#!/usr/bin/env bash
# Tests for issue #228: concurrent `fleet desks restart` of two desks in one window (WATCH and LEARN in deskB).
# On v0.50.0 WATCH's desks up swapped its new pane with LEARN's pane id after LEARN's own restart had just stopped that
# pane: "can't find pane: %343", desks up exit 1, and the runner told ROUTE "WATCH is down" while WATCH was live.
#   (A) deterministic: a tmux shim stops LEARN at the moment WATCH's relaunch is tagged (inside WATCH's desks up).
#       WATCH's restart is OK; LEARN's restart then brings it back; deskB is WATCH (status pane under it) | LEARN, at
#       index 1, and ROUTE heard no FAILED.
#   (B) two real restarts (WATCH, LEARN) queued back to back in the bg session: both OK, deskB laid out, the layout
#       lock released.
#   (C) the verdict alone: a desks up that exits 1 after the desk is back (a wrapped bin/fleet-desks in a copy of the
#       tree) is OK with a WARN, never "is down".
#   (D) the layout lock: a desks up waits for a live holder, takes over a dead one, and gives up after
#       FLEET_DESKS_LOCK_WAIT naming the holder.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude. Polls are bounded.
# DESKS_RESTART_TEST_FLEET: run against an older tree (its bin/fleet) for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${DESKS_RESTART_TEST_FLEET:-$HERE/../bin/fleet}
TREE=$(cd "$(dirname "$FLEET")/.." && pwd -P)
T=$(mktemp -d "${TMPDIR:-/tmp}/drsp.XXXXXX")
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET1=$FLEET; FLEET=$(kit_0x "$FLEET" "$T")
export FLEET_TMUX_SOCKET=drsp-$$
export FLEET_TMUX_SESSION=drsp
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends the stub CLI as a leftover pid after the grace: skip the idle grace (#290)
export FLEET_BG_SESSION=drspbg
export FLEET_DESK_PASSTHROUGH=0
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS FLEET_DESKS_LOCK_HOLDER FLEET_DESKS_LOCK_WAIT
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$T/shim"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
REAL_TMUX=$(command -v tmux)
tm() { "$REAL_TMUX" -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude: show an empty prompt and idle
cat > "$T/bin/claude" <<'EOS'
#!/usr/bin/env bash
printf '> '
while :; do sleep 0.5; done
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude

# tmux shim (first on PATH for the runs below): when $T/inject exists, the first time any process tags WATCH's pane
# (`set-option ... @fleet-desk watch`, right after WATCH's relaunch inside its desks up) it first stops LEARN with
# `fleet stop LEARN`, exactly what LEARN's own concurrent restart does, and only then lets the tag through.
cat > "$T/shim/tmux" <<EOS
#!/usr/bin/env bash
if [ -f "$T/inject" ]; then
  case " \$* " in
    *" @fleet-desk watch "*)
      if mv "$T/inject" "$T/inject.fired" 2>/dev/null; then
        env -u FLEET_DESKS_LOCK_HOLDER "$FLEET" stop LEARN > "$T/inject.out" 2>&1
      fi ;;
  esac
fi
exec "$REAL_TMUX" "\$@"
EOS
chmod +x "$T/shim/tmux"

R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
win() { tm display-message -p -t "$(pane "$1")" '#{window_id}' 2>/dev/null; }
statusp() { tm list-panes -s -t "=$FLEET_TMUX_SESSION" -F '#{pane_id} #{@fleet-watch-status}' 2>/dev/null | awk '$2==1 {print $1; exit}'; }
# deskB as it should be: one window named deskB at index 1 holding WATCH, its status pane, LEARN in that pane order,
# WATCH and the status pane in the left column, LEARN alone in the right column
deskb_ok() {
  local w; w=$(win WATCH)
  [ -n "$w" ] && [ "$w" = "$(win LEARN)" ] || { echo "WATCH and LEARN in different windows"; return 1; }
  [ "$(tm display-message -p -t "$w" '#{window_name} #{window_index}')" = "deskB 1" ] || { echo "window: $(tm display-message -p -t "$w" '#{window_name} #{window_index}')"; return 1; }
  local order want
  order=$(tm list-panes -t "$w" -F '#{pane_id}' | tr '\n' ' ')
  want="$(pane WATCH) $(statusp) $(pane LEARN) "
  [ "$order" = "$want" ] || { echo "pane order '$order', want '$want'"; return 1; }
  local wl ll sl
  wl=$(tm display-message -p -t "$(pane WATCH)" '#{pane_left}'); sl=$(tm display-message -p -t "$(statusp)" '#{pane_left}')
  ll=$(tm display-message -p -t "$(pane LEARN)" '#{pane_left}')
  [ "$wl" = 0 ] && [ "$sl" = 0 ] && [ "$ll" -gt 0 ] || { echo "columns: WATCH left $wl, status left $sl, LEARN left $ll"; return 1; }
  [ "$(tm display-message -p -t "$(pane WATCH)" '#{@fleet-desk}')" = watch ] && [ "$(tm display-message -p -t "$(pane LEARN)" '#{@fleet-desk}')" = learn ] \
    || { echo "@fleet-desk tags missing"; return 1; }
}
fresh_fleet() { # a new deskB with WATCH and LEARN (and the WATCH status pane), transcripts so both can resume
  tm kill-server >/dev/null 2>&1; reap_run_procs "$T/state"; rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE"
  local out rc
  out=$(PATH=$T/bin:$PATH "$FLEET" desks up --no-proof --dir "$W" --only watch,learn 2>&1); rc=$?
  t "setup: desks up --only watch,learn exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
  for d in WATCH LEARN; do
    printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid $d).jsonl"
  done
  t "setup: WATCH and LEARN live, deskB laid out" deskb_ok || deskb_ok | sed 's/^/    /'
}
inbox_failed() { grep -c "FAILED" "$FLEET_STATE/inbox/ROUTE.jsonl" 2>/dev/null || true; }

# ---- (A) the acceptance case: LEARN's pane is stopped mid-way through WATCH's restart
echo "== (A) LEARN stopped inside WATCH's desks up"
fresh_fleet
wsid=$(sid WATCH); wold=$(pane WATCH); lold=$(pane LEARN)
: > "$T/inject"
out=$(PATH=$T/shim:$PATH "$FLEET" desks restart WATCH --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
WLOG=$FLEET_STATE/log/desk-restart-WATCH.log
t "the shim fired inside WATCH's desks up (LEARN stopped there)" test -f "$T/inject.fired"
t "LEARN's old pane is gone" bash -c '! tmux -L "$1" list-panes -a -F "#{pane_id}" | grep -qx "$2"' _ "$FLEET_TMUX_SOCKET" "$lold"
t "WATCH is live on a new pane with its own session" bash -c 'test -n "$1" && test "$1" != "$2" && test "$3" = "$4"' _ "$(pane WATCH)" "$wold" "$(sid WATCH)" "$wsid"
t "WATCH's restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -5 "$WLOG")"
t "the log ends OK restarted WATCH" grep -q "OK restarted WATCH" "$WLOG"
t "the log has no FAIL line" bash -c '! grep -q " FAIL " "$1"' _ "$WLOG"
t "desks up skipped the stale swap with a WARN" grep -q "WARN window deskB: WATCH to the left of LEARN: tmux swap-pane failed" "$WLOG"
t "desks up ran to its end (OK desks up line)" grep -q "^OK desks up:" "$FLEET_STATE/log/desk-restart-WATCH.up.out"
eq "ROUTE heard no FAILED" 0 "$(inbox_failed)"
t "ROUTE heard WATCH's restart is done" grep -q "desk restart of WATCH done" "$FLEET_STATE/inbox/ROUTE.jsonl"
# LEARN's own restart (its runner was the one that stopped it) now brings it back
out=$("$FLEET" desks restart LEARN --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
t "LEARN's restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "deskB: WATCH over its status pane | LEARN, index 1, tags set" deskb_ok || deskb_ok | sed 's/^/    /'
eq "ROUTE heard no FAILED after both" 0 "$(inbox_failed)"
t "the layout lock is released" test ! -L "$FLEET_STATE/locks/desks-layout"

# ---- (B) two real restarts queued back to back
echo "== (B) WATCH and LEARN restarts queued at once"
fresh_fleet
wsid=$(sid WATCH); lsid=$(sid LEARN)
o1=$("$FLEET" desks restart WATCH --no-proof --poll 0.3 --timeout 90 2>&1)
o2=$("$FLEET" desks restart LEARN --no-proof --poll 0.3 --timeout 90 2>&1)
t "WATCH's restart is queued" has "$o1" "queued in tmux session drspbg"
t "LEARN's restart is queued" has "$o2" "queued in tmux session drspbg"
t "WATCH's runner ends OK" until_ok 240 grep -q "OK restarted WATCH" "$FLEET_STATE/log/desk-restart-WATCH.log" \
  || sed 's/^/    W: /' "$FLEET_STATE/log/desk-restart-WATCH.log"
t "LEARN's runner ends OK" until_ok 240 grep -q "OK restarted LEARN" "$FLEET_STATE/log/desk-restart-LEARN.log" \
  || sed 's/^/    L: /' "$FLEET_STATE/log/desk-restart-LEARN.log"
eq "WATCH kept its session" "$wsid" "$(sid WATCH)"
eq "LEARN kept its session" "$lsid" "$(sid LEARN)"
t "both runner windows closed" until_ok 40 bash -c '! tmux -L "$1" list-windows -a -F "#{window_name}" | grep -q "^desk-restart-"' _ "$FLEET_TMUX_SOCKET"
t "deskB: WATCH over its status pane | LEARN, index 1, tags set" deskb_ok || deskb_ok | sed 's/^/    /'
eq "ROUTE heard no FAILED" 0 "$(inbox_failed)"
t "the layout lock is released" test ! -L "$FLEET_STATE/locks/desks-layout"

# ---- (C) the verdict is the desk's own pane: desks up exits 1 after the desk is back
echo "== (C) desks up exits 1 after WATCH is back"
fresh_fleet
C=$T/tree
mkdir -p "$C"
(cd "$TREE" && tar cf - --exclude ./.git --exclude ./ui --exclude ./test .) | (cd "$C" && tar xf -)
mv "$C/bin/fleet-desks" "$C/bin/fleet-desks.real"
cat > "$C/bin/fleet-desks" <<'EOS'
#!/usr/bin/env bash
# test wrapper: a desks up that exits 1 after it ran (a later layout step that failed)
bash "$(dirname "$0")/fleet-desks.real" "$@"; rc=$?
if [ "${1:-}" = up ]; then echo "can't find pane: %9999"; exit 1; fi
exit $rc
EOS
chmod +x "$C/bin/fleet-desks"
wsid=$(sid WATCH); wold=$(pane WATCH)
out=$("$C/bin/fleet" desks restart WATCH --no-proof --poll 0.3 --timeout 60 --wait 2>&1); rc=$?
WLOG=$FLEET_STATE/log/desk-restart-WATCH.log
t "WATCH is live on a new pane with its own session" bash -c 'test -n "$1" && test "$1" != "$2" && test "$3" = "$4"' _ "$(pane WATCH)" "$wold" "$(sid WATCH)" "$wsid"
t "the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$(tail -4 "$WLOG")"
t "the log ends OK restarted WATCH" grep -q "OK restarted WATCH" "$WLOG"
t "the log has the desks up WARN" grep -q "WARN desks up exit 1, but WATCH is back on live pane" "$WLOG"
t "ROUTE's outcome line is done, with the WARN" bash -c 'grep "desk restart of WATCH done" "$1" | grep -q "WARN desks up exit 1"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
eq "ROUTE never heard WATCH is down" 0 "$(grep -c "WATCH is down" "$FLEET_STATE/inbox/ROUTE.jsonl" 2>/dev/null || true)"

# ---- (D) the layout lock itself, on this kit
FLEET=$FLEET1
echo "== (D) the desks layout lock"
L=$FLEET_STATE/locks/desks-layout
mkdir -p "$FLEET_STATE/locks"
sleep 30 & holder=$!
ln -s "$holder" "$L"
out=$(FLEET_DESKS_LOCK_WAIT=2 "$FLEET" desks up --no-proof --dir "$W" --only auth 2>&1); rc=$?
t "a desks up gives up on a live holder after FLEET_DESKS_LOCK_WAIT" test $rc -eq 1
t "it names the holder pid and the lock" has "$out" "(pid $holder) still holds the desks layout lock"
eq "the holder's lock is untouched" "$holder" "$(readlink "$L")"
out=$(FLEET_DESKS_LOCK_HOLDER=$holder "$FLEET" desks up --no-proof --dir "$W" --only auth 2>&1); rc=$?
t "the holder's own desks up (FLEET_DESKS_LOCK_HOLDER) runs" test $rc -eq 0 || printf '    %s\n' "$out"
eq "and leaves the holder's lock in place" "$holder" "$(readlink "$L")"
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
out=$("$FLEET" desks up --no-proof --dir "$W" --only auth 2>&1); rc=$?
t "a dead holder's lock is taken over" test $rc -eq 0 || printf '    %s\n' "$out"
t "and released at the end" test ! -L "$L"
sleep 30 & holder=$!; ln -s "$holder" "$L"
( sleep 2; rm -f "$L" ) &
out=$(FLEET_DESKS_LOCK_WAIT=20 "$FLEET" desks up --no-proof --dir "$W" --only auth 2>&1); rc=$?
t "a desks up waits for a live holder to finish, then runs" test $rc -eq 0 || printf '    %s\n' "$out"
kill "$holder" 2>/dev/null; wait "$holder" 2>/dev/null
out=$("$FLEET" desks up --dry-run --dir "$W" 2>&1); rc=$?
t "--dry-run never takes the lock" test ! -L "$L"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
