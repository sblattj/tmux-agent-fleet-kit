#!/usr/bin/env bash
# test_cdp_pin.sh: the one cdp-toolkit pin (deps/cdp-toolkit.json) and bin/fleet-cdp-toolkit (issue #79, D5).
# Stub npx records argv; nothing is downloaded. FLEET_LIVE_CDP_PIN=1 also asks the npm registry that the pinned
# version exists with the pinned publish time and integrity.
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
"$W" check >/dev/null; eq "check: the committed pin is old enough now" "$?" 0
FLEET_NOW=$(jq -r .published "$P") "$W" check >/dev/null 2>&1; eq "control: check fails on the publish day" "$?" 1
printf '{"package":"cdp-toolkit","version":"latest","published":"2026-01-01T00:00:00Z","min_age_days":7}\n' > "$tmp/bad.json"
FLEET_CDP_PIN=$tmp/bad.json "$W" spec >/dev/null 2>&1; r=$?
if [ "$r" != 0 ]; then pass "a non x.y.z version (latest) is refused"; else fail "a non x.y.z version (latest) is refused"; fi
mkdir -p "$tmp/stub"; printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > %s/argv\n' "$tmp" > "$tmp/stub/npx"; chmod +x "$tmp/stub/npx"
PATH="$tmp/stub:$PATH" "$W" mcp --transport stdio
eq "mcp execs npx -y <spec> args" "$(paste -sd' ' "$tmp/argv")" "-y cdp-toolkit@$(jq -r .version "$P") --transport stdio"
PATH="$tmp/stub:$PATH" "$W" cli list_leases --json '{}'
eq "cli execs npx -y -p <spec> cdp args" "$(paste -sd' ' "$tmp/argv")" "-y -p cdp-toolkit@$(jq -r .version "$P") cdp list_leases --json {}"
ln -s "$W" "$tmp/linked"
eq "works through a symlink (bin linked into PATH)" "$("$tmp/linked" version)" "$(jq -r .version "$P")"
"$W" bogus >/dev/null 2>&1; eq "unknown verb: exit 2" "$?" 2
n=$(grep -rlE 'cdp-toolkit@[0-9]' "$SRC" --include='*.json' --include='*.sh' --include='*.md' --include='*.py' 2>/dev/null | grep -v -e '/deps/cdp-toolkit.json$' -e '/test/' -e '/CHANGELOG.md$' | wc -l | tr -d ' ')
eq "no other kit file hard-codes a cdp-toolkit version" "$n" 0
if [ "${FLEET_LIVE_CDP_PIN:-0}" = 1 ]; then
  v=$(jq -r .version "$P")
  eq "live: registry publish time matches the pin" "$(npm view "cdp-toolkit@$v" "time[$v]" 2>/dev/null | sed 's/\.[0-9]*Z$/Z/')" "$(jq -r .published "$P")"
  eq "live: registry integrity matches the pin" "$(npm view "cdp-toolkit@$v" dist.integrity 2>/dev/null)" "$(jq -r .integrity "$P")"
fi
[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
