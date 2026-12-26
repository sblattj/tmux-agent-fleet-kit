# step_watch.sh: source it in a slow test that runs many bounded or unbounded commands, so a stop says where it was
# (issue #1095). It needs reap_run_procs.sh sourced first, and bash 3.2.
#   step_watch DIR SOCKET LOGDIR   start the watcher, right after the temp dir DIR is made. SOCKET is the test's own tmux
#                                  server, LOGDIR its own logs.
#   step TEXT                      what the test does now; prints `STEP +<secs>s TEXT`
#   step_quiet TEXT                the same without the line
#   step_took TEXT                 prints `TIME <secs>s <test file> TEXT` for the step that ends here; CI's "Slow tests"
#                                  summary lists these lines, for a passing file too
#   step_watch_end                 stop the watcher; the last line of the test's cleanup trap
# One step over STEP_MAX seconds (default 300), or the whole test over STEP_TOTAL (default 870, under run_all.py's 900),
# prints `FAIL STOPPED in step ...`, then the panes of SOCKET, the test's own processes and the last lines of each log,
# all from DIR and SOCKET, and stops the test: its children first, then the shell with TERM, so its cleanup trap runs, and
# KILL when that does not end it within STEP_GRACE seconds (default 20). A child that ignores TERM gets KILL after 5 s.
# A run given a longer limit (run_all.py -t) needs a higher STEP_TOTAL too.
STEP_NAME=$(basename "$0")
STEP_FILE=
STEP_AT=0
step_quiet() { STEP_AT=$SECONDS; [ -z "$STEP_FILE" ] || printf '%s %s\n' "$SECONDS" "$1" > "$STEP_FILE"; }
step() { step_quiet "$1"; echo "STEP +${SECONDS}s $1"; }
step_took() { echo "TIME $((SECONDS - STEP_AT)).0s $STEP_NAME $1"; }
_step_within() { perl -e 'alarm shift; exec @ARGV or exit 127' "$@"; }  # SECS cmd...: no command of the report hangs either
_step_group() { ps -axo pid=,pgid= | awk -v top="$1" '{ g[$1] = $2 } END { for (p in g) if (g[p] == g[top]) print p }' | tr '\n' ' '; }  # PID
_step_kids() { # PID SKIP...: every process under PID, and each orphan of its process group (a child that lost its parent
  # and may still hold the output pipe a `$(...)` waits on), with what is under them. Never one above PID, nor a SKIP:
  # the watcher, and what was in the group before the test
  local top=$1; shift
  ps -axo pid=,ppid=,pgid= | awk -v top="$top" -v skip="$*" '{ kids[$2] = kids[$2] " " $1; pg[$1] = $3; up[$1] = $2 }
    END { n = split(skip, k, " "); for (i = 1; i <= n; i++) no[k[i]] = 1
      for (a = top; (a in up) && !(a in above); a = up[a]) above[a] = 1
      n = 0; q[++n] = top
      for (p in pg) if (pg[p] == pg[top] && pg[up[p]] != pg[top] && !(p in above) && !(p in no)) { q[++n] = p; print p }
      for (i = 1; i <= n; i++) { m = split(kids[q[i]], k, " ")
        for (j = 1; j <= m; j++) if (!(k[j] in no)) { q[++n] = k[j]; print k[j] } } }'
}
_step_report() { # DIR SOCKET LOGDIR PID SKIP
  local p f pids
  echo "---- load: $(uptime | sed 's/.*load/load/')"
  echo "---- panes of the test's own tmux server"
  _step_within 10 tmux -L "$2" list-panes -a -F '#{pane_id} #{window_name} dead=#{pane_dead} pid=#{pane_pid} #{pane_current_command}' 2>&1
  for p in $(_step_within 10 tmux -L "$2" list-panes -a -F '#{pane_id}' 2>/dev/null); do
    echo "-- $p"; _step_within 10 tmux -L "$2" capture-pane -p -t "$p" 2>&1 | grep -v '^ *$' | tail -5
  done
  echo "---- the test's own processes"
  pids=$( { _step_kids "$4" $5; run_procs "$1"; } | sort -un | tr '\n' ',')
  ps -ww -o pid=,ppid=,stat=,etime=,command= -p "${pids%,}" 2>/dev/null | cut -c1-300
  for f in "$3"/*; do [ -f "$f" ] || continue; echo "---- the end of $(basename "$f")"; tail -15 "$f" | cut -c1-300; done
}
_step_watch() { # DIR SOCKET LOGDIR PID BEFORE
  local skip at what now why i kids
  skip="$(sh -c 'echo $PPID') $5"
  while sleep 1; do
    kill -0 "$4" 2>/dev/null || exit 0
    read -r at what 2>/dev/null < "$STEP_FILE" || continue
    now=$SECONDS why=
    [ $((now - at)) -le "${STEP_MAX:-300}" ] || why="this step is over its ${STEP_MAX:-300} s"
    [ "$now" -le "${STEP_TOTAL:-870}" ] || why="the whole test is over its ${STEP_TOTAL:-870} s, $((now - at)) s of them in this step"
    [ -n "$why" ] || continue
    echo "FAIL STOPPED in step '$what' at +${now}s: $why"
    _step_report "$1" "$2" "$3" "$4" "$skip" | sed "s#$1#DIR#g; s#$(cd "$HERE/.." && pwd -P)#KIT#g; s#$(id -un)#USER#g"
    kids=$(_step_kids "$4" $skip)
    kill -TERM "$4" 2>/dev/null
    # the shell takes the TERM only when the command it waits for has ended
    kill -TERM $kids 2>/dev/null
    i=0
    while kill -0 "$4" 2>/dev/null; do
      if [ "$i" -ge "${STEP_GRACE:-20}" ]; then
        echo "FAIL the test did not end on TERM; killed"
        kill -KILL "$4" $(_step_kids "$4" $skip) 2>/dev/null
        kill_own_tmux "$2"; reap_run_procs "$1"; rm -rf "${1:?}"
        break
      fi
      sleep 1; i=$((i + 1))
      [ "$i" != 5 ] || kill -KILL $kids 2>/dev/null  # one that ignores TERM; never what the cleanup started since
    done
    exit 0
  done
}
step_watch() {
  local before; before=$(_step_group $$)
  STEP_FILE=$1/step
  step "start"
  trap 'exit 1' TERM  # a stop still runs the EXIT trap
  ( trap - EXIT TERM; _step_watch "$1" "$2" "$3" $$ "$before" ) &
  STEP_PID=$!
}
step_watch_end() {
  echo "TIME $SECONDS.0s $STEP_NAME total, $(uptime | sed 's/.*load/load/')"
  [ -z "${STEP_PID:-}" ] || { kill "$STEP_PID"; wait "$STEP_PID"; } 2>/dev/null
}
