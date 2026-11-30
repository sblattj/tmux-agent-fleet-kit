#!/usr/bin/env bash
# test_backup_once.sh: an install backs each file up ONCE, before its first edit, whatever the clock does.
# install/claude.sh edits ~/.claude.json twice in one run (--trust, then the plugin dialogs). When the run crossed a
# second boundary it used to make two backups, and the second held the first edit, not the untouched file (the
# test_installs flake). A stub `date` makes the clock tick on every call, so the old code fails every time.
# A second stub holds the clock still, for two installs inside one second: each run keeps its own pre-run copy.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-bak.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
REALDATE=$(command -v date)
stubs=$tmp/stubs; mkdir -p "$stubs"
printf '#!/usr/bin/env bash\nexit 0\n' > "$stubs/claude"; chmod +x "$stubs/claude"
# date: +%Y%m%d%H%M%S answers from a counter file (ticking: +1 per call; FLEET_TEST_CLOCK=still: never moves)
cat > "$stubs/date" <<EOF
#!/usr/bin/env bash
if [ "\${1:-}" = "+%Y%m%d%H%M%S" ]; then
  n=\$(cat "$tmp/clock" 2>/dev/null || echo 0)
  [ "\${FLEET_TEST_CLOCK:-tick}" = still ] || echo \$((n + 1)) > "$tmp/clock"
  printf '202601010%05d\n' "\$n"; exit 0
fi
exec "$REALDATE" "\$@"
EOF
chmod +x "$stubs/date"
fixture() { printf '{"numStartups":7,"projects":{}}\n' > "$1/.claude.json"; chmod 600 "$1/.claude.json"; }
inst() { local h=$1; shift; HOME=$h XDG_CONFIG_HOME=$h/.config FLEET_STATE=$h/state PATH="$stubs:$PATH" \
  bash "$SRC/install/claude.sh" --prefix "$h/.local" --no-desks "$@" >"$tmp/out" 2>&1; }
baks() { find "$1" -maxdepth 1 -name '.claude.json.fleet-bak.*' | sort; }

# ---- a ticking clock: one run, two edits of ~/.claude.json
h=$tmp/h1; mkdir -p "$h/proj"; fixture "$h"; orig=$(cat "$h/.claude.json")
inst "$h" --trust "$h/proj"; eq "ticking clock: install exit 0" "$?" 0
eq "ticking clock: the run made two edits (trust and dialogs)" \
  "$(jq -r '[(.projects | to_entries | map(.value.hasTrustDialogAccepted) | any), .lspRecommendationDisabled] | map(tostring) | join(" ")' "$h/.claude.json")" "true true"
eq "ticking clock: ONE backup of ~/.claude.json" "$(baks "$h" | wc -l | tr -d ' ')" 1
eq "ticking clock: the backup is the untouched file" "$(cat "$(baks "$h" | head -1)")" "$orig"
eq "ticking clock: a second unchanged run adds no backup" "$(inst "$h" --trust "$h/proj"; baks "$h" | wc -l | tr -d ' ')" 1

# ---- a clock that never moves: two installs in the same second, the second one changes the file again
h=$tmp/h2; mkdir -p "$h/p1" "$h/p2"; fixture "$h"; orig=$(cat "$h/.claude.json"); echo 0 > "$tmp/clock"
FLEET_TEST_CLOCK=still inst "$h" --trust "$h/p1"; after1=$(cat "$h/.claude.json")
FLEET_TEST_CLOCK=still inst "$h" --trust "$h/p2"
eq "same second: two runs that each change the file make two backups" "$(baks "$h" | wc -l | tr -d ' ')" 2
got=$(for b in $(baks "$h"); do cat "$b"; echo; done)
case $got in *"$orig"*) pass "same second: one backup is the untouched file" ;; *) fail "same second: one backup is the untouched file" ;; esac
case $got in *"$after1"*) pass "same second: the other is the first run's output" ;; *) fail "same second: the other is the first run's output" ;; esac

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
