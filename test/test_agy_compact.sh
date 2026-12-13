#!/usr/bin/env bash
# Q844 (agy part): every agy lane and desk the kit launches compacts at the roles.toml [compact] token threshold.
#   1. No roles.toml: tmux and ACP launches set AGY_CLI_AUTO_COMPACT_OVERRIDE=200000 (the kit default)
#   2. [compact] threshold applies; [compact.agy] threshold wins over it; a desk launch gets it too
#   3. A threshold that is not a positive integer is ignored with a warning (next layer applies)
#   4. An explicit --env AGY_CLI_AUTO_COMPACT_OVERRIDE wins: on tmux exported after the kit default, on ACP in the host env
#   5. lib/fleet_agy_compact.py threshold prints the same value the launch uses
# Dry runs only, temp HOME and FLEET_STATE; no tmux server, never touches ~/.gemini or the host's roles.toml.
set -u

HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet

T=$(mktemp -d "${TMPDIR:-/tmp}/agycompact.XXXXXX")
T=$(cd "$T" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE AGY_CLI_AUTO_COMPACT_OVERRIDE

export HOME=$T/home
export FLEET_AGY_HOME=$HOME/.gemini
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$HOME/.config/fleet
export FLEET_TMUX_SOCKET=agycompact-$$
export FLEET_TMUX_SESSION=agycompact
export FLEET_NO_DESKS=1
export FLEET_CDP_URL=http://127.0.0.1:1
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_AGY_BIN=$T/stub-agy
ROLES=$FLEET_CONFIG_DIR/roles.toml

cleanup() { local rc=$?; rm -rf "${T:?}"; exit "$rc"; }
trap cleanup EXIT

mkdir -p "$HOME" "$FLEET_AGY_HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work"
printf '#!/bin/sh\nexit 0\n' > "$FLEET_AGY_BIN"; chmod +x "$FLEET_AGY_BIN"
printf 'Say hi.\n' > "$T/prompt.txt"

PASS=0 FAIL=0
ok() { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
no() { FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$1"; [ -z "${2:-}" ] || printf '%s\n' "$2" | sed 's/^/     /' | head -20; }

tmux_export() { # $1 lane name, rest launch flags: the AGY_CLI_AUTO_COMPACT_OVERRIDE values the wrapper exports, in order
  local n=$1; shift
  "$FLEET" launch --dry-run --cli agy --dir "$T/work" "$@" "$n" prompt "$T/prompt.txt" 2>&1 \
    | grep -o 'AGY_CLI_AUTO_COMPACT_OVERRIDE=[^ ]*' | sed 's/^[^=]*=//; s/^'"'"'//; s/'"'"'$//' | tr '\n' ' ' | sed 's/ $//'
}
acp_env() { # $1 lane name, rest launch flags: the ACP host config's env value
  local n=$1; shift
  "$FLEET" launch --dry-run --transport acp --cli agy --dir "$T/work" "$@" "$n" prompt "$T/prompt.txt" 2>&1 \
    | sed -n '/^## acp config/{n;p;}' | jq -r '.env.AGY_CLI_AUTO_COMPACT_OVERRIDE // "MISSING"' 2>&1
}
expect() { # name got want
  if [ "$2" = "$3" ]; then ok "$1"; else no "$1" "got: $2
want: $3"; fi
}

# 1. kit default
rm -f "$ROLES"
expect "no roles.toml: tmux wrapper exports AGY_CLI_AUTO_COMPACT_OVERRIDE=200000" "$(tmux_export ac-def)" 200000
expect "no roles.toml: ACP host env AGY_CLI_AUTO_COMPACT_OVERRIDE=200000" "$(acp_env ac-def-acp)" 200000
expect "no roles.toml: reader prints 200000" "$(python3 "$ROOT/lib/fleet_agy_compact.py" threshold)" 200000

# 2. [compact], then [compact.agy] over it
printf '[compact]\nthreshold = 150000\n' > "$ROLES"
expect "[compact] threshold = 150000 reaches the tmux wrapper" "$(tmux_export ac-all)" 150000
expect "[compact] threshold = 150000 reaches the ACP env" "$(acp_env ac-all-acp)" 150000
printf '[compact]\nthreshold = 150000\n\n[compact.agy]\nthreshold = 300000\n\n[compact.codex]\nthreshold = 90000\n' > "$ROLES"
expect "[compact.agy] threshold wins over [compact] on tmux" "$(tmux_export ac-cli)" 300000
expect "[compact.agy] threshold wins over [compact] on ACP" "$(acp_env ac-cli-acp)" 300000
expect "reader agrees with the launch" "$(python3 "$ROOT/lib/fleet_agy_compact.py" threshold)" 300000
desk=$("$FLEET" launch --dry-run --cli agy --dir "$T/work" INBOX desk "$T/prompt.txt" 2>&1)
if printf '%s' "$desk" | grep -q 'AGY_CLI_AUTO_COMPACT_OVERRIDE=300000'; then ok "an agy desk launch exports the threshold too"
else no "an agy desk launch exports the threshold too" "$desk"; fi

# 3. a bad value: the roles check drops that key alone (#676), with its warning, so [compact] applies
printf '[compact]\nthreshold = 120000\n\n[compact.agy]\nthreshold = "big"\n' > "$ROLES"
expect "[compact.agy] threshold = \"big\": only that key is dropped, so [compact] applies (#676)" "$(tmux_export ac-bad)" 120000
warn=$(python3 "$ROOT/lib/fleet_agy_compact.py" threshold 2>&1 >/dev/null)
if printf '%s' "$warn" | grep -q 'whole number of tokens'; then ok "a bad threshold warns"; else no "a bad threshold warns" "$warn"; fi
printf '[compact]\nthreshold = 0\n' > "$ROLES"
expect "threshold = 0 falls back to the 200000 default" "$(tmux_export ac-zero)" 200000

# 4. --env wins on tmux: the kit default is exported first, the explicit value after it
rm -f "$ROLES"
expect "--env AGY_CLI_AUTO_COMPACT_OVERRIDE=80% is exported after the kit default" \
  "$(tmux_export ac-env --env AGY_CLI_AUTO_COMPACT_OVERRIDE=80%)" "200000 80%"
expect "--env AGY_CLI_AUTO_COMPACT_OVERRIDE=80% wins in the ACP host env" \
  "$(acp_env ac-env-acp --env AGY_CLI_AUTO_COMPACT_OVERRIDE=80%)" "80%"

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" = 0 ]
