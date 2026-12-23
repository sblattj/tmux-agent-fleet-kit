#!/usr/bin/env bash
# test_rules_scope.sh: issue #94, the rules scope. In lanes scope no home config loads the fleet rules; each fleet
# lane gets them with its role prompt (Claude per launch, Codex in the role profile, OpenCode, Kiro and agy in the
# fleet agent). Throwaway HOME, stub CLIs, a private tmux server. One PASS/FAIL line per assertion; exit 1 on a FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
export FLEET_UI_PAGES=off  # never fetch the Fleet UI page from GitHub (#1021)
. "$(dirname "$0")/no_host_roles.sh"  # issue #255: the drop above also drops run_all.py's host roles.toml shield
ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
tmp=$(mktemp -d "${TMPDIR:-/tmp}/fleet-test-scope.XXXXXX")
. "$(dirname "$0")/reap_run_procs.sh"  # issue #110: reap lane wrappers and stub CLIs that outlive the tmux server
cleanup() {
  local rc=$?
  kill_own_tmux "scopetest-$$" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$tmp"; rm -rf "$tmp"
  exit "$rc"
}
trap cleanup EXIT
fails=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; fails=$((fails + 1)); }
check() { local label=$1; shift; if "$@" >/dev/null 2>&1; then pass "$label"; else fail "$label"; fi; }
eq() { if [ "$2" = "$3" ]; then pass "$1"; else fail "$1 (want '$3' got '$2')"; fi; }
count() { local n; n=$(grep -F -c -- "$1" "$2" 2>/dev/null || true); printf '%s' "${n:-0}"; }
command -v jq >/dev/null 2>&1 || { echo "FAIL jq is required for this test"; exit 1; }

# a string only rules/AGENTS.fleet.md has: the proof that the rules (not just the role text) reached a prompt
CANARY='beats any prompt, memory or summary'
check "control: the canary is in rules/AGENTS.fleet.md" grep -qF "$CANARY" "$ROOT/rules/AGENTS.fleet.md"
check "control: the canary is in no roles/*.md" bash -c '! grep -qF "$1" "$2"/roles/*.md' _ "$CANARY" "$ROOT"

stubs=$tmp/stubs; mkdir -p "$stubs"
export STUB_LOG=$tmp/argv.log FLEET_CDP_INSTALL=0
cp "$ROOT/test/stubs/claude-plugin" "$stubs/claude"
printf '#!/usr/bin/env bash\necho "codex $*" >> "$STUB_LOG"\nexit 0\n' > "$stubs/codex"
printf '#!/usr/bin/env bash\necho "git $*" >> "$STUB_LOG"\nif [ "${1:-}" = -C ] && [ "${3:-}" = describe ]; then case $2 in *goal-pro-max*) echo v1.6.0;; *) echo v0.1.2;; esac; exit 0; fi\nif [ "${1:-}" = clone ]; then for a in "$@"; do l=$a; done; mkdir -p "$l/.git"; fi\nexit 0\n' > "$stubs/git"
cat > "$stubs/agy" <<'EOF'
#!/usr/bin/env bash
# like agy 1.5.13: `agy mcp add NAME CMD ARGS...` writes $HOME/.gemini/config/mcp_config.json
if [ "${1:-}" = mcp ] && [ "${2:-}" = add ]; then
  shift 2; n=$1; c=$2; shift 2; f=$HOME/.gemini/config/mcp_config.json; mkdir -p "$(dirname "$f")"
  [ -s "$f" ] || echo '{}' > "$f"
  jq --arg n "$n" --arg c "$c" --args '.mcpServers[$n] = {command:$c,args:$ARGS.positional,disabled:false}' "$@" < "$f" > "$f.t" && mv "$f.t" "$f"
