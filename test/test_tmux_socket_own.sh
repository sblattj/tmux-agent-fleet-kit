#!/usr/bin/env bash
# own-tmux: starts its scratch servers by -S under a mktemp dir and kills each by -S path in cleanup
# test_tmux_socket_own.sh: issue #680, no lane command reaches the fleet's tmux server by accident. Three paths got past
# the #285 guard: a tmux called by its full path while $TMUX is set, a stripped env (env -i, env -u TMUX_TMPDIR) then a
# bare tmux, and /bin/sh -l (a login profile, like macOS path_helper, puts the real tmux ahead of the guard). Now a fleet runs on its own
# socket (tmux -L fleet) and its lanes carry a decoy $TMUX; the kit's own calls name the server.
# Every server here is a scratch one under this test's TMUX_TMPDIR ($SRV); every probe is has-session, nothing else.
# A stripped TMUX_TMPDIR lands on the default socket of /tmp; here that is modeled as the default socket of $SRV (the
# fleet server's own dir), so no probe can leave the sandbox.
# (A) the resolver, through `fleet tmux-socket` and lib/fleet_tmux_socket.py: no server, only the default socket (an
#     older fleet), both (refused, every command but doctor and tmux-socket), an explicit FLEET_TMUX_SOCKET, only its
#     own socket; `move` refused without --dry-run, the dry run prints the steps and leaves both servers up; doctor
#     tmux-socket items (hint, blocks, ok, and a socket path over macOS's 104 bytes)
# (B) red/green: a lane env from a dry-run `fleet launch`, then the three probes: a full-path tmux, a stripped
#     TMUX_TMPDIR, /bin/sh -lc tmux. On the base each reaches the fleet server; on this tree none does
# (C) from that decoy lane the kit still reaches the server: fleet layout, the mesh's _tmux_argv (has-session and a
#     send-keys wake), and the guard still refuses `tmux -L fleet kill-server` and a bare kill-server
# (D) an older default-socket fleet's lane: no decoy, FLEET_TMUX_SOCKET_LEGACY=1, #673's private TMUX_TMPDIR
# (E) a missing TMUX_TMPDIR (tmux would use /tmp): the lane's own is made again, any other is refused by the guard
# Harness: every tmux by name goes through a wrapper that refuses a socket under /tmp/tmux-UID or a missing TMUX_TMPDIR.
# SOCK_TEST_KIT: run against another kit tree (the base) for the red run; (A), (C), (D) need this tree's resolver.
# issue #681: tmux guard tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_socket_own.sh: tmux guard tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=$(cd "${SOCK_TEST_KIT:-$SRC}" && pwd -P)
BASEPATH=
IFS_OLD=$IFS; IFS=:
for d in $PATH; do case ${d%/} in *pr-shim|*fleet-show-shim) continue ;; esac; BASEPATH=${BASEPATH:+$BASEPATH:}$d; done
IFS=$IFS_OLD
TMUXBIN=$(PATH=$BASEPATH type -P tmux) || { echo "SKIP no tmux"; exit 0; }
PY=$(PATH=$BASEPATH type -P python3) || { echo "SKIP no python3"; exit 0; }
U=$(id -u)
T=$(mktemp -d /tmp/tgso.XXXXXX); T=$(cd "$T" && pwd -P)
SRV=$T/s H=$T/h
mkdir -p "$SRV" "$H/.config/fleet" "$T/state" "$T/work" "$T/bins" "$T/tw"
mkdir -m 700 "$SRV/tmux-$U"
[ -d "$SRV/tmux-$U" ] || { echo "FAIL could not make $SRV/tmux-$U"; exit 1; }
export TMUX_TMPDIR=$SRV HOME=$H
# harness: every tmux this test or the kit runs by name goes through $T/tw/tmux, which resolves the socket as tmux does
# (-S; else -L or default under TMUX_TMPDIR, which must be a directory: tmux silently uses /tmp otherwise; else $TMUX)
# and refuses, with a row in $T/abort.log, a socket under /tmp/tmux-UID (the host's servers, the live fleet's dir)
ABORT=$T/abort.log
cat > "$T/tw/tmux" <<EOF
#!/bin/sh
sock= name= dir=\${TMUX_TMPDIR:-/tmp}
a=\$*
parse() {
while [ \$# -gt 0 ]; do
  case \$1 in
    -S) sock=\$2; shift 2 ;; -S*) sock=\${1#-S}; shift ;;
    -L) name=\$2; shift 2 ;; -[a-zA-Z]*L) name=\$2; shift 2 ;; -L*) name=\${1#-L}; shift ;;
    -f|-T|-c) shift 2 ;; --) shift; break ;; -*) shift ;; *) break ;;
  esac
