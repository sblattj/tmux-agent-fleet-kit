#!/usr/bin/env bash
# issue #700: a codex lane's compaction limit, highest first: roles.toml [compact.codex] threshold > the user's own codex
# config (the selected <profile>.config.toml, config.toml, the system config) > roles.toml [compact] threshold > 175000,
# capped at 200000 (Q996): the kit always passes the result with -c (tmux) or in CODEX_CONFIG (ACP), scope "total",
# so a user's limit under the cap comes back as the same number and one above it becomes 200000 with a warning.
# Also the cap on every CLI's roles value and on --env compaction values (lib/fleet_compact_cap.py), and the 175000
# default on every CLI. Each source alone and together, through the helpers and dry-run launches. No tmux: dry runs
# only, and the test checks its own tmux socket never appeared. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HELPER=$HERE/../lib/fleet_compact_codex.py
ROLES=$HERE/../lib/fleet_roles.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcxprec.XXXXXX")
export TMUX_TMPDIR=$T/tmux; mkdir -p "$TMUX_TMPDIR"
export FLEET_TMUX_SOCKET=fleetcxprec-$$
export FLEET_TMUX_SESSION=cxprecsess
export HOME=$T/home
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex
export CODEX_HOME=$T/codex
export FLEET_CODEX_SYSTEM_CONFIG=$T/etc-codex-config.toml
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config XDG_CONFIG_HOME=$T/xdg
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_ROLES_FILE=$T/roles.toml
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$CODEX_HOME" "$T/work"
cleanup() { local rc=$?; rm -rf "${T:?}"; exit "$rc"; }
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
eq() { [ "$1" = "$2" ]; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
reset() { rm -f "$FLEET_ROLES_FILE" "$CODEX_HOME"/*.toml "$FLEET_CODEX_SYSTEM_CONFIG"; }
roles() { printf '%b' "$1" > "$FLEET_ROLES_FILE"; }
user() { printf 'model = "m"\nmodel_auto_compact_token_limit = %s\n\n[tui]\nx = 1\n' "$2" > "$1"; }
src() { python3 "$HELPER" threshold --codex-home "$CODEX_HOME" --profile fleet-worker --source 2>/dev/null; }
helper_args() { # [extra args]: the args output with NULs as spaces in $A, stderr in $E
  A=$(python3 "$HELPER" args --codex-home "$CODEX_HOME" "$@" 2>"$T/e" | tr '\0' ' '); E=$(cat "$T/e")
}
merge() { # JSON [extra args]: merge-json stdout in $J, stderr in $E
  local in=$1; shift
  J=$(printf '%s' "$in" | python3 "$HELPER" merge-json --codex-home "$CODEX_HOME" "$@" 2>"$T/e"); E=$(cat "$T/e")
}
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
dry() { # NAME [flags]: a dry-run prompt launch; stdout in $OUT, stderr in $ERR, exit in $RC
  local name=$1; shift
  RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T/work" "$@" "$name" prompt "$T/prompt.txt" 2>"$T/err") || RC=$?
  ERR=$(cat "$T/err")
}
acp_cfg() { printf '%s\n' "$OUT" | awk '/^## acp config/{f=1; next} f && /^\{/{print; exit}' | jq -r '.env.CODEX_CONFIG'; }
K=model_auto_compact_token_limit

# ---- (1) each source alone
reset
t "no source: the codex kit default 175000" eq "$(src)" "$(printf '175000\tkit')"
helper_args
t "no source: -c limit 175000 and the total scope" eq "$A" "-c $K=175000 -c ${K}_scope=\"total\" "
t "no source: the kit's own limit logs nothing" eq "$E" ""
t "fleet roles: codex kit default 175000" eq "$(python3 "$ROLES" get compact threshold --cli codex --source)" "$(printf '175000\tkit')"
for c in kiro agy opencode; do
  t "fleet roles: $c kit default 175000" eq "$(python3 "$ROLES" get compact threshold --cli $c --source)" "$(printf '175000\tkit')"
done
t "fleet roles: claude kit default 200000 (#1099)" eq "$(python3 "$ROLES" get compact threshold --cli claude --source)" "$(printf '200000\tkit')"
t "every helper default and the roles default agree on 175000" python3 -c '
import sys; sys.path.insert(0, sys.argv[1])
import fleet_compact_codex as c, fleet_roles as r, fleet_agy_compact as a, fleet_kiro_compact as k, fleet_opencode_compact as o
sys.exit(0 if c.DEFAULT == r.KIT_COMPACT_THRESHOLD == a.DEFAULT == k.DEFAULT_THRESHOLD == o.KIT_DEFAULT == 175000
         and c.CAP == r.COMPACT_CAP == 200000 else 1)' "$HERE/../lib"

reset; user "$CODEX_HOME/config.toml" 150_000
t "config.toml alone: the user's 150000" eq "$(src)" "$(printf '150000\tcodex:%s' "$CODEX_HOME/config.toml")"
helper_args
t "config.toml alone: the kit passes the user's own number back" eq "$A" "-c $K=150000 -c ${K}_scope=\"total\" "
t "config.toml alone: the launch log names the user's file" has "$E" "from your codex config $CODEX_HOME/config.toml"

reset; user "$CODEX_HOME/fleet-worker.config.toml" 140000
t "profile file alone: the user's 140000" eq "$(src)" "$(printf '140000\tcodex:%s' "$CODEX_HOME/fleet-worker.config.toml")"
helper_args --profile fleet-worker
t "profile file alone: the user's 140000 passed back" eq "$A" "-c $K=140000 -c ${K}_scope=\"total\" "
helper_args
t "profile file of an unselected profile is not read" eq "$A" "-c $K=175000 -c ${K}_scope=\"total\" "

reset; user "$FLEET_CODEX_SYSTEM_CONFIG" 130000
t "system config alone: the user's 130000" eq "$(src)" "$(printf '130000\tcodex:%s' "$FLEET_CODEX_SYSTEM_CONFIG")"

reset; roles '[compact]\nthreshold = 120000\n'
t "[compact] alone: 120000 from roles" eq "$(src)" "$(printf '120000\troles:[compact]')"
helper_args
t "[compact] alone: -c 120000" eq "$A" "-c $K=120000 -c ${K}_scope=\"total\" "

reset; roles '[compact.codex]\nthreshold = 110000\n'
t "[compact.codex] alone: 110000 from roles" eq "$(src)" "$(printf '110000\troles:[compact.codex]')"

# ---- (2) sources together
reset; user "$CODEX_HOME/config.toml" 150000; roles '[compact]\nthreshold = 120000\n'
t "user config beats [compact]" eq "$(src)" "$(printf '150000\tcodex:%s' "$CODEX_HOME/config.toml")"
reset; user "$CODEX_HOME/config.toml" 150000; roles '[compact.codex]\nthreshold = 110000\n'
t "[compact.codex] beats the user config" eq "$(src)" "$(printf '110000\troles:[compact.codex]')"
helper_args
t "[compact.codex] over the user config: passed with -c" eq "$A" "-c $K=110000 -c ${K}_scope=\"total\" "
reset; user "$CODEX_HOME/config.toml" 150000; user "$CODEX_HOME/fleet-worker.config.toml" 140000
user "$FLEET_CODEX_SYSTEM_CONFIG" 130000
t "profile file beats config.toml beats the system config" eq "$(src)" "$(printf '140000\tcodex:%s' "$CODEX_HOME/fleet-worker.config.toml")"
rm "$CODEX_HOME/fleet-worker.config.toml"
t "config.toml beats the system config" eq "$(src)" "$(printf '150000\tcodex:%s' "$CODEX_HOME/config.toml")"
reset; user "$CODEX_HOME/config.toml" 150000; user "$CODEX_HOME/fleet-worker.config.toml" 140000
roles '[compact]\nthreshold = 120000\n\n[compact.codex]\nthreshold = 110000\n'
t "all sources: [compact.codex] wins" eq "$(src)" "$(printf '110000\troles:[compact.codex]')"
reset; printf 'model_auto_compact_token_limit = \n[broken\n' > "$CODEX_HOME/config.toml"
t "an unparsable user config sets nothing: the kit default" eq "$(src)" "$(printf '175000\tkit')"
reset; printf '[profiles.x]\nmodel_auto_compact_token_limit = 99000\n' > "$CODEX_HOME/config.toml"
t "a key inside a table is not the top-level limit" eq "$(src)" "$(printf '175000\tkit')"

# ---- (3) the 200000 cap
reset; user "$CODEX_HOME/config.toml" 300000; helper_args
t "user limit 300000: lowered to 200000" eq "$A" "-c $K=200000 -c ${K}_scope=\"total\" "
t "user limit 300000: warns" has "$E" "WARNING: codex limit 300000 in your codex config"
t "user limit 300000: threshold prints 200000" eq "$(src)" "$(printf '200000\tcodex:%s' "$CODEX_HOME/config.toml")"
reset; user "$CODEX_HOME/config.toml" 200000; helper_args
t "user limit 200000: kept, no warning" eq "$A$E" "-c $K=200000 -c ${K}_scope=\"total\" fleet compact: codex limit 200000 from your codex config $CODEX_HOME/config.toml"
reset; roles '[compact.codex]\nthreshold = 250000\n'; helper_args
t "[compact.codex] 250000: lowered to 200000" eq "$A" "-c $K=200000 -c ${K}_scope=\"total\" "
t "[compact.codex] 250000: the roles reader warns" has "$E" "is above the 200000 cap"
reset; user "$CODEX_HOME/config.toml" 175000; helper_args
t "user limit 175000: no warning" hasnt "$E" "WARNING"
reset; printf 'model_auto_compact_token_limit = 150000\nmodel_auto_compact_token_limit_scope = "body_after_prefix"\n' > "$CODEX_HOME/config.toml"; helper_args
t "a user scope body_after_prefix: the kit pins total" eq "$A" "-c $K=150000 -c ${K}_scope=\"total\" "

# ---- (4) ACP CODEX_CONFIG merge
reset; merge '{"a":1}'
t "merge, no source: limit 175000 and scope total" bash -c 'printf "%s" "$1" | jq -e ".a == 1 and .'$K' == 175000 and .'$K'_scope == \"total\""' _ "$J"
reset; user "$CODEX_HOME/config.toml" 150000; merge '{"a":1}'
t "merge, user config: the user's own number, scope total" bash -c 'printf "%s" "$1" | jq -e ".'$K' == 150000 and .'$K'_scope == \"total\""' _ "$J"
reset; user "$CODEX_HOME/config.toml" 400000; merge '{"a":1}'
t "merge, user config 400000: 200000" bash -c 'printf "%s" "$1" | jq -e ".'$K' == 200000 and .'$K'_scope == \"total\""' _ "$J"
reset; merge '{"'$K'":90000}'
t "merge, limit already in the profile JSON: kept" bash -c 'printf "%s" "$1" | jq -e ".'$K' == 90000 and .'$K'_scope == \"total\""' _ "$J"
reset; merge '{"'$K'":900000}'
t "merge, profile JSON limit 900000: 200000" bash -c 'printf "%s" "$1" | jq -e ".'$K' == 200000"' _ "$J"
reset; roles '[compact.codex]\nthreshold = 110000\n'; merge '{"'$K'":90000}'
t "merge, [compact.codex] beats the profile JSON" bash -c 'printf "%s" "$1" | jq -e ".'$K' == 110000 and .'$K'_scope == \"total\""' _ "$J"

# ---- (5) dry-run launches: tmux and ACP
reset
dry PX1 --cli codex
t "dry run ok" eq "$RC" 0
t "launch, no source: -c limit 175000" has "$OUT" "-c $K=175000"
user "$CODEX_HOME/config.toml" 150000
dry PX2 --cli codex
t "launch, user config: the user's 150000 on the line" has "$OUT" "-c $K=150000"
t "launch, user config: the launch log says so" has "$ERR" "from your codex config"
user "$CODEX_HOME/config.toml" 260000
dry PX3 --cli codex
t "launch, user config 260000: the launch log warns" has "$ERR" "WARNING: codex limit 260000"
t "launch, user config 260000: -c 200000" has "$OUT" "-c $K=200000"
roles '[compact.codex]\nthreshold = 110000\n'
dry PX4 --cli codex
t "launch, [compact.codex] over the user config: -c 110000" has "$OUT" "-c $K=110000"
reset; user "$CODEX_HOME/config.toml" 150000
dry PX5 --cli codex --transport acp
cfg=$(acp_cfg)
t "acp launch, user config: CODEX_CONFIG has the user's 150000 and scope total" \
  bash -c 'printf "%s" "$1" | jq -e ".'$K' == 150000 and .'$K'_scope == \"total\""' _ "$cfg"
reset
dry PX6 --cli codex --transport acp
cfg=$(acp_cfg)
t "acp launch, no source: CODEX_CONFIG has 175000 and scope total" \
  bash -c 'printf "%s" "$1" | jq -e ".'$K' == 175000 and .'$K'_scope == \"total\""' _ "$cfg"
dry PX7 --cli claude
t "a claude lane gets no codex key" hasnt "$OUT" "$K"

# ---- (6) the cap on every CLI's roles value, and on --env compaction values
reset; roles '[compact]\nthreshold = 300000\n'
for c in claude codex kiro agy opencode; do
  t "[compact] 300000: $c compacts at 200000" eq "$(python3 "$ROLES" get compact threshold --cli $c 2>/dev/null)" 200000
done
t "[compact] 300000: the reader warns" has "$(python3 "$ROLES" get compact threshold --cli kiro 2>&1 >/dev/null)" "above the 200000 cap"
t "[compact] 300000: claude window 233000" eq "$(python3 "$ROLES" claude-window 2>/dev/null)" 233000
reset
t "no roles file: claude window 233000" eq "$(python3 "$ROLES" claude-window)" 233000
CAPH=$HERE/../lib/fleet_compact_cap.py
cap() { python3 "$CAPH" env "$@" 2>/dev/null; }
t "env cap: claude window 150000 kept" eq "$(cap CLAUDE_CODE_AUTO_COMPACT_WINDOW 150000)" 150000
t "env cap: claude window 233000 kept" eq "$(cap CLAUDE_CODE_AUTO_COMPACT_WINDOW 233000)" 233000
t "env cap: claude window 400000 -> 233000" eq "$(cap CLAUDE_CODE_AUTO_COMPACT_WINDOW 400000)" 233000
t "env cap: claude window warns" has "$(python3 "$CAPH" env CLAUDE_CODE_AUTO_COMPACT_WINDOW 400000 2>&1 >/dev/null)" "WARNING"
t "env cap: agy 150000 kept" eq "$(cap AGY_CLI_AUTO_COMPACT_OVERRIDE 150000)" 150000
t "env cap: agy 150K kept" eq "$(cap AGY_CLI_AUTO_COMPACT_OVERRIDE 150K)" 150K
t "env cap: agy 300000 -> 200000" eq "$(cap AGY_CLI_AUTO_COMPACT_OVERRIDE 300000)" 200000
t "env cap: agy 0.5M -> 200000" eq "$(cap AGY_CLI_AUTO_COMPACT_OVERRIDE 0.5M)" 200000
t "env cap: agy 80% -> the kit agy threshold 175000" eq "$(cap AGY_CLI_AUTO_COMPACT_OVERRIDE 80%)" 175000
t "env cap: another key untouched" eq "$(cap SOME_OTHER_VAR 900000)" 900000
dry PX8 --cli claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=400000
t "launch, claude --env window 400000: exports 233000" has "$OUT" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000"
t "launch, claude --env window 400000: not 400000" hasnt "$OUT" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=400000"
dry PX9 --cli claude
t "launch, claude no roles: exports 233000" has "$OUT" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000"
t "no tmux server was started" bash -c '! ls "$1" 2>/dev/null | grep -q .' _ "$TMUX_TMPDIR/tmux-$(id -u)"

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
