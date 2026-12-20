#!/usr/bin/env bash
# Issue #1008: a desk that already ran must come back on the model roles.toml names for it ([model] inbox = "..."),
# after fleet desks restart (detached runner), fleet desks up --resume, fleet reopen and a replacement start. Before the
# fix a row with modelSource kit or cost-mode skipped the file, and one with modelSource file replayed its old value.
# Kept, and checked here: --model wins, a saved --model stays, cost mode picks for a desk with no line of its own, a
# [model] default and a worker's line do not move a resumed lane (#418).
# Real bin/fleet, fleet-desks, fleet-desks-restart and fleet-lifecycle on a private tmux server with a stub claude.
# DESK_MODEL_TEST_FLEET: run against an older tree for a red run. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$HERE/..
FLEET=${DESK_MODEL_TEST_FLEET:-$KIT/bin/fleet}  # an older tree for a red run
T=$(mktemp -d "${TMPDIR:-/tmp}/deskline.XXXXXX")
export FLEET_TMUX_SOCKET=deskline-$$
export FLEET_TMUX_SESSION=dline
export FLEET_BG_SESSION=dlinebg FLEET_DESKS_RESTART_POLL=0.3
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
export FLEET_NO_DESKS=1
W=$T/work
mkdir -p "$T/state" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
export FLEET_STATE=$T/state
FILE=$T/roles.toml
: > "$FILE"
export FLEET_ROLES_FILE=$FILE
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "$T"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n.tmp"; mv "$T/argv/\$n.tmp" "$T/argv/\$n"
printf '%s\n' "\$n" >> "$T/calls"
# take what the kit types (a message pointer) and show an empty prompt again; end with the pane
printf '> '
while IFS= read -r _; do printf '> '; done
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
cp "$T/bin/claude" "$T/bin/codex"  # a codex desk: the dry runs below only print its command line
export FLEET_CODEX_BIN=$T/bin/codex
: > "$T/calls"

