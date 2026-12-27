#!/usr/bin/env bash
# fleet tmux-socket move --apply [--yes] (issue #697): move an older fleet from tmux's default socket to its own
# (tmux -L fleet) in one command, by the steps `fleet tmux-socket move --dry-run` prints (#680):
#   3. tmux -L default kill-server      (every lane and desk exits; their wrappers log the signal)
#   4. fleet tmux-socket                (with the socket pick unset: must now say tmux -L fleet, no server yet)
#   5. fleet restore                    (desks up --resume on tmux -L fleet, then the active-goal workers reopened)
#   7. checks, one PASS/FAIL line each: socket, old-gone, restore, doctor, ls
# then, when `fleet remote` is set up, the new phone attach line.
#
# Run it from a plain terminal OUTSIDE tmux: stopping the old server ends every fleet pane, and a shell in one would die
# halfway. It refuses inside tmux or a fleet lane. bin/fleet execs it with FLEET_STATE and FLEET_TMUX_SESSION set.
#   --yes   no Enter prompt (a scripted run); the refusals still hold
# env: FLEET_TMUX_SOCKET_MOVE_WAIT (seconds to wait for the old server and lane pids, default 60),
#      FLEET_TMUX_SOCKET_MOVE_FLEET (the fleet command the steps run, default this kit's bin/fleet; tests),
#      FLEET_TMUX_SOCKET_MOVE_SCOPE (auto, the default: step 5 runs in its own systemd scope when this runs inside a
#      systemd .service unit, #721; off: never, for a unit already run with -p KillMode=process, and the stub tests)
#
# fleet tmux-socket restart --dry-run | --apply (issue #712), bin/fleet passes --restart: the same flow on the fleet's
# own socket, for a server that went bad (on macOS a server can lose local-network access, and a server started from
# inside it keeps that, so the new one must start from a plain terminal). --dry-run (also run by ROUTE inside the fleet)
# prints the plan and changes nothing. --apply refuses inside tmux or a lane, refuses a default-socket fleet (that is a
# move) and goes on only when the word restart is typed on a terminal: no --yes, piped input refused. Then: a roster
# backup and a rollback note next to the log, tmux -L <socket> kill-server, a wait until the old server pid has exited
# and the socket answers no more (kill-server can return first; a server still up is a FAIL and nothing else runs),
# fleet restore on the same socket, and one PASS/FAIL line each: socket, new-server, restore, doctor, ls.
# Issue #790 (from PR #409): from the confirm to the end of the restore the restart holds lane starts
# ($FLEET_STATE/locks/tmux-restart with this script's pid, lib/fleet_tmux_restart_hold.py): only its own restore (a
# child of this process) starts lanes, desks or panes, and a message to a lane that is down waits in its inbox until a
# follower wakes it after the restart. The hold is let go on every exit. The restore brings back every lane that had a
# live pane before the stop (FLEET_RESTORE_WAS_LIVE), not only active-goal workers. The last line checks the model
# gateway from a pane of the new server (lib/fleet_tmux_restart_gateway.py; SKIP with no gateway.json or no OpenCode).
set -uo pipefail

YES=0 MODE=move DRY=0 APPLY=0 BAD=0
while [ $# -gt 0 ]; do
  case $1 in
    --yes|-y) YES=1; shift ;;
    --restart) MODE=restart; shift ;;
    --dry-run) DRY=1; shift ;;
    --apply) APPLY=1; shift ;;
    *) BAD=1; shift ;;
  esac
done
if [ "$MODE" = restart ]; then
  if [ "$BAD" = 1 ] || [ "$YES" = 1 ] || [ "$((DRY + APPLY))" != 1 ]; then
    printf 'usage: fleet tmux-socket restart --dry-run | --apply   (no --yes: --apply goes on only when restart is typed)\n' >&2; exit 2
  fi
elif [ "$BAD" = 1 ] || [ "$DRY" = 1 ] || [ "$APPLY" = 1 ]; then
  printf 'usage: fleet tmux-socket move --apply [--yes]\n' >&2; exit 2