fi
exit 0
EOF
chmod +x "$stubs"/*

# run with a scratch HOME; XDG and CLI homes unset so nothing leaks to the real HOME
run() {
  local h=$1; shift
  ( unset CODEX_HOME KIRO_HOME FLEET_AGY_HOME FLEET_AGY_BIN XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME FLEET_STATE \
      FLEET_PREFIX FLEET_RULES_SCOPE
    export HOME="$h" PATH="$stubs:$PATH" FLEET_CLAUDE_BIN=claude FLEET_CODEX_BIN=codex
    export FLEET_TMUX_SOCKET=scopetest-$$ FLEET_TMUX_SESSION=scopesess FLEET_NO_DESKS=1
    "$@" )
}
inst() { local h=$1 s=$2; shift 2; run "$h" bash "$ROOT/install/$s" --prefix "$h/.local" "$@"; }
rules() { local h=$1; shift; run "$h" bash "$ROOT/install/rules.sh" "$@"; }

# ======================================================= install in lanes scope over a global-era home
h=$tmp/home; mkdir -p "$h/.claude" "$h/.codex" "$h/.config/opencode" "$h/.kiro" "$h/.gemini/config"
old='<!-- fleet-rules:begin -->
## Fleet operating rules
old inline rules OLDTEXT
<!-- fleet-rules:end -->'
printf '@~/AGENTS.md\n%s\n\n# mine\nkeep me\n' "$old" > "$h/.claude/CLAUDE.md"
printf 'my codex notes\n' > "$h/.codex/AGENTS.md"
printf '{"instructions":["/elsewhere/mine.md"]}\n' > "$h/.config/opencode/opencode.json"
md=$h/.claude/CLAUDE.md fmd=$h/.config/fleet/AGENTS.fleet.md lanes=$h/.config/fleet/lanes

inst "$h" claude.sh --rules-scope lanes >/dev/null 2>&1; eq "lanes: claude.sh --rules-scope lanes exits 0" "$?" 0
eq "lanes: CLAUDE.md lost the old fleet block" "$(count 'fleet-rules:' "$md")" 0
eq "lanes: CLAUDE.md has no fleet import" "$(count 'AGENTS.fleet.md' "$md")" 0
eq "lanes: CLAUDE.md keeps the user's text" "$(cat "$md")" "$(printf '@~/AGENTS.md\n\n# mine\nkeep me')"
check "lanes: the rendered AGENTS.fleet.md exists (fleet launch reads it)" grep -qF "$CANARY" "$fmd"
check "lanes: rules.env records FLEET_RULES_SCOPE=lanes" grep -qx 'FLEET_RULES_SCOPE=lanes' "$h/.config/fleet/rules.env"
eq "lanes: fleet rules scope prints lanes" "$(rules "$h" scope)" lanes

# the saved scope holds without the flag
inst "$h" claude.sh >/dev/null 2>&1; eq "lanes: a later claude.sh (no flag) exits 0" "$?" 0
eq "lanes: a later claude.sh keeps the saved scope (no import added)" "$(count 'AGENTS.fleet.md' "$md")" 0

inst "$h" codex.sh >/dev/null 2>&1; eq "lanes: codex.sh exits 0" "$?" 0
eq "lanes: codex home AGENTS.md has no fleet block" "$(cat "$h/.codex/AGENTS.md")" "my codex notes"
for r in worker route decide; do
  check "lanes: codex fleet-$r profile parses and its developer_instructions carry the role text and the rules" python3 -c '
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from fleet_role_text import _toml_dev_instructions

def read_profile(path):
    text = Path(path).read_text(encoding="utf-8")
    quotes = "\"\"\""
    prefix, opening, rest = text.partition("developer_instructions = " + quotes)
    _, closing, suffix = rest.rpartition(quotes)
    assert opening and closing, path
    return _toml_dev_instructions(text, path), (prefix, suffix)

installed, installed_other = read_profile(sys.argv[2])
original, original_other = read_profile(sys.argv[3])
assert installed.startswith(original.rstrip("\n")) and sys.argv[4] in installed
# install/codex.sh fills the role guard hook path (issue #672)
assert installed_other == tuple(x.replace("@FLEET_ROOT@", sys.argv[5]) for x in original_other)
' "$ROOT/lib" "$h/.codex/fleet-$r.config.toml" "$ROOT/roles/$r.codex.toml" "$CANARY" "$ROOT"
done
cks=$(cat "$h"/.codex/fleet-*.config.toml | cksum)
inst "$h" codex.sh >/dev/null 2>&1
eq "lanes: a second codex.sh leaves the profiles byte-identical (rules added once)" "$(cat "$h"/.codex/fleet-*.config.toml | cksum)" "$cks"

inst "$h" opencode.sh >/dev/null 2>&1; eq "lanes: opencode.sh exits 0" "$?" 0
oj=$h/.config/opencode/opencode.json
check "lanes: opencode instructions keep only the user's entry" jq -e '.instructions == ["/elsewhere/mine.md"]' "$oj"
check "lanes: opencode fleet-worker prompt points at the rendered lane copy" jq -e --arg p "{file:$lanes/worker.md}" '.agent["fleet-worker"].prompt == $p' "$oj"
check "lanes: the lane copy is roles/worker.md then the rules" python3 -c '
import sys; t = open(sys.argv[1]).read(); assert t.startswith(open(sys.argv[2]).read()) and sys.argv[3] in t' \
  "$lanes/worker.md" "$ROOT/roles/worker.md" "$CANARY"

inst "$h" kiro.sh >/dev/null 2>&1; eq "lanes: kiro.sh exits 0" "$?" 0
check "lanes: no Kiro steering copy" test ! -e "$h/.kiro/steering/AGENTS.fleet.md"
check "lanes: Kiro prompt equals the role, rendered rules and fleet_call text" jq -e \
  --rawfile p "$ROOT/roles/worker.md" --rawfile r "$fmd" --rawfile s "$ROOT/roles/kiro-fleet-call.txt" --rawfile g "$ROOT/roles/kiro-goal-workflow.txt" \
  '.prompt == ($p + "\n" + $r + $s + $g)' "$h/.kiro/agents/fleet-worker.json"

inst "$h" agy.sh >/dev/null 2>&1; eq "lanes: agy.sh exits 0" "$?" 0
check "lanes: no agy global rule" test ! -e "$h/.gemini/config/rules/fleet-rules.md"
check "lanes: agy fleet-worker body carries the rules" grep -qF "$CANARY" "$h/.gemini/config/agents/fleet-worker.md"

# ======================================================= a global-only install: refresh renews role files (#625), uninstall leaves them alone
g=$tmp/ghome; mkdir -p "$g/.claude" "$g/.codex"; : > "$g/.claude/CLAUDE.md"
inst "$g" codex.sh >/dev/null 2>&1; inst "$g" claude.sh >/dev/null 2>&1
printf '# hand edit\n' >> "$g/.codex/fleet-worker.config.toml"; gck=$(cksum < "$g/.codex/fleet-worker.config.toml")
rules "$g" refresh >/dev/null 2>&1; eq "global: refresh exits 0" "$?" 0
# issue #625: refresh (and so fleet update) brings a global role profile back to the kit's text; the hand edit is kept
# in the run's .fleet-bak copy, as an installer rerun does
eq "global: refresh rewrites a hand-edited codex role profile to the kit's" "$(grep -c '# hand edit' "$g/.codex/fleet-worker.config.toml")" 0
eq "global: the hand edit is kept in a .fleet-bak copy" "$(cat "$g"/.codex/fleet-worker.config.toml.fleet-bak.* 2>/dev/null | grep -c '# hand edit')" 1
printf '# hand edit\n' >> "$g/.codex/fleet-worker.config.toml"; gck=$(cksum < "$g/.codex/fleet-worker.config.toml")
check "global: rules.env records global" grep -qx 'FLEET_RULES_SCOPE=global' "$g/.config/fleet/rules.env"
rules "$g" uninstall >/dev/null 2>&1
eq "global: uninstall does not rewrite a codex role profile" "$(cksum < "$g/.codex/fleet-worker.config.toml")" "$gck"

# ======================================================= refresh moves the scope back and forth
# Recreate a pre-#423 Kiro role and check the refresh installs its prompt and server together.
kagent=$h/.kiro/agents/fleet-worker.json
jq --rawfile p "$ROOT/roles/worker.md" 'del(.mcpServers) | .prompt = $p' "$kagent" > "$tmp/legacy-kiro.json"
mv "$tmp/legacy-kiro.json" "$kagent"
rules "$h" refresh --rules-scope global >/dev/null 2>&1; eq "to global: refresh --rules-scope global exits 0" "$?" 0
eq "to global: CLAUDE.md imports the rules once" "$(count '@~/.config/fleet/AGENTS.fleet.md' "$md")" 1
check "to global: codex home block is back" grep -qF "$CANARY" "$h/.codex/AGENTS.md"
check "to global: codex fleet-worker profile is the plain role file again" bash -c 'cmp -s <(sed "s|@FLEET_ROOT@|$1|g" "$2") "$3"' _ "$ROOT" "$ROOT/roles/worker.codex.toml" "$h/.codex/fleet-worker.config.toml"
check "to global: opencode instructions list the rules again" jq -e --arg f "$fmd" '.instructions == ["/elsewhere/mine.md", $f]' "$oj"
check "to global: opencode fleet-worker prompt is roles/worker.md" jq -e --arg p "{file:$ROOT/roles/worker.md}" '.agent["fleet-worker"].prompt == $p' "$oj"
check "to global: the lanes dir is gone" test ! -e "$lanes"
check "to global: Kiro updates the legacy agent with both the exact prompt and its fleet_call server" jq -e \
  --rawfile p "$ROOT/roles/worker.md" --rawfile s "$ROOT/roles/kiro-fleet-call.txt" --rawfile g "$ROOT/roles/kiro-goal-workflow.txt" --arg m "$ROOT/lib/fleet_mesh.py" \
  '.prompt == ($p + $s + $g) and .mcpServers.fleet == {command:"python3",args:[$m,"serve","--kiro"]}' "$kagent"
check "to global: rules.env records global" grep -qx 'FLEET_RULES_SCOPE=global' "$h/.config/fleet/rules.env"

before=$(cat "$md")
rules "$h" refresh --rules-scope lanes --dry-run >/dev/null 2>&1; eq "dry run: refresh --rules-scope lanes --dry-run exits 0" "$?" 0
eq "dry run: CLAUDE.md unchanged" "$(cat "$md")" "$before"
check "dry run: rules.env still global" grep -qx 'FLEET_RULES_SCOPE=global' "$h/.config/fleet/rules.env"

rules "$h" refresh --rules-scope lanes >/dev/null 2>&1; eq "to lanes: refresh --rules-scope lanes exits 0" "$?" 0
eq "to lanes: CLAUDE.md import removed" "$(count 'AGENTS.fleet.md' "$md")" 0
eq "to lanes: codex home block removed" "$(cat "$h/.codex/AGENTS.md")" "my codex notes"
check "to lanes: codex fleet-worker profile carries the rules" grep -qF "$CANARY" "$h/.codex/fleet-worker.config.toml"
check "to lanes: opencode instructions drop the rules" jq -e '.instructions == ["/elsewhere/mine.md"]' "$oj"
check "to lanes: opencode fleet-worker prompt is the lane copy" jq -e --arg p "{file:$lanes/worker.md}" '.agent["fleet-worker"].prompt == $p' "$oj"
check "to lanes: Kiro prompt equals the role, rendered rules and fleet_call text" jq -e \
  --rawfile p "$ROOT/roles/worker.md" --rawfile r "$fmd" --rawfile s "$ROOT/roles/kiro-fleet-call.txt" --rawfile g "$ROOT/roles/kiro-goal-workflow.txt" \
  '.prompt == ($p + "\n" + $r + $s + $g)' "$kagent"
check "to lanes: agy fleet-worker carries the rules" grep -qF "$CANARY" "$h/.gemini/config/agents/fleet-worker.md"
out=$(rules "$h" refresh --rules-scope bogus 2>&1); rc=$?
check "a bad scope fails" test "$rc" != 0
check "a bad scope names the choices" bash -c 'printf "%s" "$1" | grep -q "global or lanes"' _ "$out"

# ======================================================= doctor
dr() { run "$h" python3 "$ROOT/lib/fleet_doctor.py" install --json 2>/dev/null; }
check "doctor (lanes, clean CLAUDE.md): the import row is ok" bash -c 'printf "%s" "$1" | jq -e "[.items[] | select(.kind==\"import\")][0].verdict == \"ok\""' _ "$(dr)"
printf '@~/AGENTS.md\n@~/.config/fleet/AGENTS.fleet.md\n' > "$h/.claude/extra.md"
cp "$md" "$tmp/md.keep"; printf '@%s\n' "$h/.claude/extra.md" >> "$md"
check "doctor (lanes, an imported file one level down still imports the rules): stale" bash -c 'printf "%s" "$1" | jq -e "[.items[] | select(.kind==\"import\")][0].verdict == \"stale\""' _ "$(dr)"
cp "$tmp/md.keep" "$md"

# ======================================================= uninstall takes the rules out of the role prompts too
rules "$h" uninstall >/dev/null 2>&1; eq "uninstall exits 0" "$?" 0
check "uninstall: codex fleet-worker profile is the plain role file" bash -c 'cmp -s <(sed "s|@FLEET_ROOT@|$1|g" "$2") "$3"' _ "$ROOT" "$ROOT/roles/worker.codex.toml" "$h/.codex/fleet-worker.config.toml"
check "uninstall: Kiro prompt equals the role and fleet_call text" jq -e \
  --rawfile p "$ROOT/roles/worker.md" --rawfile s "$ROOT/roles/kiro-fleet-call.txt" --rawfile g "$ROOT/roles/kiro-goal-workflow.txt" '.prompt == ($p + $s + $g)' "$kagent"
check "uninstall: opencode fleet-worker prompt is roles/worker.md" jq -e --arg p "{file:$ROOT/roles/worker.md}" '.agent["fleet-worker"].prompt == $p' "$oj"
check "uninstall: the lanes dir is gone" test ! -e "$lanes"
check "uninstall: rules.env is gone" test ! -e "$h/.config/fleet/rules.env"

# ======================================================= fleet launch: the Claude lane gets the rules (worker and desk)
lh=$tmp/lhome; mkdir -p "$lh/.claude"; : > "$lh/.claude/CLAUDE.md"
rules "$lh" refresh --rules-scope lanes >/dev/null 2>&1; eq "launch: a fresh lanes-scope refresh exits 0" "$?" 0
st=$tmp/lstate; mkdir -p "$st"; printf 'Do the thing.\n' > "$tmp/p.txt"
lrun() {
  run "$lh" env FLEET_STATE="$st" FLEET_DIR="$tmp" FLEET_CLAUDE_BIN="$ROOT/test/stubs/claude" FLEET_CLAUDE_HOME="$tmp/ch" \
    bash "$ROOT/bin/fleet" launch --cli claude --dir "$tmp" "$@"
}
argvof() { local i; for i in $(seq 40); do [ -s "$st/stub-claude.argv" ] && break; sleep 0.25; done; cat "$st/stub-claude.argv" 2>/dev/null; }
promptfile() { printf '%s\n' "$1" | grep -A1 -x -- '--append-system-prompt-file' | tail -1; }

out=$(lrun --dry-run W1 prompt "$tmp/p.txt" 2>&1)
check "launch dry run (lanes): passes launch/W1.role.md" bash -c 'printf "%s" "$1" | grep -q -- "--append-system-prompt-file [^ ]*/launch/W1.role.md"' _ "$out"
check "launch dry run (lanes): writes nothing to launch/" test ! -e "$st/launch/W1.role.md"
# an invalid UTF-8 byte above the scope line: macOS sed stops there in a UTF-8 locale, and the launcher took lanes for
# global. Other seds (GNU) read past the byte, so there the check passes with and without the fix; the NOTE says so.
u8=$(locale -a 2>/dev/null | grep -iE '^(en_US|C)\.utf-?8$' | head -1)
check "launch, invalid byte: this box has a UTF-8 locale" test -n "$u8"
re=$lh/.config/fleet/rules.env; cp "$re" "$tmp/rules.env.keep"
{ printf '# caf\351\n'; cat "$tmp/rules.env.keep"; } > "$re"
[ "$(LC_ALL=$u8 sed -n 's/^FLEET_RULES_SCOPE=//p' "$re" 2>/dev/null)" != lanes ] || echo "NOTE this sed reads past an invalid byte: the next check can't fail here"
out=$(LC_ALL=$u8 lrun --dry-run W1 prompt "$tmp/p.txt" 2>&1)
check "launch dry run (lanes, invalid byte above the scope): passes launch/W1.role.md" bash -c 'printf "%s" "$1" | grep -q -- "--append-system-prompt-file [^ ]*/launch/W1.role.md"' _ "$out"
cp "$tmp/rules.env.keep" "$re"
rm -f "$st/stub-claude.argv"; lrun --no-proof W1 prompt "$tmp/p.txt" >/dev/null 2>&1
pf=$(promptfile "$(argvof)")
eq "worker launch (lanes): exactly one --append-system-prompt-file" "$(argvof | grep -cx -- '--append-system-prompt-file')" 1
eq "worker launch (lanes): the prompt file is launch/W1.role.md" "$pf" "$st/launch/W1.role.md"
check "worker launch (lanes): the prompt file is roles/worker.md then the rules" python3 -c '
import sys; t = open(sys.argv[1]).read(); assert t.startswith(open(sys.argv[2]).read()) and sys.argv[3] in t' "$pf" "$ROOT/roles/worker.md" "$CANARY"
rm -f "$st/stub-claude.argv"; lrun --no-proof --role decide DSK desk >/dev/null 2>&1
pf=$(promptfile "$(argvof)")
check "desk launch (lanes): the prompt file is roles/decide.md then the rules" python3 -c '
import sys; t = open(sys.argv[1]).read(); assert t.startswith(open(sys.argv[2]).read()) and sys.argv[3] in t' "$pf" "$ROOT/roles/decide.md" "$CANARY"

