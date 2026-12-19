#!/usr/bin/env bash
# Issue #920 (Q1348): cost mode's model part with roles.toml pinning ROUTE and DECIDE to opus. A desk whose roster row
# records modelSource kit (every desk a kit launched before the mode came on) must come back on its pinned opus when it
# is reopened or brought back by desks up --resume; before the fix a resume passed --skip-file-model and the preset put
# it on sonnet. Controls that must differ: INBOX (not pinned) goes to sonnet, a worker whose goal is rated 3 goes to
# sonnet and one rated 4 stays on opus, the mode off keeps opus, and a file `default` (not a role key) still does not
# hold a resumed kit row (the #418 rule). `fleet cost-mode status` lists only the lanes the mode would move.
# Through the real bin/fleet, bin/fleet-lifecycle and bin/fleet-desks on a private tmux server with a stub claude.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$HERE/..
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/costpin.XXXXXX")
export FLEET_TMUX_SOCKET=costpin-$$
export FLEET_TMUX_SESSION=cpin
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
PIN=$T/pin.toml
printf '[model]\nroute = "opus"\ndecide = "opus"\n' > "$PIN"
DEFAULT=$T/default.toml
printf '[model]\ndefault = "haiku"\n' > "$DEFAULT"
export FLEET_ROLES_FILE=$PIN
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
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n.tmp"; mv "$T/argv/\$n.tmp" "$T/argv/\$n"
printf '%s\n' "\$n" >> "$T/calls"
printf '> '
sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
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
roles_get() { python3 "$KIT/lib/fleet_roles.py" get model "$@" --cli claude --source | tr '\t' ' '; }

# ---- the resolver, as the launcher asks it for a resumed kit-sourced lane
mode_model
eq "resolver: fresh ROUTE takes its pin" "opus file" "$(roles_get route)"
eq "resolver: resumed kit ROUTE keeps opus (the pin keeps the preset off)" "opus kit" "$(roles_get route --skip-file-model)"
eq "resolver: resumed kit DECIDE keeps opus" "opus kit" "$(roles_get decide --skip-file-model)"
eq "resolver: resumed kit INBOX (no pin) goes to sonnet" "sonnet cost-mode" "$(roles_get inbox --skip-file-model)"
eq "resolver: a file default is no pin, a resumed kit DECIDE still follows the mode (#418)" \
  "sonnet cost-mode" "$(FLEET_ROLES_FILE=$DEFAULT roles_get decide --skip-file-model)"

# ---- real reopens and desks up --resume, mode on with the model part only
printf '{"title":"small","complexity":3}\n' > "$T/goal3.json"
printf '{"title":"bigger","complexity":4}\n' > "$T/goal4.json"
SR=$(uid 21); SD=$(uid 22); SI=$(uid 23); S3=$(uid 24); S4=$(uid 25)
for s in "$SR" "$SD" "$SI" "$S3" "$S4"; do mkt "$s"; done
printf '{}\n' > "$(R)"
addlane ROUTE route "$SR" '{"mode":"desk"}'
addlane DECIDE decide "$SD" '{"mode":"desk"}'
addlane INBOX inbox "$SI" '{"mode":"desk"}'
addlane PinW3 worker "$S3" "{\"goalFile\":\"$T/goal3.json\"}"
addlane PinW4 worker "$S4" "{\"goalFile\":\"$T/goal4.json\"}"
for n in ROUTE DECIDE INBOX PinW3 PinW4; do rset "$n" '{"status":"live"}'; done
ST=$("$FLEET" cost-mode status --json 2>/dev/null)
eq "status: lanes the mode would move are INBOX and PinW3 only" "INBOX:sonnet PinW3:sonnet" \
  "$(jq -r '[.lanes[] | "\(.name):\(.wants)"] | sort | join(" ")' <<< "$ST")"
for n in ROUTE DECIDE INBOX PinW3 PinW4; do rset "$n" '{"status":"parked"}'; done

check_reopen() { # name expected-model sid label
  reopen "$1"; waitcalls "$1" "$5"
  eq "$4: reopen exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
  eq "$4: claude got --model $2" "$2" "$(argmodel "$1")"
  eq "$4: roster model $2" "$2" "$(rget "$1" model)"
  eq "$4: it resumed its own session" "$3" "$(argresume "$1")"
}
check_reopen ROUTE opus "$SR" "pinned ROUTE, kit row, mode on" 1
check_reopen DECIDE opus "$SD" "pinned DECIDE, kit row, mode on" 1
check_reopen INBOX sonnet "$SI" "INBOX (no pin), kit row, mode on" 1
check_reopen PinW3 sonnet "$S3" "worker rated 3, mode on" 1
check_reopen PinW4 opus "$S4" "worker rated 4, mode on" 1

killlane DECIDE; addlane DECIDE decide "$SD" '{"mode":"desk","status":"live"}'
OUT=$("$FLEET" desks up --resume --only DECIDE --no-proof --dir "$W" 2>&1); RC=$?; waitcalls DECIDE 2
eq "desks up --resume, pinned DECIDE, kit row, mode on: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
eq "desks up --resume, pinned DECIDE: claude got --model opus" opus "$(argmodel DECIDE)"
killlane INBOX; addlane INBOX inbox "$SI" '{"mode":"desk","status":"live"}'
OUT=$("$FLEET" desks up --resume --only INBOX --no-proof --dir "$W" 2>&1); RC=$?; waitcalls INBOX 2
eq "desks up --resume, INBOX (control): claude got --model sonnet" sonnet "$(argmodel INBOX)"

# ---- the mode off: everything back on the kit opus
mode_off
killlane INBOX; addlane INBOX inbox "$SI" '{"mode":"desk","status":"parked"}'
check_reopen INBOX opus "$SI" "mode off, INBOX" 3
for n in ROUTE DECIDE INBOX PinW3 PinW4; do killlane "$n"; done

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_cost_mode_role_pin.sh: all assertions"; exit 0; fi
echo "FAIL test_cost_mode_role_pin.sh: $FAILS failed"; exit 1
