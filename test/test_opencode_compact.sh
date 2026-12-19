#!/usr/bin/env bash
# test_opencode_compact.sh (Q844): every OpenCode lane and desk the kit launches carries the compact plugin
# (sblattj/opencode-compact-at-token-limit, cloned by install/opencode.sh) in its own OPENCODE_CONFIG_CONTENT with
# the roles.toml [compact] threshold as the plugin's `limit`: [compact.opencode] threshold, else [compact] threshold,
# else 175000, capped at 200000; the user's own limit in their global opencode.json may only lower it. OpenCode merges that config last and dedupes plugins on the file URL, so the launch entry replaces the
# install's global one. A missing plugin refuses the launch (#704). Dry runs only: no opencode, no tokens.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=$(cd "$HERE/.." && pwd -P)
FLEET=$ROOT/bin/fleet

T=$(mktemp -d "${TMPDIR:-/tmp}/occompact.XXXXXX")
TREAL=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$T")
rm -rf "${T:?}" && T=$TREAL && mkdir -p "$T"
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
trap 'rm -rf "${T:?}"' EXIT

export FLEET_TMUX_SOCKET="occompact-$$"
export FLEET_TMUX_SESSION=occsess
export FLEET_STATE=$T/state
export FLEET_CONFIG_DIR=$T/fleet-cfg
export FLEET_NO_DESKS=1
export XDG_CONFIG_HOME=$T/xdg
export XDG_DATA_HOME=$T/data
export FLEET_OPENCODE_BIN=$HERE/stubs/opencode
unset FLEET_ROLE FLEET_ROLES_FILE FLEET_OC_COMPACT_PLUGIN_DIR OPENCODE_CONFIG_CONTENT
PLUG=$XDG_DATA_HOME/opencode-compact-at-token-limit
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work" "$XDG_CONFIG_HOME/opencode" "$PLUG"
printf '{"name":"opencode-compact-at-token-limit"}\n' > "$PLUG/package.json"
jq -n --slurpfile w "$ROOT/roles/worker.opencode.json" --slurpfile p "$ROOT/roles/probe.opencode.json" \
  --slurpfile d "$ROOT/roles/decide.opencode.json" \
  '{agent: {"fleet-worker": $w[0], "fleet-probe": $p[0], "fleet-decide": $d[0]}}' > "$XDG_CONFIG_HOME/opencode/opencode.json"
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
# want LABEL OCC LIMIT: exactly one compact entry, the kit-installed file URL, with that limit as a JSON number
want() {
  if jq -e --arg r "file://$PLUG" --argjson l "$3" \
      '[.plugin[]? | select((if type=="array" then .[0] else . end) | test("opencode-compact-at-token-limit"))]
       | length == 1 and .[0] == [$r, {limit: $l}]' <<< "$2" >/dev/null 2>&1; then pass "$1"
  else fail "$1 (OPENCODE_CONFIG_CONTENT: ${2:-none})"; fi
}
roles() { printf '%s\n' "$@" > "$FLEET_CONFIG_DIR/roles.toml"; }
launch() { "$FLEET" launch --dry-run --cli opencode --dir "$T/work" "$@" 2>&1; }

