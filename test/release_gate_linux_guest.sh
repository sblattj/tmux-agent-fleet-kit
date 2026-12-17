#!/usr/bin/env bash
# release gate guest helper (issue #874): runs as root INSIDE the release gate's OrbStack machine, never on the Mac.
# test/release_gate_linux_leg.sh sends its text with `orb -m MACHINE -u root bash -c TEXT guest COMMAND ARGS`.
#
# Everything a leg starts in the machine lives in one cgroup of its own, /sys/fs/cgroup/tafk-gate-<run>. A test can
# leave its session (setsid, a tmux server) and clear its environment, but it cannot leave the cgroup, and the cgroup
# holds nothing the leg did not start: ending it ends the leg's processes and no others.
# In a machine with no writable cgroup v2, open says SESSION and the leg's steps run as sessions instead, listed in
# /run/tafk-gate-<run>/sids: stop then ends those sessions and everything descended from them. A process that left its
# session and whose parent is gone is out of reach there, which is why the cgroup comes first.
#
#   open RUN               make the leg's cgroup; the last line is CGROUP, or SESSION for the fallback
#   enter RUN CMD [ARG..]  run CMD in it, as a session of its own (CMD must not start another: orb kills the first
#                          process of a step when its client dies, and the fallback finds the rest by this session);
#                          fails once the leg was stopped, since stop removed it
#   stop RUN [DIR]         TERM what is in it, KILL the rest, wait until it is empty, remove it and DIR.
#                          The last line is STOPPED, or "LIVE <n>" and exit 1 when something is still running
#   live BASE              names of the runs still going: something runs in RUN and its run dir BASE/<run> exists
#   reap BASE              stop every one of those, and a run of an older kit by its session id (BASE/<run>/sid)
# Test seams: TAFK_GUEST_CG and TAFK_GUEST_RUN replace /sys/fs/cgroup and /run.
set -u
CG=${TAFK_GUEST_CG:-/sys/fs/cgroup}/tafk-gate-
SS=${TAFK_GUEST_RUN:-/run}/tafk-gate-
members() {  # RUN [PID..]: the pids in it; without a cgroup, also those of PID.. still there and their descendants
  local run=$1; shift
  if [ -d "$CG$run" ]; then cat "$CG$run/cgroup.procs" 2>/dev/null; return; fi
  [ -s "$SS$run/sids" ] || return 0
  # every process of a listed session, and all their descendants; a zombie is already dead
  ps -eo pid=,ppid=,sid=,stat= | awk -v sids="$(tr '\n' ' ' < "$SS$run/sids")" -v pids="$*" '
    BEGIN { n = split(sids, s, " "); for (i = 1; i <= n; i++) want[s[i]] = 1
            n = split(pids, s, " "); for (i = 1; i <= n; i++) seen[s[i]] = 1 }
    { pid[NR] = $1; up[$1] = $2; if (($3 in want) || ($1 in seen)) hit[$1] = 1; if ($4 ~ /^Z/) dead[$1] = 1 }
    END { do { more = 0; for (i = 1; i <= NR; i++) if (!(pid[i] in hit) && (up[pid[i]] in hit)) { hit[pid[i]] = 1; more = 1 } } while (more)
          for (p in hit) if (!(p in dead)) print p }'
}
drained() {  # TENTHS RUN PID...
  local n=$1 i=0; shift
  while [ -n "$(members "$@")" ]; do [ "$i" -lt "$n" ] || return 1; i=$((i + 1)); sleep 0.1; done
}
stop() {
  local pids p
  pids=$(members "$1" | tr '\n' ' ')
  if [ -n "$pids" ]; then
    for p in $pids; do kill -TERM "$p" 2>/dev/null; done
    if ! drained 30 "$1" $pids; then
      if [ -d "$CG$1" ]; then echo 1 > "$CG$1/cgroup.kill"
      else for p in $(members "$1" $pids); do kill -KILL "$p" 2>/dev/null; done; fi
      drained 50 "$1" $pids || return 1
    fi
  fi
  [ ! -d "$CG$1" ] || rmdir "$CG$1" || return 1
  [ ! -d "$SS$1" ] || rm -rf "${SS:?}${1:?}"
}
live() {
  local c
  for c in "$1"/run-*; do
    [ -d "$c" ] && [ -n "$(members "${c##*/}")" ] && echo "${c##*/}"
  done
  return 0
}
cmd=${1:?command}; arg=${2:?run or base}; shift 2
rc=0
case $cmd in
  open)
    if mkdir "$CG$arg" 2>/dev/null && [ -w "$CG$arg/cgroup.procs" ] && [ -w "$CG$arg/cgroup.kill" ]; then echo CGROUP
    else
      [ ! -d "$CG$arg" ] || rmdir "$CG$arg"
      mkdir "$SS$arg" && echo SESSION; rc=$?
    fi ;;
  enter)
    if [ -d "$SS$arg" ]; then
      exec setsid -w bash -c 'echo $$ >> "$0/sids" || exit 125; exec "$@"' "$SS$arg" "$@"
    fi
    echo $$ > "$CG$arg/cgroup.procs" || exit 125
    exec setsid -w "$@" ;;
  stop)
    if stop "$arg"; then
      [ -z "${1:-}" ] || rm -rf "${1:?}"
      echo STOPPED
    else
      echo "LIVE $(members "$arg" | wc -l)"; rc=1
    fi ;;
  live) live "$arg" ;;
  reap)
    for r in $(live "$arg"); do stop "$r" && echo "stopped $r"; done
    for f in "$arg"/run-*/sid; do [ -s "$f" ] && pkill -KILL -s "$(cat "$f")" && echo "stopped $f"; done
    echo REAPED ;;
  *) echo "guest: unknown command $cmd" >&2; rc=2 ;;
esac
sleep 0.5  # orb can drop the tail of the output of a command that exits at once
exit "$rc"