fi

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
FLEET=${FLEET_TMUX_SOCKET_MOVE_FLEET:-$ROOT/bin/fleet}
OWN=${FLEET_TMUX_SOCKET_NAME:-fleet}
SESS=${FLEET_TMUX_SESSION:-fleet}
STATE=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}
. "$ROOT/lib/fleet_state_guard.sh"; fleet_state_guard "$ROOT" "$STATE"  # only the installed kit uses the real records
[ "$MODE" = restart ] || fleet_state_server "$ROOT" default || exit 3  # a move stops the server an older fleet runs on
ROSTER=$STATE/roster.json
WAIT=${FLEET_TMUX_SOCKET_MOVE_WAIT:-60}
case $WAIT in ''|*[!0-9]*) WAIT=60 ;; esac

say() { printf '%s\n' "$*"; }
die() { printf 'STOP: %s\n' "$*" >&2; exit 1; }

# --- where are we? refused anywhere a kill-server would take this shell down --------------------------------------
inside=()
[ -z "${TMUX:-}" ] || inside+=("TMUX is set ($TMUX)")
[ -z "${TMUX_PANE:-}" ] || inside+=("TMUX_PANE is set ($TMUX_PANE)")
[ -z "${FLEET_ROLE:-}" ] || inside+=("FLEET_ROLE is set ($FLEET_ROLE): this is a fleet lane")
[ -z "${FLEET_NAME:-}" ] || inside+=("FLEET_NAME is set ($FLEET_NAME): this is a fleet lane")
pid=$PPID
for _ in $(seq 1 40); do
  [ -n "$pid" ] && [ "$pid" -gt 1 ] 2>/dev/null || break
  comm=$(ps -o comm= -p "$pid" 2>/dev/null | LC_ALL=C sed 's/^ *//') || break  # another program's name, maybe not UTF-8
  case ${comm##*/} in tmux|tmux:*) inside+=("an ancestor process ($pid) is tmux"); break ;; esac
  pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ') || break
done
if [ "${#inside[@]}" -gt 0 ] && [ "$DRY" = 0 ]; then  # a restart dry run only reads, so ROUTE may run it in its pane
  say "REFUSED: this shell runs inside tmux or a fleet lane:" >&2
  for r in "${inside[@]}"; do say "  - $r" >&2; done
  if [ "$MODE" = restart ]; then
    say "Stopping the fleet's tmux server would kill this shell halfway through the restart, and a server started from" >&2
    say "inside the old one keeps its faults. Nothing done." >&2
    say "Open a plain terminal tab (no tmux) and run it there: fleet tmux-socket restart --apply" >&2
  else
    say "Stopping the old tmux server would kill this shell halfway through the move. Nothing done." >&2
    say "Open a plain terminal tab (no tmux) and run it there: fleet tmux-socket move --apply" >&2
  fi
  exit 1
fi

kit() { "$FLEET" "$@"; }
command -v jq >/dev/null || die "jq is not on PATH"

show_ls() { # fleet ls cut to the lanes with a live pane (the full roster is long); 1 when fleet ls fails
  local out rc=0 alive
  out=$(kit ls 2>&1) || rc=$?
  alive=$(printf '%s\n' "$out" | grep -E ' (alive|stuck)( |$)' || true)
  printf '%s\n' "${alive:-(no lane has a live pane)}"
  say "($(printf '%s\n' "$out" | grep -c .) lines from fleet ls, $(printf '%s' "$alive" | grep -c .) with a live pane; exit $rc)"
  return "$rc"
}
fails=0
check() { # label verdict detail
  if [ "$2" = 1 ]; then say "PASS $1: $3"; else say "FAIL $1: $3"; fails=$((fails + 1)); fi
}
check_doctor() { # one PASS/FAIL line: every tmux-socket item of fleet doctor install is ok
  local dj bad n
  dj=$(kit doctor install --json 2>/dev/null) || true
  bad=$(printf '%s' "$dj" | jq -r '[.items[]? | select(.kind == "tmux-socket" and .verdict != "ok") | "\(.name): \(.verdict)"] | join("; ")' 2>/dev/null) || bad="could not parse doctor output"
  n=$(printf '%s' "$dj" | jq -r '[.items[]? | select(.kind == "tmux-socket")] | length' 2>/dev/null) || n=0
  if [ -z "$bad" ] && [ "${n:-0}" -gt 0 ]; then check doctor 1 "$n tmux-socket items ok"
  else check doctor 0 "${bad:-no tmux-socket items}"
  fi
}

# --- restart (issue #712): the same flow on the fleet's own socket, never a move -------------------------------------
if [ "$MODE" = restart ]; then
  # bin/fleet's resolver exported the fleet's pick: keep it, so every step (restore included) stays on this socket
  SOCK=${FLEET_TMUX_SOCKET:-}
  [ "${FLEET_TMUX_SOCKET_SPLIT:-}" != 1 ] || die "the fleet session is on two servers (a move half done); fleet tmux-socket says which. Nothing done."
  if [ -z "$SOCK" ] || [ "$SOCK" = default ]; then
    say "The fleet runs on tmux's default socket. A restart there brings it back on tmux -L $OWN, which is a move:"
    say "  fleet tmux-socket move --apply   (from a plain terminal outside tmux; steps: fleet tmux-socket move --dry-run)"
    say "Nothing done."
    exit 1
  fi
  unset FLEET_TMUX_SOCKET_LEGACY FLEET_TMUX_SOCKET_SPLIT
  export FLEET_TMUX_SOCKET=$SOCK
  fleet_state_server "$ROOT" "$SOCK" || exit 3  # a work copy never reaches the live server, also when started directly
  T() { env -u TMUX tmux -L "$SOCK" "$@"; }  # the fleet's own server, always named by -L
  spid() { T display-message -p -t "=$SESS" '#{pid}' 2>/dev/null; }
  check_gateway() { # issue #790: the model gateway from a pane of the new server; SKIP is no FAIL
    local gw=$ROOT/lib/fleet_tmux_restart_gateway.py out wid bound n=0 res text
    local cfg=${FLEET_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/fleet}
    if [ ! -f "$cfg/gateway.json" ]; then say "SKIP gateway: not checked, no gateway.json in the fleet config dir"; return 0; fi
    out=$STATE/log/tmux-socket-restart-$TS.gateway.json
    bound=$(FLEET_CONFIG_DIR=$cfg python3 "$gw" bound 2>/dev/null) || bound=160
    local a cmd= q="'\\''"  # the pane runs it with sh: plain single quotes, never bash's $'...'
    for a in env FLEET_CONFIG_DIR="$cfg" FLEET_OPENCODE_BIN="${FLEET_OPENCODE_BIN:-}" PATH="$PATH" python3 "$gw" probe "$out"; do
      cmd="$cmd '${a//\'/$q}'"
    done
    wid=$(T new-window -d -P -F '#{window_id}' -t "=$SESS:" -n gateway-check "$cmd" 2>&1) \
      || { check gateway 0 "could not open a pane on the new server: $wid"; return 0; }
    while [ ! -f "$out" ] && [ "$n" -lt $((bound * 4)) ]; do sleep 0.25; n=$((n + 1)); done
    T kill-window -t "$wid" 2>/dev/null || true
    if [ ! -f "$out" ]; then check gateway 0 "the check in a pane of the new server gave no result in ${bound}s"; return 0; fi
    res=$(jq -r '.result // "FAIL"' "$out" 2>/dev/null) || res=FAIL
    text=$(jq -r '.text // ""' "$out" 2>/dev/null) || text="unreadable result $out"
    case $res in
      PASS) check gateway 1 "$text" ;;
      SKIP) say "SKIP gateway: $text" ;;
      *) check gateway 0 "$text" ;;
    esac
  }
  if ! T has-session -t "=$SESS" 2>/dev/null; then
    say "The fleet is down: no tmux -L $SOCK server holds session $SESS, so there is nothing to restart."
    say "Bring it back with: fleet restore   (safe to rerun)"
    exit 1
  fi
  OLDPID=$(spid)
  case $OLDPID in ''|*[!0-9]*) die "could not read the tmux -L $SOCK server pid; nothing done" ;; esac
  say "Restart the fleet's tmux server: tmux -L $SOCK (session $SESS, server pid $OLDPID), same socket (issue #712)."
  say ""
  say "== lanes with a live pane now (fleet ls)"
  show_ls || true
  say ""
  say "== every session on the tmux -L $SOCK server (all of them end at kill-server, not only $SESS)"
  T list-sessions 2>&1 || true
  say ""
  say "== steps"
  say "  1. hold lane starts until the restore is done (issue #790: only the restart's own restore starts lanes, desks or"
  say "     panes; a message to a lane that is down waits in its inbox and wakes it after), back up $ROSTER and write a"
  say "     rollback note under $STATE/log/"
  say "  2. tmux -L $SOCK kill-server   (every lane and desk exits; their wrappers log the signal, which fleet restore reads)"
  say "  3. wait up to ${WAIT}s until server pid $OLDPID has exited and tmux -L $SOCK answers no more (a FAIL stops here)"
  say "  4. fleet restore on tmux -L $SOCK   (desks up --resume, then every lane that had a live pane before step 2, and"
  say "     every active-goal worker, reopened on its session id), then the hold is let go"
  say "  5. verify: socket, new-server, restore, doctor, ls, gateway (from a pane of the new server; SKIP without gateway.json)"
  hp=$(python3 "$ROOT/lib/fleet_tmux_restart_hold.py" pending 2>/dev/null) || hp=
  [ -z "$hp" ] || say "NOTE another fleet tmux-socket restart is running (runner pid $hp): --apply refuses until it is done"
  # Issue #725: inside a systemd .service unit, step 4's new server starts in its own transient scope (bin/fleet tm ->
  # tm_exec -> lib/fleet_tmux_scope.sh run), so it outlives the unit. Check a scope can be made before step 2: when it
  # can't, stop here with the fleet still up, never after the kill-server.
  rcg=$(bash "$ROOT/lib/fleet_tmux_scope.sh" unit)
  case ${rcg##*/} in
    *.service)
      rscope=$(bash "$ROOT/lib/fleet_tmux_scope.sh" probe 2>&1) || die "${rscope#no systemd scope: }. Nothing done, the fleet is still up."
      say "  (this runs inside the systemd unit ${rcg##*/}: step 4's server starts in its own scope, systemd-run $rscope --scope, issue #725)" ;;
  esac
  if [ "$DRY" = 1 ]; then
    say ""
    say "Dry run: nothing done. Run it from a plain terminal outside tmux (not a fleet pane, it dies with the server):"
    say "  fleet tmux-socket restart --apply   (it asks you to type restart)"
    exit 0
  fi

  if [ ! -t 0 ]; then
    say "REFUSED: the confirm must be typed on a terminal; input from a pipe or a file is not a confirm. Nothing done." >&2
    exit 1
  fi
  say ""
  say "Let in-flight work settle first (no lane mid-push or mid-send)."
  printf 'Type restart to go, anything else stops: '
  IFS= read -r word || { say ""; die "no input; nothing done"; }
  if [ "$word" != restart ]; then
    say "Not confirmed (typed '$word', want restart). Nothing done."
    exit 1
  fi

  # issue #790: the hold, taken before anything else changes; one restart at a time
  HOLD=$STATE/locks/tmux-restart HELD=0
  mkdir -p "$STATE/locks" || die "can't make $STATE/locks"
  if ! mkdir "$HOLD" 2>/dev/null; then
    hp=$(python3 "$ROOT/lib/fleet_tmux_restart_hold.py" pending 2>/dev/null) || hp=
    [ -z "$hp" ] || die "another fleet tmux-socket restart is running (runner pid $hp). Nothing done."
    rm -rf "${HOLD:?}" && mkdir "$HOLD" 2>/dev/null || die "can't take the restart hold $HOLD. Nothing done."
    say "(a hold left by a restart whose runner is gone was cleared)"
  fi
  HELD=1
  release_hold() { if [ "$HELD" = 1 ]; then rm -rf "${HOLD:?}"; HELD=0; fi; }
  echo "$$" > "$HOLD/pid" || { release_hold; die "can't write $HOLD/pid. Nothing done."; }

  mkdir -p "$STATE/log" || { release_hold; die "can't make $STATE/log"; }
  TS=$(date -u +%Y%m%dT%H%M%SZ)
  LOG=$STATE/log/tmux-socket-restart-$TS.log
  BAK=$STATE/log/tmux-socket-restart-$TS.roster.json
  NOTE=$STATE/log/tmux-socket-restart-$TS.rollback.txt
  exec 3>&1 4>&2 > >(tee -a "$LOG") 2>&1
  TEEPID=$!
  # the hold goes on every exit; every line reaches the log and the terminal before exit
  trap 'release_hold; exec 1>&3 2>&4; wait "$TEEPID" 2>/dev/null' EXIT
  say "Log: $LOG"
  say "OK hold: lane starts held while the restart runs ($HOLD, runner pid $$); messages to lanes that are down wait"
  # issue #790: every lane with a live pane now comes back, whatever its goal says (fleet restore's FLEET_RESTORE_WAS_LIVE)
  panes=$(T list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | awk '$2 == 0 { print $1 }' | tr '\n' ' ')
  WAS_LIVE=$(jq -r --arg p " $panes" 'to_entries[] | select((.value.status // "live") == "live")
    | select((.value.pane // "") as $x | $x != "" and ($p | contains(" " + $x + " "))) | .key' "$ROSTER" 2>/dev/null | tr '\n' ' ')
  WAS_LIVE=${WAS_LIVE% }
  say "== lanes with a live pane before the stop (all of them come back): ${WAS_LIVE:-(none)}"
  say "== step 1: backup and rollback note"
  if [ -f "$ROSTER" ]; then cp -p "$ROSTER" "$BAK" || die "can't back up $ROSTER; nothing stopped"
  else BAK="(no roster file)"
  fi
  cat > "$NOTE" <<EOF || die "can't write $NOTE; nothing stopped"
fleet tmux-socket restart, $TS: tmux -L $SOCK (session $SESS), old server pid $OLDPID.
A stopped tmux server can't be brought back as it was; the way back is the kit's restore, which is safe to rerun.
  Roster before the restart: $BAK
  Log: $LOG
If the restore did not finish:
  1. From a plain terminal outside tmux:  fleet tmux-socket   (want: tmux -L $SOCK)
  2. If roster.json was damaged, put the backup back first:  cp "$BAK" "$ROSTER"
  3. FLEET_RESTORE_WAS_LIVE="$WAS_LIVE" fleet restore   (safe to rerun; the list brings back every lane that had a
     live pane before the stop, not only active-goal workers), then fleet doctor install and fleet ls
The restart's hold on lane starts ($HOLD) ends with its process; a lock left behind holds nothing.
If the old server never stopped (a FAIL at step 3), nothing was restored: find it with  tmux -L $SOCK display -p '#{pid}'
and stop it with  tmux -L $SOCK kill-server  (always with -L $SOCK), then run fleet restore.
EOF
  say "OK roster backup: $BAK"
  say "OK rollback note: $NOTE"
  pids=$(jq -r 'to_entries[] | select((.value.status // "live") == "live") | .value.pid // empty' "$ROSTER" 2>/dev/null || true)

  say "== step 2: tmux -L $SOCK kill-server"
  T kill-server || say "WARN kill-server returned non-zero; checking the server below"
  say "== step 3: wait for the old server to go"
  gone=0
  for _ in $(seq 0 $((WAIT * 4))); do
    if ! kill -0 "$OLDPID" 2>/dev/null && ! T list-sessions >/dev/null 2>&1; then gone=1; break; fi
    sleep 0.25
  done
  if [ "$gone" != 1 ]; then
    say "FAIL step 3: after ${WAIT}s the old server (pid $OLDPID) is still up or tmux -L $SOCK still answers."
    say "Stopped before fleet restore, so nothing lands on the old server. Rollback note: $NOTE"
    exit 1
  fi
  say "OK old server pid $OLDPID exited and tmux -L $SOCK answers no more"
  left=
  for _ in $(seq 0 $((WAIT * 4))); do
    left=; for p in $pids; do kill -0 "$p" 2>/dev/null && left="$left $p"; done
    [ -n "$left" ] || break
    sleep 0.25
  done
  if [ -z "$left" ]; then say "OK lane processes exited"
  else say "WARN after ${WAIT}s lane processes still alive:$left; going on (fleet restore skips what it can't place)"
  fi

  say "== step 4: fleet restore on tmux -L $SOCK (every lane with a live pane before the stop: ${WAS_LIVE:-none})"
  rrc=0; FLEET_RESTORE_WAS_LIVE=$WAS_LIVE kit restore || rrc=$?
  release_hold
  say "OK hold released: lane starts are open again; lanes that got a message meanwhile are woken by its follower"

  say ""
  say "== step 5: verify"
  s=$(kit tmux-socket 2>&1) || true
  case $s in "tmux socket: tmux -L $SOCK (session $SESS, its own socket)"*) v=1 ;; *) v=0 ;; esac
  check socket "$v" "$s"
  np=$(spid)
  if [ -n "$np" ] && [ "$np" != "$OLDPID" ]; then check new-server 1 "tmux -L $SOCK server pid $np (was $OLDPID)"
  else check new-server 0 "tmux -L $SOCK server pid '${np:-none}' (was $OLDPID)"
  fi
  check restore "$([ "$rrc" = 0 ] && echo 1 || echo 0)" "fleet restore exit $rrc"
  check_doctor
  say ""
  lrc=0; show_ls || lrc=$?
  check ls "$([ "$lrc" = 0 ] && echo 1 || echo 0)" "fleet ls exit $lrc"
  check_gateway
  say ""
  if [ "$fails" = 0 ]; then say "DONE the fleet's tmux server is new: tmux -L $SOCK, pid $np. Attach: fleet attach"
  else say "DONE WITH $fails FAIL line(s). fleet restore is safe to rerun. Rollback note: $NOTE"
  fi
  say "Log: $LOG"
  [ "$fails" = 0 ]
  exit
fi

# bin/fleet's resolver already ran and exported the old fleet's pick (FLEET_TMUX_SOCKET empty plus
# FLEET_TMUX_SOCKET_LEGACY=1, lib/fleet_tmux_socket.sh). A step run with those would bring the fleet back on the
# default socket, so every step runs with the pick unset and the kit decides it afresh.
unset FLEET_TMUX_SOCKET FLEET_TMUX_SOCKET_LEGACY FLEET_TMUX_SOCKET_SPLIT
has_old() { env -u TMUX tmux -L default has-session -t "=$SESS" 2>/dev/null; }

# --- is there anything to move? -------------------------------------------------------------------------------------
status=$(kit tmux-socket 2>&1) || true
say "fleet tmux-socket: $status"
case $status in
  "tmux socket: the default socket"*) ;;
  "tmux socket: tmux -L $OWN (session"*) say "Nothing to do: the fleet is already on tmux -L $OWN."; exit 0 ;;
  "tmux socket: tmux -L $OWN (no server yet"*)
    say "The fleet is down: no server holds session $SESS (a move whose restore did not finish, or a stopped fleet)."
    say "Bring it back on tmux -L $OWN with: fleet restore   (safe to rerun)"; exit 1 ;;
  *FAIL*) die "the fleet session is on two servers (a move half done). Read the line above; fleet doctor install says more." ;;
  *) die "unexpected fleet tmux-socket output; nothing done" ;;
