#!/usr/bin/env bash
# Lean tools, part 8 (#1166): a probe asks for a tool, waits for the answer without being stopped, and gets it with its
# session and its question kept. Real launches, parks and reopens in the test's own tmux, with a stub CLI.
#  (1) the ask  (2) 15 and 25 minutes of waiting, beside a probe that didn't ask and is stopped at the same moment
#  (3) yes: the tool, the session, the question  (4) idle after the answer: stopped as before  (5) no  (6) 30 minutes
#  (7) a yes and the close at the same moment  (8) what is never given  (9) a finished probe is not opened again
# PROBE_TOOLS_TEST_KIT runs another tree. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset SLASH_COMMAND_TOOL_CHAR_BUDGET ENABLE_CLAUDEAI_MCP_SERVERS CLAUDE_CODE_DISABLE_ARTIFACT CLAUDE_CONFIG_DIR TMUX TMUX_PANE
unset OPENCODE_CONFIG_CONTENT CODEX_CONFIG
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "${PROBE_TOOLS_TEST_KIT:-$HERE/..}" && pwd -P)
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/probeask.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
SOCK=probeask-$$
export FLEET_TMUX_SOCKET=$SOCK FLEET_TMUX_SESSION=probeask
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_CLAUDE_HOME=$T/claude-home FLEET_CLAUDE_MANAGED_DIRS=$T/managed
export FLEET_ROLES_FILE=$T/config/roles.toml FLEET_CLAUDE_JSON=$T/claude.json
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro XDG_CONFIG_HOME=$T/xdg FLEET_AGY_HOME=$T/agy
export FLEET_NO_DESKS=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_STOP_WAIT=0 FLEET_GOAL_REARM_SPAWN=0 FLEET_TOOLS_APPLY_SPAWN=0 FLEET_WAKE_QUIET=0 FLEET_PANE_RETRY=0
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$T/managed" "$CODEX_HOME" "$KIRO_HOME" \
  "$XDG_CONFIG_HOME" "$T/work" "$T/bin" "$T/run"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$SOCK" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

R=$FLEET_STATE/roster.json W=$T/work FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); return 1; fi; }
has() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "PASS $1"; else echo "FAIL $1 (no '$3' in: $2)"; FAILS=$((FAILS+1)); fi; }
hasnt() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "FAIL $1 ('$3' is in: $2)"; FAILS=$((FAILS+1)); else echo "PASS $1"; fi; }
waitfor() { local i; for i in $(seq 1 600); do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; done; return 1; }
ctl=$(FAILS=0; eq "inner" a b; has inner2 abc x; hasnt inner3 abc b; echo "inner_fails=$FAILS")
eq "control: a failing check prints FAIL and counts it" "inner_fails=3" "$(printf '%s\n' "$ctl" | tail -1)"
# The stub for claude and codex: an idle prompt, and for claude the status file and a transcript with one old turn
cat > "$T/bin/cli" <<STUB
#!/usr/bin/env bash
case \${1:-} in --version|debug|auth) exit 0 ;; sandbox|features|mcp) exit 64 ;; esac
d=$T/run/\${RUN_AS:-\$FLEET_NAME}; mkdir -p "\$d"; echo \$\$ > "\$d/up"; printf '%s\n' "\$*" >> "\$d/starts"
sid=; p=; for a in "\$@"; do case \$p in --session-id|--resume) sid=\$a ;; esac; p=\$a; done
if [ -n "\$sid" ]; then
  mkdir -p "$T/claude-home/sessions"
  printf '{"pid":%s,"sessionId":"%s","status":"%s","statusUpdatedAt":%s000}\n' \$\$ "\$sid" "\$(cat "\$d/status" 2>/dev/null || echo idle)" "\$(date +%s)" > "$T/claude-home/sessions/\$\$.json"
  f=$T/claude-home/projects/slug/\$sid.jsonl
  [ -s "\$f" ] || printf '{"type":"user","timestamp":"2026-01-01T00:00:00.000Z","sessionId":"%s","message":{"role":"user","content":"start"}}\n' "\$sid" > "\$f"