done
}
parse "\$@"
if [ -z "\$sock" ]; then
  if [ -z "\$name" ] && [ -n "\${TMUX:-}" ]; then sock=\${TMUX%%,*}
  else
    [ -d "\$dir" ] || { printf 'ABORT TMUX_TMPDIR %s is not a directory (tmux would use /tmp): %s\\n' "\$dir" "\$a" | tee -a "$ABORT" >&2; exit 97; }
    sock=\$(cd "\$dir" && pwd -P)/tmux-$U/\${name:-default}
  fi
fi
case \$sock in /tmp/tmux-$U/*|/private/tmp/tmux-$U/*)
  printf 'ABORT socket %s is under /tmp/tmux-$U: %s\\n' "\$sock" "\$a" | tee -a "$ABORT" >&2; exit 97 ;; esac
exec "$TMUXBIN" "\$@"
EOF
chmod +x "$T/tw/tmux"
REAL=$T/tw/tmux
BASEPATH=$T/tw:$BASEPATH
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $2)" ;; esac; }
SOCKS=() NAMES=()
alive() { "$REAL" -S "$1" has-session 2>/dev/null; }
gone() { local k=0; while alive "$1"; do k=$((k + 1)); [ "$k" -lt 50 ] || return 1; sleep 0.1; done; }
stop() { "$REAL" -S "$1" kill-server 2>/dev/null; gone "$1"; }
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$? s n
  for s in ${SOCKS[@]+"${SOCKS[@]}"}; do
    "$REAL" -S "$s" kill-server 2>/dev/null
    gone "$s" || { printf 'LEAK tmux -S %s is still running after kill-server\n' "$s" >&2; rc=1; }
  done
  for n in ${NAMES[@]+"${NAMES[@]}"}; do rm -rf "/tmp/fleet-lt-$U/${n:?}"; done
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

# socket proof first: a bare tmux here talks to $SRV only, and its paths fit macOS's 104-byte sun_path
sp=$("$REAL" display -p '#{socket_path}' 2>&1)
has "socket proof: a bare tmux here names this test's TMUX_TMPDIR" "$sp" "$SRV/tmux-$U/"
[ "${#SRV}" -lt 60 ] && pass "socket proof: $SRV/tmux-$U/<name> is well under 104 bytes" || fail "socket dir too long: $SRV"

start() {  # start <name> [cmd]: a scratch server holding session fleet at $SRV/tmux-UID/<name>; prints its path
  local s=$SRV/tmux-$U/$1
  "$REAL" -f /dev/null -S "$s" new-session -d -s fleet -x 120 -y 30 "${2:-sleep 600}" || return 1
  [ -S "$s" ] || return 1
  printf '%s\n' "$s"
}
F() {  # fleet from outside any lane: this test's state, the guard on PATH
  env PATH="$KIT/lib/pr-shim:$BASEPATH" FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$H/.config/fleet" \
    FLEET_TMUX_SESSION=fleet "$KIT/bin/fleet" "$@"
}
pyres() {  # pyres <code>: lib/fleet_tmux_socket.py in this env
  env PATH="$BASEPATH" "$PY" -c "import sys; sys.path.insert(0, sys.argv[1]); import fleet_tmux_socket as m; $1" "$KIT/lib"
}
doc() {  # the doctor's tmux-socket items, one "verdict name" per line
  env PATH="$KIT/lib/pr-shim:$BASEPATH" FLEET_STATE="$T/state" "$PY" -c 'import sys; sys.path.insert(0, sys.argv[1])
import fleet_doctor as d
for i in d.check_tmux_socket(): print(i["verdict"], i["name"], "|", i.get("detail") or "")' "$KIT/lib" 2>&1
}
NEW=0; [ -f "$KIT/lib/fleet_tmux_socket.sh" ] && NEW=1

if [ "$NEW" = 1 ]; then
  # ---- (A) the resolver
  out=$(F tmux-socket 2>&1); has "(A) no server: the fleet goes on tmux -L fleet" "$out" "tmux -L fleet (no server yet"
  DS=$(start default) && SOCKS+=("$DS") || fail "(A) could not start the default-socket scratch server"
  out=$(F tmux-socket 2>&1); has "(A) only a default-socket fleet: an older fleet, kept as is" "$out" "tmux socket: the default socket"
  eq "(A) python resolver agrees: the default socket" "$(pyres 'print(repr(m.pick()))')" "('', None)"
  out=$(F tmux-socket move 2>&1); rc=$?
  eq "(A) tmux-socket move without --dry-run or --apply exits 1" "$rc" 1
  has "(A) tmux-socket move without --dry-run or --apply says why" "$out" "--apply stops the old server, which ends every pane"
  out=$(F tmux-socket move --dry-run 2>&1)
  has "(A) the dry run prints the stop step" "$out" "tmux -L default kill-server"
  has "(A) the dry run prints the restore step" "$out" "fleet restore"
  has "(A) the dry run prints the attach step" "$out" "tmux -L fleet attach"
  alive "$DS" && pass "(A) the dry run left the old server up" || fail "(A) the dry run stopped the old server"
  out=$(doc); has "(A) doctor: a hint on the default socket" "$out" "hint the fleet tmux server is on its own socket"
  out=$(F desks up --dry-run 2>&1); has "(A) desks up says an older fleet moves on its next restart" "$out" "moves to its own socket (tmux -L fleet) on its next server restart"

  OS=$(start fleet) && SOCKS+=("$OS") || fail "(A) could not start the -L fleet scratch server"
  out=$(F ls 2>&1); rc=$?
  eq "(A) both servers hold the session: fleet ls exits 1" "$rc" 1
  has "(A) both: the refusal names the two servers" "$out" "FAIL tmux socket: the fleet session fleet is on two servers, tmux -L fleet and the default socket"
  out=$(F tmux-socket 2>&1); rc=$?
  eq "(A) both: fleet tmux-socket exits 1" "$rc" 1
  has "(A) both: fleet tmux-socket prints the refusal" "$out" "on two servers"
  has "(A) both: python pick refuses too" "$(pyres 'print(m.pick()[1])')" "on two servers"
  eq "(A) both: python ensure points at no server" "$(pyres 'print(m.ensure())' 2>/dev/null)" "fleet-socket-split-refused"
  out=$(doc); has "(A) both: doctor blocks" "$out" "blocks the fleet tmux server is on its own socket"
  out=$(FLEET_TMUX_SOCKET=fleet F tmux-socket 2>&1); has "(A) an explicit FLEET_TMUX_SOCKET wins over the split" "$out" "tmux -L fleet (session fleet, its own socket)"
  out=$(FLEET_TMUX_SOCKET=default F tmux-socket 2>&1); has "(A) FLEET_TMUX_SOCKET=default is the older fleet" "$out" "tmux socket: the default socket"
  alive "$DS" && alive "$OS" && pass "(A) the refusals left both servers up" || fail "(A) a refusal stopped a server"

  stop "$DS" || fail "(A) the default-socket scratch server did not stop"
  out=$(F tmux-socket 2>&1); has "(A) only its own socket: tmux -L fleet" "$out" "tmux -L fleet (session fleet, its own socket)"
  out=$(doc)
  has "(A) doctor: ok on its own socket" "$out" "ok the fleet tmux server is on its own socket"
  for p in "a full-path tmux" "env -i tmux" "/bin/sh -l tmux"; do
    has "(A) doctor: $p in a lane misses the fleet server" "$out" "ok $p in a lane misses the fleet server"
  done
  case $out in *blocks*) fail "(A) doctor on its own socket has a blocks item: $out" ;; esac
  # both cases return before any tmux call; tmux itself would use /tmp for a TMUX_TMPDIR that is not a directory
  LONG=$T/$(printf 'x%.0s' $(seq 1 90))
  out=$(TMUX_TMPDIR=$LONG doc)
  has "(A) doctor: a TMUX_TMPDIR that is not a directory blocks (tmux would fall back to /tmp)" "$out" "falls back to /tmp"
  if mkdir "$LONG" && [ -d "$LONG" ]; then
    out=$(TMUX_TMPDIR=$LONG doc)
    has "(A) doctor: a socket path over 103 bytes blocks with its length" "$out" "macOS allows 103"
  else
    fail "(A) could not make the long TMUX_TMPDIR"
  fi
  stop "$OS" || fail "(A) the -L fleet scratch server did not stop"
else
  echo "SKIP (A), (C), (D): $KIT has no lib/fleet_tmux_socket.sh (the base)"
fi

# ---- (B) red/green. The fleet server where this kit puts a new fleet: -L fleet here, the default socket on the base.
if [ "$NEW" = 1 ]; then FSOCK=fleet; else FSOCK=default; fi
S=$(start "$FSOCK" cat) && SOCKS+=("$S") || { fail "(B) could not start the fleet scratch server"; S=; }
PANEPID=$("$REAL" -S "$S" display -p -t =fleet '#{pane_pid}' 2>/dev/null)
printf '#!/bin/sh\nexit 0\n' > "$T/bins/claude"; chmod +x "$T/bins/claude"
lane_env() {  # lane_env <name> -> $T/<name>.env: the env lines of the lane script a dry-run launch writes in this fleet
  env -i HOME="$H" PATH="$T/bins:$BASEPATH" FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$H/.config/fleet" \
    FLEET_ROLES_FILE="$T/no-roles.toml" FLEET_TMUX_SESSION=fleet TMUX_TMPDIR="$SRV" TMUX="$S,$PANEPID,0" \
    "$KIT/bin/fleet" launch --dry-run --cli claude --dir "$T/work" "$1" prompt "hello" 2>/dev/null \
    | sed -n '/^export FLEET_NAME=/,/^mkdir -p/p' | sed '$d' > "$T/$1.env"
  [ -s "$T/$1.env" ]
}
in_lane() {  # in_lane <envfile> <cmd...>: as a pane of the fleet server: TMUX names it, TMUX_TMPDIR is the server's
  local f=$1; shift
  env -i HOME="$H" PATH="$BASEPATH" TMUX_TMPDIR="$SRV" TMUX="$S,$PANEPID,0" TMUX_PANE=%0 \
    /bin/bash -c '. "$1"; shift; "$@"' _ "$f" "$@"
}
n=tgso-lane-$$; NAMES+=("$n")
if [ -n "$S" ] && lane_env "$n"; then
  lt=$(in_lane "$T/$n.env" sh -c 'printf "%s|%s" "${TMUX%%,*}" "${TMUX_TMPDIR:-}"')
  case ${lt%%|*} in "$S"|/tmp/fleet-lt-$U/$n/*) pass "(B) the lane's TMUX names the scratch server or a decoy: ${lt%%|*}" ;;
    *) fail "(B) the lane's TMUX is outside the sandbox: ${lt%%|*}"; S= ;; esac
  case ${lt#*|} in "$SRV"|/tmp/fleet-lt-$U/$n) pass "(B) the lane's TMUX_TMPDIR is private: ${lt#*|}" ;;
    *) fail "(B) the lane's TMUX_TMPDIR is not private: ${lt#*|}"; S= ;; esac
fi
if [ -n "$S" ] && [ -s "$T/$n.env" ]; then
  # a has-session that finds session fleet reached the server; each probe goes past the guard on its own path
  probe() { if in_lane "$T/$n.env" "$@" >/dev/null 2>&1; then echo reached; else echo missed; fi; }
  eq "(B) control: tmux through the kit (-L as the kit calls it) reaches the server" \
    "$(probe sh -c 'tmux ${FLEET_TMUX_SOCKET:+-L "$FLEET_TMUX_SOCKET"} has-session -t =fleet')" reached
  eq "(B) gap 1: a tmux by its full path with \$TMUX set misses the fleet server" \
    "$(probe "$REAL" has-session -t =fleet)" missed
  eq "(B) gap 2: a stripped TMUX and TMUX_TMPDIR (the default socket) misses the fleet server" \
    "$(probe env -u TMUX TMUX_TMPDIR="$SRV" "$REAL" has-session -t =fleet)" missed
  # a login profile that puts the real tmux's dir first: what macOS path_helper or a Homebrew line does, on any host
  printf 'PATH=%s:$PATH\n' "${TMUXBIN%/*}" > "$H/.profile"
  shp=$(in_lane "$T/$n.env" /bin/sh -lc 'command -v tmux' 2>/dev/null | tail -1)
  echo "note: /bin/sh -lc resolves tmux to $shp"
  # that tmux skips the harness, so check the socket it would use first: $TMUX must be set (no TMUX_TMPDIR, no /tmp)
  # and name the scratch server or the decoy
  shs=$(in_lane "$T/$n.env" /bin/sh -lc 'printf "%s" "${TMUX%%,*}"' 2>/dev/null)
  case $shs in "$S"|/tmp/fleet-lt-$U/$n/no-fleet-server) ;; *) echo "ABORT /bin/sh -lc would use socket '$shs'" | tee -a "$ABORT"; exit 1 ;; esac
  eq "(B) the login profile puts the real tmux first in /bin/sh -lc (the gap 3 setup)" "$shp" "$TMUXBIN"
  eq "(B) gap 3: /bin/sh -lc tmux misses the fleet server" \
    "$(probe /bin/sh -lc 'tmux has-session -t =fleet')" missed
  rm -f "$H/.profile"
  alive "$S" && pass "(B) the scratch fleet server is still up" || fail "(B) the scratch fleet server is gone"
else
  fail "(B) no lane env to probe"
fi

if [ "$NEW" = 1 ] && [ -n "$S" ] && [ -s "$T/$n.env" ]; then
  # ---- (C) the kit from the decoy lane
  out=$(in_lane "$T/$n.env" env FLEET_STATE="$T/state" "$KIT/bin/fleet" layout 2>&1)
  has "(C) fleet layout from the decoy lane lists the fleet's panes" "$out" "fleet:0.0"
  mesh='import sys, subprocess; sys.path.insert(0, sys.argv[1]); import fleet_mesh as m
print(subprocess.run(m._tmux_argv(*sys.argv[2:]), capture_output=True).returncode)'
  eq "(C) the mesh's _tmux_argv from the decoy lane reaches the server" \
    "$(in_lane "$T/$n.env" "$PY" -c "$mesh" "$KIT/lib" has-session -t =fleet 2>&1)" 0
  eq "(C) a mesh send-keys wake from the decoy lane exits 0" \
    "$(in_lane "$T/$n.env" "$PY" -c "$mesh" "$KIT/lib" send-keys -t =fleet:0 -l wake-680 2>&1)" 0
  k=0; while ! "$REAL" -S "$S" capture-pane -p -t =fleet:0 | grep -q wake-680; do
    k=$((k + 1)); [ "$k" -lt 50 ] || break; sleep 0.1; done
  "$REAL" -S "$S" capture-pane -p -t =fleet:0 | grep -q wake-680 && pass "(C) the wake text is in the fleet pane" || fail "(C) the wake text never reached the pane"
  out=$(in_lane "$T/$n.env" env FLEET_STATE="$T/state" tmux -L fleet kill-server 2>&1); rc=$?
  eq "(C) the guard refuses tmux -L fleet kill-server from the decoy lane" "$rc" 1
  out=$(in_lane "$T/$n.env" env FLEET_STATE="$T/state" tmux kill-server 2>&1); rc=$?
  eq "(C) the guard refuses a bare kill-server from the decoy lane" "$rc" 1
  alive "$S" && pass "(C) the scratch fleet server survived both kills" || fail "(C) a kill reached the scratch fleet server"

  # ---- (D) an older default-socket fleet's lane
  stop "$S" || fail "(D) the -L fleet scratch server did not stop"
  S=$(start default cat) && SOCKS+=("$S") || fail "(D) could not start the default-socket scratch server"
  PANEPID=$("$REAL" -S "$S" display -p -t =fleet '#{pane_pid}' 2>/dev/null)
  n=tgso-old-$$; NAMES+=("$n")
  if lane_env "$n"; then
    out=$(in_lane "$T/$n.env" sh -c 'printf "%s|%s|%s|%s" "${TMUX%%,*}" "${FLEET_TMUX_SOCKET_LEGACY:-}" "${FLEET_LANE_TMUX_DIR:-}" "${TMUX_TMPDIR:-}"')
    eq "(D) older fleet: TMUX is the real server, LEGACY=1, no decoy dir, #673's private TMUX_TMPDIR" "$out" "$S|1||/tmp/fleet-lt-$U/$n"
    eq "(D) older fleet: the kit's own call still reaches the server" \
      "$(in_lane "$T/$n.env" "$PY" -c "$mesh" "$KIT/lib" has-session -t =fleet 2>&1)" 0
    # ---- (E) the fail-open: tmux uses /tmp when TMUX_TMPDIR is not a directory. The lane's private dir, gone since
    # lane start, is made again by the guard and by the lane's bash; any other missing TMUX_TMPDIR is refused. The
    # harness would ABORT a call that reached tmux with the dir still missing.
    eq "(E) the guard makes the lane's missing private TMUX_TMPDIR again before tmux runs" \
      "$(in_lane "$T/$n.env" sh -c 'rmdir "$TMUX_TMPDIR/tmux-$(id -u)" 2>/dev/null; rmdir "$TMUX_TMPDIR" && [ ! -d "$TMUX_TMPDIR" ] && env -u TMUX tmux has-session -t =fleet 2>/dev/null; [ -d "$TMUX_TMPDIR" ] && echo made')" made
    eq "(E) a lane's bash (BASH_ENV) makes it again too" \
      "$(in_lane "$T/$n.env" sh -c 'rmdir "$TMUX_TMPDIR/tmux-$(id -u)" 2>/dev/null; rmdir "$TMUX_TMPDIR" && [ ! -d "$TMUX_TMPDIR" ] && bash -c "[ -d \"\$TMUX_TMPDIR\" ] && echo made"')" made
    out=$(in_lane "$T/$n.env" env -u TMUX TMUX_TMPDIR="$T/missing" tmux has-session -t =fleet 2>&1); rc=$?
    eq "(E) the guard refuses tmux with another missing TMUX_TMPDIR" "$rc" 1
    has "(E) the refusal says why" "$out" "is not a directory, so tmux would use /tmp instead"
  else
    fail "(D) no lane env for the older fleet"
  fi
fi

if [ -s "$ABORT" ]; then fail "harness: a tmux call aimed outside the sandbox was refused: $(tr '\n' ' ' < "$ABORT")"
else pass "harness: no tmux call aimed at /tmp/tmux-$U or a missing TMUX_TMPDIR"; fi
[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
