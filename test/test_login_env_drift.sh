#!/usr/bin/env bash
# Issue #845: a lane got the fleet tmux server's env from when the server started, so a variable the human changed in
# their shell files later (CDP_BROWSER_APP moved to another browser) never reached a new lane or a restarted desk.
# Private tmux server, decoy HOME and shell files, stub claude. The variable is set only in the interactive rc file
# (.zshrc), as on the box that hit it. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetlenv.XXXXXX")
export FLEET_TMUX_SOCKET=fleetlenv-$$
export FLEET_TMUX_SESSION=lenvsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_ROLES_FILE=$T/absent-roles.toml
export FLEET_STOP_WAIT=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/home"
printf '%s\n' TAFK_DRIFT_VAR > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

ZSH=$(command -v zsh || true)
if [ -z "$ZSH" ]; then echo "SKIP test_login_env_drift: no zsh on this box"; exit 0; fi
# the decoy shell: its HOME, its account shell, and only these files
export HOME=$T/home SHELL=$ZSH FLEET_ACCOUNT_SHELL=$ZSH
unset ZDOTDIR BASH_ENV CDP_BROWSER_APP  # #1031: the cases below start with no browser named anywhere
export FLEET_LOGIN_ENV=TAFK_DRIFT_VAR
rc() { printf 'export TAFK_DRIFT_VAR=%s\n' "$1" > "$HOME/.zshrc"; }

