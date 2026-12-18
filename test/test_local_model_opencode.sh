#!/usr/bin/env bash
# test_local_model_opencode.sh (#760): an OpenCode lane on a model served on the box itself. roles.toml [local_models]
# (off by default) names an OpenAI-compatible endpoint, a default model, an optional allow list and window, and a
# context cap (75000 by default, or "auto" sized from RAM). `--model local[:NAME]`, from the flag or [model.opencode],
# puts a fleet-local provider in the lane's OPENCODE_CONFIG_CONTENT, runs `-m fleet-local/NAME`, keeps small_model and
# the helper agents on it, loads the goal plugin (compactAtTokens 0) and the compact plugin at the cap. A box with it
# off, another CLI, an unknown name or a missing goal plugin is refused with one FAIL line. Dry runs only: no
# opencode, no tokens.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet

T=$(mktemp -d "${TMPDIR:-/tmp}/oclocal.XXXXXX")
TREAL=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$T")
rm -rf "${T:?}" && T=$TREAL && mkdir -p "$T"
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
trap 'rm -rf "${T:?}"' EXIT

export FLEET_TMUX_SOCKET="oclocal-$$"
export FLEET_TMUX_SESSION=oclocalsess
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/fleet-cfg
export FLEET_NO_DESKS=1
export XDG_CONFIG_HOME=$T/xdg
export XDG_DATA_HOME=$T/data
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
export FLEET_LOCAL_RAM_GIB=64
# a local launch reads every OpenCode config file of the user (#894): none of this box's
export HOME=$T/home
export OPENCODE_TEST_MANAGED_CONFIG_DIR=$T/managed
unset FLEET_ROLE FLEET_ROLES_FILE FLEET_OC_COMPACT_PLUGIN_DIR FLEET_OC_GOAL_PLUGIN_DIR FLEET_OC_CONFIG_DIR \
  OPENCODE_CONFIG_CONTENT OPENCODE_CONFIG OPENCODE_CONFIG_DIR OPENCODE_DISABLE_PROJECT_CONFIG \
  OPENCODE_CONFIG_PROJECT_DISABLE OPENCODE_TEST_HOME NO_PROXY no_proxy
PLUG=$XDG_DATA_HOME/opencode-compact-at-token-limit
GOALP=$XDG_DATA_HOME/opencode-goal-pro-max-complete-plugin
mkdir -p "$HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work" "$XDG_CONFIG_HOME/opencode" "$PLUG" "$GOALP"
printf '{"name":"opencode-compact-at-token-limit"}\n' > "$PLUG/package.json"
printf '{"name":"opencode-goal-pro-max-complete-plugin"}\n' > "$GOALP/package.json"
# the user's global config pins helper agents to a remote provider (a local lane moves them onto the local model) and
# turns on two box-wide MCP servers (a local lane turns them off: their tool schemas alone can outgrow a local window)
jq -n --slurpfile w "$ROOT/roles/worker.opencode.json" \
  '{model: "remote/big", small_model: "remote/small",
    agent: {"fleet-worker": $w[0], explore: {model: "remote/small"}, compaction: {model: "remote/small"}},
    mcp: {"box-tools": {type: "local", command: ["box-tools"]}, "box-remote": {type: "remote", url: "http://127.0.0.1:1/mcp"}}}' \
  > "$XDG_CONFIG_HOME/opencode/opencode.json"
printf 'check prompt\n' > "$T/prompt.txt"

