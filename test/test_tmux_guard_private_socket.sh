#!/usr/bin/env bash
# own-tmux: kills its scratch servers by -S path with the real binary (the guard is under test) and proves each gone in cleanup
# test_tmux_guard_private_socket.sh: issue #286, the #285 tmux guard (lib/pr-shim/tmux) must let a test or sandbox
# kill its own private server, and must still refuse a kill of the server the caller runs in.
# The guard used to protect /tmp/tmux-UID/${FLEET_TMUX_SOCKET} read from the current env. Every fleet test scrubs
# FLEET_*, unsets TMUX and exports its own FLEET_TMUX_SOCKET, then cleans up with `tmux -L "$FLEET_TMUX_SOCKET"
# kill-server`: inside a lane the guard refused that, so the server leaked (and test_desks_listen.sh, which kills its
# server mid-test, failed). Now the guard keys on FLEET_TMUX_SOCKET_PATH, $TMUX and on which server's panes are the
# caller's ancestors, never on the current FLEET_TMUX_SOCKET.
# (1) a scrubbed env whose FLEET_TMUX_SOCKET names a private server: `tmux -L <it> kill-server` kills it (the #286 case)
# (2) from inside a pane of a "fleet" server, every FLEET_* scrubbed, TMUX unset and FLEET_TMUX_SOCKET pointing at
#     another name: -L <fleet> kill-server and a bare kill-server on a default-socket fleet are refused, the fleet lives
# (3) the same scrubbed pane may still kill a private server of its own
# (4) a wrapper ahead of the guard that execs it gets the real tmux, not an endless exec loop
# (5) a symlink to the guard in another PATH dir is still the guard: it never execs itself
# Every server is a scratch one under a mktemp TMUX_TMPDIR; the real tmux is found with the guard dirs dropped from PATH.
# GUARD_TEST_SHIM: run against another guard dir (an older tree) for a red run. Exit 1 on any FAIL.
# issue #681: tmux guard tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_guard_private_socket.sh: tmux guard tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
unset TMUX TMUX_PANE
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
SHIM=${GUARD_TEST_SHIM:-$SRC/lib/pr-shim}
BASEPATH=
IFS_OLD=$IFS; IFS=:
for d in $PATH; do case ${d%/} in *pr-shim|*fleet-show-shim) continue ;; esac; BASEPATH=${BASEPATH:+$BASEPATH:}$d; done
IFS=$IFS_OLD
REAL=$(PATH=$BASEPATH type -P tmux) || { echo "SKIP no tmux"; exit 0; }
T=$(mktemp -d /tmp/tgps.XXXXXX); T=$(cd "$T" && pwd -P)
mkdir -p "$T/fl" "$T/dfl" "$T/priv" "$T/state" "$T/out"
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }

SOCKS=()
start() {  # start <TMUX_TMPDIR> <-L name> [cmd]: a detached scratch server; prints its socket path
  local s
  TMUX_TMPDIR=$1 "$REAL" -f /dev/null -L "$2" new-session -d -s "$2" "${3:-sleep 600}" || return 1
  s=${1%/}/tmux-$(id -u)/$2  # computed, not asked of the server: a probe pane may kill it right after
  [ -S "$s" ] || return 1
  printf '%s\n' "$s"
}
alive() { "$REAL" -S "$1" has-session 2>/dev/null; }
gone() { local k=0; while alive "$1"; do k=$((k + 1)); [ "$k" -lt 50 ] || return 1; sleep 0.1; done; }
waitfile() { local k=0; while [ ! -s "$1" ]; do k=$((k + 1)); [ "$k" -lt 150 ] || return 1; sleep 0.1; done; }
. "$(dirname "$0")/reap_run_procs.sh"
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

# control: the test's own helpers see a live server as alive and a killed one as gone
CS=$(start "$T/priv" ctl) || { echo "FAIL could not start a scratch server"; exit 1; }; SOCKS+=("$CS")
alive "$CS" && pass "control: a started server is alive" || fail "control: started server not alive"
"$REAL" -S "$CS" kill-server; gone "$CS" && pass "control: the real tmux kill-server makes it gone" || fail "control: kill did not take"

