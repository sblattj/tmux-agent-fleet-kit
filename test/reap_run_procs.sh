# Sourced by every test that launches lanes on a private tmux server (#100, #110). Killing the tmux server is not
# enough: lane wrappers (launch/<name>.sh) outlive its SIGHUP since v0.23.0, and a stub CLI under one reads EOF and
# then sleeps 300 s. Left running they pile up and fail the next run's resume checks.
#   run_procs DIR...       every process whose command line names DIR/ (a run's temp dir), plus all descendants,
#                          never this shell
#   reap_run_procs DIR...  TERM them, poll up to a second, KILL what is left; always returns 0
run_procs() {
  # one ps snapshot, matched and walked in awk (issue #290: a pgrep per pid took seconds on a busy box). The dirs go to
  # awk through the environment, never argv, so awk and ps never match themselves; pgrep -f matched argv the same way.
  ps -axww -o pid=,ppid=,command= 2>/dev/null | RUN_PROCS_DIRS=$(printf '%s\n' "$@") RUN_PROCS_SELF=$$ awk '
    BEGIN { n = split(ENVIRON["RUN_PROCS_DIRS"], dirs, "\n"); self = ENVIRON["RUN_PROCS_SELF"] }
    { pid = $1; ppid = $2; cmd = $0; sub(/^[ \t]*[0-9]+[ \t]+[0-9]+[ \t]?/, "", cmd)
      parent[pid] = ppid; kids[ppid] = kids[ppid] " " pid
      for (i = 1; i <= n; i++) if (dirs[i] != "" && index(cmd, dirs[i] "/") && pid != self) { hit[pid] = 1; break } }
    END {
      for (p in hit) queue[++q] = p
      for (i = 1; i <= q; i++) {
        p = queue[i]; if (p in seen) continue; seen[p] = 1; print p
        m = split(kids[p], ks, " "); for (j = 1; j <= m; j++) if (ks[j] != "" && !(ks[j] in seen)) queue[++q] = ks[j]
      }
    }' | sort -u
}
reap_run_procs() {
  local pids i
  pids=$(run_procs "$@")
  [ -n "$pids" ] || return 0
  kill -TERM $pids 2>/dev/null || true  # #823: a pid gone already is the goal, and callers run under set -e
  # bounded poll (up to 1 s, as the fixed sleep was) for the TERMed processes to go, then KILL what is left
  i=0
  while [ $i -lt 10 ]; do
    pids=$(run_procs "$@")
    [ -n "$pids" ] || return 0
    sleep 0.1; i=$((i + 1))
  done
  pids=$(run_procs "$@")
  [ -z "$pids" ] || kill -KILL $pids 2>/dev/null || true
  return 0
}

# kill_own_tmux SOCKET...  (#305) kill each of this test's OWN private tmux servers (`tmux -L SOCKET`), through the
# `tmux` on PATH so the fleet's tmux guard still has its say, and prove each one is gone: for up to OWN_TMUX_WAIT
# seconds (default 5) it polls until the server's pid has exited and no server answers on SOCKET. #640: a server that
# answers there with another pid (a process of the test started a new one on the socket after the kill) is killed the
# same way, by socket, once per new pid, inside the same wait. What is still there prints one line on stderr,
#   LEAK tmux -L SOCKET (pid N) is still running after kill-server: <the kill's stderr>
#   LEAK tmux -L SOCKET: a new server (pid M) answers on the socket after kill-server of pid N (K kill(s) sent): <stderr>
# and makes the call return 1, so a cleanup trap can fail the test instead of leaking silently:
#   cleanup() { local rc=$?; kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1; ...; exit "$rc"; }
# No server on SOCKET is fine (returns 0). Never falls back to a pid kill, a full-path tmux or FLEET_TMUX_GUARD=0:
# a refusal must fail the test, not be bypassed.
_own_tmux_answering() { # SOCKET -> prints the pid of the server answering there (0: it answers without one); 1: none
  local out
  out=$(tmux -L "$1" list-sessions -F '#{pid}' 2>/dev/null) || return 1
  out=${out%%$'\n'*}
  case $out in ''|*[!0-9]*) echo 0 ;; *) echo "$out" ;; esac
}
kill_own_tmux() {
  local s pid now err e killed n i rc=0
  for s in "$@"; do
    [ -n "$s" ] || continue
    pid=$(_own_tmux_answering "$s") || pid=
    err=$(tmux -L "$s" kill-server 2>&1 >/dev/null)
    killed=" ${pid} " n=0; [ -n "$pid" ] && n=1
    i=0
    while [ "$i" -lt $(( ${OWN_TMUX_WAIT:-5} * 10 )) ]; do
      now=$(_own_tmux_answering "$s") || now=
      if ! { [ -n "$pid" ] && [ "$pid" != 0 ] && kill -0 "$pid" 2>/dev/null; } && [ -z "$now" ]; then break; fi
      case $killed in *" $now "*) ;; *) [ -n "$now" ] && {  # a new server on our own socket: kill it by socket too
        e=$(tmux -L "$s" kill-server 2>&1 >/dev/null); [ -n "$e" ] && err="${err:+$err; }$e"
        killed="$killed$now " n=$((n + 1)) i=$((i + 1)); continue; } ;; esac
      sleep 0.1; i=$((i + 1))
    done
    now=$(_own_tmux_answering "$s") || now=
    if [ -n "$pid" ] && [ "$pid" != 0 ] && kill -0 "$pid" 2>/dev/null; then
      printf 'LEAK tmux -L %s (pid %s) is still running after kill-server: %s\n' "$s" "$pid" "${err:-no error}" >&2
      rc=1
    elif [ -n "$now" ]; then
      [ "$now" = 0 ] && now=?
      printf 'LEAK tmux -L %s: a new server (pid %s) answers on the socket after kill-server of pid %s (%s kill(s) sent): %s\n' \
        "$s" "$now" "${pid:-?}" "$n" "${err:-no error}" >&2
      rc=1
    fi
  done
  return "$rc"
}