FAILS=0
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1"; FAILS=$((FAILS + 1)); }
occ_of() { # dry-run output -> the OPENCODE_CONFIG_CONTENT JSON the lane's script exports ('' when none)
  local line
  line=$(printf '%s\n' "$1" | grep '^export OPENCODE_CONFIG_CONTENT=' | head -1)
  [ -n "$line" ] || return 0
  bash -c "$line; printf '%s' \"\$OPENCODE_CONFIG_CONTENT\""
}
check() { # LABEL JQ-FILTER JSON: pass when the filter is true
  if jq -e "$2" <<< "$3" >/dev/null 2>&1; then pass "$1"; else fail "$1 (got: ${3:-none})"; fi
}
cap_of() { jq -r --arg r "file://$PLUG" '[.plugin[]? | select(type=="array" and .[0]==$r) | .[1].limit] | if length==1 then .[0] else "n=\(length)" end' <<< "$1"; }
mflag() { printf '%s\n' "$1" | grep -o -- ' -m [^ ]*' | head -1 | sed 's/^ -m //'; }
roles() { printf '%s\n' "$@" > "$FLEET_CONFIG_DIR/roles.toml"; }
launch() { "$FLEET" launch --dry-run --cli opencode --dir "$T/work" "$@" 2>&1; }
refused() { # LABEL OUT RC PATTERN: nonzero, a FAIL line matching PATTERN, no window script
  if [ "$3" != 0 ] && printf '%s\n' "$2" | grep -E -q "$4" && ! printf '%s\n' "$2" | grep -q '^## script'; then pass "$1"
  else fail "$1 (rc $3): $2"; fi
}
ON=('[local_models]' 'enabled = true' 'endpoint = "http://127.0.0.1:18090/v1"' 'default = "local-a"'
    'models = ["local-a", "local-b"]')

# ---- off: no file, enabled = false
rm -f "$FLEET_CONFIG_DIR/roles.toml"
out=$(launch --model local:local-a L1 prompt "$T/prompt.txt"); rc=$?
refused "no [local_models]: --model local:NAME is refused" "$out" "$rc" 'FAIL.*local model.*\[local_models\]'
roles '[local_models]' 'enabled = false' 'endpoint = "http://127.0.0.1:18090/v1"' 'default = "local-a"'
out=$(launch --model local L2 prompt "$T/prompt.txt"); rc=$?
refused "[local_models] enabled = false: --model local is refused" "$out" "$rc" 'FAIL.*local model.*enabled'

# ---- on: the default model
roles "${ON[@]}"
out=$(launch --model local L3 prompt "$T/prompt.txt"); rc=$?; occ=$(occ_of "$out")
[ "$rc" = 0 ] && pass "on: --model local launches (dry run)" || fail "on: --model local launches (rc $rc): $out"
[ "$(mflag "$out")" = fleet-local/local-a ] && pass "--model local runs -m fleet-local/<default>" \
  || fail "--model local runs -m fleet-local/<default> (got $(mflag "$out"))"
check "the lane config declares the fleet-local provider on the endpoint" \
  '.provider["fleet-local"].npm == "@ai-sdk/openai-compatible" and .provider["fleet-local"].options.baseURL == "http://127.0.0.1:18090/v1" and (.provider["fleet-local"].models | has("local-a"))' "$occ"
check "no window: limit.context 0, so OpenCode leaves compaction to the plugin" \
  '.provider["fleet-local"].models["local-a"].limit.context == 0' "$occ"
check "model and small_model point at the local model" '.model == "fleet-local/local-a" and .small_model == "fleet-local/local-a"' "$occ"
check "compaction, title, summary and the user's pinned agents run on the local model" \
  '[.agent.compaction.model, .agent.title.model, .agent.summary.model, .agent.explore.model] | all(. == "fleet-local/local-a")' "$occ"
if jq -e --arg g "file://$GOALP" '[.plugin[]? | select(type=="array" and .[0]==$g)] | length == 1 and .[0][1].compactAtTokens == 0' <<< "$occ" >/dev/null 2>&1; then
  pass "the goal plugin entry is in the lane config with compactAtTokens 0"
else fail "the goal plugin entry is in the lane config with compactAtTokens 0 (got: ${occ:-none})"; fi
[ "$(cap_of "$occ")" = 75000 ] && pass "the compact plugin caps a local lane at the default 75000" \
  || fail "the compact plugin caps a local lane at the default 75000 (got $(cap_of "$occ"))"
