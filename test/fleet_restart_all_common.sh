# Shared setup of the test_fleet_restart_all*.sh files (issue #1063): a throwaway fleet on a private tmux server, temp
# FLEET_STATE, FLEET_CLAUDE_HOME and HOME, a stub claude, and the helpers each part uses. Sourced, never run on its own; the
# parts run side by side. launch_fleet LANE... launches the desks, the lanes both parts need and LANE...
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$HERE/lane_env.py"; then  # issue #999: the calls here play the human
  FLEET_TEST_AS_PERSON=1 exec python3 "$HERE/fleet_as.py" human -- bash "$HERE/$(basename "$0")" "$@"
fi
FLEET=$(cd "$(dirname "${RESTART_TEST_FLEET:-$HERE/../bin/fleet}")" && pwd -P)/fleet
WAIT=${RESTART_TEST_WAIT:-90}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE CODEX_THREAD_ID CODEX_SESSION_ID
. "$HERE/no_host_roles.sh"
. "$HERE/no_host_tick.sh"
T=$(mktemp -d "${TMPDIR:-/tmp}/rollall.XXXXXX") && T=$(cd "$T" && pwd -P) && [ -n "$T" ] || exit 1
no_host_tick "$T"
export FLEET_TMUX_SOCKET=rollall-$$ FLEET_TMUX_SESSION=rol FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_PAUSE_GAP=0.1 FLEET_PAUSE_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0 FLEET_RESTART_SETTLE=20 FLEET_RESTART_CALLER_WAIT=1 FLEET_RESTART_DESK_WAIT=30
export FLEET_RESUME_LOAD_WAIT=0 FLEET_RESUME_WAVE_WAIT=3 FLEET_WAKE_QUIET=0 FLEET_DESKS_RESTART_POLL=0.3 FLEET_ROLES_FILE=$T/roles.toml
printf 'desks = ["ROUTE", "DECIDE", "AUTH"]\n' > "$FLEET_ROLES_FILE"
case $(cd "$T" && pwd -P):$FLEET_STATE:$HOME in "$T:$T/state:$T/"*) ;; *) echo "FAIL not in the scratch dir: $FLEET_STATE, $HOME"; exit 1 ;; esac
if [ -e "$FLEET_STATE" ]; then echo "FAIL $FLEET_STATE is there already"; exit 1; fi
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$FLEET_CONFIG_DIR" "$W" "$T/bin"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$? p
  p=$(jq -r '.runner.pid // empty' "$FLEET_STATE/restart/rolling.json" 2>/dev/null)  # a run that ROUTE started goes on by itself
  [ -z "$p" ] || kill -KILL "$p" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); return 1; }
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (expected '$2', got '$3')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 ('$3' in: $2)" ;; *) pass "$1" ;; esac; }
run() { out=$("$@" 2>&1); rc=$?; }
said() { printf '    %s\n' "$out"; }
waitfor() { local end=$(($(date +%s) + WAIT)); while ! "$@" >/dev/null 2>&1; do [ "$(date +%s)" -lt "$end" ] || return 1; sleep 0.2; done; }
waitrun() { local WAIT=$((WAIT * 4)); waitfor "$@"; }  # a whole run: ten starts, one after the other, on a busy machine

