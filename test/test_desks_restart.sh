#!/usr/bin/env bash
# Tests for issue #161: fleet desks restart DESK. A desk restarts itself from its own pane (or ROUTE restarts one): the
# runner sits in a detached fleet-bg window, waits for the desk to go idle, stops it, resumes the SAME session with
# desks up --only D --resume, checks ROLE-CURRENT, logs to a tailable file and messages the desk and ROUTE.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, a stub claude that runs command files in its own pane.
# DESKS_RESTART_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${DESKS_RESTART_TEST_FLEET:-$HERE/../bin/fleet}
T=$(mktemp -d "${TMPDIR:-/tmp}/drtest.XXXXXX")
export FLEET_TMUX_SOCKET=drtest-$$
export FLEET_TMUX_SESSION=drs
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config  # no roles.toml: the box's own desk layout or artifact_tool would change what this checks
unset FLEET_ROLES_FILE
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends the stub CLI as a leftover pid after the grace: skip the idle grace (#290)
export FLEET_BG_SESSION=drbg
export FLEET_DESKS_RESTART_POLL=0.3  # issue #611: shorter waits per restart
# #889: DECIDE never reads its inbox here, so 10 minutes after its first ask the unread alarm sends ROUTE a line. On a
# loaded box that is section (7): the alarm's process is older than the FLEET_NO_TYPE_ROLES export there, so it types its
# pointer into ROUTE's pane and the restart reads "no empty prompt" until its --timeout. Off for this file.
export FLEET_DECIDE_UNREAD_MIN=1440
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$T/cmd"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }
# runner_ended DESK: wait until the queued runner is over, pass or fail. It drops its lock on exit, after its last log and
# inbox line; a killed one leaves the lock, so a dead pid counts too. #889: everything from the idle wait to the last
# inbox line is dozens of short python and bash starts (6 s on an idle box, over 30 s on a loaded one), so no number of
# seconds says it is late; its own end does. 300 s is only for a runner that hangs (this file gets 900 s in run_all.py).
runner_ended() {
  local lock=$FLEET_STATE/locks/desk-restart-$1 log=$FLEET_STATE/log/desk-restart-$1.log end=$((SECONDS + 300)) p
  while [ -e "$lock" ]; do
    p=$(sed -n 's/.* runner pid \([0-9][0-9]*\)$/\1/p' "$log" 2>/dev/null | tail -1)
    [ -z "$p" ] || kill -0 "$p" 2>/dev/null || return 0
    [ "$SECONDS" -lt "$end" ] || return 1
    sleep 0.25
  done
}
# put_cmd LANE: stdin becomes $T/cmd/LANE whole. The stub polls that path every 0.2 s and runs what it finds, so a
# `cat > "$T/cmd/LANE"` straight there can be taken while still empty: the command never runs (Q822, CI run
# 48461244672: "the command returns at once" red while the restart worked). Write beside it, then mv in one step.
put_cmd() { cat > "$T/cmd/.$1.tmp" && mv "$T/cmd/.$1.tmp" "$T/cmd/$1"; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"
# the name-holder check (#180) stays on under --no-proof, and --help says so
hlp=$("$FLEET" desks restart --help 2>&1 || true)
t "--help: the name-holder check runs under --no-proof too" bash -c 'printf "%s" "$1" | grep -q "This check runs under --no-proof too" && printf "%s" "$1" | grep -q "never the step 1b name-holder check"' _ "$hlp" \
  || printf '    help said: %s\n' "$hlp"

# stub claude: record argv per lane name, show a prompt, and run $T/cmd/<name> files inside its own pane (the way a
# desk's Bash tool runs a command in the desk's process tree)
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '%s\n' "\${CLAUDE_CODE_DISABLE_ARTIFACT-unset}" > "$T/argv/\$n.artifact"
printf '%s\n' "\${CLAUDE_CODE_AUTO_COMPACT_WINDOW-unset}" > "$T/argv/\$n.window"
# (6) only: register this pid the way Claude does once a resume is up, so a launch WITH its proof (the manual
# reopen runs without --no-proof) passes it at once instead of timing out
if [ -e "$T/register" ]; then
  rs=; prev=; for a in "\$@"; do [ "\$prev" = --resume ] && rs=\$a; prev=\$a; done
  printf '{"pid":%s,"sessionId":"%s","status":"idle"}\n' \$\$ "\$rs" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
fi
printf '> '
while :; do
  f="$T/cmd/\$n"
  if [ -f "\$f" ]; then mv "\$f" "\$f.run"; bash "\$f.run"; fi
  sleep 0.2
done
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
gone() { ! tm list-panes -a -F '#{pane_id}' 2>/dev/null | grep -qx "$1"; }
argsid() { awk 'p {print; exit} $0=="--resume" {p=1}' "$T/argv/$1" 2>/dev/null; }
status() { printf '{"pid":1,"sessionId":"%s","status":"%s"}\n' "$(sid "$1")" "$2" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
LOG=$FLEET_STATE/log/desk-restart-DECIDE.log

out=$(FLEET_DECIDE=DECISIONS "$FLEET" desks up --no-proof --dir "$W" --only route,decide 2>&1); rc=$?
t "setup: desks up --only route,decide exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "setup: DECIDE is live" live DECIDE
t "setup: private tmux server carries the old DECIDE name" has "$(tm show-environment -g FLEET_DECIDE)" "FLEET_DECIDE=DECISIONS"

# Exercise the commands from the stub CLI's actual launch environment.
lane_decisions() {
  local lane=$1 run=$2 cid
  cid=$("$FLEET" decisions ask "Choose a fixture option for $run?" --options First,Second | awk 'NR==1 {print $2}')
  cid=${cid%;}
  t "$run: setup opened a call" test -n "$cid"
  cat > "$T/$run.cmd" <<EOS
echo "\$FLEET_DECIDE" > "$T/$run.desk"
"$FLEET" decisions intake 'PROBE-ASK acme/widget "read the test" (A, 09:00:00)' > "$T/$run.intake" 2>&1
echo \$? > "$T/$run.intake.rc"
"$FLEET" decisions pick "$cid" a > "$T/$run.pick" 2>&1
echo \$? > "$T/$run.pick.rc"
EOS
  mv "$T/$run.cmd" "$T/cmd/$lane"
  t "$run: commands ran in the pane" until_ok 40 test -s "$T/$run.pick.rc"
}
desk_works() {
  local lane=$1 run=$2
  lane_decisions "$lane" "$run"
  eq "$run: exported desk name" "$lane" "$(cat "$T/$run.desk" 2>/dev/null)"
  t "$run: intake works" test "$(cat "$T/$run.intake.rc" 2>/dev/null)" = 0 || cat "$T/$run.intake"
  t "$run: pick works" test "$(cat "$T/$run.pick.rc" 2>/dev/null)" = 0 || cat "$T/$run.pick"
}
desk_works DECIDE fresh
for d in ROUTE DECIDE; do
  printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid $d).jsonl"
done
dsid=$(sid DECIDE); oldp=$(pane DECIDE)
rm -f "$T/argv/DECIDE.artifact"  # the restart writes it again
win=$(cat "$T/argv/DECIDE.window" 2>/dev/null); rm -f "$T/argv/DECIDE.window"
t "setup: DECIDE has a compaction window of its own" bash -c '[ -n "$1" ] && [ "$1" != unset ] && [ "$1" != 120000 ]' _ "$win"

# ---- (1) who may restart: a worker no, a desk on another desk no
out=$(FLEET_ROLE=worker FLEET_NAME=w1 "$FLEET" desks restart DECIDE --no-proof 2>&1); rc=$?
t "a worker is refused" test $rc -ne 0
t "it says who may restart" has "$out" "a desk restarts only itself"
out=$(FLEET_ROLE=decide FLEET_NAME=DECIDE "$FLEET" desks restart ROUTE --no-proof 2>&1); rc=$?
t "DECIDE restarting ROUTE is refused" test $rc -ne 0
out=$(FLEET_ROLE=decide FLEET_NAME=DECIDE "$FLEET" desks restart NOPE 2>&1); rc=$?
t "an unknown desk is refused" has "$out" "unknown desk NOPE"
out=$(FLEET_ROLE=decide FLEET_NAME=DECIDE "$FLEET" desks restart decide --dry-run 2>&1); rc=$?
t "--dry-run as DECIDE on itself exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "--dry-run names the resume" has "$out" "desks up --only DECIDE --resume --reopen DECIDE (session $dsid)"
t "--dry-run stopped nothing" test "$(pane DECIDE)" = "$oldp"

# ---- (2) the acceptance case: DECIDE, busy in a turn, runs the restart from its own pane
status DECIDE busy
put_cmd DECIDE <<EOS
export FLEET_TMUX_SOCKET=$FLEET_TMUX_SOCKET FLEET_TMUX_SESSION=$FLEET_TMUX_SESSION FLEET_STATE=$FLEET_STATE
export FLEET_CLAUDE_HOME=$FLEET_CLAUDE_HOME FLEET_CLAUDE_BIN=$FLEET_CLAUDE_BIN FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=$FLEET_CDP_URL CDP_ARTIFACT_DIR=$CDP_ARTIFACT_DIR FLEET_STOP_WAIT=0 FLEET_BG_SESSION=$FLEET_BG_SESSION
export FLEET_ROLE=decide FLEET_NAME=DECIDE CLAUDE_CODE_AUTO_COMPACT_WINDOW=120000
"$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 60 > "$T/self.out" 2>&1
echo \$? > "$T/self.rc"
EOS
# 30 s for the pane to run it on a loaded runner; still well under --timeout 60, so a restart that held the pane
# until the turn ended (it never ends here before this check) stays red
t "the command returns at once in DECIDE's pane" until_ok 120 test -s "$T/self.rc"
eq "it exits 0" 0 "$(cat "$T/self.rc" 2>/dev/null)"
so=$(cat "$T/self.out" 2>/dev/null)
t "it says the restart is queued in the bg session" has "$so" "queued in tmux session drbg"
t "it tells DECIDE to end its turn" has "$so" "end your turn now"
t "the runner is a window in the bg session, not a child of DECIDE's pane" until_ok 60 bash -c 'tmux -L "$1" list-windows -t =drbg -F "#{window_name}" | grep -qx desk-restart-DECIDE' _ "$FLEET_TMUX_SOCKET"
t "the log is tailable and says it waits for idle" until_ok 60 grep -q "waiting for DECIDE to go idle" "$LOG"
sleep 1.5
t "while the turn runs, DECIDE is not stopped" test "$(pane DECIDE)" = "$oldp"
t "a second restart while one is pending is refused" bash -c '! FLEET_ROLE=decide FLEET_NAME=DECIDE "$1" desks restart DECIDE --no-proof 2>&1 | grep -q queued' _ "$FLEET"
status DECIDE idle
t "after the turn ends, the runner finishes" runner_ended DECIDE
t "DECIDE's old pane is gone" gone "$oldp"
t "the log ends OK restarted" grep -q "OK restarted DECIDE" "$LOG" || sed 's/^/    /' "$LOG"
t "DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$oldp"
t "DECIDE's new pane is live" live DECIDE
eq "DECIDE resumed its own session (roster)" "$dsid" "$(sid DECIDE)"
eq "DECIDE resumed its own session (claude argv --resume)" "$dsid" "$(argsid DECIDE)"
eq "the restarted desk leaves the Artifact tool out (#976)" 1 "$(cat "$T/argv/DECIDE.artifact" 2>/dev/null)"
eq "the caller's compaction window stays the caller's" "$win" "$(cat "$T/argv/DECIDE.window" 2>/dev/null)"
t "the log has ROLE-CURRENT ok" grep -q "^.* ROLE-CURRENT ok DECIDE role decide" "$LOG"
t "DECIDE's inbox has one outcome line" until_ok 20 bash -c 'test "$(grep -c "desk restart of DECIDE done" "$1" 2>/dev/null)" = 1' _ "$FLEET_STATE/inbox/DECIDE.jsonl"
t "ROUTE's inbox has one outcome line" until_ok 20 bash -c 'test "$(grep -c "desk restart of DECIDE done" "$1" 2>/dev/null)" = 1' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
t "the bg window closed after the run" until_ok 20 bash -c '! tmux -L "$1" list-windows -a -F "#{window_name}" | grep -qx desk-restart-DECIDE' _ "$FLEET_TMUX_SOCKET"
t "the lock is released" test ! -e "$FLEET_STATE/locks/desk-restart-DECIDE"
t "ROUTE was left alone" live ROUTE
desk_works DECIDE restarted

# An explicit override cannot displace a custom decide lane's identity. A worker still inherits
# the old default and cannot use either command.
out=$(FLEET_NO_DESKS=1 "$FLEET" launch --no-proof --dir "$W" --role decide --env FLEET_DECIDE=DECISIONS CALLS desk "Test desk" 2>&1); rc=$?
t "custom DECIDE launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
desk_works CALLS custom
out=$(FLEET_NO_DESKS=1 "$FLEET" launch --no-proof --dir "$W" --role worker WORKER prompt "Test worker" 2>&1); rc=$?
t "worker launch exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
lane_decisions WORKER worker
eq "worker retains the inherited desk setting" DECISIONS "$(cat "$T/worker.desk" 2>/dev/null)"
eq "worker intake is refused" 4 "$(cat "$T/worker.intake.rc" 2>/dev/null)"
eq "worker pick is refused" 4 "$(cat "$T/worker.pick.rc" 2>/dev/null)"
for verb in intake pick; do
  t "worker $verb is refused by the human-only guard" has "$(cat "$T/worker.$verb" 2>/dev/null)" "only the human (or DECIDE) answers calls"
done

# ---- (3) bounded: ROUTE restarts DECIDE, which never goes idle: FAIL after the timeout, nothing stopped
status DECIDE busy; p2=$(pane DECIDE)
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 2 --wait 2>&1); rc=$?
t "a busy desk past --timeout exits 1" test $rc -eq 1
t "it says still busy and nothing stopped" has "$out" "still busy after 2s (claude session status busy): nothing stopped"
eq "DECIDE kept its pane" "$p2" "$(pane DECIDE)"
t "ROUTE's inbox has the FAILED line" grep -q "desk restart of DECIDE FAILED" "$FLEET_STATE/inbox/ROUTE.jsonl"

# ---- (3b) issue #171: no turn running, but the human's half-typed text sits in DECIDE's input box. Not idle: the
# runner waits, gives up at --timeout with nothing stopped, says why without quoting the text, and leaves it there.
status DECIDE idle; p3=$(pane DECIDE)
DRAFT=halftyped-draft-$$
tm send-keys -t "$p3" -l "$DRAFT"
t "setup: the draft shows in DECIDE's input box" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "> $3"' _ "$FLEET_TMUX_SOCKET" "$p3" "$DRAFT"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 2 --wait 2>&1); rc=$?
t "a desk with text in its input box past --timeout exits 1" test $rc -eq 1 || printf '    %s\n' "$out"
t "it says the input box holds text and nothing stopped" has "$out" "still busy after 2s (typed text in the input): nothing stopped"
eq "DECIDE kept its pane" "$p3" "$(pane DECIDE)"
t "the draft is still in DECIDE's input box" bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "> $3"' _ "$FLEET_TMUX_SOCKET" "$p3" "$DRAFT"
t "ROUTE's inbox names the input-box reason" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | grep -q "typed text in the input"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
eq "the draft's text is never quoted in the log" 0 "$(grep -c "$DRAFT" "$LOG")"
eq "the draft's text is never quoted in ROUTE's inbox" 0 "$(grep -c "$DRAFT" "$FLEET_STATE/inbox/ROUTE.jsonl")"
eq "the draft's text is never quoted in DECIDE's inbox" 0 "$(grep -c "$DRAFT" "$FLEET_STATE/inbox/DECIDE.jsonl")"
# a multi-line draft with the cursor on its second row (the prompt glyph is a row above the cursor)
ml=$(FLEET_TMUX_SOCKET= python3 "$HERE/../lib/fleet_mesh.py" restart-idle-screen 2>&1 <<'EOS'
some desk output

> first line of a draft
  and its second line
EOS
); rc=$?
t "a multi-line draft with the cursor on row two is not idle" test $rc -eq 1 || printf '    %s\n' "$ml"
ml=$(FLEET_TMUX_SOCKET= python3 "$HERE/../lib/fleet_mesh.py" restart-idle-screen 2>&1 <<'EOS'
some desk output

>
EOS
); rc=$?
t "control: an empty prompt is idle" test $rc -eq 0 || printf '    %s\n' "$ml"
# the human clears the box: the restart goes through
tm send-keys -t "$p3" C-u
t "setup: the box is empty again" until_ok 20 bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "$3"' _ "$FLEET_TMUX_SOCKET" "$p3" "$DRAFT"
rm -f "$T/argv/DECIDE.window"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE CLAUDE_CODE_AUTO_COMPACT_WINDOW=120000 "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "with the box empty the restart goes through" test $rc -eq 0 || printf '    %s\n' "$out"
t "with --wait too the caller's compaction window stays the caller's" until_ok 40 grep -qx "$win" "$T/argv/DECIDE.window"
t "DECIDE is on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p3"

# ---- (3c) issue #179: no turn running, no draft, but DECIDE shows a dialog (a permission prompt) instead of an empty
# prompt. Not idle (fail closed): the runner waits, gives up at --timeout with nothing stopped, says why, and the
# dialog is still there. Once the dialog is answered and the prompt is empty, the restart goes through.
status DECIDE idle; p4=$(pane DECIDE)
t "setup: DECIDE's new pane shows its prompt" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^>"' _ "$FLEET_TMUX_SOCKET" "$p4"
put_cmd DECIDE <<'EOS'
printf '\033[2J\033[H'
printf '╭──────────────────────────────────╮\n'
printf '│ Bash command                     │\n'
printf '│ Do you want to proceed?          │\n'
printf '│ ❯ 1. Yes                         │\n'
printf '│   2. No, and tell Claude why     │\n'
printf '╰──────────────────────────────────╯\n\n'
EOS
t "setup: DECIDE shows the dialog" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "Do you want to proceed"' _ "$FLEET_TMUX_SOCKET" "$p4"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 2 --wait 2>&1); rc=$?
t "a desk showing a dialog past --timeout exits 1" test $rc -eq 1 || printf '    %s\n' "$out"
t "it says there is no empty prompt and nothing stopped" has "$out" "still busy after 2s (no empty prompt at the cursor"
t "the log has the FAIL line" grep -q "FAIL DECIDE still busy after 2s (no empty prompt at the cursor.*nothing stopped" "$LOG"
eq "DECIDE kept its pane" "$p4" "$(pane DECIDE)"
t "the dialog is still on DECIDE's screen" bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "Do you want to proceed"' _ "$FLEET_TMUX_SOCKET" "$p4"
t "ROUTE's inbox names the dialog reason" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | grep -q "no empty prompt at the cursor"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
t "DECIDE's inbox names the dialog reason" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | grep -q "no empty prompt at the cursor"' _ "$FLEET_STATE/inbox/DECIDE.jsonl"
# the screen-level check: an unrecognized screen is busy; vim NORMAL mode with an empty box is idle, with a draft busy
scr() { FLEET_TMUX_SOCKET= python3 "$HERE/../lib/fleet_mesh.py" restart-idle-screen "$@"; }
ml=$(scr 2>&1 <<'EOS'
some desk output
╭──────────────────────────────────╮
│ Which one?                       │
│ ❯ 1. Option A                    │
│   2. Option B                    │
╰──────────────────────────────────╯
EOS
); rc=$?
t "a question picker on screen is not idle" test $rc -eq 1 || printf '    %s\n' "$ml"
ml=$(scr 2 2 2>&1 <<'EOS'
some desk output
────────────────────────────────────
>
────────────────────────────────────
  -- NORMAL --
EOS
); rc=$?
t "vim NORMAL mode with an empty box is idle" test $rc -eq 0 || printf '    %s\n' "$ml"
ml=$(scr 4 2 2>&1 <<'EOS'
some desk output
────────────────────────────────────
> a draft in normal mode
────────────────────────────────────
  -- NORMAL --
EOS
); rc=$?
t "vim NORMAL mode with a draft is not idle" test $rc -eq 1 || printf '    %s\n' "$ml"
# the dialog is answered: an empty prompt again, and the restart goes through
printf 'printf "\\033[2J\\033[H> "\n' | put_cmd DECIDE
t "setup: the dialog is gone" until_ok 20 bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "Do you want to proceed"' _ "$FLEET_TMUX_SOCKET" "$p4"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "with an empty prompt again the restart goes through" test $rc -eq 0 || printf '    %s\n' "$out"
t "DECIDE is on a new pane after the dialog" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p4"

# ---- (3d) issue #204: no turn running, but a background task (a standing Monitor) keeps going, so Claude Code writes
# session status `shell` (idle + background). That is idle: the restart goes through, the stop reaps the background
# child with the pane, and the desk is told to re-arm its watch. `waiting`, and `shell` with typed text, stay busy.
p7=$(pane DECIDE)
t "setup (3d): DECIDE's pane shows its prompt" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^>"' _ "$FLEET_TMUX_SOCKET" "$p7"
# the stub's own child, the way a Monitor's pipeline is a child of claude (sleep, never a busy loop)
rm -f "$T/bg.pid"
printf 'sleep 300 &\necho $! > %q\nwait\n' "$T/bg.pid" | put_cmd DECIDE
t "setup (3d): the background child is running" until_ok 20 bash -c 'test -s "$1" && kill -0 "$(cat "$1")"' _ "$T/bg.pid"
BG=$(cat "$T/bg.pid" 2>/dev/null)
ppid7=$(tm display-message -p -t "$p7" '#{pane_pid}')
t "setup (3d): the background child descends from DECIDE's pane" bash -c 'p=$1; while [ -n "$p" ] && [ "$p" -gt 1 ]; do [ "$p" = "$2" ] && exit 0; p=$(ps -o ppid= -p "$p" | tr -d " "); done; exit 1' _ "$BG" "$ppid7"
# `waiting` (a held message, a permission ask) stays busy
status DECIDE waiting
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 2 --wait 2>&1); rc=$?
t "#204: status waiting past --timeout exits 1" test $rc -eq 1 || printf '    %s\n' "$out"
t "#204: it says claude session status waiting and nothing stopped" has "$out" "still busy after 2s (claude session status waiting): nothing stopped"
eq "#204: DECIDE kept its pane (waiting)" "$p7" "$(pane DECIDE)"
# `shell` with the human's half-typed text in the box stays busy
status DECIDE shell
DRAFT2=shelldraft-$$
tm send-keys -t "$p7" -l "$DRAFT2"
t "setup (3d): the draft shows in DECIDE's input box" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "> $3"' _ "$FLEET_TMUX_SOCKET" "$p7" "$DRAFT2"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 2 --wait 2>&1); rc=$?
t "#204: status shell with typed text past --timeout exits 1" test $rc -eq 1 || printf '    %s\n' "$out"
t "#204: it says typed text in the input and nothing stopped" has "$out" "still busy after 2s (typed text in the input): nothing stopped"
eq "#204: DECIDE kept its pane (shell + draft)" "$p7" "$(pane DECIDE)"
t "#204: the background child still runs while DECIDE is busy" kill -0 "$BG"
tm send-keys -t "$p7" C-u
t "setup (3d): the box is empty again" until_ok 20 bash -c '! tmux -L "$1" capture-pane -p -t "$2" | grep -q "$3"' _ "$FLEET_TMUX_SOCKET" "$p7" "$DRAFT2"
# the acceptance case: `shell`, an empty prompt, a background child: the restart goes through
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "#204: status shell with an empty prompt restarts (exit 0)" test $rc -eq 0 || printf '    %s\n' "$out"
t "#204: DECIDE is on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p7"
t "#204: DECIDE's new pane is live" live DECIDE
eq "#204: DECIDE resumed its own session" "$dsid" "$(sid DECIDE)"
t "#204: the log says a background task ran and stops with it" grep -q "DECIDE is idle after .*(claude session status shell: a background task is running and stops with it); stopping pane $p7" "$LOG"
t "#204: the stop reaped the background child" until_ok 20 bash -c '! kill -0 "$1"' _ "$BG"
t "#204: DECIDE's outcome line says re-arm" bash -c 'grep "desk restart of DECIDE done" "$1" | tail -1 | grep -q "re-arm any standing Monitor or watch"' _ "$FLEET_STATE/inbox/DECIDE.jsonl"
t "#204: ROUTE's outcome line says re-arm" bash -c 'grep "desk restart of DECIDE done" "$1" | tail -1 | grep -q "re-arm any standing Monitor or watch"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
# ---- (3e) issue #990: no session file names the session, so the screen is the only sign of a turn. Claude with a status
# line shows its spinner and no "esc to interrupt" footer. `_idle` is one read: 0 when idle; nothing is stopped.
idle_read() { FLEET_ROLE=route FLEET_NAME=ROUTE bash "$HERE/../bin/fleet-desks-restart" _idle DECIDE 2>&1; }
draw() { # ROW: DECIDE's screen becomes ROW above an empty prompt
  printf "printf '\\033[2J\\033[H%%s\\n\\n> ' %q\n" "$1" | put_cmd DECIDE
  until_ok 40 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -qF -- "$3"' _ "$FLEET_TMUX_SOCKET" "$(pane DECIDE)" "$1"
}
rm -f "$FLEET_CLAUDE_HOME/sessions/DECIDE.json"
t "setup (3e): DECIDE shows a spinner row" draw '✻ Thinking… (12s · ↓ 1.2k tokens)'
out=$(idle_read); rc=$?
t "#990: a spinner with no session file is not idle" test $rc -ne 0
t "#990: it says a turn is on the screen" has "$out" "a turn is running on screen"
t "setup (3e): DECIDE shows a finished turn that quotes the words" draw '✻ Baked "esc to interrupt"'
out=$(idle_read); rc=$?
t "#990 control: a finished turn that quotes the words is idle" test $rc -eq 0 || printf '    %s\n' "$out"
# control: a plain idle restart carries no re-arm clause
status DECIDE idle; p8=$(pane DECIDE)
t "setup (3d): the new pane shows its prompt" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^>"' _ "$FLEET_TMUX_SOCKET" "$p8"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "#204 control: an idle restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "#204 control: its outcome line has no re-arm clause" bash -c '! grep "desk restart of DECIDE done" "$1" | tail -1 | grep -q "re-arm"' _ "$FLEET_STATE/inbox/DECIDE.jsonl"

