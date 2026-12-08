#!/usr/bin/env bash
# test_update_claude_install.sh: a Claude Code fleet goes from an old release through v0.74.0 to 1.0 with `fleet update`.
# What must be the same afterwards: the three names, rules.env lines that are not ours, the links, the user's own
# settings, hooks and local plugin. Both rules scopes. Scratch HOME, local bare origin, stub claude, own tmux socket.
# Then a rules.env line that 1.0 refuses: an updater from before v0.74.0 moves the code first, so the migration must still
# finish; v0.74.0 checks first and must change nothing.
# OLD_REF / MID_REF: the releases to start from and to go through (default v0.70.1 and ae4dd94, the v0.74.0 commit);
# without that history (a shallow clone) this tree stands in for them. The refused-line cases need the real v0.73.1
# (LEGACY_REF) and MID_REF: without them they fail. One PASS/FAIL line per assertion; exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
. "$(dirname "$0")/reap_run_procs.sh"
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
BASH_BIN=${BASH_BIN:-$(command -v bash)}
OLD_REF=${OLD_REF:-v0.70.1} MID_REF=${MID_REF:-ae4dd94e} LEGACY_REF=${LEGACY_REF:-v0.73.1}
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-upclaude.XXXXXX"); tmp=$(cd "$tmp" && pwd -P)
SOCK=upclaude-$$
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$tmp"; rm -rf "${tmp:?}"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
has() { if grep -qF -- "$2" "$3" 2>/dev/null; then pass "$1"; else fail "$1 (no '$2' in $3)"; fi; }

stubs=$tmp/stubs; mkdir -p "$stubs"; cp "$ROOT/test/stubs/claude-plugin" "$stubs/claude"; chmod +x "$stubs/claude"
g() { env -i HOME="$tmp" PATH="$PATH" GIT_CONFIG_NOSYSTEM=1 GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid \
  GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid git "$@"; }

# one linear history with the three releases; each install gets its own origin, so a release appears when we push it
src=$tmp/src; mkdir -p "$src"; g -C "$src" init -q -b main
release() {
  local ref=$1 ver=$2
  find "$src" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
  if [ "$ref" != tree ] && git -C "$ROOT" rev-parse -q --verify "$ref^{commit}" >/dev/null 2>&1; then
    git -C "$ROOT" archive "$ref" | tar -xf - -C "$src"; echo "fixture: v$ver is $ref"
  else
    (cd "$ROOT" && tar --exclude .git --exclude __pycache__ -cf - .) | tar -xf - -C "$src"
    [ "$ver" = 1.0.0 ] || rm -f "$src/lib/fleet_update_migration.py"
    echo "fixture: v$ver is this tree"
  fi
  printf '%s\n' "$ver" > "$src/VERSION"
  g -C "$src" add -A; g -C "$src" commit -q -m "v$ver"; g -C "$src" tag -a "v$ver" -m "v$ver"
}
release "$OLD_REF" 0.70.1; release "$LEGACY_REF" 0.73.1; release "$MID_REF" 0.74.0; release tree 1.0.0

# run <home> <command...>: one command as a user of that scratch fleet, from an empty environment; NAMES adds variables
NAMES=()
run() {
  local h=$1; shift
  env -i HOME="$h" PATH="$stubs:$h/.local/bin:$PATH" TMPDIR="$h/tmp" FLEET_NO_DESKS=1 FLEET_CDP_INSTALL=0 \
    FLEET_TMUX_SOCKET="$SOCK" GIT_CONFIG_NOSYSTEM=1 FLEET_UPDATE_TIMEOUT=30 ${NAMES[@]+"${NAMES[@]}"} "$@" > "$h/out" 2>&1
}
shown() { sed -n 's/^Placeholders: \(.*\) is the person who answers calls, \(.*\) is the decisions desk session, \(.*\) is the routing desk session\..*/\1|\2|\3/p' "$1" | head -1; }
links() { (cd "$1/.local/bin" && for l in *; do printf '%s -> %s\n' "$l" "$(readlink "$l")"; done); }
doctor_names() {
  env -i HOME="$1" PATH="$PATH" python3 -B -c '
import sys; sys.path.insert(0, sys.argv[1]); import fleet_doctor as d
v = d.rules_values(sys.argv[2])
sys.stdout.buffer.write("|".join((v["FLEET_HUMAN"], v["FLEET_DECIDE"], v["FLEET_ROUTE"])).encode("utf-8", "surrogateescape"))' "$ROOT/lib" "$1/.config/fleet"
}

