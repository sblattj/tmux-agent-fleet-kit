#!/usr/bin/env bash
# Issue #669: a codex CLI too old for the model a lane gets is caught before the lane's first turn.
# Verifies, with stub codex binaries (an old one whose `debug models` catalog lacks the model, a new one that lists it,
# one whose `debug models` fails):
#   1. fleet launch --cli codex warns, naming the binary, its version and the model, and still launches the lane;
#      the probe ran with the lane's own CODEX_HOME. Control: the new binary gives no warning.
#   2. it fails open: a `debug models` that exits non-zero gives no warning and the lane launches; a dry run asks nothing.
#   3. fleet desks up warns once, before any desk starts, for the model roles.toml gives a codex desk.
#   4. fleet doctor install: one codex item per model a codex lane would get, stale for the old binary, ok for the new.
#   5. FLEET_CODEX_MODEL_CHECK=0 turns the check off.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
. "$HERE/scrub_secret_env.sh"
unset TMUX TMUX_PANE CODEX_HOME
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$HERE/no_host_roles.sh"

T=$(mktemp -d "${TMPDIR:-/tmp}/codex-model-pf.XXXXXX")
. "$HERE/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=codex-model-pf-$$ FLEET_TMUX_SESSION=cxmpf
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" "codex-model-pf-desks-$$" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_ROLES_FILE=$T/roles.toml
export FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=5
FLEET=$ROOT/bin/fleet
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work"
: > "$FLEET_ROLES_FILE"

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }

# stub NAME VERSION DEBUG: DEBUG is a JSON catalog to print, or "fail" to exit 1. Records the CODEX_HOME each
# `debug models` call saw, then (any other argv) the launch argv, and stays alive like a pane CLI.
stub() {
  local f=$T/bin/$1
  mkdir -p "$T/bin"
  cat > "$f" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = --version ]; then echo "codex-cli $2"; exit 0; fi
if [ "\${1:-}" = debug ]; then
  printf '%s\n' "\${CODEX_HOME:-unset}" >> "$T/$1.debug"
  [ '$3' != fail ] || { echo 'error: no catalog' >&2; exit 1; }
  printf '%s\n' '$3'; exit 0
fi
printf '%s\n' "\$@" > "$T/$1.argv"
sleep 300
EOF
  chmod +x "$f"
}
OLD_CAT='{"models":[{"slug":"gpt-6.1-sol"},{"slug":"gpt-6-sol"}]}'
NEW_CAT='{"models":[{"slug":"gpt-6.2-sol"},{"slug":"gpt-6.1-sol"}]}'
stub codex-old 0.168.0 "$OLD_CAT"
stub codex-new 0.174.0 "$NEW_CAT"
stub codex-nodebug 0.174.0 fail

wait_file() { local i; for i in $(seq 1 100); do [ -s "$1" ] && return 0; sleep 0.1; done; return 1; }
launch() { # BIN NAME [launch args...]
  local b=$1 n=$2; shift 2
  FLEET_CODEX_BIN=$T/bin/$b "$FLEET" launch --no-proof --no-desks --cli codex --dir "$T/work" "$@" "$n" prompt hi 2>&1
}

# ---- 1. launch: old binary warns, names binary, version, model; the lane still launches
out=$(launch codex-old CXMPOLD) || true
verdict 'launch on an old codex warns that its catalog lacks the model' \
  has "$out" "does not list model gpt-6.2-sol in its catalog"
verdict 'the warning names the binary and its version' has "$out" "codex-cli 0.168.0 ($T/bin/codex-old)"
verdict 'the warning says what to do (codex update)' has "$out" "codex update"
verdict 'the lane still launches (a warning, not a refusal)' wait_file "$T/codex-old.argv"
verdict 'the lane runs on the model the warning names' grep -qx 'gpt-6.2-sol' "$T/codex-old.argv"
lane_home=$(jq -r '.env.CODEX_HOME // empty' "$FLEET_STATE/launch/CXMPOLD.launch.json" 2>/dev/null || true)
verdict 'the probe used the lane CODEX_HOME' bash -c 'test -n "$1" && grep -qxF "$1" "$2"' _ "$lane_home" "$T/codex-old.debug"

out=$(launch codex-new CXMPNEW) || true
verdict 'control: a codex that lists the model gives no warning' hasnt "$out" "does not list model"
verdict 'control: the new codex was asked' test -s "$T/codex-new.debug"
verdict 'control: the lane launches' wait_file "$T/codex-new.argv"

# ---- 2. fail open; dry run asks nothing
out=$(launch codex-nodebug CXMPNODBG) || true
verdict 'a failing debug models gives no warning' hasnt "$out" "does not list model"
verdict 'a failing debug models still launches the lane' wait_file "$T/codex-nodebug.argv"
rm -f "$T/codex-old.debug"
out=$(launch codex-old CXMPDRY --dry-run) || true
verdict 'a dry run does not ask the catalog' test ! -e "$T/codex-old.debug"
verdict 'a dry run prints no warning' hasnt "$out" "does not list model"