# stub claude: its session file says idle; typed/<lane>.starts has a line per start: session, pid, the first prompt
cat > "$T/bin/claude" <<STUB
#!/usr/bin/env bash
[ "\${1:-}" != auth ] || exit 0
n=; s=; prev=; last=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; last=\$a; done
mkdir -p "$T/typed"
printf '{"sessionId":"%s","pid":%s,"status":"idle","statusUpdatedAt":%s000}\n' "\$s" "\$\$" "\$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf %s "\$\$" > "$T/typed/\$n.pid"
echo "\$n" >> "$T/typed/order"
echo "\$s \$\$ \$(printf %s "\$last" | tr '\n' ' ' | cut -c1-200)" >> "$T/typed/\$n.starts"
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do printf '%s\n' "\$l" >> "$T/typed/\$n"; done
STUB
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
# jq arguments, the filter last: a change of the roster under the kit's own lock, so that no write of the kit is lost or undoes it
cat > "$T/bin/edit" <<STUB
#!/usr/bin/env bash
STATE=$FLEET_STATE ROSTER=$FLEET_STATE/roster.json
die() { echo "FAIL \$*" >&2; exit 1; }
. "$(dirname "$FLEET")/../lib/fleet_roster.sh"
roster_update "\$@"
STUB
chmod +x "$T/bin/edit"
R=$FLEET_STATE/roster.json
ROLL=$FLEET_STATE/restart/rolling.json
field() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
edit() { "$T/bin/edit" "$@"; }
turn() { local f; f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/typed/$1.pid").json; jq -c --arg s "$2" '.status = $s' "$f" > "$f.t" && mv "$f.t" "$f"; }
starts() { if [ -f "$T/typed/$1.starts" ]; then wc -l < "$T/typed/$1.starts" | tr -d ' '; else echo 0; fi; }
lines() { if [ -f "$FLEET_STATE/inbox/$1.jsonl" ]; then grep -c -- "$2" "$FLEET_STATE/inbox/$1.jsonl"; else echo 0; fi; }
state() { jq -r --arg n "$1" '.lanes[$n].state // "-"' "$ROLL"; }
up() { local p; p=$(field "$1" pane); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
down() { ! up "$1"; }
talk() { # lane goal(none|active): a transcript, so its session can be resumed
  local f=$FLEET_CLAUDE_HOME/projects/slug/$(field "$1" session_id).jsonl
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"x"}}\n' > "$f"
  [ "$2" = none ] || printf '{"type":"user","timestamp":"2026-12-01T10:00:01Z","message":{"role":"user","content":"<local-command-stdout>Goal set: work the goal file</local-command-stdout>"}}\n' >> "$f"
}
one_session() { eq "$1 kept its session over $(starts "$1") starts" 1 "$(awk '{print $1}' "$T/typed/$1.starts" | sort -u | wc -l | tr -d ' ')"; }
count() { local n o=; for n in "$@"; do o="$o$(starts "$n") "; done; echo "$o"; }

# ---- the fleet
DESKS="ROUTE DECIDE AUTH"
OK="ACT WAITG ONE TWO"
LEFT="BUSY BGC TYPED"
launch_fleet() {
  local n
  OTHER=$*
  run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up" 0 "$rc" || said
  printf 'work on it\n' > "$T/prompt.txt"
  printf '/goal Work the living goal file %s. Read it before every action; the file wins, or stop after 5 turns.\n' "$T/g.json" > "$T/cond.txt"
  for n in $OK $LEFT $OTHER; do
    if [ "$n" = ACT ] || [ "$n" = WAITG ]; then run "$FLEET" launch --no-proof --dir "$W" "$n" goal "$T/cond.txt"
    else run "$FLEET" launch --no-proof --dir "$W" "$n" prompt "$T/prompt.txt"; fi
    eq "launch $n" 0 "$rc" || said
  done
  for n in $DESKS $OK $LEFT $OTHER; do t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"; talk "$n" none; done
  mkdir -p "$FLEET_STATE/goal-wait"
  printf '{"lane":"WAITG","goal":"%s","calls":["R1"],"at":"2026-12-01T10:00:00Z","holds":{"R1":"PUBLISH GO"}}\n' "$T/g.json" > "$FLEET_STATE/goal-wait/WAITG.json"
  tm new-session -d -s "$FLEET_TMUX_SESSION-bg" 'exec sleep 3000'  # where fleet schedule lives
  bg0=$(tm list-panes -s -t "=$FLEET_TMUX_SESSION-bg" -F '#{pane_pid} #{pane_dead}')
  has "control: the schedule's session runs" "$bg0" " 0"
}