esac

# --- run from inside a systemd service unit? (issue #721) ----------------------------------------------------------
# A transient unit (systemd-run --user ... fleet tmux-socket move --apply) is a natural "outside the fleet" place on
# Linux, but the new tmux server that step 5 starts would stay in the unit's control group, and when the unit's main
# process exits, systemd's default KillMode=control-group kills it and every desk with it. So when this shell's cgroup
# is a .service, step 5 runs in its own transient scope (systemd-run --scope), which outlives the unit. A login
# session (session-N.scope), an ssh shell, a terminal's own scope and macOS are unchanged: RESTORE_IN stays empty.
RESTORE_IN=()
cg=$(bash "$ROOT/lib/fleet_tmux_scope.sh" unit)  # the shared helper (issue #725): every kit server start uses it
case ${cg##*/} in
  *.service)
    say "This runs inside the systemd unit ${cg##*/} ($cg). A tmux server started here would die with the unit,"
    # its probe runs here before the kill-server, so a unit with no scope refuses while the old fleet is still up
    scope_mgr=$(bash "$ROOT/lib/fleet_tmux_scope.sh" probe 2>&1) || die "${scope_mgr#no systemd scope: }. Nothing done. When this unit outlives the move (a shell's own long-lived unit, or one run with -p KillMode=process), FLEET_TMUX_SOCKET_MOVE_SCOPE=off is enough"
    say "so step 5 runs in its own scope: systemd-run $scope_mgr --scope (issue #721)."
    RESTORE_IN=(systemd-run "$scope_mgr" --scope --quiet --description "fleet tmux server (tmux -L $OWN), started by fleet tmux-socket move --apply")
    ;;
