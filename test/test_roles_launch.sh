#!/usr/bin/env bash
# Issue #143 (launcher half): roles.toml [model] and cost_tag reach fleet launch.
# Dry-run shows the lane script; one real launch checks the roster row and launch/<name>.launch.json. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
GOALBIN=$HERE/../bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetroles.XXXXXX")
export FLEET_TMUX_SOCKET=fleetroles-$$
export FLEET_TMUX_SESSION=rolesess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude
export FLEET_CODEX_BIN=$HERE/stubs/codex
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() { tmux -L "$FLEET_TMUX_SOCKET" kill-server >/dev/null 2>&1; reap_run_procs "$T"; rm -rf "$T"; }
trap cleanup EXIT

FAILS=0
t() { # label cmd...
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi
}
has() { printf '%s' "$1" | grep -qF -- "$2"; }
hasnt() { ! printf '%s' "$1" | grep -qF -- "$2"; }
printf '%s\n' 'Do the thing.' > "$T/prompt.txt"

otel_is() { # script-text expected: the LAST export of the attribute, evaluated by a shell, gives the expected value
  local line; line=$(printf '%s\n' "$1" | grep '^export OTEL_RESOURCE_ATTRIBUTES=' | tail -1)
  [ -n "$line" ] && [ "$(bash -c "$line; printf %s \"\$OTEL_RESOURCE_ATTRIBUTES\"")" = "$2" ]
}
NOFILE=$T/absent-roles.toml
FILE=$T/roles.toml
export FLEET_ROLES_FILE=$NOFILE
# dry CLI NAME MODE ARG [flags before the name]: stdout in $OUT, stderr in $ERR
dry() {
  local cli=$1; shift
  OUT=$("$FLEET" launch --dry-run --cli "$cli" --dir "$T" "$@" 2>"$T/err"); ERR=$(cat "$T/err")
}
NOTICE_W="fleet: model opus is the kit default for role worker (set [model] in roles.toml: $NOFILE)"

# ---- model
dry claude W1 prompt "$T/prompt.txt"
t "no file: claude worker gets --model opus" has "$OUT" '--model opus'
t "no file: the kit-default notice names the role and the file path" has "$ERR" "$NOTICE_W"
t "no file: exactly one notice line" test "$(printf '%s\n' "$ERR" | grep -c 'is the kit default')" = 1

printf '[model]\nworker = "sonnet"\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
dry claude W1 prompt "$T/prompt.txt"
t "file: a worker gets sonnet" has "$OUT" '--model sonnet'
t "file: no kit-default notice" hasnt "$ERR" 'kit default'
dry claude --model haiku W1 prompt "$T/prompt.txt"
t "--model haiku beats the file" has "$OUT" '--model haiku'
t "--model: no notice" hasnt "$ERR" 'kit default'
dry claude --role route R1 prompt "$T/prompt.txt"
t "file: a role with no line gets opus (kit)" has "$OUT" '--model opus'
t "file: that role's notice says role route" has "$ERR" 'kit default for role route'
dry codex C1 prompt "$T/prompt.txt"
t "file: a codex launch gets no -m" hasnt "$OUT" ' -m '
t "file: a codex launch prints no notice" hasnt "$ERR" 'kit default'

printf '[model]\nworker = \n' > "$FILE"
dry claude W1 prompt "$T/prompt.txt"; rc=$?
t "broken file: the launch still succeeds with opus" has "$OUT" '--model opus'
t "broken file: the roles warning is on stderr" has "$ERR" 'roles.toml'
t "broken file: the kit notice still shows" has "$ERR" 'kit default'

# ---- cost_tag
printf 'cost_tag = "acme-ops"\n' > "$FILE"
dry claude --role route R1 prompt "$T/prompt.txt"
t "desk role + file cost_tag: FLEET_COST_TAG exported" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=acme-ops"' _ "$OUT"
t "desk role + file cost_tag: OTEL attribute exported" bash -c 'printf "%s\n" "$1" | grep -qx "export OTEL_RESOURCE_ATTRIBUTES=fleet.cost_tag=acme-ops"' _ "$OUT"
OTEL_RESOURCE_ATTRIBUTES='svc.name=widget' dry claude --role route R1 prompt "$T/prompt.txt"
t "an existing OTEL value from the launching shell is comma-joined" otel_is "$OUT" 'svc.name=widget,fleet.cost_tag=acme-ops'
dry claude --role route --env 'OTEL_RESOURCE_ATTRIBUTES=a=b' R1 prompt "$T/prompt.txt"
t "an --env OTEL value is comma-joined, and not overridden by a later line" otel_is "$OUT" 'a=b,fleet.cost_tag=acme-ops'

