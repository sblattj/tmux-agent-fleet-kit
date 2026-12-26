#!/usr/bin/env bash
# Issues #1063 and #1067: a restart of the only pane on the fleet's tmux server. Stopping it ends the server, and the new server hands
# out the same pane number again, so "the same number" is not "the old pane". `fleet desks restart`, `fleet desks move` with
# its rollback, and `fleet restart --all` (a desk alone, a worker alone) must call that lane back. Real commands on a private tmux server, temp
# FLEET_STATE, FLEET_CLAUDE_HOME and HOME, a stub claude. RESTART_TEST_FLEET: another tree's bin/fleet, for a red run.
# test_move_rollback_truth.sh runs this file with LONE_PANE_PART=truth: the cases of issue #1068 only.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
if [ -z "${FLEET_TEST_AS_PERSON:-}" ] && python3 "$HERE/lane_env.py"; then  # issue #999: the calls here play the human
  FLEET_TEST_AS_PERSON=1 exec python3 "$HERE/fleet_as.py" human -- bash "$HERE/$(basename "$0")" "$@"
fi
FLEET=$(cd "$(dirname "${RESTART_TEST_FLEET:-$HERE/../bin/fleet}")" && pwd -P)/fleet
WAIT=${RESTART_TEST_WAIT:-90}; PART=${LONE_PANE_PART:-lone}
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE CODEX_THREAD_ID CODEX_SESSION_ID
. "$HERE/no_host_roles.sh"
. "$HERE/no_host_tick.sh"
T=$(mktemp -d "${TMPDIR:-/tmp}/lonepane.XXXXXX") && T=$(cd "$T" && pwd -P) && [ -n "$T" ] || exit 1
no_host_tick "$T"
export FLEET_TMUX_SOCKET=lonepane-$$ FLEET_TMUX_SESSION=lon FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_PAUSE_GAP=0.1 FLEET_PAUSE_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0 FLEET_RESTART_SETTLE=20 FLEET_RESTART_CALLER_WAIT=1 FLEET_RESTART_DESK_WAIT=5
export FLEET_RESUME_LOAD_WAIT=0 FLEET_RESUME_WAVE_WAIT=3 FLEET_WAKE_QUIET=0 FLEET_DESKS_RESTART_POLL=0.3 FLEET_ROLES_FILE=$T/roles.toml
printf 'desks = ["ROUTE", "DECIDE"]\n' > "$FLEET_ROLES_FILE"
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

# stub claude: its session file says idle; typed/<lane>.starts has a line per start: session, pid, the first prompt
cat > "$T/bin/claude" <<STUB
#!/usr/bin/env bash
[ "\${1:-}" != auth ] || exit 0
n=; s=; prev=; last=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; last=\$a; done
[ ! -e "$T/mute" ] || { echo "\$\$" >> "$T/mutes"; exec sleep 600; }  # up, and never registers its session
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

printf 'work on it\n' > "$T/prompt.txt"

srv() { tm display-message -p '#{pid}:#{start_time}' 2>/dev/null; }
alone() { [ "$(tm list-panes -a -F '#{pane_id}' 2>/dev/null)" = "$(field "$1" pane)" ]; }
only() { # lane -> every other pane on the server is closed
  local p k; k=$(field "$1" pane)
  for p in $(tm list-panes -a -F '#{pane_id}'); do [ "$p" = "$k" ] || tm kill-pane -t "$p"; done
  t "control: $1 is the only pane on the server" alone "$1"
}
more() { [ "$(starts "$1")" -gt "$2" ]; }
again() { # label lane command...: up to 6 restarts, until a new server gave the lane its old pane number again
  local label=$1 n=$2 p s c i same=0; shift 2
  for i in 1 2 3 4 5 6; do
    only "$n"; p=$(field "$n" pane); s=$(srv); c=$(starts "$n")
    run "$@"
    eq "$label, try $i: exit 0" 0 "$rc" || said
    waitfor more "$n" "$c"  # the stub writes its line a moment after its pane is up
    eq "$label, try $i: started once" $((c + 1)) "$(starts "$n")"
    t "$label, try $i: $n runs" up "$n"
    t "$label, try $i: control: on a new server" test "$s" != "$(srv)"
    [ "$p" != "$(field "$n" pane)" ] || { same=1; break; }
  done
  eq "$label: control: one had the same pane number" 1 "$same"
  one_session "$n"
}

