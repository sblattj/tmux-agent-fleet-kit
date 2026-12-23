#!/usr/bin/env bash
# Issue #1053: fleet pause and fleet resume through the real commands, on a throwaway fleet: a private tmux server, temp
# FLEET_STATE, FLEET_CLAUDE_HOME and HOME, a stub claude. The parts one process can show are in test_fleet_pause.py.
# PAUSE_TEST_FLEET: run against another tree's bin/fleet for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$HERE/lane_env.py"; then  # issue #999: the calls here play the human
  FLEET_TEST_AS_PERSON=1 exec python3 "$HERE/fleet_as.py" human -- bash "$HERE/$(basename "$0")" "$@"
fi
FLEET=$(cd "$(dirname "${PAUSE_TEST_FLEET:-$HERE/../bin/fleet}")" && pwd -P)/fleet
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
WAIT=${PAUSE_TEST_WAIT:-60}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE CODEX_THREAD_ID CODEX_SESSION_ID
. "$HERE/no_host_roles.sh"
. "$HERE/no_host_tick.sh"
T=$(mktemp -d "${TMPDIR:-/tmp}/pausetest.XXXXXX") && T=$(cd "$T" && pwd -P) && [ -n "$T" ] || exit 1
no_host_tick "$T"
export FLEET_TMUX_SOCKET=pausetest-$$ FLEET_TMUX_SESSION=pts FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_PAUSE_GAP=0.1 FLEET_PAUSE_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0
# never the fleet this box runs: a scratch HOME and state dir, or no run at all
case $(cd "$T" && pwd -P):$FLEET_STATE:$HOME in "$T:$T/state:$T/"*) ;; *) echo "FAIL not in the scratch dir: $FLEET_STATE, $HOME"; exit 1 ;; esac
if [ -e "$FLEET_STATE" ]; then echo "FAIL $FLEET_STATE is there already"; exit 1; fi
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$FLEET_CONFIG_DIR" "$W" "$T/bin"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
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
waitfor() { local end=$(($(date +%s) + WAIT)); while ! "$@" >/dev/null 2>&1; do [ "$(date +%s)" -lt "$end" ] || return 1; sleep 0.2; done; }

# stub claude: its session file says idle, and each line typed into it goes to typed/<lane>
cat > "$T/bin/claude" <<STUB
#!/usr/bin/env bash
n=; s=; prev=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; done
mkdir -p "$T/typed"
printf '{"sessionId":"%s","pid":%s,"status":"idle","statusUpdatedAt":%s000}\n' "\$s" "\$\$" "\$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf %s "\$\$" > "$T/typed/\$n.pid"
if [ "\$n" = LIVE1 ]; then
  ( exec -a 'git push origin x' sleep 600 ) &
  echo "\$!" > "$T/typed/push.pid"
fi
echo start >> "$T/typed/\$n.starts"
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do printf '%s\n' "\$l" >> "$T/typed/\$n"; done
STUB
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
field() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
turn() { local f; f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/typed/$1.pid").json; jq -c --arg s "$2" '.status = $s' "$f" > "$f.t" && mv "$f.t" "$f"; }
starts() { if [ -f "$T/typed/$1.starts" ]; then wc -l < "$T/typed/$1.starts" | tr -d ' '; else echo 0; fi; }
lines() { if [ -f "$FLEET_STATE/inbox/$1.jsonl" ]; then grep -c -- "$2" "$FLEET_STATE/inbox/$1.jsonl"; else echo 0; fi; }

printf 'work on it\n' > "$T/prompt.txt"
for n in LIVE1 GONE1; do
  run "$FLEET" launch --no-proof --dir "$W" "$n" prompt "$T/prompt.txt"
  eq "launch $n" 0 "$rc" || printf '    %s\n' "$out"
  t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"x"}}\n' \
    > "$FLEET_CLAUDE_HOME/projects/slug/$(field "$n" session_id).jsonl"
done
run "$FLEET" park GONE1 --no-compact --force
eq "GONE1 is parked" parked "$(field GONE1 status)"

# ---- who may
for r in decide worker outbox; do
  run env FLEET_ROLE=$r "$FLEET" pause --wait 0
  eq "role $r can't pause" 1 "$rc"; has "role $r hears that ROUTE runs it" "$out" "ROUTE runs it"
  run env FLEET_ROLE=$r "$FLEET" resume
  eq "role $r can't resume" 1 "$rc"; has "role $r hears it for resume too" "$out" "ROUTE runs it"
done
t "a refused pause writes nothing" test ! -e "$FLEET_STATE/pause.json"
run env FLEET_ROLE=worker "$FLEET" pause status
eq "any role reads the status" "0 not paused" "$rc $out"

