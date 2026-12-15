#!/usr/bin/env bash
# Issue #799 (follow-up to #792): after the Claude login changed to another account, every kit path that starts a lane
# fresh from $FLEET_STATE/handoff/NAME.md hands it a pointer-only handoff (goal file and inbox, no quoted transcript):
#  (1) fleet reopen NAME --fresh with no handoff on disk (a worker, and a standing desk's own path)
#  (2) the cost mode's fresh reopen past cost_fresh_context_tokens
#  (3) retire handoffs: fleet handoff NAME, and fleet restore's handoff pass for a dead desk
#  (4) a quoting handoff written BEFORE the swap is rewritten when a fresh start reads it after the swap
# Controls: the same account, a transcript with no session-owner row, and no readable login keep the quoting handoff.
# Private tmux server, temp state and homes, a fake FLEET_BIN that records argv. FRESH_ACCT_TEST_KIT runs another tree
# (the red run). Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=${FRESH_ACCT_TEST_KIT:-$HERE/..}
LC=$KIT/bin/fleet-lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/freshacct.XXXXXX")
. "$(dirname "$0")/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=freshacct-$$
export FLEET_TMUX_SESSION=fac
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_CLAUDE_JSON=$T/claude.json
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/cfg
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_TICK_NO_UNREAD=1
export FLEET_ROLES_FILE=$T/absent/roles.toml
unset FLEET_ROLE FLEET_NAME TMUX FLEET_BIN FLEET_NO_DESKS FLEET_QUIET_SECS FLEET_PARK_WAIT FLEET_TAB_WARN FLEET_COST_MODE
unset FLEET_COST_NOW FLEET_AUTO_NOW CLAUDE_CONFIG_DIR
W=$T/work
P=$FLEET_CLAUDE_HOME/projects/slug
mkdir -p "$FLEET_STATE/inbox" "$P" "$CODEX_HOME" "$KIRO_HOME" "$W" "$T/bin" "$FLEET_CONFIG_DIR"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
SAID=SENTINEL-ASSISTANT-said-this
ASKED=SENTINEL-USER-asked-this
TOUCHED=/tmp/SENTINEL-FILE-touched.txt
# quotes FILE -> "quotes" when all three sentinels are in it, "pointers" when none is and it names the inbox, else "mixed"
kind() {
  local f=$1 n=0 s
  [ -s "$f" ] || { echo missing; return; }
  for s in "$SAID" "$ASKED" "$TOUCHED"; do grep -qF -- "$s" "$f" && n=$((n+1)); done
  if [ "$n" = 3 ]; then echo quotes
  elif [ "$n" = 0 ] && grep -qF -- "$FLEET_STATE/inbox/" "$f"; then echo pointers
  else echo "mixed($n)"; fi
}
ctl=$(FAILS=0; eq inner a b; echo "inner_fails=$FAILS")
eq "control: a failing check prints FAIL and counts it" 2 "$(printf '%s\n' "$ctl" | grep -c '^FAIL inner\|inner_fails=1')"

cat > "$T/bin/fakefleet" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$T/fake.log"
exit 0
EOF
chmod +x "$T/bin/fakefleet"