# ---- default: no roles.toml -> 175000
rm -f "$FLEET_CONFIG_DIR/roles.toml"
out=$(launch W1 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
want "no roles.toml: a tmux worker compacts at the kit default 175000" "$occ" 175000
if jq -e '.permission.question=="deny" and .mcp.fleet.enabled and .autoupdate==false' <<< "$occ" >/dev/null 2>&1; then
  pass "the compact entry keeps the lane's permission, fleet MCP and autoupdate settings"
else fail "the compact entry keeps the lane's permission, fleet MCP and autoupdate settings"; fi

# ---- [compact] threshold
roles '[compact]' 'threshold = 150000'
out=$(launch W2 prompt "$T/prompt.txt"); want "[compact] threshold = 150000 reaches a tmux worker" "$(occ_of "$out")" 150000
out=$(launch --transport acp W3 prompt "$T/prompt.txt"); want "[compact] threshold = 150000 reaches an ACP worker" "$(occ_of "$out")" 150000
out=$(launch --role decide DK1 prompt "$T/prompt.txt"); want "[compact] threshold = 150000 reaches a DECIDE desk" "$(occ_of "$out")" 150000
out=$(launch W1 resume ses_abc123); want "[compact] threshold = 150000 reaches a resumed lane" "$(occ_of "$out")" 150000
python3 - "$ROOT/lib" "$FLEET_STATE" <<'PY'
import json, os, sys
sys.path.insert(0, sys.argv[1])
import fleet_probe_contract as C
p = C.state_paths(sys.argv[2])["rows"]
os.makedirs(os.path.dirname(p), exist_ok=True)
r = C.new_row("probe-c1", "o/r", "probe-c1", "opencode", "2026-01-01T00:00:00Z")
r["status"] = "queued"
with open(p, "w") as f:
    f.write(json.dumps(r) + "\n")
PY
out=$(launch --role probe probe-c1 prompt "$T/prompt.txt"); occ=$(occ_of "$out")
want "[compact] threshold = 150000 reaches a probe lane" "$occ" 150000
if jq -e '(keys - ["command"]) == ["plugin"] and (.command | keys == ["goal"] and .goal.agent == "fleet-probe")' <<< "$occ" >/dev/null 2>&1; then
  pass "a probe's config holds only the plugin list and the goal command's agent (#981; its agent keeps the allowlist)"
else fail "a probe's config holds only the plugin list and the goal command's agent (got: ${occ:-none})"; fi

# ---- per-CLI override, other CLIs' tables, TOML digit separators, 0
roles '[compact]' 'threshold = 150000' '' '[compact.opencode]' 'threshold = 120_000  # opencode only'
out=$(launch W4 prompt "$T/prompt.txt"); want "[compact.opencode] threshold = 120_000 wins over [compact]" "$(occ_of "$out")" 120000
roles '[compact.claude]' 'threshold = 300000'
out=$(launch W5 prompt "$T/prompt.txt"); want "[compact.claude] alone leaves opencode at the kit default 175000" "$(occ_of "$out")" 175000
roles '[compact]' 'threshold = 0'
out=$(launch W6 prompt "$T/prompt.txt"); want "[compact] threshold = 0 is under the roles check's floor: the kit default applies" "$(occ_of "$out")" 175000
roles '[compact]' 'threshold = 300000'
out=$(launch W6b prompt "$T/prompt.txt"); want "[compact] threshold = 300000 is capped at 200000" "$(occ_of "$out")" 200000

# ---- the user's own limit in their global opencode.json (the install's plugin entry): only ever lower
UCFG=$XDG_CONFIG_HOME/opencode/opencode.json
cp "$UCFG" "$T/ucfg.orig"
userlim() { jq --arg r "file://$PLUG" --argjson l "$1" '.plugin = [[$r, {limit: $l}]]' "$T/ucfg.orig" > "$UCFG"; }
rm -f "$FLEET_CONFIG_DIR/roles.toml"
userlim 120000; out=$(launch W8 prompt "$T/prompt.txt"); want "user global limit 120000 is lower than the kit 175000: the launch uses 120000" "$(occ_of "$out")" 120000
userlim 300000; out=$(launch W9 prompt "$T/prompt.txt"); want "user global limit 300000 is above the kit 175000: the kit value applies" "$(occ_of "$out")" 175000
userlim 0; out=$(launch W10 prompt "$T/prompt.txt"); want "user global limit 0 (no compaction) is ignored: the kit value applies" "$(occ_of "$out")" 175000
cp "$T/ucfg.orig" "$UCFG"

# ---- missing plugin: the launch is refused with a line naming the fix (#704; it used to warn and run uncapped)
roles '[compact]' 'threshold = 150000'
mv "$PLUG" "$PLUG.gone"
out=$(launch W7 prompt "$T/prompt.txt"); rc=$?
if [ "$rc" != 0 ] && printf '%s\n' "$out" | grep -q '^refused: the OpenCode compact plugin is not installed at .*200000 tokens.*install/opencode.sh' \
   && printf '%s\n' "$out" | grep -q 'launch refused, no 200000-token compaction cap' \
   && ! printf '%s\n' "$out" | grep -q '^## script'; then pass "a missing compact plugin refuses the launch, naming install/opencode.sh"
else fail "a missing compact plugin refuses the launch, naming install/opencode.sh (rc $rc): $out"; fi
mv "$PLUG.gone" "$PLUG"
out=$(launch W7b prompt "$T/prompt.txt"); rc=$?
t_ok=0; [ "$rc" = 0 ] && printf '%s\n' "$out" | grep -q '^## script' && t_ok=1
if [ "$t_ok" = 1 ]; then pass "  (control: the same launch with the plugin back goes ahead)"; else fail "  (control: the same launch with the plugin back goes ahead) rc $rc"; fi

# ---- the reader alone
got=$(FLEET_ROLES_FILE=$T/none.toml python3 "$ROOT/lib/fleet_opencode_compact.py" threshold)
[ "$got" = 175000 ] && pass "reader: no file -> 175000" || fail "reader: no file -> 175000 (got $got)"
got=$(FLEET_ROLES_FILE=$T/none.toml python3 "$ROOT/lib/fleet_opencode_compact.py" threshold 2>/dev/null)
[ "$got" = 175000 ] && pass "reader: prints one integer" || fail "reader: prints one integer (got $got)"
userlim 120000
got=$(FLEET_ROLES_FILE=$T/none.toml python3 "$ROOT/lib/fleet_opencode_compact.py" threshold 2>/dev/null)
[ "$got" = 120000 ] && pass "reader: the user's lower limit is the effective number" || fail "reader: the user's lower limit is the effective number (got $got)"
cp "$T/ucfg.orig" "$UCFG"

echo "occompact: $FAILS failure(s)"
[ "$FAILS" = 0 ]