if [ "$PART" = lone ]; then
# ---- a desk alone
run "$FLEET" desks up --no-proof --dir "$W" --only route; eq "desks up" 0 "$rc" || said
t "ROUTE's stub runs" waitfor test -s "$T/typed/ROUTE.starts"; talk ROUTE none
again "desks restart" ROUTE "$FLEET" desks restart ROUTE --no-proof --poll 0.3 --timeout 30 --wait
eq "nobody was told it failed" 0 "$(lines ROUTE FAILED)"
again "restart --all, a desk" ROUTE "$FLEET" restart --all --wait 0 --no-proof
eq "it is on the record as back" back "$(state ROUTE)"

# ---- a worker alone
run env FLEET_NO_DESKS=1 "$FLEET" launch --no-proof --dir "$W" LONE prompt "$T/prompt.txt"; eq "launch LONE" 0 "$rc" || said
t "LONE's stub runs" waitfor test -s "$T/typed/LONE.starts"; talk LONE none
run "$FLEET" stop ROUTE; t "ROUTE is stopped" down ROUTE
again "restart --all, a worker" LONE "$FLEET" restart --all --wait 0 --no-proof
eq "it is on the record as back" back "$(state LONE)"
fi

# ---- a desk alone that moves to another CLI, which ends at once: back on its old session, also on the old pane's number
printf '#!/usr/bin/env bash\nexit 3\n' > "$T/bin/agy"; chmod +x "$T/bin/agy"
export FLEET_AGY_HOME=$T/agy
KIT=${FLEET%/bin/fleet}
( export FLEET_ROLES_DIR=$KIT/roles; . "$KIT/install/common.sh"; fc_install_agy_roles "$FLEET_AGY_HOME/config/agents" ) >/dev/null 2>&1
run "$FLEET" desks up --no-proof --dir "$W" --only decide; eq "desks up DECIDE" 0 "$rc" || said
t "DECIDE's stub runs" waitfor test -s "$T/typed/DECIDE.starts"; talk DECIDE none
if [ "$PART" = lone ]; then
same=0
for i in 1 2 3 4 5 6; do
  only DECIDE; p=$(field DECIDE pane); s=$(srv)
  run env FLEET_AGY_BIN="$T/bin/agy" "$FLEET" desks move DECIDE --cli agy --no-proof --poll 0.3 --timeout 30 --wait
  eq "a failed move, try $i: exit 1" 1 "$rc"
  has "a failed move, try $i: rolled back" "$out" "rolled back: DECIDE is on its old session"
  hasnt "a failed move, try $i: the rollback is not called failed" "$out" "did not bring DECIDE back either"
  t "a failed move, try $i: DECIDE runs" up DECIDE
  t "a failed move, try $i: control: on a new server" test "$s" != "$(srv)"
  t "a failed move, try $i: the move record is gone" test ! -e "$FLEET_STATE/desks/DECIDE.move.json"
  [ "$p" != "$(field DECIDE pane)" ] || { same=1; break; }
done
eq "a failed move: control: one had the same pane number" 1 "$same"
one_session DECIDE
fi

# ---- the same failed move when tmux itself fails once: a shim in front of it
mkdir -p "$T/shim"; TMUX_REAL=$(command -v tmux)
cat > "$T/shim/tmux" <<SHIM
#!/usr/bin/env bash
if [ -e "$T/shim/dead" ] && grep -q "running fleet desks up --only DECIDE --resume" "$FLEET_STATE/log/desk-move-DECIDE.log"; then echo x >> "$T/shim/deads"; exit 1; fi
[ ! -e "$T/shim/silent" ] || exit 1
case " \$* " in *" capture-pane "*) [ ! -e "$T/shim/blind" ] || { echo x >> "$T/shim/blinds"; exit 1; } ;; esac
case " \$* " in
  *"#{pid}:#{start_time}"*) if [ -e "$T/shim/id" ]; then echo x >> "$T/shim/ids"; [ "\$(wc -l < "$T/shim/ids" | tr -d ' ')" != "\$(cat "$T/shim/id")" ] || exit 1; fi ;;
  *" new-window "*) if [ -e "$T/shim/window" ]; then mv "$T/shim/window" "$T/shim/window.done"; echo "create window failed" >&2; exit 1; fi ;;
  *" kill-pane "*) if [ -e "$T/shim/kill" ]; then echo x >> "$T/shim/kills"; exit 1; fi ;;