fi
while :; do
  if [ -f "\$d/cmd" ]; then
    mv "\$d/cmd" "\$d/doing"; bash "\$d/doing" > "\$d/out.tmp" 2>&1 < /dev/null; echo "rc=\$?" >> "\$d/out.tmp"; mv "\$d/out.tmp" "\$d/out"
  fi
  sleep 0.05
done &
trap 'kill \$!' EXIT
stty -icanon  # a terminal in line mode cuts a long /goal at about 1000 characters
while printf '\n\xe2\x9d\xaf ' && IFS= read -r l; do printf '%s\n' "\$l" >> "\$d/typed"; done
STUB
chmod +x "$T/bin/cli"
export FLEET_CLAUDE_BIN=$T/bin/cli FLEET_CODEX_BIN=$T/bin/cli
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin  # without it no OpenCode lane starts
# a message's reopen runs $FLEET_BIN; a stub CLI has no session to prove
printf '#!/usr/bin/env bash\n[ "${1:-}" != reopen ] || set -- "$@" --no-proof\nexec "%s" "$@"\n' "$FLEET" > "$T/bin/fleet-noproof"
chmod +x "$T/bin/fleet-noproof"; export FLEET_BIN=$T/bin/fleet-noproof
hand() { # LANE command: hand it over without waiting
  mkdir -p "$T/run/$1"; rm -f "$T/run/$1/out"
  printf 'export FLEET_GOAL_REARM_SPAWN=0 FLEET_TOOLS_APPLY_SPAWN=0 FLEET_BIN="%s"\nfleet() { "%s" "$@"; }\ncd "%s"\n%s\n' "$FLEET_BIN" "$FLEET" "$W" "$2" > "$T/run/$1/cmd.new"
  mv "$T/run/$1/cmd.new" "$T/run/$1/cmd"
}
take() { waitfor test -f "$T/run/$1/out" || { OUT="no answer from $1"; RC=timeout; return; }
  OUT=$(sed '$d' "$T/run/$1/out"); RC=$(sed -n '$s/^rc=//p' "$T/run/$1/out"); }
