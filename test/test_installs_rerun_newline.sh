#!/usr/bin/env bash
# test_installs_rerun_newline.sh (issue #1051): a setup rerun must not rewrite or back up a file that differs from
# what it would write only by the last newline (Claude Code saves ~/.claude.json without one). Real changes, empty,
# missing and non-JSON files behave as before. Throwaway HOME, stub CLIs, no tmux.
# One PASS/FAIL line per assertion; exits 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-rerunnl.XXXXXX" | sed 's#//#/#g')
tmp=$(cd "$tmp" && pwd -P)
trap 'rc=$?; rm -rf "${tmp:?}"; exit "$rc"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: ${2:0:200})" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3' in: ${2:0:200})" ;; *) pass "$1" ;; esac; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }

unset FLEET_HUMAN FLEET_DECIDE FLEET_ROUTE CODEX_HOME KIRO_HOME FLEET_AGY_HOME XDG_CONFIG_HOME XDG_DATA_HOME \
  XDG_STATE_HOME FLEET_STATE FLEET_PREFIX FLEET_CONFIG_DIR FLEET_RULES_SCOPE CLAUDE_CONFIG_DIR FLEET_CLAUDE_HOME \
  FLEET_CLAUDE_JSON FLEET_RUN_ID FC_RUN_ID TMUX TMUX_PANE

# bytes of $1 as one hex string; its backups; its leftover stage files
hex() { od -An -v -tx1 "$1" | tr -d ' \n'; }
baks() { find "$(dirname "$1")" -maxdepth 1 -name "$(basename "$1").fleet-bak.*" | wc -l | tr -d ' '; }
stages() { find "$(dirname "$1")" -maxdepth 1 -name "$(basename "$1").fleet-tmp.*" | wc -l | tr -d ' '; }
chop() { local t=$1.chop; printf '%s' "$(cat "$1")" > "$t"; cat "$t" > "$1"; rm -f "$t"; }  # drop the last newline
# one helper call in a fresh shell, as an installer makes it
fc() { ( export HOME=$tmp/h; . "$ROOT/install/common.sh"; "$@" ) 2>&1; }

