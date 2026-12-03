#!/usr/bin/env bash
# test_acp_adapters.sh: `fleet doctor adapters` (issue #300) against a stub npm registry and stub claude/codex CLIs in a
# scratch HOME. Fixture dates are relative to now. One PASS/FAIL line per assertion; exits 1 on any FAIL. A last block
# reads the real registry for the kit's real pins and SKIPs with a reason when npm or the network is absent.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-acp-adapters.XXXXXX")
tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "${tmp:?}"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { if grep -qF -- "$3" "$2"; then pass "$1"; else fail "$1 (no '$3' in output:)"; sed 's/^/    /' "$2"; fi; }
hasnt() { if grep -qF -- "$3" "$2"; then fail "$1 ('$3' is in the output)"; else pass "$1"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }
REAL_PATH=$PATH

# ---- scratch HOME, stub npm (serves $tmp/reg/<file>.json), stub claude and codex printing $STUB_*_VERSION
H=$tmp/home; mkdir -p "$H" "$tmp/reg" "$tmp/stubs"
cat > "$tmp/stubs/npm" <<'EOF'
#!/usr/bin/env bash
# stub npm: `npm view SPEC FIELD --json` -> $REG/<SPEC with / and @ as _>.<FIELD>.json, else E404 like npm
[ "$1" = view ] || { echo "stub npm: only view" >&2; exit 1; }
f="$REG/$(printf '%s' "$2" | tr '/@' '__').$3.json"
[ -f "$f" ] && { cat "$f"; exit 0; }
echo "npm error code E404 $2 $3" >&2; exit 1
EOF
printf '#!/bin/sh\necho "${STUB_CLAUDE_VERSION:-2.1.335} (Claude Code)"\n' > "$tmp/stubs/claude"
printf '#!/bin/sh\necho "codex-cli ${STUB_CODEX_VERSION:-0.166.0}"\n' > "$tmp/stubs/codex"
chmod +x "$tmp/stubs/"*
export HOME=$H PATH="$tmp/stubs:/usr/bin:/bin" REG=$tmp/reg FLEET_ACP_PREFIX=$tmp/prefix
unset NPM_CONFIG_USERCONFIG npm_config_userconfig NPM_CONFIG_MIN_RELEASE_AGE npm_config_min_release_age \
  FLEET_ADAPTER_MIN_AGE_DAYS FLEET_NOW FLEET_NPM CLAUDE_CODE_EXECUTABLE CODEX_PATH
printf 'registry=https://registry.example.invalid/\n//registry.example.invalid/:_authToken=SECRET-TOKEN-DO-NOT-PRINT\nmin-release-age=7\n' > "$H/.npmrc"

# a pin file: fake claude adapter pinned 1.2.0, fake codex adapter pinned 2.0.0
cat > "$tmp/pins.json" <<'EOF'
{"_comment": "test pins",
 "claude": {"package": "@fake/claude-acp", "version": "1.2.0", "bin": "claude-acp", "cli": "claude",
            "cli_env": "CLAUDE_CODE_EXECUTABLE", "bundled": {"package": "@fake/claude-sdk", "field": "claudeCodeVersion"}},
 "codex": {"package": "@fake/codex-acp", "version": "2.0.0", "bin": "codex-acp", "cli": "codex",
           "cli_env": "CODEX_PATH", "bundled": {"package": "@fake/codex", "field": "version"}}}
EOF
export FLEET_ACP_PINS=$tmp/pins.json
iso() { python3 -c 'import sys,time;print(time.strftime("%Y-%m-%dT%H:%M:%S.000Z",time.gmtime(time.time()-float(sys.argv[1])*86400)))' "$1"; }
# claude: pin 1.2.0 (30 days), 1.2.1 (8 days), 1.3.0 (3 days), a preview, created/modified keys
cat > "$REG/_fake_claude-acp.time.json" <<EOF
{"created": "$(iso 400)", "modified": "$(iso 0)", "1.1.0": "$(iso 60)", "1.2.0": "$(iso 30)", "1.2.1": "$(iso 8)",
 "1.3.0": "$(iso 3)", "1.4.0-preview.1": "$(iso 1)"}
EOF
echo '{"@fake/claude-sdk": "0.3.1", "zod": "4.0.0"}' > "$REG/_fake_claude-acp_1.2.0.dependencies.json"
echo '"2.1.331"' > "$REG/_fake_claude-sdk_0.3.1.claudeCodeVersion.json"
# codex: pin 2.0.0, 2.9.0 and 2.10.0 (numeric order: 2.10.0 is the newest), both past the gate
cat > "$REG/_fake_codex-acp.time.json" <<EOF
{"created": "$(iso 400)", "2.0.0": "$(iso 40)", "2.9.0": "$(iso 20)", "2.10.0": "$(iso 10)"}
EOF
echo '{"@fake/codex": "^0.171.0"}' > "$REG/_fake_codex-acp_2.0.0.dependencies.json"

doc() { "$SRC/bin/fleet" doctor adapters "$@" > "$tmp/out" 2> "$tmp/err"; echo $? > "$tmp/rc"; }
j() { jq -r "$1" "$tmp/out"; }

