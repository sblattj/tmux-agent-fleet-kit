#!/usr/bin/env bash
# test_cdp_pin.sh: the one cdp-toolkit pin (deps/cdp-toolkit.json) and bin/fleet-cdp-toolkit (issue #79, D5).
# Stub npx/bunx/node/bun record argv; nothing is downloaded. FLEET_LIVE_CDP_PIN=1 also asks the npm registry that the
# pinned version exists with the pinned publish time and integrity, installs it into a scratch FLEET_CDP_HOME and
# runs the installed cdp CLI. #309: that live part installs and runs a package, so test/live_home.sh fingerprints the real
# CLI homes before it and checks them after it (a change adds a FAIL); it runs no claude, codex, kiro or opencode.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-cdp-pin.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
W=$SRC/bin/fleet-cdp-toolkit
P=$SRC/deps/cdp-toolkit.json
eq "pin file parses as JSON with package, version, published, min_age_days" "$(jq -r '[.package, .version, .published, .min_age_days] | map(tostring) | map(length > 0) | all' "$P")" true
eq "version is the pin's" "$("$W" version)" "$(jq -r .version "$P")"
eq "spec is package@version" "$("$W" spec)" "cdp-toolkit@$(jq -r .version "$P")"
eq "min_age_days is at least 7" "$(jq -r '.min_age_days >= 7' "$P")" true
"$W" check >/dev/null; eq "check: the committed pin is old enough now, or exempt" "$?" 0
# #375: an age exemption covers exactly one version of the pin; the age rule stays for every other case. Fixed clock:
# the pin is 2 days old here. mkpin <file> <jq filter over the base pin>
mkpin() { jq -n '{package:"cdp-toolkit",version:"9.9.9",published:"2026-01-01T00:00:00Z",integrity:"sha512-x",min_age_days:7,
  age_exemption:{version:"9.9.9",repository:"https://github.com/example/cdp-toolkit",reason:"own package"}}' | jq "$2" > "$1"; }
young() { mkpin "$tmp/young.json" "$1"; out=$(FLEET_CDP_PIN=$tmp/young.json FLEET_NOW=2026-01-03T00:00:00Z "$W" check 2>&1); rc=$?; }
young 'del(.age_exemption)'; eq "control: a young pin with no exemption fails" "$rc" 1
young .; eq "a young pin with an exemption for its exact version passes" "$rc" 0
case $out in *"exempt"*"own package"*) pass "the exempt pass says so, with the reason" ;; *) fail "the exempt pass says so, with the reason (got: $out)" ;; esac
young '.age_exemption.version = "9.9.8"'; eq "an exemption for another version does nothing" "$rc" 1
young 'del(.integrity)'; eq "an exemption on a pin with no integrity does nothing" "$rc" 1
young 'del(.age_exemption.repository)'; eq "an exemption with no repository does nothing" "$rc" 1
young 'del(.age_exemption.reason)'; eq "an exemption with no reason does nothing" "$rc" 1
young '.age_exemption = true'; eq "an exemption that is not an object does nothing" "$rc" 1
mkpin "$tmp/old.json" .
case $(FLEET_CDP_PIN=$tmp/old.json FLEET_NOW=2026-02-01T00:00:00Z "$W" check) in *exempt*) fail "an old pin passes by age, not by exemption" ;; OK*) pass "an old pin passes by age, not by exemption" ;; *) fail "an old pin passes by age, not by exemption" ;; esac
eq "the committed exemption, if any, names the pinned version" "$(jq -r '(.age_exemption == null) or (.age_exemption.version == .version)' "$P")" true
if grep -nE -e 'min(imum)?-release-age' "$W" >/dev/null; then fail "install passes no age-gate flag"; else pass "install passes no age-gate flag"; fi
printf '{"package":"cdp-toolkit","version":"latest","published":"2026-01-01T00:00:00Z","min_age_days":7}\n' > "$tmp/bad.json"
FLEET_CDP_PIN=$tmp/bad.json "$W" spec >/dev/null 2>&1; r=$?
if [ "$r" != 0 ]; then pass "a non x.y.z version (latest) is refused"; else fail "a non x.y.z version (latest) is refused"; fi
# not installed: mcp/cli fall back to a one-off download, with a note on stderr
export FLEET_CDP_HOME=$tmp/cdphome
V=$(jq -r .version "$P")
mkdir -p "$tmp/stub"
# each stub answers --version with a version the runtime picker accepts (#127), so no real node or bun is reached
for b in npx bunx node bun; do
  case $b in bun) sv=1.2.0 ;; node) sv=v22.0.0 ;; *) sv=10.0.0 ;; esac
  printf '#!/usr/bin/env bash\nif [ "$1" = --version ]; then echo %s; exit 0; fi\nprintf "%%s\\n" "%s" "$@" > %s/argv\n' "$sv" "$b" "$tmp" > "$tmp/stub/$b"; chmod +x "$tmp/stub/$b"