R() { printf '%s/roster.json' "$FLEET_STATE"; }
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] | if . == null then "" else tostring end' "$(R)"; }
rset() { jq --arg n "$1" --argjson x "$2" '.[$n] += $x' "$(R)" > "$(R).t" && mv "$(R).t" "$(R)"; }
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
addlane() { # name role sid [extra-json]: a row as a kit launch records it (model opus, modelSource and effortSource kit)
  local x=${4:-}; [ -n "$x" ] || x='{}'
  jq --arg n "$1" --arg r "$2" --arg s "$3" --arg d "$W" --argjson x "$x" \
    '.[$n] = ({name:$n,cli:"claude",role:$r,mode:"prompt",status:"parked",pane:"%9999",session_id:$s,port:null,dir:$d,model:"opus",modelSource:"kit",effort:null,effortSource:"kit",pid:null,at:"2026-01-01T00:00:00Z"} + $x)' \
    "$(R)" > "$(R).t" && mv "$(R).t" "$(R)"
}
mode_model() { printf '{"on": true, "since": "2026-12-19T10:00:00Z", "by": "test", "parts": ["model"]}\n' > "$FLEET_STATE/cost-mode.json"; }
mode_off() { printf '{"on": false}\n' > "$FLEET_STATE/cost-mode.json"; }
mkt() { printf '{"type":"user","message":{"role":"user","content":"Fix the widget loop in acme/widget"}}\n{"type":"assistant","isSidechain":false,"message":{"role":"assistant","content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":100,"cache_read_input_tokens":1000,"cache_creation_input_tokens":100,"output_tokens":30}}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$1.jsonl"; }
ncalls() { grep -cx "$1" "$T/calls" 2>/dev/null || true; }
waitcalls() { local i; for i in $(seq 1 50); do [ "$(ncalls "$1")" -ge "$2" ] && return 0; sleep 0.2; done; return 1; }
argmodel() { awk 'p {print; exit} $0=="--model" {p=1}' "$T/argv/$1" 2>/dev/null; }
argresume() { awk 'p {print; exit} $0=="--resume" {p=1}' "$T/argv/$1" 2>/dev/null; }
killlane() { tm kill-pane -t "$(rget "$1" pane)" >/dev/null 2>&1 || true; }
reopen() { local n=$1; shift; RC=0; OUT=$("$FLEET" reopen "$n" --no-proof "$@" 2>&1) || RC=$?; }

line() { printf '[model]\n%s\n' "$1" > "$FILE"; }
check() { # label name model source sid: NAME started exactly once since the last check
  local was_n=SEEN_$2 was; was=${!was_n:-0}
  waitcalls "$2" "$((was+1))"
  eq "$1: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
  eq "$1: started once more" "$((was+1))" "$(ncalls "$2")"
  printf -v "$was_n" %s "$(ncalls "$2")"
  eq "$1: claude got --model $3" "$3" "$(argmodel "$2")"
  eq "$1: roster model and source" "$3 $4" "$(rget "$2" model) $(rget "$2" modelSource)"
  [ -z "$5" ] || eq "$1: it resumed its own session" "$5" "$(argresume "$2")"
}
restart() { # through the detached runner
  printf '{"pid":1,"sessionId":"%s","status":"idle"}\n' "$(rget "$1" session_id)" > "$FLEET_CLAUDE_HOME/sessions/$1.json"
  RC=0; OUT=$("$FLEET" desks restart "$1" --no-proof --wait --timeout 60 2>&1) || RC=$?
}
up() { local n=$1; shift; killlane "$n"; RC=0; OUT=$("$FLEET" desks up --resume --only "$n" --reopen "$n" --no-proof --dir "$W" "$@" 2>&1) || RC=$?; }
mkdir -p "$FLEET_CLAUDE_HOME/sessions"
mode_off
printf '{}\n' > "$(R)"

# ---- the issue's steps: a desk on the kit default, a new line, a restart; then the line changes again
RC=0; OUT=$("$FLEET" desks up --only INBOX --no-proof --dir "$W" 2>&1) || RC=$?
check "first start, no line" INBOX opus kit ""
SI=$(rget INBOX session_id); mkt "$SI"
line 'inbox = "haiku"'
restart INBOX; check "restart after a new line (kit row)" INBOX haiku file "$SI"
line 'inbox = "sonnet"'
restart INBOX; check "restart after the line changed (file row)" INBOX sonnet file "$SI"

# ---- desks up --resume
rset INBOX '{"model":"opus","modelSource":"kit"}'; line 'inbox = "haiku"'
up INBOX; check "desks up --resume, kit row" INBOX haiku file "$SI"
rset INBOX '{"model":"haiku","modelSource":"file"}'; line 'inbox = "sonnet"'
up INBOX; check "desks up --resume, file row" INBOX sonnet file "$SI"
rset INBOX '{"model":"sonnet","modelSource":"cost-mode"}'; line 'inbox = "haiku"'; mode_model
up INBOX; check "desks up --resume, cost-mode row, mode on" INBOX haiku file "$SI"

# ---- fleet reopen
mode_off; killlane INBOX; rset INBOX '{"status":"parked","model":"opus","modelSource":"kit"}'
reopen INBOX; check "reopen, kit row" INBOX haiku file "$SI"
killlane INBOX; rset INBOX '{"status":"parked","model":"haiku","modelSource":"file"}'; line 'inbox = "sonnet"'
reopen INBOX; check "reopen, file row" INBOX sonnet file "$SI"

# ---- the transcript is gone: a replacement start with --reuse-settings
mv "$FLEET_CLAUDE_HOME/projects/slug/$SI.jsonl" "$T/kept.jsonl"
rset INBOX '{"model":"opus","modelSource":"kit"}'; line 'inbox = "haiku"'
up INBOX; check "replacement start, kit row" INBOX haiku file ""
SI=$(rget INBOX session_id); mkt "$SI"

# ---- what stays as it was
up INBOX --model sonnet; check "--model beats the line" INBOX sonnet flag "$SI"
up INBOX; check "a saved --model is kept over the line" INBOX sonnet flag "$SI"
restart INBOX; check "a saved --model is kept by a restart" INBOX sonnet flag "$SI"
rset INBOX '{"model":"opus","modelSource":"kit"}'; line 'route = "haiku"'; mode_model
restart INBOX; check "cost mode picks for a desk with no line of its own" INBOX sonnet cost-mode "$SI"
mode_off; line 'default = "haiku"'
up INBOX; check "a [model] default does not move a resumed desk (#418)" INBOX opus kit "$SI"
rset INBOX '{"model":"haiku","modelSource":"file"}'; line 'route = "sonnet"'
up INBOX; check "a file row whose line is gone keeps its model" INBOX haiku file "$SI"
printf '[model]\ninbox = 5\n' > "$FILE"
up INBOX; check "a bad line is ignored, the desk keeps its model" INBOX haiku file "$SI"
SW=$(uid 31); mkt "$SW"; line 'worker = "haiku"'
addlane DlineW worker "$SW"
reopen DlineW; check "a worker's line does not move a resumed worker (#418)" DlineW opus kit "$SW"

# ---- a codex desk reads [model.codex] for its role; its CLI-wide default still does not move it
SC=$(uid 32)
codex_dry() { "$FLEET" launch --cli codex --dry-run --no-desks --dir "$W" --role decide "$@" DECIDE resume "$SC" 2>&1 | grep -F -- "$T/bin/codex --"; }
addlane DECIDE decide "$SC" '{"cli":"codex","mode":"desk","model":"old-model","modelSource":"file"}'
printf '[model.codex]\ndecide = "new-model"\n' > "$FILE"
OUT=$(codex_dry); t "codex desk: its own line reaches the command line" has "$OUT" "-m new-model" || printf '    %s\n' "$OUT"
OUT=$(codex_dry --model flag-model); t "codex desk: --model beats the line" has "$OUT" "-m flag-model"
printf '[model]\ncodex = "new-model"\ndecide = "opus"\n' > "$FILE"
OUT=$(codex_dry); t "codex desk: neither a CLI-wide default nor the claude line moves it" has "$OUT" "-m old-model" || printf '    %s\n' "$OUT"
killlane INBOX; killlane DlineW

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_desk_model_line.sh: all assertions"; exit 0; fi
echo "FAIL test_desk_model_line.sh: $FAILS failed"; exit 1
