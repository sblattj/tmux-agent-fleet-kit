#!/usr/bin/env bash
# Issue #935, build row B1 (docs/design/needs-desktop-host-lane.md, Tests 1, 2, 3 and 12): fleet launch --needs desktop.
#  1. --needs desktop is accepted; the usage text and the unknown --needs message list it.
#  2. No --cli gives claude; an explicit non-Claude CLI is refused.
#  3. Each preflight refusal (CLI not claude, another desktop lane live (a live roster row or a session on the desk tmux
#     socket), transport not tmux, no desktop.apps in the goal file, a reopen, a claude that predates hook onFailure,
#     a host that is not macOS 14+), and two launches at once: one holds the lock, the other is refused. A refused
#     launch never runs `open` and never makes a tmux window, pane or session: the only tmux call it may make is the
#     read-only `list-sessions` probe on the desk socket (stub tmux logs argv, stub open logs argv).
# 12. fleet move refuses a desktop lane on every path, including the ones main lets through (claude to claude,
#     --back to claude).
# Also: fleet reopen refuses a desktop lane, fleet desktop check prints one line per check, fleet-goal checks the
# desktop keys. Launches here are dry runs only (Q1239 a), so the roster's needs=desktop (the launcher's generic needs
# write) is not exercised; the move and reopen refusals stop before anything starts. Own mktemp dir, own tmux sockets, own FLEET_STATE, lane
# names DSK*. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX XDG_CONFIG_HOME
FLEET=$HERE/../bin/fleet
GOALBIN=$HERE/../bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetdesktop.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/reap_run_procs.sh"
TMUX_TMPDIR=$(mktemp -d /tmp/dskt.XXXXXX); export TMUX_TMPDIR  # short: a socket path has a ~104 byte limit
export FLEET_TMUX_SOCKET=dsk-fleet-$$ FLEET_TMUX_SESSION=dsksess FLEET_DESK_TMUX_SOCKET=dsk-desk-$$
cleanup() {
  local rc=$?
  [ -z "${HOLD_PID:-}" ] || kill "$HOLD_PID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" "$FLEET_DESK_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}" "${TMUX_TMPDIR:?}"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM; trap 'exit 129' HUP; trap 'exit 130' INT
export HOME=$T/home
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=5
export FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_KIRO_BIN=$HERE/stubs/kiro FLEET_AGY_BIN=$HERE/stubs/agy
export KIRO_HOME=$T/kiro CODEX_HOME=$T/codex FLEET_AGY_HOME=$T/agy
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$KIRO_HOME" "$CODEX_HOME" "$FLEET_AGY_HOME" "$T/bin" "$T/work"
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}}' > "$FLEET_STATE/watch.json"

# Stubs, first on PATH. tmux and open log argv; tmux then runs the next tmux on PATH (the kit's guard shim included).
# uname -s, sw_vers and claude --version answer from FAKE_* so the host checks run the same on Linux CI.
REALPATH=$PATH
cat > "$T/bin/tmux" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/tmux.log"
PATH='$REALPATH' exec tmux "\$@"
EOF
cat > "$T/bin/open" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/open.log"
EOF
cat > "$T/bin/uname" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = -s ]; then echo "\${FAKE_UNAME:-Darwin}"; exit 0; fi
PATH='$REALPATH' exec uname "\$@"
EOF
cat > "$T/bin/sw_vers" <<'EOF'
#!/usr/bin/env bash
case ${1:-} in -productVersion) echo "${FAKE_SWVERS:-27.2.1}" ;; *) echo "ProductVersion: ${FAKE_SWVERS:-27.2.1}" ;; esac
EOF
cat > "$T/bin/claude-stub" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = --version ]; then
  if [ -n "\${FAKE_CLAUDE_HOLD:-}" ]; then  # the two-at-once case: say it is inside the lock, wait for the release file
    : > "\$FAKE_CLAUDE_HOLD.entered"; i=0
    while [ ! -e "\$FAKE_CLAUDE_HOLD.release" ] && [ "\$i" -lt 300 ]; do sleep 0.1; i=\$((i+1)); done
  fi
  echo "\${FAKE_CLAUDE_VERSION:-2.1.353} (Claude Code)"; exit 0
fi
exec "$HERE/stubs/claude" "\$@"
EOF
chmod +x "$T/bin/tmux" "$T/bin/open" "$T/bin/uname" "$T/bin/sw_vers" "$T/bin/claude-stub"
export PATH=$T/bin:$PATH
export FLEET_CLAUDE_BIN=$T/bin/claude-stub

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
roster() { python3 "$HERE/../lib/fleet_roster.py" merge "$1" "$2" >/dev/null; }