# ---- (4) ROLE-CURRENT catches a stale role prompt (control: the check can fail)
status DECIDE idle
# a fake kit whose roles/decide.md differs: the relaunch still uses the real kit's role file, so the fake check FAILs
FK=$T/kit; mkdir -p "$FK/bin" "$FK/roles"; cp "$HERE/../bin/fleet-desks-restart" "$FK/bin/"
printf '#!/usr/bin/env bash\nexec %q "$@"\n' "$HERE/../bin/fleet" > "$FK/bin/fleet"; chmod +x "$FK/bin/fleet"
ln -s "$HERE/../lib" "$FK/lib"; printf 'an older role text\n' > "$FK/roles/decide.md"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --wait 2>&1); rc=$?
t "control: a role prompt that is not the kit's current text fails ROLE-CURRENT" has "$out" "ROLE-CURRENT FAIL"
t "control: that run exits 1" test $rc -eq 1

# ---- (4b) issue #614: no fixed `sleep 1` after the stamp, and ROLE-CURRENT compares mtimes at full resolution. A fake kit
# with the real role texts whose `fleet` wrapper, right after the relaunch's desks up, puts the stamp and the new launch
# script in one whole second: script 0.5 s after the stamp is "rewritten" (bash 3.2's whole-second -nt said not), and the
# control, script 0.5 s before the stamp, still FAILs. A `sleep` shim logs every sleep the restart itself runs.
status DECIDE idle
FK2=$T/kit614; mkdir -p "$FK2/bin" "$T/shim"; cp "$HERE/../bin/fleet-desks-restart" "$FK2/bin/"; ln -s "$HERE/../lib" "$FK2/lib"
ln -s "$HERE/../roles" "$FK2/roles"
cat > "$FK2/bin/fleet" <<EOS
#!/usr/bin/env bash
$(printf %q "$HERE/../bin/fleet") "\$@"; rc=\$?
if [ "\$1 \$2" = "desks up" ] && [ -n "\${MT614:-}" ]; then
  python3 -c 'import os, sys, time
