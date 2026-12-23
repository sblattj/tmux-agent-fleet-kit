#!/usr/bin/env bash
# Issue #1053: a computer shut down for the night. fleet prepare-restart, 12 hours, then the start at sign-in and fleet
# restore, on a throwaway fleet as in test_fleet_restart.sh. The night is age.py: every time stamp and file time of the
# fleet goes 12 hours back and its process ids belong to another program; the tmux server is gone.
# RESTART_TEST_FLEET: run against another tree's bin/fleet for a red run. Exit 1 on any FAIL.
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
T=$(mktemp -d "${TMPDIR:-/tmp}/nighttest.XXXXXX") && T=$(cd "$T" && pwd -P) && [ -n "$T" ] || exit 1
no_host_tick "$T"
export FLEET_TMUX_SOCKET=nighttest-$$ FLEET_TMUX_SESSION=nts FLEET_STATE=$T/state FLEET_CLAUDE_HOME=$T/claude
export FLEET_CONFIG_DIR=$T/config FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_PAUSE_GAP=0.1 FLEET_PAUSE_POLL=0.2
export FLEET_DESK_PASSTHROUGH=0 FLEET_RESTART_SETTLE=60 FLEET_RESTART_CALLER_WAIT=1
# never the fleet this box runs: a scratch HOME and state dir, or no run at all
case $(cd "$T" && pwd -P):$FLEET_STATE:$HOME in "$T:$T/state:$T/"*) ;; *) echo "FAIL not in the scratch dir: $FLEET_STATE, $HOME"; exit 1 ;; esac
if [ -e "$FLEET_STATE" ]; then echo "FAIL $FLEET_STATE is there already"; exit 1; fi
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$FLEET_CONFIG_DIR" "$W" "$T/bin"
export FLEET_ROLES_FILE=$FLEET_CONFIG_DIR/roles.toml
printf '[wake]\nauth = "cron:30m"\ndecide = "cron:1h"\n' > "$FLEET_ROLES_FILE"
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
[ "\${1:-}" != auth ] || exit 0
n=; s=; prev=
for a in "\$@"; do case \$prev in -n) n=\$a ;; --session-id|--resume) s=\$a ;; esac; prev=\$a; done
mkdir -p "$T/typed"
printf '{"sessionId":"%s","pid":%s,"status":"idle","statusUpdatedAt":%s000}\n' "\$s" "\$\$" "\$(date +%s)" > "$FLEET_CLAUDE_HOME/sessions/\$\$.json"
printf %s "\$\$" > "$T/typed/\$n.pid"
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

