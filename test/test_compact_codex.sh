#!/usr/bin/env bash
# Q844 (codex part): every Codex lane and desk the kit launches compacts at the box's token threshold, roles.toml
# [compact] threshold (per CLI: [compact.codex] threshold), 175000 when unset (#700; the user's own codex config ranks
# between them, test/test_compact_codex_precedence.sh). Codex gets it per launch as
# -c model_auto_compact_token_limit=N plus -c model_auto_compact_token_limit_scope="total" (tmux), or the same keys in
# CODEX_CONFIG (ACP, which has no -c passthrough). Never in ~/.codex/config.toml. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset OTEL_RESOURCE_ATTRIBUTES TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
HELPER=$HERE/../lib/fleet_compact_codex.py
T=$(mktemp -d "${TMPDIR:-/tmp}/fleetcmpcx.XXXXXX")
export FLEET_TMUX_SOCKET=fleetcmpcx-$$
export FLEET_TMUX_SESSION=cmpcxsess
export FLEET_STATE=$T/state
export FLEET_CLAUDE_BIN=$HERE/stubs/claude FLEET_CODEX_BIN=$HERE/stubs/codex
export CODEX_HOME=$T/codex
export FLEET_CODEX_SYSTEM_CONFIG=$T/etc-codex-config.toml
export FLEET_DIR=$T
export FLEET_NO_DESKS=1
export FLEET_CONFIG_DIR=$T/config XDG_CONFIG_HOME=$T/xdg
export FLEET_CLAUDE_HOME=$T/claude-home
export FLEET_STOP_WAIT=1
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$CODEX_HOME" "$T/work"
printf '%s\n' '{"prSweep": {"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}}' > "$FLEET_STATE/watch.json"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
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
FILE=$T/roles.toml
export FLEET_ROLES_FILE=$T/absent-roles.toml
dry() { # NAME [flags]: a dry-run prompt launch; stdout in $OUT, stderr in $ERR, exit in $RC
  local name=$1; shift
  RC=0; OUT=$("$FLEET" launch --dry-run --dir "$T/work" "$@" "$name" prompt "$T/prompt.txt" 2>"$T/err") || RC=$?
  ERR=$(cat "$T/err")
}
acp_cfg() { # the CODEX_CONFIG JSON of the dry run's "## acp config" block
  printf '%s\n' "$OUT" | awk '/^## acp config/{f=1; next} f && /^\{/{print; exit}' | jq -r '.env.CODEX_CONFIG'
}

# ---- (1) the threshold reader
t "helper exists" test -f "$HELPER"
t "no roles.toml: threshold 175000" test "$(python3 "$HELPER" threshold 2>/dev/null)" = 175000
printf '[compact]\nthreshold = 150000\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
t "[compact] threshold = 150000 is read" test "$(python3 "$HELPER" threshold 2>/dev/null)" = 150000
printf '[compact]\nthreshold = 150000\n\n[compact.claude]\nthreshold = 300000\n' > "$FILE"
t "[compact.claude] does not apply to codex" test "$(python3 "$HELPER" threshold 2>/dev/null)" = 150000
printf '[compact]\nthreshold = 150000  # box-wide\n\n[compact.codex]\nthreshold = 180_000\n' > "$FILE"
t "[compact.codex] wins over [compact]" test "$(python3 "$HELPER" threshold 2>/dev/null)" = 180000
printf '[model]\ndefault = "sonnet"\n' > "$FILE"
t "a roles.toml without [compact]: 175000" test "$(python3 "$HELPER" threshold 2>/dev/null)" = 175000
printf '[compact]\nthreshold = "lots"\n' > "$FILE"
bad_err=$(python3 "$HELPER" threshold 2>&1 >/dev/null)
t "a bad threshold falls back to 175000" test "$(python3 "$HELPER" threshold 2>/dev/null)" = 175000
t "a bad threshold warns on stderr" has "$bad_err" "threshold"
export FLEET_ROLES_FILE=$T/absent-roles.toml

# ---- (2) tmux launch line
dry CX1 --cli codex
t "codex dry run ok" test "$RC" = 0
t "codex lane gets -c model_auto_compact_token_limit=175000" has "$OUT" "-c model_auto_compact_token_limit=175000"
t "codex lane pins the scope to total" has "$OUT" "model_auto_compact_token_limit_scope="
dry CL1 --cli claude
t "a claude lane gets no codex compaction key" hasnt "$OUT" "model_auto_compact_token_limit"
printf '[compact.codex]\nthreshold = 120000\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
dry CX2 --cli codex
t "codex lane gets the file's threshold" has "$OUT" "-c model_auto_compact_token_limit=120000"
export FLEET_ROLES_FILE=$T/absent-roles.toml

# ---- (3) ACP: the keys ride in CODEX_CONFIG
dry CX3 --cli codex --transport acp
cfg=$(acp_cfg)
t "acp dry run ok" test "$RC" = 0
t "acp CODEX_CONFIG has model_auto_compact_token_limit 175000" \
  bash -c 'printf "%s" "$1" | jq -e ".model_auto_compact_token_limit == 175000"' _ "$cfg"
t "acp CODEX_CONFIG pins the scope to total" \
  bash -c 'printf "%s" "$1" | jq -e ".model_auto_compact_token_limit_scope == \"total\""' _ "$cfg"

# ---- (4) real launches through an argv-recording stub: a worker, a desk, and a reopen (resume)
ARGV=$T/argv; mkdir -p "$ARGV"
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > %q/"${FLEET_NAME:?}"\nexec %q "$@"\n' "$ARGV" "$HERE/stubs/codex" > "$T/stub-codex"
chmod +x "$T/stub-codex"; export FLEET_CODEX_BIN=$T/stub-codex
arg_is() { # NAME FLAG VALUE: the stub saw FLAG then VALUE as adjacent argv entries
  local name=$1 flag=$2 value=$3 i
  for i in $(seq 1 100); do [ -s "$ARGV/$name" ] && break; sleep 0.1; done
  awk -v f="$flag" -v v="$value" 'last == f && $0 == v { ok=1 } { last=$0 } END { exit !ok }' "$ARGV/$name"
}
t "launch a codex worker" "$FLEET" launch --no-proof --cli codex --dir "$T/work" CXW prompt "$T/prompt.txt"
t "codex worker argv carries the threshold" arg_is CXW -c model_auto_compact_token_limit=175000
t "codex worker argv carries the scope" arg_is CXW -c model_auto_compact_token_limit_scope=\"total\"
t "codex desk up" "$FLEET" desks up --no-proof --dir "$T/work" --only INBOX --cli codex
t "codex desk argv carries the threshold" arg_is INBOX -c model_auto_compact_token_limit=175000
sid=11111111-2222-4333-8444-555555555555
tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$(jq -r '.CXW.pane' "$FLEET_STATE/roster.json")"
jq --arg sid "$sid" '.CXW.session_id = $sid | .CXW.status = "parked"' "$FLEET_STATE/roster.json" > "$T/roster.json"
mv "$T/roster.json" "$FLEET_STATE/roster.json"; rm -f "$ARGV/CXW"
printf '[compact]\nthreshold = 160000\n' > "$FILE"; export FLEET_ROLES_FILE=$FILE
t "reopen the codex worker" "$FLEET" reopen CXW --no-proof
t "reopened codex worker resumes its session" arg_is CXW resume "$sid"
t "reopened codex worker gets the current threshold" arg_is CXW -c model_auto_compact_token_limit=160000

echo "fails=$FAILS"
[ "$FAILS" = 0 ]
