#!/usr/bin/env bash
# Q844 (core + Claude): every lane and desk the kit launches compacts at a configurable token threshold.
#   The reader: fleet roles get compact threshold [--cli C] -> [compact.C] threshold, else [compact] threshold, else
#   175000, Claude 200000 (#700, #1099), and any value above 200000 is capped to 200000 with a warning on stderr. fleet roles check validates
#   both tables (whole tokens, threshold the only key, Claude's 67000 floor).
#   The Claude wiring (issue #603): Claude Code compacts 33000 tokens under CLAUDE_CODE_AUTO_COMPACT_WINDOW, so a
#   claude lane's and desk's script exports that threshold plus 33000 (an --env, a raw window, wins but is capped at
#   233000; codex lanes don't get it), and the real launched process sees it. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset CLAUDE_CODE_AUTO_COMPACT_WINDOW CLAUDE_AUTOCOMPACT_PCT_OVERRIDE
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcompact.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=fleetcompact-$$
export FLEET_TMUX_SESSION=compactsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_CODEX_BIN=$HERE/stubs/codex
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
printf '%s\n' CLAUDE_CODE_AUTO_COMPACT_WINDOW > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
eq() { [ "$1" = "$2" ]; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
FILE=$T/roles.toml
export FLEET_ROLES_FILE=$T/absent-roles.toml
roles() { "$FLEET" roles "$@" 2>/dev/null; }
put() { printf '%b' "$1" > "$FILE"; export FLEET_ROLES_FILE=$FILE; }
nofile() { export FLEET_ROLES_FILE=$T/absent-roles.toml; }
dry() { # CLI flags... NAME MODE [ARG]: the dry-run script in $OUT
  local cli=$1; shift
  OUT=$("$FLEET" launch --dry-run --cli "$cli" --dir "$T" "$@" 2>"$T/err")
}
last_export() { # script-text KEY: the value the script's exports leave for KEY (evaluated by a shell), or <unset>
  printf '%s\n' "$1" | grep '^export ' > "$T/exports.sh"
  bash -c '. "$1" 2>/dev/null; if [ -n "${'"$2"'+x}" ]; then printf %s "${'"$2"'}"; else printf "<unset>"; fi' _ "$T/exports.sh"
}
stubenv() { # wait (bounded) for the stub's env file of lane NAME, then print it
  local i
  for i in $(seq 40); do grep -q "^FLEET_NAME=$1\$" "$FLEET_STATE/stub-claude.env" 2>/dev/null && break; sleep 0.25; done
  cat "$FLEET_STATE/stub-claude.env" 2>/dev/null
}

# ---- 1. the reader
nofile
t "#1099: no file: claude threshold is the kit default 200000" eq "$(roles get compact threshold --cli claude)" 200000
t "no file: source kit" eq "$(roles get compact threshold --cli claude --source)" "$(printf '200000\tkit')"
t "no file: no --cli gives 175000 too" eq "$(roles get compact threshold)" 175000
t "no file: every other CLI's default is 175000 (#700, #1099)" eq "$(for c in claude codex kiro agy opencode; do roles get compact threshold --cli $c; done | tr '\n' ' ')" "200000 175000 175000 175000 175000 "
put '[compact]\nthreshold = 180000\n'
t "global [compact] 180000 reaches claude" eq "$(roles get compact threshold --cli claude --source)" "$(printf '180000\tfile')"
t "global [compact] 180000 reaches codex" eq "$(roles get compact threshold --cli codex)" 180000
put '[compact]\nthreshold = 300000\n'
t "#700: global [compact] 300000 is capped to 200000 for every CLI" eq "$(for c in claude codex kiro agy opencode; do roles get compact threshold --cli $c; done | tr '\n' ' ')" "200000 200000 200000 200000 200000 "
t "#700: the capped value still reports source file" eq "$(roles get compact threshold --cli claude --source)" "$(printf '200000\tfile')"
t "#700: the cap warns on stderr" has "$("$FLEET" roles get compact threshold --cli codex 2>&1 >/dev/null)" "compact threshold 300000 for codex is above the 200000 cap"
t "#700: claude-window of a capped threshold is 233000" eq "$(roles claude-window)" 233000
put '[compact]\nthreshold = 300000\n\n[compact.codex]\nthreshold = 120000\n'
t "[compact.codex] overrides for codex" eq "$(roles get compact threshold --cli codex --source --why)" "$(printf '120000\tfile\t[compact.codex]')"
t "[compact.codex] leaves claude on [compact] (capped to 200000)" eq "$(roles get compact threshold --cli claude --why)" "$(printf '200000\t[compact]')"
put '[compact.claude]\nthreshold = 150000\n'
t "[compact.claude] alone: claude 150000" eq "$(roles get compact threshold --cli claude)" 150000
t "[compact.claude] alone: opencode keeps 175000" eq "$(roles get compact threshold --cli opencode --source)" "$(printf '175000\tkit')"
t "unknown key word refused" bash -c '! "$1" roles get compact limit >/dev/null 2>&1' _ "$FLEET"
t "roles show lists each CLI's threshold" has "$(roles show)" "compact threshold: claude 150000 (file), codex 175000 (kit)"
t "roles show --json carries compact" eq "$(roles show --json | jq -r .compact.claude.value)" 150000
t "#603: claude-window is the claude threshold plus 33000" eq "$(roles claude-window)" 183000
nofile
t "#603: no file: claude-window 233000, the threshold reader 200000" eq "$(roles claude-window) $(roles get compact threshold --cli claude)" "233000 200000"

# ---- 2. fleet roles check
chk() { "$FLEET" roles check 2>&1; }
put '[compact]\nthreshold = 250000\n\n[compact.kiro]\nthreshold = 90000\n'
t "check: valid [compact] and [compact.kiro]" bash -c '"$1" roles check >/dev/null 2>&1' _ "$FLEET"
put '[compact]\nthreshold = "200k"\n'
t "check: a string threshold fails with its line and key" has "$(chk)" ":2: key compact.threshold: a whole number of tokens"
put '[compact]\nlimit = 200000\n'
t "check: an unknown key fails" has "$(chk)" "key compact.limit: unknown key (threshold)"
put '[compact.nosuchcli]\nthreshold = 200000\n'
t "check: an unknown CLI table fails" has "$(chk)" "key [compact.nosuchcli]: unknown table"
put '[compact]\nthreshold = 5000\n'
t "check: below 10000 fails" has "$(chk)" "at least 10000"
put '[compact]\nthreshold = 50000\n'
t "check: a [compact] under Claude's 67000 floor fails and names [compact.claude]" has "$(chk)" "claude needs at least 67000; raise it or add [compact.claude] threshold"
put '[compact]\nthreshold = 50000\n\n[compact.claude]\nthreshold = 100000\n'
t "check: the same with [compact.claude] 100000 passes" bash -c '"$1" roles check >/dev/null 2>&1' _ "$FLEET"
put '[compact.claude]\nthreshold = 66999\n'
t "check: [compact.claude] under 67000 fails" has "$(chk)" "key compact.claude.threshold: claude needs at least 67000; raise it"
put '[compact]\nthreshold = 67000\n'
t "#603: check: a [compact] of 67000 passes (its Claude window is 100000)" bash -c '"$1" roles check >/dev/null 2>&1' _ "$FLEET"
put '[compact]\nthreshold = 300000\n[compact]\nthreshold = 1\n'
t "check: a table twice fails" has "$(chk)" "table defined twice"

# ---- 3. the Claude wiring (dry-run scripts)
nofile
dry claude C1 prompt "$T/prompt.txt"
t "no file: claude lane exports CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000 (compacts at 200000)" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 233000
dry claude D1 desk
t "no file: claude desk exports CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 233000
put '[compact]\nthreshold = 300000\n'
dry claude C2 prompt "$T/prompt.txt"
t "[compact] 300000: claude lane exports 233000 (capped to a 200000 threshold, #700)" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 233000
put '[compact]\nthreshold = 300000\n\n[compact.claude]\nthreshold = 180000\n'
dry claude C3 prompt "$T/prompt.txt"
t "[compact.claude] 180000 wins for a claude lane (exports 213000)" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 213000
dry claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=220000 C4 prompt "$T/prompt.txt"
t "--env CLAUDE_CODE_AUTO_COMPACT_WINDOW wins over roles.toml, as a raw window" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 220000
dry claude --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=400000 C4B prompt "$T/prompt.txt"
t "#700: --env CLAUDE_CODE_AUTO_COMPACT_WINDOW=400000 is capped to 233000" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 233000
t "#700: the capped --env window warns" has "$(cat "$T/err")" "CLAUDE_CODE_AUTO_COMPACT_WINDOW=400000"
put '[compact]\nthreshold = "bad"\n'
dry claude C5 prompt "$T/prompt.txt"
t "a roles.toml that fails check still launches at 200000 (exports 233000)" eq "$(last_export "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW)" 233000
nofile
dry codex X1 prompt "$T/prompt.txt"
t "codex lane: no Claude compact env" hasnt "$OUT" CLAUDE_CODE_AUTO_COMPACT_WINDOW

# ---- 4. the real launched process gets it (stub claude records its env)
put '[compact.claude]\nthreshold = 220000\n'
RC=0; "$FLEET" launch --no-proof --cli claude --dir "$T" R1 prompt "$T/prompt.txt" >/dev/null 2>"$T/err" || RC=$?
t "real launch exits 0" eq "$RC" 0
t "real launch: the claude process has CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000 (220000 capped to 200000, #700)" bash -c 'printf "%s\n" "$1" | grep -qx CLAUDE_CODE_AUTO_COMPACT_WINDOW=233000' _ "$(stubenv R1)"

echo
if [ "$FAILS" = 0 ]; then echo "ALL PASS"; else echo "$FAILS FAIL(S)"; exit 1; fi