case_() {  # case_ <label> <scope> <human> <decide> <route>
  local l=$1 scope=$2 want="$3|$4|$5" h=$tmp/$1 v
  local md=$h/.config/fleet/AGENTS.fleet.md env=$h/.config/fleet/rules.env
  mkdir -p "$h/tmp" "$h/.claude/plugins/mine" "$h/.local/state/fleet"
  g init -q --bare -b main "$h/origin.git"; g -C "$src" push -q "$h/origin.git" v0.70.1^{commit}:refs/heads/main v0.70.1
  g clone -q "$h/origin.git" "$h/kit"
  # the user's own things, there before the kit
  printf '{"zeta":1,"hooks":{"Stop":[{"hooks":[{"type":"command","command":"~/mine/stop.sh"}]}]},"enabledPlugins":{"mine@local":true},"extraKnownMarketplaces":{"local":{"source":{"source":"directory","path":"%s"}}},"alpha":[3,1,2]}\n' "$h/.claude/plugins/mine" > "$h/.claude/settings.json"
  printf '{"projects":{"/x":{"k":1}},"mcpServers":{"mine":{"command":"mine"}}}\n' > "$h/.claude.json"
  printf '# My rules\n\nkeep me\n' > "$h/.claude/CLAUDE.md"; printf 'local plugin 9.9.9\n' > "$h/.claude/plugins/mine/plugin.txt"
  NAMES=("FLEET_HUMAN=$3" "FLEET_DECIDE=$4" "FLEET_ROUTE=$5" "FLEET_RULES_SCOPE=$scope")
  run "$h" "$BASH_BIN" "$h/kit/install/claude.sh"; eq "$l: installed at v0.70.1" "$?" 0
  NAMES=()
  eq "$l: v0.70.1 shows the names" "$(shown "$md")" "$want"
  printf 'SSL_CERT_FILE=/x/ca.pem\n' > "$h/.config/fleet/env"
  mkdir -p "$h/.config/fleet/lanes"; printf 'my worker rules\n' > "$h/.config/fleet/lanes/worker.md"
  cp "$h/.claude/settings.json" "$h/settings.before"; cp "$h/.claude.json" "$h/claude.before"; cp "$h/.claude/CLAUDE.md" "$h/md.before"
  links "$h" > "$h/links.before"
  for v in 0.74.0 1.0.0; do
    # v0.74.0 and older rewrite rules.env whole on every update, so these lines go in just before the step to 1.0
    [ "$v" = 0.74.0 ] || printf '# my note\nFLEET_CLIS="claude codex"\n' >> "$env"
    g -C "$src" push -q "$h/origin.git" "v$v^{commit}:refs/heads/main" "v$v"
    run "$h" "$h/.local/bin/fleet" update; eq "$l: fleet update to v$v exits 0" "$?" 0
    has "$l: it says updated" "-> v$v" "$h/out"
    if grep -q WARN "$h/out"; then fail "$l: no warning at v$v ($(grep WARN "$h/out" | head -2))"; else pass "$l: no warning at v$v"; fi
    check "$l at v$v" "$h" "$want" "$scope" "$v"
  done
  run "$h" "$BASH_BIN" "$h/kit/install/claude.sh"; eq "$l: the installer rerun at v1.0.0 exits 0" "$?" 0
  check "$l after an installer rerun" "$h" "$want" "$scope" 1.0.0
  cp "$env" "$h/env.before"; run "$h" "$BASH_BIN" "$h/kit/install/rules.sh" refresh
  eq "$l: another refresh changes nothing in rules.env" "$(cat "$env")" "$(cat "$h/env.before")"
  NAMES=("FLEET_DECIDE=NEWDESK"); run "$h" "$BASH_BIN" "$h/kit/install/claude.sh"; NAMES=()
  eq "$l: one name from the environment changes only that name" "$(shown "$md")" "$3|NEWDESK|$5"
  # an undo goes back to a kit that runs rules.env as shell: it must see the same names
  # shellcheck disable=SC2016
  eq "$l: an older kit that sources rules.env gets the names" "$(env -i "$BASH_BIN" -c '. "$1"; printf "%s|%s|%s" "$FLEET_HUMAN" "$FLEET_DECIDE" "$FLEET_ROUTE"' _ "$env")" "$3|NEWDESK|$5"
}
check() {
  local l=$1 h=$2 want=$3 scope=$4 env=$2/.config/fleet/rules.env
  eq "$l: the rules show the same names" "$(shown "$h/.config/fleet/AGENTS.fleet.md")" "$want"
  [ "$5" != 1.0.0 ] || eq "$l: fleet doctor reads the same names" "$(doctor_names "$h" 2>&1 | tail -1)" "$want"
  has "$l: scope kept" "FLEET_RULES_SCOPE=$scope" "$env"
  if [ "$5" = 1.0.0 ]; then
    has "$l: the user's FLEET_CLIS line kept" 'FLEET_CLIS="claude codex"' "$env"
    has "$l: the user's comment in rules.env kept" '# my note' "$env"
  fi
  eq "$l: links" "$(links "$h")" "$(cat "$h/links.before")"
  eq "$l: settings.json (hooks, local plugin, order)" "$(cat "$h/.claude/settings.json")" "$(cat "$h/settings.before")"
  eq "$l: .claude.json" "$(cat "$h/.claude.json")" "$(cat "$h/claude.before")"
  eq "$l: CLAUDE.md" "$(cat "$h/.claude/CLAUDE.md")" "$(cat "$h/md.before")"
  eq "$l: the local plugin's files" "$(cat "$h/.claude/plugins/mine/plugin.txt")" "local plugin 9.9.9"
  eq "$l: ~/.config/fleet/env" "$(cat "$h/.config/fleet/env")" "SSL_CERT_FILE=/x/ca.pem"
  eq "$l: the user's file in lanes/" "$(cat "$h/.config/fleet/lanes/worker.md" 2>/dev/null)" "my worker rules"
}