dry claude W1 prompt "$T/prompt.txt"
t "worker + file cost_tag, no goal tag: no FLEET_COST_TAG" hasnt "$OUT" 'FLEET_COST_TAG'
t "worker + file cost_tag, no goal tag: no OTEL attribute" hasnt "$OUT" 'OTEL_RESOURCE_ATTRIBUTES'

mkgoal() { # file [costTag]: a valid goal file and its condition text in $T/cond-<base>.txt
  "$GOALBIN" new "$1" --goal "ship the widget" >/dev/null
  if [ -n "${2:-}" ]; then jq --arg c "$2" '. + {costTag:$c}' "$1" > "$1.tmp" && mv "$1.tmp" "$1"; fi
  "$GOALBIN" condition "$1" > "$T/cond-$(basename "$1").txt"
}
mkgoal "$T/g-tag.json" widget-team
mkgoal "$T/g-none.json"
dry claude G1 goal "$T/cond-g-tag.json.txt"
t "worker in goal mode: the goal file's costTag is exported" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=widget-team"' _ "$OUT"
t "worker in goal mode: the OTEL attribute carries it, not the file's" bash -c 'printf "%s\n" "$1" | grep -qx "export OTEL_RESOURCE_ATTRIBUTES=fleet.cost_tag=widget-team"' _ "$OUT"
dry claude G1 goal "$T/cond-g-none.json.txt"
t "worker in goal mode, goal has no costTag: no tag even with the file's cost_tag" hasnt "$OUT" 'FLEET_COST_TAG'
dry claude --cost-tag flag-tag G1 goal "$T/cond-g-tag.json.txt"
t "--cost-tag beats the goal file's costTag" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=flag-tag"' _ "$OUT"
dry claude --cost-tag flag-tag --role route R1 prompt "$T/prompt.txt"
t "--cost-tag beats the file's cost_tag" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=flag-tag"' _ "$OUT"
rm -f "$T/g-tag.json"
dry claude G1 goal "$T/cond-g-tag.json.txt"; rc=$?
t "a missing goal file is no tag and no failure" bash -c 'test "$2" = 0 && ! printf "%s" "$1" | grep -q FLEET_COST_TAG' _ "$OUT" "$rc"
dry claude --cost-tag 'two words' W1 prompt "$T/prompt.txt"
t "--cost-tag with a space is refused" has "$OUT$ERR" 'cost-tag'

export FLEET_ROLES_FILE=$NOFILE
dry claude --role route R1 prompt "$T/prompt.txt"
t "no file, no flag: a desk role gets no FLEET_COST_TAG" hasnt "$OUT" 'FLEET_COST_TAG'
t "no file, no flag: no OTEL attribute" hasnt "$OUT" 'OTEL_RESOURCE_ATTRIBUTES'

# ---- fleet-goal validate accepts an optional string costTag
mkgoal "$T/g-ok.json" widget-team
t "fleet-goal check: a string costTag is OK" bash -c '"$1" check "$2" | head -1 | grep -qx OK' _ "$GOALBIN" "$T/g-ok.json"
for bad in '5' '"two words"' '""'; do
  jq ". + {costTag: $bad}" "$T/g-none.json" > "$T/g-bad.json"
  t "fleet-goal check: costTag $bad is refused" bash -c '"$1" check "$2" | grep -q "^FAIL .*costTag"' _ "$GOALBIN" "$T/g-bad.json"
done

# ---- roster and launch record (a real launch), then a resume keeps the tag
printf 'cost_tag = "acme-ops"\n[model]\nroute = "sonnet"\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
UUID=11111111-2222-3333-4444-555555555555
"$FLEET" launch --no-proof --cli claude --dir "$T" --role route R2 prompt "$T/prompt.txt" >/dev/null 2>&1
t "roster records the resolved model" bash -c '[ "$(jq -r ".R2.model" "$1")" = sonnet ]' _ "$FLEET_STATE/roster.json"
t "roster records costTag" bash -c '[ "$(jq -r ".R2.costTag" "$1")" = acme-ops ]' _ "$FLEET_STATE/roster.json"
t "launch.json records costTag" bash -c '[ "$(jq -r ".costTag" "$1")" = acme-ops ]' _ "$FLEET_STATE/launch/R2.launch.json"
for i in $(seq 40); do [ -s "$FLEET_STATE/stub-claude.env" ] && break; sleep 0.25; done
t "the lane's real env has FLEET_COST_TAG" grep -qx 'FLEET_COST_TAG=acme-ops' "$FLEET_STATE/stub-claude.env"
t "the lane's real env has the OTEL attribute" grep -qx 'OTEL_RESOURCE_ATTRIBUTES=fleet.cost_tag=acme-ops' "$FLEET_STATE/stub-claude.env"
export FLEET_ROLES_FILE=$NOFILE
dry claude --role route R2 resume "$UUID"
t "a resume with no other source keeps the stored costTag" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=acme-ops"' _ "$OUT"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
