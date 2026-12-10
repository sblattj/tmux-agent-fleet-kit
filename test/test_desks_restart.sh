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
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=0  # every stop here ends the stub CLI as a leftover pid after the grace: skip the idle grace (#290)
export FLEET_BG_SESSION=drbg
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
export FLEET_ROLE=decide FLEET_NAME=DECIDE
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
t "after the turn ends, DECIDE's old pane is gone" until_ok 60 gone "$oldp"
t "the log ends OK restarted" until_ok 60 grep -q "OK restarted DECIDE" "$LOG"
t "DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$oldp"
t "DECIDE's new pane is live" live DECIDE
eq "DECIDE resumed its own session (roster)" "$dsid" "$(sid DECIDE)"
eq "DECIDE resumed its own session (claude argv --resume)" "$dsid" "$(argsid DECIDE)"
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
out=$(FLEET_ROLE=route FLEET_NAME=ROUTE "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 20 --wait 2>&1); rc=$?
t "with the box empty the restart goes through" test $rc -eq 0 || printf '    %s\n' "$out"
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

echo "---"
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL"; exit 1; fi
