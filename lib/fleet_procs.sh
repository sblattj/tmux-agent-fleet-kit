# Sourced by bin/fleet (stop) and bin/fleet-lifecycle (park): a lane's own process tree, recorded before its pane is
# closed, and the end of whatever outlives the pane. Only recorded pids that are still the same process are ever
# signalled, never a process found by name. A CLI can start commands in their own process group (OpenCode does), so
# closing the pane does not reach them, and once their parent is gone nothing ties them to the lane any more (#479).
live_pane_pid() { # pane -> the pid of its process, nothing once that has exited. With remain-on-exit tmux keeps the pane and
  # still reports the old pid, which can be any process by now. Dead flag and pid come from one answer. Uses the caller's tm
  local dead pid
  read -r dead pid <<< "$(tm display-message -p -t "$1" 'dead=#{pane_dead} #{pane_pid}' 2>/dev/null || true)"
  [ "$dead" != dead=0 ] || printf '%s\n' "$pid"
}
proc_id() { # pid -> "start time<TAB>args" while it runs, nothing once it has exited (a zombie has)
  local stat a b c d e args
  read -r stat a b c d e args <<< "$(LC_ALL=C ps -p "$1" -o stat= -o lstart= -o args= 2>/dev/null || true)"
  case $stat in ''|Z*) ;; *) printf '%s\t%s\n' "$a $b $c $d $e" "$args" ;; esac
}
# awk program for stop_procs and grow_procs, over "pid ppid pgid" lines; skip is a list of pids. grow() adds to out[] the
# children of what is in it, and the members of a group that one of them leads: a step whose parent has exited (a double
# fork, `( cmd & )`, a daemon) has no parent in the lane any more, but keeps its group. A group counts only while its
# leader runs and is in out[], so its id can't be another process's; never when that leader is in weak (a recorded pid
# matched by its command line alone, which can be another process with the same command line) or descends from one of
# those (its children are not known to be the lane's either, so no group they lead is grown); and never the group of a
# skipped pid (this park, its caller, a kept side run). A group whose leader has exited, and a step in a new session
# (setsid), are not found (#479). grow(1) prints each pid it adds, with " weak" after one that is below a weak pid.
PROC_TREE_AWK='
  BEGIN { n = split(skip, a, " "); for (i = 1; i <= n; i++) no[a[i]] = 1
          n = split(weak, a, " "); for (i = 1; i <= n; i++) { ours[a[i]] = 1; low[a[i]] = 1 } }
  { par[$1] = $2; grp[$1] = $3 }
  function grow(say,    n, c) {
    for (c in no) if (c in grp) ours[grp[c]] = 1
    n = 1
    while (n) {
      n = 0
      for (c in par) if (!(c in out) && !(c in no) && ((par[c] in out) || (grp[c] in out && grp[c] in par && !(grp[c] in ours)))) {
        out[c] = 1; n = 1
        if (par[c] in low) { low[c] = 1; ours[c] = 1 }  # below a weak pid: weak too
        if (say) print c ((c in low) ? " weak" : "")
      }
    }
  }'