# A goal file with desktop.apps, and one without
"$GOALBIN" new "$T/desk.goal.json" --goal 'Desktop lane test goal' --report-to ROUTE >/dev/null
python3 - "$T/desk.goal.json" <<'EOF'
import json, sys
p = sys.argv[1]; d = json.load(open(p)); d['desktop'] = {'apps': ['TextEdit'], 'trust': 0}; json.dump(d, open(p, 'w'), indent=2)
EOF
"$GOALBIN" condition "$T/desk.goal.json" > "$T/desk.cond.txt"
"$GOALBIN" new "$T/plain.goal.json" --goal 'Plain lane test goal' --report-to ROUTE >/dev/null
"$GOALBIN" condition "$T/plain.goal.json" > "$T/plain.cond.txt"
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

dry() { # NAME [flags...] -- goal|prompt FILE: stdout $OUT, stderr $ERR, exit $RC; tmux/open logs reset first
  local name=$1; shift
  local flags=() ; while [ "$1" != -- ]; do flags+=("$1"); shift; done; shift
  : > "$T/tmux.log"; : > "$T/open.log"
  RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T/work" ${flags[@]+"${flags[@]}"} "$name" "$@" 2>"$T/err") || RC=$?
  ERR=$(cat "$T/err")
  echo "  $name: rc=$RC err=[$(printf '%s\n' "$ERR" | grep -m1 -E '^(FAIL|fleet: CLI)' || true)]"
}
cliline() { printf '%s\n' "$OUT" | grep -m1 '^## cli ' || true; }
nothing_started() { # a refused launch: no open call, and no tmux call but the desk socket's read-only list-sessions
  [ ! -s "$T/open.log" ] && ! grep -vE "^-L $FLEET_DESK_TMUX_SOCKET list-sessions" "$T/tmux.log" | grep -qE 'new-session|new-window|split-window|send-keys|respawn'
}
refused() { # label needle: rc 1, the FAIL names the needle, nothing started
  t "$1: refused" test "$RC" != 0
  t "$1: the refusal says $2" has "$ERR" "$2"
  t "$1: nothing started (no open, no tmux window or session)" nothing_started
}

# ---- control: --needs monitor is accepted on main and after (the harness itself works)
dry DSKC0 --needs monitor -- goal "$T/plain.cond.txt"
t "control: --needs monitor dry run exits 0" test "$RC" = 0

# ---- 1. accepted, listed in usage and in the unknown message
dry DSK1 --needs desktop -- goal "$T/desk.cond.txt"
t "1: --needs desktop dry run exits 0" test "$RC" = 0
t "1: --needs desktop dry run prints its script" has "$OUT" "## script "
USAGE=$("$FLEET" launch --help 2>&1 || true)
t "1: usage lists --needs ...desktop" bash -c 'printf "%s" "$1" | grep -E -- "--needs [a-z,]*desktop"' _ "$USAGE"
dry DSK1B --needs telepathy -- goal "$T/desk.cond.txt"
t "1: unknown --needs lists desktop" has "$ERR" "unknown --needs telepathy (browser, monitor, desktop)"
t "1: the lock is released after a dry run" test ! -e "$FLEET_STATE/desktop/.lock"

# ---- 2. CLI rule
printf '[cli]\nworker = "codex"\n' > "$FLEET_CONFIG_DIR/roles.toml"
dry DSK2 --needs desktop -- goal "$T/desk.cond.txt"
t "2: no --cli with a codex default: claude" has "$(cliline)" "## cli claude source=fallback"
t "2: the fallback reason names desktop" has "$(cliline)" "desktop"
rm -f "$FLEET_CONFIG_DIR/roles.toml"
dry DSK2B --needs desktop -- goal "$T/desk.cond.txt"
t "2: no --cli, no roles.toml: claude" has "$(cliline)" "## cli claude source=kit"
for c in codex opencode kiro agy; do
  dry DSK2$c --cli "$c" --needs desktop -- goal "$T/desk.cond.txt"
  refused "2: explicit --cli $c" "--needs desktop needs claude"
done

