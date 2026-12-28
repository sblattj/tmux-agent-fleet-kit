#!/usr/bin/env bash
# Lean tools, part 7 (#1163): who waits for a tool is shown and said. Through fleet ls, fleet tick, its 2-minute job, fleet
# cleanup and fleet move, with rows as the kit writes them; time passes by dating them back.
#  (1) the column  (2) an ask nobody answers  (3) an add that can't go on  (4) a broken roles.toml  (5) two ticks at once,
#  a paused fleet, a clock that jumps, damaged records  (6) never parked  (7) TOOL-MISSING on Claude, Codex, OpenCode
#  (8) a move that would lose the browser
# TOOLS_LS_TEST_KIT runs another tree. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX TMUX_PANE CLAUDE_CONFIG_DIR OPENCODE_CONFIG_CONTENT CODEX_CONFIG
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "${TOOLS_LS_TEST_KIT:-$HERE/..}" && pwd -P)
FLEET=$KIT/bin/fleet LC=$KIT/bin/fleet-lifecycle FIX=$HERE/fixtures/lifecycle
T=$(mktemp -d "${TMPDIR:-/tmp}/toolsls.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/no_host_tick.sh"
no_host_tick "$T"
export FLEET_TMUX_SOCKET=toolsls-$$ FLEET_TMUX_SESSION=toolsls FLEET_SIDE_WATCH_SPAWN=0
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_ROLES_FILE=$T/config/roles.toml FLEET_CLAUDE_HOME=$T/claude
export CODEX_HOME=$T/codex KIRO_HOME=$T/kiro FLEET_AGY_HOME=$T/agy XDG_CONFIG_HOME=$T/xdg
export FLEET_NO_DESKS=1 FLEET_TICK_NO_MESH_SCAN=1 FLEET_TOOLS_APPLY_SPAWN=0 FLEET_GOAL_REARM_SPAWN=0 FLEET_STOP_WAIT=0 FLEET_PARK_CC_GAP=0.1
export FLEET_OC_COMPACT_PLUGIN_DIR=$HERE/stubs/opencode-compact-plugin
for c in claude codex opencode kiro agy; do export "FLEET_$(printf '%s' "$c" | tr a-z A-Z)_BIN=$HERE/stubs/$c"; done
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$CODEX_HOME/sessions/2026/01/01" "$KIRO_HOME/sessions" "$XDG_CONFIG_HOME" "$W"
SRVPID= OCPID= HANGPID=
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  [ -z "$SRVPID" ] || kill "$SRVPID" 2>/dev/null
  [ -z "$OCPID" ] || kill "$OCPID" 2>/dev/null
  [ -z "$HANGPID" ] || kill "$HANGPID" 2>/dev/null
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }
tm -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }
. "$HERE/lifecycle_common.sh"