stop_procs() { # pane-pid [roster-pid] [pids to leave out] -> a record, "pid<TAB>start<TAB>args" lines, of the pane process,
  # its descendants and the roster pid
  local root=$1 extra=${2:-} all pids p
  all=$(ps -ax -o pid= -o ppid= -o pgid= 2>/dev/null || true)
  pids=
  if [ -n "$root" ]; then
    pids=$(printf '%s\n' "$all" | awk -v r="$root" -v skip="$$ $PPID ${3:-}" "$PROC_TREE_AWK"'
      END { out[r] = 1; grow(); for (p in out) print p }')
  fi
  case " $(printf '%s ' $pids)" in *" $extra "*) ;; *) [ -z "$extra" ] || pids="$pids $extra" ;; esac
  record_procs $pids
}
record_procs() { # pids... -> their lines for a record
  local p id
  for p in "$@"; do
    [ "$p" -gt 1 ] 2>/dev/null || continue
    id=$(proc_id "$p")
    [ -z "$id" ] || printf '%s\t%s\n' "$p" "$id"
  done
}
kept_sides() { # lane -> the pids that --keep-sides leaves running, on one line
  python3 "${BASH_SOURCE[0]%/*}/fleet_side.py" kept "$1"
}
drop_procs() { # a record, pids -> the record without those pids, each line once
  printf '%s\n' "$1" | awk -F '\t' -v no=" $2 " '$1 != "" && !index(no, " " $1 " ") && !seen[$0]++'
}
same_proc() { # pid start args -> 0 while that pid is the recorded process: the same start time, or the same command line
  # `sh -c "a; b"` can turn into b: the same process with another command line. (Linux can be a second off in a start time.)
  local now
  now=$(proc_id "$1")
  [ -n "$now" ] && { [ "${now%%$'\t'*}" = "$2" ] || [ "${now#*$'\t'}" = "$3" ]; }
}
reap_left() { # a record -> sets $left to the pids that still run, and $weak to those of them whose start time differs
  local p s a now sure=
  left= weak=
  while IFS=$'\t' read -r p s a; do  # same_proc's two rules, with one look at the process
    [ -n "$p" ] && [ -n "$a" ] || continue
    now=$(proc_id "$p")
    [ -n "$now" ] || continue
    if [ "${now%%$'\t'*}" = "$s" ]; then left="$left $p"; sure="$sure $p"
    elif [ "${now#*$'\t'}" = "$a" ]; then left="$left $p"; weak="$weak $p"; fi
  done <<< "$1"
  a=$weak weak=
  for p in $a; do case "$sure " in *" $p "*) ;; *) weak="$weak $p" ;; esac; done  # unless another line of it matched its start time
}
grow_procs() { # a record, pids to leave out -> the record and whatever its running processes have started since. What
  # started below a weak pid is recorded without a start time, so it stays weak (matched by command line only) next time
  local left weak p new=
  reap_left "$1"
  new=$(ps -ax -o pid= -o ppid= -o pgid= 2>/dev/null | awk -v roots="$left" -v weak="$weak" -v skip="$2 $$ $PPID" "$PROC_TREE_AWK"'
    END { n = split(roots, a, " "); for (i = 1; i <= n; i++) if (a[i] in par) out[a[i]] = 1; grow(1) }' || true)
  printf '%s\n' "$1"
  record_procs $(printf '%s\n' "$new" | awk 'NF == 1 { print $1 }')
  record_procs $(printf '%s\n' "$new" | awk '$2 == "weak" { print $1 }') | awk -F '\t' -v OFS='\t' '{ $2 = "-"; print }'
}
end_tree() { # a record, pids to leave out -> ends all of it and what it starts meanwhile (park). FLEET_STOP_WAIT (5 s) to exit
  # on its own, then TERM, then KILL, 2 s each. Sets $procs (the whole record), $ended (signalled) and $left (still running)
  local step end p i sent old weak
  procs=$1; ended=
  for step in WAIT TERM KILL; do
    sent=
    end=$(( $(date +%s) + 2 )); [ "$step" != WAIT ] || end=$(( $(date +%s) + ${FLEET_STOP_WAIT:-5} ))
    while :; do
      procs=$(grow_procs "$procs" "$2"); reap_left "$procs"
      [ -n "$left" ] || return 0
      if [ "$step" != WAIT ]; then
        # Stopped first: a child started between the look and the signal would be orphaned, and can't be traced after that
        for (( i = 0; i < 20; i++ )); do
          old=$left
          for p in $left; do case " $sent " in *" $p "*) ;; *) kill -STOP "$p" 2>/dev/null || true ;; esac; done
          procs=$(grow_procs "$procs" "$2"); reap_left "$procs"
          [ "$left" != "$old" ] || break
        done
        for p in $left; do
          case " $sent " in *" $p "*) continue ;; esac
          sent="$sent $p"
          kill "-$step" "$p" 2>/dev/null || true
          case " $ended " in *" $p "*) ;; *) ended="$ended $p" ;; esac
        done
        for p in $left; do kill -CONT "$p" 2>/dev/null || true; done
      fi
      [ "$(date +%s)" -lt "$end" ] || break
      sleep 0.2
    done
  done
  reap_left "$procs"
}
reap_procs() { # a record -> waits FLEET_STOP_WAIT (5 s), then TERM, then KILL each survivor; prints them
  # Checked every 0.2 s, so a lane that exits on its own (or on TERM) is seen at once instead of on the next second.
  local procs=$1 p s a left= weak= end i termed
  [ -n "$procs" ] || return 0
  end=$(( $(date +%s) + ${FLEET_STOP_WAIT:-5} ))
  while :; do
    reap_left "$procs"
    [ -n "$left" ] && [ "$(date +%s)" -lt "$end" ] || break
    sleep 0.2
  done
  [ -n "$left" ] || return 0
  while IFS=$'\t' read -r p s a; do
    case " $left " in *" $p "*) same_proc "$p" "$s" "$a" && kill -TERM "$p" 2>/dev/null ;; esac; true
  done <<< "$procs"
  termed=$left
  for (( i = 0; i < 10; i++ )); do  # up to 2 s for TERM to land, then KILL whoever is left
    sleep 0.2
    reap_left "$procs"; [ -n "$left" ] || break
  done
  left=$termed
  while IFS=$'\t' read -r p s a; do
    case " $left " in *" $p "*) same_proc "$p" "$s" "$a" && kill -KILL "$p" 2>/dev/null ;; esac; true
  done <<< "$procs"
  printf '%s' "${left# }"
}
