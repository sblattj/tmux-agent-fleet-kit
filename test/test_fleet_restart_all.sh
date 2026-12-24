#!/usr/bin/env bash
# Issue #1063: fleet restart --all through the real commands on a throwaway fleet: a private tmux server, temp FLEET_STATE,
# FLEET_CLAUDE_HOME and HOME, a stub claude. RESTART_TEST_FLEET: run against another tree's bin/fleet, for a red run,
# such as a copy with one safety check taken out. Exit 1 on any FAIL.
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
R=$FLEET_STATE/roster.json
ROLL=$FLEET_STATE/restart/rolling.json
field() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
edit() { jq "$@" "$R" > "$R.t" && mv "$R.t" "$R"; }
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
run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up" 0 "$rc" || said
printf 'work on it\n' > "$T/prompt.txt"
printf '/goal Work the living goal file %s. Read it before every action; the file wins, or stop after 5 turns.\n' "$T/g.json" > "$T/cond.txt"
OTHER="PARKD GONEX DESKT SWAPD FAILR"
for n in $OK $LEFT $OTHER; do
  if [ "$n" = ACT ] || [ "$n" = WAITG ]; then run "$FLEET" launch --no-proof --dir "$W" "$n" goal "$T/cond.txt"
  else run "$FLEET" launch --no-proof --dir "$W" "$n" prompt "$T/prompt.txt"; fi
  eq "launch $n" 0 "$rc" || said
done
for n in $DESKS $OK $LEFT $OTHER; do t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"; talk "$n" none; done
talk ACT active
run "$FLEET" park PARKD --no-compact --force; eq "PARKD is parked" parked "$(field PARKD status)"
run "$FLEET" stop GONEX; t "GONEX was stopped by a person" down GONEX
edit '.DESKT.needs = "desktop"'
mkdir -p "$FLEET_STATE/goal-wait"
printf '{"lane":"WAITG","goal":"%s","calls":["R1"],"at":"2026-12-01T10:00:00Z","holds":{"R1":"PUBLISH GO"}}\n' "$T/g.json" > "$FLEET_STATE/goal-wait/WAITG.json"

tm new-session -d -s "$FLEET_TMUX_SESSION-bg" 'exec sleep 3000'  # where fleet schedule lives
bg0=$(tm list-panes -s -t "=$FLEET_TMUX_SESSION-bg" -F '#{pane_pid} #{pane_dead}')
has "control: the schedule's session runs" "$bg0" " 0"

# ---- who may, and the refusals
run "$FLEET" restart; eq "bare restart is usage" 2 "$rc"; has "it names --all" "$out" "--all"
for r in decide worker outbox auth; do
  run env FLEET_ROLE=$r "$FLEET" restart --all --wait 0
  eq "role $r can't" 1 "$rc"; has "role $r hears that ROUTE runs it" "$out" "ROUTE runs it"
done
run env FLEET_ROLE=worker "$FLEET" restart --status; eq "any role may look" 0 "$rc" || said
# the hold counts only a live process that looks like the restart's own runner
python3 -c 'import time; time.sleep(600)' "$T/fleet_tmux_socket_move.sh" --restart & other=$!
mkdir -p "$FLEET_STATE/locks/tmux-restart"; echo "$other" > "$FLEET_STATE/locks/tmux-restart/pid"
run "$FLEET" restart --all; eq "control: refused while the tmux server is being restarted" 1 "$rc"
run "$FLEET" restart --status; eq "a look works then too" 0 "$rc"
kill "$other"; wait "$other" 2>/dev/null; rm -rf "${FLEET_STATE:?}/locks/tmux-restart"
run "$FLEET" pause --wait 0 --no-tell --yes; [ -e "$FLEET_STATE/pause.json" ] || run "$FLEET" pause --wait 0 --no-tell
t "control: the fleet is paused" test -e "$FLEET_STATE/pause.json"
run "$FLEET" restart --all --wait 0 --no-proof
eq "a paused fleet is refused" 1 "$rc"; has "in plain words" "$out" "paused"; t "nothing is written" test ! -e "$ROLL"
run "$FLEET" restart --status; eq "a look works while paused" 0 "$rc"
run "$FLEET" restart; eq "so does the usage" 2 "$rc"
run "$FLEET" resume; eq "resume" 0 "$rc" || said
mkdir -p "$FLEET_STATE/restart"; echo '{}' > "$FLEET_STATE/restart/record.json"
run "$FLEET" restart --all --wait 0 --no-proof; eq "an open computer restart is refused" 1 "$rc"; has "it says so" "$out" "fleet restore"
rm "$FLEET_STATE/restart/record.json"