esac
exec "$TMUX_REAL" "\$@"
SHIM
chmod +x "$T/shim/tmux"
cp "$R" "$T/roster.good"; REC=$FLEET_STATE/desks/DECIDE.move.json
clean() { # DECIDE is back on its old session whatever the case before left: each case fails for its own reason only
  rm -f "$T/shim/window" "$T/shim/id" "$T/shim/ids" "$T/shim/dead" "$T/shim/kill" "$T/shim/kills" "$T/shim/silent" "$T/shim/blind" "$T/shim/blinds" "$T/mute" "$T/agy.pid"
  c=$(starts DECIDE)
  if [ -e "$REC" ] || [ "$(field DECIDE cli)" = agy ] || ! up DECIDE; then
    "$FLEET" stop DECIDE >/dev/null 2>&1; rm -f "$REC"
    edit --slurpfile g "$T/roster.good" '.DECIDE = $g[0].DECIDE'
    run "$FLEET" desks up --no-proof --dir "$W" --only decide --resume --reopen DECIDE; waitfor more DECIDE "$c"
  fi
  t "$1: control: starts with DECIDE up" up DECIDE
  c=$(starts DECIDE); p=$(field DECIDE pane)
}
moved() { run env PATH="$T/shim:$PATH" FLEET_PANE_RETRY=0 FLEET_AGY_BIN="$T/bin/agy" "$FLEET" desks move DECIDE --cli agy --poll 0.3 --timeout 60 --wait "$@"; }
gone() { ! kill -0 "$(cat "$T/agy.pid")"; }
back() { # label -> DECIDE was started once and is on the record as rolled back
  has "$1: rolled back" "$out" "rolled back: DECIDE is on its old session"
  waitfor more DECIDE "$c"; eq "$1: the old session was started once" $((c + 1)) "$(starts DECIDE)"
  t "$1: DECIDE runs" up DECIDE
  t "$1: the move record is gone" test ! -e "$REC"
}

if [ "$PART" = lone ]; then
# the one window that fails is the moved desk's, on the new server: the rollback then gets the old number on that same server
L="no window for the moved desk"; clean "$L"
again "$L: before it" DECIDE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 30 --wait  # on the number a new server gives it
only DECIDE; c=$(starts DECIDE); p=$(field DECIDE pane); touch "$T/shim/window"; moved --no-proof
t "$L: control: the shim failed one" test -e "$T/shim/window.done"
eq "$L: control: the same pane number" "$p" "$(field DECIDE pane)"
back "$L"

# tmux answers nothing more once the rollback starts: nobody can say DECIDE is back, so the record stays
printf '#!/usr/bin/env bash\nexit 3\n' > "$T/bin/agy"
L="tmux is silent"; clean "$L"; : > "$FLEET_STATE/log/desk-move-DECIDE.log"; touch "$T/shim/dead"; moved --no-proof
t "$L: control: the shim failed calls" test -s "$T/shim/deads"
hasnt "$L: not called rolled back" "$out" "rolled back: DECIDE"
t "$L: the move record is kept" test -e "$REC"

# the new CLI stays up but fails its proof, and one read of the server's id fails: the second, in the rollback, or the first,
# before the stop, with the failed pane on the old number. The failed pane is stopped all the same
printf '#!/usr/bin/env bash\necho "$TMUX_PANE" > "%s"\necho $$ > "%s"\nexec sleep 600\n' "$T/agy.pane" "$T/agy.pid" > "$T/bin/agy"
for k in 2 1; do
  L="server id read $k fails"; clean "$L"
  if [ "$k" = 1 ]; then  # on the number that a new server gives it again
    again "$L: before it" DECIDE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 30 --wait
    only DECIDE; c=$(starts DECIDE); p=$(field DECIDE pane)
  fi
  echo "$k" > "$T/shim/id"
  FLEET_PROOF_TIMEOUT=6 moved
  t "$L: control: it was read that often" test "$(wc -l < "$T/shim/ids")" -ge "$k"
  t "$L: control: the new CLI ran" test -s "$T/agy.pid"
  [ "$k" = 2 ] || eq "$L: control: on the old pane number" "$p" "$(cat "$T/agy.pane")"
  t "$L: the failed CLI is stopped" waitfor gone
  back "$L"
