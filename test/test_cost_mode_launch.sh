#!/usr/bin/env bash
# Issue #147 (launcher half): cost mode reaches fleet launch and fleet ls.
#   modelSource and idleParked in the roster row; a worker goal's complexity picks the model; CLAUDE_CODE_DISABLE_ARTIFACT
#   in a claude lane's script (an --env wins); the spend guard (--yes) on an explicit launch, not on relaunches;
#   the fleet ls footer. Dry runs show the script; --no-proof launches check the roster. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES CLAUDE_CODE_DISABLE_ARTIFACT
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
GOALBIN=$HERE/../bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcost.XXXXXX")
export FLEET_TMUX_SOCKET=fleetcost-$$
export FLEET_TMUX_SESSION=costsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_CODEX_BIN=$HERE/stubs/codex
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
export FLEET_COST_NOW=2026-06-01T12:00:00Z
export FLEET_COST_MODE_PARTS=all  # issue #267: these checks are about the model part, which only an explicit set turns on
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
printf '%s\n' CLAUDE_CODE_DISABLE_ARTIFACT > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
eq() { [ "$1" = "$2" ]; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"
NOFILE=$T/absent-roles.toml
FILE=$T/roles.toml
export FLEET_ROLES_FILE=$NOFILE
ROSTER=$FLEET_STATE/roster.json
row() { jq -r --arg n "$1" --arg k "$2" '.[$n] | if has($k) then (.[$k] | tostring) else "<absent>" end' "$ROSTER" 2>/dev/null; }
# dry CLI flags... NAME MODE ARG: stdout in $OUT, stderr in $ERR
dry() {
  local cli=$1; shift
  OUT=$("$FLEET" launch --dry-run --cli "$cli" --dir "$T" "$@" 2>"$T/err"); ERR=$(cat "$T/err")
}
# real CLI flags... NAME MODE ARG: a --no-proof launch; stdout in $OUT, stderr in $ERR, exit in $RC
real() {
  local cli=$1; shift
  RC=0
  OUT=$("$FLEET" launch --no-proof --cli "$cli" --dir "$T" "$@" 2>"$T/err") || RC=$?
  ERR=$(cat "$T/err")
}
killpane() { tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$(row "$1" pane)" >/dev/null 2>&1 || true; }
stubenv() { # wait for the stub's env file of lane NAME, then print it
  local i
  for i in $(seq 40); do grep -q "^FLEET_NAME=$1\$" "$FLEET_STATE/stub-claude.env" 2>/dev/null && break; sleep 0.25; done
  cat "$FLEET_STATE/stub-claude.env" 2>/dev/null
}
last_export() { # script-text KEY: the value the script's exports leave for KEY (evaluated by a shell), or <unset>
  printf '%s\n' "$1" | grep '^export ' > "$T/exports.sh"
  bash -c '. "$1" 2>/dev/null; if [ -n "${'"$2"'+x}" ]; then printf %s "${'"$2"'}"; else printf "<unset>"; fi' _ "$T/exports.sh"
}

# ---- 1. modelSource and idleParked (real launches; the dry run never writes the roster)
real claude W1 prompt "$T/prompt.txt"
t "no file, mode off: model stays opus" eq "$(row W1 model)" opus
t "no file, mode off: modelSource kit" eq "$(row W1 modelSource)" kit
t "launch writes idleParked false" eq "$(row W1 idleParked)" false
real claude --model haiku W2 prompt "$T/prompt.txt"
t "--model haiku: model haiku" eq "$(row W2 model)" haiku
t "--model haiku: modelSource flag" eq "$(row W2 modelSource)" flag
printf '[model]\nworker = "sonnet"\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
real claude W3 prompt "$T/prompt.txt"
t "file [model] worker: model sonnet" eq "$(row W3 model)" sonnet
t "file [model] worker: modelSource file" eq "$(row W3 modelSource)" file
export FLEET_ROLES_FILE=$NOFILE
FLEET_COST_MODE=on real claude --role route R1 prompt "$T/prompt.txt"
t "mode on, no file: route gets sonnet" eq "$(row R1 model)" sonnet
t "mode on, no file: modelSource cost-mode" eq "$(row R1 modelSource)" cost-mode
real codex C1 prompt "$T/prompt.txt"
t "codex, no model: modelSource kit" eq "$(row C1 modelSource)" kit
REALPY=$(command -v python3)
mkdir -p "$T/shim"
cat > "$T/shim/python3" <<SHIM
#!/usr/bin/env bash
case " \$* " in *fleet_roles.py\ get\ model\ *) exit 3 ;; esac
exec "$REALPY" "\$@"
SHIM
chmod +x "$T/shim/python3"
PATH="$T/shim:$PATH" real claude W4 prompt "$T/prompt.txt"
t "lookup fails: the opus fallback" eq "$(row W4 model)" opus
t "lookup fails: the opus fallback counts as kit" eq "$(row W4 modelSource)" kit
# a relaunch (resume, as fleet reopen and desks up do) passes the row's model as --model: the row's source is kept
SID=$(row R1 session_id)
killpane R1
real claude --model sonnet --role route R1 resume "$SID"
t "resume with the row's model: launch succeeded" eq "$RC" 0
t "resume with the row's model: modelSource cost-mode is kept" eq "$(row R1 modelSource)" cost-mode
killpane R1
FLEET_COST_MODE=on real claude --role route R1 resume "$SID"
t "plain resume with cost mode on: modelSource cost-mode" eq "$(row R1 modelSource)" cost-mode
killpane R1
real claude --model haiku --role route R1 resume "$SID"
t "resume with another --model: modelSource flag" eq "$(row R1 modelSource)" flag

# ---- 2. worker complexity under the mode
mkgoal() { # file [complexity-json]: a goal file and its condition in $T/cond-<base>.txt
  "$GOALBIN" new "$1" --goal "ship the widget" >/dev/null
  if [ -n "${2:-}" ]; then jq ". + {complexity: $2}" "$1" > "$1.tmp" && mv "$1.tmp" "$1"; fi
  "$GOALBIN" condition "$1" > "$T/cond-$(basename "$1").txt"
}
mkgoal "$T/g3.json" 3
mkgoal "$T/g4.json" 4
mkgoal "$T/g5.json" 5
mkgoal "$T/g9.json" 9
mkgoal "$T/gnone.json"
NOTE4='note: goal has no complexity; cost mode picks sonnet (set complexity 1-10 for opus at >= 4)'
export FLEET_COST_MODE=on
dry claude G4 goal "$T/cond-g4.json.txt"
t "mode on, complexity 4 (>= kit 4): opus" has "$OUT" '--model opus'
t "mode on, complexity 4: no note" hasnt "$ERR" 'note: goal has no complexity'
dry claude G3 goal "$T/cond-g3.json.txt"
t "mode on, complexity 3: sonnet" has "$OUT" '--model sonnet'
dry claude GN goal "$T/cond-gnone.json.txt"
t "mode on, no complexity: sonnet" has "$OUT" '--model sonnet'
t "mode on, no complexity: the note line, exactly" bash -c 'printf "%s\n" "$1" | grep -qxF -- "$2"' _ "$ERR" "$NOTE4"
t "mode on, no complexity: one note line" eq "$(printf '%s\n' "$ERR" | grep -c 'note: goal has no complexity')" 1
dry claude W5 prompt "$T/prompt.txt"
t "mode on, prompt-mode worker: no goal, no note" hasnt "$ERR" 'note: goal has no complexity'
printf 'cost_worker_top_model_min_complexity = 6\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
dry claude G5 goal "$T/cond-g5.json.txt"
t "threshold 6, complexity 5: sonnet" has "$OUT" '--model sonnet'
dry claude GN goal "$T/cond-gnone.json.txt"
t "threshold 6: the note names 6" has "$ERR" 'for opus at >= 6)'
printf '[model]\nworker = "haiku"\n' > "$FILE"
dry claude GN goal "$T/cond-gnone.json.txt"
t "file [model] worker beats the preset" has "$OUT" '--model haiku'
t "file [model] worker: no note (the file decided)" hasnt "$ERR" 'note: goal has no complexity'
export FLEET_ROLES_FILE=$NOFILE
real claude G9 goal "$T/cond-g9.json.txt"
t "real goal launch, complexity 9: model opus" eq "$(row G9 model)" opus
t "real goal launch, complexity 9: modelSource cost-mode" eq "$(row G9 modelSource)" cost-mode
G9PATH=$(sed -n 's|^/goal Work the living goal file \(/[^ ]*\.json\)\. Read it.*|\1|p' "$T/cond-g9.json.txt" | head -1)
t "the condition names the goal file (control)" test -f "$G9PATH"
t "real goal launch: the roster keeps goalFile" eq "$(row G9 goalFile)" "$G9PATH"
SID=$(row G9 session_id); killpane G9
dry claude G9 resume "$SID"
t "mode on, a worker's resume with no --model (fleet reopen): its goal's complexity still gets opus" has "$OUT" '--model opus'
real claude G9 resume "$SID"
t "that resume: modelSource cost-mode" eq "$(row G9 modelSource)" cost-mode
t "that resume: goalFile kept" eq "$(row G9 goalFile)" "$G9PATH"
dry claude W1 resume "$(row W1 session_id)"
t "mode on, resume of a worker with no goalFile: sonnet (control)" has "$OUT" '--model sonnet'
t "mode on, a resume prints no complexity note" hasnt "$ERR" 'note: goal has no complexity'
printf '[model]\nworker = \n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
dry claude --model haiku W8 prompt "$T/prompt.txt"
t "explicit --model with a broken roles.toml: effort lookup warns" has "$ERR" 'roles.toml'
t "explicit --model wins even with a broken roles.toml" has "$OUT" '--model haiku'
# issue #715: the lookup's warning survives a later launcher stderr line when stderr is a FILE (dry sends it to $T/err).
# 2>/dev/stderr reopened that file at offset 0 on Linux, so the next line wrote over it. A stub node on PATH (no node
# line) and rules scope lanes with no AGENTS.fleet.md (a warn line after the lookup) make this hold with or without node.
mkdir -p "$T/nodebin"; printf '#!/bin/sh\nexit 0\n' > "$T/nodebin/node"; chmod +x "$T/nodebin/node"
PATH="$T/nodebin:$PATH" FLEET_RULES_SCOPE=lanes dry claude --model haiku W9 prompt "$T/prompt.txt"
t "#715 node on PATH: no node line (control)" hasnt "$ERR" 'node for W9'
t "#715 a later launcher stderr line follows the lookup (control)" has "$ERR" 'warn: rules scope is lanes'
t "#715 stderr to a file: the roles.toml WARN line is whole" bash -c 'printf "%s\n" "$1" | grep -q "^fleet: .*roles\.toml: WARN 1 bad key ignored, the rest of the file applies"' _ "$ERR"
export FLEET_ROLES_FILE=$NOFILE
export FLEET_COST_MODE=off
dry claude G3 goal "$T/cond-g3.json.txt"
t "mode off, complexity 3: the kit opus" has "$OUT" '--model opus'
dry claude GN goal "$T/cond-gnone.json.txt"
t "mode off, no complexity: no note" hasnt "$ERR" 'note: goal has no complexity'

# ---- 3. CLAUDE_CODE_DISABLE_ARTIFACT
export FLEET_COST_MODE=on
dry claude W6 prompt "$T/prompt.txt"
t "mode on, claude: the script sets CLAUDE_CODE_DISABLE_ARTIFACT=1" eq "$(last_export "$OUT" CLAUDE_CODE_DISABLE_ARTIFACT)" 1
dry claude --env CLAUDE_CODE_DISABLE_ARTIFACT=0 W6 prompt "$T/prompt.txt"
t "mode on, --env CLAUDE_CODE_DISABLE_ARTIFACT=0 wins" eq "$(last_export "$OUT" CLAUDE_CODE_DISABLE_ARTIFACT)" 0
dry codex C2 prompt "$T/prompt.txt"
t "mode on, codex: not exported" hasnt "$OUT" 'CLAUDE_CODE_DISABLE_ARTIFACT'
real claude W7 prompt "$T/prompt.txt"
t "mode on, real launch: the lane's env has CLAUDE_CODE_DISABLE_ARTIFACT=1" bash -c 'printf "%s\n" "$1" | grep -qx CLAUDE_CODE_DISABLE_ARTIFACT=1' _ "$(stubenv W7)"
t "mode on: launch.json does not store it (a reopen after off drops it)" bash -c '! jq -e ".env | has(\"CLAUDE_CODE_DISABLE_ARTIFACT\")" "$1"' _ "$FLEET_STATE/launch/W7.launch.json"
export FLEET_COST_MODE=off
dry claude W6 prompt "$T/prompt.txt"
t "mode off, claude: still out, the kit default (#976)" eq "$(last_export "$OUT" CLAUDE_CODE_DISABLE_ARTIFACT)" 1
unset FLEET_COST_MODE

# ---- 4. spend guard
export FLEET_COST_MODE=on
printf 'cost_cap = 100\ncost_source = "echo 150"\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
FAILLINE='FAIL spend 150 of cap 100 today (cost mode): pass --yes to launch anyway'
real claude S1 prompt "$T/prompt.txt"
t "over the cap: exit 1" eq "$RC" 1
t "over the cap: the guard's FAIL line on stderr" bash -c 'printf "%s\n" "$1" | grep -qxF -- "$2"' _ "$ERR" "$FAILLINE"
t "over the cap: no roster row" eq "$(row S1 name)" '<absent>'
t "over the cap: no launch script" test ! -e "$FLEET_STATE/launch/S1.sh"
real claude --yes S1 prompt "$T/prompt.txt"
t "over the cap, --yes: launched" eq "$RC" 0
t "over the cap, --yes: the WARN line" has "$ERR" 'over the cap, launching anyway (--yes)'
t "over the cap, --yes: roster row" eq "$(row S1 name)" S1
dry claude S2 prompt "$T/prompt.txt"; DRC=$?
t "over the cap, dry run: not refused (a dry run touches nothing)" bash -c 'test "$1" = 0' _ "$DRC"
SID=$(row S1 session_id); killpane S1
real claude S1 resume "$SID"
t "over the cap: a resume relaunch (reopen, restore, desks up) is not guarded" eq "$RC" 0
killpane S1
mkdir -p "$FLEET_STATE/handoff"; printf 'carry on\n' > "$FLEET_STATE/handoff/S1.md"
real claude S1 prompt "$FLEET_STATE/handoff/S1.md"
t "over the cap: a fresh reopen from the lane's handoff is not guarded" eq "$RC" 0
real claude --role decide D1 desk
t "over the cap: a desk launch (fleet desks up) is not guarded" eq "$RC" 0
printf 'cost_cap = 100\ncost_source = "echo 85"\n' > "$FILE"
real claude S3 prompt "$T/prompt.txt"
t "85 percent: launched" eq "$RC" 0
t "85 percent: the WARN line" has "$ERR" 'WARN spend 85 of cap 100 today (85%, cost mode)'
printf 'cost_cap = 100\ncost_source = "echo 150; exit 0 #2"\n' > "$FILE"
FLEET_COST_MODE=off real claude S4 prompt "$T/prompt.txt"
t "mode off, over the cap: no guard" eq "$RC" 0
t "mode off: no guard line" hasnt "$ERR" 'spend'
printf 'cost_cap = 100\ncost_source = "exit 4"\n' > "$FILE"
real claude S5 prompt "$T/prompt.txt"
t "a failing cost_source: launched" eq "$RC" 0

# ---- 5. fleet ls footer
export FLEET_ROLES_FILE=$NOFILE
OFF=$(FLEET_COST_MODE=off "$FLEET" ls 2>&1)
t "mode off: no cost mode line in ls" hasnt "$OFF" 'cost mode'
ON=$(FLEET_COST_MODE=on "$FLEET" ls 2>&1)
t "mode on: ls ends with the footer" eq "$(printf '%s\n' "$ON" | tail -1)" 'cost mode: on (FLEET_COST_MODE=on), parts model wake idle_park auto'
t "mode on: ls lines above the footer are the mode-off lines" eq "$(printf '%s\n' "$ON" | sed '$d')" "$OFF"
printf 'cost_cap = 100\ncost_source = "echo 150; exit 0 #3"\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
ON=$(FLEET_COST_MODE=on "$FLEET" ls 2>&1)
t "mode on with a cap: the footer has the spend" eq "$(printf '%s\n' "$ON" | tail -1)" 'cost mode: on (FLEET_COST_MODE=on), parts model wake idle_park auto, spend 150% of cap'
EMPTY=$T/empty-state; mkdir -p "$EMPTY"
t "no lanes, mode off: just (no lanes)" eq "$(FLEET_STATE=$EMPTY FLEET_COST_MODE=off "$FLEET" ls 2>&1)" '(no lanes)'
t "no lanes, mode on: (no lanes) then the footer" eq "$(FLEET_STATE=$EMPTY FLEET_COST_MODE=on "$FLEET" ls 2>&1 | tr '\n' '|')" '(no lanes)|cost mode: on (FLEET_COST_MODE=on), parts model wake idle_park auto, spend 150% of cap|'

# a relaunch (reopen, desks up --resume) on the kit default stays quiet, as in v0.38.0 (which passed --model opus)
export FLEET_ROLES_FILE=$NOFILE
FLEET_COST_MODE=off dry claude --role worker QUIET resume "$SID"
t "relaunch on the kit default prints no kit-default note" hasnt "$ERR" "is the kit default"
FLEET_COST_MODE=off dry claude --role worker QUIET prompt "$T/prompt.txt"
t "a new launch on the kit default still prints the note" has "$ERR" "is the kit default"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