done
PATH="$tmp/stub:$PATH" FLEET_CDP_RUNTIME=node "$W" mcp --transport stdio 2>"$tmp/err"
eq "not installed, node: mcp falls back to npx" "$(paste -sd' ' "$tmp/argv")" "npx -y -p cdp-toolkit@$V cdp-toolkit --transport stdio"
if grep -q 'not installed' "$tmp/err"; then pass "not installed: a note on stderr"; else fail "not installed: a note on stderr"; fi
PATH="$tmp/stub:$PATH" FLEET_CDP_RUNTIME=bun "$W" cli list_leases --json '{}' 2>/dev/null
eq "not installed, bun: cli falls back to bunx" "$(paste -sd' ' "$tmp/argv")" "bunx --bun -p cdp-toolkit@$V cdp list_leases --json {}"
"$W" path >/dev/null 2>&1; eq "path: exit 1 when not installed" "$?" 1
# installed: mcp/cli run the installed bin with the runtime, no download
d=$FLEET_CDP_HOME/$V/node_modules/cdp-toolkit; mkdir -p "$d/dist"
printf '{"name":"cdp-toolkit","version":"%s","bin":{"cdp-toolkit":"dist/server.js","cdp":"dist/cli.js"}}\n' "$V" > "$d/package.json"
: > "$d/dist/server.js"; : > "$d/dist/cli.js"
eq "path: the installed dir" "$("$W" path)" "$d"
PATH="$tmp/stub:$PATH" FLEET_CDP_RUNTIME=bun "$W" mcp --transport stdio
eq "installed, bun: mcp runs bun <installed server bin>" "$(paste -sd' ' "$tmp/argv")" "bun $d/dist/server.js --transport stdio"
PATH="$tmp/stub:$PATH" FLEET_CDP_RUNTIME=node "$W" cli list_leases
eq "installed, node: cli runs node <installed cdp bin>" "$(paste -sd' ' "$tmp/argv")" "node $d/dist/cli.js list_leases"
eq "install: a second run with the pin installed changes nothing" "$(PATH="$tmp/stub:$PATH" "$W" install | cut -d: -f1)" unchanged
printf '{"name":"cdp-toolkit","version":"0.0.1","bin":{"cdp":"dist/cli.js"}}\n' > "$d/package.json"
"$W" path >/dev/null 2>&1; eq "another version installed counts as not installed" "$?" 1
PATH="$tmp/stub:$PATH" FLEET_CDP_RUNTIME=node "$W" cli x 2>/dev/null
eq "another version installed: cli falls back to the pinned download" "$(head -1 "$tmp/argv")" npx
ln -s "$W" "$tmp/linked"
eq "works through a symlink (bin linked into PATH)" "$("$tmp/linked" version)" "$(jq -r .version "$P")"
"$W" bogus >/dev/null 2>&1; eq "unknown verb: exit 2" "$?" 2
n=$(grep -rlE 'cdp-toolkit@[0-9]' "$SRC" --include='*.json' --include='*.sh' --include='*.md' --include='*.py' 2>/dev/null | grep -v -e '/deps/cdp-toolkit.json$' -e '/test/' -e '/CHANGELOG.md$' | wc -l | tr -d ' ')
eq "no other kit file hard-codes a cdp-toolkit version" "$n" 0
if [ "${FLEET_LIVE_CDP_PIN:-0}" = 1 ]; then
  . "$SRC/test/live_home.sh"; live_home_begin "$tmp"
  v=$(jq -r .version "$P")
  eq "live: registry publish time matches the pin" "$(npm view "cdp-toolkit@$v" "time[$v]" 2>/dev/null | sed 's/\.[0-9]*Z$/Z/')" "$(jq -r .published "$P")"
  eq "live: registry integrity matches the pin" "$(npm view "cdp-toolkit@$v" dist.integrity 2>/dev/null)" "$(jq -r .integrity "$P")"
  repo=$(jq -r '.age_exemption.repository // empty' "$P")
  if [ -n "$repo" ]; then # #375: the exemption's claims, read from the registry
    src=$(curl -fsS -m 30 "https://registry.npmjs.org/-/npm/v1/attestations/cdp-toolkit@$v" | jq -r '.attestations[] | select(.predicateType | test("slsa.dev/provenance")) | .bundle.dsseEnvelope.payload | @base64d | fromjson | .predicate.buildDefinition.externalParameters.workflow.repository')
    eq "live: provenance says it was built from the exemption's repository" "$src" "$repo"
    eq "live: the exempt version has no dependencies to exempt" "$(curl -fsS -m 30 "https://registry.npmjs.org/cdp-toolkit/$v" | jq -r 'select(.version != null) | (.dependencies // {}) + (.optionalDependencies // {}) + (.peerDependencies // {}) | length')" 0
  fi
  live=$tmp/live-home
  FLEET_CDP_HOME=$live perl -e 'alarm 300; exec @ARGV' "$W" install >/dev/null 2>"$tmp/inst.err"; r=$?
  eq "live: install exit 0" "$r" 0
  eq "live: installed package.json is the pin" "$(jq -r .version "$(FLEET_CDP_HOME=$live "$W" path)/package.json" 2>/dev/null)" "$v"
  out=$(FLEET_CDP_HOME=$live PATH="/usr/bin:/bin:$(dirname "$(command -v bun || command -v node)")" perl -e 'alarm 60; exec @ARGV' "$W" cli --help 2>&1)
  case $out in *"not installed"*) fail "live: cli runs the installed copy (no download note)" ;; *) pass "live: cli runs the installed copy (no download note)" ;; esac
  has_cli=$(printf '%s' "$out" | grep -ciE 'usage|cdp' || true)
  if [ "$has_cli" -gt 0 ]; then pass "live: installed cdp --help prints usage"; else fail "live: installed cdp --help prints usage (got: $(printf '%s' "$out" | head -3))"; fi
  live_home_end || fail "a real CLI home changed during the live run (#309)"
fi
[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