st, sh, order = sys.argv[1:]
s = int(time.time()) - 3
a, b = (s * 10**9 + 100_000_000, s * 10**9 + 600_000_000)
os.utime(st, ns=(a, a) if order == "after" else (b, b)); os.utime(sh, ns=(b, b) if order == "after" else (a, a))' \
    "$FLEET_STATE/locks/desk-restart-DECIDE/started" "$FLEET_STATE/launch/DECIDE.sh" "\$MT614"
fi
exit \$rc
EOS
chmod +x "$FK2/bin/fleet"
printf '#!/usr/bin/env bash\nprintf "%%s|%%s\\n" "$*" "$(ps -o command= -p $PPID)" >> %q\nexec /bin/sleep "$@"\n' "$T/sleeps" > "$T/shim/sleep"; chmod +x "$T/shim/sleep"
: > "$T/sleeps"
out=$(MT614=after PATH="$T/shim:$PATH" FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK2/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --wait 2>&1); rc=$?
t "#614: a script rewritten in the stamp's own second passes ROLE-CURRENT" has "$out" "ROLE-CURRENT ok DECIDE" || printf '    %s\n' "$out"
t "#614: that run exits 0" test $rc -eq 0
t "#614 proof: the sleep shim saw the restart's poll sleeps" grep -q '^0\.2|.*fleet-desks-restart DECIDE' "$T/sleeps"
t "#614: the restart runs no fixed sleep 1" bash -c '! grep -q "^1|.*fleet-desks-restart DECIDE" "$1"' _ "$T/sleeps" || grep 'fleet-desks-restart' "$T/sleeps" | sed 's/^/    /'
status DECIDE idle
out=$(MT614=before FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK2/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --wait 2>&1); rc=$?
t "#614 control: a script older than the stamp in the same second still FAILs ROLE-CURRENT" has "$out" "ROLE-CURRENT FAIL launch script"
t "#614 control: that run exits 1" test $rc -eq 1