ACCT_A=aaaaaaaa-0000-4000-8000-00000000000a
ACCT_B=bbbbbbbb-0000-4000-8000-00000000000b
ORG=0fff0000-0000-4000-8000-000000000001
signin() { printf '{"oauthAccount":{"accountUuid":"%s","organizationUuid":"%s"}}\n' "$1" "$ORG" > "$FLEET_CLAUDE_JSON"; }
R=$FLEET_STATE/roster.json
printf '{}\n' > "$R"
rset() { jq --arg n "$1" --argjson x "$2" '.[$n] += $x' "$R" > "$R.t" && mv "$R.t" "$R"; }
uid() { printf '00000000-0000-4000-8000-%012d' "$1"; }
addlane() { # name role sid [extra-json]
  local x=${4:-}; [ -n "$x" ] || x='{}'
  jq --arg n "$1" --arg r "$2" --arg s "$3" --arg d "$W" --argjson x "$x" \
    '.[$n] = ({name:$n,cli:"claude",role:$r,mode:"goal",pane:"",session_id:$s,port:null,dir:$d,model:"opus",pid:null,status:"parked",at:"2026-01-01T00:00:00Z"} + $x)' \
    "$R" > "$R.t" && mv "$R.t" "$R"
}
# transcript SID OWNER [input cache_read cache_creation]: a session-owner row for OWNER (none when "-"), a user line,
# an assistant line that writes a file, with the given main-thread usage (default small)
mkt() {
  local sid=$1 owner=$2
  { [ "$owner" = - ] || printf '{"type":"session-owner","accountUuid":"%s","organizationUuid":"%s"}\n' "$owner" "$ORG"
    printf '{"type":"user","message":{"role":"user","content":"%s"}}\n' "${USERMSG:-$ASKED}"
    printf '{"type":"assistant","isSidechain":false,"message":{"role":"assistant","content":[{"type":"text","text":"%s"},{"type":"tool_use","name":"Write","input":{"file_path":"%s","content":"x"}}],"usage":{"input_tokens":%s,"cache_read_input_tokens":%s,"cache_creation_input_tokens":%s,"output_tokens":10}}}\n' \
      "$SAID" "$TOUCHED" "${3:-100}" "${4:-0}" "${5:-0}"
  } > "$P/$sid.jsonl"
}
hf() { printf '%s' "$FLEET_STATE/handoff/$1.md"; }
reopen() { FLEET_BIN=$T/bin/fakefleet "$LC" reopen "$@" 2>&1; }
mode_on() { printf '{"on": true, "since": "2026-11-30T10:00:00Z", "by": "test", "parts": ["model", "wake", "idle_park", "auto"]}\n' > "$FLEET_STATE/cost-mode.json"; }
mode_off() { printf '{"on": false}\n' > "$FLEET_STATE/cost-mode.json"; }
mode_off

# ============================================================ (1) reopen --fresh with no handoff on disk
signin "$ACCT_B"
mkt "$(uid 1)" "$ACCT_A"; addlane FA1 worker "$(uid 1)"      # started under A, B signed in now
mkt "$(uid 2)" "$ACCT_B"; addlane FA2 worker "$(uid 2)"      # control: same account
mkt "$(uid 3)" -;         addlane FA3 worker "$(uid 3)"      # control: no owner row, the account is unknown
out=$(reopen FA1 --fresh)
eq "(1) worker, account changed: reopen --fresh launches on the handoff" "FA1 prompt $(hf FA1)" "$(tail -1 "$T/fake.log" | awk '{print $(NF-2), $(NF-1), $NF}')"
eq "(1) worker, account changed: the handoff holds pointers only" pointers "$(kind "$(hf FA1)")"
reopen FA2 --fresh >/dev/null
eq "(1) control, same account: the handoff still quotes" quotes "$(kind "$(hf FA2)")"
reopen FA3 --fresh >/dev/null
eq "(1) control, no owner row: the handoff still quotes" quotes "$(kind "$(hf FA3)")"
# a standing desk's own --fresh path (desks up --handoff, then the plain-launch fallback)
mkt "$(uid 4)" "$ACCT_A"; addlane AUTH auth "$(uid 4)" '{"mode":"desk"}'
reopen AUTH --fresh >/dev/null
eq "(1) desk AUTH, account changed: the handoff holds pointers only" pointers "$(kind "$(hf AUTH)")"
# no readable login (an API key): unknown, so quoting stays
rm -f "$(hf FA1)"; rset FA1 '{"status":"parked"}'; rm -f "$FLEET_CLAUDE_JSON"
reopen FA1 --fresh >/dev/null
eq "(1) control, no readable login: the handoff still quotes" quotes "$(kind "$(hf FA1)")"
signin "$ACCT_B"