# ---- the acceptance case (issue #300)
doc
has "acceptance: pin 1.2.0, 1.2.1 8 days old, 1.3.0 3 days old" "$tmp/out" "1.2.1 installable, 1.3.0 clears in 4 days"
has "the date 1.3.0 clears the gate is shown" "$tmp/out" "1.3.0 clears in 4 days ($(python3 -c 'import time;print(time.strftime("%Y-%m-%d",time.gmtime(time.time()+4*86400)))'))"
has "pinned vs newest shown" "$tmp/out" "pinned 1.2.0"
has "newest is 1.3.0, not the preview" "$tmp/out" "newest 1.3.0"
hasnt "preview builds are ignored" "$tmp/out" "preview"
hasnt "created/modified keys are ignored" "$tmp/out" "created"
has "gate read from the user npmrc" "$tmp/out" "gate: 7 days ($H/.npmrc)"
hasnt "no other npmrc line is printed" "$tmp/out" "SECRET-TOKEN"
hasnt "no other npmrc line on stderr" "$tmp/err" "SECRET-TOKEN"
has "codex: numeric version order (2.10.0 > 2.9.0)" "$tmp/out" "2.10.0 installable"
has "codex: newest 2.10.0" "$tmp/out" "newest 2.10.0"
eq "stderr is empty (no traceback)" "$(cat "$tmp/err")" ""

# ---- bundled CLI older than installed, env unset: a warning and a finding
has "claude bundled 2.1.331 < installed 2.1.335, env unset: warns" "$tmp/out" \
  "warn     bundled claude 2.1.331 is older than installed 2.1.335 and CLAUDE_CODE_EXECUTABLE is unset"
has "the fix names CLAUDE_CODE_EXECUTABLE and the installed claude" "$tmp/out" "fix: export CLAUDE_CODE_EXECUTABLE=$tmp/stubs/claude"
eq "one finding: exit 1" "$(cat "$tmp/rc")" 1
has "codex bundled is a range floor, said so" "$tmp/out" "^0.171.0 (range floor)"
hasnt "codex bundled 0.171.0 >= installed 0.166.0: no codex warning" "$tmp/out" "bundled codex"

# ---- env set: no finding, a note instead
CLAUDE_CODE_EXECUTABLE=$tmp/stubs/claude doc
hasnt "CLAUDE_CODE_EXECUTABLE set: no warning" "$tmp/out" "warn "
has "CLAUDE_CODE_EXECUTABLE set: a note says which binary runs" "$tmp/out" "but CLAUDE_CODE_EXECUTABLE is set"
eq "CLAUDE_CODE_EXECUTABLE set: exit 0" "$(cat "$tmp/rc")" 0
has "CLAUDE_CODE_EXECUTABLE set: clean" "$tmp/out" "doctor adapters: clean"

# ---- codex: installed CLI newer than the bundled floor, CODEX_PATH unset -> warns; set -> clean
STUB_CODEX_VERSION=0.180.0 CLAUDE_CODE_EXECUTABLE=x doc
has "codex installed 0.180.0 > bundled 0.171.0, CODEX_PATH unset: warns" "$tmp/out" \
  "bundled codex 0.171.0 is older than installed 0.180.0 and CODEX_PATH is unset"
STUB_CODEX_VERSION=0.180.0 CLAUDE_CODE_EXECUTABLE=x CODEX_PATH=/x/codex doc
eq "CODEX_PATH set: exit 0" "$(cat "$tmp/rc")" 0

# ---- bundled CLI newer than installed: never a warning
STUB_CLAUDE_VERSION=2.1.300 doc
hasnt "installed claude older than bundled: no warning" "$tmp/out" "warn "
eq "installed claude older than bundled: exit 0" "$(cat "$tmp/rc")" 0

# ---- --json carries the same facts
doc --json
eq "json: claude summary" "$(j '.adapters[] | select(.cli=="claude") | .versions.summary' | sed 's/ (.*//')" \
  "1.2.1 installable, 1.3.0 clears in 4 days"
eq "json: 1.3.0 clears_in_days 4" "$(j '.adapters[] | select(.cli=="claude") | .versions.newer[] | select(.version=="1.3.0") | .clears_in_days')" 4
eq "json: 1.2.1 installable" "$(j '.adapters[] | select(.cli=="claude") | .versions.newer[] | select(.version=="1.2.1") | .installable')" true
eq "json: newer than pin lists 1.2.1 and 1.3.0 only" "$(j '[.adapters[] | select(.cli=="claude") | .versions.newer[].version] | join(",")')" "1.2.1,1.3.0"
eq "json: findings 1" "$(j .findings)" 1
eq "json: gate_days 7" "$(j .gate_days)" 7