in_() { hand "$1" "$2"; take "$1"; }
row() { jq -c --arg n "$1" ".[\$n]$2" "$R"; }
sid() { row "$1" .session_id | tr -d '"'; }
said() { jq -r .text "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null | grep -cF -- "$2"; }  # how many messages to $1 hold $2
state_() { row "$1" ".tools.asks[] | select(.id == \"$2\") | .state" | tr -d '"'; }
run_() { OUT=$(python3 "$KIT/lib/fleet_tools_apply.py" run "$1" 2>&1); RC=$?; }
add_() { in_ ROUTE "fleet tools add $*"; }
deny_() { in_ ROUTE "fleet tools deny $*"; }
# the probe's own way: its MCP server, by the lane name its CLI was started with
mcp() { # LANE TOOL ARGS: OUT is the text, RC 1 when it is an error
  local r; r=$(printf '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"%s","arguments":%s}}\n' "$2" "$3" \
    | FLEET_NAME=$1 FLEET_ROLE=probe "$KIT/bin/fleet-probe" serve 2>/dev/null)
  OUT=$(jq -r '.result.content[0].text // .error.message' <<< "$r"); RC=$(jq -r 'if .result.isError == false then 0 else 1 end' <<< "$r"); }
ask_() { mcp "$1" probe_tool_ask "{\"name\":\"$2\",\"why\":\"${3-to find the release notes}\"}"; ID=$(printf '%s' "$OUT" | grep -o 'T[0-9][0-9]*' | head -1); }
at_() { NOW=$(( $(date +%s) + $1 * 60 )); }  # so many minutes from now
action() { FLEET_NOW=$NOW FLEET_PROBE_NOW=$NOW FLEET_TICK_READONLY=1 "$FLEET" tick --json 2>/dev/null | jq -r --arg n "$1" '(.lanes? // .)[] | select(.name == $n) | .action'; }
tick_() { FLEET_NOW=$NOW FLEET_PROBE_NOW=$NOW "$FLEET" tick > "$T/tick.out" 2>&1; }
cleanup_() { OUT=$(FLEET_NOW=$NOW FLEET_PROBE_NOW=$NOW "$FLEET" cleanup 2>&1); }
stalled_() { OUT=$(FLEET_NOW=$NOW FLEET_PROBE_NOW=$NOW "$KIT/bin/fleet-probe" stalled 2>&1); }

printf '{"servers":{"docs":{"command":"/bin/echo","tools":["docs_search"]},"deploy":{"command":"/bin/echo","tools":["deploy_run"]}},"roles":{"probe":["docs"],"worker":["deploy"]}}\n' > "$FLEET_CONFIG_DIR/mcp.json"
printf '{}\n' > "$FLEET_CLAUDE_JSON"; : > "$FLEET_ROLES_FILE"
printf 'Which file sets the port?\n' > "$T/p.txt"
P=PTA$$ Q=PTB$$ N=PTC$$ L=PTD$$ M=PTE$$  # lane names no other test file uses
PROWS=$(python3 - "$HERE/../lib" "$FLEET_STATE" $P $Q $N $L $M <<'PY'
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import fleet_probe_contract as C
path = C.state_paths(sys.argv[2])["rows"]
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w") as f:
    for n in sys.argv[3:]:
        r = C.new_row(n, "o/r", n, "claude", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        f.write(json.dumps(dict(r, status="running")) + "\n")
print(path)
PY
)
prow() { jq -rs --arg n "$1" "map(select(.id == \$n)) | last | $2" "$PROWS"; }
start() { OUT=$("$FLEET" launch --no-proof --dir "$W" "$@" 2>&1); RC=$?; }
start --cli claude --role route ROUTE prompt "$T/p.txt"; eq "ROUTE runs" 0 "$RC" || printf '%s\n' "$OUT"
for n in $P $Q $L $M; do start --cli claude --role probe --tools base $n prompt "$T/p.txt"; eq "the probe $n runs" 0 "$RC" || printf '%s\n' "$OUT"; done
start --cli claude --role probe $N prompt "$T/p.txt"; eq "one without an answer runs" 0 "$RC" || printf '%s\n' "$OUT"
has "fleet ls shows it as unanswered" "$("$FLEET" ls 2>/dev/null | grep "$N")" "tools=unanswered"
has "and what the other one was given" "$("$FLEET" ls 2>/dev/null | grep "$P")" "tools=base"

# ---- (1) the ask
ask_ $P web; eq "a probe asks" 0 "$RC" || echo "$OUT"
has "it reads that it can wait" "$OUT" "You are not stopped while it is open"
hasnt "and nothing about a shell or a goal it doesn't have" "$OUT" "fleet-goal"
eq "the ask is recorded as a lane's is" '["at","by","id","name","state","why"]' "$(row $P '.tools.asks[0] | keys')"
eq "for itself" "[\"$P\",\"web\",\"open\"]" "$(row $P '.tools.asks[0] | [.by, .name, .state]')"
eq "ROUTE gets a line to paste for yes" 1 "$(said ROUTE "Yes: fleet tools add $P web")"
eq "and one for no" 1 "$(said ROUTE "No: fleet tools deny $ID --why TEXT")"
T1=$ID
ask_ $P web; has "a second ask changes nothing" "$OUT" "asked already, $T1"; eq "one ask" 1 "$(row $P '.tools.asks | length')"
ask_ $P web ""; eq "an ask needs a why" 1 "$RC"
for n in Bash tool:Write tool:Bash agents skills browser mcp:deploy mcp:fleet; do
  ask_ $Q $n; eq "an ask for $n is refused" 1 "$RC"
done
eq "and leaves nothing behind" 0 "$(row $Q '.tools.asks | length')"
ask_ ROUTE web; eq "no lane that isn't a running probe can ask this way" 1 "$RC"

# ---- (2) it waits. $Q did not ask: at each of these moments it is stopped
at_ 9; eq "control: nobody is stopped at 9 minutes" "- -" "$(action $Q) $(action $N)"
for m in 15 25; do
  at_ $m
  eq "$m minutes: tick leaves it" keep-tool-ask "$(action $P)"
  eq "$m minutes: control: tick stops the one that didn't ask" park-stalled "$(action $Q)"
  cleanup_; hasnt "$m minutes: cleanup leaves it" "$OUT" "STALLED-PROBE $P "; has "$m minutes: control: cleanup lists the other" "$OUT" "STALLED-PROBE $Q "
  stalled_; hasnt "$m minutes: its own rule leaves it" "$OUT" "$P"; has "$m minutes: control: that rule stops the other" "$OUT" "$Q"
done
edit() { jq "$@" "$R" > "$T/r.new" && cp "$T/r.new" "$R"; }
edit --arg n $P '.[$n].status = "parked"'  # a parked lane whose row is open
at_ 15; cleanup_; hasnt "cleanup: nor is it one that was left open" "$OUT" "OPEN-PROBE $P "
edit --arg n $P '.[$n].status = "live"'
at_ 45; eq "an ask nobody closed doesn't hold it for ever" park-stalled "$(action $P)"

# ---- (3) yes
S=$(sid $P)
add_ $P web; eq "ROUTE says yes" 0 "$RC" || echo "$OUT"
eq "it is on its way" coming "$(state_ $P $T1)"
eq "the probe has not heard Added yet" 0 "$(said $P "Added:")"
at_ 15; eq "and is still not stopped" keep-tool-add "$(action $P)"
run_ $P; eq "the kit brings it" 0 "$RC" || echo "$OUT"
eq "it is there" approved "$(state_ $P $T1)"
eq "not left out any more" '["advisor","mcp:docs"]' "$(row $P .tools.out)"
eq "the same session" "$S" "$(sid $P)"
last=$(tail -1 "$T/run/$P/starts")
has "opened again on it" "$last" "--resume $S"
has "with the tool" "$last" "--tools Read,Grep,Glob,WebFetch,WebSearch"
eq "it has two starts" 2 "$(grep -c . "$T/run/$P/starts")"
eq "its question is still open" running "$(prow $P .status)"
eq "it hears Added, once" 1 "$(said $P "Added: web")"
hasnt "in words that fit a probe" "$(jq -r .text "$FLEET_STATE/inbox/$P.jsonl")" "peer_send"
run_ $P; eq "another run says nothing more" 1 "$(said $P "Added: web")"
ask_ $P web; has "asked for again: it is there" "$OUT" "your last start didn't leave it out"

# ---- (4) idle after the answer
at_ 9; eq "9 minutes after it: not stopped" - "$(action $P)"
at_ 12; eq "12 minutes after it: stopped as before" park-stalled "$(action $P)"
stalled_; has "by its own rule too" "$OUT" "$P"

# ---- (5) no
ask_ $N advisor; eq "one without an answer can ask too" 0 "$RC" || echo "$OUT"
edit --arg n $N --arg at "$(date -u -r $(( $(date +%s) - 1200 )) +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '-20 min' +%Y-%m-%dT%H:%M:%SZ)" '.[$n].tools.asks[0].at = $at'
deny_ $ID --why "'the files are enough'"; eq "ROUTE says no" 0 "$RC" || echo "$OUT"
eq "it hears it" 1 "$(said $N "$ID denied: advisor. Why: the files are enough. Go on without it. Finish your question with the tools you have, and say in your report what you could not check.")"
ask_ $N advisor; eq "asking again is refused" 1 "$RC"; has "with that answer" "$OUT" "the files are enough"
at_ 9; eq "its time starts at the answer" - "$(action $N)"
at_ 12; eq "and it is stopped as before" park-stalled "$(action $N)"

# ---- (6) 30 minutes
ask_ $L web; T2=$ID
at_ 9; tick_; eq "9 minutes: no reminder" 0 "$(said ROUTE "TOOL-ASK $T2")"
at_ 11; tick_; eq "10 minutes: ROUTE is reminded" 1 "$(said ROUTE "TOOL-ASK $T2")"
has "it says what happens at 30" "$(jq -rs 'last.text' "$FLEET_STATE/inbox/ROUTE.jsonl")" "after 30 minutes it finishes without"
at_ 22; tick_; eq "20 minutes: once more" 2 "$(said ROUTE "TOOL-ASK $T2")"
at_ 29; tick_; eq "29 minutes: it is still open" open "$(state_ $L $T2)"; eq "and the probe heard nothing" 0 "$(said $L "$T2")"
at_ 31; tick_; eq "30 minutes: it is closed" denied "$(state_ $L $T2)"
eq "the probe is told to finish without it" 1 "$(said $L "$T2 is closed: nobody answered your ask for web in 30 minutes. Finish your question with the tools you have, and say in your report what you could not check.")"
eq "ROUTE hears it" 1 "$(said ROUTE "$T2 closed: nobody answered")"
at_ 33; tick_; at_ 60; tick_
eq "each of them once" "1 1 2" "$(said $L "$T2 is closed") $(said ROUTE "$T2 closed") $(said ROUTE "TOOL-ASK $T2")"
eq "and DECIDE never" 0 "$(said DECIDE "TOOL-ASK")"
at_ 39; eq "it has its usual time to finish" - "$(action $L)"
at_ 43; eq "and is stopped as before after that" park-stalled "$(action $L)"
add_ $L web; eq "a yes that comes later is refused" 1 "$RC"; has "with the reason" "$OUT" "$T2 was closed unanswered after 30 minutes"
eq "nothing was added" '[]' "$(row $L .tools.adds)"; eq "nor is it on its way" null "$(row $L .toolsPending)"
deny_ $T2 --why no; eq "a no that comes later too" 1 "$RC"
mcp $L probe_report '{"found":false,"summary":"the port is in app.toml; could not check the release notes"}'
eq "it can report" 0 "$RC" || echo "$OUT"
has "and the report keeps what it could not check" "$(prow $L .summary)" "could not check"

# ---- (7) a yes at the same moment
yes=0 no=0
for i in 1 2 3 4 5 6; do
  edit --arg n $M '.[$n].tools.asks = [] | .[$n].tools.adds = [] | .[$n].tools.out = ["advisor","web","mcp:docs"] | .[$n].toolsPending = null'
  rm -f "${FLEET_STATE:?}/inbox/${M:?}.jsonl"
  ask_ $M web; at_ 31
  hand ROUTE "fleet tools add $M web"
  [ $((i % 2)) = 0 ] || sleep 0.$i
  tick_; take ROUTE
  s=$(state_ $M $ID)
  case $s:$RC:$(row $M .tools.adds):$(said $M "is closed") in
    'coming:0:["web"]:0') yes=$((yes+1)) ;;
    'denied:1:[]:1') no=$((no+1)) ;;
    *) eq "round $i: one of the two, whole" "a yes or a close" "$s rc=$RC adds=$(row $M .tools.adds) told=$(said $M "is closed")" ;;
  esac
