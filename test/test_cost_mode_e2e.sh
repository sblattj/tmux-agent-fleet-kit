#!/usr/bin/env bash
# Issue #147, end to end through the real bin/fleet, bin/fleet-lifecycle and bin/fleet-desks (no fake FLEET_BIN):
#  (A) a legacy roster row (no modelSource) whose model is what the mode-off lookup gives (opus) is re-resolved on a
#      reopen and on desks up --resume, so the cost mode reaches it (sonnet, modelSource cost-mode); a legacy row whose
#      model differs from the mode-off lookup (haiku) keeps it; with the mode off the legacy opus row stays opus.
#  (B) the spend guard with the mode on and today's spend over cost_cap: an explicit reopen refuses with the row
#      unchanged, --yes launches exactly once, --for-message launches, a reopen past cost_fresh_context_tokens goes
#      fresh from the handoff without launch refusing it (state reached through a symlink), and fleet restore launches.
#  (C) a worker whose goal is active is never reopened fresh automatically (a fresh start is a plain prompt and drops
#      the /goal): it resumes its own session; a lane whose goal stopped still goes fresh.
# Private tmux server, temp state and homes, a stub claude that records each start. Exit 1 on any FAIL.
set -u
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${COST_E2E_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/coste2e.XXXXXX")
export FLEET_TMUX_SOCKET=coste2e-$$
export FLEET_TMUX_SESSION=ce2e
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
mkdir -p "$T/stateA" "$T/stateB" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
NOFILE=$T/absent/roles.toml
export FLEET_ROLES_FILE=$NOFILE
export FLEET_STATE=$T/stateA
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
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
hasnot() { ! printf '%s' "$1" | grep -qF -- "$2"; }
ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# stub claude (paths baked in: the lane script does not inherit this shell's env): one line per start in calls,
# the argv of the newest start per lane in argv/NAME, then idle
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
rrow() { jq -S -c --arg n "$1" '.[$n]' "$(R)"; }
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
addlane() { # name role sid [extra-json]: a legacy row (no modelSource), model opus, status parked
  local x=${4:-}; [ -n "$x" ] || x='{}'
  jq --arg n "$1" --arg r "$2" --arg s "$3" --arg d "$W" --argjson x "$x" \
    '.[$n] = ({name:$n,cli:"claude",role:$r,mode:"prompt",status:"parked",pane:"%9999",session_id:$s,port:null,dir:$d,model:"opus",pid:null,at:"2026-01-01T00:00:00Z"} + $x)' \
    "$(R)" > "$(R).t" && mv "$(R).t" "$(R)"
}
mode_on() { printf '{"on": true, "since": "2026-11-30T10:00:00Z", "by": "test", "parts": ["model", "wake", "idle_park", "auto"]}\n' > "$FLEET_STATE/cost-mode.json"; }
mode_off() { printf '{"on": false}\n' > "$FLEET_STATE/cost-mode.json"; }
asst() { # input cache_read cache_creation
  printf '{"type":"assistant","isSidechain":false,"message":{"role":"assistant","content":[{"type":"text","text":"working on the widget"}],"usage":{"input_tokens":%s,"cache_read_input_tokens":%s,"cache_creation_input_tokens":%s,"output_tokens":300}}}' "$1" "$2" "$3"
}
GOALSET='{"type":"system","timestamp":"2026-01-01T10:00:01.000Z","content":"Goal set: fix the widget loop"}'
GOALST='{"type":"attachment","timestamp":"2026-01-01T10:03:00.000Z","attachment":{"type":"goal_status","met":false,"reason":"widget loop still spins"}}'
GOALPAUSE='{"type":"system","timestamp":"2026-01-01T10:10:00.000Z","content":"Goal paused"}'
mkt() { local sid=$1; shift
  { printf '{"type":"user","message":{"role":"user","content":"Fix the widget loop in acme/widget"}}\n'
    for l in "$@"; do printf '%s\n' "$l"; done; } > "$FLEET_CLAUDE_HOME/projects/slug/$sid.jsonl"
}
ncalls() { grep -cx "$1" "$T/calls" 2>/dev/null || true; }
waitcalls() { local i; for i in $(seq 1 50); do [ "$(ncalls "$1")" -ge "$2" ] && return 0; sleep 0.2; done; return 1; }
argmodel() { awk 'p {print; exit} $0=="--model" {p=1}' "$T/argv/$1" 2>/dev/null; }
argresume() { awk 'p {print; exit} $0=="--resume" {p=1}' "$T/argv/$1" 2>/dev/null; }
killlane() { tm kill-pane -t "$(rget "$1" pane)" >/dev/null 2>&1 || true; }
# reopen NAME [flags]: the real bin/fleet dispatch into bin/fleet-lifecycle; stdout+stderr in OUT, exit in RC
reopen() { local n=$1; shift; RC=0; OUT=$("$FLEET" reopen "$n" --no-proof "$@" 2>&1) || RC=$?; }
REO_WARN="WARN fleet desks up did not bring"

# ============================================================ (A) legacy rows are re-resolved
mode_on
SA1=$(uid 11); mkt "$SA1" "$(asst 100 1000 100)"
SA2=$(uid 12); mkt "$SA2" "$(asst 100 1000 100)"
SA3=$(uid 13); mkt "$SA3" "$(asst 100 1000 100)"
SA4=$(uid 14); mkt "$SA4" "$(asst 100 1000 100)"
SAD=$(uid 15); mkt "$SAD" "$(asst 100 1000 100)"
printf '{}\n' > "$(R)"
printf '{"title":"acme widget","complexity":6}\n' > "$T/goal6.json"
addlane LW1 worker "$SA1"
addlane LW2 worker "$SA2" '{"model":"haiku"}'
addlane LW3 worker "$SA3" "{\"goalFile\":\"$T/goal6.json\"}"
addlane LW4 worker "$SA4"
addlane DECIDE decide "$SAD" '{"mode":"desk"}'

reopen LW1; waitcalls LW1 1
eq "(A) legacy worker opus, mode on: reopen exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
eq "(A) legacy worker opus, mode on: claude got --model sonnet" sonnet "$(argmodel LW1)"
eq "(A) legacy worker opus, mode on: roster model sonnet" sonnet "$(rget LW1 model)"
eq "(A) legacy worker opus, mode on: modelSource cost-mode" cost-mode "$(rget LW1 modelSource)"
eq "(A) legacy worker opus, mode on: it resumed its session" "$SA1" "$(argresume LW1)"

reopen LW2; waitcalls LW2 1
eq "(A) legacy worker haiku (differs from mode-off opus): claude got --model haiku" haiku "$(argmodel LW2)"
eq "(A) legacy worker haiku: roster model haiku" haiku "$(rget LW2 model)"

reopen LW3; waitcalls LW3 1
eq "(A) legacy worker opus with a complexity-6 goal, mode on: claude got --model opus" opus "$(argmodel LW3)"
eq "(A) legacy worker opus with a complexity-6 goal: modelSource cost-mode (not flag)" cost-mode "$(rget LW3 modelSource)"

reopen DECIDE; waitcalls DECIDE 1
eq "(A) legacy desk DECIDE opus, mode on: reopen exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
t "(A) legacy desk DECIDE: reopened through desks up (no fallback WARN)" hasnot "$OUT" "$REO_WARN" || printf '    %s\n' "$OUT"
eq "(A) legacy desk DECIDE opus, mode on: claude got --model sonnet" sonnet "$(argmodel DECIDE)"
eq "(A) legacy desk DECIDE: modelSource cost-mode" cost-mode "$(rget DECIDE modelSource)"
eq "(A) legacy desk DECIDE: it resumed its session" "$SAD" "$(argresume DECIDE)"

# desks up --resume: the desk back to a legacy row, its pane gone
killlane DECIDE; addlane DECIDE decide "$SAD" '{"mode":"desk","status":"live"}'
OUT=$("$FLEET" desks up --resume --only DECIDE --no-proof --dir "$W" 2>&1); RC=$?; waitcalls DECIDE 2
eq "(A) desks up --resume, legacy desk opus, mode on: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
eq "(A) desks up --resume, legacy desk opus, mode on: claude got --model sonnet" sonnet "$(argmodel DECIDE)"
eq "(A) desks up --resume, legacy desk: modelSource cost-mode" cost-mode "$(rget DECIDE modelSource)"

mode_off
reopen LW4; waitcalls LW4 1
eq "(A) mode off, legacy worker opus: claude got --model opus" opus "$(argmodel LW4)"
eq "(A) mode off, legacy worker opus: roster model opus" opus "$(rget LW4 model)"
killlane DECIDE; addlane DECIDE decide "$SAD" '{"mode":"desk","status":"live"}'
OUT=$("$FLEET" desks up --resume --only DECIDE --no-proof --dir "$W" 2>&1); RC=$?; waitcalls DECIDE 3
eq "(A) mode off, desks up --resume, legacy desk opus: claude got --model opus" opus "$(argmodel DECIDE)"
eq "(A) mode off, legacy desk: roster model opus" opus "$(rget DECIDE model)"
for n in LW1 LW2 LW3 LW4 DECIDE; do killlane "$n"; done

# Pre-#418 rows recorded modelSource without effortSource. Seed one per case before its first reopen.
for preset in on off; do
  "mode_$preset"
  for defaults in file kit; do
    name=Legacy-$preset-$defaults
    if [ "$defaults" = file ]; then
      export FLEET_ROLES_FILE=$T/legacy-model.toml
      printf '[model]\nworker = "haiku"\n' > "$FLEET_ROLES_FILE"
      expected=haiku
    else
      export FLEET_ROLES_FILE=$NOFILE
      expected=opus; [ "$preset" != on ] || expected=sonnet
    fi
    addlane "$name" worker "$SA4" '{"modelSource":"kit","status":"live"}'
    predicted=$("$FLEET" cost-mode status --json | jq -r --arg name "$name" '.lanes[] | select(.name == $name) | .wants')
    report=; [ "$expected" != sonnet ] || report=sonnet
    eq "(A) $name: cost mode reports a change only when it selects one" "$report" "$predicted"
    reopen "$name"; waitcalls "$name" 1
    eq "(A) $name: old row uses the current configured model on reopen" "$expected" "$(argmodel "$name")"
    killlane "$name"; rset "$name" '{"status":"parked"}'
  done
done
export FLEET_ROLES_FILE=$NOFILE

# Modern worker and desk rows retain effort while their inherited model follows cost mode.
SMS=$(uid 16); mkt "$SMS" "$(asst 100 1000 100)"
addlane MW worker "$SMS" '{"modelSource":"kit","effort":"high","effortSource":"file"}'
addlane DECIDE decide "$SAD" '{"modelSource":"kit","effort":"high","effortSource":"file","mode":"desk"}'
export FLEET_ROLES_FILE=$T/changed-model.toml
printf '[model]\ndefault = "haiku"\n[effort]\nclaude = "low"\n' > "$FLEET_ROLES_FILE"
arg_effort() { awk 'p {print; exit} $0=="--effort" {p=1}' "$T/argv/$1" 2>/dev/null; }
for pass in on off; do
  "mode_$pass"
  expected=opus; [ "$pass" != on ] || expected=sonnet
  for name in MW DECIDE; do
    starts=$(ncalls "$name")
    rset "$name" '{"status":"live"}'
    predicted=$("$FLEET" cost-mode status --json | jq -r --arg name "$name" '.lanes[] | select(.name == $name) | .wants')
    report=; [ "$pass" != on ] || report=sonnet
    eq "(A) tracked $name, mode $pass: cost mode reports its own choice" "$report" "$predicted"
    reopen "$name"; waitcalls "$name" "$((starts+1))"
    eq "(A) tracked $name, mode $pass: reopen exits 0" 0 "$RC"
    eq "(A) tracked $name, mode $pass: stub model" "$expected" "$(argmodel "$name")"
    eq "(A) tracked $name, mode $pass: stub effort keeps the roster value" high "$(arg_effort "$name")"
    killlane "$name"; rset "$name" '{"status":"parked"}'
  done
done
export FLEET_ROLES_FILE=$NOFILE

# ============================================================ (B) the spend guard end to end
# state reached through a symlink: every side must compare the handoff path in the same spelling
ln -s "$T/stateB" "$T/stateB.link"
export FLEET_STATE=$T/stateB.link
printf '{}\n' > "$(R)"
mode_on
printf 'cost_cap = 10\ncost_source = "echo 20"\n' > "$T/cap.toml"
export FLEET_ROLES_FILE=$T/cap.toml
SG1=$(uid 21); mkt "$SG1" "$(asst 100 1000 100)"
SG2=$(uid 22); mkt "$SG2" "$(asst 1000 100000 29000)"      # 130000 > 120000
SG3=$(uid 23); mkt "$SG3" "$(asst 1000 100000 29000)"
SG4=$(uid 24); mkt "$SG4" "$GOALSET" "$GOALST" "$(asst 1000 100000 29000)"   # goal active, 130000
addlane G1 worker "$SG1" '{"modelSource":"kit"}'
addlane G2 worker "$SG2" '{"modelSource":"kit"}'
addlane G3 worker "$SG3" '{"modelSource":"kit"}'
addlane G4 worker "$SG4" '{"modelSource":"kit","status":"live","mode":"goal"}'

before=$(rrow G1)
reopen G1
eq "(B) over the cap: an explicit reopen exits 1" 1 "$RC"
t "(B) over the cap: the guard's FAIL line" has "$OUT" "FAIL spend 20 of cap 10 today (cost mode): pass --yes to launch anyway" || printf '    %s\n' "$OUT"
eq "(B) over the cap: the roster row is unchanged" "$before" "$(rrow G1)"
eq "(B) over the cap: nothing launched" 0 "$(ncalls G1)"

reopen G1 --yes; waitcalls G1 1; sleep 1
eq "(B) --yes: reopen exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
eq "(B) --yes: launched exactly once" 1 "$(ncalls G1)"
eq "(B) --yes: one spend line (the reopen's WARN), no second guard in launch" 1 "$(printf '%s\n' "$OUT" | grep -c 'spend 20 of cap')"
t "(B) --yes: no FAIL line" hasnot "$OUT" "FAIL spend"
eq "(B) --yes: G1 live" live "$(rget G1 status)"

killlane G1; rset G1 '{"status":"parked"}'
reopen G1 --for-message; waitcalls G1 2
eq "(B) --for-message over the cap: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
eq "(B) --for-message: launched" 2 "$(ncalls G1)"
t "(B) --for-message: no guard line" hasnot "$OUT" "spend 20 of cap"

HF2=$FLEET_STATE/handoff/G2.md
reopen G2 --for-message; waitcalls G2 1
eq "(B) fresh past the threshold, --for-message, over the cap: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
t "(B) fresh past the threshold: the fresh line" has "$OUT" "reopen G2 fresh: context 130000 tokens > cost mode threshold 120000 (handoff $HF2)" || printf '    %s\n' "$OUT"
t "(B) fresh past the threshold: launch did not refuse it" hasnot "$OUT" "FAIL spend"
eq "(B) fresh past the threshold: launched once, mode prompt" "1 prompt" "$(ncalls G2) $(rget G2 mode)"
t "(B) fresh past the threshold: no --resume" bash -c '! grep -qx -- --resume "$1"' _ "$T/argv/G2"
reopen G3 --yes; waitcalls G3 1; sleep 1
eq "(B) fresh past the threshold, explicit --yes: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
t "(B) explicit --yes fresh: the fresh line" has "$OUT" "reopen G3 fresh: context 130000"
eq "(B) explicit --yes fresh: launched once, one spend line" "1 1" "$(ncalls G3) $(printf '%s\n' "$OUT" | grep -c 'spend 20 of cap')"

# control that must differ: an explicit launch of a plain prompt over the cap is refused by launch itself
printf 'Fix the widget loop.\n' > "$T/prompt.txt"
RC=0; OUT=$("$FLEET" launch --no-proof --cli claude --dir "$W" X1 prompt "$T/prompt.txt" 2>&1) || RC=$?
eq "(B) control: an explicit launch over the cap exits 1" 1 "$RC"
t "(B) control: launch's FAIL line" has "$OUT" "FAIL spend 20 of cap 10"

OUT=$("$FLEET" restore --no-proof 2>&1); RC=$?; waitcalls G4 1
eq "(B) restore over the cap: exits 0" 0 "$RC"
t "(B) restore: G4 restored" has "$OUT" "OK restored G4" || printf '    %s\n' "$OUT"
eq "(B) restore: G4 launched once" 1 "$(ncalls G4)"
eq "(C) restore of a goal-active worker past the threshold: resumes its session" "$SG4" "$(argresume G4)"
t "(B) restore: no FAIL line" hasnot "$OUT" "FAIL spend"
for n in G1 G2 G3 G4; do killlane "$n"; done

# ============================================================ (C) an active goal is never reopened fresh automatically
export FLEET_ROLES_FILE=$NOFILE
printf '{"title":"acme widget","complexity":2}\n' > "$T/goal2.json"
SC1=$(uid 31); mkt "$SC1" "$GOALSET" "$GOALST" "$(asst 1000 100000 29000)"
SC2=$(uid 32); mkt "$SC2" "$GOALSET" "$GOALST" "$(asst 1000 100000 29000)"
SC3=$(uid 33); mkt "$SC3" "$GOALSET" "$GOALST" "$GOALPAUSE" "$(asst 1000 100000 29000)"
SC4=$(uid 34); mkt "$SC4" "$GOALSET" "$GOALST" "$GOALPAUSE" "$(asst 1000 100000 29000)"
addlane GA worker "$SC1" "{\"modelSource\":\"cost-mode\",\"mode\":\"goal\",\"goalState\":\"active\",\"goalFile\":\"$T/goal2.json\"}"
addlane GS worker "$SC2" "{\"modelSource\":\"cost-mode\",\"mode\":\"goal\",\"status\":\"live\",\"goalFile\":\"$T/goal2.json\"}"
addlane GC worker "$SC3" "{\"modelSource\":\"cost-mode\",\"mode\":\"goal\",\"goalState\":\"stopped\",\"goalFile\":\"$T/goal2.json\"}"
addlane GT worker "$SC4" "{\"modelSource\":\"cost-mode\",\"mode\":\"goal\",\"goalState\":\"active\",\"goalFile\":\"$T/goal2.json\"}"

reopen GA; waitcalls GA 1
eq "(C) parked worker, goal active, past the threshold: exits 0" 0 "$RC"; [ "$RC" = 0 ] || printf '    %s\n' "$OUT"
eq "(C) goal active: resumes its own session (keeps its /goal)" "$SC1" "$(argresume GA)"
t "(C) goal active: no fresh line" hasnot "$OUT" "fresh: context"
t "(C) goal active: no handoff written" test ! -e "$FLEET_STATE/handoff/GA.md"
reopen GS --for-message; waitcalls GS 1
eq "(C) stopped lane (no roster goalState), transcript goal active: resumes" "$SC2" "$(argresume GS)"
t "(C) stopped lane, goal active: no fresh line" hasnot "$OUT" "fresh: context"
reopen GC; waitcalls GC 1
t "(C) control, goal stopped: goes fresh" has "$OUT" "reopen GC fresh: context 130000" || printf '    %s\n' "$OUT"
t "(C) control, goal stopped: no --resume" bash -c '! grep -qx -- --resume "$1"' _ "$T/argv/GC"
reopen GT; waitcalls GT 1
t "(C) a stale roster goalState active, transcript goal paused: goes fresh" has "$OUT" "reopen GT fresh: context 130000" || printf '    %s\n' "$OUT"

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_cost_mode_e2e.sh: all assertions"; exit 0; fi
echo "FAIL test_cost_mode_e2e.sh: $FAILS failed"; exit 1