done
echo; if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
exit 0
fi

# ---- issue #1068: what the rollback and --recover say is true. The new CLI stays up and fails its proof
printf '#!/usr/bin/env bash\necho $$ > "%s"\nexec sleep 600\n' "$T/agy.pid" > "$T/bin/agy"
# 4: one more read fails, the one that asks whether another server runs once the old session is up. The
# failed pane had the number that a new server gives the old session too
L="the server id read after the rollback fails"; clean "$L"
again "$L: before it" DECIDE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 30 --wait
only DECIDE; c=$(starts DECIDE); p=$(field DECIDE pane)
echo 0 > "$T/shim/id"; FLEET_PROOF_TIMEOUT=6 moved; n=$(wc -l < "$T/shim/ids" | tr -d ' ')
back "$L: control: no read fails"
t "$L: control: there is a third read" test "$n" -ge 3
for k in $(seq 3 "$n"); do  # test_restart_lone_pane.sh has the first two
  clean "$L, read $k of $n"; only DECIDE; c=$(starts DECIDE)
  echo "$k" > "$T/shim/id"; FLEET_PROOF_TIMEOUT=6 moved; back "$L, read $k of $n"
done

recover() { run env PATH="$T/shim:$PATH" "$FLEET" desks move DECIDE --recover "$@"; }
kept() { # label -> not called back, and the record is there for the next --recover
  hasnt "$1: not called back" "$out" "is on its old session"
  hasnt "$1: not called finished" "$out" "finished the interrupted move"
  t "$1: the move record is kept" test -e "$REC"
}
# 1: the old session's process stays up and never registers
L="the old session never registers"; clean "$L"; touch "$T/mute"
FLEET_PROOF_TIMEOUT=6 moved
eq "$L: exit 1" 1 "$rc"
t "$L: control: its process ran" test -s "$T/mutes"
t "$L: control: its pane is up" up DECIDE
has "$L: it says so" "$out" "its start was not confirmed"
hasnt "$L: a desk with a live pane is not called down" "$out" "is down"
kept "$L"
recover; eq "$L: --recover: exit 1" 1 "$rc"
has "$L: --recover says so" "$out" "its start was never confirmed"
kept "$L: --recover"
rm -f "$T/mute"; run "$FLEET" stop DECIDE; eq "$L: fleet stop" 0 "$rc"
touch "$T/mute"; FLEET_PROOF_TIMEOUT=6 recover; eq "$L: --recover starts it, still mute: exit 1" 1 "$rc"
has "$L: --recover starts it, still mute: it says so" "$out" "its start was not confirmed"
kept "$L: --recover starts it, still mute"
rm -f "$T/mute"; run "$FLEET" stop DECIDE; c=$(starts DECIDE)
FLEET_PROOF_TIMEOUT=30 recover; eq "$L: --recover once it is well: exit 0" 0 "$rc" || said
back "$L: --recover once it is well"

# 2: tmux does not answer --recover
L="--recover and a silent tmux"; clean "$L"
python3 "$KIT/lib/fleet_desk_move.py" record DECIDE --mode cli --to-cli agy --runner 999999 >/dev/null 2>&1
t "$L: control: a move record" test -s "$REC"
touch "$T/shim/silent"; recover --no-proof; rm -f "$T/shim/silent"
eq "$L: exit 1" 1 "$rc"; kept "$L"
has "$L: it says why" "$out" "can't tell whether pane"
t "$L: DECIDE runs" up DECIDE
recover --no-proof; eq "$L: once tmux answers: exit 0" 0 "$rc"
has "$L: once tmux answers: it says what it found" "$out" "the move never took effect"
t "$L: once tmux answers: the record is gone" test ! -e "$REC"