# ---- 3. preflight refusals, one at a time
dry DSK3T --needs desktop --transport acp -- goal "$T/desk.cond.txt"
refused "3: transport acp" "--needs desktop: transport must be tmux"
dry DSK3G --needs desktop -- goal "$T/plain.cond.txt"
refused "3: goal file without desktop.apps" "desktop.apps"
dry DSK3P --needs desktop -- prompt "$T/prompt.txt"
refused "3: prompt mode (no goal file)" "desktop.apps"
roster DSK3R '{"cli":"claude","role":"worker","status":"parked","session_id":"0b0e0c0a-0000-4000-8000-000000000001","needs":"desktop"}'
dry DSK3R --needs desktop -- resume 0b0e0c0a-0000-4000-8000-000000000001
refused "3: a resume (reopen)" "--needs desktop: a desktop lane does not reopen"
FAKE_CLAUDE_VERSION=2.1.352 dry DSK3V --needs desktop -- goal "$T/desk.cond.txt"
refused "3: claude 2.1.352 predates onFailure" "2.1.353"
FAKE_CLAUDE_VERSION=2.2.0 dry DSK3V2 --needs desktop -- goal "$T/desk.cond.txt"
t "3: claude 2.2.0 passes the version check" test "$RC" = 0
FAKE_UNAME=Linux dry DSK3L --needs desktop -- goal "$T/desk.cond.txt"
refused "3: a Linux host" "macOS 14"
FAKE_SWVERS=13.6 dry DSK3M --needs desktop -- goal "$T/desk.cond.txt"
refused "3: macOS 13.6" "macOS 14"
FAKE_SWVERS=14.0 dry DSK3M2 --needs desktop -- goal "$T/desk.cond.txt"
t "3: macOS 14.0 passes the host check" test "$RC" = 0

# another desktop lane: a live roster row whose pane runs its own launch script (a real pane on this test's own fleet
# socket, so the kit's pane-owner check reads it as the lane's); a gone pane and a parked row do not block
mkdir -p "$FLEET_STATE/launch"; printf 'sleep 300\n' > "$FLEET_STATE/launch/DSKLIVE.sh"
LPANE=$(PATH=$REALPATH tmux -L "$FLEET_TMUX_SOCKET" new-session -d -P -F '#{pane_id}' -s "$FLEET_TMUX_SESSION" "bash $FLEET_STATE/launch/DSKLIVE.sh")
roster DSKLIVE '{"cli":"claude","role":"worker","status":"live","pane":"'"$LPANE"'","needs":"desktop"}'
dry DSK3D --needs desktop -- goal "$T/desk.cond.txt"
refused "3: another live desktop lane in the roster" "DSKLIVE"
kill_own_tmux "$FLEET_TMUX_SOCKET" >/dev/null 2>&1
dry DSK3D1 --needs desktop -- goal "$T/desk.cond.txt"
t "3: a live row whose pane is gone does not block" test "$RC" = 0
roster DSKLIVE '{"status":"parked"}'
dry DSK3D2 --needs desktop -- goal "$T/desk.cond.txt"
t "3: a parked desktop lane does not block" test "$RC" = 0
# another desktop lane: a session on the desk socket (a real tmux server on this test's own socket)
PATH=$REALPATH tmux -L "$FLEET_DESK_TMUX_SOCKET" new-session -d -s DSKOTHER 'sleep 300'
dry DSK3S --needs desktop -- goal "$T/desk.cond.txt"
refused "3: a session on the desk socket" "DSKOTHER"
kill_own_tmux "$FLEET_DESK_TMUX_SOCKET" >/dev/null 2>&1

# two launches at once: A holds the lock (its claude --version waits), B is refused, then A finishes
HOLD=$T/hold
FAKE_CLAUDE_HOLD=$HOLD "$FLEET" launch --dry-run --dir "$T/work" --needs desktop DSK3A goal "$T/desk.cond.txt" >"$T/a.out" 2>"$T/a.err" &
HOLD_PID=$!
i=0; while [ ! -e "$HOLD.entered" ] && [ "$i" -lt 200 ]; do sleep 0.1; i=$((i+1)); done
t "3: launch A is inside the lock" test -e "$HOLD.entered"
dry DSK3B --needs desktop -- goal "$T/desk.cond.txt"
refused "3: launch B while A holds the lock" "another --needs desktop launch holds the lock"
: > "$HOLD.release"
ARC=0; wait "$HOLD_PID" || ARC=$?; HOLD_PID=
t "3: launch A finishes (exit 0)" test "$ARC" = 0
t "3: the lock is released after A" test ! -e "$FLEET_STATE/desktop/.lock"
# a lock left by a dead launch is taken over
sh -c 'exit 0' & DEADPID=$!; wait "$DEADPID"
mkdir -p "$FLEET_STATE/desktop/.lock"; echo "$DEADPID" > "$FLEET_STATE/desktop/.lock/pid"
dry DSK3X --needs desktop -- goal "$T/desk.cond.txt"
t "3: a dead launch's lock is taken over" test "$RC" = 0

