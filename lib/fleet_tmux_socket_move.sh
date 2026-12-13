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
set -uo pipefail

YES=0
while [ $# -gt 0 ]; do
  case $1 in
    --yes|-y) YES=1; shift ;;
    *) printf 'usage: fleet tmux-socket move --apply [--yes]\n' >&2; exit 2 ;;
  esac
done

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
FLEET=${FLEET_TMUX_SOCKET_MOVE_FLEET:-$ROOT/bin/fleet}
OWN=${FLEET_TMUX_SOCKET_NAME:-fleet}
SESS=${FLEET_TMUX_SESSION:-fleet}
STATE=${FLEET_STATE:-${XDG_STATE_HOME:-$HOME/.local/state}/fleet}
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
  comm=$(ps -o comm= -p "$pid" 2>/dev/null | sed 's/^ *//') || break
  case ${comm##*/} in tmux|tmux:*) inside+=("an ancestor process ($pid) is tmux"); break ;; esac
  pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ') || break
done
if [ "${#inside[@]}" -gt 0 ]; then
  say "REFUSED: this shell runs inside tmux or a fleet lane:" >&2
  for r in "${inside[@]}"; do say "  - $r" >&2; done
  say "Stopping the old tmux server would kill this shell halfway through the move. Nothing done." >&2
  say "Open a plain terminal tab (no tmux) and run it there: fleet tmux-socket move --apply" >&2
  exit 1
fi

# bin/fleet's resolver already ran and exported the old fleet's pick (FLEET_TMUX_SOCKET empty plus
# FLEET_TMUX_SOCKET_LEGACY=1, lib/fleet_tmux_socket.sh). A step run with those would bring the fleet back on the
# default socket, so every step runs with the pick unset and the kit decides it afresh.
unset FLEET_TMUX_SOCKET FLEET_TMUX_SOCKET_LEGACY FLEET_TMUX_SOCKET_SPLIT
kit() { "$FLEET" "$@"; }
command -v jq >/dev/null || die "jq is not on PATH"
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
unit_cg() { # the systemd cgroup path of this shell: cgroup v2 (0::) or the v1 name=systemd line; empty when none
  [ -r /proc/self/cgroup ] || return 0
  sed -n -e 's/^0:://p' -e 's/^[0-9]*:name=systemd://p' /proc/self/cgroup 2>/dev/null | head -1
}
cg=
[ "${FLEET_TMUX_SOCKET_MOVE_SCOPE:-auto}" = off ] || cg=$(unit_cg)
case ${cg##*/} in
  *.service)
    case $cg in */user@*.service/*) scope_mgr=--user ;; *) scope_mgr=--system ;; esac
    say "This runs inside the systemd unit ${cg##*/} ($cg). A tmux server started here would die with the unit,"
    say "so step 5 runs in its own scope: systemd-run $scope_mgr --scope (issue #721)."
    command -v systemd-run >/dev/null || die "inside the unit ${cg##*/} but systemd-run is not on PATH, so the new server would die with the unit. Nothing done. Run the move from a login shell or ssh session. When this unit outlives the move (a shell's own long-lived unit, or one run with -p KillMode=process), FLEET_TMUX_SOCKET_MOVE_SCOPE=off is enough"
    probe=$(systemd-run "$scope_mgr" --scope --quiet true 2>&1) \
      || die "inside the unit ${cg##*/} and systemd-run $scope_mgr --scope fails ($probe), so the new server would die with the unit. Nothing done. Run the move from a login shell or ssh session. When this unit outlives the move (a shell's own long-lived unit, or one run with -p KillMode=process), FLEET_TMUX_SOCKET_MOVE_SCOPE=off is enough"
    RESTORE_IN=(systemd-run "$scope_mgr" --scope --quiet --description "fleet tmux server (tmux -L $OWN), started by fleet tmux-socket move --apply")
    ;;
esac

show_ls() { # fleet ls cut to the lanes with a live pane (the full roster is long); 1 when fleet ls fails
  local out rc=0 alive
  out=$(kit ls 2>&1) || rc=$?
  alive=$(printf '%s\n' "$out" | grep -E ' alive( |$)' || true)
  printf '%s\n' "${alive:-(no lane has a live pane)}"
  say "($(printf '%s\n' "$out" | grep -c .) lines from fleet ls, $(printf '%s' "$alive" | grep -c .) with a live pane; exit $rc)"
  return "$rc"
}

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
fails=0
check() { # label verdict detail
  if [ "$2" = 1 ]; then say "PASS $1: $3"; else say "FAIL $1: $3"; fails=$((fails + 1)); fi
}
s=$(kit tmux-socket 2>&1) || true
case $s in "tmux socket: tmux -L $OWN (session $SESS, its own socket)"*) v=1 ;; *) v=0 ;; esac
check socket "$v" "$s"
if has_old; then v=0; else v=1; fi
check old-gone "$v" "tmux -L default holds session $SESS: $([ "$v" = 1 ] && echo no || echo yes)"
check restore "$([ "$rrc" = 0 ] && echo 1 || echo 0)" "fleet restore exit $rrc"
dj=$(kit doctor install --json 2>/dev/null) || true
bad=$(printf '%s' "$dj" | jq -r '[.items[]? | select(.kind == "tmux-socket" and .verdict != "ok") | "\(.name): \(.verdict)"] | join("; ")' 2>/dev/null) || bad="could not parse doctor output"
n=$(printf '%s' "$dj" | jq -r '[.items[]? | select(.kind == "tmux-socket")] | length' 2>/dev/null) || n=0
if [ -z "$bad" ] && [ "${n:-0}" -gt 0 ]; then check doctor 1 "$n tmux-socket items ok"
else check doctor 0 "${bad:-no tmux-socket items}"
fi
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