# ---- an installed adapter in the prefix: bundled read from node_modules (exact), drift from the pin is a finding
mkdir -p "$tmp/prefix/node_modules/@fake/claude-acp/node_modules/@fake/claude-sdk"
echo '{"name": "@fake/claude-acp", "version": "1.1.0"}' > "$tmp/prefix/node_modules/@fake/claude-acp/package.json"
echo '{"name": "@fake/claude-sdk", "version": "0.3.9", "claudeCodeVersion": "2.1.340"}' \
  > "$tmp/prefix/node_modules/@fake/claude-acp/node_modules/@fake/claude-sdk/package.json"
doc --json
eq "prefix: bundled read from the installed SDK" "$(j '.adapters[] | select(.cli=="claude") | .bundled_cli')" 2.1.340
eq "prefix: installed adapter version" "$(j '.adapters[] | select(.cli=="claude") | .installed_adapter')" 1.1.0
eq "prefix: installed 1.1.0 is not the pin 1.2.0: a finding" \
  "$(j '[.adapters[] | select(.cli=="claude") | .findings[].what | select(test("is not the pin"))] | length')" 1
rm -rf "${tmp:?}/prefix"

# ---- the pin itself not yet past the gate is a finding
echo '{"created": "x", "2.0.0": "'"$(iso 2)"'"}' > "$REG/_fake_codex-acp.time.json"
CLAUDE_CODE_EXECUTABLE=x doc
has "pin younger than the gate: says npm will refuse it" "$tmp/out" "has not cleared the 7-day gate; npm will refuse it"
has "pin is newest: says so" "$tmp/out" "pin 2.0.0 is the newest release"
eq "pin younger than the gate: exit 1" "$(cat "$tmp/rc")" 1

# ---- gate sources: env, FLEET_ADAPTER_MIN_AGE_DAYS, kit default
NPM_CONFIG_MIN_RELEASE_AGE=2 doc
has "gate from NPM_CONFIG_MIN_RELEASE_AGE" "$tmp/out" "gate: 2 days (NPM_CONFIG_MIN_RELEASE_AGE)"
has "gate 2: 1.3.0 (3 days old) is now installable" "$tmp/out" "1.3.0 installable"
rm "$H/.npmrc"
doc
has "no npmrc: the kit default 7" "$tmp/out" "gate: 7 days (kit default)"
FLEET_ADAPTER_MIN_AGE_DAYS=10 doc
has "no npmrc: FLEET_ADAPTER_MIN_AGE_DAYS" "$tmp/out" "gate: 10 days (FLEET_ADAPTER_MIN_AGE_DAYS)"
has "gate 10: 1.2.1 (8 days) clears in 2 days" "$tmp/out" "1.2.1 clears in 2 days"

# ---- no npm: notes, no traceback, never a finding from the registry
FLEET_NPM=$tmp/no-such-npm CLAUDE_CODE_EXECUTABLE=x doc
eq "npm missing: stderr empty" "$(cat "$tmp/err")" ""
has "npm missing: a registry note" "$tmp/out" "note: registry:"
eq "npm missing: exit 0" "$(cat "$tmp/rc")" 0

# ---- usage
"$SRC/bin/fleet" doctor adapters --bogus > /dev/null 2>&1; eq "unknown argument: exit 2" "$?" 2
"$SRC/bin/fleet" doctor nope > /dev/null 2> "$tmp/err"; has "usage names adapters" "$tmp/err" "install|roles|adapters"
eq "pin prints the real pins" "$(env -u FLEET_ACP_PINS python3 "$SRC/lib/fleet_acp_adapters.py" pin | awk '{print $1}' | tr '\n' ' ')" "claude codex "

# ---- the pins live in one place: no other kit code names the pinned versions
for spec in $(env -u FLEET_ACP_PINS python3 "$SRC/lib/fleet_acp_adapters.py" pin | awk '{print $2}'); do
  ver=${spec##*@}
  hits=$(cd "$SRC" && grep -rlF -- "acp@$ver" bin lib install 2>/dev/null | grep -v 'acp-adapters.json' || true)
  hits2=$(cd "$SRC" && grep -rlF -- "\"$ver\"" bin lib install 2>/dev/null | grep -v 'acp-adapters.json' || true)
  eq "pin $spec appears only in lib/acp-adapters.json" "$hits$hits2" ""
done

# ---- live, read-only: the real registry for the kit's real pins (SKIP without npm or network)
export PATH=$REAL_PATH
unset FLEET_ACP_PINS
if ! command -v npm >/dev/null 2>&1; then
  echo "SKIP live registry: npm not on PATH"
elif ! (cd "$tmp" && npm view @agentclientprotocol/claude-agent-acp version >/dev/null 2>&1); then
  echo "SKIP live registry: npm view failed (offline?)"
else
  doc --json
  eq "live: both real pins are published releases" \
    "$(j '[.adapters[] | select(.versions.pinned_published != null)] | length')" 2
  eq "live: both real pins are past the gate (installable)" \
    "$(j '[.adapters[] | select(.versions.pinned_installable == true)] | length')" 2
  eq "live: stderr empty" "$(cat "$tmp/err")" ""
fi

[ "$fails" -eq 0 ] && echo "test_acp_adapters: all passed" || echo "test_acp_adapters: $fails failed"
[ "$fails" -eq 0 ]
