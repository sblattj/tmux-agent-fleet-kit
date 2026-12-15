#!/usr/bin/env bash
# own-tmux: no tmux server; the only tmux is a fake on PATH (kill-server appears only as text)
# test_tmux_guard_login_shell.sh: issue #673, the #285 tmux guard must hold in a lane's login shells. A profile that
# prepends dirs (macOS path_helper, a Homebrew line) put the real tmux ahead of lib/pr-shim/tmux in `zsh -lc` and
# `bash -lc`, so a bare kill-server from a lane reached the fleet server. Only codex lanes had the ZDOTDIR wrapper.
# Every case uses harmless commands only (tmux ls, tmux display -p, command -v): no kill of any kind, on any socket.
# No tmux server is involved: no PATH here holds a real tmux. The only tmux is a fake "brew" tmux that the decoy
# HOME's .zprofile and .bash_profile put first on PATH; it logs whether it was reached through the guard (the guard
# drops its own dir from PATH before it execs the next tmux) and the TMUX_TMPDIR it got. The lane env is the env part
# of the real lane script a dry-run `fleet launch` writes, for every CLI.
# (0) control: the same login shells without the lane's ZDOTDIR and BASH_ENV reach the fake tmux directly (bypass)
# (1) zsh -lc and bash -lc in every CLI's lane env resolve tmux to the guard and reach the fake tmux through it
# (2) on a default-socket fleet the same with TMUX unset, or with tmux by its full path, get the lane's private
#     TMUX_TMPDIR (/tmp/fleet-lt-UID/<lane>); a fleet on its own FLEET_TMUX_SOCKET gets none (its lanes get a decoy
#     TMUX instead, #680: test_tmux_socket_own.sh)
# (3) a dir ahead of the shim when the shell starts (PATH="$stub:$PATH" zsh -lc) still wins under zsh: tmux and fleet
# (4) the kit's own tmux calls in a lane (bin/fleet, lib/fleet_mesh.py) get the fleet's TMUX_TMPDIR back; one the
#     caller set itself is kept
# (5) the user's own BASH_ENV still runs in a lane's bash
# (6) fleet doctor's lane login shell check: blocks on a shim without bash-env.sh, ok on this tree
# (7) issue #687: a lane launched from another kit's lane: bash and zsh -l run (no shim chains into the other kit's,
#     which looped), and the user's own BASH_ENV still runs once
# LOGIN_TEST_KIT: run against another kit tree (an older checkout) for a red run. Exit 1 on any FAIL.
# issue #681: tmux guard tests never run on a developer Mac (it may run a live fleet); Linux and CI VMs only
if [ "$(uname)" = Darwin ] && [ "${GITHUB_ACTIONS:-}" != true ]; then
  echo "SKIP test_tmux_guard_login_shell.sh: tmux guard tests run only on Linux (the release gate's Linux leg) and in CI, never on a developer Mac (#681)"
  exit 0
fi
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV CODEX_HOME
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=${LOGIN_TEST_KIT:-$SRC}
KIT=$(cd "$KIT" && pwd -P)
T=$(mktemp -d /tmp/tglogin.XXXXXX); T=$(cd "$T" && pwd -P)
U=$(id -u)
LT=/tmp/fleet-lt-$U  # the lane script's private TMUX_TMPDIR parent (bin/fleet launch)
NAMES=()
cleanup() {
  local rc=$? n
  for n in ${NAMES[@]+"${NAMES[@]}"}; do rm -rf "/tmp/fleet-lt-$U/${n:?}"; done
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }

H=$T/home FB=$T/fakebrew ST=$T/stub TOOLS=$T/tools LOG=$T/tmux.log
mkdir -p "$H" "$FB" "$ST" "$TOOLS" "$T/state" "$T/work" "$T/bins" "$T/srv"
SHIM=$KIT/lib/pr-shim
# the fake brew tmux: via=guard when the guard ran first (its dir is gone from PATH), via=bypass when it did not.
# It prints nothing and exits 0, so `fleet layout` runs has-session and then list-panes.
cat > "$FB/tmux" <<EOF
#!/bin/sh
case ":\$PATH:" in *":$SHIM:"*) via=bypass ;; *) via=guard ;; esac
printf 'tmux via=%s tmpdir=%s args=%s\n' "\$via" "\${TMUX_TMPDIR:-}" "\$*" >> "$LOG"
EOF
printf '#!/bin/sh\nprintf "stub %%s args=%%s\\n" "${0##*/}" "$*" >> %q\n' "$LOG" > "$ST/tmux"
cp "$ST/tmux" "$ST/fleet"
printf '#!/bin/sh\necho brew-fleet >> %q\n' "$LOG" > "$FB/fleet"
chmod +x "$FB/tmux" "$FB/fleet" "$ST/tmux" "$ST/fleet"
printf 'export PATH=%q:$PATH\n' "$FB" > "$H/.zprofile"
cp "$H/.zprofile" "$H/.bash_profile"
# jq and python3 for the launcher, by full path, so no dir that holds a real tmux is on any PATH here
real() { type -aP "$1" | grep -v '/pr-shim/' | head -1; }
for x in jq python3; do p=$(real "$x") || { echo "SKIP no $x"; exit 0; }; printf '#!/bin/sh\nexec %q "$@"\n' "$p" > "$TOOLS/$x"; done
PY=$(real python3)
for c in claude codex opencode kiro-cli agy; do printf '#!/bin/sh\nexit 0\n' > "$T/bins/$c"; done
# OpenCode v1's flags on --help: an opencode lane start reads them to tell v1 from v2 (#389), and dies on none (#806)
printf '#!/bin/sh\n[ "${1:-}" != --help ] || echo "--port --agent --model"\nexit 0\n' > "$T/bins/opencode"
chmod +x "$TOOLS"/* "$T/bins"/*
BASE=$TOOLS:/usr/bin:/bin:/usr/sbin:/sbin
for d in /usr/bin /bin /usr/sbin /sbin; do
  [ ! -x "$d/tmux" ] || { echo "SKIP $d/tmux exists: no PATH without a real tmux on this host"; exit 0; }
done
ZSH=; for z in /bin/zsh /usr/bin/zsh; do [ -x "$z" ] && { ZSH=$z; break; }; done
[ -n "$ZSH" ] || echo "SKIP zsh cases: no zsh on this host"
BASH_BIN=/bin/bash

# the env lines of a lane script, from a dry-run launch in a decoy fleet: no tmux server, no host state, no real tmux
# (the FLEET_* drop above took run_all's compact-plugin stub, and an opencode launch with none is refused since #704: #748)
lane_env() {  # lane_env <cli> <name> [socket, default: default] -> $T/<name>.env
  # #680: a fleet with no socket named runs on tmux -L fleet now; FLEET_TMUX_SOCKET=default is the older
  # default-socket fleet these cases are about (#673's private TMUX_TMPDIR), and it skips the launcher's socket probe
  local sock=(FLEET_TMUX_SOCKET="${3:-default}")
  env -i HOME="$H" PATH="$T/bins:$BASE" FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$H/.config/fleet" \
    FLEET_ROLES_FILE="$T/no-roles.toml" TMUX=/fake/fleet.sock,1,0 ${sock[@]+"${sock[@]}"} \
    FLEET_OC_COMPACT_PLUGIN_DIR="$SRC/test/stubs/opencode-compact-plugin" \
    "$KIT/bin/fleet" launch --dry-run --cli "$1" --dir "$T/work" "$2" prompt "hello" 2>/dev/null \
    | sed -n '/^export FLEET_NAME=/,/^mkdir -p/p' | sed '$d' > "$T/$2.env"
  [ -s "$T/$2.env" ]
}
# run one command in a lane-like env: the lane script's env lines, then the command, under the decoy HOME. The tmux
# server's env has TMUX_TMPDIR=$T/srv, so the fleet's own value is known.
in_lane() {  # in_lane <envfile> <tmux-set:1|0> <cmd...>
  local f=$1 tm=(); [ "$2" = 1 ] && tm=(TMUX=/fake/fleet.sock,1,0); shift 2
  env -i HOME="$H" PATH="$BASE" TMPDIR="$T" TMUX_TMPDIR="$T/srv" ${tm[@]+"${tm[@]}"} \
    "$BASH_BIN" -c '. "$1"; shift; "$@"' _ "$f" "$@"
}
last() { tail -1 "$LOG" 2>/dev/null; }
tmpdir_of() { last | sed -n 's/.* tmpdir=\([^ ]*\) .*/\1/p'; }
via_of() { last | sed -n 's/^tmux \(via=[a-z]*\) .*/\1/p'; }
SHELLS=(); [ -n "$ZSH" ] && SHELLS+=("$ZSH"); SHELLS+=("$BASH_BIN")