# lane NAME [env assignments...] [-- launch flags...]: launch with the caller env given (as a desk that holds the old
# value would), wait for the stub's env dump, put its TAFK_DRIFT_VAR line in $GOT and the launcher's stderr in $ERR
lane() {
  local name=$1 i; shift
  local envs=() flags=()
  while [ $# -gt 0 ] && [ "$1" != -- ]; do envs+=("$1"); shift; done
  [ "${1:-}" != -- ] || { shift; flags=("$@"); }
  rm -f "$FLEET_STATE/stub-claude.env"
  env ${envs[@]+"${envs[@]}"} "$FLEET" launch --no-proof --cli claude --dir "$T" ${flags[@]+"${flags[@]}"} \
    "$name" prompt "$T/prompt.txt" >/dev/null 2>"$T/err"
  ERR=$(cat "$T/err")
  for i in $(seq 80); do grep -q "^FLEET_NAME=$name\$" "$FLEET_STATE/stub-claude.env" 2>/dev/null && break; sleep 0.25; done
  GOT=$(grep '^TAFK_DRIFT_VAR=' "$FLEET_STATE/stub-claude.env" 2>/dev/null || echo '(unset)')
}
server_val() { tmux -L "$FLEET_TMUX_SOCKET" show-environment -g TAFK_DRIFT_VAR 2>/dev/null || echo '(unset)'; }

# ---- the helper on its own
t "helper: the default allowlist is CDP_BROWSER_APP only" \
  test "$(env -u FLEET_LOGIN_ENV python3 "$HERE/../lib/fleet_login_env.py" keys | tr '\n' ' ')" = "CDP_BROWSER_APP "
t "helper: off means none" test -z "$(FLEET_LOGIN_ENV=off python3 "$HERE/../lib/fleet_login_env.py" keys)"
t "helper: PATH and FLEET_ names are refused" \
  test "$(FLEET_LOGIN_ENV='PATH,FLEET_X A_B' python3 "$HERE/../lib/fleet_login_env.py" keys 2>/dev/null)" = A_B
rc fromrc
t "helper: an rc-only variable is read (interactive login shell)" \
  test "$(TAFK_DRIFT_VAR=stale python3 "$HERE/../lib/fleet_login_env.py" probe)" = "ok
TAFK_DRIFT_VAR=fromrc"

# ---- the server starts while the profile says old
rc old
lane LENV1 TAFK_DRIFT_VAR=old
t "setup: the first lane (it starts the server) gets old" test "$GOT" = TAFK_DRIFT_VAR=old
t "setup: the server's global env holds old" test "$(server_val)" = TAFK_DRIFT_VAR=old

# ---- the human moves the variable in their profile; the caller (a desk) still holds old
rc new
lane LENV2 TAFK_DRIFT_VAR=old
t "#845: a new lane gets the profile's new value, not the server's old one" test "$GOT" = TAFK_DRIFT_VAR=new
t "#845: the launcher warns about the drift" has "$ERR" "TAFK_DRIFT_VAR is 'old' in the fleet tmux server but 'new' in your shell"
t "#845: the warning names the set-environment fix" has "$ERR" "tmux -L $FLEET_TMUX_SOCKET set-environment -g TAFK_DRIFT_VAR new"
t "#845: the warning lands in the fleet log" grep -q "TAFK_DRIFT_VAR is 'old' in the fleet tmux server" "$FLEET_STATE/log/fleet.log"
t "#845: the kit leaves the server's env alone" test "$(server_val)" = TAFK_DRIFT_VAR=old

lane LENV3 TAFK_DRIFT_VAR=old -- --env TAFK_DRIFT_VAR=cli
t "#845: an --env value still wins over the shell's" test "$GOT" = TAFK_DRIFT_VAR=cli
t "#845: no drift warning for a name --env sets" hasnt "$ERR" "in your shell"

lane LENV4 TAFK_DRIFT_VAR=old FLEET_LOGIN_ENV=off
t "control: FLEET_LOGIN_ENV=off keeps the server's value" test "$GOT" = TAFK_DRIFT_VAR=old
t "control: and says nothing" hasnt "$ERR" "TAFK_DRIFT_VAR"

rc old
lane LENV5 TAFK_DRIFT_VAR=old
t "#845: no warning when the shell and the server agree" hasnt "$ERR" "in your shell"

# ---- a shell that hangs: the lane still starts, on the server's value, with a warning, within the bound
printf 'export TAFK_DRIFT_VAR=late\nsleep 60\n' > "$HOME/.zshrc"
start=$(date +%s)
lane LENV6 TAFK_DRIFT_VAR=old FLEET_LOGIN_ENV_TIMEOUT=1
t "#845: a hung shell leaves the lane on the server's value" test "$GOT" = TAFK_DRIFT_VAR=old
t "#845: a hung shell is reported" has "$ERR" "could not read TAFK_DRIFT_VAR from your shell"
t "#845: a hung shell costs the bound, not its sleep" test "$(( $(date +%s) - start ))" -lt 30

# ---- fleet desks up hands its one answer to each launch
rc new
lane LENV7 TAFK_DRIFT_VAR=old "FLEET_LOGIN_ENV_FOUND=ok
TAFK_DRIFT_VAR=handed"
t "#845: a handed-down answer (desks up asks once) is used as is" test "$GOT" = TAFK_DRIFT_VAR=handed

# ---- #1031: the default list (CDP_BROWSER_APP), as a box runs it. No browser set up: nothing on screen about it
D=(-u FLEET_LOGIN_ENV)
FAILED="FLEET_LOGIN_ENV_FOUND=fail no shell answered within 1 s"  # what desks up hands each desk after a slow shell
NONE="CDP_BROWSER_APP is not set for this lane"
printf 'true\n' > "$HOME/.zshrc"
lane NB1 "${D[@]}"
t "#1031: no browser set up, shell answers: silent" hasnt "$ERR" "CDP_BROWSER_APP"
printf 'sleep 60\n' > "$HOME/.zshrc"
lane NB2 "${D[@]}" FLEET_LOGIN_ENV_TIMEOUT=1
t "#1031: no browser set up, hung shell: silent" hasnt "$ERR" "CDP_BROWSER_APP"
t "#1031: the failed read still lands in the fleet log" grep -q "WARN NB2: could not read CDP_BROWSER_APP" "$FLEET_STATE/log/fleet.log"
lane NB3 "${D[@]}" "$FAILED"
t "#1031: no browser set up, the failed answer desks up hands down: silent" hasnt "$ERR" "CDP_BROWSER_APP"
lane NB4 "${D[@]}" "$FAILED" -- --needs browser
t "#1031: --needs browser with no browser named warns" has "$ERR" "WARN NB4: --needs browser, but $NONE"
printf 'true\n' > "$HOME/.zshrc"
lane NB5 "${D[@]}" -- --needs browser
t "#1031: --needs browser warns when the shell answers without it too" has "$ERR" "WARN NB5: --needs browser, but $NONE"
lane NB6 "${D[@]}" -- --needs browser --env CDP_BROWSER_APP=edge
t "control: --env names the browser: no warning" hasnt "$ERR" "$NONE"
printf 'export CDP_BROWSER_APP=edge\n' > "$HOME/.zshrc"
lane NB7 "${D[@]}" -- --needs browser
t "control: the shell names the browser: no warning" hasnt "$ERR" "$NONE"
tmux -L "$FLEET_TMUX_SOCKET" set-environment -g CDP_BROWSER_APP vivaldi
lane NB8 "${D[@]}"
t "#1031: a real shell and server mismatch still warns" has "$ERR" "CDP_BROWSER_APP is 'vivaldi' in the fleet tmux server but 'edge' in your shell"
lane NB9 "${D[@]}" "$FAILED" -- --needs browser
t "#1031: a browser in use and a failed read still warns" has "$ERR" "could not read CDP_BROWSER_APP from your shell"
t "control: the server names the browser: no missing-name warning" hasnt "$ERR" "$NONE"
tmux -L "$FLEET_TMUX_SOCKET" set-environment -gu CDP_BROWSER_APP

[ "$FAILS" = 0 ] && echo "ALL PASS test_login_env_drift" || { echo "$FAILS FAIL(S) test_login_env_drift"; exit 1; }
