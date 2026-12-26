#!/usr/bin/env bash
# issue #704: no lane on any CLI runs past the 200000-token compaction cap (#700). Each way around it is clamped or the
# launch is refused, through dry-run launches with stub CLIs and decoy HOME and config dirs:
#   opencode: no compact plugin installed -> refused, naming install/opencode.sh (it used to warn and run uncapped);
#             --env OPENCODE_CONFIG_CONTENT -> the compact plugin entry is merged back (a lower limit in it is kept);
#             not a JSON object -> refused; --env OPENCODE_PURE=1 (skips every plugin) -> refused; an inherited
#             OPENCODE_PURE is unset in the lane script.
#   claude:   --env DISABLE_AUTO_COMPACT / DISABLE_COMPACT true -> refused (a false value goes through); inherited ones
#             are unset; --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=500k (a k/M shorthand) -> 233000; every lane gets its
#             own --settings file (tmux and ACP) whose env sets the window and both switches off and whose
#             autoCompactEnabled is true, since a settings file's env beats the shell and --settings ranks above
#             the user, project and local files; managed settings that lift the cap -> refused.
#   codex:    --env CODEX_CONFIG over ACP is merged into the kit's CODEX_CONFIG with the limit capped at 200000 (it
#             used to be dropped silently); not a JSON object -> refused.
# No tmux: dry runs only, and the test checks its own tmux socket never appeared. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
unset OTEL_RESOURCE_ATTRIBUTES TMUX OPENCODE_CONFIG_CONTENT OPENCODE_PURE DISABLE_AUTO_COMPACT DISABLE_COMPACT \
  CLAUDE_CODE_AUTO_COMPACT_WINDOW CODEX_CONFIG
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcapbyp.XXXXXX")
export TMUX_TMPDIR=$T/tmux; mkdir -p "$TMUX_TMPDIR"
export FLEET_TMUX_SOCKET=fleetcapbyp-$$
export FLEET_TMUX_SESSION=capbypsess
export HOME=$T/home
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export CODEX_HOME=$T/codex
export FLEET_CODEX_SYSTEM_CONFIG=$T/etc-codex-config.toml
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config XDG_CONFIG_HOME=$T/xdg XDG_DATA_HOME=$T/xdg-data
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_ROLES_FILE=$T/roles.toml
export FLEET_CLAUDE_MANAGED_DIRS=$T/managed
PLUG=$T/opencode-compact-at-token-limit
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$CODEX_HOME" "$T/work" "$T/managed" "$XDG_CONFIG_HOME/opencode" "$PLUG"
printf '{"name":"opencode-compact-at-token-limit"}\n' > "$PLUG/package.json"
export FLEET_OC_COMPACT_PLUGIN_DIR=$PLUG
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
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
dry() { # NAME [flags]: a dry-run prompt launch; stdout in $OUT, stderr in $ERR, exit in $RC
  local name=$1; shift
  RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T/work" "$@" "$name" prompt "$T/prompt.txt" 2>"$T/err") || RC=$?
  ERR=$(cat "$T/err")
}
refused() { [ "$RC" != 0 ] && hasnt "$OUT" "## script"; }
occ() { # the OPENCODE_CONFIG_CONTENT the lane runs with
  local line; line=$(printf '%s\n' "$OUT" | grep '^export OPENCODE_CONFIG_CONTENT=' | tail -1)  # the last export wins: --env comes after the kit's
  [ -n "$line" ] || return 0
  bash -c "$line; printf '%s' \"\$OPENCODE_CONFIG_CONTENT\""
}
kit_entry() { # OCC LIMIT: exactly one compact entry, the kit's file URL, with LIMIT
  jq -e --arg r "file://$PLUG" --argjson l "$2" \
    '[.plugin[]? | select((if type=="array" then .[0] else . end) | test("opencode-compact-at-token-limit"))]
     | length == 1 and .[0] == [$r, {limit: $l}]' <<< "$1"
}
lane_settings() { printf '%s\n' "$OUT" | awk '/^## settings /{f=1; next} f && /^\{/{p=1} p{print} p && /^\}/{exit}'; }
acp_cfg() { # the ACP host config JSON the dry run prints (one line or pretty-printed)
  printf '%s\n' "$OUT" | sed -n '/^## acp config/,$p' | sed '1d' \
    | python3 -c 'import json,sys; s=sys.stdin.read().lstrip(); print(json.dumps(json.JSONDecoder().raw_decode(s)[0]))'
}

# ---- (1) opencode: no compact plugin installed
dry OC1 --cli opencode
t "opencode with the plugin: the launch goes ahead (control)" eq "$RC" 0
t "  and carries the compact plugin at the kit default 175000" kit_entry "$(occ)" 175000
FLEET_OC_COMPACT_PLUGIN_DIR=$T/no-such-plugin dry OC2 --cli opencode
t "opencode, no compact plugin: the launch is refused" refused
t "  the refusal names install/opencode.sh and the 200000 cap" bash -c 'printf "%s" "$1" | grep -q "^fleet compact: refused:\|^refused: the OpenCode compact plugin is not installed" && printf "%s" "$1" | grep -qF install/opencode.sh && printf "%s" "$1" | grep -qF 200000' _ "$ERR$OUT"
FLEET_OC_COMPACT_PLUGIN_DIR=$T/no-such-plugin dry OC3 --cli opencode --transport acp
t "opencode over ACP, no compact plugin: refused too" refused

