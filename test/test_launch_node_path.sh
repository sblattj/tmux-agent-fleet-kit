#!/usr/bin/env bash
# Issue #473: a lane started from a bare PATH finds the node the login shell finds, or the launcher says there is none.
# Launch, reopen and desk start; every CLI's run script. Scratch HOME, fake nodes, stub CLIs, private tmux server.
# NODE_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${NODE_TEST_FLEET:-$HERE/../bin/fleet}
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
for d in /usr/bin /bin /usr/sbin /sbin; do
  [ ! -x "$d/node" ] || { echo "SKIP $d/node exists: no PATH without node on this host"; exit 0; }
done
T=$(mktemp -d "${TMPDIR:-/tmp}/nodepath.XXXXXX"); T=$(cd "$T" && pwd -P)
SOCK=nodepath-$$
H="$T/home dir"  # a space: the dir is quoted in the run script
UN="$H/user node/bin"
mkdir -p "$UN" "$T/sys" "$T/tools" "$T/work" "$T/state" "$H/.config/fleet"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1
  for p in $(pgrep -f "^sleep [789]$$\$"); do kill "$p" 2>/dev/null; done  # a failed "nothing is left running" check
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

real() { type -aP "$1" | grep -v '/pr-shim/' | head -1; }  # in a lane the first tmux is the kit's guard
for x in tmux jq python3; do
  printf '#!/bin/sh\nexec %q "$@"\n' "$(real "$x")" > "$T/tools/$x"