# ---- one lane of each kind that must be left alone
turn BUSY busy; turn BGC shell
tm send-keys -t "$(field TYPED pane)" -l "half a thought"
t "TYPED has text in its box" waitfor bash -c "tmux -L '$FLEET_TMUX_SOCKET' capture-pane -p -t '$(field TYPED pane)' | grep -q 'half a thought'"
f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/typed/SWAPD.pid").json
jq -c '.sessionId = "0d5cb51d-0000-4000-8000-000000000001"' "$f" > "$f.t" && mv "$f.t" "$f"
edit --argjson p "$(cat "$T/typed/SWAPD.pid")" '.SWAPD.pid = $p'
edit --arg d "$T/nodir" '.FAILR.dir = $d'
ALL="$DESKS $OK $LEFT $OTHER"
s0=$(count $ALL)
facts_of() { "$HERE/../bin/fleet-lifecycle" all-facts "$@" | jq -r '[.[].name] | join(" ")'; }
eq "all-facts reads the lanes it is asked for" "ONE TWO" "$(facts_of --names TWO ONE)"
eq "and another argument is not a lane name" "$(facts_of)" "$(facts_of files)"
run "$FLEET" restart --all --dry-run; eq "dry run" 0 "$rc" || said
eq "it starts nobody" "$s0" "$(count $ALL)"; t "and writes nothing" test ! -e "$ROLL"
has "it names the busy lane" "$out" "BUSY is in the middle of a turn"

run "$FLEET" restart --all --wait 0 --batch 3 --no-proof
eq "one lane did not come back: exit 1" 1 "$rc" || said
for n in $OK $DESKS; do eq "$n started once more" 2 "$(starts "$n")"; one_session "$n"; t "$n runs" up "$n"; done
for n in $LEFT DESKT SWAPD PARKD GONEX; do eq "$n was not touched" 1 "$(starts "$n")"; done
for n in $LEFT DESKT SWAPD; do t "$n still runs" up "$n"; done
eq "PARKD stays parked" parked "$(field PARKD status)"; t "GONEX stays stopped" down GONEX
has "BUSY is named" "$out" "left alone BUSY: BUSY is in the middle of a turn"
has "BGC is named" "$out" "left alone BGC: BGC has a background command running"
has "TYPED is named" "$out" "left alone TYPED: TYPED has text in its input box"
hasnt "the text itself is never shown" "$out" "half a thought"
has "SWAPD is named" "$out" "another session than the roster has"
has "DESKT is named" "$out" "a desktop lane"
has "FAILR is named" "$out" "DID NOT COME BACK FAILR (claude, session $(awk 'NR == 1 {print $1}' "$T/typed/FAILR.starts"))"
eq "FAILR is on the record as down" down "$(state FAILR)"
eq "FAILR keeps its session in the roster" "$(awk 'NR == 1 {print $1}' "$T/typed/FAILR.starts")" "$(field FAILR session_id)"
last=$(tail -n 3 "$T/typed/order" | tr '\n' ' ')
eq "the desks came after the workers, ROUTE last of them" "DECIDE AUTH ROUTE " "$last"
has "the goal that ran gets its first prompt" "$(tail -1 "$T/typed/ACT.starts")" "goal"
hasnt "a lane with nothing to do gets none" "$(tail -1 "$T/typed/ONE.starts")" "work"
hasnt "nor the one whose goal waits" "$(tail -1 "$T/typed/WAITG.starts")" "goal"
t "the goal that waited still waits" test -e "$FLEET_STATE/goal-wait/WAITG.json"
eq "ROUTE hears how it ended, once" 1 "$(lines ROUTE 'fleet restart --all is over')"
t "no pause was made" test ! -e "$FLEET_STATE/pause.json"

# ---- the lane that did not come back: a reopen keeps its conversation, and the next run finds it
edit --arg d "$W" '.FAILR.dir = $d'
for n in $DESKS $OK; do talk "$n" none; done
# a reopen in between that failed too: the row says when, and that its launch never ended
edit '.FAILR += {at: "2026-01-01T00:00:00Z", resumedAt: "2026-01-01T00:00:00Z", launchPending: true}'
run "$FLEET" restart --all --wait 0 --cut BUSY --no-proof
eq "some are left alone: exit 3" 3 "$rc" || said
eq "FAILR is back" back "$(state FAILR)"; one_session FAILR; t "FAILR runs" up FAILR
eq "BUSY was cut, since it was named" 2 "$(starts BUSY)"; one_session BUSY
eq "BUSY hears what was cut" 1 "$(lines BUSY 'your turn was cut')"
eq "BGC, which was not named, was not" 1 "$(starts BGC)"
run "$FLEET" restart --all --wait 0 --cut DECIDE --dry-run; eq "a cut desk in a dry run changes nothing" 0 "$rc"

