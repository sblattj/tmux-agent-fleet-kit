#!/usr/bin/env bash
# Tests for issue #970 (part of #920): fleet desks restart makes a resumed desk invoke its desk skill again when the
# skill's file changed since the session last loaded it. Claude Code keeps the text a skill had when the session
# invoked it and re-attaches that same text after every compaction, so a resumed desk never gets new skill text
# unless it invokes the skill again. Before the stop, the runner reads the desk's transcript for the last copy of its
# desk skill the session holds (lib/fleet_desk_skill.py) and, when it differs from the file now or the session never
# loaded it, the resume prompt (`claude --resume SID -- "<prompt>"`) tells it to invoke the skill again.
# The acceptance case: a stub DECIDE whose transcript holds an older copy of running-the-decisions-desk is restarted
# and its resume prompt names fleet:running-the-decisions-desk; on the old tree the resume gets no prompt at all.
# Private tmux server, temp FLEET_STATE and FLEET_CLAUDE_HOME, stub claude. SKILL_TEST_FLEET: run against an older
# tree for a red run. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=${SKILL_TEST_FLEET:-$HERE/../bin/fleet}
KIT=$(cd "$(dirname "$FLEET")/.." && pwd -P)
LIB=$KIT/lib/fleet_desk_skill.py
SKILL=$KIT/skills/running-the-decisions-desk/SKILL.md
T=$(mktemp -d "${TMPDIR:-/tmp}/skillreload.XXXXXX")
export FLEET_TMUX_SOCKET=skillreload-$$
export FLEET_TMUX_SESSION=srl
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$T/claude
export FLEET_SIDE_WATCH_SPAWN=0
export FLEET_CDP_URL=http://127.0.0.1:1
export CDP_ARTIFACT_DIR=$T/cdp
export FLEET_STOP_WAIT=1
export FLEET_BG_SESSION=srlbg
unset FLEET_ROLE FLEET_NAME TMUX TMUX_PANE FLEET_BIN FLEET_NO_DESKS
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$FLEET_CLAUDE_HOME/sessions" "$W" "$T/bin" "$T/cmd" "$T/prompt"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$? p
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1  # #305: a refused kill fails the test, never leaks silently
  for p in $(cat "$T/watch.pids" 2>/dev/null); do kill "$p" 2>/dev/null; done
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tm() { tmux -L "$FLEET_TMUX_SOCKET" "$@"; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
until_ok() { local n=$1; shift; while [ "$n" -gt 0 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.25; n=$((n-1)); done; return 1; }

ctl=$(FAILS=0; eq "inner" a b; echo "inner_fails=$FAILS")
t "control: a failing check prints FAIL and counts it" bash -c 'printf "%s" "$1" | grep -q "^FAIL inner" && printf "%s" "$1" | grep -q "inner_fails=1"' _ "$ctl"

# transcript records, in the shape Claude Code writes them (a skill load is a meta user text "Base directory for this
# skill: DIR\n\n<SKILL.md body without its frontmatter>"; a compaction re-attaches it as an invoked_skills attachment)
body() { python3 -c 'import re,sys; t=open(sys.argv[1]).read(); m=re.match(r"^---\n.*?\n---\n", t, re.S); print((t[m.end():] if m else t).strip())' "$1"; }
NOW_BODY=$(body "$SKILL")
OLD_BODY="$NOW_BODY

## A section this kit version no longer has"
load() { # ts body -> a Skill tool_use, its result and the meta text the load puts in the session
  jq -cn --arg ts "$1" '{type:"assistant",timestamp:$ts,message:{role:"assistant",content:[{type:"tool_use",id:"toolu_SK",name:"Skill",input:{skill:"fleet:running-the-decisions-desk"}}]}}'
  jq -cn --arg ts "$1" '{type:"user",timestamp:$ts,message:{role:"user",content:[{type:"tool_result",tool_use_id:"toolu_SK",content:"Launching skill: fleet:running-the-decisions-desk"}]}}'
  jq -cn --arg ts "$1" --arg t "Base directory for this skill: $(dirname "$SKILL")

$2" '{type:"user",timestamp:$ts,isMeta:true,message:{role:"user",content:[{type:"text",text:$t}]}}'
}
reattach() { # ts body -> the invoked_skills attachment a compaction writes
  jq -cn --arg ts "$1" --arg t "Base directory for this skill: $(dirname "$SKILL")

$2" '{type:"attachment",timestamp:$ts,attachment:{type:"invoked_skills",skills:[{name:"fleet:running-the-decisions-desk",path:"plugin:fleet:running-the-decisions-desk",content:$t}]}}'
}
work() { printf '{"type":"user","timestamp":"%s","message":{"role":"user","content":"desk work"}}\n' "$1"; }

# ---- (1) lib/fleet_desk_skill.py on synthetic transcripts (only on a tree that has it)
if [ -f "$LIB" ]; then
  U=$T/unit; mkdir -p "$U"
  { work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$OLD_BODY"; reattach 2026-12-02T10:00:00Z "$OLD_BODY"; } > "$U/old.jsonl"
  { work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$NOW_BODY"; } > "$U/cur.jsonl"
  { work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$OLD_BODY"; load 2026-12-03T10:00:01Z "$NOW_BODY"; reattach 2026-12-04T10:00:00Z "$NOW_BODY"; } > "$U/reloaded.jsonl"
  { work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$NOW_BODY"; reattach 2026-12-04T10:00:00Z "$OLD_BODY"; } > "$U/lastold.jsonl"
  { work 2026-12-01T10:00:00Z; echo 'not json'; } > "$U/never.jsonl"
  st() { python3 "$LIB" check --desk "$1" --transcript "$2" --root "$KIT" | cut -d'|' -f1; }
  eq "desk_skill: an older copy in the transcript is changed" changed "$(st DECIDE "$U/old.jsonl")"
  eq "desk_skill: the current copy is current" current "$(st DECIDE "$U/cur.jsonl")"
  eq "desk_skill: a reload of the new text after an old one is current" current "$(st DECIDE "$U/reloaded.jsonl")"
  eq "desk_skill: the last copy the session holds wins (an old re-attach after a current load)" changed "$(st DECIDE "$U/lastold.jsonl")"
  eq "desk_skill: no load in the session is never" never "$(st DECIDE "$U/never.jsonl")"
  eq "desk_skill: a desk with no desk skill is none" none "$(st AUTH "$U/old.jsonl")"
  eq "desk_skill: a missing transcript is none" none "$(st DECIDE "$U/missing.jsonl")"
  line=$(python3 "$LIB" check --desk DECIDE --transcript "$U/old.jsonl" --root "$KIT")
  eq "desk_skill: the line names the skill" fleet:running-the-decisions-desk "$(printf '%s' "$line" | cut -d'|' -f2)"
  t "desk_skill: the detail names when the copy it holds came in (the last re-attach)" has "$line" "2026-12-02T10:00:00"
  pr=$(python3 "$LIB" prompt --desk DECIDE --status changed --root "$KIT")
  t "desk_skill: the prompt says invoke the skill again" has "$pr" "invoke it again with the Skill tool: fleet:running-the-decisions-desk"
  t "desk_skill: the prompt names the fallback for a CLI without the skill" has "$pr" "fleet skills show running-the-decisions-desk"
  eq "desk_skill: no prompt when current" "" "$(python3 "$LIB" prompt --desk DECIDE --status current --root "$KIT")"
fi

# ---- (2) the acceptance case: DECIDE holds an older copy of its skill and is restarted
cat > "$T/bin/claude" <<EOS
#!/usr/bin/env bash
n=; prev=; rp=; dd=0
for a in "\$@"; do
  [ "\$prev" = -n ] && n=\$a
  if [ "\$dd" = 1 ]; then rp=\$a; dd=2; fi
  [ "\$a" = -- ] && [ "\$dd" = 0 ] && dd=1
  prev=\$a
done
mkdir -p "$T/argv"; printf '%s\n' "\$@" > "$T/argv/\$n"
[ -z "\$rp" ] || printf '%s' "\$rp" > "$T/prompt/\$n"
printf '> '
while :; do
  f="$T/cmd/\$n"
  if [ -f "\$f" ]; then mv "\$f" "\$f.run"; bash "\$f.run"; fi
  sleep 0.2
done
EOS
chmod +x "$T/bin/claude"
export FLEET_CLAUDE_BIN=$T/bin/claude
R=$FLEET_STATE/roster.json
pane() { jq -r --arg n "$1" '.[$n].pane // ""' "$R" 2>/dev/null; }
sid() { jq -r --arg n "$1" '.[$n].session_id // ""' "$R"; }
live() { local p; p=$(pane "$1"); [ -n "$p" ] && tm list-panes -a -F '#{pane_id} #{pane_dead}' 2>/dev/null | grep -qx "$p 0"; }
status() { printf '{"pid":1,"sessionId":"%s","status":"%s"}\n' "$(sid "$1")" "$2" > "$FLEET_CLAUDE_HOME/sessions/$1.json"; }
LOG=$FLEET_STATE/log/desk-restart-DECIDE.log
INB=$FLEET_STATE/inbox/DECIDE.jsonl
restart() { "$FLEET" desks restart DECIDE --no-proof --poll 0.3 --timeout 60 --wait 2>&1; }
outcomes() { grep -c "desk restart of DECIDE" "$INB" 2>/dev/null || echo 0; }

out=$("$FLEET" desks up --no-proof --dir "$W" --only route,decide 2>&1); rc=$?
t "setup: desks up --only route,decide exits 0" test $rc -eq 0 || printf '    %s\n' "$out"
t "setup: DECIDE is live" live DECIDE
work 2026-12-01T10:00:00Z > "$FLEET_CLAUDE_HOME/projects/slug/$(sid ROUTE).jsonl"
dsid=$(sid DECIDE); oldp=$(pane DECIDE)
TX=$FLEET_CLAUDE_HOME/projects/slug/$dsid.jsonl
{ work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$OLD_BODY"; reattach 2026-12-02T10:00:00Z "$OLD_BODY"; } > "$TX"
status DECIDE idle

n0=$(outcomes); out=$(restart); rc=$?
eq "old copy: restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out" | tail -15
t "old copy: DECIDE is live on a new pane" bash -c 'test -n "$1" && test "$1" != "$2"' _ "$(pane DECIDE)" "$oldp"
eq "old copy: DECIDE resumed its own session" "$dsid" "$(sid DECIDE)"
pr=$(cat "$T/prompt/DECIDE" 2>/dev/null)
# the acceptance line: the resume prompt tells the desk to invoke its desk skill again
t "old copy: the resume prompt tells DECIDE to invoke fleet:running-the-decisions-desk again" has "$pr" "invoke it again with the Skill tool: fleet:running-the-decisions-desk"
t "old copy: the argv resumes the session, then the prompt after --" bash -c 'grep -qx -- "--resume" "$1" && grep -qx -- "$2" "$1" && grep -qx -- "--" "$1"' _ "$T/argv/DECIDE" "$dsid"
t "old copy: the log has a SKILL-CURRENT stale line" grep -q "SKILL-CURRENT stale DECIDE fleet:running-the-decisions-desk" "$LOG"
t "old copy: DECIDE's outcome line says its resume prompt reloads the skill" until_ok 20 bash -c '[ "$(grep -c "desk restart of DECIDE" "$1")" -gt "$2" ] && grep "desk restart of DECIDE" "$1" | tail -1 | grep -q "its resume prompt told it to invoke fleet:running-the-decisions-desk again"' _ "$INB" "$n0"
t "old copy: the one-shot prompt file was consumed by the window script" test ! -e "$FLEET_STATE/launch/DECIDE.resume.txt"

# ---- (3) control: the current text in the transcript adds no prompt
rm -f "$T/prompt/DECIDE"
{ work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$OLD_BODY"; load 2026-12-05T10:00:01Z "$NOW_BODY"; } > "$TX"
status DECIDE idle
out=$(restart); rc=$?
eq "current copy: restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out" | tail -15
t "current copy: no resume prompt reached the desk" test ! -e "$T/prompt/DECIDE"
t "current copy: no -- in its argv" bash -c '! grep -qx -- "--" "$1"' _ "$T/argv/DECIDE"
t "current copy: the log has SKILL-CURRENT ok" bash -c 'grep "SKILL-CURRENT" "$1" | tail -1 | grep -q "SKILL-CURRENT ok DECIDE"' _ "$LOG"

# ---- (4) never loaded: the resume prompt asks for the first load
rm -f "$T/prompt/DECIDE"
work 2026-12-01T10:00:00Z > "$TX"
status DECIDE idle
out=$(restart); rc=$?
eq "never loaded: restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out" | tail -15
t "never loaded: the resume prompt tells DECIDE to invoke its skill" has "$(cat "$T/prompt/DECIDE" 2>/dev/null)" "fleet:running-the-decisions-desk"

# ---- (5) both: a standing Monitor to re-arm (#246) and an old skill copy go in one resume prompt, re-arm first
rm -f "$T/prompt/DECIDE"
at=$(jq -r '.DECIDE.resumedAt // .DECIDE.at' "$R")
WCMD="echo \$\$ >> $T/watch.pids; sleep 300"
{ work 2026-12-01T10:00:00Z; load 2026-12-01T10:00:01Z "$OLD_BODY"
  jq -cn --arg ts "$at" --arg c "$WCMD" '{type:"assistant",timestamp:$ts,message:{role:"assistant",content:[{type:"tool_use",id:"toolu_MON",name:"Monitor",input:{description:"standing test watch",command:$c,timeout_ms:3600000}}]}}'
  jq -cn --arg ts "$at" '{type:"user",timestamp:$ts,message:{role:"user",content:[{type:"tool_result",tool_use_id:"toolu_MON",content:"Monitor started (task bmon0001, expires in 60m)"}]}}'
} > "$TX"
status DECIDE shell
out=$(restart); rc=$?
eq "both: restart exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '    %s\n' "$out" | tail -15
pr=$(cat "$T/prompt/DECIDE" 2>/dev/null)
t "both: the resume prompt re-arms the Monitor" bash -c 'printf "%s\n" "$1" | grep -q "^Monitor {"' _ "$pr"
t "both: the resume prompt reloads the skill" has "$pr" "invoke it again with the Skill tool: fleet:running-the-decisions-desk"
t "both: the re-arm comes before the skill reload" bash -c 'm=$(printf "%s\n" "$1" | grep -n "^Monitor {" | head -1 | cut -d: -f1); s=$(printf "%s\n" "$1" | grep -n "fleet:running-the-decisions-desk" | head -1 | cut -d: -f1); [ -n "$m" ] && [ -n "$s" ] && [ "$m" -lt "$s" ]' _ "$pr"

# ---- (6) --dry-run names the check
out=$("$FLEET" desks restart DECIDE --dry-run 2>&1)
t "--dry-run names the desk skill check" has "$out" "SKILL-CURRENT"

if [ "$FAILS" -gt 0 ]; then echo "test_desks_restart_skill_reload: $FAILS FAIL"; exit 1; fi
echo "test_desks_restart_skill_reload: all PASS"
