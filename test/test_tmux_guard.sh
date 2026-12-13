#!/usr/bin/env bash
# own-tmux: kills its scratch servers by -S path with the real binary (the guard is under test) and proves each gone in cleanup
# test_tmux_guard.sh: issue #285, a lane's `tmux kill-server` / `kill-session` never takes down the fleet server.
# Every tmux server here is a scratch one: TMUX is unset up front, TMUX_TMPDIR is a mktemp dir, and every direct tmux
# call names its socket with -L or -S. A "fleet" server stands in for the real one; a lane env points TMUX at it the
# way a fleet pane does. Nothing live is touched.
# (1) red control: the real tmux, in the incident env (TMUX set, TMUX_TMPDIR on a sandbox), kills the server in TMUX
# (2) the guard in that env refuses the bare kill-server, the fleet session survives, stderr says why, a row is logged
# (3) other refused forms: kill-session, a prefix, a `;` chain, combined flags, -L default / env -u TMUX when the
#     fleet runs on the default socket, -S at the fleet socket
# (4) allowed forms kill only their own server: -L own, -S own, env -u TMUX with an own TMUX_TMPDIR; FLEET_TMUX_GUARD=0
# (5) everything else passes straight through (output, exit code)
# (6) the launcher keeps the guard dir first on PATH and sets FLEET_TMUX_SOCKET_PATH
# issue #681: tmux guard tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_guard.sh: tmux guard tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
unset TMUX TMUX_PANE
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
F=$SRC/bin/fleet
SHIM=$SRC/lib/pr-shim
# issue #255: inside a fleet lane PATH already holds a tmux guard (lib/pr-shim, maybe another checkout's), so REAL and
# BASEPATH would be the guard and the red control's raw kill-server is refused. Drop every pr-shim dir the way the
# guard itself does (lib/pr-shim/tmux), so the test sees the same real tmux in a lane and outside one.
_p=; _ifs=$IFS; IFS=:
for _d in $PATH; do case ${_d%/} in *pr-shim) continue ;; esac; _p=${_p:+$_p:}$_d; done
IFS=$_ifs; export PATH=$_p; unset _p _d _ifs
REAL=$(type -P tmux) || { echo "SKIP no tmux"; exit 0; }
T=$(mktemp -d /tmp/tg285.XXXXXX); T=$(cd "$T" && pwd -P)
export TMUX_TMPDIR=$T/base
mkdir -p "$TMUX_TMPDIR" "$T/sandbox" "$T/deflt" "$T/state" "$T/own"
BASEPATH=$PATH
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }

