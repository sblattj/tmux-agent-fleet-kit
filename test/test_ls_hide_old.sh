#!/usr/bin/env bash
# test_ls_hide_old.sh (issue #323): fleet ls and the fleet tick text table hide old quiet rows (parked workers and
# probes, goal not active, no new mail, idle over FLEET_LS_HIDE_SECS) with a footer counting them; --all shows every
# row; tick --json is unchanged. Private tmux socket, temp FLEET_STATE and CLI homes, a fixed clock (FLEET_NOW).
# One PASS/FAIL line per assertion; exit 1 on any FAIL.
. "$(dirname "$0")/scrub_secret_env.sh"
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
command -v tmux >/dev/null 2>&1 || { echo "FAIL tmux is required"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-lshide.XXXXXX")
SOCK=fleet-test-lshide-$$
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=$SOCK FLEET_TMUX_SESSION=lshidetest
export FLEET_CLAUDE_HOME=$T/claude FLEET_CLAUDE_JSON=$T/claude.json CODEX_HOME=$T/codex KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy XDG_CONFIG_HOME=$T/xdg FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1 FLEET_NOW=2000000000
unset FLEET_ROLE FLEET_NAME TMUX FLEET_LS_HIDE_SECS FLEET_STALE_SECS
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
fails=0
t() { local l=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $l"; else echo "FAIL $l"; fails=$((fails + 1)); fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want '$3' got '$2')"; fails=$((fails + 1)); fi; }
has() { printf '%s\n' "$1" | grep -qF -- "$2"; }
row() { printf '%s\n' "$1" | grep -q "^$2 "; }
F=$ROOT/bin/fleet
N=$FLEET_NOW
iso() { python3 -c 'import sys,time; print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(sys.argv[1]))))' "$1"; }
D3=$(iso $((N - 3 * 86400))); H1=$(iso $((N - 3600)))

tmux -L "$SOCK" -f /dev/null new-session -d -s lshidetest -n home 'sleep 600'
live=$(tmux -L "$SOCK" list-panes -t lshidetest -F '#{pane_id}' | head -1)
mkdir -p "$FLEET_STATE/inbox" "$FLEET_CLAUDE_HOME"
# every row is claude with a session that has no transcript, so the goal state is the roster goalState
jq -n --arg live "$live" --arg d3 "$D3" --arg h1 "$H1" '
  def w(st; gs): {cli: "claude", role: "worker", status: st, goalState: gs, pane: "%9001", session_id: "s"};
  {
    "lsh-desk":        ({cli: "claude", role: "decide", status: "parked", pane: "%9001", session_id: "s", lastActive: $d3}),
    "lsh-olddone":     (w("parked"; "achieved") + {lastActive: $d3, parkedAt: $d3}),
    "lsh-oldprobe":    (w("parked"; "none") + {role: "probe", at: $d3}),
    "lsh-oldstopped":  (w("parked"; "stopped") + {lastActive: $d3}),
    "lsh-oldactive":   (w("parked"; "active") + {lastActive: $d3}),
    "lsh-oldnewmail":  (w("parked"; "achieved") + {lastActive: $d3}),
    "lsh-oldoldmail":  (w("parked"; "achieved") + {lastActive: $d3}),
    "lsh-newdone":     (w("parked"; "achieved") + {lastActive: $h1}),
    "lsh-newparkedat": (w("parked"; "achieved") + {lastActive: $d3, parkedAt: $h1}),
    "lsh-notime":      (w("parked"; "achieved")),
    "lsh-livew":       (w("live"; "active") + {pane: $live, lastActive: $d3}),
    "lsh-deadlive":    (w("live"; "achieved") + {lastActive: $d3}),
    "lsh-retired":     ({cli: "claude", role: "listener", status: "parked", pane: "%9001", session_id: "s", lastActive: $d3})
  }' > "$FLEET_STATE/roster.json"
printf '{"from":"ROUTE","text":"x","at":"%s"}\n' "$H1" > "$FLEET_STATE/inbox/lsh-oldnewmail.jsonl"
printf '{"from":"ROUTE","text":"x","at":"%s"}\n' "$D3" > "$FLEET_STATE/inbox/lsh-oldoldmail.jsonl"
HIDDEN="lsh-olddone lsh-oldprobe lsh-oldstopped lsh-oldoldmail"
SHOWN="lsh-desk lsh-oldactive lsh-oldnewmail lsh-newdone lsh-newparkedat lsh-notime lsh-livew lsh-deadlive lsh-retired"

# ---- fleet ls default: old quiet rows hidden, one footer line counts them
LS=$("$F" ls 2>&1)
for n in $HIDDEN; do t "ls hides $n" bash -c '! printf "%s\n" "$1" | grep -q "^$2 "' _ "$LS" "$n"; done
for n in $SHOWN; do t "ls shows $n" row "$LS" "$n"; done
eq "ls footer counts the hidden rows" "$(printf '%s\n' "$LS" | grep -c 'quiet lanes hidden')" 1
t "ls footer says 4 and how to see them" has "$LS" "(4 quiet lanes hidden: parked, goal not active, no new mail, idle over 24h (FLEET_LS_HIDE_SECS); --all shows them)"

# ---- --all: every row, no footer
ALL=$("$F" ls --all 2>&1)
for n in $HIDDEN $SHOWN; do t "ls --all shows $n" row "$ALL" "$n"; done
t "ls --all prints no footer" bash -c '! printf "%s\n" "$1" | grep -q "quiet lane"' _ "$ALL"

# ---- the cutoff is configurable
WIDE=$(FLEET_LS_HIDE_SECS=$((7 * 86400)) "$F" ls 2>&1)
for n in $HIDDEN; do t "FLEET_LS_HIDE_SECS=7d shows $n" row "$WIDE" "$n"; done
t "FLEET_LS_HIDE_SECS=7d prints no footer" bash -c '! printf "%s\n" "$1" | grep -q "quiet lane"' _ "$WIDE"
SHORT=$(FLEET_LS_HIDE_SECS=600 "$F" ls 2>&1)
t "FLEET_LS_HIDE_SECS=600 also hides lsh-newdone" bash -c '! printf "%s\n" "$1" | grep -q "^lsh-newdone "' _ "$SHORT"
t "FLEET_LS_HIDE_SECS=600 still shows the desk" row "$SHORT" lsh-desk

# ---- fail open: a broken filter shows every row
BAD=$(FLEET_LS_HIDE_SECS=notanumber "$F" ls 2>&1)
for n in $HIDDEN; do t "broken filter: ls still shows $n" row "$BAD" "$n"; done

# ---- an unknown flag is refused
"$F" ls --bogus >/dev/null 2>&1; rc=$?
t "ls --bogus exits non-zero" test "$rc" -ne 0

# ---- fleet tick: the text table hides the same rows; --all and --json show them all
TK=$("$ROOT/bin/fleet" tick --no-hooks 2>&1)
for n in $HIDDEN; do t "tick hides $n" bash -c '! printf "%s\n" "$1" | grep -q "^$2 "' _ "$TK" "$n"; done
for n in $SHOWN; do t "tick shows $n" row "$TK" "$n"; done
t "tick footer says 4" has "$TK" "(4 quiet lanes hidden:"
TKA=$("$ROOT/bin/fleet" tick --no-hooks --all 2>&1)
for n in $HIDDEN; do t "tick --all shows $n" row "$TKA" "$n"; done
t "tick --all prints no footer" bash -c '! printf "%s\n" "$1" | grep -q "quiet lane"' _ "$TKA"
eq "tick --json keeps every row" "$("$ROOT/bin/fleet" tick --json --no-hooks 2>/dev/null | jq length)" 13

# ---- a running side run keeps its old quiet parent shown (its "  -> S1" line needs the parent row)
jq --arg d3 "$D3" '. + {"lsh-oldside": {cli: "claude", role: "worker", status: "parked", goalState: "achieved",
  pane: "%9001", session_id: "s", lastActive: $d3}}' "$FLEET_STATE/roster.json" > "$T/r0" && mv "$T/r0" "$FLEET_STATE/roster.json"