# (0) control, so via=guard below can't come from a missing or broken fake: no lane hooks, the profile's tmux wins
n=tglogin-ctl-$$; NAMES+=("$n")
if lane_env claude "$n"; then
  grep -v 'ZDOTDIR\|BASH_ENV' "$T/$n.env" > "$T/$n.nohooks.env"
  for sh in ${SHELLS[@]+"${SHELLS[@]}"}; do
    : > "$LOG"; in_lane "$T/$n.nohooks.env" 1 "$sh" -lc 'tmux ls' >/dev/null 2>&1
    eq "(0) control: ${sh##*/} -lc without the lane's ZDOTDIR and BASH_ENV bypasses the guard" "$(via_of)" "via=bypass"
  done
else
  fail "(0) dry-run launch gave a lane script"
fi

for cli in claude codex opencode kiro agy; do
  n=tglogin-$cli-$$; NAMES+=("$n")
  if ! lane_env "$cli" "$n"; then fail "$cli: dry-run launch gave a lane script"; continue; fi
  for sh in ${SHELLS[@]+"${SHELLS[@]}"}; do
    b=${sh##*/}
    eq "(1) $cli: $b -lc resolves tmux to the guard" \
      "$(in_lane "$T/$n.env" 1 "$sh" -lc 'command -v tmux' 2>/dev/null | tail -1)" "$SHIM/tmux"
    : > "$LOG"; in_lane "$T/$n.env" 1 "$sh" -lc 'tmux ls' >/dev/null 2>&1
    eq "(1) $cli: $b -lc 'tmux ls' with TMUX set goes through the guard" "$(via_of)" "via=guard"
    : > "$LOG"; in_lane "$T/$n.env" 0 "$sh" -lc 'tmux display -p x' >/dev/null 2>&1
    eq "(2) $cli: $b -lc 'tmux display -p' with TMUX unset gets the private TMUX_TMPDIR" "$(tmpdir_of)" "$LT/$n"
    : > "$LOG"; in_lane "$T/$n.env" 0 "$sh" -lc "$(printf '%q' "$FB/tmux") ls" >/dev/null 2>&1
    eq "(2) $cli: $b -lc with tmux by its full path gets the private TMUX_TMPDIR" "$(tmpdir_of)" "$LT/$n"
  done
done

n=tglogin-sock-$$; NAMES+=("$n")
if lane_env claude "$n" "tglogin-sock-$$"; then
  : > "$LOG"; in_lane "$T/$n.env" 0 "$BASH_BIN" -lc 'tmux display -p x' >/dev/null 2>&1
  eq "(2) a fleet on its own FLEET_TMUX_SOCKET: the lane keeps the server's TMUX_TMPDIR" "$(tmpdir_of)" "$T/srv"
else
  fail "(2) dry-run launch with a socket gave a lane script"
fi

n=tglogin-claude-$$
if [ -n "$ZSH" ] && [ -s "$T/$n.env" ]; then
  : > "$LOG"; in_lane "$T/$n.env" 1 "$ZSH" -c 'PATH="$1:$PATH" '"$ZSH"' -lc "tmux ls; fleet ls"' _ "$ST" >/dev/null 2>&1
  eq "(3) PATH=\"\$stub:\$PATH\" zsh -lc: the tmux and fleet stubs win" "$(tr '\n' ' ' < "$LOG")" "stub tmux args=ls stub fleet args=ls "
fi

if [ -s "$T/$n.env" ]; then
  mesh_tmpdir='import sys, os; sys.path.insert(0, sys.argv[1]); import fleet_mesh; print(os.environ.get("TMUX_TMPDIR", ""))'
  eq "(4) lib/fleet_mesh.py in a lane uses the fleet's TMUX_TMPDIR" \
    "$(in_lane "$T/$n.env" 1 "$PY" -c "$mesh_tmpdir" "$KIT/lib" 2>/dev/null)" "$T/srv"
  eq "(4) lib/fleet_mesh.py keeps a TMUX_TMPDIR the caller set itself" \
    "$(in_lane "$T/$n.env" 1 env TMUX_TMPDIR="$T/own" "$PY" -c "$mesh_tmpdir" "$KIT/lib" 2>/dev/null)" "$T/own"
  # bin/fleet: `fleet layout` runs tm has-session and tm list-panes; the only tmux here is the fake, which logs them
  : > "$LOG"; in_lane "$T/$n.env" 1 env PATH="$SHIM:$FB:$BASE" FLEET_STATE="$T/state" \
    FLEET_CONFIG_DIR="$H/.config/fleet" "$KIT/bin/fleet" layout >/dev/null 2>&1
  eq "(4) bin/fleet in a lane runs tmux with the fleet's TMUX_TMPDIR" \
    "$(sed -n 's/.* tmpdir=\([^ ]*\) .*/\1/p' "$LOG" | sort -u | tr '\n' ' ')" "$T/srv "
  : > "$LOG"; in_lane "$T/$n.env" 1 env PATH="$SHIM:$FB:$BASE" FLEET_STATE="$T/state" TMUX_TMPDIR="$T/own" \
    FLEET_CONFIG_DIR="$H/.config/fleet" "$KIT/bin/fleet" layout >/dev/null 2>&1
  eq "(4) bin/fleet keeps a TMUX_TMPDIR the caller set itself" \
    "$(sed -n 's/.* tmpdir=\([^ ]*\) .*/\1/p' "$LOG" | sort -u | tr '\n' ' ')" "$T/own "
  printf 'echo user-bash-env-ran\n' > "$T/user.bashenv"
  printf 'export BASH_ENV=%q\n' "$T/user.bashenv" > "$T/pre.env"; cat "$T/$n.env" >> "$T/pre.env"
  eq "(5) the user's own BASH_ENV still runs first in a lane's bash" \
    "$(in_lane "$T/pre.env" 1 "$BASH_BIN" -c 'echo ok' 2>/dev/null | tr '\n' ' ')" "user-bash-env-ran ok "
fi

# (7) issue #687: a lane launched from another kit's lane (a test tree, a worktree kit). Inside a lane BASH_ENV and
# ZDOTDIR are that kit's shims; an older launcher took them for the user's own, and the other kit's shim then sourced
# itself forever (every bash segfaulted, zsh -l hit its recursion limit). FOREIGN is that other kit as it was: its
# bash-env.sh chains to FLEET_USER_BASH_ENV whenever it differs from BASH_ENV (the pre-#687 lines), and its zdotdir is
# this one without the #687 line.
FOREIGN=$T/foreign/lib/pr-shim
mkdir -p "$FOREIGN"
cp -R "$KIT/lib/pr-shim/zdotdir" "$FOREIGN/"
grep -v '^\[\[ \$_fleet_user_zd == \*/lib/pr-shim/zdotdir \]\]' "$KIT/lib/pr-shim/zdotdir/before.zsh" > "$FOREIGN/zdotdir/before.zsh"
cat > "$FOREIGN/bash-env.sh" <<'EOF'
if [ -n "${FLEET_USER_BASH_ENV:-}" ] && [ "$FLEET_USER_BASH_ENV" != "${BASH_ENV:-}" ] && [ -r "$FLEET_USER_BASH_ENV" ]; then
  . "$FLEET_USER_BASH_ENV"
fi
EOF
printf 'echo user-bash-env-ran\n' > "$T/user7.bashenv"
# control: the older shim really loops once another copy of it is the user's own (so the cases below can fail)
cp "$FOREIGN/bash-env.sh" "$T/foreign2.sh"
loop_rc=$(cd "$T" && { env -i PATH="$BASE" HOME="$H" BASH_ENV="$T/foreign2.sh" FLEET_USER_BASH_ENV="$FOREIGN/bash-env.sh" \
  "$BASH_BIN" -c 'echo ok' >/dev/null 2>&1; echo $?; })
if [ "$loop_rc" != 0 ]; then pass "(7) control: an older kit's bash-env.sh chained from another copy loops (rc $loop_rc)"
else fail "(7) control: the older bash-env.sh stand-in did not loop (rc 0), so (7) proves nothing"; fi
n=tglogin-claude-$$
if [ -s "$T/$n.env" ]; then
  printf 'export BASH_ENV=%q ZDOTDIR=%q\n' "$FOREIGN/bash-env.sh" "$FOREIGN/zdotdir" > "$T/hop.env"; cat "$T/$n.env" >> "$T/hop.env"
  out=$(in_lane "$T/hop.env" 1 "$BASH_BIN" -c 'echo ok' 2>&1); rc=$?
  eq "(7) launched from another kit's lane: bash runs (rc $rc)" "$out" "ok"
  eq "(7) launched from another kit's lane: the other kit's shim is not kept as the user's BASH_ENV" \
    "$(in_lane "$T/hop.env" 1 "$BASH_BIN" -c 'printf %s "${FLEET_USER_BASH_ENV-unset}"' 2>&1)" "unset"
  if [ -n "$ZSH" ]; then
    eq "(7) launched from another kit's lane: zsh -lc runs with no recursion errors" \
      "$(in_lane "$T/hop.env" 1 "$ZSH" -lc 'echo ok' 2>&1)" "ok"
    eq "(7) launched from another kit's lane: the other kit's zdotdir is not kept as the user's ZDOTDIR" \
      "$(in_lane "$T/hop.env" 1 "$ZSH" -c 'printf %s "${FLEET_USER_ZDOTDIR-unset}"' 2>&1)" "unset"
  fi
  printf 'export FLEET_USER_BASH_ENV=%q BASH_ENV=%q ZDOTDIR=%q\n' "$T/user7.bashenv" "$FOREIGN/bash-env.sh" "$FOREIGN/zdotdir" > "$T/hopuser.env"
  cat "$T/$n.env" >> "$T/hopuser.env"
  eq "(7) launched from another kit's lane: the user's own BASH_ENV still runs, once" \
    "$(in_lane "$T/hopuser.env" 1 "$BASH_BIN" -c 'echo ok' 2>&1 | tr '\n' ' ')" "user-bash-env-ran ok "
else
  fail "(7) dry-run launch gave a lane script"
fi
# a lane an older launcher already started that way: its FLEET_USER_* name the other kit's shims; this kit's shims
# never chain into them
eq "(7) this bash-env.sh never chains into another kit's" \
  "$(cd "$T" && env -i PATH="$BASE" HOME="$H" BASH_ENV="$SHIM/bash-env.sh" FLEET_USER_BASH_ENV="$FOREIGN/bash-env.sh" "$BASH_BIN" -c 'echo ok' 2>&1)" "ok"
if [ -n "$ZSH" ]; then
  eq "(7) this zdotdir never chains into another kit's" \
    "$(cd "$T" && env -i PATH="$BASE" HOME="$H" ZDOTDIR="$SHIM/zdotdir" FLEET_USER_ZDOTDIR="$FOREIGN/zdotdir" "$ZSH" -lc 'echo ok' 2>&1)" "ok"
fi

# (6) doctor: its lane login shell check, on this tree and on a copy of its shim without bash-env.sh (the pre-#673
# bash state); zsh keeps the codex-era wrapper there, so only bash must block
mkdir -p "$T/old/lib"
cp -R "$KIT/lib/pr-shim" "$T/old/lib/"
rm -f "$T/old/lib/pr-shim/bash-env.sh"
doc='import sys; sys.path.insert(0, sys.argv[1]); import fleet_doctor as d; d.ROOT = sys.argv[2]
print(" ".join("%s:%s" % (i["name"].split()[0], i["verdict"]) for i in d.check_tmux_guard_login()))'
got=$(env -i HOME="$H" PATH="$BASE" "$PY" -c "$doc" "$KIT/lib" "$T/old" 2>&1)
case $got in *"bash:blocks"*) pass "(6) doctor blocks a lane bash -lc that misses the guard: $got" ;;
  *) fail "(6) doctor on a shim without bash-env.sh: $got" ;; esac
got=$(env -i HOME="$H" PATH="$BASE" "$PY" -c "$doc" "$KIT/lib" "$KIT" 2>&1)
case $got in *"bash:ok"*) case $got in *blocks*|*hint*) fail "(6) doctor on this tree: $got" ;;
  *) pass "(6) doctor ok on this tree: $got" ;; esac ;; *) fail "(6) doctor on this tree: $got" ;; esac

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