# ---- (1) the #286 case: a scrubbed test env with its own FLEET_TMUX_SOCKET kills its own server
# like every fleet test: no TMUX_TMPDIR, so the socket is /tmp/tmux-UID/<name>, the path the old guard protected
PS=$(start /tmp "tgpriv-$$") || fail "could not start the private server"; SOCKS+=("$PS")
err=$(env -u TMUX_TMPDIR PATH="$SHIM:$BASEPATH" FLEET_TMUX_SOCKET="tgpriv-$$" FLEET_STATE="$T/state" \
  tmux -L "tgpriv-$$" kill-server 2>&1); rc=$?
eq "own FLEET_TMUX_SOCKET server: tmux -L <it> kill-server exits 0" "$rc" 0
gone "$PS" && pass "own FLEET_TMUX_SOCKET server: it is gone" || fail "own FLEET_TMUX_SOCKET server survived ($err)"

# ---- (2) the guard's real job, from inside a pane of the fleet server with the env scrubbed
probe() {  # probe <out> <TMUX_TMPDIR for the kill> <kill args...>: the script a fleet pane runs
  local out=$1 dir=$2; shift 2  # it waits for <out>.go, so the test holds the socket path before the kill runs
  {
    printf '#!/usr/bin/env bash\n'
    printf 'for v in $(env | sed -n "s/^\\(FLEET_[A-Za-z0-9_]*\\)=.*/\\1/p"); do unset "$v"; done\n'
    printf 'unset TMUX TMUX_PANE\nexport PATH=%q TMUX_TMPDIR=%q FLEET_TMUX_SOCKET=elsewhere-$$ FLEET_STATE=%q\n' \
      "$SHIM:$BASEPATH" "$dir" "$T/state"
    printf 'k=0; while [ ! -e %q.go ] && [ $k -lt 150 ]; do k=$((k + 1)); sleep 0.1; done\n' "$out"
    printf 'tmux'; printf ' %q' "$@"; printf ' 2>%q.err; echo $? > %q.tmp; mv %q.tmp %q\nsleep 600\n' "$out" "$out" "$out" "$out"
  } > "$out.sh"
  chmod +x "$out.sh"
}
probe "$T/out/l" "$T/fl" -L fleetgp kill-server
FS=$(start "$T/fl" fleetgp "$T/out/l.sh"); SOCKS+=("$FS")
touch "$T/out/l.go"; waitfile "$T/out/l" || fail "the fleet pane's probe got no answer (its pane died with the fleet server?)"
eq "scrubbed fleet pane: tmux -L <fleet> kill-server refused" "$(cat "$T/out/l" 2>/dev/null)" 1
alive "$FS" && pass "scrubbed fleet pane: the fleet server survives -L <fleet>" || fail "the fleet server died"
grep -q "runs in" "$T/out/l.err" 2>/dev/null && pass "the refusal says it is the server this process runs in" \
  || fail "refusal reason: $(cat "$T/out/l.err" 2>/dev/null)"
# a fleet on the default socket of its TMUX_TMPDIR: a bare kill-server with TMUX unset resolves to it
probe "$T/out/d" "$T/dfl" kill-server
DS=$(start "$T/dfl" default "$T/out/d.sh"); SOCKS+=("$DS")
touch "$T/out/d.go"; waitfile "$T/out/d" || fail "the default-socket probe got no answer (its pane died with the fleet server?)"
eq "scrubbed default-socket fleet pane: bare kill-server with TMUX unset refused" "$(cat "$T/out/d" 2>/dev/null)" 1
alive "$DS" && pass "the default-socket fleet survives" || fail "the default-socket fleet died"

