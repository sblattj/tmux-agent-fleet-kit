#!/usr/bin/env bash
# Issue #935, build row B2a (docs/design/needs-desktop-host-lane.md, Tests 4 and 5): what fleet launch --needs desktop
# starts.
#  4. The launch runs `open -a Terminal <script>`; the script exports FLEET_MESH and starts the lane in its own tmux
#     server (`tmux -L <desk socket> new-session -d -s <lane>`); the lane's fleet pane runs
#     `tmux -L <desk socket> attach -t =<lane>`; the claude command has `--tools Read --strict-mcp-config` and an MCP
#     file naming only fleet (and computer-use, the built-in server), and no --plugin-dir; the lane settings carry the
#     desktop overlay (a PreToolUse hook on every tool, the kit's absolute gate path, onFailure block, no FLEET_MESH
#     guard) and the worker role's own hooks.
#  5. Mesh: a wake and a pane capture reach a lane whose fleet pane is an attach client: the wake's keys land in the
#     claude that runs on the desk socket, and a capture of the fleet pane shows that claude's screen. A plain lane
#     launched the same way is the control (it passes before and after B2a).
# Never a real Terminal window: `open` is a stub first on PATH (checked before the first real launch) that runs the
# script under bash with no tty, on this test's own desk socket and TMUX_TMPDIR. claude is a stub too. Own mktemp dir,
# own tmux sockets, own FLEET_STATE, lane names DKL*. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX TMUX_PANE XDG_CONFIG_HOME
FLEET=$ROOT/bin/fleet
GOALBIN=$ROOT/bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetdesklaunch.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/reap_run_procs.sh"
TMUX_TMPDIR=$(mktemp -d /tmp/dklt.XXXXXX); export TMUX_TMPDIR  # short: a socket path has a ~104 byte limit
export FLEET_TMUX_SOCKET=dkl-fleet-$$ FLEET_TMUX_SESSION=dklsess FLEET_DESK_TMUX_SOCKET=dkl-desk-$$
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" "$FLEET_DESK_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}" "${TMUX_TMPDIR:?}"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM; trap 'exit 129' HUP; trap 'exit 130' INT
export HOME=$T/home
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=20
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/bin" "$T/work"
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}}' > "$FLEET_STATE/watch.json"

# Stubs, first on PATH. tmux and open log argv; tmux then runs the next tmux on PATH. open -a Terminal SCRIPT runs
# SCRIPT under bash in the background with no tty, as Terminal would run it in a window, and returns at once.
REALPATH=$PATH
cat > "$T/bin/tmux" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/tmux.log"
PATH='$REALPATH' exec tmux "\$@"
EOF
cat > "$T/bin/open" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/open.log"
if [ -z "\${DKL_OPEN_NOOP:-}" ] && [ "\${1:-}" = -a ] && [ "\${2:-}" = Terminal ] && [ -f "\${3:-}" ]; then
  nohup bash "\$3" </dev/null >>"$T/open-run.log" 2>&1 &
