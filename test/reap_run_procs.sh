# Sourced by every test that launches lanes on a private tmux server (#100, #110). Killing the tmux server is not
# enough: lane wrappers (launch/<name>.sh) outlive its SIGHUP since v0.23.0, and a stub CLI under one reads EOF and
# then sleeps 300 s. Left running they pile up and fail the next run's resume checks.
#   run_procs DIR...       every process whose command line names DIR/ (a run's temp dir), plus all descendants,
#                          never this shell
#   reap_run_procs DIR...  TERM them, wait a second, KILL what is left; always returns 0
run_procs() {
  local all="" d p kids
  for d in "$@"; do
    [ -n "$d" ] || continue
    all="$all $(pgrep -f -- "$d/" 2>/dev/null | grep -vx "$$")"
  done
  for p in $all; do
    kids=$(pgrep -P "$p" 2>/dev/null)
    while [ -n "$kids" ]; do all="$all $kids"; kids=$(for k in $kids; do pgrep -P "$k" 2>/dev/null; done); done
  done
  printf '%s\n' $all | grep . | sort -u
}
reap_run_procs() {
  local pids
  pids=$(run_procs "$@")
  [ -n "$pids" ] || return 0
  kill -TERM $pids 2>/dev/null
  sleep 1
  pids=$(run_procs "$@")
  [ -n "$pids" ] && kill -KILL $pids 2>/dev/null
  return 0
}