# ---- (4c) #889: on a loaded box one idle read can outlast --timeout. The desk was idle on that read, so the runner must
# take its second read and restart it, not say "still busy after Ns ()" with no reason. A python3 shim holds each
# restart-idle read for 2 s, past --timeout 1; the control, a busy desk under the same shim, still gives up and says why.
mkdir -p "$T/slow"
printf '#!/usr/bin/env bash\ncase " $* " in *" restart-idle "*) echo read >> %q; sleep 2 ;; esac\nexec %q "$@"\n' "$T/slow.reads" "$(command -v python3)" > "$T/slow/python3"
chmod +x "$T/slow/python3"
p4c=$(pane DECIDE)
status DECIDE busy
out=$(PATH="$T/slow:$PATH" FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.2 --timeout 1 --wait 2>&1); rc=$?
t "slow reads control: a busy desk past --timeout still exits 1" test $rc -eq 1
t "slow reads control: it says why" has "$out" "still busy after 1s (claude session status busy): nothing stopped" || printf '    %s\n' "$out"
eq "slow reads control: DECIDE kept its pane" "$p4c" "$(pane DECIDE)"
status DECIDE idle
t "setup (4c): DECIDE's pane shows its prompt" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^>"' _ "$FLEET_TMUX_SOCKET" "$p4c"
out=$(PATH="$T/slow:$PATH" FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.2 --timeout 1 --wait 2>&1); rc=$?
t "slow reads proof: the shim held the idle reads" grep -q read "$T/slow.reads"
t "slow reads: an idle desk whose first read outlasts --timeout is restarted" test $rc -eq 0 || printf '    %s\n' "$out"
t "slow reads: DECIDE is on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p4c"

