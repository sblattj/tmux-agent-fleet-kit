#!/usr/bin/env bash
# Issue #147, lifecycle side of the cost mode (bin/fleet-lifecycle, bin/fleet-desks, lib/fleet_tick_hooks.py):
#  (1) parking a standing desk stamps idleParked:true (workers get no stamp), and every "parked by design" check keys on
#      the stamp, so a desk the cost mode idle-parked stays parked by design after the mode goes off (or after the user
#      drops idle_park from roles.toml): no `WARN desks down`, restore and desks up leave it down, a reopen brings it
#      back. A row without the stamp (legacy) keeps the old rule (parked AND idle_park set now).
#  (2) reopen passes the roster model as --model only for modelSource flag or a legacy row whose model differs from
#      the mode-off lookup; otherwise the launcher
#      resolves it again (cost mode on: sonnet; off: opus). Same for desks up --resume and the desk --fresh path.
#  (3) with the mode on, a plain reopen of a claude lane whose last main-thread assistant usage (input + cache read +
#      cache creation) is over cost_fresh_context_tokens reopens --fresh from a handoff; everything else resumes.
#  (4) an explicit reopen runs the spend guard (FAIL over the cap without --yes); --for-message and restore never do.
#  (5) wording says "cost mode" where the value came from the cost-mode preset.
# Private tmux server, temp state and homes, a fake FLEET_BIN that records argv, and a stub claude for real launches.
# COST_LC_TEST_KIT runs another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${COST_LC_TEST_KIT:-$HERE/..}
FLEET=$KIT/bin/fleet
LC=$KIT/bin/fleet-lifecycle
FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/costlc.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=costlc-$$
export FLEET_TMUX_SESSION=cml
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_PARK_CC_GAP=0.1  # the parked panes run `sleep 600`, which the first C-c already ends
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_COST_MODE
unset FLEET_COST_NOW FLEET_AUTO_NOW
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
NOFILE=$T/absent/roles.toml
export FLEET_ROLES_FILE=$NOFILE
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

# stub claude (paths baked in: a tmux window does not inherit this shell's env): record argv per lane, then idle
cat > "$T/bin/claude" <<EOF
#!/usr/bin/env bash
n=; prev=
for a in "\$@"; do [ "\$prev" = -n ] && n=\$a; prev=\$a; done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
printf '> '
sleep 600
EOF
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
# a fake fleet: records each call, launches nothing (a desk reopen then falls back to the plain launch, also recorded)
cat > "$T/bin/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/bin/fakefleet"

