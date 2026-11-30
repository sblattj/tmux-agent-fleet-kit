#!/usr/bin/env bash
# test_claude_md.sh: issue #80. A ~/.claude/CLAUDE.md that is a symlink (into a dotfiles repo) or sits inside a git
# work tree is never written by the install, `fleet rules refresh` or `fleet uninstall`: no write, no backup, a WARN
# naming the repo, the exact import line and a *.local.md. --allow-git-dir writes anyway. A regular file keeps the
# old behavior. Scratch HOME and scratch git repos only.
set -u
SRC=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-claude-md.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
trap 'rm -rf "$tmp"' EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { case $2 in *"$3"*) pass "$1" ;; *) fail "$1 (no '$3' in: $(printf '%s' "$2" | head -5))" ;; esac; }
hasnt() { case $2 in *"$3"*) fail "$1 (found '$3')" ;; *) pass "$1" ;; esac; }
g() { git -C "$1" -c user.name=t -c user.email=t@example.invalid -c commit.gpgsign=false "${@:2}" >/dev/null 2>&1; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required"; exit 1; }
stubs=$tmp/stubs; mkdir -p "$stubs"
cp "$SRC/test/stubs/claude-plugin" "$stubs/claude"; export FLEET_CDP_INSTALL=0
LINE='@~/.config/fleet/AGENTS.fleet.md'
run() { local h=$1 what=$2; shift 2
  HOME=$h XDG_CONFIG_HOME=$h/.config FLEET_STATE=$h/state PATH="$stubs:$PATH" bash "$SRC/install/$what" "$@" 2>&1; }
install() { local h=$1; shift; run "$h" claude.sh --prefix "$h/.local" --no-desks "$@"; }
# fleet doctor's verdict and fix for the CLAUDE.md import
doc() { HOME=$1 XDG_CONFIG_HOME=$1/.config FLEET_STATE=$1/state PATH="$stubs:$PATH" "$SRC/bin/fleet" doctor install --json 2>/dev/null |
  jq -r '[.items[] | select(.kind == "import")][0] | "\(.verdict) \(.fix // "")"'; }
baks() { find "$@" -name '*.fleet-bak.*' 2>/dev/null | wc -l | tr -d ' '; }

# ---- 1. a regular CLAUDE.md: unchanged behavior, one import line inside the markers
h=$tmp/h1; mkdir -p "$h/.claude"; printf '# mine\n' > "$h/.claude/CLAUDE.md"
out=$(install "$h"); eq "regular: install exit 0" "$?" 0
eq "regular: the import line once" "$(grep -cxF "$LINE" "$h/.claude/CLAUDE.md")" 1
eq "regular: the markers once" "$(grep -c 'fleet-rules:begin' "$h/.claude/CLAUDE.md")" 1
eq "regular: the user's text kept" "$(head -1 "$h/.claude/CLAUDE.md")" "# mine"
eq "regular: one backup of the pre-existing file" "$(baks "$h/.claude")" 1
hasnt "regular: no WARN about CLAUDE.md" "$out" "not touching"
eq "regular: doctor says ok" "$(doc "$h" | cut -d' ' -f1)" ok
run "$h" rules.sh uninstall >/dev/null; eq "regular: uninstall takes the import out" "$(grep -c 'fleet-rules' "$h/.claude/CLAUDE.md")" 0

# ---- 2. a symlinked CLAUDE.md into a git-tracked dotfiles repo
h=$tmp/h2; dots=$tmp/dots; mkdir -p "$h/.claude" "$dots/claude"
printf '# dotfiles rules\n@~/.claude/CLAUDE.local.md\n' > "$dots/claude/CLAUDE.md"
g "$dots" init -q -b main; g "$dots" add -A; g "$dots" commit -q -m init
ln -s "$dots/claude/CLAUDE.md" "$h/.claude/CLAUDE.md"
orig=$(cat "$dots/claude/CLAUDE.md")
out=$(install "$h" --dry-run); eq "symlink: --dry-run exit 0" "$?" 0
has "symlink: --dry-run prints the WARN too" "$out" "not touching $h/.claude/CLAUDE.md"
out=$(install "$h"); eq "symlink: install exit 0" "$?" 0
eq "symlink: the repo file is unchanged" "$(cat "$dots/claude/CLAUDE.md")" "$orig"
eq "symlink: still a symlink" "$([ -L "$h/.claude/CLAUDE.md" ] && echo yes)" yes
eq "symlink: the dotfiles repo is clean" "$(git -C "$dots" status --porcelain | wc -l | tr -d ' ')" 0
eq "symlink: no backup in the repo or in ~/.claude" "$(baks "$dots" "$h/.claude")" 0
has "symlink: WARN names the repo" "$out" "inside the git repo $dots"
has "symlink: WARN names the file to edit" "$out" "$dots/claude/CLAUDE.md"
has "symlink: WARN gives the exact line" "$out" "    $LINE"
has "symlink: WARN suggests the *.local.md the file already imports" "$out" "add it to ~/.claude/CLAUDE.local.md, which"
eq "symlink: the rendered rules file is still written (outside the repo)" "$([ -f "$h/.config/fleet/AGENTS.fleet.md" ] && echo yes)" yes
d=$(doc "$h"); has "symlink: doctor says missing" "$d" "missing"; has "symlink: doctor's fix is the line to add, not a reinstall" "$d" "add the line $LINE to $dots/claude/CLAUDE.md"
out=$(run "$h" rules.sh refresh); eq "symlink: fleet rules refresh exit 0" "$?" 0
eq "symlink: refresh leaves the repo file unchanged" "$(cat "$dots/claude/CLAUDE.md")" "$orig"
# the user added the line by hand in their repo: the install says so and still writes nothing
printf '%s\n' "$LINE" >> "$dots/claude/CLAUDE.md"; g "$dots" commit -qam "add fleet import"; orig=$(cat "$dots/claude/CLAUDE.md")
out=$(install "$h"); has "symlink, line added by hand: says it already imports" "$out" "already imports $LINE"
eq "symlink, line added by hand: no write" "$(cat "$dots/claude/CLAUDE.md")" "$orig"
has "symlink, line added by hand: doctor says ok" "$(doc "$h")" "ok "
out=$(run "$h" rules.sh uninstall); eq "symlink: uninstall exit 0" "$?" 0
eq "symlink: uninstall leaves the repo file unchanged" "$(cat "$dots/claude/CLAUDE.md")" "$orig"
has "symlink: uninstall WARN gives the line to remove" "$out" "    $LINE"
# --allow-git-dir: the install writes through the link, with no backup anywhere
g "$dots" reset -q --hard HEAD~1
out=$(install "$h" --allow-git-dir); eq "symlink + --allow-git-dir: exit 0" "$?" 0
eq "symlink + --allow-git-dir: the import is written" "$(grep -cxF "$LINE" "$dots/claude/CLAUDE.md")" 1
eq "symlink + --allow-git-dir: still a symlink" "$([ -L "$h/.claude/CLAUDE.md" ] && echo yes)" yes
eq "symlink + --allow-git-dir: no backup" "$(baks "$dots" "$h/.claude")" 0
run "$h" rules.sh uninstall --allow-git-dir >/dev/null
eq "symlink + --allow-git-dir: uninstall takes it out" "$(grep -c 'fleet-rules' "$dots/claude/CLAUDE.md")" 0

# ---- 2b. a symlink that is not in any repo: still not touched, and the suggestion is a new *.local.md
h=$tmp/h2b; mkdir -p "$h/.claude" "$tmp/plain"; printf '# plain\n' > "$tmp/plain/CLAUDE.md"
ln -s "$tmp/plain/CLAUDE.md" "$h/.claude/CLAUDE.md"
out=$(install "$h"); eq "plain symlink: install exit 0" "$?" 0
eq "plain symlink: unchanged" "$(cat "$tmp/plain/CLAUDE.md")" "# plain"
has "plain symlink: WARN says symlink" "$out" "a symlink to $tmp/plain/CLAUDE.md"
has "plain symlink: suggests a new CLAUDE.local.md" "$out" "@~/.claude/CLAUDE.local.md"

# ---- 3. a regular CLAUDE.md inside a git work tree (~/.claude is itself a repo)
h=$tmp/h3; mkdir -p "$h/.claude"; printf '# tracked\n' > "$h/.claude/CLAUDE.md"
g "$h/.claude" init -q -b main; g "$h/.claude" add -A; g "$h/.claude" commit -q -m init
out=$(install "$h"); r=$?
eq "git tree: install exit 0 (claude skills come from the plugin now, so no skills-dir guard; issue #79)" "$r" 0
eq "git tree: CLAUDE.md unchanged" "$(cat "$h/.claude/CLAUDE.md")" "# tracked"
eq "git tree: the repo is clean (no settings.json written, no skills copied)" "$(git -C "$h/.claude" status --porcelain | wc -l | tr -d ' ')" 0
has "git tree: WARN says the plugin install did not run" "$out" "not running claude plugin install"
# a block that got there earlier (an install before this fix): uninstall leaves it, and says what to remove
printf '# tracked\n<!-- fleet-rules:begin -->\n%s\n<!-- fleet-rules:end -->\n' "$LINE" > "$h/.claude/CLAUDE.md"; g "$h/.claude" commit -qam old
orig=$(cat "$h/.claude/CLAUDE.md")
out=$(run "$h" rules.sh uninstall); eq "git tree: uninstall exit 0" "$?" 0
eq "git tree: uninstall leaves CLAUDE.md" "$(cat "$h/.claude/CLAUDE.md")" "$orig"
has "git tree: uninstall WARN names the repo" "$out" "inside the git repo $h/.claude"
eq "git tree: uninstall makes no backup" "$(baks "$h/.claude")" 0
out=$(run "$h" rules.sh uninstall --dry-run); has "git tree: uninstall --dry-run prints the WARN" "$out" "not touching"
out=$(install "$h" --allow-git-dir); eq "git tree + --allow-git-dir: install exit 0" "$?" 0
eq "git tree + --allow-git-dir: one import line" "$(grep -cxF "$LINE" "$h/.claude/CLAUDE.md")" 1
eq "git tree + --allow-git-dir: no CLAUDE.md backup inside the repo" "$(find "$h/.claude" -maxdepth 1 -name 'CLAUDE.md.fleet-bak.*' | wc -l | tr -d ' ')" 0
run "$h" rules.sh uninstall --allow-git-dir >/dev/null
eq "git tree + --allow-git-dir: uninstall takes it out" "$(cat "$h/.claude/CLAUDE.md")" "# tracked"

[ "$fails" = 0 ] && echo "ALL PASS" || echo "$fails FAIL"
[ "$fails" = 0 ]
