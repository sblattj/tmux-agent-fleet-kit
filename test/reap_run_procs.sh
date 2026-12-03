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
  kill -TERM $pids 2>/dev/null
  # bounded poll (up to 1 s, as the fixed sleep was) for the TERMed processes to go, then KILL what is left
  i=0
  while [ $i -lt 10 ]; do
    pids=$(run_procs "$@")
    [ -n "$pids" ] || return 0
    sleep 0.1; i=$((i + 1))
  done
  pids=$(run_procs "$@")
  [ -n "$pids" ] && kill -KILL $pids 2>/dev/null
  return 0
}

# kill_own_tmux SOCKET...  (#305) kill each of this test's OWN private tmux servers (`tmux -L SOCKET`), through the
# `tmux` on PATH so the fleet's tmux guard still has its say, and prove each one is gone: its server pid is polled for
# up to OWN_TMUX_WAIT seconds (default 5). A server that is still alive (a refused or failed kill-server) prints one
#   LEAK tmux -L SOCKET (pid N) is still running after kill-server: <the kill's stderr>
# line on stderr and makes the call return 1, so a cleanup trap can fail the test instead of leaking silently:
#   cleanup() { local rc=$?; kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1; ...; exit "$rc"; }
# No server on SOCKET is fine (returns 0). Never falls back to a pid kill, a full-path tmux or FLEET_TMUX_GUARD=0:
# a refusal must fail the test, not be bypassed.
kill_own_tmux() {
  local s pid err rc=0 i
  for s in "$@"; do
    [ -n "$s" ] || continue
    pid=$(tmux -L "$s" list-sessions -F '#{pid}' 2>/dev/null | head -1)
    err=$(tmux -L "$s" kill-server 2>&1 >/dev/null)
    i=0
    while { { [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; } || tmux -L "$s" list-sessions >/dev/null 2>&1; } \
          && [ "$i" -lt $(( ${OWN_TMUX_WAIT:-5} * 10 )) ]; do
      sleep 0.1; i=$((i + 1))
    done
    if { [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; } || tmux -L "$s" list-sessions >/dev/null 2>&1; then
      printf 'LEAK tmux -L %s (pid %s) is still running after kill-server: %s\n' "$s" "${pid:-?}" "${err:-no error}" >&2
      rc=1
    fi
  done
  return "$rc"
}