# ============================================================ (2) the cost mode's fresh reopen
mode_on
mkt "$(uid 11)" "$ACCT_A" 1000 100000 29000; addlane FC1 worker "$(uid 11)" '{"modelSource":"kit"}'   # 130000
mkt "$(uid 12)" "$ACCT_B" 1000 100000 29000; addlane FC2 worker "$(uid 12)" '{"modelSource":"kit"}'
: > "$T/fake.log"; out=$(reopen FC1)
eq "(2) cost mode, account changed: reopen starts fresh on the handoff" "FC1 prompt $(hf FC1)" "$(tail -1 "$T/fake.log" | awk '{print $(NF-2), $(NF-1), $NF}')"
eq "(2) cost mode, account changed: the handoff holds pointers only" pointers "$(kind "$(hf FC1)")"
reopen FC2 >/dev/null
eq "(2) control, cost mode same account: the handoff still quotes" quotes "$(kind "$(hf FC2)")"
mode_off

# ============================================================ (3) retire handoffs
mkt "$(uid 21)" "$ACCT_A"; addlane FR1 worker "$(uid 21)"
"$LC" handoff FR1 >/dev/null 2>&1
eq "(3) fleet handoff, account changed: pointers only" pointers "$(kind "$(hf FR1)")"
mkt "$(uid 22)" "$ACCT_B"; addlane FR2 worker "$(uid 22)"
"$LC" handoff FR2 >/dev/null 2>&1
eq "(3) control, fleet handoff same account: still quotes" quotes "$(kind "$(hf FR2)")"
# restore: a dead desk whose quoting handoff is newer than its transcript, written before the swap
mkt "$(uid 23)" "$ACCT_A"; addlane DECIDE decide "$(uid 23)" '{"mode":"desk","status":"live","pane":"%999"}'
mkt "$(uid 24)" "$ACCT_B"; addlane ROUTE route "$(uid 24)" '{"mode":"desk","status":"live","pane":"%998"}'
signin "$ACCT_A"; "$LC" handoff DECIDE >/dev/null 2>&1; signin "$ACCT_B"; "$LC" handoff ROUTE >/dev/null 2>&1
touch "$(hf DECIDE)" "$(hf ROUTE)"; touch -t 202601010000 "$P/$(uid 23).jsonl" "$P/$(uid 24).jsonl"
eq "(3) setup: DECIDE's pre-swap handoff quotes" quotes "$(kind "$(hf DECIDE)")"
: > "$T/fake.log"; out=$(FLEET_BIN=$T/bin/fakefleet "$LC" restore --no-proof 2>&1)
eq "(3) restore, account changed: the dead desk's handoff holds pointers only" pointers "$(kind "$(hf DECIDE)")"
eq "(3) control, restore same account: ROUTE's current handoff still quotes" quotes "$(kind "$(hf ROUTE)")"

# ============================================================ (4) a quoting handoff written before the swap
mkt "$(uid 31)" "$ACCT_A"; addlane FP1 worker "$(uid 31)"
signin "$ACCT_A"; "$LC" handoff FP1 >/dev/null 2>&1; signin "$ACCT_B"
eq "(4) setup: FP1's pre-swap handoff quotes" quotes "$(kind "$(hf FP1)")"
reopen FP1 --fresh >/dev/null
eq "(4) reopen --fresh after the swap rewrites it to pointers only" pointers "$(kind "$(hf FP1)")"
mode_on
mkt "$(uid 32)" "$ACCT_A" 1000 100000 29000; addlane FP2 worker "$(uid 32)" '{"modelSource":"kit"}'
signin "$ACCT_A"; "$LC" handoff FP2 >/dev/null 2>&1; signin "$ACCT_B"
touch -t 202601010000 "$P/$(uid 32).jsonl"
reopen FP2 >/dev/null
eq "(4) cost mode after the swap rewrites a current quoting handoff to pointers only" pointers "$(kind "$(hf FP2)")"
mode_off
mkt "$(uid 33)" "$ACCT_B"; addlane FP3 worker "$(uid 33)"
"$LC" handoff FP3 >/dev/null 2>&1; printf 'HAND-WRITTEN\n' >> "$(hf FP3)"
reopen FP3 --fresh >/dev/null
eq "(4) control, same account: an existing handoff is used as it is" 1 "$(grep -c HAND-WRITTEN "$(hf FP3)")"