rm -f "$st/stub-claude.argv" "$st/launch/W1.role.md"; lrun --no-proof R1 resume 00000000-0000-4000-8000-0000000000a1 > "$tmp/resume.out" 2>&1
pf=$(promptfile "$(argvof)")
eq "resume (lanes): the prompt file is launch/R1.role.md" "$pf" "$st/launch/R1.role.md"
check "resume (lanes): built with the rules" grep -qF "$CANARY" "$st/launch/R1.role.md"

# control: global scope passes roles/<role>.md untouched
rules "$lh" refresh --rules-scope global >/dev/null 2>&1
out=$(lrun --dry-run W2 prompt "$tmp/p.txt" 2>&1)
check "launch dry run (global): passes roles/worker.md, no launch copy" bash -c 'printf "%s" "$1" | grep -q -- "--append-system-prompt-file [^ ]*/roles/worker.md"' _ "$out"
# missing rendered file in lanes scope: a warning, and the role file alone
rules "$lh" refresh --rules-scope lanes >/dev/null 2>&1; rm -f "$lh/.config/fleet/AGENTS.fleet.md"
out=$(lrun --dry-run W3 prompt "$tmp/p.txt" 2>&1)
check "launch (lanes, rendered file missing): warns with the fix" bash -c 'printf "%s" "$1" | grep -q "fleet rules refresh --rules-scope lanes"' _ "$out"
check "launch (lanes, rendered file missing): falls back to roles/worker.md" bash -c 'printf "%s" "$1" | grep -q -- "--append-system-prompt-file [^ ]*/roles/worker.md"' _ "$out"

echo "---"
if [ $fails -gt 0 ]; then echo "FAIL test_rules_scope.sh: $fails failing assertion(s)"; exit 1; fi
echo "PASS test_rules_scope.sh: all assertions"