sleep 300 & SPID=$!
python3 "$ROOT/lib/fleet_side.py" start --parent lsh-oldside --host codex --pid "$SPID" >/dev/null 2>&1
SL=$("$F" ls 2>&1)
t "side run: ls shows its old parked parent" row "$SL" lsh-oldside
t "side run: ls shows the child line under it" bash -c 'printf "%s\n" "$1" | grep -A1 "^lsh-oldside " | tail -1 | grep -q "^  -> S1 "' _ "$SL"
t "side run: tick shows the parent" row "$("$ROOT/bin/fleet" tick --no-hooks 2>&1)" lsh-oldside
kill "$SPID" 2>/dev/null; wait "$SPID" 2>/dev/null
python3 "$ROOT/lib/fleet_side.py" stop-parent lsh-oldside >/dev/null 2>&1
t "side run ended: ls hides the parent again" bash -c '! printf "%s\n" "$1" | grep -q "^lsh-oldside "' _ "$("$F" ls 2>&1)"

# ---- every row hidden: the footer, never (no lanes)
jq '{"lsh-olddone": ."lsh-olddone"}' "$FLEET_STATE/roster.json" > "$T/r1" && mv "$T/r1" "$FLEET_STATE/roster.json"
ONE=$("$F" ls 2>&1)
t "all hidden: no (no lanes)" bash -c '! printf "%s\n" "$1" | grep -q "(no lanes)"' _ "$ONE"
t "all hidden: singular footer" has "$ONE" "(1 quiet lane hidden:"
TK1=$("$ROOT/bin/fleet" tick --no-hooks 2>&1)
t "tick all hidden: no (no lanes)" bash -c '! printf "%s\n" "$1" | grep -q "(no lanes)"' _ "$TK1"
t "tick all hidden: singular footer" has "$TK1" "(1 quiet lane hidden:"

echo "$fails failure(s)"
[ "$fails" -eq 0 ]
