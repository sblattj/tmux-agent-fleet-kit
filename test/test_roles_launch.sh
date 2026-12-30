#!/usr/bin/env bash
# Issue #143 (launcher half): roles.toml [model] and cost_tag reach fleet launch.
# Dry-run shows the lane script; one real launch checks the roster row and launch/<name>.launch.json. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"  # issue #321: no secret-shaped caller vars, umask 077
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
printf '%s\n' FLEET_COST_TAG OTEL_RESOURCE_ATTRIBUTES > "$FLEET_STATE/stub-env-names"  # what the stub CLIs write down of their environment (#1209)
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
  OUT=$("$FLEET" launch --dry-run --cli "$cli" --dir "$T" "$@" 2>"$T/err"); local rc=$?; ERR=$(cat "$T/err"); return "$rc"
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
t "Claude role model does not replace the Codex worker kit model" has "$OUT" ' -m gpt-6.2-sol '
t "file: a codex launch prints no notice" hasnt "$ERR" 'kit default'

printf '[model]\nworker = \n' > "$FILE"
dry claude W1 prompt "$T/prompt.txt"; rc=$?
t "broken file: the launch still succeeds with opus" has "$OUT" '--model opus'
t "broken file: the roles warning is on stderr" has "$ERR" 'roles.toml'
t "broken file: the kit notice still shows" has "$ERR" 'kit default'

printf '\377\376[model]\nworker = "sonnet"\n' > "$FILE"  # not UTF-8: a bad file like any other (warn, kit defaults)
t "non-UTF-8 file: fleet roles get gives the kit default" bash -c 'test "$(python3 "$1/lib/fleet_roles.py" get model worker --cli claude --source 2>/dev/null)" = "opus	kit"' _ "$HERE/.."
dry claude --role route R1 prompt "$T/prompt.txt"; rc=$?
t "non-UTF-8 file: a desk still starts" test "$rc" = 0
t "non-UTF-8 file: a claude desk gets --model opus" has "$OUT" '--model opus'
t "non-UTF-8 file: the roles warning is on stderr" has "$ERR" "can't read"
for c in claude codex; do  # it can hide an [mcp_deny] entry, so no worker starts on it (#1135)
  dry $c W1 prompt "$T/prompt.txt"; rc=$?
  t "non-UTF-8 file: a $c worker is refused" test "$rc" = 1
  t "non-UTF-8 file: and is told why ($c)" has "$ERR" "roles.toml may hide an [mcp_deny] entry"
done
# the same with a valid file: a python3 shim makes only `fleet_roles.py get model` fail (exit 3), then print nothing (exit 0)
printf '[model]\nworker = "sonnet"\n' > "$FILE"
REALPY=$(command -v python3)
mkdir -p "$T/shim"
for mode in fail silent; do
  cat > "$T/shim/python3" <<SHIM
#!/usr/bin/env bash
case " \$* " in *fleet_roles.py\ get\ model\ *) [ $mode = fail ] && exit 3; exit 0 ;; esac
exec "$REALPY" "\$@"
SHIM
  chmod +x "$T/shim/python3"
  PATH="$T/shim:$PATH" dry claude W1 prompt "$T/prompt.txt"; rc=$?
  t "valid file, resolver $mode: the launch still succeeds" test "$rc" = 0
  t "valid file, resolver $mode: a claude lane falls back to --model opus" has "$OUT" '--model opus'
  t "valid file, resolver $mode: stderr says so" has "$ERR" 'falling back to opus'