# ---- (5) issue #180: another process holds the desk's name. The relaunch would FAIL "already live" and leave the desk
# down, so the runner checks first and stops nothing; a holder that appears after the stop gets one retry, and a
# relaunch that still fails names the holder.
status DECIDE idle
mkdir -p "$T/hold"; printf '#!/usr/bin/env bash\nsleep "${HOLD_SECS:-60}"\n' > "$T/hold/claude"; chmod +x "$T/hold/claude"
# Each holder runs under a wrapper in THIS run's $FLEET_STATE/launch/, so fleet_name_holder.py attributes it to this
# fleet and a concurrent run of this file (another lane's suite) skips it: macOS hides a process's env, so a bare
# `claude -n DECIDE` counts for every fleet, and one run's holder failed the other run's restarts at random sections.
# The wrapper writes the holder's own pid (the one the FAIL lines name) to $1 and exits with it.
mkdir -p "$FLEET_STATE/launch"
cat > "$FLEET_STATE/launch/hold-DECIDE.sh" <<EOS
#!/usr/bin/env bash
"$T/hold/claude" -n DECIDE >/dev/null 2>&1 &
echo \$! > "\$1.tmp"; mv "\$1.tmp" "\$1"
wait
EOS
hold_start() { # secs pidfile [state] -> starts a holder wrapped in STATE's launch dir (this run's by default), waits
  local i st=${3:-$FLEET_STATE}  # (bounded) for its pid file
  rm -f "$2"
  # issue #216: the holder runs with STATE as its FLEET_STATE, as under a real lane wrapper (bin/fleet exports it);
  # inheriting this run's FLEET_STATE made another fleet's holder read as ours wherever its env is readable
  ( HOLD_SECS=$1 FLEET_STATE=$st bash "$st/launch/hold-DECIDE.sh" "$2" >/dev/null 2>&1 & )
  for (( i = 0; i < 100; i++ )); do [ -s "$2" ] && return 0; sleep 0.1; done
  echo "setup: no holder pid in $2" >&2
}
hold() { hold_start "$1" "$T/hold.pid"; cat "$T/hold.pid"; }
t "setup: DECIDE is live before (5)" live DECIDE
# (5a) a holder outside the pane, there before the restart: nothing is stopped, FAIL names it
p5=$(pane DECIDE); H=$(hold 120)
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "#180: a name held outside the pane exits 1" test $rc -eq 1 || printf '    %s\n' "$out"
t "#180: it names the holder pid and says nothing was stopped" bash -c 'printf "%s" "$1" | grep "FAIL the name DECIDE is held outside its pane by pid $2 " | grep -q "nothing was stopped"' _ "$out" "$H" || printf '    %s\n' "$out"
t "#180: it shows the holder's argv" has "$out" "claude -n DECIDE"
eq "#180: DECIDE kept its pane" "$p5" "$(pane DECIDE)"
t "#180: DECIDE is still live" live DECIDE
t "#180: ROUTE's inbox has the held-name FAILED line" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | grep "held by pid $2 " | grep -q "nothing was stopped"' _ "$FLEET_STATE/inbox/ROUTE.jsonl" "$H"
kill "$H" 2>/dev/null
t "setup: the holder is gone" until_ok 20 bash -c '! kill -0 "$1"' _ "$H"
# control: with no holder the same restart goes through (the check does not refuse a desk's own claude)
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "#180 control: with no outside holder the restart goes through" test $rc -eq 0 || printf '    %s\n' "$out"
t "#180 control: DECIDE is on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p5"
# (5d) the flake behind the wrapper: a concurrent run of this file (another fleet) holds DECIDE under ITS launch
# wrapper. That holder is not this fleet's, so the restart goes through (5a shows a bare holder still blocks).
OS=$T/other-state; mkdir -p "$OS/launch"; cp "$FLEET_STATE/launch/hold-DECIDE.sh" "$OS/launch/"
status DECIDE idle; p9=$(pane DECIDE); hold_start 120 "$T/other.pid" "$OS"; HO=$(cat "$T/other.pid")
t "setup (5d): the other run's holder is live" kill -0 "$HO"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "#180: another fleet's wrapped holder does not block the restart" test $rc -eq 0 || printf '    %s\n' "$out"
t "#180: it is not named as a holder" bash -c '! printf "%s" "$1" | grep -q "held outside its pane by pid $2 "' _ "$out" "$HO"
t "#180: DECIDE is on a new pane past the other run's holder" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p9"
kill "$HO" 2>/dev/null
# (5b)/(5c) a holder that appears after the stop (the stopped CLI still exiting): a kit whose fleet shim starts an
# orphaned holder on the first desks up, so the real desks up FAILs "already live"
FK2=$T/kit2; mkdir -p "$FK2/bin"; cp "$HERE/../bin/fleet-desks-restart" "$FK2/bin/"
ln -s "$HERE/../lib" "$FK2/lib"; ln -s "$HERE/../roles" "$FK2/roles"
cat > "$FK2/bin/fleet" <<EOS
#!/usr/bin/env bash
# desks up: the first call starts an orphaned holder; while it lives, refuse the way cmd_launch does (its argv check
# is skipped under --no-proof, which this test needs for its stub claude)
if [ "\$1 \$2" = "desks up" ]; then
  if [ ! -e "$T/kit2.held" ]; then
    : > "$T/kit2.held"
    rm -f "$T/kit2.pid"
    ( HOLD_SECS=\$(cat "$T/kit2.secs") bash "$FLEET_STATE/launch/hold-DECIDE.sh" "$T/kit2.pid" >/dev/null 2>&1 & )
    for (( i = 0; i < 100; i++ )); do [ -s "$T/kit2.pid" ] && break; sleep 0.1; done
  fi
  hp=\$(cat "$T/kit2.pid")
  if kill -0 "\$hp" 2>/dev/null; then echo "FAIL a claude named DECIDE is already live (pid \$hp); stop it or pick another name" >&2; exit 1; fi