esac

say ""
say "== lanes with a live pane now (fleet ls)"
show_ls || true
say ""
say "== every session on the default tmux server (all of them end at kill-server, not only $SESS)"
env -u TMUX tmux -L default list-sessions 2>&1 || true

# --- the move, logged -----------------------------------------------------------------------------------------------
mkdir -p "$STATE/log" || die "can't make $STATE/log"
LOG=$STATE/log/tmux-socket-move-$(date -u +%Y%m%dT%H%M%SZ).log
exec > >(tee -a "$LOG") 2>&1
say ""
say "Log: $LOG"
say "Next: stop the default tmux server (every lane and desk exits), then fleet restore on tmux -L $OWN."
say "Let in-flight work settle first (no lane mid-push or mid-send)."
if [ "$YES" = 1 ]; then
  say "--yes: going on without the Enter prompt"
else
  printf 'Press Enter to go, Ctrl-C to stop: '
  IFS= read -r _ || { say ""; die "no input; nothing done"; }
  [ -t 0 ] || say ""  # a piped Enter does not echo the newline
fi

pids=$(jq -r 'to_entries[] | select((.value.status // "live") == "live") | .value.pid // empty' "$ROSTER" 2>/dev/null || true)

say "== step 3: tmux -L default kill-server"
if ! env -u TMUX tmux -L default kill-server; then
  if has_old; then say "FAIL step 3: kill-server failed and the default server still holds session $SESS. Nothing else done."; exit 1; fi
  say "WARN kill-server returned non-zero, but the default server no longer holds session $SESS; going on"
