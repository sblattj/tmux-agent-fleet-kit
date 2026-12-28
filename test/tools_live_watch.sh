#!/usr/bin/env bash
# tools_live_watch.sh PID T LIMIT: started by test_tools_live.sh. When PID is gone and its folder T is still there, or after
# LIMIT seconds, it ends that run's own tmux server and processes and deletes T with the login copy in it.
set -u
PID=$1 T=$2 LIMIT=$3
case $T in /tmp/toolslive.*|/private/tmp/toolslive.*) ;; *) exit 2 ;; esac
. "$(dirname "$0")/reap_run_procs.sh"
end=$(( $(date +%s) + LIMIT ))
while kill -0 "$PID" 2>/dev/null && [ -d "$T" ] && [ "$(date +%s)" -lt "$end" ]; do
  sleep 1
  [ ! -f "$T/look" ] || bash "$T/look" >> "$T/panes.seen" 2>/dev/null  # was a pane of this run on another server?
done
[ -d "$T" ] || exit 0
kill -TERM "$PID" 2>/dev/null  # out of time: its own cleanup first, which also checks the real homes
for _ in $(seq 60); do kill -0 "$PID" 2>/dev/null || break; sleep 1; done
[ -d "$T" ] || exit 0
kill -KILL "$PID" 2>/dev/null
rm -f "$T/nohost-home/.claude/.credentials.json" "$T/codex/auth.json"  # the logins first, whatever happens next
reap_run_procs "$T"  # before the server: the driver would start lanes again
kill_own_tmux "$FLEET_TMUX_SOCKET"
reap_run_procs "$T"
for _ in $(seq 20); do
  rm -rf "${T:?}" 2>/dev/null; [ -e "$T" ] || { sleep 1; [ -e "$T" ] || break; }
  reap_run_procs "$T"; sleep 0.5
done