R=$FLEET_STATE/roster.json
printf '{}\n' > "$R"
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] | if . == null then "" else tostring end' "$R"; }
rhas() { jq -r --arg n "$1" --arg f "$2" '.[$n] | has($f)' "$R"; }
rset() { jq --arg n "$1" --argjson x "$2" '.[$n] += $x' "$R" > "$R.t" && mv "$R.t" "$R"; }
rdel() { jq --arg n "$1" --arg f "$2" '.[$n] |= del(.[$f])' "$R" > "$R.t" && mv "$R.t" "$R"; }
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
. "$(dirname "$0")/lane_pane.sh"
mkwin() { tm new-window -d -P -F '#{pane_id}' -t "$FLEET_TMUX_SESSION:" -n "$1" "$(lane_cmd "$FLEET_STATE" "$1")"; }
alive() { tm list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$1 0"; }
addlane() { # name cli role sid pane [extra-json]
  local x=${6:-}; [ -n "$x" ] || x='{}'
  jq --arg n "$1" --arg c "$2" --arg r "$3" --arg s "$4" --arg p "$5" --arg d "$W" --argjson x "$x" \
    '.[$n] = ({name:$n,cli:$c,role:$r,mode:"desk",pane:$p,session_id:(if $s=="" then null else $s end),port:null,dir:$d,model:"opus",pid:null,at:"2026-01-01T00:00:00Z"} + $x)' \
    "$R" > "$R.t" && mv "$R.t" "$R"
}
mode_on() { printf '{"on": true, "since": "2026-11-30T10:00:00Z", "by": "test", "parts": ["model", "wake", "idle_park", "auto"]}\n' > "$FLEET_STATE/cost-mode.json"; }
mode_off() { printf '{"on": false}\n' > "$FLEET_STATE/cost-mode.json"; }
tickw() { "$LC" tick --no-hooks 2>/dev/null | grep '^WARN desks down' || true; }
plan() { "$LC" restore --dry-run --no-proof 2>&1; }
up_dry() { "$FLEET" desks up --no-proof --dir "$W" --dry-run "$@" 2>&1 | tr -d '\\'; }
dstatus() { "$FLEET" desks status 2>/dev/null; }
wfile() { printf '%s\n' "$2" > "$1"; }
# transcript SID with one user line, then the given extra lines
mkt() { local sid=$1; shift
  { printf '{"type":"user","message":{"role":"user","content":"Fix the widget loop in acme/widget"}}\n'
    for l in "$@"; do printf '%s\n' "$l"; done; } > "$FLEET_CLAUDE_HOME/projects/slug/$sid.jsonl"
}
asst() { # input cache_read cache_creation [sidechain]
  printf '{"type":"assistant","isSidechain":%s,"message":{"role":"assistant","content":[{"type":"text","text":"working on the widget"}],"usage":{"input_tokens":%s,"cache_read_input_tokens":%s,"cache_creation_input_tokens":%s,"output_tokens":300}}}' \
    "${4:-false}" "$1" "$2" "$3"
}
COMPACT='{"type":"system","subtype":"compact_boundary","content":"Conversation compacted","isSidechain":false}'
lastfake() { tail -1 "$T/fake.log" 2>/dev/null; }
reopen() { FLEET_BIN=$T/bin/fakefleet "$LC" reopen "$@" 2>&1; }
park_row() { rset "$1" '{"status":"parked"}'; }

# ============================================================ (1) the idleParked stamp
cp "$FIX/claude-achieved.jsonl" "$FLEET_CLAUDE_HOME/projects/slug/$(uid 81).jsonl"
for d in route:ROUTE decide:DECIDE auth:AUTH watch:WATCH learn:LEARN browse:BROWSE listen:LISTEN outbox:OUTBOX; do  # #230: OUTBOX is a default desk
  addlane "${d#*:}" claude "${d%%:*}" "$(uid 81)" "$(mkwin "${d#*:}")"
done
addlane WK1 claude worker "$(uid 81)" "$(mkwin WK1)" '{"mode":"goal"}'
NOW=$(date +%s); IDLE16=$((NOW + 960))
eq "(1) control: eight live desks, no desks-down warning" "" "$(tickw)"
mode_on
eq "(1) cost mode on: AUTH idle 16 min gets park (preset idle_park 15m)" park \
  "$(FLEET_NOW=$IDLE16 "$LC" tick --json --no-hooks | jq -r '.[]|select(.name=="AUTH")|.action')"
out=$("$LC" park AUTH --no-compact 2>&1); rc=$?
eq "(1) park AUTH under the cost mode exits 0" 0 "$rc"
eq "(1) park AUTH stamps idleParked true" true "$(rget AUTH idleParked)"
out=$("$LC" park WK1 --no-compact --force 2>&1); rc=$?
eq "(1) park worker WK1 exits 0" 0 "$rc"
eq "(1) a parked worker gets no idleParked stamp" false "$(rhas WK1 idleParked)"
eq "(1) mode on: the idle-parked AUTH is not a desks-down warning" "" "$(tickw)"

mode_off
eq "(1) mode OFF after the park: still no desks-down warning" "" "$(tickw)"
out=$(plan)
t "(1) mode off: restore plan skips AUTH as parked by design" bash -c 'printf "%s\n" "$1" | grep -qx "AUTH  skip  desk parked (idle-parked); a message reopens it"' _ "$out" \
  || printf '    %s\n' "$(printf '%s\n' "$out" | grep '^AUTH')"
out=$(up_dry)
t "(1) mode off: desks up does not launch AUTH" bash -c '! printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$out"
t "(1) mode off: desks up says AUTH is parked" has "$out" "AUTH parked (idle-parked): a message reopens it"
out=$(up_dry --resume)
t "(1) mode off: desks up --resume does not launch or resume AUTH" bash -c '! printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$out"
t "(1) mode off: desks status AUTH parked" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH  *parked (idle-parked): a message reopens it"' _ "$(dstatus)"

# legacy row (no stamp): today's rule, parked AND idle_park set now
rdel AUTH idleParked
eq "(1) legacy row, mode off: today's warning" "WARN desks down: deskA (AUTH missing); run fleet desks up" "$(tickw)"
mode_on
eq "(1) legacy row, mode on: parked by design" "" "$(tickw)"
t "(1) legacy row, mode on: restore reason names the cost mode" bash -c 'printf "%s\n" "$1" | grep -qx "AUTH  skip  desk parked (cost mode idle_park); a message reopens it"' _ "$(plan)"
t "(1) legacy row, mode on: desks up names the cost mode" has "$(up_dry)" "AUTH parked (cost mode idle_park): a message reopens it"
t "(1) legacy row, mode on: desks status names the cost mode" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH  *parked (cost mode idle_park): a message reopens it"' _ "$(dstatus)"
# an explicit false stamp wins over the current idle_park (a desk that went down without an idle park)
rset AUTH '{"idleParked":false}'
eq "(1) idleParked false, mode on: the parked AUTH warns" "WARN desks down: deskA (AUTH missing); run fleet desks up" "$(tickw)"
t "(1) idleParked false, mode on: desks up launches AUTH" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .* launch .*--role auth "' _ "$(up_dry)"
rset AUTH '{"idleParked":true}'

# roles.toml idle_park, then the user deletes it
mode_off
rset AUTH "{\"status\":\"live\",\"pane\":\"$(mkwin AUTH)\"}"
wfile "$T/park.toml" '[idle_park]
auth = "15m"'
out=$(FLEET_ROLES_FILE=$T/park.toml "$LC" park AUTH --no-compact 2>&1); rc=$?
eq "(1) park AUTH under roles.toml idle_park exits 0" 0 "$rc"
eq "(1) roles.toml park stamps idleParked true" true "$(rget AUTH idleParked)"
t "(1) roles.toml source: restore reason keeps the roles.toml text" bash -c 'printf "%s\n" "$1" | grep -qx "AUTH  skip  desk parked (roles.toml idle_park); a message reopens it"' _ "$(FLEET_ROLES_FILE=$T/park.toml plan)"
eq "(1) idle_park deleted from roles.toml: still no desks-down warning" "" "$(tickw)"
t "(1) idle_park deleted: restore still skips AUTH" bash -c 'printf "%s\n" "$1" | grep -q "^AUTH  skip  desk parked"' _ "$(plan)"

# a message / reopen still brings it back, and the reopen clears the stamp
: > "$T/fake.log"
out=$(reopen AUTH --for-message); rc=$?
eq "(1) reopen AUTH --for-message exits 0" 0 "$rc"
eq "(1) reopen AUTH goes through desks up --reopen" "desks up --only AUTH --reopen AUTH" "$(head -1 "$T/fake.log" | cut -d' ' -f1-6)"
eq "(1) reopen AUTH: status live" live "$(rget AUTH status)"
eq "(1) reopen AUTH clears the stamp" false "$(rget AUTH idleParked)"

# cleanup --apply marks dead live rows parked: a desk only gets the stamp when idle_park is set at that moment
mode_on
tm kill-pane -t "$(rget WATCH pane)"; tm kill-pane -t "$(rget ROUTE pane)"
out=$("$LC" cleanup --apply 2>&1); rc=$?
eq "(1) cleanup --apply exits 0" 0 "$rc"
t "(5) cleanup header names both idle_park sources" has "$out" "(5b) standing desks idle past their idle_park (roles.toml or cost mode; issues #143, #147):"
eq "(1) cleanup: dead WATCH marked parked" parked "$(rget WATCH status)"
eq "(1) cleanup: dead WATCH with idle_park (cost mode) stamped true" true "$(rget WATCH idleParked)"
eq "(1) cleanup: dead ROUTE stamped false (never idle-parked)" false "$(rget ROUTE idleParked)"
w=$(tickw)
t "(1) cleanup: ROUTE still warns" has "$w" "ROUTE missing"
t "(1) cleanup: WATCH does not" hasnot "$w" "WATCH"

# ============================================================ (2) reopen re-resolves the model
mode_on
SM=$(uid 82); mkt "$SM" "$(asst 100 1000 100)"
addlane M1 claude worker "$SM" "" '{"status":"parked","mode":"goal","model":"opus","modelSource":"kit"}'
addlane M2 claude worker "$SM" "" '{"status":"parked","mode":"goal","model":"opus","modelSource":"flag"}'
addlane M30 claude worker "$SM" "" '{"status":"parked","mode":"goal","model":"haiku"}'
addlane M50 claude worker "$SM" "" '{"status":"parked","mode":"goal","model":"opus"}'
addlane M4 claude worker "$SM" "" '{"status":"parked","mode":"goal","model":"opus","modelSource":"cost-mode"}'
for n in M1 M4 M50; do
  : > "$T/fake.log"; out=$(reopen "$n")
  t "(2) $n (modelSource $(rget $n modelSource)): no --model, the launcher resolves it" bash -c 'printf "%s" "$1" | grep -q " $2 resume " && ! printf "%s" "$1" | grep -q -- "--model"' _ "$(lastfake)" "$n" \
    || printf '    %s\n' "$(lastfake)" "$out"
done
for x in M2:opus M30:haiku; do n=${x%%:*}
  : > "$T/fake.log"; out=$(reopen "$n")
  t "(2) $n (modelSource $(rget $n modelSource), model ${x#*:}): keeps --model ${x#*:}" bash -c 'printf "%s" "$1" | grep -q -- "--model $3 .* $2 resume "' _ "$(lastfake)" "$n" "${x#*:}" \
    || printf '    %s\n' "$(lastfake)"
done
# desk --fresh path
mkdir -p "$FLEET_STATE/handoff"; printf 'Was: AUTH\n' > "$FLEET_STATE/handoff/AUTH.md"
rset AUTH '{"status":"parked","model":"opus","modelSource":"kit"}'
: > "$T/fake.log"; out=$(reopen AUTH --fresh)
t "(2) desk --fresh, modelSource kit: desks up without --model" bash -c 'printf "%s" "$1" | grep -q -- "--handoff" && ! printf "%s" "$1" | grep -q -- "--model"' _ "$(head -1 "$T/fake.log")" \
  || printf '    %s\n' "$(head -1 "$T/fake.log")"
rset AUTH '{"status":"parked","modelSource":"flag"}'
: > "$T/fake.log"; out=$(reopen AUTH --fresh)
t "(2) desk --fresh, modelSource flag: desks up --model opus" bash -c 'printf "%s" "$1" | grep -q -- "--model opus"' _ "$(head -1 "$T/fake.log")"
# desks up --resume (fleet-desks launch_desk)
rset AUTH '{"status":"live","pane":"%999","modelSource":"kit","idleParked":false}'
out=$(up_dry --resume --only AUTH)
t "(2) desks up --resume, modelSource kit: resume line has no --model" bash -c 'l=$(printf "%s\n" "$1" | grep "^would run: .* launch .* AUTH resume "); [ -n "$l" ] && ! printf "%s" "$l" | grep -q -- "--model"' _ "$out" \
  || printf '    %s\n' "$out"
rset AUTH '{"modelSource":"flag"}'
out=$(up_dry --resume --only AUTH)
t "(2) desks up --resume, modelSource flag: resume line keeps --model opus" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .*--model opus .* AUTH resume "' _ "$out"
rdel AUTH modelSource
out=$(up_dry --resume --only AUTH)
t "(2) desks up --resume, legacy row opus (the mode-off lookup): resume line has no --model" bash -c 'l=$(printf "%s\n" "$1" | grep "^would run: .* launch .* AUTH resume "); [ -n "$l" ] && ! printf "%s" "$l" | grep -q -- "--model"' _ "$out"
rset AUTH '{"model":"haiku"}'
out=$(up_dry --resume --only AUTH)
t "(2) desks up --resume, legacy row haiku: resume line keeps --model haiku" bash -c 'printf "%s\n" "$1" | grep -q "^would run: .*--model haiku .* AUTH resume "' _ "$out"
rset AUTH '{"model":"opus"}'

# real launches through bin/fleet with the stub claude: mode on -> sonnet, flag -> kept, mode off -> opus
SR=$(uid 83); mkt "$SR" "$(asst 100 1000 100)"
addlane R1 claude worker "$SR" "" '{"status":"parked","mode":"goal","model":"opus","modelSource":"kit"}'
SR2=$(uid 84); mkt "$SR2" "$(asst 100 1000 100)"
addlane R2 claude worker "$SR2" "" '{"status":"parked","mode":"goal","model":"opus","modelSource":"flag"}'
argmodel() { awk 'p {print; exit} $0=="--model" {p=1}' "$T/argv/$1" 2>/dev/null; }
waitargv() { for i in $(seq 1 50); do [ -s "$T/argv/$1" ] && break; sleep 0.2; done; }
mode_on
rm -f "$T/argv/R1"; out=$(FLEET_NO_DESKS=1 "$LC" reopen R1 --no-proof 2>&1); rc=$?
eq "(2) real reopen R1 (kit, mode on) exits 0" 0 "$rc" ; [ "$rc" = 0 ] || printf '    %s\n' "$out"
waitargv R1
eq "(2) real reopen R1, cost mode on: claude got --model sonnet" sonnet "$(argmodel R1)"
rm -f "$T/argv/R2"; out=$(FLEET_NO_DESKS=1 "$LC" reopen R2 --no-proof 2>&1); rc=$?
waitargv R2
eq "(2) real reopen R2 (explicit --model lane), mode on: keeps opus" opus "$(argmodel R2)"
tm kill-pane -t "$(rget R1 pane)" 2>/dev/null; rset R1 '{"status":"parked","modelSource":"kit"}'
mode_off
rm -f "$T/argv/R1"; out=$(FLEET_NO_DESKS=1 "$LC" reopen R1 --no-proof 2>&1); rc=$?
waitargv R1
eq "(2) real reopen R1, cost mode off again: claude got --model opus" opus "$(argmodel R1)"

# ============================================================ (3) fresh past the context threshold
mode_on
S1=$(uid 91); mkt "$S1" "$(asst 1000 100000 29000)"                       # 130000
S2=$(uid 92); mkt "$S2" "$(asst 1000 100000 9000)"                        # 110000
S3=$(uid 93); mkt "$S3" "$(asst 1000 100000 29000)" "$COMPACT"            # compacted after the big turn
S4=$(uid 94); mkt "$S4" "$(asst 1000 40000 9000)" "$(asst 1000 190000 9000 true)"   # main 50000, sidechain 200000
S5=$(uid 95)                                                              # no transcript
for x in F1:$S1 F2:$S2 F3:$S3 F4:$S4 F5:$S5; do
  addlane "${x%%:*}" claude worker "${x#*:}" "" '{"status":"parked","mode":"goal","modelSource":"kit"}'
done
HF=$FLEET_STATE/handoff/F1.md
: > "$T/fake.log"; out=$(reopen F1); rc=$?
eq "(3) reopen F1 (130000 > 120000) exits 0" 0 "$rc"
t "(3) reopen F1 says why it starts fresh" has "$out" "reopen F1 fresh: context 130000 tokens > cost mode threshold 120000 (handoff $HF)" \
  || printf '    %s\n' "$out"
eq "(3) reopen F1 launches on the handoff" "F1 prompt $HF" "$(lastfake | awk '{print $(NF-2), $(NF-1), $NF}')"
t "(3) the handoff was written" grep -q "^Was: F1" "$HF"
park_row F1; mode_off
: > "$T/fake.log"; out=$(reopen F1)
eq "(3) control, mode off: F1 resumes its session" "F1 resume $S1" "$(lastfake | awk '{print $(NF-2), $(NF-1), $NF}')"
t "(3) control, mode off: no fresh line" hasnot "$out" "fresh: context"
mode_on
for x in F2:$S2 F3:$S3 F4:$S4 F5:$S5; do
  : > "$T/fake.log"; out=$(reopen "${x%%:*}")
  eq "(3) ${x%%:*} resumes (under the threshold, compacted, sidechain only, or no transcript)" "${x%%:*} resume ${x#*:}" "$(lastfake | awk '{print $(NF-2), $(NF-1), $NF}')"
done
park_row F2
wfile "$T/thr.toml" 'cost_fresh_context_tokens = 100000'
: > "$T/fake.log"; out=$(FLEET_ROLES_FILE=$T/thr.toml reopen F2)
t "(3) roles.toml threshold 100000: F2 (110000) starts fresh" has "$out" "reopen F2 fresh: context 110000 tokens > cost mode threshold 100000"
# a message-driven reopen benefits too
park_row F1
: > "$T/fake.log"; out=$(reopen F1 --for-message)
t "(3) --for-message reopen of F1 starts fresh too" has "$out" "reopen F1 fresh: context 130000"
# a stale handoff (older than the transcript) is regenerated
park_row F1; printf 'STALE\n' > "$HF"; touch -t 202601010000 "$HF"
: > "$T/fake.log"; out=$(reopen F1)
t "(3) a stale handoff is regenerated" bash -c '! grep -q STALE "$1" && grep -q "^Was: F1" "$1"' _ "$HF"
# explicit --fresh: unchanged, no threshold line
park_row F1
: > "$T/fake.log"; out=$(reopen F1 --fresh)
t "(3) --fresh: no threshold line" hasnot "$out" "fresh: context"
# a handoff that can't be written never blocks: WARN, then the plain resume
park_row F1; mv "$FLEET_STATE/handoff" "$T/handoff.keep"; printf 'x\n' > "$FLEET_STATE/handoff"
: > "$T/fake.log"; out=$(reopen F1); rc=$?
eq "(3) handoff failure: reopen still exits 0" 0 "$rc"
eq "(3) handoff failure: F1 resumes its session" "F1 resume $S1" "$(lastfake | awk '{print $(NF-2), $(NF-1), $NF}')"
t "(3) handoff failure: a WARN says so" bash -c 'printf "%s" "$1" | grep -q "^WARN .*F1"' _ "$out"
rm -f "$FLEET_STATE/handoff"; mv "$T/handoff.keep" "$FLEET_STATE/handoff"
# a non-claude lane is untouched
addlane C1 codex worker "$(uid 96)" "" '{"status":"parked","mode":"goal"}'
: > "$T/fake.log"; out=$(reopen C1)
eq "(3) codex lane resumes" "C1 resume $(uid 96)" "$(lastfake | awk '{print $(NF-2), $(NF-1), $NF}')"

# Both explicit and automatic fresh reopen continue reservations from the previous session.
BP=$FLEET_STATE/browse/tab-reservations.json
mkdir -p "$(dirname "$BP")"
cp "$T/bin/fakefleet" "$T/bin/fakefleet.saved"
cat > "$T/bin/fakefleet" <<'STUB'
#!/usr/bin/env bash
set -eu
last=("${@: -3}")
test "${last[1]}" = prompt
python3 "$FLEET_TEST_LIB/fleet_roster.py" merge "${last[0]}" '{"session_id":"fresh-session","status":"live"}'
STUB
export FLEET_TEST_LIB=$HERE/../lib
for mode in automatic explicit; do
  rset F1 "{\"session_id\":\"$S1\",\"status\":\"parked\",\"laneId\":\"fixture-f1\"}"
  jq -n '
    {keep:{lane:"F1",laneId:"fixture-f1",endpoint:"fixture",instance:"fixture",label:"F1",state:"parked",
           target:null,createdAt:1,lastUsed:1,url:"https://example.test/saved"}}
    | .unrelated = (.keep | .laneId = "retired-lane")' > "$BP"
  if [ "$mode" = explicit ]; then
    out=$(reopen F1 --fresh)
  else
    out=$(reopen F1)
  fi
  eq "(3) $mode fresh reopen publishes the replacement session" fresh-session \
    "$(jq -r .F1.session_id "$FLEET_STATE/roster.json")"
  eq "(3) $mode fresh reopen keeps only its own saved tab" 'keep' \
    "$(FLEET_NAME=F1 "$FLEET" browse tabs list --json | jq -r 'keys | join(" ")')"
  eq "(3) $mode fresh reopen retains the saved address" 'https://example.test/saved' \
    "$(jq -r '.keep.url' "$BP")"
done
mv "$T/bin/fakefleet.saved" "$T/bin/fakefleet"
rm "$BP"

# ============================================================ (4) spend guard on an explicit reopen only
mode_on
wfile "$T/cap.toml" 'cost_cap = 10
cost_source = "echo 20"'
export FLEET_ROLES_FILE=$T/cap.toml
SG=$(uid 97); mkt "$SG" "$(asst 100 1000 100)"
addlane G1 claude worker "$SG" "" '{"status":"parked","mode":"goal","modelSource":"kit"}'
: > "$T/fake.log"; out=$(reopen G1); rc=$?
eq "(4) over the cap: explicit reopen exits 1" 1 "$rc"
t "(4) over the cap: the guard's FAIL line" has "$out" "FAIL spend 20 of cap 10 today (cost mode): pass --yes to launch anyway"
eq "(4) over the cap: G1 stays parked" parked "$(rget G1 status)"
eq "(4) over the cap: nothing launched" "" "$(cat "$T/fake.log")"
: > "$T/fake.log"; out=$(reopen G1 --yes); rc=$?
eq "(4) --yes: reopen exits 0" 0 "$rc"
t "(4) --yes: the over-the-cap WARN" has "$out" "launching anyway (--yes)"
eq "(4) --yes: G1 live" live "$(rget G1 status)"
park_row G1
: > "$T/fake.log"; out=$(reopen G1 --for-message); rc=$?
eq "(4) --for-message is never gated: exits 0" 0 "$rc"
t "(4) --for-message: no guard line" hasnot "$out" "spend 20 of cap"
rset G1 '{"status":"parked","restorePending":true}'
: > "$T/fake.log"; out=$(FLEET_BIN=$T/bin/fakefleet "$LC" restore --no-proof 2>&1); rc=$?
t "(4) restore is never gated: G1 restored" has "$out" "OK restored G1" || printf '    %s\n' "$out"
t "(4) restore: no guard line" hasnot "$out" "spend 20 of cap"
park_row G1; mode_off
: > "$T/fake.log"; out=$(reopen G1); rc=$?
eq "(4) control, mode off: reopen exits 0" 0 "$rc"
park_row G1; mode_on
wfile "$T/cap.toml" 'cost_cap = 10
cost_source = "echo 5"'
: > "$T/fake.log"; out=$(reopen G1); rc=$?
eq "(4) control, under the cap: reopen exits 0" 0 "$rc"
export FLEET_ROLES_FILE=$NOFILE

# ============================================================ (5) wording
. "$HERE/kit_0x.sh"  # the old desks: a 0.x kit, also when this tree is 1.x
FLEET=$(kit_0x "$FLEET" "$T")
S6=$T/state6; mkdir -p "$S6"; printf '{}\n' > "$S6/roster.json"
printf '{"on": true}\n' > "$S6/cost-mode.json"
out=$(FLEET_STATE=$S6 up_dry --only WATCH)
t "(5) fresh WATCH brief: Wake (cost mode): event" has "$out" "Wake (cost mode): event." || printf '    %s\n' "$out"
out=$(FLEET_STATE=$S6 up_dry --only LISTEN)
t "(5) live-nudge: wake event (cost mode)" has "$out" "LISTEN wake is event (cost mode): live-nudge watcher not started"
wfile "$T/wake.toml" '[wake]
watch = "event"
listen = "event"'
out=$(FLEET_STATE=$S6 FLEET_ROLES_FILE=$T/wake.toml up_dry --only WATCH)
t "(5) control, roles.toml wake: Wake (roles.toml): event" has "$out" "Wake (roles.toml): event."
out=$(FLEET_STATE=$S6 FLEET_ROLES_FILE=$T/wake.toml up_dry --only LISTEN)
t "(5) control, roles.toml wake: live-nudge (roles.toml)" has "$out" "LISTEN wake is event (roles.toml): live-nudge watcher not started"
cat > "$T/renew" <<'EOF'
#!/usr/bin/env bash
echo '{"ref":"acme/widget token"}'
EOF
chmod +x "$T/renew"
cat > "$T/hooks.py" <<'EOF'
import sys
sys.path.insert(0, sys.argv[1])
import fleet_tick_hooks as h
sent = []
h._send = lambda frm, to, text, timeout=None: (sent.append(text), (True, ""))[1]
lanes = [{"name": "AUTH", "role": "auth", "status": "live", "paneAlive": True, "lastActive": 0}]
h._expiry_wake(lanes, h.fleet_roles.load()[0], h._now(), {}, lambda ln: None)
print(sent[0] if sent else "(none)")
EOF
w=$(FLEET_STATE=$S6 FLEET_TICK_HOOKS_RENEW=$T/renew python3 "$T/hooks.py" "$KIT/lib" 2>&1)
eq "(5) expiry wake text names the cost mode" "WAKE (cost mode wake expiry): 1 git-host token(s) near their renew window; run fleet auth renew." "$w"
wfile "$T/auth.toml" '[wake]
auth = "expiry"'
rm -f "$S6/wake.json"
w=$(FLEET_STATE=$S6 FLEET_ROLES_FILE=$T/auth.toml FLEET_TICK_HOOKS_RENEW=$T/renew python3 "$T/hooks.py" "$KIT/lib" 2>&1)
eq "(5) control, roles.toml: expiry wake text keeps roles.toml" "WAKE (roles.toml wake expiry): 1 git-host token(s) near their renew window; run fleet auth renew." "$w"

echo "---"
if [ "$FAILS" = 0 ]; then echo "PASS test_cost_mode_lifecycle.sh: all assertions"; exit 0; fi
echo "FAIL test_cost_mode_lifecycle.sh: $FAILS failed"; exit 1