cat > "$T/age.py" <<'PY'
"""age.py HOURS PID DIR...: every time in these files, and the files' own times, HOURS earlier; every "pid" is PID."""
import datetime, os, re, sys
hours, pid, dirs = float(sys.argv[1]), sys.argv[2], sys.argv[3:]
back = hours * 3600
ISO = re.compile(r"\b(20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d)((?:\.\d+)?(?:Z|[+-]\d\d:\d\d))")
NUM = re.compile(r"(?<![\w.-])(1[789]\d{8})(\d{3})?(?![\w-])")
def iso(m):
    return (datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S") - datetime.timedelta(seconds=back)).strftime("%Y-%m-%dT%H:%M:%S") + m.group(2)
def num(m):
    return "%d%s" % (int(m.group(1)) - back, m.group(2) or "")
for top in dirs:
    for d, _, names in os.walk(top):
        for n in names:
            p = os.path.join(d, n)
            st = os.lstat(p)
            if os.path.islink(p):
                continue
            if n.endswith((".json", ".jsonl", ".log")):
                with open(p, encoding="utf-8") as f:
                    s = f.read()
                new = NUM.sub(num, ISO.sub(iso, s))
                if n.endswith(".json"):
                    new = re.sub(r'("(?:pid|hostPid)": ?)\d+', lambda m: m.group(1) + pid, new) if pid != "-" else new
                if new != s:
                    with open(p, "w", encoding="utf-8") as f:
                        f.write(new)
            os.utime(p, (st.st_atime - back, st.st_mtime - back))
PY
up() { # its pane runs and so does its own program: a new tmux server gives the old pane ids to other lanes
  local p; p=$(field "$1" pane)
  [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0" && kill -0 "$(cat "$T/typed/$1.pid")" 2>/dev/null
}
once() { [ "$(lines "$1" "$2")" = 1 ]; }
night() { # the computer goes off and comes on 12 hours later
  kill_own_tmux "$FLEET_TMUX_SOCKET"
  sleep 900 >/dev/null 2>&1 & other=$!; disown "$other"; echo "$other" >> "$T/others"  # some program of the new day, with an id the fleet has on file
  python3 "$T/age.py" 12 "$other" "$FLEET_STATE" "$FLEET_CLAUDE_HOME" || fail "the night"
  [ ! -e "$REC" ] || { jq '.bootId = "yesterday"' "$REC" > "$REC.t" && mv "$REC.t" "$REC"; }
}
old_lock() { # the desks layout lock of a run the power cut ended; its process id is another program's now
  mkdir -p "$FLEET_STATE/locks"; rm -f "$FLEET_STATE/locks/desks-layout"
  echo "$other yesterday" > "$FLEET_STATE/locks/desks-layout.boot"
  ln -s "$other" "$FLEET_STATE/locks/desks-layout"; touch -h -t 202601010000 "$FLEET_STATE/locks/desks-layout"
}
all_idle() { local n; for n in $DESKS $WORKERS; do if up "$n"; then turn "$n" idle; fi; done; }
total() { cat "$FLEET_STATE"/inbox/*.jsonl | wc -l | tr -d ' '; }

# ---- the evening
export FLEET_ACCOUNT_DIALOG_POLL=1
DESKS="ROUTE DECIDE AUTH INBOX OUTBOX"
WORKERS="NIPLAIN NIGOAL NIWAIT NIDONE NITIMER NIPARK NIGONE"
run "$FLEET" desks up --no-proof --dir "$W"; eq "desks up" 0 "$rc" || printf '    %s\n' "$out"
printf 'work on it\n' > "$T/prompt.txt"
printf '/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n' "$T/g.json" > "$T/cond.txt"
for n in $WORKERS; do
  if [ "$n" = NIGOAL ]; then run "$FLEET" launch --no-proof --dir "$W" "$n" goal "$T/cond.txt"
  elif [ "$n" = NITIMER ]; then  # started on a saved session, never a goal: a helper that keeps timers
    sid=$(python3 -c 'import uuid; print(uuid.uuid4())'); mkdir -p "$FLEET_CLAUDE_HOME/projects/slug"
    printf '{"type":"user","timestamp":"2026-12-01T10:00:00Z","message":{"role":"user","content":"x"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$sid.jsonl"
    run "$FLEET" launch --no-proof --dir "$W" "$n" resume "$sid"
  else run "$FLEET" launch --no-proof --dir "$W" "$n" prompt "$T/prompt.txt"; fi
  eq "launch $n" 0 "$rc" || printf '    %s\n' "$out"
done
for n in $DESKS $WORKERS; do t "$n's stub runs" waitfor test -s "$T/typed/$n.starts"; talk "$n" none; done
talk NIGOAL active
eq "control: NITIMER is a resumed lane" resume "$(field NITIMER mode)"
run "$FLEET" park NIPARK --no-compact --force; run "$FLEET" stop NIGONE
mkdir -p "$FLEET_STATE/goal-wait"
printf '{"lane":"NIWAIT","goal":"%s","calls":["R1"],"at":"%s","holds":{"R1":"PUBLISH GO"}}\n' "$T/g.json" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$FLEET_STATE/goal-wait/NIWAIT.json"
soon=$(python3 -c 'import time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200)))')  # due two hours into the night
for i in 1 2; do
  run env FLEET_NAME=NIPLAIN "$FLEET" table work "night job $i" --until "$soon" --reason "test" --next "go on with $i"
  eq "work $i is put off into the night" 0 "$rc" || printf '    %s\n' "$out"
done
run "$FLEET" tick
all_idle
run "$FLEET" prepare-restart --wait 0; eq "the fleet stops for the night" 0 "$rc" || printf '    %s\n' "$out"
has "the last words fit a shutdown" "$out" "shut it down"
has "the pause's reason too" "$(jq -r .reason "$FLEET_STATE/pause.json")" "shutdown"
# any role reads the plan and the help, and gets no further
for a in "restore --help" "restore -h" "restore --dry-run" "restore --dry-run --json" "prepare-restart --help" "prepare-restart --dry-run"; do
  # shellcheck disable=SC2086
  run env FLEET_ROLE=worker "$FLEET" $a; eq "a worker may read fleet $a" 0 "$rc" || printf '    %s\n' "$out"
done
for a in "restore" "restore --dry-run --drop-record" "restore --help --no-proof" "restore --no-proof --dry-run" "restore --json" "prepare-restart --dry-run --wait 0" "prepare-restart --wait 0"; do
  # shellcheck disable=SC2086
  run env FLEET_ROLE=worker "$FLEET" $a; has "and not run fleet $a" "$out" "role worker can't"
done
has "fleet restore --help says what it does" "$("$FLEET" restore --help)" "shut down for the night"
t "the record is still open" test -e "$REC"
has "fleet --help finds it for a shutdown" "$("$FLEET" --help)" "shut it down for the night"
run "$FLEET" send NIPLAIN "evening note"; run "$FLEET" send NIPARK "evening note"
night

# ---- the morning: the record and the pause are 12 hours old
has "control: the pause is 12 hours old" "$("$FLEET" pause status 2>&1)" "12h ago"
for i in 1 2 3; do run "$FLEET" tick; done; run "$FLEET" tick --hooks-only
t "a tick before the restore starts nothing" down ROUTE
t "and the record is still there" jq -e '[.lanes[] | select(.live)] | length == 10' "$REC"
run "$FLEET" cleanup --apply; eq "a cleanup in the morning" 0 "$rc"
eq "control: it calls the stopped lane parked" parked "$(field NIGONE status)"
t "a cleanup leaves the record alone" test -e "$REC"
eq "and every lane in the roster" 12 "$(jq length "$R")"
eq "no pointer went out in the night" 0 "$(lines NIPLAIN 'waited in your inbox')"
before=$(total)

# ---- the start at sign-in dies half way: the battery ran out
export FLEET_SIGN_IN_RETRY=0.2 FLEET_SIGN_IN_NET_URL=file:///dev/null FLEET_DESKS_LOCK_WAIT=8
mkdir -p "$HOME/.claude"; echo '{"skipDangerousModePermissionPrompt": true}' > "$HOME/.claude/settings.json"
SLOG=$FLEET_STATE/log/start-at-sign-in.log
python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$FLEET" start --at-sign-in --once --no-proof & half=$!
t "the start at sign-in has the desks up" waitfor up ROUTE
kill -9 -- "-$half" 2>/dev/null; wait "$half" 2>/dev/null
t "control: it died before it was done" test -e "$REC"
night; old_lock
hasnt "a lock of a program that is gone is no work left" "$("$FLEET" pause status 2>&1)" "fleet desks up (or a layout change) is running"

# ---- and again: the start at sign-in and a person at the same time
"$FLEET" start --at-sign-in --once --no-proof & sign=$!
restoring() { jq -e '.phase == "restoring" and .runner.pid != '"$other" "$FLEET_STATE/pause.json"; }
t "the start at sign-in restores" waitfor restoring
run "$FLEET" restore --no-proof
eq "fleet restore typed meanwhile ends well" 0 "$rc" || printf '    %s\n' "$out"
has "and says who does it" "$out" "start-at-sign-in.log"
wait "$sign"; eq "so does the start at sign-in" 0 "$?"
has "the fleet is back" "$(cat "$SLOG")" "the fleet is back" || tail -30 "$SLOG"
for n in $DESKS NIPLAIN NIGOAL NIWAIT NIDONE NITIMER; do
  t "$n is back" up "$n"
  eq "$n runs its own session" "$(awk 'NR == 1 {print $2}' "$T/typed/$n.starts")" "$(tail -1 "$T/typed/$n.starts" | awk '{print $2}')"
done
t "NIGONE stays stopped" down NIGONE
t "the pause is over" test ! -e "$FLEET_STATE/pause.json"; t "the record is closed" test ! -e "$REC"
s1="$(starts ROUTE) $(starts NIPLAIN)"
run "$FLEET" restore --no-proof; eq "one more restore starts nobody" "0 $s1" "$rc $(starts ROUTE) $(starts NIPLAIN)"

t "NIPARK, parked with a message waiting, is opened for it" waitfor up NIPARK
run "$FLEET" ls --alive
eq "fleet ls --alive shows what runs" "AUTH DECIDE INBOX NIDONE NIGOAL NIPARK NIPLAIN NITIMER NIWAIT OUTBOX ROUTE " "$(printf '%s\n' "$out" | awk '/ cli=/ {print $1}' | sort | tr '\n' ' ')"
eq "plain fleet ls still shows every lane" 12 "$("$FLEET" ls | grep -c ' cli=')"

# ---- no flood: what was due in the night comes once
for i in 1 2 3; do run "$FLEET" tick; ticked=$out; done; run "$FLEET" tick --hooks-only
for n in NIPLAIN NIPARK; do
  eq "$n has its message once" 1 "$(lines "$n" 'evening note')"; eq "$n got one pointer" 1 "$(lines "$n" 'waited in your inbox')"
done
for i in 1 2; do waitfor once NIPLAIN "night job $i"; done  # the watcher looks every second here
run "$FLEET" tick
for i in 1 2; do eq "night job $i came back once" 1 "$(lines NIPLAIN "night job $i")"; done
for n in AUTH DECIDE; do w=$(lines "$n" 'WAKE (roles.toml'); eq "$n, just started, gets no wake for the night" 0 "$w"; done
hasnt "nobody is told a wake is overdue" "$(cat "$FLEET_STATE"/inbox/*.jsonl)" "is overdue"
hasnt "no lane counts as stalled after its night" "$ticked" "park-stalled"
for n in NIPLAIN NIGOAL NIDONE NITIMER; do has "tick shows $n" "$ticked" "$n "; hasnt "tick would not park $n" "$(printf '%s\n' "$ticked" | grep "^$n ")" " park"; done
python3 "$T/age.py" 2 - "$FLEET_STATE" "$FLEET_CLAUDE_HOME"; run "$FLEET" tick; run "$FLEET" tick
for n in AUTH DECIDE; do eq "control: $n gets one after two quiet hours" 1 "$(lines "$n" 'WAKE (roles.toml')"; done

# ---- the power goes with no fleet prepare-restart: no record. The desks come back, then the lanes with an active goal
all_idle
night; old_lock
run "$FLEET" start --at-sign-in --once --no-proof; eq "after a power cut the start at sign-in ends well" 0 "$rc"
for n in $DESKS; do t "$n is back after the power cut" up "$n"; done
run "$FLEET" restore --no-proof; eq "fleet restore ends well" 0 "$rc" || printf '    %s\n' "$out"
t "NIGOAL is back" up NIGOAL
has "a lane with no active goal is named as skipped" "$(printf '%s\n' "$out" | grep "^NIPLAIN ")" "skip"
t "and stays down for fleet reopen" down NIPLAIN

while read -r p; do kill "$p" 2>/dev/null; done < "$T/others"
[ "$FAILS" = 0 ] && echo "OK all" || echo "$FAILS FAILED"
[ "$FAILS" = 0 ]