# A real child in the pane tree, even though the stub reports an idle turn.
push_pid=$(cat "$T/typed/push.pid")
t "stub push is visible to ps" ps -p "$push_pid"
run "$FLEET" pause --wait 0 --no-tell
eq "a push makes the fleet NOT SAFE" 3 "$rc"
has "the push is named" "$out" "LIVE1 runs a push or publish (git push)"
kill "$push_pid"
run "$FLEET" resume
eq "resume after the push" 0 "$rc"

# ---- a lane in a turn: NOT SAFE by name, and it keeps running
turn LIVE1 busy
run "$FLEET" pause --wait 0 --reason "disk swap"
eq "NOT SAFE is exit 3" 3 "$rc"; has "it says NOT SAFE" "$out" "NOT SAFE"; has "and names the lane" "$out" "LIVE1 is in the middle of a turn"
t "the working lane still runs" tm display-message -p -t "$(field LIVE1 pane)" '#{pane_id}'
eq "it got one line to reach a safe point" 1 "$(lines LIVE1 'FLEET PAUSED')"
turn LIVE1 shell
run "$FLEET" pause --wait 0
eq "a background command after the turn is NOT SAFE" 3 "$rc"; has "by name" "$out" "LIVE1 has a background command running"
( sleep 1; turn LIVE1 idle ) &
run "$FLEET" pause --wait 60
wait $!
eq "it waits for the work to end" 0 "$rc" || printf '    %s\n' "$out"
has "then says SAFE" "$out" "
SAFE: nothing runs"
eq "a second pause tells the lane nothing new" 1 "$(lines LIVE1 'FLEET PAUSED')"
has "who and why are kept" "$(jq -r '.by + " " + .reason' "$FLEET_STATE/pause.json")" "human disk swap"

# ---- nothing starts
s0=$(starts LIVE1)/$(starts GONE1)
before=$(cksum < "$R")
refused() { # label, command...
  local label=$1; shift; run "$FLEET" "$@"
  t "$label is refused" test "$rc" != 0; has "$label says why and what ends it" "$out" "the fleet is paused"
  has "$label names fleet resume" "$out" "fleet resume"
}
refused launch launch --no-proof --dir "$W" NEW1 prompt "$T/prompt.txt"
refused reopen reopen GONE1 --no-proof
refused restore restore --no-proof
refused start start
refused "desks up" desks up --no-proof --dir "$W"
refused "desks on" desks on OUTBOX
refused "desks restart" desks restart ROUTE
refused move move LIVE1 --cli codex
refused "night off" night off
refused "pr-loop sweep" pr-loop sweep
refused "account-rollover run" account-rollover run
refused update update --to v0.0.0-none  # on a tree without the hold this finds no such release and changes nothing
run "$FLEET" launch --dry-run --no-proof --dir "$W" NEW1 prompt "$T/prompt.txt"
hasnt "a dry run is not refused" "$out" "the fleet is paused"
eq "the roster is as before" "$before" "$(cksum < "$R")"
cat > "$T/bin/mkpane" <<PANE
. "$KIT/lib/fleet_tmux_pane.sh"
STATE=$FLEET_STATE
tm() { tmux -L "$FLEET_TMUX_SOCKET" "\$@"; }
tm_new_pane new-window -d -P -F '#{pane_id}' -t "=$FLEET_TMUX_SESSION:" 'sleep 60'
echo "\$? \$TMERR"
PANE
run bash "$T/bin/mkpane"
has "no pane is made either" "$out" "1 the fleet is paused"

# ---- messages land and wake nobody
rm -f "${T:?}/typed/LIVE1"
run "$FLEET" send LIVE1 "note one"; eq "a message to a live lane is taken" 0 "$rc"; has "the sender hears it is held" "$out" "held"
run "$FLEET" send LIVE1 "note two"
run "$FLEET" send GONE1 "note three"; eq "a message to a parked lane is taken" 0 "$rc"
eq "all three are in the inboxes" "1 1 1" "$(lines LIVE1 'note one') $(lines LIVE1 'note two') $(lines GONE1 'note three')"
run env FLEET_ROLE=worker "$FLEET" reopen GONE1 --for-message --no-proof
t "a reopen for a message is held" test "$rc" != 0; has "and says the message waits" "$out" "waits in"

# ---- it can't be missed
run "$FLEET" ls; has "fleet ls shows it" "$out" "PAUSED"
snap() { (cd "$FLEET_STATE" && find . -type f ! -name '*.lock' ! -path './log/*' -exec cksum {} + | sort); }
snap > "$T/s0"
run "$FLEET" tick; has "fleet tick shows it" "$out" "PAUSED"; has "and still has its table" "$out" "LAST-ACTIVE"
snap > "$T/s1"
eq "a tick changes nothing" "" "$(diff "$T/s0" "$T/s1")"
run "$FLEET" tick --hooks-only; eq "the hooks job ends well" 0 "$rc"
snap > "$T/s1"
eq "and does nothing" "" "$(diff "$T/s0" "$T/s1")"
"$FLEET" tick --json > "$T/tick.json" 2>/dev/null
t "tick --json stays JSON" jq -e . "$T/tick.json"
run "$FLEET" pause status; has "the status names who waits" "$out" "GONE1, LIVE1"
eq "nobody was typed into" "" "$(cat "$T/typed/LIVE1" 2>/dev/null)"
eq "and nobody was started" "$s0" "$(starts LIVE1)/$(starts GONE1)"