done
dry claude W1 prompt "$T/prompt.txt"
t "valid file, no shim (control): the file's sonnet" has "$OUT" '--model sonnet'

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
t "worker + file cost_tag, no goal tag: no FLEET_COST_TAG" hasnt "$OUT" 'export FLEET_COST_TAG'
t "worker + file cost_tag, no goal tag: no OTEL attribute" hasnt "$OUT" 'export OTEL_RESOURCE_ATTRIBUTES'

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
t "worker in goal mode, goal has no costTag: no tag even with the file's cost_tag" hasnt "$OUT" 'export FLEET_COST_TAG'
dry claude --cost-tag flag-tag G1 goal "$T/cond-g-tag.json.txt"
t "--cost-tag beats the goal file's costTag" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=flag-tag"' _ "$OUT"
dry claude --cost-tag flag-tag --role route R1 prompt "$T/prompt.txt"
t "--cost-tag beats the file's cost_tag" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=flag-tag"' _ "$OUT"
rm -f "$T/g-tag.json"
dry claude G1 goal "$T/cond-g-tag.json.txt"; rc=$?
t "a missing goal file is no tag and no failure" bash -c 'test "$2" = 0 && ! printf "%s" "$1" | grep -q "export FLEET_COST_TAG"' _ "$OUT" "$rc"
dry claude --cost-tag 'two words' W1 prompt "$T/prompt.txt"
t "--cost-tag with a space is refused" has "$OUT$ERR" 'cost-tag'

export FLEET_ROLES_FILE=$NOFILE
dry claude --role route R1 prompt "$T/prompt.txt"
t "no file, no flag: a desk role gets no FLEET_COST_TAG" hasnt "$OUT" 'export FLEET_COST_TAG'
t "no file, no flag: no OTEL attribute" hasnt "$OUT" 'export OTEL_RESOURCE_ATTRIBUTES'

# item 3: a tagged launching shell (a desk with its own cost_tag) never doubles fleet.cost_tag
one_tag() { # script-text: the OTEL export holds exactly one fleet.cost_tag= entry
  [ "$(printf '%s\n' "$1" | grep '^export OTEL_RESOURCE_ATTRIBUTES=' | tail -1 | grep -o 'fleet\.cost_tag=' | wc -l | tr -d ' ')" = 1 ]
}
OTEL_RESOURCE_ATTRIBUTES='service.name=acme,fleet.cost_tag=acme-ops' FLEET_COST_TAG=acme-ops dry claude --cost-tag widget-1 W1 prompt "$T/prompt.txt"
t "tagged shell + --cost-tag: the parent's fleet.cost_tag is replaced" otel_is "$OUT" 'service.name=acme,fleet.cost_tag=widget-1'
t "tagged shell + --cost-tag: exactly one fleet.cost_tag" one_tag "$OUT"
t "tagged shell + --cost-tag: FLEET_COST_TAG is the lane's own" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=widget-1"' _ "$OUT"
OTEL_RESOURCE_ATTRIBUTES='fleet.cost_tag=acme-ops' dry claude --cost-tag widget-1 W1 prompt "$T/prompt.txt"
t "a tag-only parent value: just the lane's tag" otel_is "$OUT" 'fleet.cost_tag=widget-1'
OTEL_RESOURCE_ATTRIBUTES='a=b,fleet.cost_tag=acme-ops,fleet.cost_tag_extra=x' dry claude --cost-tag widget-1 W1 prompt "$T/prompt.txt"
t "a tag in the middle goes, a look-alike key stays" otel_is "$OUT" 'a=b,fleet.cost_tag_extra=x,fleet.cost_tag=widget-1'
dry claude --cost-tag widget-1 --env 'OTEL_RESOURCE_ATTRIBUTES=a=b,fleet.cost_tag=acme-ops' W1 prompt "$T/prompt.txt"
t "an --env OTEL value with a tag: replaced, not doubled" otel_is "$OUT" 'a=b,fleet.cost_tag=widget-1'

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
tmux -L "$FLEET_TMUX_SOCKET" set-environment -g OTEL_RESOURCE_ATTRIBUTES 'service.name=acme,fleet.cost_tag=acme-ops'
tmux -L "$FLEET_TMUX_SOCKET" set-environment -g FLEET_COST_TAG acme-ops
rm -f "$FLEET_STATE/stub-claude.env"
OTEL_RESOURCE_ATTRIBUTES='service.name=acme,fleet.cost_tag=acme-ops' FLEET_COST_TAG=acme-ops \
  "$FLEET" launch --no-proof --cli claude --dir "$T" --role route R3 prompt "$T/prompt.txt" >/dev/null 2>&1
