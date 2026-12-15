#!/usr/bin/env bash
# own-tmux: no tmux server and no tmux call; every case is `command -v` or `echo $PATH` in a lane-like shell
# test_lane_bin_path.sh: issue #755, a box's own command dir on every lane's PATH. $FLEET_CONFIG_DIR/lane-bin goes
# right after lib/pr-shim in the lane script, and the zsh and bash login hooks put it back there after the profile
# (macOS path_helper, a Homebrew line) has prepended its dirs, so a box-local wrapper (lbtool here, a made-up name)
# wins in every lane shell while the PR shim and the tmux guard still come first.
# The lane env is the env part of the real lane script a dry-run `fleet launch` writes, for every CLI, in a decoy
# fleet (decoy HOME, FLEET_STATE, FLEET_CONFIG_DIR with a space in it). The decoy HOME's .zprofile and .bash_profile
# put a fake "brew" dir first, holding its own lbtool. On a Mac the real /etc/zprofile and /etc/profile path_helper
# run too.
# (0) control: the same login shells without the lane's ZDOTDIR and BASH_ENV find the brew lbtool (the profile wins)
# (1) every CLI: zsh -lc, bash -lc, zsh -c, bash -c and sh -c find lane-bin/lbtool; gh and tmux in lane-bin never
#     beat the shim's; lane-bin is on PATH once, right behind the shim, in a login shell
# (2) no lane-bin dir: no lane-bin on PATH, and a FLEET_LANE_BIN inherited from the launching shell is unset
# (3) PATH="$stub:$PATH" zsh -lc: a dir ahead of the shim at start still wins over lane-bin
# (4) FLEET_PR_SHIM=0 and FLEET_TMUX_GUARD=0: lane-bin still goes first on the lane's PATH
# (5) a config dir whose path holds a ':' is skipped
# LANE_BIN_TEST_KIT: run against another kit tree (an older checkout) for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE ZDOTDIR BASH_ENV CODEX_HOME
. "$(dirname "$0")/no_host_roles.sh"  # #255: the FLEET_* drop above took run_all's roles.toml shield
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
KIT=${LANE_BIN_TEST_KIT:-$SRC}
KIT=$(cd "$KIT" && pwd -P)
T=$(mktemp -d /tmp/tglanebin.XXXXXX); T=$(cd "$T" && pwd -P)
U=$(id -u)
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

H=$T/home FB=$T/fakebrew ST=$T/stub TOOLS=$T/tools
CFG="$T/cfg dir/fleet" LB="$T/cfg dir/fleet/lane-bin"
mkdir -p "$H" "$FB" "$ST" "$TOOLS" "$T/state" "$T/work" "$T/bins" "$LB" "$T/nocfg/fleet"
SHIM=$KIT/lib/pr-shim
for d in "$FB" "$ST" "$LB"; do
  for c in lbtool gh tmux; do printf '#!/bin/sh\nexit 0\n' > "$d/$c"; chmod +x "$d/$c"; done
