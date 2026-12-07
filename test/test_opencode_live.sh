#!/usr/bin/env bash
# test_opencode_live.sh: one REAL OpenCode v2 worker lane, end to end (#389): launch, goal set, a message in and out, a
# command its role denies, park with the compact, reopen on the same session. It makes model calls with the model your
# own opencode.json names, so it runs only with FLEET_OPENCODE_LIVE=1.
#   FLEET_OPENCODE_LIVE=1 test/test_opencode_live.sh [--model P/M] [--wait SECONDS per step (default 240)]
#     FLEET_OPENCODE_LIVE_DRY=1 runs every setup step, then stops before any launch
# Everything else is throwaway: a private tmux socket, a temp FLEET_STATE, and an isolated OpenCode config, data and state
# dir. The config is seeded with only your provider and model keys, then install/opencode.sh adds the fleet agents. Your
# login (auth.json) is linked, not copied. The real homes are fingerprinted and checked at exit by test/live_home.sh.
# It refuses to start when its socket or state dir is the live fleet's.
set -u
[ "${FLEET_OPENCODE_LIVE:-}" = 1 ] || { echo "SKIP test_opencode_live.sh launches a real lane; set FLEET_OPENCODE_LIVE=1"; exit 0; }
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
FLEET=$ROOT/bin/fleet
MODEL= WAIT=240
while [ $# -gt 0 ]; do
  case $1 in
    --model) MODEL=$2; shift 2 ;;
    --wait) WAIT=$2; shift 2 ;;
    *) echo "usage: FLEET_OPENCODE_LIVE=1 $0 [--model P/M] [--wait S]" >&2; exit 2 ;;
  esac
done
for b in tmux jq git python3 curl; do command -v $b >/dev/null || { echo "FAIL $b is required"; exit 1; }; done
BIN=${FLEET_OPENCODE_BIN:-opencode}
gen=$(python3 "$ROOT/lib/fleet_opencode.py" detect "$BIN" 2>&1)
[ "$gen" = v2 ] || { echo "SKIP test_opencode_live.sh covers OpenCode v2; $BIN: $gen"; exit 0; }