# a desk that works is recovered whatever it does just now: DECIDE often is in a turn, and ROUTE always is while it runs this
for st in busy idle; do
  L="--recover and a desk that is $st"; clean "$L"
  edit '.DECIDE.launchPending = true'
  python3 "$KIT/lib/fleet_desk_move.py" record DECIDE --mode cli --to-cli agy --runner 999999 >/dev/null 2>&1
  turn DECIDE "$st"
  [ "$st" = busy ] || { tm send-keys -t "$p" -l "half a line"; t "$L: control: with text half typed" waitfor sh -c 'tmux -L "$0" capture-pane -p -t "$1" | grep -q "half a line"' "$FLEET_TMUX_SOCKET" "$p"; }
  recover --no-proof; eq "$L: exit 0" 0 "$rc" || said
  t "$L: the record is gone" test ! -e "$REC"
  # the same with a session file left by a crash: its process is gone, or its number is another program's now
  f=$FLEET_CLAUDE_HOME/sessions/$(cat "$T/typed/DECIDE.pid").json; cp "$f" "$T/session.good"
  for gone in 999999 $$; do
    python3 "$KIT/lib/fleet_desk_move.py" record DECIDE --mode cli --to-cli agy --runner 999999 >/dev/null 2>&1
    jq -c --argjson p "$gone" '.pid = $p | .status = "busy"' "$T/session.good" > "$f"
    recover --no-proof; eq "$L: a session file of pid $gone: exit 1" 1 "$rc"; kept "$L: a session file of pid $gone"
  done
  mv "$T/session.good" "$f"; turn DECIDE idle; rm -f "$REC"; tm send-keys -t "$p" C-u; edit '.DECIDE.launchPending = false'
done

L="--recover and a desk on the resume-size dialog"; clean "$L"
edit '.DECIDE.launchPending = true'; turn DECIDE idle
python3 "$KIT/lib/fleet_desk_move.py" record DECIDE --mode cli --to-cli agy --runner 999999 >/dev/null 2>&1
printf '\033[2J\033[H%s' "  This session is 5h 12m old and 412k tokens.

  Resuming the full session will consume a substantial portion of your usage limits. We recommend resuming from a summary.

  ❯ Resume from summary (instant, recommended)
    Resume full session as-is
    Don't ask again

  Enter to confirm · Esc to cancel" | sed "s/\$/$(printf '\r')/" > "$(tm display-message -p -t "$p" '#{pane_tty}')"
t "$L: control: the pane shows it" env FLEET_STATE="$FLEET_STATE" python3 "$KIT/lib/fleet_resume_dialog.py" shows "$p"
n=$(wc -l < "$T/typed/DECIDE" 2>/dev/null || echo 0); recover --no-proof; eq "$L: exit 1" 1 "$rc"; kept "$L"
has "$L: it says so" "$out" "resume-size dialog"
eq "$L: no key was pressed" "$n" "$(wc -l < "$T/typed/DECIDE" 2>/dev/null || echo 0)"
touch "$T/shim/blind"; recover --no-proof; rm -f "$T/shim/blind"; eq "$L, and it can't be read: exit 1" 1 "$rc"; kept "$L, and it can't be read"
t "$L: control: the shim failed a read" test -s "$T/shim/blinds"
"$FLEET" stop DECIDE >/dev/null 2>&1  # nothing redraws the stub's screen, so the dialog would stay for the next case
rm -f "$REC"; edit '.DECIDE.launchPending = false'

# 3: the failed pane can't be stopped
L="the failed pane can't be stopped"; clean "$L"
printf '#!/usr/bin/env bash\necho $$ > "%s"\ntouch "%s"\nexec sleep 600\n' "$T/agy.pid" "$T/shim/kill" > "$T/bin/agy"
FLEET_RESTART_RETRY_WAIT=1 FLEET_PROOF_TIMEOUT=6 moved
t "$L: control: a kill failed" test -s "$T/shim/kills"
eq "$L: the row still names the CLI that runs there" agy "$(field DECIDE cli)"
eq "$L: the old session was not started beside it" "$c" "$(starts DECIDE)"
has "$L: it says so" "$out" "could not be stopped"
kept "$L"
recover; eq "$L: --recover: exit 1" 1 "$rc"; kept "$L: --recover"
rm -f "$T/shim/kill"; run "$FLEET" stop DECIDE; eq "$L: fleet stop" 0 "$rc"
FLEET_PROOF_TIMEOUT=30 recover; eq "$L: --recover after it: exit 0" 0 "$rc" || said
back "$L: --recover after it"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAILED"; exit 1; fi
