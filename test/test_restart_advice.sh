#!/usr/bin/env bash
# fleet restart (issue #404) on a scratch fleet: each piece of advice it prints is followed and works. Exit 1 on any FAIL.
# own-tmux: restart_common.sh tears down through kill_own_tmux; the kill-server here is the command under test, on its socket
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
P=RSV  # this file's lane names: the test files run at the same time
. "$HERE/restart_common.sh"

echo "---- something else started a server first: the advice fits what runs in it, and following it works"
L="foreign server"; bg start restart; tm -f /dev/null new-session -d -s stray 'tail -f /dev/null'; s=$(srv); go; eq "$L: exit code" 1 "$RC"
t "$L: it is not ours to stop" said "runs no lane of"; t "$L: says how to end it" said "end it yourself: tmux -S "
rr 1 restart; t "$L: a rerun refuses it, typed word or not" said "not this fleet's to stop"; eq "$L: nothing of it was touched" "$s stray" "$(srv) $(tm list-sessions -F '#{session_name}')"
end=$(sed -n 's/.*end it yourself: \(tmux -S .* kill-server\)\. Then run.*/\1/p' "$T/o" | head -1)
eq "$L: the command names this fleet's socket" "tmux -S $(tm display-message -p '#{socket_path}') kill-server" "$end"
case "$end" in *"/$FLEET_TMUX_SOCKET kill-server") bash -c "$end";; esac
rr 0 ""; good
L="early lane"; bg start restart; 
tm -f /dev/null new-session -d -s stray "bash -c 'while :; do sleep 1; done' $FLEET_STATE/launch/EARLY.sh"; s=$(srv); go; eq "$L: exit code" 1 "$RC"
t "$L: the advice" said "it asks for the typed word, then replaces that one"
rr 1 ""; t "$L: the rerun asks for the typed word" said "not confirmed"; eq "$L: still there" "$s" "$(srv)"
rr 0 restart; t "$L: it is replaced" test "$(srv)" != "$s"; good

echo "---- --fresh, a shared pane id, and a repeat of a finished restart"
L=fresh; bg restore restart; kill -TERM "$BG"; go; s=$(srv); rr 0 restart --fresh; t "$L: another new server" test "$(srv)" != "$s"; good
L=repeat; s=$(srv); rr 1 ""; t "$L: a finished one starts over, with the typed word" said "not confirmed"; rr 0 restart; t "$L: another new server" test "$(srv)" != "$s"; good

echo; [ "$FAILS" = 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