R=$FLEET_STATE/roster.json
inn() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "PASS $1"; else echo "FAIL $1 (no '$3' in: $2)"; FAILS=$((FAILS+1)); fi; }
out_() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "FAIL $1 ('$3' is in: $2)"; FAILS=$((FAILS+1)); else echo "PASS $1"; fi; }
edit() { jq "$@" "$R" > "$T/r.new" && cp "$T/r.new" "$R"; }
msgs() { cat "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null | jq -r .text | grep -cE -- "$2"; }  # LANE PATTERN
last() { jq -rs --arg p "$2" '[.[].text | select(test($p))] | last // ""' "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null; }
hooks() { "$LC" tick --hooks-only > "$T/hooks.out" 2>&1; }
later() { # MINUTES: that much time has passed since the last reminders
  [ -f "$FLEET_STATE/tools-remind.json" ] || return 0
  local s; s=$(date +%s); until [ "$(date +%s)" != "$s" ]; do sleep 0.1; done  # the key of a message holds its second
  jq --argjson s "$(( $1 * 60 ))" 'map_values(.last -= $s)' "$FLEET_STATE/tools-remind.json" > "$T/rem" && cp "$T/rem" "$FLEET_STATE/tools-remind.json"; }
fresh() { reset_state; mkdir -p "$FLEET_STATE/log"; }
tools() { # ANSWER-json OUT-json [ADDS-json] [ASKS-json]
  jq -cn --argjson a "$1" --argjson o "$2" --argjson d "${3:-[]}" --argjson k "${4:-[]}" '{tools:{answer:$a,out:$o,by:"flag",at:"2026-01-01T00:00:00Z",adds:$d,asks:$k}}'; }
ask() { # ID NAME STATE SECONDS-AGO LANE
  jq -cn --arg i "$1" --arg n "$2" --arg s "$3" --arg at "$(iso_ago "$4")" --arg by "$5" '{id:$i,name:$n,why:"the page needs it",state:$s,at:$at,by:$by,answer:null}'; }
mark() { # NAMES-json IDS-json SECONDS-AGO [STEP]
  jq -cn --argjson n "$1" --argjson i "$2" --arg at "$(iso_ago "$3")" --arg s "${4:-waiting}" \
    '{toolsPending:{laneId:null,id:"abc123",step:$s,names:$n,ids:$i,why:"",by:"route",yes:{},nowFor:[],tries:0,at:$at,waits:"an old reason"}}'; }
with() { jq -cn --argjson a "$1" --argjson b "$2" '$a + $b'; }
col() { "$FLEET" ls 2>/dev/null | grep "^$1 " | grep -oE ' tools=.*' | cut -c2-; }

# ---- (1) the column
fresh
addlane c1 claude worker "" "" "$(tools '["base","agents"]' '["web","browser"]')"
addlane c2 claude worker "" "" "$(tools '["base"]' '["web"]' '["browser"]')"
addlane c3 claude worker "" "" "$(tools '["all"]' '[]')"
addlane c4 claude worker "" "" "$(tools '"unanswered"' '["tool:Workflow"]')"
addlane c5 claude worker ""  ""
addlane c6 claude worker "" "" "$(tools '["base"]' '["browser","web"]' '[]' "[$(ask T7 browser open 725 c6)]")"
addlane c7 claude worker "" "" "$(with "$(tools '["base"]' '["browser"]' '["browser"]' "[$(ask T8 browser coming 725 c7)]")" "$(mark '["browser"]' '["T8"]' 60)")"
addlane c8 claude worker "" "" '{"tools":{"answer":["base"],"out":"web","adds":[],"asks":[]}}'
addlane c9 claude worker "" "" '{"tools":["base"]}'
addlane d1 kiro worker "" "" "$(tools '["base","agents"]' '["web"]')"
addlane d2 claude worker "" "" "$(tools '["base"]' '["browser","web"]' '[]' "[$(ask T9 browser open 60 d2),$(ask T10 web open 10800 d2),$(ask T4 agents denied 9000 d2)]")"
addlane d3 claude worker "" "" "$(tools '["base"]' 'null' '["browser"]')"
addlane d4 claude worker "" "" "$(tools '["base"]' '["mcp:docs"]' '["mcp:docs"]' "[$(ask T11 mcp:docs approved 9000 d4)]")"
addlane DECIDE claude decide "" ""
eq "an answer" "tools=base,agents" "$(col c1)"
eq "a tool added later" "tools=base+browser" "$(col c2)"
eq "all" "tools=all" "$(col c3)"
eq "no answer at the start" "tools=all(unanswered)" "$(col c4)"
eq "a lane from before the answers" "tools=all(old)" "$(col c5)"
eq "an ask, with its age" "tools=base ask=T7:browser 12m" "$(col c6)"
eq "an add on its way isn't shown as there" "tools=base tools-pending=browser" "$(col c7)"
eq "a damaged record is said" "tools=?" "$(col c8)"
eq "and so is one that is no object" "tools=?" "$(col c9)"
eq "a CLI that leaves nothing out" "tools=base,agents(has-all)" "$(col d1 | sed 's/ cli-default=.*//')"
eq "two asks, and a denied one is over" "tools=base ask=T9:browser 1m,T10:web 3h" "$(col d2)"
eq "an imported lane that hasn't started here" "tools=base tools-pending=browser" "$(col d3)"
eq "an approved one that waits for the next start" "tools=base tools-pending=mcp:docs" "$(col d4)"
eq "a desk has no such column" "" "$(col DECIDE)"
mkdir -p "$T/odd"
python3 - "$R" "$T/odd/roster.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
d["a\ud800"] = {"role": "worker"}; d["a\nc1\ttools=all"] = {"role": "worker"}
json.dump(d, open(sys.argv[2], "w"))
PY
o=$(FLEET_STATE=$T/odd python3 "$KIT/lib/fleet_tools_watch.py" ls 2>&1)
eq "a damaged lane name takes no other lane's column" "13 0" "$(printf '%s\n' "$o" | grep -c '	tools=') $(printf '%s\n' "$o" | grep -c Traceback)"
eq "and gives none a false one" "c1	tools=base,agents" "$(printf '%s\n' "$o" | grep '^c1	')"
eq "every lane is still listed" 14 "$("$FLEET" ls 2>/dev/null | grep -c ' cli=')"

# ---- (2) an ask nobody answers
fresh; addlane a1 claude worker "" "" "$(tools '["base"]' '["browser"]' '[]' "[$(ask T7 browser open 540 a1)]")"
hooks; eq "9 minutes: nothing yet" 0 "$(msgs ROUTE 'TOOL-ASK')"
edit --arg at "$(iso_ago 605)" '.a1.tools.asks[0].at = $at'
hooks; eq "10 minutes: ROUTE hears it" 1 "$(msgs ROUTE 'TOOL-ASK T7: a1 .*browser')"
inn "with the yes" "$(last ROUTE TOOL-ASK)" "fleet tools add a1 browser"
inn "and the no" "$(last ROUTE TOOL-ASK)" "fleet tools deny T7 --why"
hooks; eq "2 minutes on: not again" 1 "$(msgs ROUTE 'TOOL-ASK')"
later 9; hooks; eq "9 minutes on: not yet" 1 "$(msgs ROUTE 'TOOL-ASK')"
later 1; hooks; eq "10 minutes on: again" 2 "$(msgs ROUTE 'TOOL-ASK')"
eq "DECIDE has heard nothing so far" 0 "$(msgs DECIDE 'TOOL-ASK')"
later 10; "$LC" tick > "$T/tick.out" 2>&1; eq "the third time, from fleet tick" 3 "$(msgs ROUTE 'TOOL-ASK')"
eq "with the third DECIDE gets one line, no ROUTE ran" 1 "$(msgs DECIDE "TOOL-ASK T7: ROUTE has not answered a1's ask for browser")"
later 10; hooks; later 10; hooks
eq "ROUTE keeps hearing it" 5 "$(msgs ROUTE 'TOOL-ASK')"
eq "DECIDE does not" 1 "$(msgs DECIDE 'TOOL-ASK')"
edit '.a1.status = "parked"'; later 10; hooks; eq "a parked lane's ask still waits" 6 "$(msgs ROUTE 'TOOL-ASK')"
edit '.a1.status = "live" | .a1.tools.asks[0].state = "coming"'; later 60; hooks
eq "one that is on its way isn't unanswered" 6 "$(msgs ROUTE 'TOOL-ASK')"
edit '.a1.tools.asks[0].state = "open" | .a1.status = "done"'; later 60; hooks
eq "nor is that of a lane that is done" 6 "$(msgs ROUTE 'TOOL-ASK')"
eq "its record is gone" '{}' "$(jq -c . "$FLEET_STATE/tools-remind.json")"

fresh  # DECIDE's line doesn't hang on ROUTE's
addlane a2 claude worker "" "" "$(tools '["base"]' '["web"]' '[]' "[$(ask T8 web open 2000 a2)]")"
mkdir -p "$FLEET_STATE/inbox/ROUTE.jsonl"
hooks; later 10; hooks; later 10; hooks
eq "ROUTE's mailbox can't be written: DECIDE hears it all the same" 1 "$(msgs DECIDE 'TOOL-ASK T8')"
rmdir "$FLEET_STATE/inbox/ROUTE.jsonl"
fresh; addlane a3 claude worker "" "" "$(tools '["base"]' '["web"]' '[]' "[$(ask T8 web open 2000 a3)]")"
mkdir -p "$FLEET_STATE/inbox/DECIDE.jsonl"
hooks; later 10; hooks; later 10; hooks; rmdir "$FLEET_STATE/inbox/DECIDE.jsonl"; hooks; hooks
eq "DECIDE's mailbox couldn't: the next run tells it, once" 1 "$(msgs DECIDE 'TOOL-ASK T8')"

# ---- (3) an add that can't go on
fresh; cfix claude-achieved "$(uid 1)"; p=$(mkwin b1)
sess() { printf '{"pid":%s,"sessionId":"%s","status":"%s","statusUpdatedAt":%s}\n' "$$" "$(uid "$1")" "$2" "$(date +%s)000" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
sess 1 busy
addlane b1 claude worker "$(uid 1)" "$p" "$(with "$(tools '["base"]' '["browser"]' '["browser"]' "[$(ask T9 browser coming 4000 b1)]")" "$(mark '["browser"]' '["T9"]' 1700)")"
hooks; eq "28 minutes: nothing yet" 0 "$(msgs ROUTE 'TOOL-ADD')"
edit --arg at "$(iso_ago 1810)" '.b1.toolsPending.at = $at'
hooks; eq "30 minutes: ROUTE hears it" 1 "$(msgs ROUTE 'TOOL-ADD b1: browser')"
inn "what holds it up is looked at now" "$(last ROUTE TOOL-ADD)" "it is in a turn"
out_ "and not read from the record" "$(last ROUTE TOOL-ADD)" "an old reason"
inn "with the command" "$(last ROUTE TOOL-ADD)" "fleet tools add b1 browser --now"
later 20; hooks; eq "20 minutes on: not again" 1 "$(msgs ROUTE 'TOOL-ADD')"
sess 1 shell; later 10; hooks; eq "30 minutes on: again" 2 "$(msgs ROUTE 'TOOL-ADD')"
inn "and the reason is a new one, its turn being over" "$(last ROUTE TOOL-ADD)" "no empty prompt"
# a look that hangs keeps nobody's reminder from going out: a kit whose lifecycle never answers
mkdir -p "$T/slow/bin"; cp -R "$KIT/lib" "$T/slow/lib"
printf '#!/bin/sh\nexec sleep 60\n' > "$T/slow/bin/fleet-lifecycle"; chmod +x "$T/slow/bin/fleet-lifecycle"
later 30; s=$(date +%s); python3 "$T/slow/lib/fleet_tools_watch.py" remind >/dev/null 2>&1; s=$(( $(date +%s) - s ))
inn "a look that hangs: the reminder goes out without the reason" "$(last ROUTE TOOL-ADD)" "its state could not be read in 12 s"
t "well inside the minute it gets" test "$s" -lt 40
edit 'del(.b1.toolsPending.ids)'; printf '{}' > "$FLEET_STATE/tools-remind.json"; hooks
inn "a damaged part of its record is read from the row" "$(last ROUTE TOOL-ADD)" "no empty prompt"
edit '.b1.toolsPending = {step:"telling",names:[],ids:[],more:[],moreIds:[],missing:["browser"],missingIds:[],at:"2026-01-01T00:00:00Z"}'; printf '{}' > "$FLEET_STATE/tools-remind.json"; hooks
inn "an add that was tried and ROUTE never heard of names its tool" "$(last ROUTE TOOL-ADD)" "TOOL-ADD b1: browser is approved"
n=$(msgs ROUTE TOOL-ADD); edit 'del(.b1.toolsPending)'; printf '{}' > "$FLEET_STATE/tools-remind.json"; hooks
eq "and so is an ask on its way with no record of its add at all" $((n+1)) "$(msgs ROUTE TOOL-ADD)"
inn "with why nothing brings it" "$(last ROUTE TOOL-ADD)" "gone or damaged, so nothing brings it"
eq "an ask on its way is never called unanswered" "0 0" "$(msgs ROUTE 'TOOL-ASK') $(msgs DECIDE 'TOOL-ASK')"

# ---- (4) a broken roles.toml
fresh; printf '[mcp_deny]\nworker = "docs"\n' > "$FLEET_ROLES_FILE"
( cd "$W" && "$FLEET" launch wait1 prompt "hello" --cli claude ) > "$T/l1" 2>&1; ( cd "$W" && "$FLEET" launch wait2 prompt "hello" --cli claude ) > "$T/l2" 2>&1
if [ ! -f "$FLEET_STATE/roles-broken.json" ]; then echo "FAIL no launch was refused: $(tail -2 "$T/l1")"; FAILS=$((FAILS+1)); fi
eq "the first notice is the launcher's" 1 "$(msgs ROUTE 'ROLES-BROKEN')"
hooks; eq "it isn't said again at once" 1 "$(msgs ROUTE 'ROLES-BROKEN')"
since() { jq --argjson s "$(ago "$1")" '.since = $s' "$FLEET_STATE/roles-broken.json" > "$T/rb" && cp "$T/rb" "$FLEET_STATE/roles-broken.json"; }
rm -f "$FLEET_STATE/tools-remind.json"; since 1810; hooks
eq "30 minutes: ROUTE hears it again" 2 "$(msgs ROUTE 'ROLES-BROKEN')"
eq "and DECIDE" 2 "$(msgs DECIDE 'ROLES-BROKEN')"
inn "with the lanes that wait" "$(last ROUTE ROLES-BROKEN)" "Waiting: wait1, wait2"
inn "says that it is the second time" "$(last ROUTE ROLES-BROKEN)" "(still, after 30m)"
inn "and the line" "$(last ROUTE ROLES-BROKEN)" "mcp_deny"
hooks; eq "2 minutes on: not again" 2 "$(msgs ROUTE 'ROLES-BROKEN')"
later 30; hooks; eq "30 minutes on: again" 3 "$(msgs ROUTE 'ROLES-BROKEN')"
for bad in 1e999 NaN '"x"'; do  # a damaged note: the wait starts anew, and the asks are still said
  sed -E "s/\"since\": *[^,}]*/\"since\": $bad/" "$FLEET_STATE/roles-broken.json" > "$T/rb" && cp "$T/rb" "$FLEET_STATE/roles-broken.json"
  printf '{}' > "$FLEET_STATE/tools-remind.json"; n=$(msgs ROUTE 'ROLES-BROKEN')
  printf '{}' > "$R"; addlane r1 claude worker "" "" "$(tools '["base"]' '["web"]' '[]' "[$(ask T7 web open 900 r1)]")"; m=$(msgs ROUTE 'TOOL-ASK')
  hooks; eq "a note since $bad: an ask is said all the same" "$n $((m+1))" "$(msgs ROUTE 'ROLES-BROKEN') $(msgs ROUTE 'TOOL-ASK')"
  later 30; hooks; eq "and 30 minutes on so is the file" $((n+1)) "$(msgs ROUTE 'ROLES-BROKEN')"
done
python3 - "$R" <<'PY'  # a lane name that can't be written in a message takes no other lane's reminder with it
import json, sys
d = json.load(open(sys.argv[1])); d["a\ud800"] = json.loads(json.dumps(d["r1"])); json.dump(d, open(sys.argv[1], "w"))
PY
printf '{}' > "$FLEET_STATE/tools-remind.json"; m=$(msgs ROUTE 'TOOL-ASK'); python3 "$KIT/lib/fleet_tools_watch.py" remind >/dev/null 2>&1
eq "a damaged lane name: the others are still said" $((m+1)) "$(msgs ROUTE 'TOOL-ASK')"
printf '[mcp_deny]\nworker = ["docs"]\n' > "$FLEET_ROLES_FILE"; n=$(msgs ROUTE 'ROLES-BROKEN'); later 30; hooks
eq "mended: nothing more" "$n" "$(msgs ROUTE 'ROLES-BROKEN')"
t "and the note is gone" test ! -e "$FLEET_STATE/roles-broken.json"
rm -f "$FLEET_ROLES_FILE"

# ---- (5) at the same moment, paused, a clock that jumps, damaged records
fresh; addlane e1 claude worker "" "" "$(tools '["base"]' '["browser"]' '[]' "[$(ask T7 browser open 900 e1)]")"
pids=; for _ in 1 2 3 4 5 6; do python3 "$KIT/lib/fleet_tools_watch.py" remind >/dev/null 2>&1 & pids="$pids $!"; done; wait $pids
eq "six runs at once send it once" 1 "$(msgs ROUTE 'TOOL-ASK')"
later 10; printf '{"since":"2026-01-01T00:00:00Z"}\n' > "$FLEET_STATE/pause.json"
hooks; "$LC" tick >/dev/null 2>&1; python3 "$KIT/lib/fleet_tools_watch.py" remind
eq "a paused fleet sends none" 1 "$(msgs ROUTE 'TOOL-ASK')"
rm -f "$FLEET_STATE/pause.json"; FLEET_TICK_READONLY=1 "$LC" tick >/dev/null 2>&1; eq "nor does a tick that only looks" 1 "$(msgs ROUTE 'TOOL-ASK')"
hooks; eq "control: after the pause it does" 2 "$(msgs ROUTE 'TOOL-ASK')"
later -600; hooks; hooks; hooks; eq "the clock went back 10 hours: no flood" 2 "$(msgs ROUTE 'TOOL-ASK')"
later 10; hooks; eq "and no silence: 10 minutes on it is said" 3 "$(msgs ROUTE 'TOOL-ASK')"
for bad in '{"last":' '[]' '{"ask:e1::T7":5}' '{"ask:e1::T7":{"last":"x","n":null}}'; do
  n=$(msgs ROUTE 'TOOL-ASK'); printf '%s' "$bad" > "$FLEET_STATE/tools-remind.json"; hooks; hooks; hooks
  eq "a damaged record ($bad): said once, then as usual" $((n+1)) "$(msgs ROUTE 'TOOL-ASK')"
done
eq "DECIDE hears nothing twice for it" 1 "$(later 10; hooks; later 10; hooks; later 10; hooks; echo '{' > "$FLEET_STATE/tools-remind.json"; for _ in 1 2 3; do hooks; later 10; done; msgs DECIDE 'TOOL-ASK')"
for bad in '"soon"' null 5 "\"$(iso_ago -90000)\""; do
  rm -f "$FLEET_STATE/tools-remind.json"; edit --argjson at "$bad" '.e1.tools.asks[0].at = $at'; n=$(msgs ROUTE 'TOOL-ASK')
  hooks; hooks; eq "an ask dated $bad: no flood" "$n" "$(msgs ROUTE 'TOOL-ASK')"
  later 10; hooks; eq "and no silence" $((n+1)) "$(msgs ROUTE 'TOOL-ASK')"
done
edit '.e1.tools.asks = [5, {"state":"open"}] | .e2 = {"role":"worker","tools":7,"toolsPending":"x"} | .e3 = 4'
rm -f "$FLEET_STATE/tools-remind.json"; hooks; later 10; n=$(msgs ROUTE 'TOOL-ASK'); hooks
eq "an ask with no id or name is still said" $((n+1)) "$(msgs ROUTE 'TOOL-ASK')"

# ---- (6) never parked
fresh; act() { field "$1" action; }
i=20; lane_() { # NAME extra-json: a lane at an idle prompt whose goal is achieved
  i=$((i+1)); cfix claude-achieved "$(uid $i)"; addlane "$1" claude worker "$(uid $i)" "$(mkwin "$1")" "$2"; sess $i idle; }
lane_ k0 "$(tools '["base"]' '["browser"]')"
lane_ k1 "$(tools '["base"]' '["browser"]' '[]' "[$(ask T7 browser open 60 k1)]")"
lane_ k2 "$(with "$(tools '["base"]' '["browser"]' '["browser"]' "[$(ask T8 browser coming 60 k2)]")" "$(mark '["browser"]' '["T8"]' 60)")"
lane_ k3 "$(with "$(tools '["base"]' '["browser"]' '["browser"]')" "$(mark '["browser"]' '[]' 60)")"
lane_ k4 "$(tools '["base"]' '["browser"]' '[]' "[$(ask T9 browser denied 60 k4)]")"
eq "control: a finished lane is park" park "$(act k0)"
eq "with an open ask it isn't" keep-tool-ask "$(act k1)"
eq "nor with an ask on its way" keep-tool-add "$(act k2)"
eq "nor with an add nobody asked for" keep-tool-add "$(act k3)"
eq "control: a denied ask holds nothing" park "$(act k4)"
# goal-less and quiet: what cleanup parks
for n in q0 q1 q2; do
  i=$((i+1)); eval "s_$n=\$i"; printf '{"type":"user","timestamp":"2026-01-01T00:00:00Z","message":{"role":"user","content":"work"}}\n' > "$FLEET_CLAUDE_HOME/projects/slug/$(uid $i).jsonl"; touch -t 202601010000 "$FLEET_CLAUDE_HOME/projects/slug/$(uid $i).jsonl"
done
addlane q0 claude worker "$(uid $s_q0)" "$(mkwin q0)" "$(tools '["base"]' '["browser"]')"
addlane q1 claude worker "$(uid $s_q1)" "$(mkwin q1)" "$(tools '["base"]' '["browser"]' '[]' "[$(ask T10 browser open 60 q1)]")"
addlane q2 claude worker "$(uid $s_q2)" "$(mkwin q2)" "$(with "$(tools '["base"]' '["browser"]' '["browser"]')" "$(mark '["browser"]' '[]' 60)")"
for n in q0 q1 q2; do eval "sess \$s_$n idle"; done
# parked long ago: what cleanup forgets
addlane s0 claude worker "$(uid 1)" "" "$(with "$(tools '["base"]' '["browser"]')" '{"status":"parked","parkedAt":"2026-01-02T00:00:00Z"}')"
addlane s1 claude worker "$(uid 1)" "" "$(with "$(tools '["base"]' '["browser"]' '[]' "[$(ask T11 browser open 60 s1)]")" '{"status":"parked","parkedAt":"2026-01-02T00:00:00Z"}')"
addlane s2 claude worker "$(uid 1)" "" "$(with "$(tools '["base"]' '["browser"]' '[]' "[$(ask T12 browser open 60 s2)]")" '{"status":"done","parkedAt":"2026-01-02T00:00:00Z"}')"
touch -t 202601010000 "$FLEET_CLAUDE_HOME/projects/slug/$(uid 1).jsonl"
FLEET_NOW=$(( $(date +%s) + 172800 )) "$LC" cleanup --apply > "$T/clean" 2>&1  # two days on
lstat() { jq -r --arg n "$1" 'if has($n) then .[$n].status // "live" else "forgotten" end' "$R"; }
inn "control: cleanup takes a quiet lane without a goal" "$(cat "$T/clean")" "QUIET q0 "
out_ "not one with an open ask" "$(cat "$T/clean")" "QUIET q1 "
out_ "nor one with an add on its way" "$(cat "$T/clean")" "QUIET q2 "
eq "control: it forgets a row that is long done" forgotten "$(lstat s0)"
eq "not one whose ask is open" parked "$(lstat s1)"
eq "but one that is done: nobody can answer it any more" forgotten "$(lstat s2)"

# ---- (7) TOOL-MISSING
fresh; NOW_=$(date -u +%Y-%m-%dT%H:%M:%S.000Z)
use() { jq -cn --arg i "$1" --arg n "$2" --arg at "$NOW_" '{type:"assistant",timestamp:$at,message:{role:"assistant",content:[{type:"tool_use",id:$i,name:$n,input:{}}]}}'; }
res() { jq -cn --arg i "$1" --arg c "$2" --argjson e "${3:-true}" --arg at "${4:-$NOW_}" '{type:"user",timestamp:$at,message:{role:"user",content:[{type:"tool_result",tool_use_id:$i,content:$c,is_error:$e}]}}'; }
no() { printf '<tool_use_error>Error: No such tool available: %s.%s</tool_use_error>' "$1" "${2- $1 is disabled for this session, in subagents as well as here.}"; }
f=$FLEET_CLAUDE_HOME/projects/slug/$(uid 5).jsonl; cfix claude-active "$(uid 5)" 2>/dev/null || : > "$f"
addlane m1 claude worker "$(uid 5)" "$(mkwin m1)" "$(with "$(tools '["base"]' '["agents","web","browser","tool:Workflow","mcp:docs"]' '[]' "[$(ask T7 mcp:docs denied 60 m1)]")" '{"laneId":"L1"}')"
{ # what a page or a file can hold, in every place it can end up in
  use x1 Bash; res x1 "$(no WebSearch)"
  use x2 Bash; res x2 "cat: $(no WebSearch)" false
  use x3 mcp__docs__read; res x3 "$(no WebSearch)"
  jq -cn --arg c "$(no WebSearch)" --arg at "$NOW_" '{type:"user",timestamp:$at,message:{role:"user",content:$c}}'
  jq -cn --arg c "$(no WebSearch)" --arg at "$NOW_" '{type:"assistant",timestamp:$at,message:{role:"assistant",content:[{type:"text",text:$c}]}}'
  use x4 WebSearch; res x4 "Results: $(no WebSearch)"          # a search that ran and found a page with those words
  use x5 WebSearch; res x5 "$(no WebSearch)" false
  use x6 Workflow; res x6 "$(no Workflow ' Workflow is not available inside subagents. Complete the task')"
  use x7 WebFetch; res x7 "$(no WebFetch)" true 2025-01-01T00:00:00.000Z  # before this start
  use x8 Nonsense; res x8 "$(no Nonsense)"                     # a tool nobody took away
  use x9 mcp__docs__read; res x9 "$(no mcp__docs__read)"       # it asked for that one
} >> "$f"
hooks; eq "text that only looks like it is no missing tool" "" "$(last ROUTE TOOL-MISSING)"
{ use y1 WebSearch; res y1 "$(no WebSearch)"; use y2 mcp__plugin_fleet_cdp-toolkit__click; res y2 "$(no mcp__plugin_fleet_cdp-toolkit__click '')"; } >> "$f"
hooks; eq "a lane's own call" 1 "$(msgs ROUTE 'TOOL-MISSING m1 web: it called WebSearch')"
eq "a server's tool goes by the name an add takes" 1 "$(msgs ROUTE 'TOOL-MISSING m1 browser: ')"
inn "with the command" "$(last ROUTE 'm1 web')" "fleet tools add m1 web"
{ use y3 WebSearch; res y3 "$(no WebSearch)"; use y4 WebFetch; res y4 "$(no WebFetch)"; } >> "$f"
hooks; eq "once per name" 1 "$(msgs ROUTE 'TOOL-MISSING m1 web')"
sub=${f%.jsonl}/subagents; mkdir -p "$sub/workflows/wf_1"
{ use z1 Agent; res z1 "$(no Agent ' Agent is not available inside subagents. Complete the task')"; } > "$sub/agent-a.jsonl"
hooks; eq "what no subagent has is no missing tool" 0 "$(msgs ROUTE 'TOOL-MISSING m1 agents')"
use z2 Agent >> "$sub/workflows/wf_1/agent-b.jsonl"; hooks; res z2 "$(no Agent)" >> "$sub/workflows/wf_1/agent-b.jsonl"; hooks
eq "a subagent's call, its answer written a look later" 1 "$(msgs ROUTE 'TOOL-MISSING m1 agents')"
edit '.m1.tools.out += ["tool:Cron"] | .m1.toolsPending = {laneId:"L1",id:"p1",step:"waiting",names:["tool:Cron"],ids:[],more:[],yes:{},nowFor:[],tries:0}'
{ use y8 Cron; res y8 "$(no Cron)"; } >> "$f"; hooks
eq "one that is on its way to it already is no missing tool" 0 "$(msgs ROUTE 'TOOL-MISSING m1 tool:Cron')"
edit '.m1.tools.out = ["agents","web"] | .m1.toolsPending.names = ["agents"] | .m1.laneId = "L9" | .m1.toolsPending.laneId = "L9"'; rm -f "$FLEET_STATE/compact-loop/m1.json"
{ use y9 WebFetch; res y9 "$(no WebFetch)"; } >> "$f"; n=$(msgs ROUTE 'TOOL-MISSING'); hooks
eq "nor is one that an add on its way brings along" "$n" "$(msgs ROUTE 'TOOL-MISSING')"
edit '.m1.tools.out = ["agents","web","browser","tool:Workflow","mcp:docs"] | .m1.toolsPending = null | .m1.laneId = "L1"'
edit '.m1.tools.out += ["tool:Monitor"]'
use y6 Monitor >> "$f"  # its answer comes 300 KB and a look later
python3 -c 'import json,sys; print(json.dumps({"type":"user","timestamp":sys.argv[1],"message":{"role":"user","content":"x"*300000}}))' "$NOW_" >> "$f"
hooks; res y6 "$(no Monitor)" >> "$f"; hooks
eq "an answer far behind its call" 1 "$(msgs ROUTE 'TOOL-MISSING m1 tool:Monitor')"
printf '[compact_loop]\nlimit = 0\nrepeats = 0\n' > "$FLEET_ROLES_FILE"
{ use y5 Workflow; res y5 "$(no Workflow)"; } >> "$f"; hooks
eq "also with the compaction checks off" 1 "$(msgs ROUTE 'TOOL-MISSING m1 tool:Workflow')"
rm -f "$FLEET_ROLES_FILE" "$FLEET_STATE/compact-loop/m1.json"; hooks
eq "a lost record says nothing twice" 5 "$(msgs ROUTE 'TOOL-MISSING')"
edit --arg at "$(iso_ago -1)" '.m1.resumedAt = $at'; hooks; eq "nor does a reopen" 5 "$(msgs ROUTE 'TOOL-MISSING')"

cx=$CODEX_HOME/sessions/2026/01/01/rollout-2026-01-01T00-00-00-$(uid 6).jsonl
cxr() { jq -cn --arg at "$NOW_" --argjson p "$1" '{timestamp:$at,type:"response_item",payload:$p}'; }
{ cxr '{"type":"function_call","call_id":"1","name":"exec_command","arguments":"{}"}'; cxr '{"type":"function_call_output","call_id":"1","output":"unsupported call: spawn_agent"}'; } > "$cx"
addlane m2 codex worker "$(uid 6)" "$(mkwin m2)" "$(tools '["base"]' '["agents"]')"
hooks; eq "Codex: a command's output is no missing tool" 0 "$(msgs ROUTE 'TOOL-MISSING m2')"
{ cxr '{"type":"function_call","call_id":"2","name":"spawn_agent","arguments":"{}"}'; cxr '{"type":"function_call_output","call_id":"2","output":"unsupported call: spawn_agent"}'; } >> "$cx"
hooks; eq "Codex: its own answer to the call is" 1 "$(msgs ROUTE 'TOOL-MISSING m2 agents: it called spawn_agent')"
# the newer models call their tools from a script, and a missing one is an error of that script (#1174)
edit '.m2.tools.out += ["mcp:docs","mcp:notes"]'
cxs() { cxr "$(jq -cn --arg c "$1" --arg i "$2" '{type:"custom_tool_call",call_id:$c,name:"exec",input:$i}')"
  cxr "$(jq -cn --arg c "$1" --arg o "$3" '{type:"custom_tool_call_output",call_id:$c,output:[{type:"input_text",text:"Script completed\nOutput:\n"},{type:"input_text",text:$o}]}')"; }
cxs 3 'const r = await tools.exec_command({cmd:"cat notes.txt"}); text(r.output)' 'TypeError: tools.mcp__docs__find is not a function' >> "$cx"
hooks; eq "Codex: a file that holds the words is no missing tool" 0 "$(msgs ROUTE 'TOOL-MISSING m2 mcp:docs')"
cxs 4 'try { text(await tools.mcp__docs__find({q:"x"})) } catch (e) { text("ERROR " + e) }' 'ERROR TypeError: tools.mcp__docs__find is not a function' >> "$cx"
hooks; eq "Codex: a script's call to a tool that isn't there is" 1 "$(msgs ROUTE 'TOOL-MISSING m2 mcp:docs: it called mcp__docs__find')"
hooks; eq "and is told once" 1 "$(msgs ROUTE 'TOOL-MISSING m2 mcp:docs')"

cat > "$T/oc.py" <<'PY'
import http.server, json, os, sys, time
sys.path.insert(0, sys.argv[1])
from loopback_httpd import ThreadingServer
D = sys.argv[2]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        p = os.path.join(D, self.path.strip("/").replace("/", "."))
        if os.path.exists(p + ".hang"): time.sleep(40)
        ok = os.path.exists(p)
        b = open(p, "rb").read() if ok else b"{}"
        self.send_response(200 if ok else 404)
        if os.path.exists(p + ".cut"): self.send_header("Content-Length", str(len(b) + 9))
        self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
s = ThreadingServer(("127.0.0.1", 0), H)
open(os.path.join(D, "port"), "w").write(str(s.server_address[1]))
s.serve_forever()
PY
mkdir -p "$T/oc"; python3 "$T/oc.py" "$HERE" "$T/oc" >/dev/null 2>&1 & OCPID=$!
for _ in $(seq 1 100); do [ -s "$T/oc/port" ] && break; sleep 0.1; done
ms=$(date +%s)000
ocs() { printf '{"id":"%s","directory":"%s","title":"x","time":{"created":%s,"updated":%s}}' "$1" "$W" "$ms" "$2"; }
ocm() { jq -cn --arg t "$1" --arg o "$2" --argjson ms "$ms" '[{info:{role:"assistant",time:{created:$ms,completed:$ms}},parts:[{type:"tool",tool:$t,state:{status:"completed",input:{},output:$o,time:{start:$ms,end:$ms}}}]}]'; }
gone() { printf "The arguments provided to the tool are invalid: Model tried to call unavailable tool '%s'. Available tools: bash, edit" "$1"; }
ocs ses_m "$ms" > "$T/oc/session.ses_m"; printf '[%s]' "$(ocs ses_c "$ms")" > "$T/oc/session.ses_m.children"
ocm bash "$(gone task)" > "$T/oc/session.ses_m.message"; ocm read "$(gone webfetch)" > "$T/oc/session.ses_c.message"
addlane m3 opencode worker ses_m "$(mkwin m3)" "$(with "$(tools '["base"]' '["agents","web","mcp:docs"]')" "{\"port\":$(cat "$T/oc/port")}")"
hooks; eq "OpenCode: a command's or a file's text is no missing tool" 0 "$(msgs ROUTE 'TOOL-MISSING m3')"
ocs ses_m $((ms+1)) > "$T/oc/session.ses_m"; ocm invalid "$(gone docs_read)" > "$T/oc/session.ses_m.message"
printf '[%s]' "$(ocs ses_c $((ms+1)))" > "$T/oc/session.ses_m.children"; ocm invalid "$(gone webfetch)" > "$T/oc/session.ses_c.message"
hooks; eq "OpenCode: its own answer to a call is" 1 "$(msgs ROUTE 'TOOL-MISSING m3 mcp:docs')"
eq "and in a subagent's session" 1 "$(msgs ROUTE 'TOOL-MISSING m3 web: it called webfetch')"
printf '[%s,%s]' "$(ocs ses_x $((ms+2)))" "$(ocs ses_c $((ms+2)))" > "$T/oc/session.ses_m.children"  # ses_x can't be read
ocm invalid "$(gone task)" > "$T/oc/session.ses_c.message"; hooks
eq "one session that can't be read doesn't hide the others" 1 "$(msgs ROUTE 'TOOL-MISSING m3 agents')"
edit '.m3.tools.out += ["tool:slowone","tool:cutone"]'
printf '[%s,%s,%s]' "$(ocs ses_h $((ms+3)))" "$(ocs ses_x $((ms+3)))" "$(ocs ses_c $((ms+3)))" > "$T/oc/session.ses_m.children"
echo '[]' > "$T/oc/session.ses_x.message"; : > "$T/oc/session.ses_x.message.cut"; ocm invalid "$(gone cutone)" > "$T/oc/session.ses_c.message"; hooks
eq "nor does one whose answer is cut off" 1 "$(msgs ROUTE 'TOOL-MISSING m3 tool:cutone')"
printf '[%s,%s]' "$(ocs ses_h $((ms+4)))" "$(ocs ses_c $((ms+4)))" > "$T/oc/session.ses_m.children"
: > "$T/oc/session.ses_h.message.hang"; ocm invalid "$(gone slowone)" > "$T/oc/session.ses_c.message"; hooks; hooks
eq "nor one that hangs, a look later" 1 "$(msgs ROUTE 'TOOL-MISSING m3 tool:slowone')"
rm -f "$T/oc/session.ses_h.message.hang"

cat > "$T/hang.py" <<'PY'
import os, socket, sys
s = socket.create_server(("127.0.0.1", 0), backlog=50)
open(sys.argv[1] + ".new", "w").write(str(s.getsockname()[1]))
os.replace(sys.argv[1] + ".new", sys.argv[1])
held = []
while True:  # takes the call and never answers
    held.append(s.accept())
PY
python3 "$T/hang.py" "$T/hang.port" >/dev/null 2>&1 & HANGPID=$!
for _ in $(seq 1 100); do [ -s "$T/hang.port" ] && break; sleep 0.1; done
s=$(date +%s)  # the compaction step alone, for one lane on that server
jq -cn --argjson p "$(cat "$T/hang.port")" --argjson s "$((s - 60))" '[{name:"m4",cli:"opencode",session_id:"ses_h",port:$p,opencodeApi:null,file:null,since:$s,stalled:false,laneId:"L4",tools:{out:["web"],asked:[]}}]' \
  | python3 "$KIT/lib/fleet_compact_loop.py" tick >/dev/null 2>&1
s=$(( $(date +%s) - s )); kill "$HANGPID" 2>/dev/null
t "a server that hangs is waited for once, 5 s, not by each check" test "$s" -ge 4 -a "$s" -lt 9

# ---- (8) a move that would lose the browser
fresh; "$KIT/bin/fleet-goal" new "$T/mv.goal.json" --goal 'Move test' --report-to ROUTE >/dev/null
cfix claude-achieved "$(uid 8)"
mv_() { # ANSWER ADDS [extra]
  local rec more
  rec=$(tools "$1" '["web"]' "$2") more=${3:-null}
  printf '{}' > "$R"
  addlane mv1 claude worker "$(uid 8)" "" "$(jq -cn --argjson a "$rec" --argjson b "$more" --arg g "$T/mv.goal.json" '$a + $b + {status:"parked",goalFile:$g}')"
  cp "$R" "$T/before"; }
for c in codex opencode kiro agy; do
  mv_ '["base"]' '["browser"]'; o=$("$FLEET" move mv1 --cli $c 2>&1); rc=$?
  eq "to $c, which can't give it here: refused" 1 "$rc"; inn "and why" "$o" "was given the browser, and $c can't give it here: "
  t "the row is as it was" cmp "$T/before" "$R"; t "and no move began" test ! -e "$FLEET_STATE/moves/mv1/transaction.json"
done
mv_ '["base","browser"]' '[]'; o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "a dry run says so too" "$o" "can't give it here: "
mv_ '["base"]' '[]' "$(mark '["browser"]' '[]' 60)"; inn "and so does an add on its way" "$("$FLEET" move mv1 --cli codex 2>&1)" "can't give it here: "
mv_ '["base"]' '["browser"]' '{"cliMoves":[{"cli":"codex","session_id":"old"}]}'; o=$("$FLEET" move mv1 --back 2>&1); inn "and --back" "$o" "can't give it here: "
mv_ '["base"]' '[]'; o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "control: without the browser it may go" "$o" "DRY RUN mv1 from=claude to=codex"
mv_ '["all"]' '[]'; o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "all means what the CLI has: it may go" "$o" "DRY RUN mv1"
printf '[mcp_servers.cdp-toolkit]\ncommand = "true"\n' > "$CODEX_HOME/config.toml"
mv_ '["base"]' '["browser"]'; o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "control: a Codex that has it may take the lane" "$o" "DRY RUN mv1 from=claude to=codex"
# the lane's own --env and --mcp count, since the move takes them along
mkdir -p "$T/codex2" "$FLEET_STATE/launch"; mv "$CODEX_HOME/config.toml" "$T/codex2/config.toml"
jq -cn --arg h "$T/codex2" '{env:{CODEX_HOME:$h},mcp:{add:"",only:""}}' > "$FLEET_STATE/launch/mv1.launch.json"
o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "a CODEX_HOME of the lane's own that has the browser: it may go" "$o" "DRY RUN mv1"
for k in add only; do
  jq -cn --arg k "$k" '{env:{},mcp:({add:"",only:""} + {($k):"cdp-toolkit"})}' > "$FLEET_STATE/launch/mv1.launch.json"
  o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "a saved mcp $k that brings the browser: it may go" "$o" "DRY RUN mv1"
done
jq -cn --arg h "$T/codex2" '{env:{CODEX_HOME:$h},mcp:{add:"",only:""}}' > "$FLEET_STATE/launch/mv1.launch.json"
mv "$T/codex2/config.toml" "$CODEX_HOME/config.toml"
o=$("$FLEET" move mv1 --cli codex --dry-run 2>&1); inn "one that lacks it, though the default has it: refused" "$o" "can't give it here: "

[ "$FAILS" = 0 ] && echo "ALL PASS" || { echo "$FAILS FAIL"; exit 1; }