# ---- (3) the same scrubbed fleet pane may kill a private server of its own
OS=$(start "$T/priv" tgown-$$); SOCKS+=("$OS")
probe "$T/out/o" "$T/priv" -L "tgown-$$" kill-server
FS2=$(start "$T/fl" fleetgp2 "$T/out/o.sh"); SOCKS+=("$FS2")
touch "$T/out/o.go"; waitfile "$T/out/o" || fail "the own-server probe never ran"
eq "scrubbed fleet pane: -L <own private> kill-server exits 0" "$(cat "$T/out/o" 2>/dev/null)" 0
gone "$OS" && pass "scrubbed fleet pane: its own private server is gone" || fail "its own private server survived"
alive "$FS2" && pass "and its fleet server is untouched" || fail "its fleet server died"

# ---- (4) a wrapper ahead of the guard that execs the guard (what test_desks_restart_stale_pane.sh does with
# REAL_TMUX=$(command -v tmux) inside a lane) gets the real tmux, not itself again: no exec loop
bounded() {  # bounded <out> <cmd...>: run cmd, wait up to 10 s; prints rc, or "hung" (and kills it)
  "${@:2}" > "$1" 2>&1 & local p=$! k=0
  while kill -0 "$p" 2>/dev/null; do
    k=$((k + 1)); if [ "$k" -ge 100 ]; then kill "$p" 2>/dev/null; pkill -f "$T/wrap" 2>/dev/null; wait "$p" 2>/dev/null; echo hung; return; fi
    sleep 0.1
  done
  wait "$p"; echo "$?"
}
mkdir -p "$T/wrap"
printf '#!/usr/bin/env bash\necho hop >> %q\nexec %q "$@"\n' "$T/wrap/hops" "$SHIM/tmux" > "$T/wrap/tmux"; chmod +x "$T/wrap/tmux"
want=$("$REAL" -V)
rc=$(bounded "$T/wrap/out" env PATH="$T/wrap:$SHIM:$BASEPATH" "$T/wrap/tmux" -V)
eq "wrapper ahead of the guard: tmux -V finishes (no exec loop)" "$rc" 0
eq "wrapper ahead of the guard: it reached the real tmux" "$(cat "$T/wrap/out" 2>/dev/null)" "$want"
eq "wrapper ahead of the guard: the wrapper ran once" "$(wc -l < "$T/wrap/hops" 2>/dev/null | tr -d ' ')" 1
# the real tmux only ahead of the guard dir: still found
RD=$(dirname "$REAL")
rc=$(bounded "$T/wrap/out2" env PATH="$RD:$SHIM:/usr/bin:/bin" "$SHIM/tmux" -V)
eq "real tmux only ahead of the guard: tmux -V still works" "$rc:$(cat "$T/wrap/out2" 2>/dev/null)" "0:$want"

# ---- (5) a symlink to the guard in another dir (test_lifecycle_park.sh links `$(command -v tmux)`, the guard in a
# lane, into a scrubbed PATH dir): the guard knows itself by file, not by dir name, so it never execs itself
# PATH names that dir through a symlinked dir, as /tmp and /var/folders are on macOS, so its spelling is not its pwd -P
mkdir -p "$T/lnk"; ln -s "$SHIM/tmux" "$T/lnk/tmux"; ln -s "$T/lnk" "$T/alias"
rc=$(bounded "$T/wrap/out3" env PATH="$T/alias:$RD:/usr/bin:/bin" tmux -V)
eq "symlinked guard with the real tmux after it: tmux -V finishes and reaches it" "$rc:$(cat "$T/wrap/out3" 2>/dev/null)" "0:$want"
rc=$(bounded "$T/wrap/out4" env PATH="$T/alias:/usr/bin:/bin" "$T/alias/tmux" -V)
case $RD in /usr/bin|/bin) want4=0 ;; *) want4=127 ;; esac
eq "symlinked guard with no real tmux on PATH: exits (127, not an exec loop)" "$rc" "$want4"

if [ "$fails" = 0 ]; then echo "PASS test_tmux_guard_private_socket.sh: all assertions"; exit 0; fi
echo "FAIL test_tmux_guard_private_socket.sh: $fails failed"; exit 1