# ---------------------------------------------------------------- the issue's case, through install/claude.sh
stubs=$tmp/stubs; mkdir -p "$stubs"
export STUB_LOG=$tmp/argv.log STUB_STATE=$tmp/stubstate
mkdir -p "$STUB_STATE"; : > "$STUB_LOG"
cp "$ROOT/test/stubs/claude-plugin" "$stubs/claude"
cat > "$stubs/git" <<'STUB'
#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
if [ "${1:-}" = clone ]; then last=""; for a in "$@"; do last=$a; done; mkdir -p "$last/.git"; fi
exit 0
STUB
chmod +x "$stubs"/*
inst() {
  ( export HOME=$1 PATH="$stubs:$PATH" FLEET_CLAUDE_BIN=claude FLEET_CDP_INSTALL=0 FLEET_NO_DESKS=1 \
      FLEET_UI_PAGES=off \
      FLEET_TMUX_SOCKET=rerunnl-$$
    bash "$ROOT/install/claude.sh" </dev/null 2>&1 )
}
h=$tmp/inst; mkdir -p "$h"; cj=$h/.claude.json
out=$(inst "$h"); rc=$?
eq "first install exits 0" "$rc" 0
has "first install wrote ~/.claude.json" "$out" "wrote: plugin install dialogs off"
chop "$cj"; before=$(hex "$cj"); n=$(baks "$cj")
out=$(inst "$h"); rc=$?
eq "rerun exits 0" "$rc" 0
line=$(printf '%s\n' "$out" | grep -F 'plugin install dialogs off')
has "rerun calls ~/.claude.json unchanged" "$line" "unchanged: plugin install dialogs off"
hasnt "rerun prints no wrote line for ~/.claude.json" "$(printf '%s\n' "$out" | grep -F '.claude.json)')" "wrote:"
eq "rerun leaves the bytes of ~/.claude.json" "$(hex "$cj")" "$before"
eq "rerun makes no new backup of ~/.claude.json" "$(baks "$cj")" "$n"

# the Markdown the kit renders stays byte-exact (fleet doctor compares it so); the user's CLAUDE.md does not
md=$h/.config/fleet/AGENTS.fleet.md; um=$h/.claude/CLAUDE.md
chop "$md"; chop "$um"; before=$(hex "$um"); n=$(baks "$um")
out=$(inst "$h")
has "a rerun restores AGENTS.fleet.md" "$out" "wrote: AGENTS.fleet.md"
eq "AGENTS.fleet.md ends in a newline again" "$(tail -c 1 "$md" | wc -l | tr -d ' ')" 1
eq "rerun leaves the bytes of CLAUDE.md" "$(hex "$um")" "$before"
eq "rerun makes no new backup of CLAUDE.md" "$(baks "$um")" "$n"

# ---------------------------------------------------------------- the helpers, one file per case
d=$tmp/cases; mkdir -p "$d" "$tmp/h"
# same <label> <target printf format> <new printf format>: must be left alone
same() {
  local t=$d/same new=$d/new before out
  rm -f "$t" "$t".fleet-bak.*
  printf "$2" > "$t"; printf "$3" > "$new"; before=$(hex "$t")
  out=$(fc fc_commit "$new" "$t" x)
  has "$1: says unchanged" "$out" "unchanged: x"
  eq "$1: bytes kept" "$(hex "$t")" "$before"
  eq "$1: no backup" "$(baks "$t")" 0
  eq "$1: temp file removed" "$([ -e "$new" ] && echo left || echo gone)" gone
}
# differs <label> <target printf format> <new printf format>: must be written, with a backup of the old bytes
differs() {
  local t=$d/diff new=$d/new before want out
  rm -f "$t" "$t".fleet-bak.*
  printf "$2" > "$t"; printf "$3" > "$new"; before=$(hex "$t"); want=$(hex "$new")
  out=$(fc fc_commit "$new" "$t" x)
  has "$1: says wrote" "$out" "wrote: x"
  eq "$1: new bytes" "$(hex "$t")" "$want"
  eq "$1: one backup" "$(baks "$t")" 1
  eq "$1: backup holds the old bytes" "$(hex "$t".fleet-bak.*)" "$before"
  eq "$1: no stage file left" "$(stages "$t")" 0
}
same "target lacks the last newline (JSON)" '{\n"a": 1\n}' '{\n"a": 1\n}\n'
same "new content lacks the last newline" 'a = 1\n' 'a = 1'
# rendered <name>: kit Markdown that lost its last newline is written again
printf '# t' > "$d/AGENTS.fleet.md"; printf '# t\n' > "$d/new"
out=$(fc fc_commit "$d/new" "$d/AGENTS.fleet.md" x)
has "rendered Markdown without the last newline: written" "$out" "wrote: x"
# --dry-run says the same as a real run
printf 'a' > "$d/dry"; printf 'a\n' > "$d/new"
out=$( export HOME=$tmp/h; . "$ROOT/install/common.sh"; FC_DRY=1; fc_commit "$d/new" "$d/dry" x 2>&1 )
has "dry run, newline only: says unchanged" "$out" "unchanged: x"
differs "a real change" '{"a": 1}' '{"a": 2}\n'
differs "a real change, both end in a newline" 'a\n' 'b\n'
differs "one extra blank line" 'a\n\n' 'a\n'
differs "a blank line added" 'a\n' 'a\n\n'
differs "two newlines short" 'a' 'a\n\n'
differs "an empty target" '' '\n'
differs "an empty new file" '\n' ''

# a missing file is still created, with no backup
t=$d/missing; new=$d/new; printf 'a\n' > "$new"
out=$(fc fc_commit "$new" "$t" x)
has "missing target: says wrote" "$out" "wrote: x"
eq "missing target: created" "$(hex "$t")" 610a
eq "missing target: no backup" "$(baks "$t")" 0

# a symlinked target without the newline is left alone and stays a link
printf 'a' > "$d/real"; ln -s "$d/real" "$d/link"; printf 'a\n' > "$new"
out=$(fc fc_commit "$new" "$d/link" x)
has "symlinked target: says unchanged" "$out" "unchanged: x"
eq "symlinked target: still a link, bytes kept" "$([ -L "$d/link" ] && hex "$d/real")" 61

# fc_jq_edit: the same JSON with no newline at the end; then a real change; then files that are not JSON
t=$d/j.json; printf '{\n  "a": 1\n}' > "$t"; before=$(hex "$t")
out=$(fc fc_jq_edit "$t" x '.a = 1')
has "fc_jq_edit, same JSON: says unchanged" "$out" "unchanged: x"
eq "fc_jq_edit, same JSON: bytes kept" "$(hex "$t")" "$before"
eq "fc_jq_edit, same JSON: no backup" "$(baks "$t")" 0
# the same JSON however it is spaced, and a number jq respells
for same_json in '{"a":1,"b":1e-7}' '{\t"a": 1,\t"b": 1e-7}\n'; do
  printf "$same_json" > "$d/s.json"; before=$(hex "$d/s.json")
  out=$(fc fc_jq_edit "$d/s.json" x '.a = 1')
  has "fc_jq_edit [$same_json]: says unchanged" "$out" "unchanged: x"
  eq "fc_jq_edit [$same_json]: bytes kept, no backup" "$(hex "$d/s.json")/$(baks "$d/s.json")" "$before/0"
done
# a new key order is a change: opencode reads permission rules in order
printf '{"a":1,"b":2}\n' > "$d/o.json"
out=$(fc fc_jq_edit "$d/o.json" x '{b, a}')
has "fc_jq_edit, keys reordered: says wrote" "$out" "wrote: x"
out=$(fc fc_jq_edit "$d/none.json" x '.a = 1')
has "fc_jq_edit, missing file: says wrote" "$out" "wrote: x"
eq "fc_jq_edit, missing file: created" "$(jq -c . "$d/none.json")" '{"a":1}'
out=$(fc fc_jq_edit "$t" x '.a = 2')
has "fc_jq_edit, real change: says wrote" "$out" "wrote: x"
eq "fc_jq_edit, real change: new value" "$(jq -r .a "$t")" 2
eq "fc_jq_edit, real change: one backup" "$(baks "$t")" 1
for bad in '{"a": 1,}' '// c\n{}' ''; do
  t=$d/bad.json; rm -f "$t" "$t".fleet-bak.*; printf "$bad" > "$t"; before=$(hex "$t")
  out=$(fc fc_jq_edit "$t" x '.a = 1'); rc=$?
  eq "not plain JSON [$bad]: exits 1" "$rc" 1
  has "not plain JSON [$bad]: says so" "$out" "is not plain JSON"
  eq "not plain JSON [$bad]: bytes kept, no backup" "$(hex "$t")/$(baks "$t")" "$before/0"
done

# fc_gitignore_add: its header must not be glued onto a last line that has no newline
command -v git >/dev/null 2>&1 || { echo "FAIL git is required for this test"; exit 1; }
printf '.fleet/\nfleet-skills/\n' > "$d/lines"
# gi <label> <printf format, or - for no file>
gi() {
  local r=$d/repo f before
  rm -rf "${d:?}/repo"; git init -q "$r"; f=$r/.gitignore
  [ "$2" = - ] || printf "$2" > "$f"
  fc fc_gitignore_add "$r" "$d/lines" >/dev/null
  eq "gitignore, $1: header on its own line" "$(tr -d '\r' < "$f" | grep -c -x '# tmux-agent-fleet-kit (fleet install)')" 1
  eq "gitignore, $1: kit paths ignored" "$(git -C "$r" -c core.excludesFile=/dev/null check-ignore --no-index .fleet/x fleet-skills/x | wc -l | tr -d ' ')" 2
  if [ "$2" != - ] && [ -n "$2" ]; then
    eq "gitignore, $1: the last rule still works" "$(git -C "$r" -c core.excludesFile=/dev/null check-ignore --no-index last.log)" last.log
  fi
  before=$(hex "$f")
  has "gitignore, $1: second run unchanged" "$(fc fc_gitignore_add "$r" "$d/lines")" "unchanged:"
  eq "gitignore, $1: second run keeps the bytes" "$(hex "$f")" "$before"
}
gi "no final newline" 'build/\nlast.log'
gi "final newline" 'build/\nlast.log\n'
gi "empty file" ''
gi "no file" -
gi "CRLF" 'build/\r\nlast.log\r\n'
gi "CRLF, no final newline" 'build/\r\nlast.log'
eq "gitignore, no file: starts at the header" "$(rm -rf "${d:?}/repo"; git init -q "$d/repo"; fc fc_gitignore_add "$d/repo" "$d/lines" >/dev/null; head -1 "$d/repo/.gitignore")" "# tmux-agent-fleet-kit (fleet install)"
# a CRLF file that already has the paths is left alone
printf '.fleet/\r\nfleet-skills/\r\n' > "$d/repo/.gitignore"; before=$(hex "$d/repo/.gitignore")
has "gitignore, CRLF with the paths: unchanged" "$(fc fc_gitignore_add "$d/repo" "$d/lines")" "unchanged:"
eq "gitignore, CRLF with the paths: bytes kept" "$(hex "$d/repo/.gitignore")" "$before"

[ "$fails" = 0 ] || { printf '%s failed\n' "$fails"; exit 1; }
echo "all passed"