fi
exit 0
EOF
cat > "$T/bin/uname" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = -s ]; then echo Darwin; exit 0; fi
PATH='$REALPATH' exec uname "\$@"
EOF
cat > "$T/bin/sw_vers" <<'EOF'
#!/usr/bin/env bash
case ${1:-} in -productVersion) echo 27.2.1 ;; *) echo "ProductVersion: 27.2.1" ;; esac
EOF
# claude: --version for the preflight; otherwise record argv and pid, write the transcript the proof waits for (with
# the goal line), print a marker, then log every line typed into it (a wake) and redraw an idle prompt row.
cat > "$T/bin/claude-stub" <<'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = --version ]; then echo "2.1.353 (Claude Code)"; exit 0; fi
n=${FLEET_NAME:-none}
printf '%s\n' "$@" > "$FLEET_STATE/dkl-stub.$n.argv"
echo $$ > "$FLEET_STATE/dkl-stub.$n.pid"
sid=; prev=
for a in "$@"; do [ "$prev" != --session-id ] || sid=$a; prev=$a; done
mkdir -p "$HOME/.claude/projects/dkl"
printf '{"type":"user","message":"Goal set: stub"}\n' > "$HOME/.claude/projects/dkl/${sid:-nosid}.jsonl"
# DKL6: the process stops being claude (its argv no longer names the lane) but the desk pane stays up, so the proof
# finds no claude and only the launch's own clean-up can end the desk session
if [ "$n" = DKL6 ]; then exec sleep 300; fi
echo "DKL-STUB-READY $n"
printf '> '
while IFS= read -r line; do printf '%s\n' "$line" >> "$FLEET_STATE/dkl-stub.$n.lines"; printf '> '; done
sleep 300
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
not() { ! "$@"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
section() { # dry-run output, header prefix -> the section's lines (header excluded) up to the next "## "
  printf '%s\n' "$1" | awk -v h="$2" 'index($0, h) == 1 {on=1; next} /^## / {on=0} on'
}
waitfor() { # seconds cmd... -> 0 once cmd succeeds, polled every 0.2 s
  local n=$(( $1 * 5 )) i=0; shift
  while [ "$i" -lt "$n" ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.2; i=$((i+1)); done
  return 1
}
pid_in_tree() { # pid root
  local p=$1 n=0
  while [ -n "$p" ] && [ "$p" -gt 1 ] && [ "$n" -lt 64 ]; do
    [ "$p" = "$2" ] && return 0
    p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' '); n=$((n + 1))
  done
  return 1
}

"$GOALBIN" new "$T/desk.goal.json" --goal 'Desktop launch test goal' --report-to ROUTE >/dev/null
python3 - "$T/desk.goal.json" <<'EOF'
import json, sys
p = sys.argv[1]; d = json.load(open(p)); d['desktop'] = {'apps': ['TextEdit'], 'trust': 1}; json.dump(d, open(p, 'w'), indent=2)
EOF
"$GOALBIN" condition "$T/desk.goal.json" > "$T/desk.cond.txt"
"$GOALBIN" new "$T/plain.goal.json" --goal 'Plain launch test goal' --report-to ROUTE >/dev/null
"$GOALBIN" condition "$T/plain.goal.json" > "$T/plain.cond.txt"

# ---- 4, dry run: everything the launch would write and run, printed
: > "$T/open.log"
RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T/work" --needs desktop DKL4 goal "$T/desk.cond.txt" 2>"$T/err") || RC=$?
echo "  dry DKL4: rc=$RC err=[$(grep -m1 '^FAIL' "$T/err" || true)]"
t "4 dry: exit 0" test "$RC" = 0
t "4 dry: no open call" test ! -s "$T/open.log"
TERMSEC=$(section "$OUT" "## desktop terminal ")
t "4 dry: prints the Terminal script" test -n "$TERMSEC"
t "4 dry: the Terminal script exports FLEET_MESH (the kit's fleet_mesh.py)" has "$TERMSEC" "FLEET_MESH=$ROOT/lib/fleet_mesh.py"
t "4 dry: the Terminal script exports FLEET_STATE and the lane name" bash -c 'printf "%s" "$1" | grep -q "FLEET_STATE=" && printf "%s" "$1" | grep -q "FLEET_NAME=DKL4"' _ "$TERMSEC"
t "4 dry: the Terminal script starts session DKL4 on the desk socket" has "$TERMSEC" "-L $FLEET_DESK_TMUX_SOCKET new-session -d -s DKL4"
t "4 dry: the open line is open -a Terminal <script>" bash -c 'printf "%s\n" "$1" | grep -qE "^## desktop open open -a Terminal /.+"' _ "$OUT"
CLIENT=$(section "$OUT" "## script ")
t "4 dry: the fleet pane script attaches to =DKL4 on the desk socket" has "$CLIENT" "tmux -L $FLEET_DESK_TMUX_SOCKET attach -t =DKL4"
t "4 dry: the fleet pane script names fleet_mesh.py (has_mesh reads it)" has "$CLIENT" "fleet_mesh.py"
t "4 dry: the fleet pane script runs no claude" hasnt "$CLIENT" "claude-stub"
t "4 dry: the tmux line runs launch/DKL4.sh in the fleet session" bash -c 'printf "%s\n" "$1" | grep "^## tmux " | grep -q "launch/DKL4.sh"' _ "$OUT"
LANE=$(section "$OUT" "## desktop lane ")
t "4 dry: prints the desk lane script" test -n "$LANE"
CL=$(printf '%s\n' "$LANE" | grep -m1 'claude-stub' || true)
t "4 dry: the claude command has --tools Read" has "$CL" "--tools Read "
t "4 dry: the claude command has --strict-mcp-config" has "$CL" "--strict-mcp-config"
t "4 dry: the claude command has no --plugin-dir" hasnt "$CL" "--plugin-dir"
MCP=$(section "$OUT" "## desktop mcp ")
t "4 dry: prints the MCP file" test -n "$MCP"
t "4 dry: the MCP file has a fleet server" bash -c 'printf "%s" "$1" | jq -e ".mcpServers.fleet.args | index(\"serve\")"' _ "$MCP"
t "4 dry: the MCP file names only fleet and computer-use" bash -c 'printf "%s" "$1" | jq -e "[.mcpServers | keys[] | select(. != \"fleet\" and . != \"computer-use\")] | length == 0"' _ "$MCP"
SET=$(section "$OUT" "## settings ")
t "4 dry: settings keep the worker role's own guard hook" bash -c 'printf "%s" "$1" | jq -e "[.hooks.PreToolUse[] | select(.matcher == \"Bash|Edit|Write|NotebookEdit|MultiEdit\")] | length == 1"' _ "$SET"
t "4 dry: settings keep the worker role's PostToolUse hooks" bash -c 'printf "%s" "$1" | jq -e "[.hooks.PostToolUse[].matcher] | index(\"SendMessage\")"' _ "$SET"
GATE=$(printf '%s' "$SET" | jq -c '[.hooks.PreToolUse[] | select(.matcher == ".*") | .hooks[]] | first // empty' 2>/dev/null || true)
t "4 dry: settings carry the desktop gate hook on every tool (matcher .*)" test -n "$GATE"
t "4 dry: the gate hook runs the kit's absolute gate path" has "$GATE" "$ROOT/lib/fleet_desktop_gate.py"
t "4 dry: the gate hook fails closed (onFailure block)" bash -c 'printf "%s" "$1" | jq -e ".onFailure == \"block\""' _ "$GATE"
t "4 dry: the gate hook has no FLEET_MESH guard" hasnt "$GATE" "FLEET_MESH"
t "4 dry: the lock is released after the dry run" test ! -e "$FLEET_STATE/desktop/.lock"

# ---- 4 and 5, a real launch with every desktop-touching command stubbed
if [ "$(type -P open)" != "$T/bin/open" ]; then echo "FAIL open is not the stub ($(type -P open)); not launching"; exit 1; fi
launch() { # NAME [flags...] -- COND
  local name=$1; shift; local flags=(); while [ "$1" != -- ]; do flags+=("$1"); shift; done; shift
  RC=0; "$FLEET" launch --dir "$T/work" ${flags[@]+"${flags[@]}"} "$name" goal "$1" >"$T/$name.out" 2>&1 || RC=$?
  echo "  launch $name: rc=$RC [$(grep -m1 '^FAIL' "$T/$name.out" || true)]"
}
lines_have() { grep -qF -- "$2" "$FLEET_STATE/dkl-stub.$1.lines" 2>/dev/null; }
wake() { FLEET_STATE=$FLEET_STATE python3 "$ROOT/lib/fleet_mesh.py" send DKLTEST "$1" "$2" >/dev/null 2>&1; }

# control: a plain lane in the fleet pane gets a wake and its screen in a capture (true before and after B2a)
launch DKLC -- "$T/plain.cond.txt"
t "control: plain launch exits 0" test "$RC" = 0
CPANE=$(jq -r '.DKLC.pane // empty' "$FLEET_STATE/roster.json")
t "control: capture of the fleet pane shows the lane's screen" waitfor 10 bash -c 'tmux -L "$1" capture-pane -p -t "$2" | grep -q "DKL-STUB-READY DKLC"' _ "$FLEET_TMUX_SOCKET" "$CPANE"
wake DKLC "control ping"
t "control: the wake reaches the plain lane" waitfor 15 lines_have DKLC DKLTEST

# refusals and failed starts: each leaves no desk session behind and releases the lock
launch DKLB --needs desktop,browser -- "$T/desk.cond.txt"
t "4: --needs desktop,browser is refused" bash -c '[ "$1" != 0 ] && grep -q "takes no browser" "$2"' _ "$RC" "$T/DKLB.out"
DKL_OPEN_NOOP=1 FLEET_DESKTOP_START_TIMEOUT=2 launch DKLN --needs desktop -- "$T/desk.cond.txt"
t "4: a desk session that never starts fails the launch" bash -c '[ "$1" != 0 ] && grep -q "desk session did not start" "$2"' _ "$RC" "$T/DKLN.out"
t "4: ... and opens no fleet pane for it" bash -c '! tmux -L "$1" list-windows -a -F "#{window_name}" | grep -qx DKLN' _ "$FLEET_TMUX_SOCKET"
t "4: ... and releases the lock" test ! -e "$FLEET_STATE/desktop/.lock"
FLEET_PROOF_TIMEOUT=4 launch DKL6 --needs desktop -- "$T/desk.cond.txt"
t "4: a desktop lane whose claude never comes up fails the launch" test "$RC" != 0
t "4: ... and its desk session is ended on the desk socket" bash -c '! tmux -L "$1" has-session -t =DKL6 2>/dev/null' _ "$FLEET_DESK_TMUX_SOCKET"
t "4: ... and releases the lock" test ! -e "$FLEET_STATE/desktop/.lock"

: > "$T/open.log"
launch DKL5 --needs desktop -- "$T/desk.cond.txt"
t "4: desktop launch exits 0" test "$RC" = 0
OPENL=$(cat "$T/open.log")
t "4: the launch ran open -a Terminal <script>" bash -c 'printf "%s\n" "$1" | grep -qE "^-a Terminal /.+"' _ "$OPENL"
TSCRIPT=$(printf '%s\n' "$OPENL" | sed -n 's/^-a Terminal //p' | head -1)
t "4: the Terminal script exports FLEET_MESH" bash -c 'grep -q "export .*FLEET_MESH=" "$1"' _ "$TSCRIPT"
t "4: session DKL5 runs on the desk socket" tmux -L "$FLEET_DESK_TMUX_SOCKET" has-session -t =DKL5
PANE=$(jq -r '.DKL5.pane // empty' "$FLEET_STATE/roster.json")
PPID5=$(tmux -L "$FLEET_TMUX_SOCKET" display-message -p -t "$PANE" '#{pane_pid}' 2>/dev/null || true)
KID=$(pgrep -P "${PPID5:-0}" 2>/dev/null | head -1)
KIDCMD=$(ps -ww -o command= -p "${KID:-0}" 2>/dev/null || true)
echo "  fleet pane $PANE pid ${PPID5:-?} child: $KIDCMD"
t "4: the fleet pane runs tmux -L <desk socket> attach -t =DKL5" has "$KIDCMD" "tmux -L $FLEET_DESK_TMUX_SOCKET attach -t =DKL5"
SPID=$(cat "$FLEET_STATE/dkl-stub.DKL5.pid" 2>/dev/null || true)
DPID=$(tmux -L "$FLEET_DESK_TMUX_SOCKET" display-message -p -t "=DKL5:" '#{pane_pid}' 2>/dev/null || true)
t "4: claude runs in the desk session's pane" pid_in_tree "${SPID:-0}" "${DPID:-x}"
t "4: claude does not run in the fleet pane" not pid_in_tree "${SPID:-0}" "${PPID5:-x}"
t "4: the proof recorded claude's pid on the roster row" test "$(jq -r '.DKL5.pid // empty' "$FLEET_STATE/roster.json")" = "${SPID:-none}"
ARGV=$(cat "$FLEET_STATE/dkl-stub.DKL5.argv" 2>/dev/null || true)
t "4: claude got --tools Read" bash -c 'printf "%s\n" "$1" | grep -A1 -x -- --tools | tail -1 | grep -qx Read' _ "$ARGV"
t "4: claude got --strict-mcp-config" bash -c 'printf "%s\n" "$1" | grep -qx -- --strict-mcp-config' _ "$ARGV"
t "4: claude got no --plugin-dir" bash -c '! printf "%s\n" "$1" | grep -qx -- --plugin-dir' _ "$ARGV"
MCPA=$(printf '%s\n' "$ARGV" | grep -A1 -x -- --mcp-config | tail -1)
[ ! -f "$MCPA" ] || MCPA=$(cat "$MCPA")
t "4: claude's MCP config names only fleet and computer-use" bash -c 'printf "%s" "$1" | jq -e "(.mcpServers.fleet | type == \"object\") and ([.mcpServers | keys[] | select(. != \"fleet\" and . != \"computer-use\")] | length == 0)"' _ "$MCPA"
SETF=$(printf '%s\n' "$ARGV" | grep -A1 -x -- --settings | tail -1)
t "4: claude's settings carry the gate hook and the worker guard" bash -c 'jq -e "([.hooks.PreToolUse[] | select(.matcher == \".*\")] | length == 1) and ([.hooks.PreToolUse[] | select(.matcher == \"Bash|Edit|Write|NotebookEdit|MultiEdit\")] | length == 1)" "$1"' _ "$SETF"
t "4: the roster row says needs=desktop" test "$(jq -r '.DKL5.needs // empty' "$FLEET_STATE/roster.json")" = desktop
t "4: the lock is released after the launch" test ! -e "$FLEET_STATE/desktop/.lock"

# 5: through the attach client
# each 5 check also needs the fleet pane to be the attach client and the claude to be on the desk socket, so a lane
# that runs claude in its own fleet pane (B1) fails them
via_desk() { has "$KIDCMD" "tmux -L $FLEET_DESK_TMUX_SOCKET attach -t =DKL5" && pid_in_tree "${SPID:-0}" "${DPID:-x}"; }
cap5() { via_desk && tmux -L "$FLEET_TMUX_SOCKET" capture-pane -p -t "$PANE" | grep -q "DKL-STUB-READY DKL5"; }
t "5: capture of the fleet pane (an attach client) shows the desk claude's screen" waitfor 10 cap5
PS5=$(FLEET_STATE=$FLEET_STATE python3 "$ROOT/lib/fleet_mesh.py" pane-state "$PANE" 2>&1 || true)
echo "  pane-state $PANE: $PS5"
t "5: the mesh's pane-state reads the attach client as an empty prompt" bash -c '[ "$1" = 1 ] && printf "%s" "$2" | grep -q "^empty"' _ "$(via_desk && echo 1)" "$PS5"
wake DKL5 "desk ping"
wake5() { via_desk && lines_have DKL5 DKLTEST; }
t "5: the wake reaches the claude on the desk socket" waitfor 15 wake5

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
