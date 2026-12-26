# fleet_stale_lock.sh: who holds a lock that names its holder's pid, and taking over one that nobody holds. Sourced by
# lib/fleet_desks_lock.sh, bin/fleet and bin/fleet-desks-restart.
#
# A pid that runs is not enough: after a power cut a lock stays behind and its number can be a later program's. So the
# holder's command must be the one that takes this lock. Judging a lock stale and removing it are two steps, and a second
# waiter between them would remove the lock the first one just took: only the shell that holds the kernel lock on a file
# beside it does both.

lock_pid_runs() { # pid glob -> 0 when pid lives and its command matches; a command ps can't tell counts as a match
  local cmd
  case $1 in ''|*[!0-9]*|0|1) return 1 ;; esac
  kill -0 "$1" 2>/dev/null || return 1
  cmd=$(ps -ww -o command= -p "$1" 2>/dev/null || true)
  # shellcheck disable=SC2254  # a glob on purpose
  case $cmd in '') kill -0 "$1" 2>/dev/null ;; $2) return 0 ;; *) return 1 ;; esac
}

stale_lock_alone() { # open fd -> 0 once this process alone judges and removes; the kernel lets go when the fd closes
  python3 -c 'import fcntl, signal, sys; signal.alarm(20); fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)' "$1" 2>/dev/null
}

dir_lock_held() { # dir glob grace -> 0 and the holder's pid when it is held; "starting" for one with no pid yet, under grace s old
  local pid age
  [ -d "$1" ] || return 1
  pid=$(cat "$1/pid" 2>/dev/null || true)
  if [ -n "$pid" ]; then lock_pid_runs "$pid" "$2" || return 1; printf '%s' "$pid"; return 0; fi
  age=$(python3 -c 'import os,sys,time; print(int(time.time()-os.stat(sys.argv[1]).st_mtime))' "$1" 2>/dev/null || echo 0)
  [ "$age" -lt "$3" ] || return 1
  printf starting
}

dir_lock_take() { # dir glob grace -> 0 when taken (the caller writes dir/pid); else 1 and who holds it, as above
  (
    stale_lock_alone 9 || { printf 'another start'; exit 1; }
    ! mkdir "$1" 2>/dev/null || exit 0  # in here too: outside, a new holder could take it between the judging and the rm below
    ! dir_lock_held "$1" "$2" "$3" || exit 1
    rm -rf "${1:?}"
    mkdir "$1" 2>/dev/null || { printf 'another start'; exit 1; }
  ) 9>> "${1%/*}/.take.${1##*/}"
}

dir_lock_named() { # what a refused dir_lock_take printed -> 0 when that names a holder, 1 when the lock could not be taken at all
  case $1 in starting|[1-9]*) return 0 ;; *) return 1 ;; esac
}