done
printf 'export PATH=%q:$PATH\n' "$FB" > "$H/.zprofile"
cp "$H/.zprofile" "$H/.bash_profile"
real() { type -aP "$1" | grep -v '/pr-shim/' | head -1; }
for x in jq python3; do p=$(real "$x") || { echo "SKIP no $x"; exit 0; }; printf '#!/bin/sh\nexec %q "$@"\n' "$p" > "$TOOLS/$x"; done
for c in claude codex opencode kiro-cli agy; do printf '#!/bin/sh\nexit 0\n' > "$T/bins/$c"; done
printf '#!/bin/sh\n[ "${1:-}" != --help ] || echo "--port --agent --model"\nexit 0\n' > "$T/bins/opencode"  # OpenCode v1's flags: fleet reads them (#389)
chmod +x "$TOOLS"/* "$T/bins"/*
BASE=$TOOLS:/usr/bin:/bin:/usr/sbin:/sbin
ZSH=; for z in /bin/zsh /usr/bin/zsh; do [ -x "$z" ] && { ZSH=$z; break; }; done
[ -n "$ZSH" ] || echo "SKIP zsh cases: no zsh on this host"
BASH_BIN=/bin/bash

# lane_env <cli> <name> <config dir> [VAR=value ...]: the env lines of a dry-run launch's lane script -> $T/<name>.env
lane_env() {
  local cli=$1 n=$2 cfg=$3; shift 3
  env -i HOME="$H" PATH="$T/bins:$BASE" FLEET_STATE="$T/state" FLEET_CONFIG_DIR="$cfg" \
    FLEET_ROLES_FILE="$T/no-roles.toml" TMUX=/fake/fleet.sock,1,0 FLEET_TMUX_SOCKET=default \
    FLEET_OC_COMPACT_PLUGIN_DIR="$SRC/test/stubs/opencode-compact-plugin" "$@" \
    "$KIT/bin/fleet" launch --dry-run --cli "$cli" --dir "$T/work" "$n" prompt "hello" 2>/dev/null \
    | sed -n '/^export FLEET_NAME=/,/^mkdir -p/p' | sed '$d' > "$T/$n.env"
  [ -s "$T/$n.env" ]
}
# in_lane <envfile> <cmd...>: the lane script's env lines, then the command, under the decoy HOME
in_lane() {
  local f=$1; shift
  env -i HOME="$H" PATH="$BASE" TMPDIR="$T" TMUX=/fake/fleet.sock,1,0 "$BASH_BIN" -c '. "$1"; shift; "$@"' _ "$f" "$@"
}
SHELLS=(); [ -n "$ZSH" ] && SHELLS+=("$ZSH"); SHELLS+=("$BASH_BIN")
count_lb='p=":$PATH:"; n=0; while case $p in *":$FLEET_LANE_BIN:"*) true ;; *) false ;; esac; do n=$((n+1)); p=${p#*":$FLEET_LANE_BIN:"}; p=":$p"; done; echo "$n"'

# (0) control, so lane-bin below can't come from a profile that never ran
n=tglanebin-ctl-$$; NAMES+=("$n")
if lane_env claude "$n" "$CFG"; then
  grep -v 'ZDOTDIR\|BASH_ENV' "$T/$n.env" > "$T/$n.nohooks.env"
  for sh in ${SHELLS[@]+"${SHELLS[@]}"}; do
    eq "(0) control: ${sh##*/} -lc without the lane's ZDOTDIR and BASH_ENV finds the profile's lbtool" \
      "$(in_lane "$T/$n.nohooks.env" "$sh" -lc 'command -v lbtool' 2>/dev/null | tail -1)" "$FB/lbtool"
  done
else
  fail "(0) dry-run launch gave a lane script"
fi