# a desk's pre-swap handoff, then reopen --fresh after the swap (the desk branch of cmd_reopen)
rset AUTH '{"status":"parked","pane":""}'
signin "$ACCT_A"; "$LC" handoff AUTH >/dev/null 2>&1; signin "$ACCT_B"
eq "(4) setup: AUTH's pre-swap handoff quotes" quotes "$(kind "$(hf AUTH)")"
reopen AUTH --fresh >/dev/null
eq "(4) desk AUTH: reopen --fresh after the swap rewrites it to pointers only" pointers "$(kind "$(hf AUTH)")"

# ============================================================ (5) a quoting handoff that quotes the pointer sentence
# a goal-less lane fresh-started from a pointer handoff has that handoff's text as its last user message: the quoting
# handoff then holds the sentence too, and must still count as quoting
MARK="so this handoff carries no text from the old session"
USERMSG="$ASKED Was: FS1. You are a fresh start of lane FS1 (cli=claude role=worker dir=x). The Claude login changed to another account, $MARK. Start from the goal file and your inbox" \
  mkt "$(uid 41)" "$ACCT_A"
addlane FS1 worker "$(uid 41)"
signin "$ACCT_A"; "$LC" handoff FS1 >/dev/null 2>&1; signin "$ACCT_B"
eq "(5) setup: FS1's quoting handoff holds the pointer sentence" "quotes 1" "$(kind "$(hf FS1)") $(grep -cF "$MARK" "$(hf FS1)")"
reopen FS1 --fresh >/dev/null
eq "(5) reopen --fresh after the swap still rewrites it to pointers only" pointers "$(kind "$(hf FS1)")"

# ============================================================ (6) fleet desks up --handoff $FLEET_STATE/handoff
printf '#!/usr/bin/env bash\nprintf "> "\nsleep 600\n' > "$T/bin/claude"
chmod +x "$T/bin/claude"
mkt "$(uid 51)" "$ACCT_A"; addlane INBOX inbox "$(uid 51)" '{"mode":"desk","status":"parked","pane":""}'
signin "$ACCT_A"; "$LC" handoff INBOX >/dev/null 2>&1; signin "$ACCT_B"
eq "(6) setup: INBOX's pre-swap handoff quotes" quotes "$(kind "$(hf INBOX)")"
out=$(FLEET_CLAUDE_BIN=$T/bin/claude "$KIT/bin/fleet" desks up --only INBOX --handoff "$FLEET_STATE/handoff" --no-proof --dir "$W" 2>&1)
eq "(6) desks up --handoff starts INBOX on its handoff" 1 "$(printf '%s\n' "$out" | grep -c '^INBOX picks up handoff .*/state/handoff/INBOX\.md$')"
eq "(6) desks up --handoff after the swap rewrites it to pointers only" pointers "$(kind "$(hf INBOX)")"
mkt "$(uid 52)" "$ACCT_B"; addlane OUTBOX outbox "$(uid 52)" '{"mode":"desk","status":"parked","pane":""}'
"$LC" handoff OUTBOX >/dev/null 2>&1
FLEET_CLAUDE_BIN=$T/bin/claude "$KIT/bin/fleet" desks up --only OUTBOX --handoff "$FLEET_STATE/handoff" --no-proof --dir "$W" >/dev/null 2>&1
eq "(6) control, desks up --handoff same account: still quotes" quotes "$(kind "$(hf OUTBOX)")"

echo "FAILS=$FAILS"
[ "$FAILS" = 0 ]