# ---- the runner dies half way
turn BGC idle
tm send-keys -t "$(field TYPED pane)" C-u; tm send-keys -t "$(field TYPED pane)" Enter
s1=$(count $ALL)
run env FLEET_RESTART_DIE_AFTER=2 "$FLEET" restart --all --wait 0 --batch 2 --no-proof
eq "control: it died" 9 "$rc" || said
dead=$(jq -r '.lanes | to_entries[] | select(.value.state == "down") | .key' "$ROLL")
eq "one lane is on the record as down" 1 "$(echo "$dead" | grep -c .)"; t "and it is down" down "$dead"
run "$FLEET" restart --status; has "status says it is not finished" "$out" "NOT FINISHED"; has "and names the lane" "$out" "$dead"
first=$(jq -r '.lanes | to_entries[] | select(.value.state == "back") | .key' "$ROLL")
sf=$(starts "$first")
run "$FLEET" restart --all --wait 5 --no-proof
eq "the next run ends well" 0 "$rc" || said
has "it goes on with the same run" "$out" "going on with the run of"
t "$dead is back" up "$dead"; one_session "$dead"
eq "$first, which was back, is not restarted twice" "$sf" "$(starts "$first")"
for n in $DESKS $OK $LEFT FAILR; do t "$n runs" up "$n"; one_session "$n"; done

# ---- two runs at once
sleep 300 & holder=$!
python3 - "$FLEET_STATE/restart/.lock" "$T/held" <<'PY' &
import fcntl, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(300)
PY
lock=$!
t "control: another run holds the lock" waitfor test -e "$T/held"
s2=$(count $ALL)
run "$FLEET" restart --all --wait 0 --no-proof
t "a second run is refused" test "$rc" != 0; has "it says why" "$out" "another run is at work"; eq "it starts nobody" "$s2" "$(count $ALL)"
kill "$lock" "$holder"; wait "$lock" "$holder" 2>/dev/null

# ---- a message for a lane that is down on the record keeps its conversation
run "$FLEET" stop ONE; t "ONE is down" down ONE
jq '.lanes.ONE.state = "down"' "$ROLL" > "$ROLL.t" && mv "$ROLL.t" "$ROLL"
run "$FLEET" reopen ONE --no-proof; eq "ONE reopens" 0 "$rc" || said
t "ONE runs" waitfor up ONE; one_session ONE

# ---- somebody stops it after that: the old record starts nobody
for n in $DESKS $OK $LEFT FAILR; do talk "$n" none; done
run "$FLEET" stop ONE; t "a person stopped ONE" down ONE
o0=$(starts ONE)
run "$FLEET" restart --all --wait 5 --no-proof
eq "ONE is left alone: exit 3" 3 "$rc" || said
has "it says that somebody stopped it" "$out" "somebody stopped it"
t "ONE stays down" down ONE; eq "ONE was not started" "$o0" "$(starts ONE)"
run "$FLEET" reopen ONE --no-proof; t "ONE runs again" waitfor up ONE; one_session ONE

# ---- the runner of a desk looks as closely as the run does: a background command holds it, once and without news to AUTH
turn AUTH shell
a0=$(starts AUTH) n0=$(lines AUTH 'desk restart of AUTH')
run env FLEET_RESTART_ALL=1 "$FLEET" desks restart AUTH --wait --timeout 0 --no-proof
t "AUTH's runner refuses" test "$rc" != 0; has "it says why" "$out" "AUTH has a background command running"
eq "AUTH was not touched" "$a0" "$(starts AUTH)"; eq "and heard nothing" "$n0" "$(lines AUTH 'desk restart of AUTH')"
turn AUTH idle

# ---- ROUTE runs it: it goes on without ROUTE, and ROUTE is the last. The relay agent, a side run of ROUTE, runs again
mkdir -p "$T/sec"; chmod 700 "$T/sec"
( umask 077; head -c 32 /dev/urandom | base64 > "$T/sec/key"; printf 'tok-made-up-%s\n' "$$" > "$T/sec/token" )
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')
jq -n --arg k "$T/sec/key" --arg tk "$T/sec/token" --arg e "http://127.0.0.1:$port" \
  '{self:{name:"alpha",key_file:$k},relay:{kind:"http",endpoint:$e,token_file:$tk},peers:{}}' > "$FLEET_STATE/relay.json"