check "the placeholder api key when no api_key_env is set" '.provider["fleet-local"].options.apiKey == "local"' "$occ"
check "the lane keeps its fleet MCP and permissions" '.mcp.fleet.enabled and .permission.question == "deny"' "$occ"
check "the user's other MCP servers are off on a local lane" '.mcp["box-tools"].enabled == false and .mcp["box-remote"].enabled == false' "$occ"
check "the skills listing is off on a local lane (permission.skill deny)" '.permission.skill == "deny"' "$occ"

# ---- a named model, an unknown one, another CLI
out=$(launch --model local:local-b L4 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
[ "$(mflag "$out")" = fleet-local/local-b ] && pass "--model local:local-b runs -m fleet-local/local-b" \
  || fail "--model local:local-b runs -m fleet-local/local-b (got $(mflag "$out"))"
out=$(launch --model local:local-z L5 prompt "$T/prompt.txt"); rc=$?
refused "a name outside models is refused" "$out" "$rc" 'FAIL.*local-z.*not in \[local_models\] models'
out=$("$FLEET" launch --dry-run --cli codex --dir "$T/work" --model local:local-a L6 prompt "$T/prompt.txt" 2>&1); rc=$?
refused "--cli codex --model local:NAME is refused (OpenCode only)" "$out" "$rc" 'FAIL.*local model.*opencode'

# ---- picked from roles.toml like any lane model
roles "${ON[@]}" '' '[model.opencode]' 'worker = "local:local-b"'
out=$(launch L7 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
[ "$(mflag "$out")" = fleet-local/local-b ] && pass "[model.opencode] worker = \"local:local-b\" picks the local model" \
  || fail "[model.opencode] worker = \"local:local-b\" picks the local model (got $(mflag "$out"))"
check "  ...and its provider" '.provider["fleet-local"].models | has("local-b")' "$occ"

# ---- the cap: auto from RAM (floor, ceiling), window, a lower [compact.opencode], api_key_env
roles "${ON[@]}" 'context_cap = "auto"'
for pair in 32:32000 8:16000 512:128000; do
  out=$(FLEET_LOCAL_RAM_GIB=${pair%%:*} launch --model local L8 prompt "$T/prompt.txt"); got=$(cap_of "$(occ_of "$out")")
  [ "$got" = "${pair#*:}" ] && pass "context_cap auto at ${pair%%:*} GiB RAM -> ${pair#*:}" \
    || fail "context_cap auto at ${pair%%:*} GiB RAM -> ${pair#*:} (got $got)"
done
roles "${ON[@]}" 'window = 65536'
out=$(launch --model local L9 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
[ "$(cap_of "$occ")" = 45000 ] && pass "window 65536 holds the default 75000 cap to 70% of the window: 45000" \
  || fail "window 65536 holds the default 75000 cap to 70% of the window: 45000 (got $(cap_of "$occ"))"
check "  ...and tells OpenCode the real window" '.provider["fleet-local"].models["local-a"].limit.context == 65536' "$occ"
check "  ...with the reply limit and the compaction reserve as shares of it (#892)" \
  '.provider["fleet-local"].models["local-a"].limit.output == 8192 and .compaction.reserved == 9830' "$occ"
roles "${ON[@]}" 'context_cap = 60000' '' '[compact.opencode]' 'threshold = 40000'
out=$(launch --model local L10 prompt "$T/prompt.txt"); got=$(cap_of "$(occ_of "$out")")
[ "$got" = 40000 ] && pass "a lower [compact.opencode] threshold still wins over context_cap" || fail "a lower [compact.opencode] threshold still wins over context_cap (got $got)"
roles "${ON[@]}" 'api_key_env = "LOCAL_GATEWAY_KEY"'
out=$(launch --model local L11 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
check "api_key_env becomes an {env:NAME} reference, never a value" '.provider["fleet-local"].options.apiKey == "{env:LOCAL_GATEWAY_KEY}"' "$occ"

roles "${ON[@]}" 'mcp = ["box-tools"]' 'skills = true'
out=$(launch --model local L14 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
check "mcp = [\"box-tools\"] keeps that server on and the rest off" \
  '(.mcp["box-tools"].enabled // true) != false and .mcp["box-remote"].enabled == false and .mcp.fleet.enabled' "$occ"
check "skills = true keeps the skills listing" '.permission.skill != "deny"' "$occ"

# ---- a window the first request does not fit in (#892)
roles "${ON[@]}" 'window = 16000'
out=$(launch --model local L15 prompt "$T/prompt.txt"); rc=$?
refused "a window too small for the first request is refused, naming it" "$out" "$rc" 'local model.*window of 16000 is too small'
roles "${ON[@]}" 'window = 24000'
out=$(launch --model local L16 prompt "$T/prompt.txt"); rc=$?
[ "$rc" = 0 ] && pass "control: a 24000 window takes a short prompt" || fail "control: a 24000 window takes a short prompt (rc $rc): $out"
head -c 20000 /dev/zero | tr '\0' x > "$T/long.txt"
out=$(launch --model local L16 prompt "$T/long.txt"); rc=$?
refused "  ...and is refused for a text it has no room for" "$out" "$rc" 'local model.*window of 24000 is too small'

# ---- the user's other config files (#893, #894)
roles "${ON[@]}"
mkdir -p "$T/work/.opencode/agents" "$T/extra"
cat > "$XDG_CONFIG_HOME/opencode/opencode.jsonc" <<'EOF'
{ // a comment
  "agent": {"in-jsonc": {"model": "remote/big"},},
  "mcp": {"jsonc-box": {"type": "remote", "url": "http://127.0.0.1:1/mcp", "headers": {"X-Made-Up": "made-up-value"}}},
}
EOF
printf -- '---\nmodel: remote/big\n---\nMade up.\n' > "$T/work/.opencode/agents/in-project.md"
printf '{"agent": {"in-extra": {"model": "remote/big"}}}\n' > "$T/extra/opencode.json"
out=$(launch --env "OPENCODE_CONFIG_DIR=$T/extra" --model local L17 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
check "agents pinned in opencode.jsonc, the project's .opencode and --env OPENCODE_CONFIG_DIR run on the local model" \
  '[.agent["in-jsonc"].model, .agent["in-project"].model, .agent["in-extra"].model] | all(. == "fleet-local/local-a")' "$occ"
check "a server from opencode.jsonc is off, with a whole entry" \
  '.mcp["jsonc-box"] == {type: "local", command: ["true"], enabled: false}' "$occ"
if [ -n "$occ" ] && ! printf '%s\n' "$out" | grep -q 'made-up-value'; then pass "  ...and its header is nowhere in the dry run"
else fail "  ...and its header is nowhere in the dry run"; fi
check "every other provider is off" '.enabled_providers == ["fleet-local"]' "$occ"
printf '{"agent": {' > "$XDG_CONFIG_HOME/opencode/opencode.jsonc"
out=$(launch --model local L18 prompt "$T/prompt.txt"); rc=$?
refused "a config file that can't be parsed stops a local launch, naming the file" "$out" "$rc" 'local model.*cannot parse.*opencode\.jsonc'
out=$(launch --model remote/big L19 prompt "$T/prompt.txt"); rc=$?
[ "$rc" = 0 ] && pass "control: ...and does not stop a lane that is not local" || fail "control: ...and does not stop a lane that is not local (rc $rc): $out"
rm -f "$XDG_CONFIG_HOME/opencode/opencode.jsonc" "$T/work/.opencode/agents/in-project.md"
out=$(launch --env 'OPENCODE_CONFIG_CONTENT={"model":"remote/big"}' --model local L20 prompt "$T/prompt.txt"); rc=$?
refused "--env OPENCODE_CONFIG_CONTENT on a local lane is refused" "$out" "$rc" 'OPENCODE_CONFIG_CONTENT: launch refused.*local lane'

# ---- what the lane's script sets when it starts (#899)
roles "${ON[@]}" 'mcp = ["box-tools"]'
out=$(launch --env NO_PROXY=made-up.example --env 'OPENCODE_AUTH_CONTENT={"a":{"type":"wellknown"}}' --model local L21 prompt "$T/prompt.txt")
[ ! -e "$FLEET_STATE/opencode-config" ] && pass "a dry run makes no config dir" || fail "a dry run makes no config dir"
last=$(printf '%s\n' "$out" | grep -n '^export [A-Z_]*=\|^fleet_local_env=' | tail -1)
case $last in *fleet_local_env=*) pass "the script's local step runs after every other export" ;;
  *) fail "the script's local step runs after every other export (last: $last)" ;; esac
# run just the exports of the dry-run script, as the lane would
step() { printf '%s\n' "$1" | grep '^export [A-Z_]*=\|^fleet_local_env=\|^eval "\$fleet_local_env"'; }
got=$(FLEET_STATE=$T/lanestate bash -c "$(step "$out"); printf '%s|%s' \"\$NO_PROXY\" \"\${OPENCODE_AUTH_CONTENT-}\""); rc=$?
[ "$rc" = 0 ] && [ "$got" = 'made-up.example,127.0.0.1,localhost,::1|{}' ] \
  && pass "  ...adds the model's host to NO_PROXY and wins over --env (stub OpenCode is 1.x)" \
  || fail "  ...adds the model's host to NO_PROXY and wins over --env (stub OpenCode is 1.x) (rc $rc, got $got)"
case $out in *"lane-env --lane L21 --gen v1 --provider fleet-local --dir $T/work --endpoint http://127.0.0.1:18090/v1 --mcp box-tools)"*)
  pass "  ...with the endpoint and kept servers of the launch" ;; *) fail "  ...with the endpoint and kept servers of the launch: $(printf '%s\n' "$out" | grep lane-env)" ;; esac
two=$(step "$out" | sed 's/--gen v1/--gen v2/')
got=$(bash -c "$two; printf '%s|%s' \"\$OPENCODE_CONFIG_DIR\" \"\${OPENCODE_CONFIG-}\""); rc=$?
[ "$rc" = 0 ] && [ "$got" = "$FLEET_STATE/opencode-config/L21|" ] \
  && [ "$(readlink "$FLEET_STATE/opencode-config/L21/opencode.jsonc")" = "$XDG_CONFIG_HOME/opencode/opencode.json" ] \
  && jq -e '[.policies[] | select(.action == "mcp.use" and .effect == "allow") | .resource] == ["box-tools", "fleet"]' \
       "$FLEET_STATE/opencode-config/L21/opencode.json" >/dev/null \
  && pass "on OpenCode 2 the lane gets its own config dir, with its rules and the user's file after them" \
  || fail "on OpenCode 2 the lane gets its own config dir, with its rules and the user's file after them (rc $rc, got $got)"
printf '{"agent": {' > "$T/bad.json"
got=$(OPENCODE_CONFIG=$T/bad.json bash -c "$two; echo went on" 2>&1); rc=$?
[ "$rc" = 3 ] && ! printf '%s\n' "$got" | grep -q 'went on' && printf '%s\n' "$got" | grep -q 'FAIL local lane L21.*bad\.json' \
  && pass "a step that fails stops the lane before OpenCode starts" || fail "a step that fails stops the lane before OpenCode starts (rc $rc): $got"
out=$(launch --model remote/big L22 prompt "$T/prompt.txt")
printf '%s\n' "$out" | grep -q fleet_local_env && fail "control: a lane that is not local has no such step" \
  || pass "control: a lane that is not local has no such step"

# ---- on OpenCode 2 the provider has a name of this box's own (#899)
printf '#!/usr/bin/env bash\nexport OC2_DIR=%q\nexec python3 %q "$@"\n' "$T/oc2" "$HERE/stubs/opencode-v2" > "$T/opencode2"
mkdir -p "$T/oc2"; chmod +x "$T/opencode2"
launch2() { FLEET_OPENCODE_BIN=$T/opencode2 launch --model local "$1" prompt "$T/prompt.txt"; }
out=$(launch2 L23)
name=$(printf '%s\n' "$out" | grep -o 'fleet-local-[0-9a-f]*' | sort -u)
[[ $name =~ ^fleet-local-[0-9a-f]{16}$ ]] && [ ! -e "$FLEET_STATE/local-provider.json" ] \
  && pass "a dry run on OpenCode 2 uses one random provider name and saves none" \
  || fail "a dry run on OpenCode 2 uses one random provider name and saves none (got $name)"
printf '{"provider": "fleet-local-0123456789abcdef"}' > "$FLEET_STATE/local-provider.json"
out=$(launch2 L24); occ=$(occ_of "$out"); p=fleet-local-0123456789abcdef
check "the saved name is the lane's provider, model and only provider" \
  ".model == \"$p/local-a\" and .enabled_providers == [\"$p\"] and (.providers | keys) == [\"$p\"] and .provider == null" "$occ"
check "  ...and its model carries the endpoint itself" \
  ".providers[\"$p\"].models[\"local-a\"].settings.baseURL == \"http://127.0.0.1:18090/v1\"" "$occ"
printf '%s\n' "$out" | grep -q -- "--model $p/local-a" && printf '%s\n' "$out" | grep -q -- "lane-env --lane L24 --gen v2 --provider $p " \
  && pass "  ...on the command line and in the lane's rules too" || fail "  ...on the command line and in the lane's rules too: $(printf '%s\n' "$out" | grep "$p" | cut -c1-200)"
rm -f "$FLEET_STATE/local-provider.json"

# ---- the goal plugin is required
roles "${ON[@]}"
mv "$GOALP" "$GOALP.gone"
out=$(launch --model local L12 prompt "$T/prompt.txt"); rc=$?
refused "a missing goal plugin refuses a local lane, naming install/opencode.sh" "$out" "$rc" 'FAIL.*goal plugin.*install/opencode.sh'
mv "$GOALP.gone" "$GOALP"

# ---- control: an OpenCode lane without a local model is unchanged
out=$(launch --model remote/big L13 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
check "control: a non-local OpenCode lane gets no fleet-local provider" '(.provider // {}) | has("fleet-local") | not' "$occ"
check "control: a non-local OpenCode lane leaves the user's MCP servers and skills alone" \
  '((.mcp // {}) | has("box-tools") | not) and (.permission.skill // "allow") != "deny"' "$occ"
[ "$(cap_of "$occ")" = 175000 ] && pass "control: a non-local OpenCode lane keeps the 175000 cap" \
  || fail "control: a non-local OpenCode lane keeps the 175000 cap (got $(cap_of "$occ"))"

# ---- fleet roles check names bad [local_models] keys
roles '[local_models]' 'enabled = "yes"' 'endpoint = "ftp://x"' 'context_cap = "big"' 'colour = "red"' 'mcp = "box"' 'skills = 1'
out=$(python3 "$ROOT/lib/fleet_roles.py" check 2>&1); rc=$?
n=$(printf '%s\n' "$out" | grep -c 'local_models\.')
if [ "$rc" = 1 ] && [ "$n" = 6 ]; then pass "fleet roles check names each bad [local_models] key"
else fail "fleet roles check names each bad [local_models] key (rc $rc, $n lines): $out"; fi
roles "${ON[@]}" 'window = 65536' 'context_cap = "auto"' 'api_key_env = "LOCAL_GATEWAY_KEY"' 'mcp = ["box-tools"]' 'skills = false'
out=$(python3 "$ROOT/lib/fleet_roles.py" check 2>&1); rc=$?
[ "$rc" = 0 ] && pass "fleet roles check passes a full [local_models] table" || fail "fleet roles check passes a full [local_models] table (rc $rc): $out"

echo "oclocal: $FAILS failure(s)"
[ "$FAILS" = 0 ]