fi
exec $(printf %q "$HERE/../bin/fleet") "\$@"
EOS
chmod +x "$FK2/bin/fleet"
# (5b) the holder exits within the retry wait: the one retry brings DECIDE back
status DECIDE idle; p6=$(pane DECIDE); rm -f "$T/kit2.held"; echo 2 > "$T/kit2.secs"
out=$(FLEET_RESTART_RETRY_WAIT=4 FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK2/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --timeout 20 --wait 2>&1); rc=$?
t "#180: setup: the first desks up FAILed already live" has "$out" "already live (pid" || printf '    %s\n' "$out"
t "#180: the runner retried once" has "$out" "retrying once"
t "#180: after the retry the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "#180: DECIDE is live on a new pane after the retry" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p6"
# (5c) the holder outlives the retry: FAIL names it, and says how to bring the desk back
status DECIDE idle; rm -f "$T/kit2.held"; echo 120 > "$T/kit2.secs"
out=$(FLEET_RESTART_RETRY_WAIT=1 FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK2/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --timeout 20 --wait 2>&1); rc=$?
H2=$(cat "$T/kit2.pid" 2>/dev/null)
t "#180: a holder past the retry exits 1" test $rc -eq 1 || printf '    %s\n' "$out"
t "#180: the FAIL tells ROUTE the launcher's reason" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | tail -1 | grep -q "already live (pid $2"' _ "$FLEET_STATE/inbox/ROUTE.jsonl" "$H2"
t "#180: the FAIL names the holder's argv" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | tail -1 | grep -q "holder: $2 .*claude -n DECIDE"' _ "$FLEET_STATE/inbox/ROUTE.jsonl" "$H2"
t "#180: the FAIL says how to bring DECIDE back" bash -c 'grep "desk restart of DECIDE FAILED" "$1" | tail -1 | grep -q "fleet desks up --only DECIDE --resume"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
[ -z "$H2" ] || kill "$H2" 2>/dev/null