for cli in claude codex opencode kiro agy; do
  n=tglanebin-$cli-$$; NAMES+=("$n")
  if ! lane_env "$cli" "$n" "$CFG"; then fail "$cli: dry-run launch gave a lane script"; continue; fi
  for sh in ${SHELLS[@]+"${SHELLS[@]}"}; do
    b=${sh##*/}
    for fl in -lc -c; do
      eq "(1) $cli: $b $fl finds lane-bin/lbtool" \
        "$(in_lane "$T/$n.env" "$sh" "$fl" 'command -v lbtool' 2>/dev/null | tail -1)" "$LB/lbtool"
      eq "(1) $cli: $b $fl: gh and tmux stay the shim's" \
        "$(in_lane "$T/$n.env" "$sh" "$fl" 'command -v gh; command -v tmux' 2>/dev/null | tail -2 | tr '\n' ' ')" "$SHIM/gh $SHIM/tmux "
    done
    eq "(1) $cli: $b -lc: PATH starts with the shim, then lane-bin" \
      "$(in_lane "$T/$n.env" "$sh" -lc 'printf "%s\n" "$PATH"' 2>/dev/null | tail -1 | cut -d: -f1-2)" "$SHIM:$LB"
    eq "(1) $cli: $b -lc: lane-bin is on PATH once" \
      "$(in_lane "$T/$n.env" "$sh" -lc "$count_lb" 2>/dev/null | tail -1)" "1"
  done
  eq "(1) $cli: sh -c finds lane-bin/lbtool" \
    "$(in_lane "$T/$n.env" /bin/sh -c 'command -v lbtool' 2>/dev/null | tail -1)" "$LB/lbtool"
done

# (2) a box with no lane-bin dir: nothing added, and a FLEET_LANE_BIN from the launching shell (a lane started from a
# lane of another fleet) does not follow the lane into its shells
n=tglanebin-off-$$; NAMES+=("$n")
if lane_env claude "$n" "$T/nocfg/fleet" FLEET_LANE_BIN="$LB"; then
  if grep -q 'FLEET_LANE_BIN=\|/fleet/lane-bin' "$T/$n.env"; then fail "(2) no lane-bin dir: the lane script sets a lane-bin"
  else pass "(2) no lane-bin dir: the lane script sets no lane-bin"; fi
  printf 'export FLEET_LANE_BIN=%q\n' "$LB" > "$T/$n.pre.env"; cat "$T/$n.env" >> "$T/$n.pre.env"
  for sh in ${SHELLS[@]+"${SHELLS[@]}"}; do
    eq "(2) no lane-bin dir: ${sh##*/} -lc, an inherited FLEET_LANE_BIN is unset and the profile's lbtool wins" \
      "$(in_lane "$T/$n.pre.env" "$sh" -lc 'printf "%s %s\n" "${FLEET_LANE_BIN-unset}" "$(command -v lbtool)"' 2>/dev/null | tail -1)" \
      "unset $FB/lbtool"
  done
else
  fail "(2) dry-run launch with no lane-bin gave a lane script"
fi

# (3) a dir ahead of the shim when the shell starts still wins under zsh, over lane-bin too
n=tglanebin-claude-$$
if [ -n "$ZSH" ] && [ -s "$T/$n.env" ]; then
  eq "(3) PATH=\"\$stub:\$PATH\" zsh -lc: the stub's lbtool wins" \
    "$(in_lane "$T/$n.env" "$ZSH" -c 'PATH="$1:$PATH" '"$ZSH"' -lc "command -v lbtool"' _ "$ST" 2>/dev/null | tail -1)" "$ST/lbtool"
fi

# (4) shim and guard off: lane-bin alone goes first
n=tglanebin-noshim-$$; NAMES+=("$n")
if lane_env claude "$n" "$CFG" FLEET_PR_SHIM=0 FLEET_TMUX_GUARD=0; then
  eq "(4) FLEET_PR_SHIM=0 FLEET_TMUX_GUARD=0: bash -c finds lane-bin/lbtool" \
    "$(in_lane "$T/$n.env" "$BASH_BIN" -c 'command -v lbtool' 2>/dev/null | tail -1)" "$LB/lbtool"
else
  fail "(4) dry-run launch with the shim off gave a lane script"
fi

# (5) a config dir whose path holds a ':' is skipped: on PATH it would split into two dirs
n=tglanebin-colon-$$; NAMES+=("$n")
mkdir -p "$T/co:lon/fleet/lane-bin"
if lane_env claude "$n" "$T/co:lon/fleet"; then
  if grep -q 'FLEET_LANE_BIN=\|co:lon/fleet/lane-bin' "$T/$n.env"; then fail "(5) a config dir with ':' in its path: the lane script sets a lane-bin"
  else pass "(5) a config dir with ':' in its path: the lane script sets no lane-bin"; fi
else
  fail "(5) dry-run launch with a ':' config dir gave a lane script"
fi

echo "---"
if [ "$fails" -gt 0 ]; then echo "FAIL test_lane_bin_path.sh: $fails failure(s)"; exit 1; fi
echo "PASS test_lane_bin_path.sh"
