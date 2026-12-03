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