relay_id() { jq -r '.id // ""' "$FLEET_STATE/relay/agent/side.json" 2>/dev/null; }
relay_up() { "$FLEET" relay ls | grep -q alive; }
run "$FLEET" relay start --wait 1 --bound 30m --parent ROUTE; eq "control: the relay agent starts" 0 "$rc" || said
t "control: it is alive" waitfor relay_up
relay0=$(relay_id)
for n in $DESKS $OK $LEFT FAILR; do talk "$n" none; done
turn ROUTE busy
r0=$(starts ROUTE) id0=$(jq -r .id "$ROLL")
run env FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" restart --all --wait 5 --no-proof
eq "ROUTE may" 0 "$rc" || said; has "it names its log" "$out" "restart-all.log"
others() { [ "$(jq -r --arg id "$id0" 'select(.id != $id) | [.lanes[] | select(.state == "back")] | length' "$ROLL")" -ge 10 ]; }
t "the others come back while ROUTE works" waitrun others || cat "$FLEET_STATE/log/restart-all.log"
eq "ROUTE was not cut" "$r0" "$(starts ROUTE)"
turn ROUTE idle
ended() { jq -e --arg id "$id0" '.done == true and .id != $id' "$ROLL"; }
t "it ends" waitrun ended || cat "$FLEET_STATE/log/restart-all.log"
eq "ROUTE was restarted" "$((r0 + 1))" "$(starts ROUTE)"; one_session ROUTE
eq "ROUTE was the last" ROUTE "$(tail -1 "$T/typed/order")"
t "the relay agent is alive again" waitfor relay_up
t "as a new side run, since ROUTE's stop ended the old one" test -n "$relay0" -a "$(relay_id)" != "$relay0"
"$FLEET" relay stop >/dev/null 2>&1
eq "the session of the schedule was never touched" "$bg0" "$(tm list-panes -s -t "=$FLEET_TMUX_SESSION-bg" -F '#{pane_pid} #{pane_dead}')"

# ---- a start that ends at a sign-in and loses its session id (as bin/fleet does it: the row's id is nulled, the launch
# fails, the pane stays): the run types nothing into the lane, and the two commands that the summary names go on in that
# conversation, with the settings of the lane. GOAL is a worker with settings of its own; AUTH is a desk
run "$FLEET" launch --no-proof --dir "$W" --effort max --model sonnet --keep-tools Workflow --env FOO=bar GOAL goal "$T/cond.txt"
eq "launch GOAL" 0 "$rc" || said
t "GOAL's stub runs" waitfor test -s "$T/typed/GOAL.starts"; talk GOAL none
cat > "$T/bin/signin" <<STUB
#!/usr/bin/env bash
case " \$* " in
  *" launch "*" GOAL resume "*) "$FLEET" "\$@" ;;
  *) exec "$FLEET" "\$@" ;;
esac
jq '.GOAL.session_id = null | .GOAL.launchPending = true' "$R" > "$R.w" && mv "$R.w" "$R"
echo "FAIL GOAL shows a sign-in"; exit 1
STUB
chmod +x "$T/bin/signin"
keeps() { jq -c --arg n "$1" '.[$n] | [.session_id, .role, .dir, .mode, .goalFile, .effort, .effortSource, .model, .modelSource, .keepTools]' "$R"; }
kGOAL=$(keeps GOAL) kAUTH=$(keeps AUTH) sGOAL=$(field GOAL session_id) sAUTH=$(field AUTH session_id)
printf '{"id":"signin","from":"ROUTE","text":"hello","at":"%s"}\n' "$(date -u +%FT%TZ)" >> "$FLEET_STATE/inbox/GOAL.jsonl"
rm -f "$T/typed/GOAL"
for n in ROUTE DECIDE $OK FAILR; do turn "$n" busy; done
export FLEET_BIN=$T/bin/signin
run "$FLEET" restart --all --wait 1 --no-proof; unset FLEET_BIN
eq "GOAL: nothing was typed into it" "" "$(cat "$T/typed/GOAL" 2>/dev/null)"
# the launch of a desk takes no FLEET_BIN: AUTH, which this run started for real, is given that end by hand
eq "control: AUTH was restarted" back "$(state AUTH)"
jq '.lanes.AUTH += {state: "failed", owe: "held", why: .lanes.GOAL.why}' "$ROLL" > "$ROLL.t" && mv "$ROLL.t" "$ROLL"
edit '.AUTH.session_id = null | .AUTH.launchPending = true'
run "$FLEET" restart --status; all=$out
for n in ROUTE DECIDE $OK FAILR; do turn "$n" idle; done
for n in GOAL AUTH; do
  k=k$n s=s$n n0=$(starts "$n")
  eq "control: $n lost its session id" "" "$(field "$n" session_id)"; t "control: $n runs" up "$n"
  has "$n: the summary says what is wrong" "$all" "DID NOT COME BACK $n (claude, session ${!s}): it runs, but its start was not confirmed"
  has "$n: it names the two commands" "$all" "then: fleet stop $n, then fleet reopen $n"
  run "$FLEET" stop "$n"; eq "$n: the first command works" 0 "$rc" || said
  run "$FLEET" reopen "$n" --no-proof; eq "$n: so does the second" 0 "$rc" || said; has "$n: it says where the id is from" "$out" "${!s}"
  more() { [ "$(starts "$n")" -gt "$n0" ]; }; t "$n was started" waitfor more; one_session "$n"
  eq "$n keeps its session and settings" "${!k}" "$(keeps "$n")"
