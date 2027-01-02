#!/usr/bin/env bash
# Issue #1053: fleet prepare-restart, and fleet restore on the record it writes, through the real commands on a throwaway
# fleet: a private tmux server, temp FLEET_STATE, FLEET_CLAUDE_HOME and HOME, a stub claude. The computer's restart is the
# end of that tmux server. RESTART_TEST_FLEET: run against another tree's bin/fleet for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$HERE/lane_env.py"; then  # issue #999: the calls here play the human
  FLEET_TEST_AS_PERSON=1 exec python3 "$HERE/fleet_as.py" human -- bash "$HERE/$(basename "$0")" "$@"
fi
FLEET=$(cd "$(dirname "${RESTART_TEST_FLEET:-$HERE/../bin/fleet}")" && pwd -P)/fleet
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
WAIT=${RESTART_TEST_WAIT:-90}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE CODEX_THREAD_ID CODEX_SESSION_ID
. "$HERE/no_host_roles.sh"
. "$HERE/no_host_tick.sh"
T=$(mktemp -d "${TMPDIR:-/tmp}/rebtest.XXXXXX") && T=$(cd "$T" && pwd -P) && [ -n "$T" ] || exit 1
no_host_tick "$T"
export FLEET_TMUX_SOCKET=rebtest-$$ FLEET_TMUX_SESSION=rts FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_PAUSE_GAP=0.1 FLEET_PAUSE_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0 FLEET_RESTART_SETTLE=20 FLEET_RESTART_CALLER_WAIT=1
# never the fleet this box runs: a scratch HOME and state dir, or no run at all
case $(cd "$T" && pwd -P):$FLEET_STATE:$HOME in "$T:$T/state:$T/"*) ;; *) echo "FAIL not in the scratch dir: $FLEET_STATE, $HOME"; exit 1 ;; esac
if [ -e "$FLEET_STATE" ]; then echo "FAIL $FLEET_STATE is there already"; exit 1; fi
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$FLEET_CONFIG_DIR" "$W" "$T/bin"
. "$HERE/reap_run_procs.sh"
STEP_TOTAL=${STEP_TOTAL:-1450}  # under this file's 1500 s in ci_caps.tsv
. "$HERE/step_watch.sh"  # prints each step with its time, and says where a stuck one was
cleanup() {
  local rc=$?
  step cleanup
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  STEP_FILE=  # it is in $T
  reap_run_procs "$T"; rm -rf "${T:?}"
  step_watch_end
  exit "$rc"
}
trap cleanup EXIT
step_watch "$T" "$FLEET_TMUX_SOCKET" "$FLEET_STATE/log"
step "start the private tmux server"
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
pass() { echo "PASS $1"; step_quiet "after: $1"; }
fail() { echo "FAIL $1"; step_quiet "after: $1"; FAILS=$((FAILS + 1)); return 1; }
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (expected '$2', got '$3')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 ('$3' in: $2)" ;; *) pass "$1" ;; esac; }
cmdline() { local a s=; for a in "$@"; do a=${a##*/}; s="$s $a"; done; echo "${s# }"; }
run() { local c; c=$(cmdline "$@"); step "$c"; out=$("$@" 2>&1); rc=$?; step_took "$c"; }
waitfor() { local end=$(($(date +%s) + WAIT)); while ! "$@" >/dev/null 2>&1; do [ "$(date +%s)" -lt "$end" ] || return 1; sleep 0.2; done; }

# stub claude: its session file says idle, and each line typed into it goes to typed/<lane>
cat > "$T/bin/claude" <<STUB
#!/usr/bin/env bash
[ "\${1:-}" != auth ] || exit 0
n=; s=; prev=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; done
mkdir -p "$T/typed"
printf '{"sessionId":"%s","pid":%s,"status":"idle","statusUpdatedAt":%s000}\n' "\$s" "\$\$" "\$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf %s "\$\$" > "$T/typed/\$n.pid"
if [ "\$n" = DECIDE ] && [ -s "$T/killpg" ]; then g=\$(cat "$T/killpg"); mv "$T/killpg" "$T/killed"; for i in \$(seq 100); do [ "\$(jq -r .DECIDE.pane "$FLEET_STATE/roster.json")" = "\$TMUX_PANE" ] && break; sleep 0.1; done; kill -9 -- "-\$g"; fi
[ ! -e "$T/usehome" ] || { tmux -L "$FLEET_TMUX_SOCKET" rename-window -t "=$FLEET_TMUX_SESSION:home" home-used 2>/dev/null && rm -f "$T/usehome"; }
echo "start \$s \$(date +%s)" >> "$T/typed/\$n.starts"
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do printf '%s\n' "\$l" >> "$T/typed/\$n"; done
STUB
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
field() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
turn() { local f; f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/typed/$1.pid").json; jq -c --arg s "$2" '.status = $s' "$f" > "$f.t" && mv "$f.t" "$f"; }
starts() { if [ -f "$T/typed/$1.starts" ]; then wc -l < "$T/typed/$1.starts" | tr -d ' '; else echo 0; fi; }
lines() { if [ -f "$FLEET_STATE/inbox/$1.jsonl" ]; then grep -c -- "$2" "$FLEET_STATE/inbox/$1.jsonl"; else echo 0; fi; }

REC=$FLEET_STATE/restart/record.json
up() { local p; p=$(field "$1" pane); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
down() { ! up "$1"; }
talk() { # lane goal(none|active): a transcript, so its session can be resumed
  local f=$FLEET_CLAUDE_HOME/projects/slug/$(field "$1" session_id).jsonl
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"x"}}\n' > "$f"
  [ "$2" = none ] || printf '{"type":"user","timestamp":"2026-12-01T10:00:01Z","message":{"role":"user","content":"<local-command-stdout>Goal set: work the goal file</local-command-stdout>"}}\n' >> "$f"
}
fleet_now() { # the fleet as a list, read here and not by the code under test: name, status, cli, session, window, runs
  local n p w
  for n in $(jq -r 'keys[]' "$R"); do
    p=$(field "$n" pane); w=-
    if up "$n"; then w=$(tm display-message -p -t "$p" '#{window_name}'); fi
    echo "$n $(field "$n" status) $(field "$n" cli) $(field "$n" session_id) $w"
  done
}
snap() { (cd "$FLEET_STATE" && find . -type f ! -name '*.lock' ! -name .lock ! -path './log/*' -exec cksum {} + | sort); }
order() { tm list-windows -t "=$FLEET_TMUX_SESSION" -F '#{window_name}' | grep -v '^desk\|^home$' | tr '\n' ' '; }

# ---- the fleet: five desks, workers with every state a restart meets
DESKS="ROUTE DECIDE AUTH INBOX OUTBOX"
run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up" 0 "$rc" || printf '    %s\n' "$out"
printf 'work on it\n' > "$T/prompt.txt"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/g.json" > "$T/cond.txt"
WORKERS="ZED ACT WAITG BG1 QUEUE PARK1 GONE1 DESKT"
for n in $WORKERS; do
  if [ "$n" = ACT ]; then run "$FLEET" launch --no-proof --dir "$W" "$n" goal "$T/cond.txt"
  else run "$FLEET" launch --no-proof --dir "$W" "$n" prompt "$T/prompt.txt"; fi
  eq "launch $n" 0 "$rc" || printf '    %s\n' "$out"
done
for n in $DESKS $WORKERS; do t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"; talk "$n" none; done
talk ACT active
run "$FLEET" park PARK1 --no-compact --force; eq "PARK1 is parked" parked "$(field PARK1 status)"
run "$FLEET" stop GONE1; t "GONE1 was stopped by a person" down GONE1
jq '.DESKT.needs = "desktop"' "$R" > "$R.t" && mv "$R.t" "$R"
mkdir -p "$FLEET_STATE/goal-wait"
printf '{"lane":"WAITG","goal":"%s","calls":["R1"],"at":"2026-12-01T10:00:00Z","holds":{"R1":"PUBLISH GO"}}\n' "$T/g.json" > "$FLEET_STATE/goal-wait/WAITG.json"
before_order=$(order)
before_layout=$(tm display-message -p -t "$(field ROUTE pane)" '#{window_layout}')
before=$(fleet_now)

# ---- who may
for r in decide worker outbox auth; do
  run env FLEET_ROLE=$r "$FLEET" prepare-restart --wait 0
  eq "role $r can't" 1 "$rc"; has "role $r hears that ROUTE runs it" "$out" "ROUTE runs it"
  run env FLEET_ROLE=$r "$FLEET" login-start on; eq "role $r can't switch the login start on" 1 "$rc"
done
t "a refused one writes nothing" test ! -e "$FLEET_STATE/pause.json"

# ---- NOT SAFE: named, nothing stopped, nothing recorded
turn BG1 shell
export FLEET_TEST_BOX_CHECK=off  # who holds the slot is the point here, not how busy this box is
sleep 600 & slot=$!
"$FLEET" test-slot take --slots 1 --holder other --pid "$slot" >/dev/null
( exec "$FLEET" test-slot run --slots 1 --holder QUEUE --wait 600 -- true ) > /dev/null 2>&1 & queue=$!
queued() { "$FLEET" test-slot status --json | jq -e '.waiting | length == 1'; }
t "QUEUE waits in the test queue" waitfor queued
s0=$(snap)
run "$FLEET" prepare-restart --dry-run
eq "a dry run with work left is exit 3" 3 "$rc"; has "it names the background command" "$out" "BG1 has a background command running"
has "it lists what it would stop" "$out" "would stop"
eq "a dry run writes nothing" "$s0" "$(snap)"
run "$FLEET" prepare-restart --wait 0
eq "NOT SAFE is exit 3" 3 "$rc"; has "it says so" "$out" "NOT SAFE"
for w in "BG1 has a background command running" "QUEUE waits in the kit test queue" "other holds kit test slot" "DESKT"; do has "it names: $w" "$out" "$w"; done
has "it says how to go on" "$out" "--cut"
t "it stays paused" test -e "$FLEET_STATE/pause.json"
t "with no record" test ! -e "$REC"
for n in ROUTE ZED BG1 DESKT; do t "$n still runs" up "$n"; done
run "$FLEET" prepare-restart --wait 0 --cut BG1,QUEUE
eq "naming some of them is not enough" 3 "$rc"; t "and nothing was stopped" up BG1
eq "a lane that must stop for it can say so" 0 "$(lines ZED 'FLEET PAUSED')"

# ---- messages while it is paused
run "$FLEET" send ACT "note for act"; run "$FLEET" send PARK1 "note for park1"
eq "one row for ACT" 1 "$(lines ACT 'note for act')"
before_starts="$(starts ACT) $(starts PARK1)"

# ---- go: every item named
run "$FLEET" prepare-restart --wait 0 --cut BG1,QUEUE,other,DESKT,NOSUCH
eq "it stops the fleet" 0 "$rc" || printf '    %s\n' "$out"
has "a name that matches nothing is a note" "$out" "NOSUCH"
has "it says what to do next" "$out" "Restart the computer"; has "and what after it" "$out" "fleet restore"
for n in $DESKS $WORKERS; do t "$n is stopped" down "$n"; done
t "the record is there" jq -e '.lanes | length == 13' "$REC"
eq "the record says who ran" "ACT AUTH BG1 DECIDE DESKT INBOX OUTBOX QUEUE ROUTE WAITG ZED" "$(jq -r '[.lanes[] | select(.live) | .name] | sort | join(" ")' "$REC")"
eq "every one of them is marked stopped" 0 "$(jq '[.lanes[] | select(.live and (.stopped | not))] | length' "$REC")"
eq "it has the goal states" active "$(jq -r '.lanes[] | select(.name == "ACT") | .goalState' "$REC")"
t "each live pane has a layout" jq -e 'all(.lanes[] | select(.live); (.layout | length)>0)' "$REC"
eq "the desk layout matches tmux" "$before_layout" "$(jq -r '.lanes[] | select(.name == "ROUTE") | .layout' "$REC")"
eq "it has the windows in their order" "$before_order" "$(jq -r '[.lanes[] | select(.live and (.window | startswith("desk") | not))] | sort_by(.index) | .[].window' "$REC" | tr '\n' ' ')"
t "and the goal that waits" jq -e '.lanes[] | select(.name == "WAITG") | .goalWait' "$REC"
for n in $DESKS ZED ACT; do t "$n has a handoff" test -s "$FLEET_STATE/handoff/$n.md"; done
stops=$(grep -o '[A-Z0-9]* stopped pane' "$FLEET_STATE/log/fleet.log" | awk '{print $1}' | tail -11 | tr '\n' ' ')
eq "the desks stopped after the workers, ROUTE last" "ROUTE" "$(echo $stops | awk '{print $NF}')"
eq "the workers came first" "" "$(echo $stops | awk '{for (i = NF - 4; i <= NF; i++) if ($i !~ /^(ROUTE|DECIDE|AUTH|INBOX|OUTBOX)$/) print $i}')"
eq "the phase" stopped "$(jq -r .phase "$FLEET_STATE/pause.json")"
rec0=$(cksum < "$REC")
run "$FLEET" prepare-restart --wait 0; eq "running it again is fine" 0 "$rc"; has "and says the same" "$out" "Restart the computer"
eq "the record is the same" "$rec0" "$(cksum < "$REC")"
run "$FLEET" pause --wait 0; eq "fleet pause does not touch a fleet that is ready for a restart" 1 "$rc"
run "$FLEET" launch --no-proof --dir "$W" NEW1 prompt "$T/prompt.txt"
eq "no launch now" 1 "$rc"; has "and it names the way back" "$out" "fleet restore"
has "fleet ls names it too" "$("$FLEET" ls 2>&1)" "fleet restore"

# ---- the computer restarts
kill "$slot" "$queue" 2>/dev/null; wait "$slot" "$queue" 2>/dev/null
kill_own_tmux "$FLEET_TMUX_SOCKET"
s0=$(snap)
run "$FLEET" restore --dry-run; eq "restore --dry-run" 0 "$rc" || printf '    %s\n' "$out"
has "it lists the lane" "$out" "ZED"; eq "and writes nothing" "$s0" "$(snap)"
run "$FLEET" resume --dry-run; has "resume leads to the same place" "$out" "fleet restore"
run env FLEET_ROLE=worker "$FLEET" restore; eq "a worker can't restore" 1 "$rc"
has "tick says what is open" "$("$FLEET" tick 2>&1)" "fleet restore"
t "and tick starts nothing" down ROUTE

# ---- one lane can't start: the rest is up, the record and the pause stay, and a second run finishes
mv "$W" "$W.away"; mkdir "$W"  # the lanes' own directory is back below; ZED's row points at one that is gone
jq --arg d "$T/nodir" '.ZED.dir = $d' "$R" > "$R.t" && mv "$R.t" "$R"
run "$FLEET" restore --no-proof
eq "a restore that misses one lane is exit 1" 1 "$rc"; has "and names it" "$out" "ZED"
t "the record stays" test -e "$REC"; t "the pause stays" test -e "$FLEET_STATE/pause.json"
for n in ROUTE DECIDE ACT WAITG; do t "$n is back meanwhile" up "$n"; done
eq "no held message went out yet" 0 "$(lines ACT 'waited in your inbox')"
s1="$(starts ROUTE) $(starts ACT)"
jq --arg d "$W" '.ZED.dir = $d' "$R" > "$R.t" && mv "$R.t" "$R"
run "$FLEET" restore --no-proof
eq "the second restore finishes" 0 "$rc" || printf '    %s\n' "$out"
eq "it started nobody twice" "$s1" "$(starts ROUTE) $(starts ACT)"
t "the record is closed" test ! -e "$REC"
t "and kept" bash -c 'ls "$1"/restart/done-*.json' _ "$FLEET_STATE"
t "the pause is over" test ! -e "$FLEET_STATE/pause.json"

# ---- the same fleet as before, compared here
back() { [ "$(starts PARK1)" -ge 2 ]; }
t "the parked lane came back for its message only" waitfor back
after=$(fleet_now | sed 's/^PARK1 live \(.*\) [^ ]*$/PARK1 parked \1 -/')
want=$(printf '%s\n' "$before" | sed 's/^\(DESKT .*\) [^ ]*$/\1 -/')
eq "name, status, CLI, session and window of every lane" "$want" "$after"
eq "the workers' windows are in the order they had, ZED too, though it came with the second run (issue #1075)" "$(echo "$before_order" | sed 's/DESKT //')" "$(order | sed 's/PARK1 //')"
for n in ROUTE DECIDE ACT WAITG ZED BG1 QUEUE; do
  eq "$n runs its own session" "$(awk 'NR == 1 {print $2}' "$T/typed/$n.starts")" "$(tail -1 "$T/typed/$n.starts" | awk '{print $2}')"
done
t "the goal that waited still waits" test -e "$FLEET_STATE/goal-wait/WAITG.json"
t "GONE1 stays stopped" down GONE1; t "the desktop lane stays down" down DESKT
has "and it was said" "$out" "DESKT"
for n in ACT PARK1; do eq "$n has its message once" 1 "$(lines "$n" "note for")"; eq "$n got one pointer" 1 "$(lines "$n" 'waited in your inbox')"; done
t "ACT was told in its pane" waitfor grep -q inbox "$T/typed/ACT"
eq "BG1 hears once that its command was cut" 1 "$(lines BG1 'background command')"
eq "QUEUE hears that its place is gone" 1 "$(lines QUEUE 'place in the kit test queue is gone')"
eq "ZED, which lost nothing, hears nothing" 0 "$(lines ZED 'fleet')"
run "$FLEET" restore --no-proof; eq "one more restore changes nothing" "0 $s1" "$rc $(starts ROUTE) $(starts ACT)"
eq "and sends nothing" "1 1" "$(lines ACT 'waited in your inbox') $(lines BG1 'background command')"
run "$FLEET" launch --no-proof --dir "$W" NEW1 prompt "$T/prompt.txt"; eq "lanes start again" 0 "$rc" || printf '    %s\n' "$out"

# ---- a restore killed while the desks come up, then run again (issue #1075): the desks share their window all the same
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; talk "$n" none; fi; done
deskwin() { tm list-panes -a -F '#{pane_id} #{window_name}' | awk -v p="$(field "$1" pane)" '$1 == p {print $2}'; }
homes() { tm list-windows -a -F '#{window_name}' | grep -cx home; }
wins=$(order)
run "$FLEET" prepare-restart --wait 0; eq "ready for one more restart" 0 "$rc" || printf '    %s\n' "$out"
kill_own_tmux "$FLEET_TMUX_SOCKET"
d0=$(starts DECIDE)
python3 -c 'import os, sys; os.setsid(); open(sys.argv[1], "w").write(str(os.getpid())); os.execv(sys.argv[2], [sys.argv[2], "restore", "--no-proof"])' \
  "$T/killpg" "$FLEET" > "$T/killed.out" 2>&1
eq "control: the first restore was killed" 137 "$?"
t "with its record kept" test -e "$REC"
t "DECIDE's stub noted its start" waitfor eval '[ "$(starts DECIDE)" -gt "$d0" ]'
# the processes tmux holds for the two desks: a stub notes its start only a moment after a restart, so its count can come too late
desks_run() { tm list-panes -a -F '#{pane_pid} #{pane_dead} #{pane_start_command}' | grep -E '/launch/(ROUTE|DECIDE)[.]sh' | sort; }
before=$(desks_run); eq "control: both desks run" 2 "$(printf '%s\n' "$before" | grep -c ' 0 ')"
run "$FLEET" restore --no-proof; eq "run again, it finishes" 0 "$rc" || printf '    %s\n' "$out"
eq "it restarted no desk that runs" "$before" "$(desks_run)"
eq "ROUTE is in the desk window" deskA "$(deskwin ROUTE)"
eq "and DECIDE beside it" deskA "$(deskwin DECIDE)"
eq "no placeholder window is left" 0 "$(homes)"
# a marked `home` that a person took over stays: renamed, busy, or written to long after the session was made
keeps() { # label window-name
  run "$FLEET" desks up; eq "$1" 1 "$(tm list-windows -a -F '#{window_name}' | grep -cx -- "$2")"; tm kill-window -t "=$FLEET_TMUX_SESSION:$2"
}
placeholder() { # marked by id: tmux refuses a name that two windows have
  local w; w=$(tm new-window -d -P -F '#{window_id}' -t "=$FLEET_TMUX_SESSION:" -n "$1" "${@:2}") && tm set-option -w -t "$w" @fleet_placeholder 1 && echo "$w"
}
born=$(tm display-message -p -t "=$FLEET_TMUX_SESSION:" '#{session_created}')
WAIT=90 t "control: the session is over a minute old" waitfor eval '[ "$(date +%s)" -gt $((born + 62)) ]'
placeholder home sh >/dev/null; keeps "one written to later stays" home
eq "the workers' windows are in order" "$wins" "$(order)"

# a window linked into a session that lists later, at another index: the record has the fleet's own (issue #1075)
tm new-session -d -s zzz && tm link-window -s "$(tm display-message -p -t "$(field ZED pane)" '#{window_id}')" -t zzz:30
eq "control: ZED's window is in that session too" 2 "$(tm list-panes -a -F '#{pane_id}' | grep -cx "$(field ZED pane)")"
eq "its recorded index is the fleet's" "$(tm display-message -p -t "=$FLEET_TMUX_SESSION:$(tm display-message -p -t "$(field ZED pane)" '#{window_id}')" '#{window_index}')" \
  "$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh as m, fleet_restart as r; print(r._panes(m)[sys.argv[2]][0])' "$KIT/lib" "$(field ZED pane)")"
tm kill-session -t =zzz

# ---- desks that run where they belong are not touched by a restore (issue #1075)
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; talk "$n" none; fi; done
run env FLEET_RESTART_DIE_AFTER=2 "$FLEET" prepare-restart --wait 0
t "control: it died with the desks up" up ROUTE
t "and left its record" test -e "$REC"
panes() { for n in $DESKS; do tm display-message -p -t "$(field "$n" pane)" "$n #{pane_id} #{pane_pid} #{window_index} #{window_name}"; echo "$(starts "$n")"; done; }
p0=$(panes)
tm send-keys -t "$(field DECIDE pane)" -l 'half typed draft'
typed0=$(cat "$T/typed/DECIDE" 2>/dev/null)
run "$FLEET" restore --no-proof; eq "restore with every desk running" 0 "$rc" || printf '    %s\n' "$out"
eq "no desk was restarted or moved" "$p0" "$(panes)"
eq "nothing was sent to DECIDE" "$typed0" "$(cat "$T/typed/DECIDE" 2>/dev/null)"
eq "desks up did not run" 0 "$(printf '%s\n' "$out" | grep -c 'already live')"
has "the draft is still in the input box" "$(tm capture-pane -p -t "$(field DECIDE pane)")" 'half typed draft'
tm send-keys -t "$(field DECIDE pane)" C-u
tm rename-window -t "$(field INBOX pane)" INBOX
run "$FLEET" desks up; eq "a lone INBOX window gets its desk name back" deskB "$(deskwin INBOX)"

# ---- two restores at once start each desk once; a desk stopped on purpose stays down (issue #1075)
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; talk "$n" none; fi; done
eq "control: OUTBOX has its window" 1 "$(tm list-windows -a -F '#{window_name}' | grep -cx deskC)"
run "$FLEET" stop OUTBOX; t "control: OUTBOX is stopped" down OUTBOX
eq "control: its window is gone" 0 "$(tm list-windows -a -F '#{window_name}' | grep -cx deskC)"
run "$FLEET" prepare-restart --wait 0; eq "ready for another restart" 0 "$rc" || printf '    %s\n' "$out"
kill_own_tmux "$FLEET_TMUX_SOCKET"
c0="$(starts ROUTE) $(starts DECIDE) $(starts OUTBOX) $(starts ACT)"
"$FLEET" restore --no-proof > "$T/two-a" 2>&1 & a=$!
"$FLEET" restore --no-proof > "$T/two-b" 2>&1 & b=$!
wait "$a"; ra=$?; wait "$b"; rb=$?
eq "both end well" "0 0" "$ra $rb" || cat "$T/two-a" "$T/two-b"
t "control: the two overlapped" grep -q "another run is at work" "$T/two-a" "$T/two-b"
set -- $c0
eq "each was started once, the stopped one not at all" "$(($1 + 1)) $(($2 + 1)) $3 $(($4 + 1))" "$(starts ROUTE) $(starts DECIDE) $(starts OUTBOX) $(starts ACT)"

eq "the stopped desk has no window" 0 "$(tm list-windows -a -F '#{window_name}' | grep -cx deskC)"
# ---- after a restart the restore makes the session itself: a `home` someone takes over meanwhile stays (issue #1075)
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; talk "$n" none; fi; done
run "$FLEET" prepare-restart --wait 0; eq "ready once more" 0 "$rc" || printf '    %s\n' "$out"
kill_own_tmux "$FLEET_TMUX_SOCKET"
touch "$T/usehome"
run "$FLEET" restore --no-proof; eq "restore while someone takes the first window" 0 "$rc" || printf '    %s\n' "$out"
t "control: the window was taken over" test ! -e "$T/usehome"
eq "and it is still there" 1 "$(tm list-windows -a -F '#{window_name}' | grep -cx home-used)"
tm kill-window -t "=$FLEET_TMUX_SESSION:home-used"

# ---- ROUTE runs it: it goes on without ROUTE, and stops ROUTE last
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; talk "$n" none; fi; done
turn ROUTE busy
run env FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" prepare-restart --wait 0
eq "ROUTE may" 0 "$rc" || printf '    %s\n' "$out"; has "it names its log" "$out" "prepare-restart.log"
ready() { [ "$(jq -r .phase "$FLEET_STATE/pause.json")" = stopped ]; }
t "it stops the fleet, ROUTE included" waitfor ready || cat "$FLEET_STATE/log/prepare-restart.log"
t "ROUTE is down" down ROUTE
eq "ROUTE was the last" ROUTE "$(grep -o '[A-Z0-9]* stopped pane' "$FLEET_STATE/log/fleet.log" | awk '{print $1}' | tail -1)"

# ---- it died halfway: the record is whole, some lanes run. Running it again stops the rest; restore works as well
run "$FLEET" restore --no-proof; eq "restore with no computer restart in between" 0 "$rc" || printf '    %s\n' "$out"
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; fi; done
run env FLEET_RESTART_DIE_AFTER=2 "$FLEET" prepare-restart --wait 0
t "control: it died with lanes up" up ROUTE; t "and its record is whole" jq -e '.lanes | length > 10' "$REC"
turn DECIDE busy
run "$FLEET" prepare-restart --wait 0
eq "a lane that works again is not cut" 3 "$rc"; has "it is named" "$out" "DECIDE is in the middle of a turn"; t "it runs on" up DECIDE
turn DECIDE idle
run "$FLEET" prepare-restart --wait 0; eq "the next run stops the rest" 0 "$rc" || printf '    %s\n' "$out"
t "ROUTE is down now" down ROUTE

# ---- a lane that never comes back, and a record nobody can read
jq --arg d "$T/nodir" '.NEW1.dir = $d' "$R" > "$R.t" && mv "$R.t" "$R"
run "$FLEET" restore --no-proof; eq "NEW1 can't start" 1 "$rc"; has "it says how to go on without it" "$out" "--without NEW1"
run "$FLEET" send NEW1 "keep this unread"
t "excluded worker has a wake pending" test -f "$FLEET_STATE/pause-held/NEW1.json"
jq --arg d "$W" '.NEW1.dir = $d' "$R" > "$R.t" && mv "$R.t" "$R"
run "$FLEET" restore --no-proof --without NEW1; eq "restore goes on without it" 0 "$rc" || printf '    %s\n' "$out"
t "the held wake did not restart the excluded worker" down NEW1
eq "its message stays in the inbox" 1 "$(lines NEW1 'keep this unread')"
t "the pause is over then" test ! -e "$FLEET_STATE/pause.json"
run "$FLEET" pause --wait 0 --no-tell; printf '{"lanes": [' > "$REC"
run "$FLEET" restore --no-proof; eq "a damaged record is not guessed at" 1 "$rc"; has "it says what to do" "$out" "--drop-record"
run "$FLEET" pause status; eq "status works" 0 "$rc"
run "$FLEET" restore --drop-record; eq "dropping it works" 0 "$rc"; t "it is moved aside" test ! -e "$REC"
t "the fleet is still paused" test -e "$FLEET_STATE/pause.json"
run "$FLEET" resume; eq "and resume ends that" 0 "$rc"

# ---- the start at sign-in (fleet login-start, issue #1053): a paused fleet stays as it is, a record is brought back
export FLEET_SIGN_IN_RETRY=0.2 FLEET_SIGN_IN_NET_URL=file:///dev/null
mkdir -p "$HOME/.claude"; echo '{"skipDangerousModePermissionPrompt": true}' > "$HOME/.claude/settings.json"
SLOG=$FLEET_STATE/log/start-at-sign-in.log
for n in $DESKS ZED ACT WAITG BG1 QUEUE PARK1 NEW1; do if up "$n"; then turn "$n" idle; talk "$n" none; fi; done
run "$FLEET" prepare-restart --wait 0; eq "ready for a restart once more" 0 "$rc" || printf '    %s\n' "$out"
mv "$REC" "$T/rec"; kill_own_tmux "$FLEET_TMUX_SOCKET"
run "$FLEET" start --at-sign-in --once --no-proof
eq "paused with no record: it ends well" 0 "$rc"; t "starts nothing" down ROUTE; has "and says why" "$(cat "$SLOG")" "the fleet is paused, so nothing was started"
mv "$T/rec" "$REC"
run "$FLEET" start --at-sign-in --once --no-proof
eq "with a record it ends well" 0 "$rc"; for n in ROUTE DECIDE ZED ACT; do t "$n is back after the sign-in" up "$n"; done || cat "$SLOG"
t "and the pause is over" test ! -e "$FLEET_STATE/pause.json"
has "its log says so" "$(cat "$SLOG")" "the fleet is back"

# ---- in a fresh session, what keeps a marked window is its name or what runs in it, not its age (issue #1075)
kill_own_tmux "$FLEET_TMUX_SOCKET"
tm -f /dev/null new-session -d -x 200 -y 50 -s "$FLEET_TMUX_SESSION" -n first -c "$T"
placeholder home sh >/dev/null
busy=$(placeholder home 'sh -c "sleep 600; :"')
placeholder scratch sh >/dev/null
eq "control: two marked home windows" 2 "$(tm list-windows -a -F '#{?@fleet_placeholder,1,0} #{window_name}' | grep -cx '1 home')"
run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up in that session" 0 "$rc" || printf '    %s\n' "$out"
eq "the idle one is dropped, the busy one stays" "$busy" "$(tm list-windows -a -F '#{window_id} #{window_name}' | awk '$2 == "home" {print $1}')"
eq "a renamed one stays" 1 "$(tm list-windows -a -F '#{window_name}' | grep -cx scratch)"

[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