# ---- resume
run "$FLEET" resume --dry-run; t "a dry run keeps the pause" test -e "$FLEET_STATE/pause.json"
run "$FLEET" resume
eq "resume" 0 "$rc"; t "the pause is gone" test ! -e "$FLEET_STATE/pause.json"
back() { [ "$(starts GONE1)" -ge 2 ]; }
t "the parked lane is back for its message" waitfor back || printf '    %s\n' "$out"
eq "it is live" live "$(field GONE1 status)"
t "the live lane got a pointer" waitfor grep -q inbox "$T/typed/LIVE1" || { printf '    %s\n' "$out"; tm capture-pane -p -t "$(field LIVE1 pane)" | tail -5; }
first=$out
run "$FLEET" resume; eq "a second resume is fine" "0 not paused" "$rc $out" || printf '    the first said: %s\n' "$first"
run "$FLEET" tick
eq "one pointer line each, never two" "1 1" "$(lines LIVE1 'waited in your inbox') $(lines GONE1 'waited in your inbox')"
eq "one start for GONE1" 2 "$(starts GONE1)"
hasnt "fleet ls is quiet again" "$("$FLEET" ls 2>&1)" "PAUSED"
run "$FLEET" launch --no-proof --dir "$W" NEW1 prompt "$T/prompt.txt"; eq "lanes start again" 0 "$rc" || printf '    %s\n' "$out"

# ---- a resume that died after it ended the pause: the next tick sends the pointer
run "$FLEET" pause --wait 0 --no-tell; run "$FLEET" send NEW1 "note four"
rm -f "${T:?}/state/pause.json"
run "$FLEET" tick
eq "a tick finishes a resume that died" 1 "$(lines NEW1 'waited in your inbox')"
eq "no marker is left" "" "$(ls "$FLEET_STATE/pause-held")"

# ---- a half-written pause.json: still paused, says so, no command breaks, resume clears it
for bad in '{' '' '[]' '{"on": true}'; do
  printf '%s' "$bad" > "$T/state/pause.json"
  n="pause.json is '$bad'"
  refused "launch ($n)" launch --no-proof --dir "$W" NEW2 prompt "$T/prompt.txt"
  run "$FLEET" ls; eq "ls works ($n)" 0 "$rc"; has "ls says paused and unreadable ($n)" "$out" "can't be read"
  run "$FLEET" tick; eq "tick works ($n)" 0 "$rc"; has "tick says it ($n)" "$out" "can't be read"
  "$FLEET" tick --json > "$T/tick.json" 2>/dev/null; t "tick --json stays JSON ($n)" jq -e . "$T/tick.json"
  "$FLEET" pause status --json > "$T/st.json" 2>/dev/null; t "status --json says paused ($n)" jq -e '.paused' "$T/st.json"
  run "$FLEET" pause status; eq "status works ($n)" 0 "$rc"
  has "status says it in plain words ($n)" "$out" "The pause file is damaged, so the fleet counts as paused"
  before_lines=$(lines NEW1 'note bad')
  run "$FLEET" send NEW1 "note bad"; eq "a message is taken ($n)" "0 $((before_lines + 1))" "$rc $(lines NEW1 'note bad')"
  has "and held ($n)" "$out" "held"
  run "$FLEET" pause --wait 0; eq "pause on top of it works ($n)" 0 "$rc" || printf '    %s\n' "$out"
  t "and leaves a file that can be read ($n)" jq -e '.on and .since' "$FLEET_STATE/pause.json"
  printf '%s' "$bad" > "$T/state/pause.json"
  run "$FLEET" resume; eq "resume clears it ($n)" 0 "$rc"; t "it is gone ($n)" test ! -e "$FLEET_STATE/pause.json"
done
eq "the held messages gave a pointer each time" 4 "$(lines NEW1 'waited in your inbox' | awk '{print $1 - 1}')"

# ---- no tmux server at all
run "$FLEET" pause --wait 0; t "paused again" test -e "$FLEET_STATE/pause.json"
kill_own_tmux "$FLEET_TMUX_SOCKET"
run "$FLEET" pause status; eq "status works with no tmux server" 0 "$rc"
printf '{' > "$T/state/pause.json"
run "$FLEET" launch --no-proof --dir "$W" NEW2 prompt "$T/prompt.txt"
t "a damaged pause.json still holds" test "$rc" != 0
run "$FLEET" resume; eq "resume works with no tmux server, on a damaged file" 0 "$rc"
t "and ends it" test ! -e "$FLEET_STATE/pause.json"

[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
