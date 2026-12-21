#!/usr/bin/env bash
# Issue #1028: `fleet start --at-sign-in`, what the Windows start at sign-in runs. After a restart (the tmux server is
# gone) it brings back each desk that should run, on its own session, and nothing a person stopped or switched off;
# opens no Claude for a sign-in; starts nothing on a fleet that never ran; and stays until the fleet is down, which is
# what keeps WSL 2 awake. Real desks up on a private tmux server with a stub claude. test_start_at_sign_in_relay.py has
# the relay. SIGN_IN_TEST_KIT runs another tree. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${SIGN_IN_TEST_KIT:-$HERE/..}/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/sgnin.XXXXXX")
. "$HERE/no_host_tick.sh"; no_host_tick "$T"
export FLEET_TMUX_SOCKET=sgnin-$$ FLEET_TMUX_SESSION=sgn FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy FLEET_CONFIG_DIR=$T/cfg FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1
export FLEET_SIGN_IN_POLL=0.2 FLEET_SIGN_IN_RETRY=0.2 FLEET_SIGN_IN_NET_URL=file:///dev/null
export HOME=$T/home  # it writes a Claude settings file there
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_DIR CLAUDE_CONFIG_DIR
W=$T/work; mkdir -p "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR" "$HOME/.claude"
. "$HERE/reap_run_procs.sh"
PIDS=
cleanup() { local rc=$? p; for p in $PIDS; do kill "$p" 2>/dev/null; done
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1; reap_run_procs "$T"; rm -rf "${T:?}"; exit "$rc"; }
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
fails=0
t() { local l=$1; shift; if "$@"; then echo "PASS $l"; else echo "FAIL $l"; fails=$((fails + 1)); fi; }
no() { ! "$@"; }
until_ok() { local n=0; until "$@"; do n=$((n + 1)); [ $n -lt 600 ] || return 1; sleep 0.1; done; }

cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
[ "\${1:-}" != auth ] || { [ -e "$T/signed" ]; exit; }
n=; prev=; for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
printf '%s ' "\$@" >> "$T/argv.\${n:-person}"; echo >> "$T/argv.\${n:-person}"
printf '> '; sleep 600
EOS
chmod +x "$T/bin/claude"; export FLEET_CLAUDE_BIN=$T/bin/claude
touch "$T/signed"; echo '{"skipDangerousModePermissionPrompt": true}' > "$HOME/.claude/settings.json"
R=$FLEET_STATE/roster.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
up() { local p; p=$(rget "$1" pane); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
starts() { cat "$T"/argv.* 2>/dev/null | wc -l | tr -d ' '; }
begin() { FLEET_SCHEDULE_SPAWN=1 "$FLEET" start --at-sign-in --no-proof > "$T/out" 2>&1 < /dev/null & BG=$!; PIDS="$PIDS $BG"; }
gone() { ! kill -0 "$1" 2>/dev/null; }

# ---- a fleet that never ran
begin; t "a fleet that never started: it ends" until_ok gone "$BG"
wait "$BG"; t "with exit 0" test $? = 0
t "and starts nothing" test "$(starts):$(tm list-sessions 2>/dev/null)" = 0:

# ---- the fleet runs, one desk is stopped, one switched off, then the computer restarts
"$FLEET" desks up --no-proof --dir "$W" > "$T/setup" 2>&1 || { echo "FAIL setup: desks up"; cat "$T/setup"; exit 1; }
for n in ROUTE DECIDE AUTH OUTBOX; do
  printf '{"type":"user","timestamp":"2026-11-30T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$n" session_id).jsonl"
done
"$FLEET" stop OUTBOX > "$T/stop" 2>&1; "$FLEET" desks off AUTH --no-compact > "$T/off" 2>&1
t "control: ROUTE and DECIDE run before the restart" bash -c "$(declare -f up rget tm); R=$R; up ROUTE && up DECIDE"
t "control: OUTBOX and AUTH do not" bash -c "$(declare -f up rget tm); R=$R; ! up OUTBOX && ! up AUTH"
"$FLEET" schedule stop > "$T/sched" 2>&1
RS=$(rget ROUTE session_id)
tm kill-server; until_ok no tm list-sessions 2>/dev/null
rm -f "$T"/argv.*

rm -f "$T/signed"; begin
t "Claude is signed out: it ends and opens nothing" until_ok gone "$BG"
t "no desk and no Claude was started" test "$(starts)" = 0
t "and the log says why" grep -qs "not signed in" "$FLEET_STATE/log/start-at-sign-in.log"
touch "$T/signed"

begin
t "after the restart ROUTE comes back" until_ok up ROUTE
t "and DECIDE" until_ok up DECIDE
t "ROUTE on its own session" grep -qs -- "--resume $RS" "$T/argv.ROUTE"
t "it says the desks are up" until_ok grep -qs "desks are up" "$FLEET_STATE/log/start-at-sign-in.log"
t "the desk a person stopped stays stopped" test ! -e "$T/argv.OUTBOX"
t "the desk a person switched off stays off" test ! -e "$T/argv.AUTH"
t "a schedule a person stopped stays stopped" bash -c 'until grep -qs "schedule: " "$1"; do sleep 0.1; done; grep -q "schedule: stopped" "$1" && [ -e "$2/schedule/hold" ]' _ "$FLEET_STATE/log/start-at-sign-in.log" "$FLEET_STATE"
t "it stays while the fleet runs" kill -0 "$BG"
n=$(starts); B1=$BG
begin
t "a second one starts no desk again" bash -c 'sleep 1; [ "$1" = "$(cat "$2"/argv.* | wc -l | tr -d " ")" ]' _ "$n" "$T"
tm kill-server
t "it ends when the fleet is down, so WSL can sleep" until_ok gone "$B1"
t "and so does the second" until_ok gone "$BG"

[ "$fails" = 0 ] && echo "ALL PASS" || { cat "$FLEET_STATE/log/start-at-sign-in.log" 2>/dev/null; echo "$fails FAILED"; exit 1; }