fi
gone=0 left=
for _ in $(seq 0 $((WAIT * 4))); do
  if ! has_old; then
    left=
    for p in $pids; do kill -0 "$p" 2>/dev/null && left="$left $p"; done
    if [ -z "$left" ]; then gone=1; break; fi
  fi
  sleep 0.25
done
if [ "$gone" = 1 ]; then say "OK old server down, lane processes exited"
else say "WARN after ${WAIT}s still alive:${left:- the default server}; going on (fleet restore skips what it can't place)"
fi

say "== step 4: fleet tmux-socket (the pick unset)"
pick=$(kit tmux-socket 2>&1) || true
say "$pick"
case $pick in
  "tmux socket: tmux -L $OWN"*) say "OK the kit now picks tmux -L $OWN" ;;
  *) say "FAIL step 4: the kit does not pick tmux -L $OWN. Stopped before fleet restore."
     say "Fix that, then run: fleet restore"; exit 1 ;;
esac

say "== step 5: fleet restore"
rrc=0; ${RESTORE_IN[@]+"${RESTORE_IN[@]}"} "$FLEET" restore || rrc=$?

say ""
say "== step 7: verify"
s=$(kit tmux-socket 2>&1) || true
case $s in "tmux socket: tmux -L $OWN (session $SESS, its own socket)"*) v=1 ;; *) v=0 ;; esac
check socket "$v" "$s"
if has_old; then v=0; else v=1; fi
check old-gone "$v" "tmux -L default holds session $SESS: $([ "$v" = 1 ] && echo no || echo yes)"
check restore "$([ "$rrc" = 0 ] && echo 1 || echo 0)" "fleet restore exit $rrc"
check_doctor
say ""
lrc=0; show_ls || lrc=$?
check ls "$([ "$lrc" = 0 ] && echo 1 || echo 0)" "fleet ls exit $lrc"

# --- the phone attach line names the server, so a saved one no longer finds the fleet ----------------------------------
if [ -f "$STATE/remote.json" ]; then
  say ""
  say "== fleet remote: the attach line changed"
  if line=$(kit remote attach-line 2>&1); then
    say "$line"
    say "Replace the attach command saved in your phone's terminal app (Blink, Termius) with the line above: it now names"
    say "tmux -L $OWN, and the old one no longer finds the fleet. The ssh key stays the same, no new key needed."
  else
    say "FAIL remote: fleet remote attach-line did not run: $line"
    fails=$((fails + 1))
  fi
fi

say ""
if [ "$fails" = 0 ]; then say "DONE the fleet is on tmux -L $OWN. Attach: fleet attach   (a bare tmux attach no longer finds it)"
else say "DONE WITH $fails FAIL line(s). fleet restore is safe to rerun. Attach: fleet attach"
fi
say "Log: $LOG"
[ "$fails" = 0 ]