done
eq "each round ended in one of the two (yes $yes, closed $no)" 6 $((yes+no))

# ---- (8) never given
for n in Bash tool:Edit mcp:deploy agents; do add_ $Q $n; eq "ROUTE can't add $n to a probe" 1 "$RC"; done
eq "nothing of it is in its row" '[]' "$(row $Q .tools.adds)"
add_ $Q mcp:docs; eq "control: a listed server can be added" 0 "$RC" || echo "$OUT"
run_ $Q; has "and comes" "$(cat "$FLEET_STATE/launch/$Q.sh")" "mcp"; eq "it is not left out" '["advisor","web"]' "$(row $Q .tools.out)"

# ---- (9) a finished probe
edit --arg n $L '.[$n].status = "parked" | .[$n].tools.asks = []'
n=$(grep -c . "$T/run/$L/starts")
add_ $L web; eq "a tool for one that has reported is refused" 1 "$RC"; has "with the reason" "$OUT" "its question is over"
run_ $L; eq "it is not opened again" "$n" "$(grep -c . "$T/run/$L/starts")"; eq "it stays parked" '"parked"' "$(row $L .status)"
ask_ $L web; eq "and it can't ask any more" 1 "$RC"

# ---- (10) an ask between the scan of fleet cleanup and its park
holds_() { python3 "$KIT/lib/fleet_tools_watch.py" holds "$1" 2>&1; }  # what cleanup reads once more before each park
eq "an answer that has just come holds $N" answered "$(holds_ $N)"
eq "control: 11 minutes after it nothing does" "" "$(FLEET_NOW=$(($(date +%s) + 660)) holds_ $N)"
ask_ $N web; eq "it asks" 0 "$RC" || echo "$OUT"
eq "cleanup sees it though its scan is older" ask "$(holds_ $N)"

echo "FAILS=$FAILS"; [ "$FAILS" = 0 ]