# ---- (6) issue #569: another lifecycle command reopens the desk between the restart's stop and its relaunch. Since
# issue #764 a message's auto-reopen (fleet reopen --for-message) never does (test_desk_restart_message_hold.sh), so a
# manual `fleet reopen DECIDE` as ROUTE plays it here: it takes the desk's lane lock, then waits for the desks layout
# lock the restart holds; the restart's own desks up is refused "lifecycle command in progress". The restart must let go of the layout
# lock, wait for the lane lock, and count the desk live on its own session as done. A kit whose fleet shim sends the
# manual reopen on the first desks up and waits until the reopen holds the lane lock (its "reopen of a stopped lane"
# log line is written under that lock, and the lock stays held while the reopen waits for the layout lock).
status DECIDE idle
# (5c) leaves DECIDE down: bring it back on its own session first, so the restart below goes through its stop
live DECIDE || "$FLEET" desks up --no-proof --dir "$W" --only decide --resume >/dev/null 2>&1
: > "$T/register"
t "setup (6): DECIDE is live" until_ok 40 live DECIDE
t "setup (6): DECIDE's pane shows its prompt" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^>"' _ "$FLEET_TMUX_SOCKET" "$(pane DECIDE)"
p10=$(pane DECIDE)
FK3=$T/kit3; mkdir -p "$FK3/bin"; cp "$HERE/../bin/fleet-desks-restart" "$FK3/bin/"
ln -s "$HERE/../lib" "$FK3/lib"; ln -s "$HERE/../roles" "$FK3/roles"
FL=$FLEET_STATE/log/fleet.log
cat > "$FK3/bin/fleet" <<EOS
#!/usr/bin/env bash
if [ "\$1 \$2" = "desks up" ] && [ ! -e "$T/kit3.sent" ]; then
  : > "$T/kit3.sent"
  n0=\$(grep -c "DECIDE reopen of a stopped lane" "$FL" 2>/dev/null)
  # the sender is ROUTE, not the restart runner: never pass on the runner's layout lock holder
  ( env -u FLEET_DESKS_LOCK_HOLDER FLEET_PROOF_TIMEOUT=\${KIT3_PROOF_T:-90} FLEET_ROLE=route FLEET_NAME=ROUTE $(printf %q "$HERE/../bin/fleet") reopen DECIDE > "$T/kit3.send.out" 2>&1; echo \$? > "$T/kit3.send.rc" ) </dev/null >/dev/null 2>&1 &  # never hold the runner's tee pipe open
  for (( i = 0; i < 300; i++ )); do
    [ "\$(grep -c "DECIDE reopen of a stopped lane" "$FL" 2>/dev/null)" -gt "\${n0:-0}" ] && { : > "$T/kit3.locked"; break; }
    sleep 0.1
  done
fi
exec $(printf %q "$HERE/../bin/fleet") "\$@"
EOS
chmod +x "$FK3/bin/fleet"
rm -f "$T/kit3.sent" "$T/kit3.locked" "$T/kit3.send.rc"
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK3/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "#569: setup: the message's reopen held DECIDE's lane lock before the restart's desks up" test -e "$T/kit3.locked"
t "#569: setup: the restart's desks up met the reopen's lane lock" grep -q "lifecycle command in progress" "$LOG" || printf '    %s\n' "$out"
t "#569: the restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "#569: the restart went through its stop of DECIDE's live pane" grep -q "stopping pane $p10" "$LOG"
t "#569: the log ends OK restarted" grep -q "OK restarted DECIDE" "$LOG"
t "#569: the log says it let go of the layout lock and found DECIDE already back" bash -c 'grep -q "letting go of the desks layout lock" "$1" && grep -q "DECIDE was already back" "$1"' _ "$LOG"
t "#569: DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$p10"
t "#569: DECIDE's new pane is live" live DECIDE
eq "#569: DECIDE is on its own session" "$dsid" "$(sid DECIDE)"
t "#569: ROLE-CURRENT is still checked" grep -q "ROLE-CURRENT ok DECIDE role decide" "$LOG"
t "#569: ROUTE's inbox has the done line" bash -c 'grep "desk restart of DECIDE" "$1" | tail -1 | grep -q "desk restart of DECIDE done"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
t "#569: the manual reopen finished" until_ok 120 test -s "$T/kit3.send.rc"
eq "#569: one DECIDE desk pane, no second copy" 1 "$(tm list-panes -a -F '#{pane_dead} #{@fleet-desk}' | grep -cx '0 decide')"
rm -f "$T/register"