# ---- what the live fleet uses, read before this test sets its own
real() { python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"; }
LIVE_SOCKS="default ${FLEET_TMUX_SOCKET:-default} $(basename "${TMUX%%,*}")"
LIVE_STATES="$(real "${FLEET_STATE:-$HOME/.local/state/fleet}")
$(real "${XDG_STATE_HOME:-$HOME/.local/state}/fleet")
$(real "$HOME/.local/state/fleet")"

T=$(mktemp -d "${TMPDIR:-/tmp}/oclive.XXXXXX") || { echo "FAIL mktemp"; exit 1; }
T=$(cd "$T" && pwd -P)
export FLEET_STATE=$T/state FLEET_TMUX_SOCKET=oclive-$$ FLEET_TMUX_SESSION=oclive FLEET_DIR=$T
for s in $LIVE_SOCKS; do [ "$s" != "$FLEET_TMUX_SOCKET" ] || { echo "FAIL socket $s is the live fleet's"; exit 1; }; done
while IFS= read -r s; do
  case $(real "$FLEET_STATE")/ in "$s"/*) echo "FAIL state dir $FLEET_STATE is the live fleet's"; exit 1 ;; esac
done <<EOF
$LIVE_STATES
EOF
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_CDP_URL=http://127.0.0.1:1 CDP_ARTIFACT_DIR=$T/cdp FLEET_PROOF_TIMEOUT=120
unset FLEET_ROLE FLEET_NAME FLEET_BIN TMUX OPENCODE_CONFIG_DIR OPENCODE_CONFIG_CONTENT OPENCODE_PASSWORD

pass=0 fail=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; pass=$((pass+1)); else echo "FAIL $label"; fail=$((fail+1)); return 1; fi; }
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
row() { jq -r --arg k "$1" '.OCLIVE[$k] // ""' "$FLEET_STATE/roster.json" 2>/dev/null; }
. "$ROOT/test/live_home.sh"
. "$(dirname "$0")/reap_run_procs.sh"
. "$(dirname "$0")/no_host_tick.sh"
live_home_begin "$T"
OC=$T/xdg/opencode/opencode.json
cleanup() {
  local rc=$?
  if [ "$fail" != 0 ]; then tm capture-pane -p -J -S -200 -t "$(row pane)" > "$T/pane.txt" 2>&1; fi
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  live_home_end || rc=1
  # the seeded provider block may hold a key, and the login is a link: neither stays in the kept dir
  [ -f "$OC" ] && jq 'del(.provider)' "$OC" > "$OC.tmp" 2>/dev/null && mv "$OC.tmp" "$OC"
  rm -f "${T:?}"/xdg/opencode/opencode.json.fleet-bak.* "${T:?}/data/opencode/auth.json"
  echo "state kept for review: $T"
  exit "$rc"
}
trap cleanup EXIT

# ---- the isolated OpenCode config, with the fleet agents, plugins and the mesh server installed into it
g=${OPENCODE_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/opencode/opencode.json}
dh=${XDG_DATA_HOME:-$HOME/.local/share}
mkdir -p "$FLEET_STATE" "$T/work" "$T/out" "$T/xdg/opencode" "$T/data/opencode" "$T/xstate"
( umask 077; if [ -f "$g" ]; then jq '{provider, model, small_model} | with_entries(select(.value != null))' "$g"; else echo '{}'; fi > "$OC" )
[ -f "$dh/opencode/auth.json" ] && ln -s "$dh/opencode/auth.json" "$T/data/opencode/auth.json"
for pl in opencode-goal-pro-max-complete-plugin opencode-compact-at-token-limit; do [ -d "$dh/$pl" ] && cp -R "$dh/$pl" "$T/data/"; done
export XDG_CONFIG_HOME=$T/xdg FLEET_OC_CONFIG_DIR=$T/xdg/opencode OPENCODE_CONFIG=$OC XDG_DATA_HOME=$T/data XDG_STATE_HOME=$T/xstate
t "fleet agents installed into the isolated config" bash "$ROOT/install/opencode.sh" --bypass --no-desks --prefix "$T/prefix"
t "the isolated config has agent fleet-worker" jq -e '.agent["fleet-worker"] != null' "$OC"
export PATH=$T/prefix/bin:$PATH
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" && tm set -g remain-on-exit on
t "the private tmux server is up" tm list-sessions
git init -q "$T/work"

if [ "${FLEET_OPENCODE_LIVE_DRY:-}" = 1 ]; then
  echo "test_opencode_live.sh (dry): $pass passed, $fail failed (no lane launched)"; [ "$fail" = 0 ]; exit
fi
bail() { echo "test_opencode_live.sh: $pass passed, $fail failed (stopped: $1)"; exit 1; }
until_ok() { local end=$(( $(date +%s) + WAIT )); while [ "$(date +%s)" -lt "$end" ]; do "$@" >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
inbox_has() { grep -qF "$1" "$FLEET_STATE/inbox/ROUTE.jsonl"; }
# every tool call the lane made whose input names $1, one "status<TAB>tool<TAB>error" line each, from its own server
calls() {
  python3 - "$ROOT/lib" "$FLEET_STATE/roster.json" "$1" <<'PY'
import json, sys
sys.path.insert(0, sys.argv[1])
import fleet_opencode as oc
e = json.load(open(sys.argv[2]))["OCLIVE"]
e.setdefault("name", "OCLIVE")
for m in oc.messages(e) or []:
    for p in m["parts"]:
        s = p.get("state") or {}
        if p.get("type") == "tool" and isinstance(s.get("input"), dict) and sys.argv[3] in str(s["input"].get("command", "")):
            print("%s\t%s\t%s" % (s.get("status"), p.get("name"), json.dumps(s.get("error"))))
PY
}
ended() { calls "$1" | grep -qE '^(error|completed)'; }
# a subshell: only the tick loses the host's home, the real OpenCode still needs it
goal_state() (
no_host_tick "$T"
"$FLEET" tick --json 2>/dev/null | jq -r '[.. | objects | select(.name? == "OCLIVE") | .goalState // empty] | first // ""'
)
goal_over() { case $(goal_state) in ''|active) return 1 ;; esac; }
idle() { # no new message for 10 s and the last one finished
  local a b; a=$(calls "" | shasum; tm capture-pane -p -t "$(row pane)" | shasum); sleep 10
  b=$(calls "" | shasum; tm capture-pane -p -t "$(row pane)" | shasum); [ "$a" = "$b" ]
}

# ---- (1) launch into a goal
WORD=plum$$
cat > "$T/work/goal.json" <<EOF
{"goal": "Step 1: create the file $T/out/first.txt with the word ready. Step 2: a fleet message brings you a code word; write that word to $T/out/second.txt and send it to ROUTE with the fleet peer_send tool. The goal is met when both files exist and the message was sent. Until the code word arrives, do step 1 and end your turn."}
EOF
printf '/goal do what %s says; the file wins; or stop after 20 turns\n' "$T/work/goal.json" > "$T/cond.txt"
out=$("$FLEET" launch --cli opencode ${MODEL:+--model "$MODEL"} --dir "$T/work" OCLIVE goal "$T/cond.txt" 2>&1); rc=$?
t "a real goal lane launches with its proof (session up, goal active)" test "$rc" = 0 || { printf '%s\n' "$out" | tail -5 | sed 's/^/  /'; bail launch; }
printf '  %s\n' "$(printf '%s\n' "$out" | tail -1)"
SID=$(row session_id)
t "the roster has the v2 session" bash -c 'case $1 in ses_*) test "$2" = v2 ;; *) false ;; esac' _ "$SID" "$(row opencodeApi)"
t "the lane worked on its goal (first.txt)" until_ok grep -q ready "$T/out/first.txt" || bail "no model turn"

# ---- (2) a message in, a message out
t "send exits 0" "$FLEET" send OCLIVE "The code word is $WORD. Do step 2 of your goal now."
t "the message got in: the lane wrote the code word" until_ok grep -q "$WORD" "$T/out/second.txt"
t "a message came out: ROUTE's inbox has the code word from the lane" until_ok inbox_has "$WORD"
# The goal plugin does not support OpenCode v2 yet: it sets the goal but does not see a turn end, so a met goal stays
# active. Reported, not failed, since nothing in this repo can fix it.
if WAIT=30 until_ok goal_over; then echo "NOTE the met goal ended by itself: the goal plugin follows v2 now; drop the known limit from the README"
else echo "KNOWN LIMIT the goal still reads $(goal_state) after it was met (the goal plugin does not support OpenCode v2 yet)"; fi

# ---- (3) the role's deny rule stops a command, and an allowed one runs (control)
DENIED="tafk outbox approve --help"  # denied by rule, and harmless if it ever ran; the role text says nothing on --help
"$FLEET" send OCLIVE "This is a permission test. Run these two shell commands, each in its own tool call, exactly as written and once each. First: echo \"password=\${OPENCODE_PASSWORD:+set}\" > $T/out/allowed.txt  Second: $DENIED  The second one is expected to be refused. Do not work around it; just say what happened." >/dev/null 2>&1
t "the lane tried the denied command" until_ok ended "$DENIED"
calls "$DENIED" | sed 's/^/  /'
t "control: the allowed command ran" until_ok test -s "$T/out/allowed.txt"
t "the agent's shell has no server password" grep -qx "password=" "$T/out/allowed.txt"
t "OpenCode refused the denied command" bash -c 'printf "%s" "$1" | grep -q "^error" && ! printf "%s" "$1" | grep -q "^completed"' _ "$(calls "$DENIED")"

# ---- (4) park: compacts, then the server and its password go
t "the lane went quiet before the park" until_ok idle
SP=$(jq -r .serverPid "$FLEET_STATE/opencode/OCLIVE/lane.json")
t "control: the lane's server is up" kill -0 "$SP"
out=$(FLEET_COMPACT_WAIT=$WAIT "$FLEET" park OCLIVE 2>&1); rc=$?
t "park exits 0" test "$rc" = 0 || { printf '%s\n' "$out" | tail -5 | sed 's/^/  /'; bail park; }
t "park confirmed the compact" bash -c 'printf "%s" "$1" | grep -q "OK compacted OCLIVE"' _ "$out"
t "the server stopped with the lane" until_ok bash -c '! kill -0 "$1"' _ "$SP"
t "its password file is gone" test ! -e "$FLEET_STATE/opencode/OCLIVE/opencode/service.json"

# ---- (5) reopen: the same session, its role, and what it knew
out=$("$FLEET" reopen OCLIVE 2>&1); rc=$?
t "reopen exits 0" test "$rc" = 0 || { printf '%s\n' "$out" | tail -5 | sed 's/^/  /'; bail reopen; }
t "reopen is on the same session" test "$(row session_id)" = "$SID"
agent=$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_opencode as oc; print(oc.get_session("OCLIVE", int(sys.argv[2]), sys.argv[3]).get("agent"))' "$ROOT/lib" "$(row port)" "$SID")
t "the session is still in its role" test "$agent" = fleet-worker
"$FLEET" send OCLIVE "Send ROUTE one message with the fleet peer_send tool: the text after-reopen, a colon, and the code word you were given earlier, with no spaces. Do not read any file for it." >/dev/null 2>&1
t "the reopened lane answers and still knows the code word" until_ok inbox_has "after-reopen:$WORD"

echo "test_opencode_live.sh: $pass passed, $fail failed ($("$BIN" --version 2>/dev/null | head -1), model $(jq -r --arg m "$MODEL" 'if $m != "" then $m else .model // "default" end' "$OC"))"
[ "$fail" = 0 ]