# ---- (2) opencode: --env OPENCODE_CONFIG_CONTENT
dry OC4 --cli opencode --env 'OPENCODE_CONFIG_CONTENT={"model":"x/y"}'
t "--env OPENCODE_CONFIG_CONTENT: the launch goes ahead" eq "$RC" 0
t "  the user's key is kept" bash -c 'jq -e ".model == \"x/y\"" <<< "$1"' _ "$(occ)"
t "  the compact plugin entry is merged back at 175000" kit_entry "$(occ)" 175000
t "  a warning names the variable" has "$ERR$OUT" "OPENCODE_CONFIG_CONTENT"
dry OC5 --cli opencode --env "OPENCODE_CONFIG_CONTENT={\"plugin\":[[\"file://$PLUG\",{\"limit\":120000}]]}"
t "--env OPENCODE_CONFIG_CONTENT with a lower limit 120000: kept" kit_entry "$(occ)" 120000
dry OC6 --cli opencode --env "OPENCODE_CONFIG_CONTENT={\"plugin\":[[\"file://$PLUG\",{\"limit\":900000}]]}"
t "--env OPENCODE_CONFIG_CONTENT with a limit 900000: back to 175000" kit_entry "$(occ)" 175000
dry OC7 --cli opencode --env 'OPENCODE_CONFIG_CONTENT={"plugin":[]}'
t "--env OPENCODE_CONFIG_CONTENT with an empty plugin list: the entry comes back" kit_entry "$(occ)" 175000
dry OC8 --cli opencode --env 'OPENCODE_CONFIG_CONTENT=not json'
t "--env OPENCODE_CONFIG_CONTENT that is not JSON: refused" refused
t "  the refusal names the variable" has "$ERR" "OPENCODE_CONFIG_CONTENT"

# ---- (3) opencode: OPENCODE_PURE
dry OC9 --cli opencode --env OPENCODE_PURE=1
t "--env OPENCODE_PURE=1: refused" refused
t "  the refusal names OPENCODE_PURE" has "$ERR" "OPENCODE_PURE"
dry OC10 --cli opencode --env OPENCODE_PURE=0
t "--env OPENCODE_PURE=0: the launch goes ahead (control)" eq "$RC" 0
OPENCODE_PURE=1 dry OC11 --cli opencode
t "an inherited OPENCODE_PURE=1: the launch goes ahead" eq "$RC" 0
t "  the lane script unsets OPENCODE_PURE" bash -c 'printf "%s\n" "$1" | grep "^unset " | grep -qw OPENCODE_PURE' _ "$OUT"

# ---- (4) claude: the compaction switches
for k in DISABLE_AUTO_COMPACT DISABLE_COMPACT; do
  for v in 1 true YES on; do
    dry CL1 --cli claude --env "$k=$v"
    t "claude --env $k=$v: refused" refused
  done
  t "  the refusal names $k" has "$ERR" "$k"
  dry CL2 --cli claude --env "$k=0"
  t "claude --env $k=0: the launch goes ahead (control)" eq "$RC" 0
  dry CL3 --cli codex --env "$k=1"
  t "codex --env $k=1: not a claude lane, goes ahead" eq "$RC" 0
  env "$k=1" "$FLEET" launch --dry-run --dir "$T/work" --cli claude CL4 prompt "$T/prompt.txt" > "$T/out" 2>&1; RC=$?; OUT=$(cat "$T/out")
  t "an inherited $k=1: the launch goes ahead" eq "$RC" 0
  t "  the lane script unsets $k" bash -c 'printf "%s\n" "$1" | grep "^unset " | grep -qw "$2"' _ "$OUT" "$k"
done
dry CL5 --cli claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=500k
t "claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=500k: exports 233000" has "$OUT" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000"
t "  not 500k" hasnt "$OUT" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=500k"
dry CL6 --cli claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=150k
t "claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=150k: kept (control)" has "$OUT" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=150k"

