# Sourced by bin/fleet (stop) and bin/fleet-lifecycle (park): a lane's own process tree, recorded before its pane is
# closed, and the end of whatever outlives the pane. Only recorded pids that still run the same command line are ever
# signalled, never a process found by name. A CLI can start commands in their own process group (OpenCode does), so
# closing the pane does not reach them, and once their parent is gone nothing ties them to the lane any more (#479).
live_pane_pid() { # pane -> the pid of its process, nothing once that has exited. With remain-on-exit tmux keeps the pane and
  # still reports the old pid, which can be any process by now. Dead flag and pid come from one answer. Uses the caller's tm
  local dead pid
  read -r dead pid <<< "$(tm display-message -p -t "$1" 'dead=#{pane_dead} #{pane_pid}' 2>/dev/null || true)"
  [ "$dead" != dead=0 ] || printf '%s\n' "$pid"
}
stop_procs() { # pane-pid [roster-pid] -> "pid<TAB>args" for the pane process, its descendants and the roster pid
  local root=$1 extra=${2:-} all pids p
  all=$(ps -ax -o pid= -o ppid= 2>/dev/null || true)
  pids=
  if [ -n "$root" ]; then
    pids=$(printf '%s\n' "$all" | awk -v r="$root" '
      { par[$1] = $2 } END { out[r] = 1; n = 1
        while (n) { n = 0; for (c in par) if (!(c in out) && (par[c] in out)) { out[c] = 1; n = 1 } }
        for (p in out) print p }')
  fi
  case " $(printf '%s ' $pids)" in *" $extra "*) ;; *) [ -z "$extra" ] || pids="$pids $extra" ;; esac
  for p in $pids; do
    [ "$p" -gt 1 ] 2>/dev/null || continue
    printf '%s\t%s\n' "$p" "$(ps -p "$p" -o args= 2>/dev/null || true)"
  done
}
same_proc() { # pid args -> 0 while that pid is alive and still runs the same command line
  local now
  kill -0 "$1" 2>/dev/null || return 1
  now=$(ps -p "$1" -o args= 2>/dev/null || true)
  [ -n "$now" ] && [ "$now" = "$2" ]
}
reap_left() { # "pid<TAB>args" lines -> sets $left to the pids still running the same command
  local p a
  left=
  while IFS=$'\t' read -r p a; do [ -n "$p" ] && [ -n "$a" ] && same_proc "$p" "$a" && left="$left $p"; true; done <<< "$1"
}
reap_procs() { # "pid<TAB>args" lines -> waits FLEET_STOP_WAIT (5 s), then TERM, then KILL each survivor; prints them
  # Checked every 0.2 s, so a lane that exits on its own (or on TERM) is seen at once instead of on the next second.
  local procs=$1 p a left= end i termed
  [ -n "$procs" ] || return 0
  end=$(( $(date +%s) + ${FLEET_STOP_WAIT:-5} ))
  while :; do
    reap_left "$procs"
    [ -n "$left" ] && [ "$(date +%s)" -lt "$end" ] || break
    sleep 0.2
  done
  [ -n "$left" ] || return 0
  while IFS=$'\t' read -r p a; do
    case " $left " in *" $p "*) same_proc "$p" "$a" && kill -TERM "$p" 2>/dev/null ;; esac; true
  done <<< "$procs"
  termed=$left
  for (( i = 0; i < 10; i++ )); do  # up to 2 s for TERM to land, then KILL whoever is left
    sleep 0.2
    reap_left "$procs"; [ -n "$left" ] || break
  done
  left=$termed
  while IFS=$'\t' read -r p a; do
    case " $left " in *" $p "*) same_proc "$p" "$a" && kill -KILL "$p" 2>/dev/null ;; esac; true
  done <<< "$procs"
  printf '%s' "${left# }"
}