# ---- 5. off switch
out=$(FLEET_CODEX_MODEL_CHECK=0 launch codex-old CXMPOFF) || true
verdict 'FLEET_CODEX_MODEL_CHECK=0 turns the launch check off' bash -c '! test -e "$1" && ! printf "%s" "$2" | grep -q "does not list model"' _ "$T/codex-old.debug" "$out"

# ---- 3. desks up: one warning before any desk starts
printf '[model.codex]\ndefault = "gpt-6.2-sol"\n' > "$FLEET_ROLES_FILE"
DS=$T/dstate; mkdir -p "$DS"; rm -f "$T/codex-old.debug" "$T/codex-old.argv"
dout=$(env FLEET_STATE=$DS FLEET_TMUX_SOCKET=codex-model-pf-desks-$$ FLEET_TMUX_SESSION=cxmpfd \
  FLEET_CODEX_BIN=$T/bin/codex-old "$FLEET" desks up --cli codex --no-proof --only ROUTE,DECIDE --dir "$T/work" 2>&1) || true
verdict 'desks up warns that the codex catalog lacks the desks model' \
  has "$dout" "WARN codex desks: codex-cli 0.168.0 ($T/bin/codex-old) does not list model gpt-6.2-sol"
verdict 'desks up warns once for the one model (ROUTE and DECIDE share it)' \
  test "$(printf '%s\n' "$dout" | grep -c 'WARN codex desks:')" = 1
first_warn=$(printf '%s\n' "$dout" | grep -n 'WARN codex desks:' | head -n 1 | cut -d: -f1)
first_desk=$(printf '%s\n' "$dout" | grep -n -E '^(OK |ROUTE |DECIDE )' | head -n 1 | cut -d: -f1)
verdict 'the desks up warning comes before any desk starts' \
  bash -c 'test -n "$1" && { test -z "$2" || test "$1" -lt "$2"; }' _ "$first_warn" "$first_desk"
verdict 'the desks still start (a warning, not a refusal)' wait_file "$T/codex-old.argv"

# ---- 4. doctor install
doc() { FLEET_CLIS=codex FLEET_CODEX_BIN=$T/bin/$1 "$FLEET" doctor install --json 2>/dev/null || true; }
dj=$(doc codex-old)
verdict 'doctor: an old codex is a stale codex item naming the model, binary and version' \
  bash -c 'printf "%s" "$1" | jq -e --arg b "$2" '"'"'[.items[] | select(.kind == "codex" and .name == "model gpt-6.2-sol" and .verdict == "stale" and .finding and .path == $b and (.detail | contains("codex-cli 0.168.0")))] | length == 1'"'"' >/dev/null' _ "$dj" "$T/bin/codex-old"
dj=$(doc codex-new)
verdict 'doctor control: a new codex is an ok codex item' \
  bash -c 'printf "%s" "$1" | jq -e '"'"'[.items[] | select(.kind == "codex" and .verdict == "ok" and (.finding | not))] | length == 1'"'"' >/dev/null' _ "$dj"
dj=$(FLEET_CLIS=claude FLEET_CODEX_BIN=$T/bin/codex-old "$FLEET" doctor install --json 2>/dev/null || true)
: > "$FLEET_ROLES_FILE"
dj2=$(FLEET_CLIS=claude FLEET_CODEX_BIN=$T/bin/codex-old "$FLEET" doctor install --json 2>/dev/null || true)
verdict 'doctor: no codex item on a box that does not run codex' \
  bash -c 'printf "%s" "$1" | jq -e "[.items[] | select(.kind == \"codex\")] | length == 0" >/dev/null' _ "$dj2"
verdict 'doctor: a roles.toml model for codex alone is not codex use (FLEET_CLIS=claude)' \
  bash -c 'printf "%s" "$1" | jq -e "[.items[] | select(.kind == \"codex\")] | length == 0" >/dev/null' _ "$dj"
dj=$(env -u FLEET_CLIS FLEET_CODEX_BIN=$T/bin/codex-old "$FLEET" doctor install --json 2>/dev/null || true)
verdict 'doctor: with no FLEET_CLIS, a codex lane on the roster is codex use (stale item for the old codex)' \
  bash -c 'printf "%s" "$1" | jq -e "[.items[] | select(.kind == \"codex\" and .verdict == \"stale\")] | length == 1" >/dev/null' _ "$dj"
dj=$(FLEET_CODEX_MODEL_CHECK=0 doc codex-old)
verdict 'doctor: FLEET_CODEX_MODEL_CHECK=0 drops the codex item' \
  bash -c 'printf "%s" "$1" | jq -e "[.items[] | select(.kind == \"codex\")] | length == 0" >/dev/null' _ "$dj"

if [ "$fails" = 0 ]; then echo "ALL PASS"; else echo "$fails FAILED"; exit 1; fi