SOCKS=()
start() {  # start <TMUX_TMPDIR> <-L name>: a detached scratch server; prints its socket path
  local s
  TMUX_TMPDIR=$1 "$REAL" -L "$2" new-session -d -s "$2" 'sleep 600' || return 1
  s=$(TMUX_TMPDIR=$1 "$REAL" -L "$2" display -p '#{socket_path}')
  printf '%s\n' "$s"
}
alive() { "$REAL" -S "$1" has-session 2>/dev/null; }
gone() {  # wait (bounded) for the server on socket $1 to exit
  local k=0
  while alive "$1"; do k=$((k + 1)); [ "$k" -lt 50 ] || return 1; sleep 0.1; done
}
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap anything of this run that outlives its servers
cleanup() {
  local rc=$? s
  for s in ${SOCKS[@]+"${SOCKS[@]}"}; do
    "$REAL" -S "$s" kill-server 2>/dev/null
    # #305: a scratch server that survives its kill fails the test, never leaks silently (real tmux, -S paths: the guard is under test here)
    gone "$s" || { printf 'LEAK tmux -S %s is still running after kill-server\n' "$s" >&2; rc=1; }
  done
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
LOG=$T/state/tmux-guard.jsonl

FS=$(start "$TMUX_TMPDIR" fleet285) || { echo "FAIL could not start the scratch fleet server"; exit 1; }
SOCKS+=("$FS")
SB=$(start "$T/sandbox" default); SOCKS+=("$SB")
lane() {  # lane <cmd...>: the incident env, a fleet pane with TMUX on the fleet server and TMUX_TMPDIR on a sandbox
  env PATH="$SHIM:$BASEPATH" TMUX="$FS,1,0" TMUX_PANE=%1 TMUX_TMPDIR="$T/sandbox" FLEET_NAME=lane-285 \
    FLEET_STATE="$T/state" FLEET_TMUX_SOCKET_PATH="$FS" FLEET_TMUX_SOCKET=fleet285 "$@"
}

# ---- (1) red control: what the incident did, with the real tmux, on a throwaway server
CS=$(start "$TMUX_TMPDIR" control285); SOCKS+=("$CS")
env TMUX="$CS,1,0" TMUX_TMPDIR="$T/sandbox" "$REAL" kill-server 2>/dev/null
if gone "$CS"; then pass "red control: real tmux kill-server with TMUX set kills the TMUX server, not the sandbox"; else fail "red control: the control server survived"; fi
alive "$SB" && pass "red control: the sandbox server it meant to kill is still up" || fail "red control: sandbox gone"

# ---- (2) the guard in the incident env
eq "a lane finds the guard first" "$(lane bash -c 'command -v tmux')" "$SHIM/tmux"
err=$(lane tmux kill-server 2>&1 >/dev/null); rc=$?
eq "bare kill-server from a lane: exit 1" "$rc" 1
alive "$FS" && pass "bare kill-server from a lane: the fleet session survives" || fail "the fleet server died"
has "the refusal says why" "$err" "fleet tmux guard: refused \`tmux kill-server\`"
has "the refusal names the safe forms" "$err" "tmux -L <name> kill-server"
row=$(tail -1 "$LOG" 2>/dev/null)
eq "the refusal is logged with the lane" "$(printf '%s' "$row" | jq -r .lane 2>/dev/null)" lane-285
eq "the logged row has the command" "$(printf '%s' "$row" | jq -r .cmd 2>/dev/null)" kill-server
eq "the logged row has the target socket" "$(printf '%s' "$row" | jq -r .target 2>/dev/null)" "$FS"
eq "the logged row has the sandbox TMUX_TMPDIR" "$(printf '%s' "$row" | jq -r .tmux_tmpdir 2>/dev/null)" "$T/sandbox"

# ---- (3) other refused forms
n0=$(wc -l < "$LOG" | tr -d ' ')
lane tmux kill-session 2>/dev/null; eq "bare kill-session: refused" "$?" 1
lane tmux kill-session -t fleet285 2>/dev/null; eq "bare kill-session -t: refused" "$?" 1
lane tmux kill-ser 2>/dev/null; eq "prefix kill-ser: refused" "$?" 1
lane tmux display -p x \; kill-server 2>/dev/null; eq "a ; chain ending in kill-server: refused" "$?" 1
lane tmux -2u kill-server 2>/dev/null; eq "combined flags then kill-server: refused" "$?" 1
lane tmux -f /dev/null kill-server 2>/dev/null; eq "-f file then kill-server: refused" "$?" 1
lane tmux -S "$FS" kill-server 2>/dev/null; eq "-S at the fleet socket: refused" "$?" 1
lane tmux -S"$FS" kill-session 2>/dev/null; eq "-S attached at the fleet socket: refused" "$?" 1
eq "every refusal logged" "$(wc -l < "$LOG" | tr -d ' ')" $((n0 + 8))
alive "$FS" && pass "after every refused form the fleet session survives" || fail "the fleet server died in (3)"
# a fleet on the default socket: env -u TMUX and -L default would hit it
DF=$(start "$T/deflt" default); SOCKS+=("$DF")
dlane() { env PATH="$SHIM:$BASEPATH" TMUX_TMPDIR="$T/deflt" FLEET_NAME=lane-285 FLEET_STATE="$T/state" FLEET_TMUX_SOCKET_PATH="$DF" "$@"; }
dlane env -u TMUX tmux kill-server 2>/dev/null; eq "default-socket fleet: env -u TMUX tmux kill-server refused" "$?" 1
dlane tmux -L default kill-server 2>/dev/null; eq "default-socket fleet: -L default refused" "$?" 1
dlane tmux -uL default kill-server 2>/dev/null; eq "default-socket fleet: -uL default (the kit's own form) refused" "$?" 1
dlane env -u TMUX tmux -u kill-server 2>/dev/null; eq "default-socket fleet: -u kill-server refused" "$?" 1
alive "$DF" && pass "default-socket fleet survives" || fail "default-socket fleet died"
# a lane started before the guard has no FLEET_TMUX_SOCKET_PATH: TMUX alone still refuses the bare form
env PATH="$SHIM:$BASEPATH" TMUX="$FS,1,0" tmux kill-server 2>/dev/null
eq "no FLEET_* at all, TMUX set: bare kill-server refused" "$?" 1
alive "$FS" && pass "no FLEET_STATE: no log needed, fleet survives" || fail "fleet died with no FLEET_STATE"

# ---- (4) allowed forms kill only their own server
OS=$(start "$T/own" mine285); SOCKS+=("$OS")
lane env TMUX_TMPDIR="$T/own" tmux -L mine285 kill-server 2>/dev/null
gone "$OS" && pass "-L own name: kills the own server" || fail "-L own: own server survived"
OSU=$(start "$T/own" mineu); SOCKS+=("$OSU")
lane env TMUX_TMPDIR="$T/own" tmux -uL mineu kill-server 2>/dev/null
gone "$OSU" && pass "-uL own name: kills the own server" || fail "-uL own: own server survived"
OS2=$(start "$T/own" mine2); SOCKS+=("$OS2")
lane tmux -S "$OS2" kill-session -t mine2 2>/dev/null
gone "$OS2" && pass "-S own path kill-session: kills the own session" || fail "-S own: survived"
lane env -u TMUX tmux kill-server 2>/dev/null
gone "$SB" && pass "env -u TMUX with an own TMUX_TMPDIR: kills the sandbox server" || fail "env -u TMUX own: sandbox survived"
OS3=$(start "$T/own" mine3); SOCKS+=("$OS3")
env PATH="$SHIM:$BASEPATH" TMUX="$OS3,1,0" FLEET_TMUX_GUARD=0 tmux kill-server 2>/dev/null
gone "$OS3" && pass "FLEET_TMUX_GUARD=0: the guard steps aside" || fail "FLEET_TMUX_GUARD=0: survived"
alive "$FS" && pass "after every allowed kill the fleet session survives" || fail "the fleet server died in (4)"

# ---- (5) pass-through
eq "display passes through" "$(lane tmux display -p -t fleet285 '#{session_name}')" fleet285
lane tmux has-session -t nosuch285 2>/dev/null; eq "a failing command keeps its exit code" "$?" 1
eq "send-keys text naming kill-server is not a kill" "$(lane tmux send-keys -t fleet285 'echo kill-server' 2>&1; echo $?)" 0
alive "$FS" && pass "fleet still up at the end" || fail "fleet died in (5)"

# ---- (6) the launcher
export HOME=$T/home FLEET_STATE=$T/lstate FLEET_DIR=$T FLEET_NO_DESKS=1 FLEET_TMUX_SOCKET=tg285-$$ FLEET_TMUX_SESSION=tg285 FLEET_BROWSER_GUARD=0
mkdir -p "$HOME" "$FLEET_STATE"; printf 'hi\n' > "$T/p.txt"
script_of() { printf '%s\n' "$1" | awk '/^## script /{on=1; next} /^## /{on=0} on'; }
for k in claude codex kiro; do
  out=$("$F" launch --dry-run --cli "$k" --dir "$T" "tg-$k" prompt "$T/p.txt" 2>&1)
  has "$k lane script: guard dir first on PATH" "$(script_of "$out")" "export PATH=$SHIM:\$PATH"
  has "$k lane script: FLEET_TMUX_SOCKET_PATH from TMUX" "$(script_of "$out")" 'export FLEET_TMUX_SOCKET_PATH="${TMUX%%,*}"'
done
out=$(FLEET_TMUX_GUARD=0 "$F" launch --dry-run --cli kiro --dir "$T" tg-kiro prompt "$T/p.txt" 2>&1)
has "FLEET_TMUX_GUARD=0 at launch: carried into the lane" "$(script_of "$out")" "export FLEET_TMUX_GUARD=0"

if [ "$fails" -gt 0 ]; then echo "test_tmux_guard: $fails FAIL"; exit 1; fi
echo "test_tmux_guard: all PASS"