case_ plain global Ann DESKX ROUTEX
case_ awkward global 'José "Q" O'\''Neil $HOME `id` \ & | x' 'DESK TWO' 'ROUTE$1'
case_ lanes lanes 'José' DESKX ROUTEX

# refused_ <from version> <ref>: rules.env has FLEET_HUMAN=$USER, which only a shell can read, and watch.json an old setting
refused_() {
  local l="refused line from v$1" h=$tmp/refused-$1 old
  local env=$h/.config/fleet/rules.env md=$h/.config/fleet/AGENTS.fleet.md watch=$h/.local/state/fleet/watch.json
  git -C "$ROOT" rev-parse -q --verify "$2^{commit}" >/dev/null 2>&1 || { fail "$l: needs the real release $2 (fetch the tags)"; return; }
  mkdir -p "$h/tmp" "$h/.claude" "$h/.local/state/fleet"
  g init -q --bare -b main "$h/origin.git"; g -C "$src" push -q "$h/origin.git" "v$1^{commit}:refs/heads/main" "v$1"
  g clone -q "$h/origin.git" "$h/kit"
  NAMES=(FLEET_HUMAN=Ann FLEET_DECIDE=DESKX FLEET_ROUTE=ROUTEX); run "$h" "$BASH_BIN" "$h/kit/install/claude.sh"; eq "$l: installed" "$?" 0
  NAMES=(USER=user)
  # shellcheck disable=SC2016
  { echo 'FLEET_HUMAN=$USER'; sed 1d "$env"; } > "$h/env.new"; cat "$h/env.new" > "$env"
  echo '{"prSweep":{}}' > "$watch"; echo '{}' > "${watch%/*}/roster.json"; cp "$md" "$h/md.before"
  old=$(g -C "$h/kit" rev-parse HEAD)
  g -C "$src" push -q "$h/origin.git" "v1.0.0^{commit}:refs/heads/main" v1.0.0
  run "$h" "$h/.local/bin/fleet" update; echo "$?" > "$h/rc"; cp "$h/out" "$h/update.out"
  has "$l: the update names the line" "$env line 1 has an unescaped \$" "$h/update.out"
  eq "$l: rules.env is as it was" "$(cat "$env")" "$(cat "$h/env.new")"
  eq "$l: the rules are as they were" "$(cat "$md")" "$(cat "$h/md.before")"
  if [ "$1" = 0.74.0 ]; then
    if [ "$(cat "$h/rc")" != 0 ]; then pass "$l: the update fails"; else fail "$l: the update fails (rc 0)"; fi
    eq "$l: the code did not move" "$(g -C "$h/kit" rev-parse HEAD)" "$old"
    eq "$l: the old setting is as it was" "$(cat "$watch")" '{"prSweep":{}}'
    sed 's/^FLEET_HUMAN=.*/FLEET_HUMAN=Ann/' "$h/env.new" > "$env"
    run "$h" "$h/.local/bin/fleet" update; eq "$l: with the line corrected, fleet update exits 0" "$?" 0
  else
    has "$l: the update names the one command that is left" "rerun: fleet rules refresh" "$h/update.out"
    run "$h" "$h/.local/bin/fleet" update --check; cp "$h/out" "$h/check.out"
    if grep -qi 'pending' "$h/check.out"; then fail "$l: the migration is finished ($(grep -i pending "$h/check.out" | head -1))"; else pass "$l: the migration is finished"; fi
    sed 's/^FLEET_HUMAN=.*/FLEET_HUMAN=Ann/' "$h/env.new" > "$env"
    run "$h" "$h/.local/bin/fleet" rules refresh; eq "$l: with the line corrected, that command exits 0" "$?" 0
    if grep -qi 'pending' "$h/out"; then fail "$l: nothing is left to do ($(grep -i pending "$h/out" | head -1))"; else pass "$l: nothing is left to do"; fi
  fi
  eq "$l: the kit is 1.0" "$(cat "$h/kit/VERSION")" 1.0.0
  has "$l: the rules are 1.0" "AGENTS.fleet.md v1.0.0" "$md"
  eq "$l: the names are right" "$(shown "$md")" "Ann|DESKX|ROUTEX"
  has "$l: the old setting was migrated" '"lanes"' "$watch"
  has "$l: the migration's journal is complete" '"phase": "complete"' "$h/.local/state/fleet/migration-1.0/journal.json"
  NAMES=()
}
refused_ 0.73.1 "$LEGACY_REF"
refused_ 0.74.0 "$MID_REF"

# rules.env is data: a command in it is refused before anything is written, and never runs
for s in claude.sh 'rules.sh refresh'; do
  h=$tmp/data; rm -rf "${tmp:?}/data"; mkdir -p "$h/tmp" "$h/.config/fleet"; printf '# My rules\n' > "$h/.config/fleet/AGENTS.fleet.md"
  # shellcheck disable=SC2016
  printf 'FLEET_HUMAN=$(touch %s/ran)\n' "$h" > "$h/.config/fleet/rules.env"
  # shellcheck disable=SC2086
  run "$h" "$BASH_BIN" "$ROOT"/install/$s; eq "$s: a command in rules.env is refused" "$?" 1
  has "$s: the refusal names the file and line" "$h/.config/fleet/rules.env line 1" "$h/out"
  eq "$s: it never ran and nothing was written" "$(cd "$h" && find . -type f ! -name out | sort | tr '\n' ' ')" "./.config/fleet/AGENTS.fleet.md ./.config/fleet/rules.env "
done

[ "$fails" = 0 ] && echo "all passed" || { echo "$fails failed"; exit 1; }