for i in $(seq 40); do [ -s "$FLEET_STATE/stub-claude.env" ] && break; sleep 0.25; done
t "untagged lane from a tagged env: its env really reached the stub" grep -q '^FLEET_NAME=R3$' "$FLEET_STATE/stub-claude.env"
t "untagged lane from a tagged env: no inherited FLEET_COST_TAG" bash -c '! grep -q "^FLEET_COST_TAG=" "$1"' _ "$FLEET_STATE/stub-claude.env"
t "untagged lane from a tagged env: the parent's fleet.cost_tag is stripped, the rest kept" grep -qx 'OTEL_RESOURCE_ATTRIBUTES=service.name=acme' "$FLEET_STATE/stub-claude.env"
dry claude --role route R2 resume "$UUID"
t "a resume with no other source keeps the stored costTag" bash -c 'printf "%s\n" "$1" | grep -qx "export FLEET_COST_TAG=acme-ops"' _ "$OUT"

# ---- issue #175 / #671: a codex OUTBOX launches sandboxed (no bypass flag), and only over tmux
CXH=$T/codex-home; mkdir -p "$CXH/rules"
CX_LINK=$T/codex-link; ln -s "$CXH" "$CX_LINK"
printf '[mcp_servers.fleet]\ncommand = "python3"\n[mcp_servers.mailer]\ncommand = "true"\n' > "$CXH/config.toml"
cp "$HERE/../roles/codex-outbox-deny.rules" "$CXH/rules/fleet-outbox.rules"
CODEX_HOME=$CX_LINK dry codex --role outbox OB1 prompt "$T/prompt.txt"
t "#671: a codex OUTBOX dry run is not refused" hasnt "$ERR" "can't run on codex"
t "#671: its lane script has no bypass flag" hasnt "$OUT" "dangerously-bypass-approvals-and-sandbox"
t "#671: it runs codex in the workspace-write sandbox" has "$OUT" "sandbox_mode=\\\"workspace-write\\\""
t "#671: with no network" has "$OUT" "sandbox_workspace_write.network_access=false"
t "#671: and /tmp is not writable" has "$OUT" "sandbox_workspace_write.exclude_slash_tmp=true"
t "#671: with approvals never asked" has "$OUT" "approval_policy=\\\"never\\\""
t "#671: every MCP server but fleet is off" has "$OUT" "mcp_servers.mailer.enabled=false"
t "#671: fleet's MCP server stays on" hasnt "$OUT" "mcp_servers.fleet.enabled=false"
t "#671: the browser feature is off" has "$OUT" "features.browser_use=false"
t "#671: its cwd is its own workspace" has "$OUT" "/outbox-desk/OB1"
t "#671: a dry run makes no workspace" test ! -e "$FLEET_STATE/outbox-desk/OB1"
CODEX_HOME=$CX_LINK dry codex --role outbox --transport acp OB3 prompt "$T/prompt.txt"
t "#671: a codex OUTBOX over ACP is refused (the host runs codex unsandboxed)" has "$ERR" "can't run on codex over ACP"
t "#671: the ACP refusal names tmux" has "$ERR" "--transport tmux"
# a real launch runs the self-test first; the stub codex has no sandbox, so the launch must stop
out=$(CODEX_HOME=$CX_LINK "$FLEET" launch --cli codex --dir "$T" --role outbox OB4 prompt "$T/prompt.txt" 2>&1); rc=$?
t "#671: a codex with no working sandbox: the launch fails" test "$rc" != 0
t "#671: it says the sandbox self-test failed" has "$out" "sandbox self-test failed"
t "#671: and no OUTBOX lane was started" bash -c '! jq -e ".OB4" "$1" >/dev/null 2>&1' _ "$FLEET_STATE/roster.json"
CODEX_HOME=$CX_LINK dry codex --role worker CW1 prompt "$T/prompt.txt"
t "#175 control: a codex worker still launches with the bypass flag" has "$OUT" "dangerously-bypass-approvals-and-sandbox"
t "#671 control: a codex worker gets no OUTBOX sandbox" hasnt "$OUT" "sandbox_workspace_write"
CODEX_HOME=$CXH dry claude --role outbox OB2 prompt "$T/prompt.txt"
t "#175 control: OUTBOX on claude is not refused" hasnt "$ERR" "can't run on codex"
t "#671 control: OUTBOX on claude keeps its deny settings" has "$OUT" "--disallowed-tools"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
