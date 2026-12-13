#!/usr/bin/env bash
# Issue #677: on a tmux server that runs but has no session, desks up read every roster desk as "already live" (tmux
# answers list-panes -a there with "no current target", which the pane owner check took for "can't tell", and can't
# tell counted as live), so it started none. A server with no session has no panes: every desk is down and starts.
# When tmux itself can't answer, desks up says so and stops, never "already live". Real fleet commands on a private
# tmux server with stub CLIs (pane_ownership_common.sh). PANE_OWNER_TEST_KIT runs another tree (the red run).
# Exit 1 on any FAIL.
. "$(dirname "$0")/pane_ownership_common.sh"

own() { tm list-panes -a -F '#{pane_id} #{pane_dead} #{pane_start_command}' 2>/dev/null | grep "^$(rget "$1" pane) 0 " | grep -qF "/launch/$1.sh"; }
npanes() { tm list-panes -a -F x 2>/dev/null | wc -l | tr -d ' '; }
up() { out=$("$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE 2>&1); rc=$?; }
show() { printf '%s\n' "$out" | sed 's/^/    /'; }

# ---- control: a server with a session; desks up starts both, a second run leaves them alone
rm -rf "${FLEET_STATE:?}"; mkdir -p "$FLEET_STATE/inbox"
server
up
t "control: desks up exits 0" test "$rc" -eq 0 || show
for d in ROUTE DECIDE; do t "control: $d is in its own pane" own "$d"; done
up
t "control: a rerun says ROUTE is already live" has "$out" "ROUTE already live" || show

# ---- a server with no session at all, the roster still naming the old panes
kill_own_tmux "$FLEET_TMUX_SOCKET" || exit 1
tm -f /dev/null start-server \; set -s exit-empty off || { echo "FAIL could not start an empty private tmux"; exit 1; }
t "setup: the server answers" tm display-message -p '#{pid}'
eq "setup: the server has no session" "" "$(tm list-sessions -F '#{session_id}' 2>/dev/null)"
t "setup: the roster still records ROUTE's pane" test -n "$(rget ROUTE pane)"
up
t "empty server: desks up exits 0" test "$rc" -eq 0 || show
t "empty server: nothing is called already live" hasnot "$out" "already live" || show
for d in ROUTE DECIDE; do t "empty server: $d is started in its own pane" own "$d"; done
t "empty server: ROUTE reads alive" has "$(lsline ROUTE)" " alive "

# ---- tmux can't answer: desks up says so and stops, launching nothing
real=$(command -v tmux)
mkdir -p "$T/stub"
printf '#!/bin/sh\nfor a in "$@"; do case $a in list-panes|list-sessions) echo "error connecting to /tmp/x (Permission denied)" >&2; exit 1 ;; esac; done\nexec %s "$@"\n' "$real" > "$T/stub/tmux"
chmod +x "$T/stub/tmux"
before=$(npanes)
out=$(PATH="$T/stub:$PATH" "$FLEET" desks up --no-proof --dir "$W" --only ROUTE,DECIDE 2>&1); rc=$?
t "no answer: desks up fails" test "$rc" -ne 0 || show
t "no answer: it says tmux did not answer" has "$out" "did not answer" || show
t "no answer: nothing is called already live" hasnot "$out" "already live" || show
eq "no answer: no pane launched" "$before" "$(npanes)"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