# ---- (6b) the same race, but the manual reopen fails its launch proof (the stub never registers a session) and
# leaves its pane up: the restart's rerun of desks up finds DECIDE "already live", yet DECIDE is not back (#361)
t "setup (6b): DECIDE's pane shows its prompt" until_ok 20 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "^>"' _ "$FLEET_TMUX_SOCKET" "$(pane DECIDE)"
status DECIDE idle
p11=$(pane DECIDE)
rm -f "$T/kit3.sent" "$T/kit3.locked" "$T/kit3.send.rc"
out=$(KIT3_PROOF_T=3 FLEET_ROLE=route FLEET_NAME=ROUTE bash "$FK3/bin/fleet-desks-restart" DECIDE --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "#569 proof: setup: the restart's desks up met the reopen's lane lock" grep -q "lifecycle command in progress" "$LOG" || printf '    %s\n' "$out"
t "#569 proof: the manual reopen finished" until_ok 120 test -s "$T/kit3.send.rc"
t "#569 proof: the restart fails (exit 1)" test $rc -eq 1 || printf '    %s\n' "$out"
t "#569 proof: the log says the launch proof never passed" grep -q "launch proof never passed (roster launchPending)" "$LOG"
t "#569 proof: no OK restarted" bash -c '! grep -q "OK restarted DECIDE" "$1"' _ "$LOG"
t "#569 proof: ROUTE's inbox has a FAILED line naming the failed proof" bash -c 'grep "desk restart of DECIDE" "$1" | tail -1 | grep -q "FAILED.*launch proof failed"' _ "$FLEET_STATE/inbox/ROUTE.jsonl"
t "#569 proof: the restart did stop DECIDE's pane" grep -q "stopping pane $p11" "$LOG"

# ---- (7) the restart gives focus back: the stop kills the desk's pane, so tmux makes another pane of its window
# active (AUTH above ROUTE), and the new pane opens beside it without focus. A window (and an attached client) that had
# the old pane active gets the new one active; one that had another pane active keeps it.
active_in() { tm list-panes -t "$1" -F '#{pane_active} #{pane_id}' 2>/dev/null | awk '$1 == 1 {print $2}'; }
win_of() { tm display-message -p -t "$1" '#{window_id}' 2>/dev/null; }
out=$("$FLEET" desks up --no-proof --dir "$W" --only auth 2>&1); rc=$?
t "setup (7): desks up --only auth exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "setup (7): AUTH is live" live AUTH
pa=$(pane AUTH); pr=$(pane ROUTE)
eq "setup (7): AUTH and ROUTE share a window" "$(win_of "$pa")" "$(win_of "$pr")"
printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"desk work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(sid ROUTE).jsonl"
status ROUTE idle
# the outcome lines of the restarts above went to ROUTE's inbox, and a wake typed into its pane is not an empty prompt:
# no typed wakes into ROUTE from here, and a fresh empty prompt on its screen
export FLEET_NO_TYPE_ROLES="decide route"
# #627: that export reaches only senders from here on. A deferred waker (`fleet_mesh.py wake-later ROUTE`) spawned by
# a send above keeps its own env, where ROUTE is typeable, and retries every 30 s for up to 900 s; it typed its pointer
# and Enter into ROUTE's first fresh pane below, sometimes right after the control's clear, and the second restart
# then read "no empty prompt" for 60 s. Read ROUTE's inbox, so nothing is left to wake for, and wait for that waker
# to let go of ROUTE's wake lock.
MESH=$(dirname "$FLEET")/../lib/fleet_mesh.py
python3 "$MESH" inbox ROUTE >/dev/null 2>&1
# #678: such a waker sees that only when its backoff (up to 30 s) runs out; end the wakers that hold this test's own
# lock now. Without lsof (some Linux images) the wait below still lets them go on their own.
if command -v lsof >/dev/null 2>&1; then
  for w in $(lsof -t "$FLEET_STATE/wake/ROUTE.lock" 2>/dev/null); do
    case "$(ps -o command= -p "$w" 2>/dev/null)" in *fleet_mesh.py*wake-later*ROUTE*) kill "$w" 2>/dev/null ;; esac
  done
fi
t "setup (7): no waker for ROUTE is still running" until_ok 240 python3 -c '
import fcntl, os, sys
os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)
fcntl.flock(open(sys.argv[1], "a"), fcntl.LOCK_EX | fcntl.LOCK_NB)' "$FLEET_STATE/wake/ROUTE.lock"
idle_pane() { python3 "$MESH" restart-idle "$1" ROUTE; }  # the restart's own screen check, not just a `>` row
# a control-mode client (no tty needed) attached to the fleet session, its current pane ROUTE's
: > "$T/cc.src"; mkfifo "$T/cc.in"; ( tail -f "$T/cc.src" > "$T/cc.in" & echo $! > "$T/cc.hold" )  # $T in the holder's argv, so reap_run_procs finds it
( tmux -L "$FLEET_TMUX_SOCKET" -C attach -t "=$FLEET_TMUX_SESSION" < "$T/cc.in" > "$T/cc.out" 2>&1 & )
t "setup (7): a client is attached" until_ok 40 bash -c 'test -n "$(tmux -L "$1" list-clients -F "#{client_name}")"' _ "$FLEET_TMUX_SOCKET"
cl=$(tm list-clients -F '#{client_name}' | head -1)
tm switch-client -c "$cl" -t "$pr" 2>/dev/null
eq "setup (7): the client's current pane is ROUTE's" "$pr" "$(tm display-message -p -c "$cl" '#{pane_id}')"
tm send-keys -t "$pr" C-u; printf 'printf "\\033[2J\\033[H> "\n' | put_cmd ROUTE
t "setup (7): ROUTE's pane shows its prompt" until_ok 20 idle_pane "$pr"
tm select-pane -t "$pr"
eq "setup (7): ROUTE's pane is its window's active pane" "$pr" "$(active_in "$pr")"
out=$("$FLEET" desks restart ROUTE --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "focus: the ROUTE restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
nr=$(pane ROUTE)
t "focus: ROUTE is on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$nr" "$pr"
eq "focus: ROUTE's new pane shares AUTH's window" "$(win_of "$pa")" "$(win_of "$nr")"
eq "focus: the window's active pane is ROUTE's new pane, not AUTH's" "$nr" "$(active_in "$nr")"
eq "focus: the attached client's current pane is ROUTE's new pane" "$nr" "$(tm display-message -p -c "$cl" '#{pane_id}')"
# control: AUTH active and the client on AUTH; a ROUTE restart leaves both on AUTH
tm select-pane -t "$pa"; tm switch-client -c "$cl" -t "$pa" 2>/dev/null
tm send-keys -t "$nr" C-u; printf 'printf "\\033[2J\\033[H> "\n' | put_cmd ROUTE
t "setup (7): ROUTE's new pane shows its prompt" until_ok 20 idle_pane "$nr"
out=$("$FLEET" desks restart ROUTE --no-proof --poll 0.2 --timeout 60 --wait 2>&1); rc=$?
t "focus control: the second ROUTE restart exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "focus control: ROUTE is on another new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane ROUTE)" "$nr"
eq "focus control: AUTH stays the window's active pane" "$pa" "$(active_in "$pa")"
eq "focus control: the client stays on AUTH" "$pa" "$(tm display-message -p -c "$cl" '#{pane_id}')"
tm detach-client -t "$cl" 2>/dev/null; kill "$(cat "$T/cc.hold" 2>/dev/null)" 2>/dev/null

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