# ---- (5) claude: the lane's own settings file beats a settings.json env block
dry CL7 --cli claude
S=$(lane_settings)
t "claude tmux: --settings is the lane's own file" has "$OUT" "--settings $FLEET_STATE/launch/CL7.settings.json"
t "  its env sets the window 233000 and both switches off" bash -c 'jq -e ".env | {CLAUDE_CODE_AUTO_COMPACT_WINDOW, DISABLE_AUTO_COMPACT, DISABLE_COMPACT} == {CLAUDE_CODE_AUTO_COMPACT_WINDOW: \"233000\", DISABLE_AUTO_COMPACT: \"0\", DISABLE_COMPACT: \"0\"}" <<< "$1"' _ "$S"
t "  autoCompactEnabled is true" bash -c 'jq -e ".autoCompactEnabled == true" <<< "$1"' _ "$S"
t "  the rest is the role file" bash -c 'jq -e --slurpfile r "$2" "del(.env, .autoCompactEnabled) == \$r[0]" <<< "$1"' _ "$S" "$ROOT/roles/worker.claude.json"
t "  a dry run writes no settings file" test ! -e "$FLEET_STATE/launch/CL7.settings.json"
dry CL8 --cli claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=400000
t "claude --env window 400000: the lane settings carry 233000 too" bash -c 'jq -e ".env.CLAUDE_CODE_AUTO_COMPACT_WINDOW == \"233000\"" <<< "$1"' _ "$(lane_settings)"
dry CL9 --cli claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000
t "claude --env window 150000: the lane settings carry 150000" bash -c 'jq -e ".env.CLAUDE_CODE_AUTO_COMPACT_WINDOW == \"150000\"" <<< "$1"' _ "$(lane_settings)"
printf '[compact.claude]\nthreshold = 120000\n' > "$FLEET_ROLES_FILE"
dry CL10 --cli claude
t "roles.toml [compact.claude] 120000: the lane settings carry 153000" bash -c 'jq -e ".env.CLAUDE_CODE_AUTO_COMPACT_WINDOW == \"153000\"" <<< "$1"' _ "$(lane_settings)"
rm -f "$FLEET_ROLES_FILE"
dry CL11 --cli claude --transport acp
t "claude ACP: extraArgs.settings is the lane's own file" bash -c 'jq -e --arg s "$2" ".meta.claudeCode.options.extraArgs.settings == \$s" <<< "$1"' _ "$(acp_cfg)" "$FLEET_STATE/launch/CL11.settings.json"
t "  the same compaction keys" bash -c 'jq -e ".env.DISABLE_COMPACT == \"0\" and .autoCompactEnabled == true" <<< "$1"' _ "$(lane_settings)"

# ---- (6) claude: managed settings rank above --settings
printf '{"env":{"DISABLE_AUTO_COMPACT":"1"}}\n' > "$T/managed/managed-settings.json"
dry CL12 --cli claude
t "managed settings env DISABLE_AUTO_COMPACT=1: refused" refused
t "  the refusal names the file" has "$ERR" "$T/managed/managed-settings.json"
printf '{"autoCompactEnabled":false}\n' > "$T/managed/managed-settings.json"
dry CL13 --cli claude; t "managed settings autoCompactEnabled false: refused" refused
printf '{"env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"1000000"}}\n' > "$T/managed/managed-settings.json"
dry CL14 --cli claude; t "managed settings env window 1000000: refused" refused
rm -f "$T/managed/managed-settings.json"; mkdir -p "$T/managed/managed-settings.d"
printf '{"env":{"DISABLE_COMPACT":"true"}}\n' > "$T/managed/managed-settings.d/50-x.json"
dry CL15 --cli claude; t "a managed-settings.d drop-in with DISABLE_COMPACT=true: refused" refused
printf '{"env":{"DISABLE_COMPACT":"0","SOME":"1"},"autoCompactWindow":150000}\n' > "$T/managed/managed-settings.d/50-x.json"
dry CL16 --cli claude; t "managed settings that keep the cap: the launch goes ahead (control)" eq "$RC" 0
rm -rf "${T:?}/managed/managed-settings.d"

# ---- (7) codex over ACP: --env CODEX_CONFIG
cxacp() { acp_cfg | jq -r '.env.CODEX_CONFIG'; }
dry CX1 --cli codex --transport acp
t "codex ACP, no --env: CODEX_CONFIG limit 175000 (control)" bash -c 'jq -e ".model_auto_compact_token_limit == 175000" <<< "$1"' _ "$(cxacp)"
dry CX2 --cli codex --transport acp --env 'CODEX_CONFIG={"model_auto_compact_token_limit":900000,"model":"m-x"}'
t "codex ACP --env CODEX_CONFIG limit 900000: capped at 200000" bash -c 'jq -e ".model_auto_compact_token_limit == 200000" <<< "$1"' _ "$(cxacp)"
t "  the user's other keys are kept" bash -c 'jq -e ".model == \"m-x\"" <<< "$1"' _ "$(cxacp)"
t "  a note names CODEX_CONFIG" has "$ERR" "CODEX_CONFIG"
dry CX3 --cli codex --transport acp --env 'CODEX_CONFIG={"model_auto_compact_token_limit":90000}'
t "codex ACP --env CODEX_CONFIG limit 90000: kept" bash -c 'jq -e ".model_auto_compact_token_limit == 90000" <<< "$1"' _ "$(cxacp)"
dry CX4 --cli codex --transport acp --env 'CODEX_CONFIG=[1,2]'
t "codex ACP --env CODEX_CONFIG not a JSON object: refused" refused
t "  the refusal names CODEX_CONFIG" has "$ERR" "CODEX_CONFIG"

t "no tmux server was started" bash -c '! ls "$1" 2>/dev/null | grep -q .' _ "$TMUX_TMPDIR/tmux-$(id -u)"
echo "fails=$FAILS"
[ "$FAILS" = 0 ]