done
eq "control: GOAL has a goal file" "$T/g.json" "$(field GOAL goalFile)"
eq "AUTH is in the window of the desks" "$(tm display-message -p -t "$(field ROUTE pane)" '#{window_id}')" "$(tm display-message -p -t "$(field AUTH pane)" '#{window_id}')"
# a conversation that began after that run is never swapped for the one on its record, though its last start was a resume too
run "$FLEET" stop GOAL; run "$FLEET" launch --no-proof --dir "$W" GOAL prompt "$T/cond.txt"; eq "GOAL is started anew" 0 "$rc" || said
new=$(field GOAL session_id); run "$FLEET" stop GOAL; run "$FLEET" reopen GOAL --no-proof
eq "control: its new conversation goes on" "$new" "$(field GOAL session_id)"; t "control: that is another one" test -n "$new" -a "$new" != "$sGOAL"
edit '.GOAL.session_id = null'; run "$FLEET" stop GOAL; n0=$(starts GOAL)
run "$FLEET" reopen GOAL --no-proof; has "no other conversation is started for it" "$out" "GOAL has no session id"; eq "nothing was started" "$n0" "$(starts GOAL)"
jq --arg s "$new" '.GOAL.session_id = $s' "$R" > "$R.t" && mv "$R.t" "$R"; run "$FLEET" park GOAL --no-compact --force

# ---- a person runs it while ROUTE is stopped: the news of each desk and of the end waits in its inbox and starts nobody
for n in $DESKS $OK $LEFT FAILR; do talk "$n" none; done
run "$FLEET" stop ROUTE; t "a person stopped ROUTE" down ROUTE
r0=$(starts ROUTE) d0=$(starts DECIDE) e0=$(lines ROUTE 'restart --all is over') k0=$(lines ROUTE 'desk restart of DECIDE done')
run "$FLEET" restart --all --wait 5 --no-proof
eq "control: DECIDE was restarted" "$((d0 + 1))" "$(starts DECIDE)" || said
eq "ROUTE has the news of DECIDE" "$((k0 + 1))" "$(lines ROUTE 'desk restart of DECIDE done')"
eq "and of the end" "$((e0 + 1))" "$(lines ROUTE 'restart --all is over')"
eq "ROUTE was not started" "$r0" "$(starts ROUTE)"; t "ROUTE stays down" down ROUTE

# ---- the tmux server died with a lane down on the record: the run starts a new one, which must not keep the run's switches
tm kill-server
t "control: ONE went with its server" down ONE
o0=$(starts ONE) d0=$(starts DECIDE)
export FLEET_NO_DESKS=0  # a person's own setting stays theirs
jq --slurpfile r "$R" '.done = false | .lanes.ONE += {state: "down", begun: [$r[0].ONE.at, $r[0].ONE.resumedAt]}' "$ROLL" > "$ROLL.t" && mv "$ROLL.t" "$ROLL"
run "$FLEET" restart --all --wait 0 --no-proof
t "ONE runs on a new server" up ONE || said; eq "it was started once" "$((o0 + 1))" "$(starts ONE)"; one_session ONE
eq "DECIDE, which went too, was not started in a new conversation" "$d0" "$(starts DECIDE)"
eq "the server keeps no switch of the run" "" "$(tm show-environment -g | grep -E '^FLEET_(RESUME_QUIET|REOPEN_|RESTART_DETACHED)')"
eq "and keeps the person's own" FLEET_NO_DESKS=0 "$(tm show-environment -g | grep '^FLEET_NO_DESKS')"
unset FLEET_NO_DESKS

one_session ACT; one_session DECIDE
[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