done
printf '#!/bin/sh\necho user-local\n' > "$UN/node"
printf '#!/bin/sh\necho system\n' > "$T/sys/node"
cat > "$T/cli" <<'S'
#!/bin/sh
[ "${1:-}" != --help ] || { echo "--port --agent --model"; exit 0; }  # OpenCode v1's flags (#389)
{ echo "node=$(command -v node)"; echo "first=${PATH%%:*}"; echo "secret=${LOGIN_ONLY:-unset}"; } > "$FLEET_STATE/$FLEET_NAME.tmp"
mv "$FLEET_STATE/$FLEET_NAME.tmp" "$FLEET_STATE/$FLEET_NAME.seen"
exec sleep 300
S
# the login shell is bash here (on every host), its profile adds the node dir, prints noise and sets a variable
printf 'echo welcome\nexport LOGIN_ONLY=leak\nexport PATH="$HOME/user node/bin:$PATH"\n' > "$H/.bash_profile"
printf '#!/bin/sh\necho ran >> %q\nexit 1\n' "$T/none.ran" > "$T/sh-none"
printf '#!/bin/sh\necho ran >> %q\nsleep 7%s\n' "$T/hang.ran" "$$" > "$T/sh-hang"  # an argument no other process has
printf '#!/bin/sh\necho ran >> %q\neval "${3%%%%;*}"\necho /nonexistent/bin/node\necho node\n' "$T/bogus.ran" > "$T/sh-bogus"
chmod +x "$T"/tools/* "$UN/node" "$T/sys/node" "$T/cli" "$T"/sh-*

BASE=$T/tools:/usr/bin:/bin:/usr/sbin:/sbin
P=$BASE SH=/bin/bash AC= LIMIT=2
fleet() {
  env -i HOME="$H" USER="$(id -un)" TERM=xterm-256color TMPDIR="$T" PATH="$P" SHELL="$SH" FLEET_ACCOUNT_SHELL="${AC:-$SH}" \
    FLEET_STATE="$T/state" FLEET_TMUX_SOCKET="$SOCK" FLEET_TMUX_SESSION=np FLEET_NO_DESKS=1 FLEET_STOP_WAIT=0 \
    FLEET_SCHEDULE_SPAWN=0 FLEET_SIDE_WATCH_SPAWN=0 FLEET_LOGIN_ENV=off FLEET_CDP_URL=http://127.0.0.1:1 FLEET_NODE_PROBE_TIMEOUT="$LIMIT" FLEET_CDP_BREW_PREFIXES="$T/brew" \
    FLEET_CLAUDE_BIN="$T/cli" FLEET_CODEX_BIN="$T/cli" FLEET_OPENCODE_BIN="$T/cli" FLEET_KIRO_BIN="$T/cli" FLEET_AGY_BIN="$T/cli" \
    FLEET_OC_COMPACT_PLUGIN_DIR="$HERE/stubs/opencode-compact-plugin" FLEET_CLAUDE_MANAGED_DIRS= \
    $VIA "$FLEET" "$@" 2>&1
}
VIA=  # a command in front of fleet (the interrupted launches)
FAILS=0
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); fi; }
has() { case $1 in *"$2"*) return 0 ;; esac; return 1; }
hasnt() { ! has "$1" "$2"; }
seen() { # lane key -> the value the lane's CLI saw
  local i; for i in $(seq 80); do [ -s "$T/state/$1.seen" ] && break; sleep 0.25; done
  sed -n "s/^$2=//p" "$T/state/$1.seen" 2>/dev/null
}
echo go > "$T/p.txt"
start() { local n=$1; shift; fleet launch --no-proof --cli opencode --dir "$T/work" "$@" "$n" prompt "$T/p.txt"; }
WARN='WARN no node'

# ---- (1) launch
out=$(start N1)
eq "bare PATH: the lane finds the login shell's node" "$UN/node" "$(seen N1 node)"
eq "bare PATH: the kit's guards stay first" "$KIT/lib/pr-shim" "$(seen N1 first)"
eq "bare PATH: no other login shell variable reaches the lane" unset "$(seen N1 secret)"
t "bare PATH: no warning when node was found" hasnt "$out" "$WARN"
P=$T/sys:$BASE; out=$(start N2); P=$BASE
eq "control: node already on PATH stays the one used" "$T/sys/node" "$(seen N2 node)"
P=$T/sys:$BASE SH=$T/sh-none; out=$(start N3); P=$BASE SH=/bin/bash
t "control: node already on PATH asks no login shell" test ! -e "$T/none.ran"
t "control: node already on PATH prints no warning" hasnt "$out" "$WARN"

# ---- (2) none found: the launcher says so and the lane still starts
for s in none hang bogus; do
  SH=$T/sh-$s; out=$(start "W$s"); SH=/bin/bash
  t "login shell $s: the launcher warns" has "$out" "$WARN"
  t "login shell $s: the lane still starts" has "$out" "OK W$s "
  eq "login shell $s: the lane has no node" "" "$(seen "W$s" node)"
done

# ---- (2b) other shells, and node set up only in an interactive file
# a host whose system-wide zsh files already add a node can't show the "only in .zshrc" cases
mkdir -p "$T/empty"; hostnode=
if [ -x /bin/zsh ]; then
  hostnode=$(env -i HOME="$T/empty" PATH=/usr/bin:/bin:/usr/sbin:/sbin TERM=dumb /bin/zsh -l -c 'command -v node' 2>/dev/null </dev/null)
  printf 'echo hi; export PATH="$HOME/user node/bin:$PATH"\n' > "$H/.zprofile"
  SH=/bin/zsh; out=$(start Z1)
  eq "zsh: node from .zprofile, with extra startup text" "$UN/node" "$(seen Z1 node)"
  mv "$H/.zprofile" "$H/.zshrc"
  if [ -z "$hostnode" ]; then
    out=$(start Z2)
    t "zsh: node only in .zshrc and in no known place: the launcher warns" has "$out" "$WARN"
  else echo "SKIP zsh .zshrc cases: this host's login zsh finds $hostnode"; fi
else echo "SKIP zsh cases: no /bin/zsh"; fi
FNM="$H/.local/share/fnm/node-versions/v22.3.0/installation/bin"
mkdir -p "$FNM"; cp "$UN/node" "$FNM/node"
if [ -x /bin/zsh ] && [ -z "$hostnode" ]; then
  printf 'export PATH="%s:$PATH"\n' "$FNM" > "$H/.zshrc"
  out=$(start Z3)
  eq "zsh: an fnm node only .zshrc sets up is found in the list" "$FNM/node" "$(seen Z3 node)"
fi
# not POSIX: fish takes -l -c and command -v; tcsh refuses -l with other flags
cat > "$T/sh-fish" <<'S'
#!/bin/sh
case "$1 $2 $3" in "-l -c echo fleet-node-"*"; command -v node") ;; *) echo "fish: unsupported syntax: $*"; exit 127 ;; esac
eval "${3%%;*}"; echo "$HOME/user node/bin/node"
S
chmod +x "$T/sh-fish"
SH=$T/sh-fish; out=$(start F1)
eq "a fish-like shell is asked in words it knows" "$UN/node" "$(seen F1 node)"
FISH=$(real fish)
if [ -n "$FISH" ]; then
  mkdir -p "$H/.config/fish"; printf 'set -gx PATH "$HOME/user node/bin" $PATH\n' > "$H/.config/fish/config.fish"
  SH=$FISH; out=$(start F2); eq "real fish: the login shell's node" "$UN/node" "$(seen F2 node)"
else echo "SKIP real fish: not installed"; fi
for s in hang tcsh; do
  SH=$T/sh-$s; [ "$s" != tcsh ] || SH=/bin/tcsh
  [ -x "$SH" ] || { echo "SKIP $s: not installed"; continue; }
  out=$(start "L$s")
  eq "$s: falls back to the list" "$FNM/node" "$(seen "L$s" node)"
  t "$s: the launcher names the dir and the list" has "$out" "node for L$s: $FNM (from the list"
  t "$s: no warning" hasnt "$out" "$WARN"
done
SH=/bin/bash; out=$(start L1)
eq "the login shell's node comes before the list" "$UN/node" "$(seen L1 node)"

# ---- (2c) startup text with no newline at its end, a profile's background job, an interrupted launch
gone() { # sleep-argument -> 0 once no such sleep runs
  local i; for i in $(seq 20); do pgrep -f "sleep $1\$" >/dev/null || return 0; sleep 0.1; done; return 1
}
mv "$H/.bash_profile" "$T/bash_profile.off"; mv "$H/.local/share/fnm" "$T/fnm.off"
for s in bash zsh; do
  [ -x "/bin/$s" ] || { echo "SKIP $s title escape: no /bin/$s"; continue; }
  f=$H/.bash_profile; [ "$s" = bash ] || f=$H/.zprofile
  printf 'printf "\\033]0;term\\007"\nsleep 8%s &\nexport PATH="$HOME/user node/bin:$PATH"\n' "$$" > "$f"
  SH=/bin/$s; out=$(start "T$s")
  eq "$s: a title escape with no newline does not hide node" "$UN/node" "$(seen "T$s" node)"
  t "$s: a background job of the profile is stopped" gone "8$$"
  rm -f "$f"
done
sleep "9$$" & ctl=$!
if gone "9$$"; then echo "FAIL control: gone() misses a running sleep"; FAILS=$((FAILS+1)); else echo "PASS control: gone() sees a running sleep"; fi
kill "$ctl"; wait "$ctl" 2>/dev/null
# python starts it: a background job of this script would ignore SIGINT
cat > "$T/interrupt.py" <<'S'
import os, signal, subprocess, sys, time
ran, sig = sys.argv[1], getattr(signal, sys.argv[2])
p = subprocess.Popen(sys.argv[3:], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
end = time.time() + 30
while not os.path.exists(ran) and time.time() < end:
    time.sleep(0.05)
time.sleep(0.3)
os.killpg(p.pid, sig)
try:
    p.wait(timeout=10)
except subprocess.TimeoutExpired:
    os.killpg(p.pid, signal.SIGKILL)
    sys.exit("still running 10 s after " + sys.argv[2])
S
VIA=; LIMIT=60 SH=$T/sh-hang
for s in SIGINT SIGTERM SIGHUP; do
  rm -f "$T/hang.ran"; VIA="python3 $T/interrupt.py $T/hang.ran $s"
  out=$(start "I$s"); rc=$?
  t "$s during the lookup: the launch ends" test "$rc" = 0
  t "$s during the lookup: the login shell was running" test -e "$T/hang.ran"
  t "$s during the lookup: nothing is left running" gone "7$$"
  t "$s during the lookup: no lane was started" test ! -e "$T/state/I$s.seen"
done
VIA=; LIMIT=2

# ---- (2d) $SHELL is asked first, then the account's shell; a plain sh goes last (cron sets SHELL=/bin/sh). One limit
mv "$T/bash_profile.off" "$H/.bash_profile"; cp "$H/.bash_profile" "$T/bash_profile.keep"
ZN="$H/zsh node/bin"; mkdir -p "$ZN"; cp "$UN/node" "$ZN/node"
for sys in with without; do
  # each shell reads its own file. "with": a node on the system-wide PATH (Homebrew's on a Mac), behind the user's own
  add=; [ "$sys" = without ] || add=:$T/sys
  printf 'export PATH="$PATH%s"\n' "$add" > "$H/.profile"
  printf 'export PATH="$HOME/user node/bin:$PATH%s"\n' "$add" > "$H/.bash_profile"
  printf 'export PATH="$HOME/zsh node/bin:$PATH%s"\n' "$add" > "$H/.zprofile"
  if [ "$sys" = with ]; then
    sysnode=$(env -i HOME="$H" PATH="$BASE" /bin/sh -l -c 'command -v node' 2>/dev/null)
    t "control: a login sh finds a node that is not the user's ($sysnode)" test -n "$sysnode" -a "$sysnode" != "$UN/node"
  fi
  SH=/bin/sh AC=/bin/bash; out=$(start "Ab$sys")
  eq "SHELL=/bin/sh, a bash account, $sys a system node: the account's node" "$UN/node" "$(seen "Ab$sys" node)"
  [ -x /bin/zsh ] || { echo "SKIP zsh account cases: no /bin/zsh"; continue; }
  SH=/bin/sh AC=/bin/zsh; out=$(start "Az$sys")
  eq "SHELL=/bin/sh, a zsh account, $sys a system node: the account's node" "$ZN/node" "$(seen "Az$sys" node)"
  SH=/bin/bash AC=/bin/zsh; out=$(start "Sb$sys")
  eq "SHELL=bash, a zsh account, $sys a system node: SHELL's node" "$UN/node" "$(seen "Sb$sys" node)"
  SH=/bin/zsh AC=/bin/bash; out=$(start "Sz$sys")
  eq "SHELL=zsh, a bash account, $sys a system node: SHELL's node" "$ZN/node" "$(seen "Sz$sys" node)"
done
rm -f "$H/.zprofile"; mv "$T/bash_profile.keep" "$H/.bash_profile"
printf 'PATH="$PATH:%s"; export PATH\n' "$T/sys" > "$H/.profile"
printf '#!/bin/sh\nsleep 3\nexec /bin/bash "$@"\n' > "$T/sh-slow"; chmod +x "$T/sh-slow"
printf '#!/bin/sh\nexec /bin/sh "$@"\n' > "$T/dash"; chmod +x "$T/dash"  # not a symlink: sh acts on the name it is run by
SH=$T/dash AC=/bin/bash; out=$(start A1)
eq "SHELL is dash: the account's node" "$UN/node" "$(seen A1 node)"
SH=/bin/sh AC=$T/sh-slow LIMIT=5; out=$(start A2); LIMIT=2
eq "SHELL=/bin/sh: an account's shell that takes 3 of 5 s still wins" "$UN/node" "$(seen A2 node)"
AC=$T/sh-none; out=$(start A3)
eq "SHELL=/bin/sh: asked last, when the account's shell finds none" "$sysnode" "$(seen A3 node)"
AC=/bin/bash SH=$T/no-such-shell; out=$(start A4)
eq "a SHELL that does not exist: the account's shell is asked" "$UN/node" "$(seen A4 node)"
got=$(env -i HOME="$H" FLEET_ACCOUNT_SHELL=/bin/bash PATH="$BASE" python3 "$KIT/lib/fleet_login_node.py")
eq "SHELL unset: the account's shell is asked" "$UN" "$got"
got=$(env -i HOME="$H" SHELL="$T/no-such-shell" FLEET_ACCOUNT_SHELL="$T/no-such-shell" PATH="$BASE" python3 "$KIT/lib/fleet_login_node.py")
eq "neither shell can be run: /bin/sh is asked" "$(cd "$(dirname "${sysnode:?}")" && pwd -P)" "$got"
SH=$T/sh-hang LIMIT=6; out=$(start A5); LIMIT=2
eq "a SHELL that hangs: the account's shell still gets its turn" "$UN/node" "$(seen A5 node)"
SH=$T/sh-none; out=$(start A6)
eq "a SHELL that finds none: the account's shell is asked" "$UN/node" "$(seen A6 node)"
SH=$T/sh-hang
probe_s() { # seconds the lookup takes
  SHELL=$SH FLEET_ACCOUNT_SHELL=$AC FLEET_NODE_PROBE_TIMEOUT=$LIMIT HOME=$H python3 - "$KIT/lib/fleet_login_node.py" <<'S'
import subprocess, sys, time
t = time.time(); p = subprocess.Popen([sys.executable, sys.argv[1]], stdout=subprocess.DEVNULL)
try:
    p.wait(timeout=20)
except subprocess.TimeoutExpired:
    p.terminate(); p.wait()
print(int(time.time() - t))
S
}
cp "$T/sh-hang" "$T/sh-hang2"; AC=$T/sh-hang2 LIMIT=4; s=$(probe_s)
t "two shells that hang share one limit of 4 s (took $s)" test "$s" -ge 3 -a "$s" -lt 8
LIMIT=inf; s=$(probe_s)
t "a limit of inf is the default 5 s (took $s)" test "$s" -ge 4 -a "$s" -lt 15
for v in nan 0 -1 -inf soon; do
  got=$(env -i HOME="$H" SHELL=/bin/bash FLEET_ACCOUNT_SHELL=/bin/bash FLEET_NODE_PROBE_TIMEOUT="$v" PATH="$BASE" python3 "$KIT/lib/fleet_login_node.py")
  eq "a limit of $v is the default" "$UN" "$got"
done
cp "$H/.bash_profile" "$T/bash_profile.keep"
echo "trap 'echo \"\$BASH_EXECUTION_STRING\"' EXIT" >> "$H/.bash_profile"
got=$(env -i HOME="$H" SHELL=/bin/bash FLEET_ACCOUNT_SHELL=/bin/bash PATH="$BASE" python3 "$KIT/lib/fleet_login_node.py")
eq "an EXIT trap that prints the command text does not hide node" "$UN" "$got"
mv "$T/bash_profile.keep" "$H/.bash_profile"
ash=$(python3 -c 'import os,pwd; print(os.path.basename(pwd.getpwuid(os.getuid()).pw_shell))')
case $ash in
  bash|zsh) cp "$H/.bash_profile" "$H/.zprofile"
    got=$(env -i HOME="$H" SHELL=/bin/sh PATH="$BASE" python3 "$KIT/lib/fleet_login_node.py")
    eq "the account's shell comes from the account ($ash)" "$UN" "$got"; rm -f "$H/.zprofile" ;;
  *) echo "SKIP the account's own shell is $ash" ;;
esac
rm -f "$H/.profile"; SH=/bin/bash AC= LIMIT=2

# ---- (2e) the list skips what can't be used. The shell exists and finds none: with no usable shell the host's own
# /bin/sh is asked, and that finds a node on a Mac with Homebrew's
mkdir -p "$T/dirnode/node" "$T/co:lon/fnm/node-versions/v22.0.0/installation/bin"
cp "$UN/node" "$T/co:lon/fnm/node-versions/v22.0.0/installation/bin/node"
mv "$T/fnm.off" "$H/.local/share/fnm"
got=$(env -i HOME="$H" PATH="$T/dirnode:$BASE" FNM_DIR="$T/co:lon/fnm" FLEET_CDP_BREW_PREFIXES="$T/brew" \
  SHELL="$T/sh-none" FLEET_ACCOUNT_SHELL="$T/sh-none" \
  bash -c '. "$1/lib/fleet_node_candidates.sh"; fleet_node_find "$1/lib"' _ "$KIT")
eq "the list skips a directory named node and a dir with a colon" "list $FNM" "$got"

# ---- (3) an explicit --env PATH wins
out=$(start E1 --env "PATH=$T/sys:$BASE")
eq "--env PATH wins" "$T/sys/node" "$(seen E1 node)"
rm -f "$T/none.ran"; SH=$T/sh-none; out=$(start E2 --env "PATH=$BASE"); SH=/bin/bash
eq "--env PATH without node: taken as given" "" "$(seen E2 node)"
t "--env PATH without node: asks no login shell" test ! -e "$T/none.ran"

# ---- (4) reopen and desk start behave like launch
P=$UN:$BASE; out=$(start R1); P=$BASE
eq "R1 launched with node on PATH" "$UN/node" "$(seen R1 node)"
fleet stop R1 >/dev/null
jq '.R1.session_id="ses_A"' "$T/state/roster.json" > "$T/r" && mv "$T/r" "$T/state/roster.json"
rm -f "$T/state/R1.seen"
fleet reopen R1 --no-proof >/dev/null
eq "reopen from a bare PATH finds the login shell's node" "$UN/node" "$(seen R1 node)"
printf '[cli]\ndesks = "opencode"\n' > "$H/.config/fleet/roles.toml"
fleet stop R1 >/dev/null; rm -f "$T/state/R1.seen"
mv "$H/.local/share/fnm" "$T/fnm.off"; SH=$T/sh-none
out=$(fleet reopen R1 --no-proof)
t "reopen with no node anywhere: the warning is shown" has "$out" "$WARN for R1"
t "reopen with no node anywhere: the warning is in fleet.log" grep -q " R1 $WARN for R1" "$T/state/log/fleet.log"
eq "reopen with no node anywhere: the lane still starts" "$KIT/lib/pr-shim" "$(seen R1 first)"
out=$(fleet desks up --only DECIDE --no-proof)
t "desk start with no node anywhere: the warning is shown" has "$out" "$WARN for DECIDE"
eq "desk start with no node anywhere: the desk still starts" "$KIT/lib/pr-shim" "$(seen DECIDE first)"
rm -f "$T/bogus.ran"; SH=$T/sh-bogus; out=$(fleet desks up --only INBOX,OUTBOX --no-proof)
t "two desks in one run: both warn" bash -c 'case $1 in *"$2 for INBOX"*) case $1 in *"$2 for OUTBOX"*) exit 0 ;; esac ;; esac; exit 1' _ "$out" "$WARN"
eq "two desks in one run: the login shell is asked once" 1 "$(grep -c ran "$T/bogus.ran")"
mv "$T/fnm.off" "$H/.local/share/fnm"; SH=/bin/bash
fleet desks up --only ROUTE --no-proof >/dev/null
eq "desk start from a bare PATH finds the login shell's node" "$UN/node" "$(seen ROUTE node)"
eq "desk start: the kit's guards stay first" "$KIT/lib/pr-shim" "$(seen ROUTE first)"

# ---- (5) every CLI
for c in claude codex kiro agy; do
  fleet launch --no-proof --cli "$c" --dir "$T/work" "C$c" prompt "$T/p.txt" >/dev/null
  eq "$c: the lane finds the login shell's node" "$UN/node" "$(seen "C$c" node)"
  eq "$c: the kit's guards stay first" "$KIT/lib/pr-shim" "$(seen "C$c" first)"
done

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAILED"; exit 1; }