# ---- roster field and reopen refusal
roster DSKRO '{"cli":"claude","role":"worker","status":"parked","dir":"'"$T/work"'","session_id":"0b0e0c0a-0000-4000-8000-000000000002","needs":"desktop","goalFile":"'"$T/desk.goal.json"'"}'
: > "$T/tmux.log"; : > "$T/open.log"
RC=0; ERR=$("$FLEET" reopen DSKRO 2>&1 >/dev/null) || RC=$?
echo "  reopen DSKRO: rc=$RC err=[$(printf '%s\n' "$ERR" | grep -m1 FAIL || true)]"
refused "reopen of a desktop lane" "a desktop lane does not reopen"
t "reopen: the row stays parked" test "$(jq -r '.DSKRO.status' "$FLEET_STATE/roster.json")" = parked

# ---- 12. fleet move refuses a desktop lane on every path
roster DSKMV '{"cli":"claude","role":"worker","status":"parked","dir":"'"$T/work"'","session_id":"0b0e0c0a-0000-4000-8000-000000000003","needs":"desktop","goalFile":"'"$T/desk.goal.json"'"}'
PATH=$REALPATH tmux -L "$FLEET_TMUX_SOCKET" new-session -d -s "$FLEET_TMUX_SESSION" 'sleep 300'  # panes can be read
for c in codex claude; do
  RC=0; MOUT=$("$FLEET" move DSKMV --cli "$c" --dry-run 2>&1) || RC=$?
  echo "  move --cli $c: rc=$RC [$(printf '%s\n' "$MOUT" | tail -1)]"
  t "12: move --cli $c of a desktop lane is refused" test "$RC" != 0
  t "12: move --cli $c names the desktop rule" has "$MOUT" "a desktop lane does not move"
done
roster DSKMV '{"cli":"codex","session_id":"0b0e0c0a-0000-4000-8000-000000000004","cliMoves":[{"cli":"claude","session_id":"0b0e0c0a-0000-4000-8000-000000000003"}]}'
RC=0; MOUT=$("$FLEET" move DSKMV --back --dry-run 2>&1) || RC=$?
echo "  move --back: rc=$RC [$(printf '%s\n' "$MOUT" | tail -1)]"
t "12: move --back to claude of a desktop lane is refused" test "$RC" != 0
t "12: move --back names the desktop rule" has "$MOUT" "a desktop lane does not move"
t "12: move --back prints no DRY RUN plan" hasnt "$MOUT" "DRY RUN"
kill_own_tmux "$FLEET_TMUX_SOCKET" >/dev/null 2>&1

# ---- fleet-goal desktop keys
gcheck() { # label json-fragment expect(ok|bad)
  "$GOALBIN" new "$T/g.json" --goal 'g' --report-to ROUTE >/dev/null 2>&1 || true
  python3 -c 'import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["desktop"]=json.loads(sys.argv[2]); json.dump(d,open(p,"w"))' "$T/g.json" "$2"
  local rc=0; "$GOALBIN" check "$T/g.json" >/dev/null 2>&1 || rc=$?
  if [ "$3" = ok ]; then t "fleet-goal: $1 is valid" test "$rc" = 0; else t "fleet-goal: $1 is refused" test "$rc" != 0; fi
  rm -f "$T/g.json"
}
gcheck 'desktop.apps ["TextEdit"], trust 2' '{"apps":["TextEdit"],"trust":2}' ok
gcheck 'desktop.apps []' '{"apps":[]}' bad
gcheck 'desktop.apps "TextEdit" (not a list)' '{"apps":"TextEdit"}' bad
gcheck 'desktop.trust 4' '{"apps":["TextEdit"],"trust":4}' bad
gcheck 'desktop with an unknown key' '{"apps":["TextEdit"],"level":1}' bad

# ---- fleet desktop check: read-only, one line per check, never the TCC database
: > "$T/tmux.log"; : > "$T/open.log"
RC=0; COUT=$("$FLEET" desktop check --goal "$T/desk.goal.json" 2>&1) || RC=$?
printf '%s\n' "$COUT" | sed 's/^/  check: /'
t "desktop check: exit 0 on a good host" test "$RC" = 0
for k in "OK host macOS 27.2.1" "OK claude 2.1.353" "OK lock free" "OK desktop lanes none live" "OK goal desktop.apps TextEdit" "NOT CHECKED grants"; do
  t "desktop check: line '$k'" has "$COUT" "$k"
done
t "desktop check: nothing started" nothing_started
RC=0; COUT=$(FAKE_SWVERS=13.1 "$FLEET" desktop check 2>&1) || RC=$?
t "desktop check: an old macOS exits 1" test "$RC" = 1
t "desktop check: an old macOS prints FAIL host" has "$COUT" "FAIL host"
t "desktop check: never reads TCC" bash -c '! grep -n "TCC\.db\|tccutil" "$1/bin/fleet" | grep -v "^[0-9]*: *#"' _ "$HERE/.."

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
