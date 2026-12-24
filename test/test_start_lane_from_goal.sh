#!/usr/bin/env bash
# Issue #1011: a lane with a goal file and no session on this computer (moved here from another one) starts fresh on
# its goal, by `fleet reopen` and by a message.
#   0  control: a lane with a session still resumes it (green before the change too)
#   A  plain reopen, and reopen --fresh: one start on the goal, with a note that names the goal file and the inbox
#   B  a message: the lane runs, the message is in its inbox once, unread, and not in the first prompt
#   C  two messages at once: one start, both messages in the inbox
#   D  folder missing, goal file bad or missing, fleet on hold: a plain reason, nothing started, the row as it was
#   E  a lane that ran here and lost its session id keeps the old refusal, on both paths
#   F  a first start that dies leaves the lane parked with no session, and the next one starts it from the goal; one that
#      dies after it set the goal keeps its session, and the next one resumes it
# The real launcher, lifecycle and mesh on a private tmux server, temp state and home, a stub claude. SLG_KIT runs
# another tree (a red run against an older commit). Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
unset TMUX TMUX_PANE CLAUDE_CONFIG_DIR
HERE=$(cd "$(dirname "$0")" && pwd -P)
KIT=$(cd "${SLG_KIT:-$HERE/..}" && pwd -P)
FLEET=$KIT/bin/fleet
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-slg.XXXXXX")
T=$(cd "$T" && pwd -P)
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_DIR=$T PYTHONDONTWRITEBYTECODE=1
export FLEET_TMUX_SOCKET=slg-$$ FLEET_TMUX_SESSION=slg FLEET_NO_DESKS=1 FLEET_STOP_WAIT=0 FLEET_SIDE_WATCH_SPAWN=0
export FLEET_PROOF_TIMEOUT=15 FLEET_CLAUDE_BIN=$T/stub-claude FLEET_SCHEDULE_SPAWN=0
mkdir -p "$HOME/.claude/projects/slug" "$HOME/.claude/sessions" "$FLEET_STATE/handoff/peers" "$FLEET_STATE/schedule" \
  "$T/work" "$T/starts" "$T/typed"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

# One line per start in starts/NAME, the first prompt in starts/NAME.prompt, every typed line in typed/NAME. A lane
# with a starts/NAME.die file ends at once with no transcript, as a CLI that can't start does.
printf '#!/usr/bin/env bash\nexport T=%q\n' "$T" > "$FLEET_CLAUDE_BIN"
cat >> "$FLEET_CLAUDE_BIN" <<'SH'
sid= prev= prompt= how=new
for a in "$@"; do
  case $prev in --session-id) sid=$a ;; --resume) sid=$a how=resume ;; esac
  prev=$a; prompt=$a
done
echo "$how $sid" >> "$T/starts/$FLEET_NAME"
printf '%s' "$prompt" > "$T/starts/$FLEET_NAME.prompt"
[ ! -e "$T/starts/$FLEET_NAME.die" ] || exit 1
python3 - "$HOME/.claude/projects/slug/$sid.jsonl" "$prompt" "$how" <<'PY'
import json, os, sys
path, prompt, how = sys.argv[1:]
if how == "new":
    text = "<local-command-stdout>Goal set: %s</local-command-stdout>" % prompt[6:] if prompt.startswith("/goal ") else prompt
    with open(path, "a") as f:
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
PY
[ ! -e "$T/starts/$FLEET_NAME.dielate" ] || exit 1
printf '{"pid":%s}\n' "$$" > "$HOME/.claude/sessions/$$.json"
printf '> '
while IFS= read -r line; do printf '%s\n' "$line" >> "$T/typed/$FLEET_NAME"; printf '> '; done
sleep 300
SH
chmod +x "$FLEET_CLAUDE_BIN"

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { if printf '%s' "$2" | grep -qF -- "$3"; then echo "PASS $1"; else echo "FAIL $1: '$3' not in: $(printf '%s' "$2" | tail -3)"; FAILS=$((FAILS+1)); fi; }
until_() { local i=0; while [ "$i" -lt 100 ]; do "$@" >/dev/null 2>&1 && return 0; sleep 0.1; i=$((i+1)); done; return 1; }
ctl=$(FAILS=0; eq inner a b; has inner2 abc z; echo "n=$FAILS")
t "control: failing checks are counted" grep -q '^n=2$' <<< "$ctl"

R=$FLEET_STATE/roster.json
printf '{}\n' > "$R"
row() { jq -cS --arg n "$1" '.[$n]' "$R"; }
get() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] | if . == null then "" else tostring end' "$R"; }
put() { jq --arg n "$1" --argjson x "$2" '.[$n] = ((.[$n] // {}) + $x)' "$R" > "$R.t" && mv "$R.t" "$R"; }
goalf() { printf '%s/handoff/peers/%s.goal.json\n' "$FLEET_STATE" "$1"; }
moved() { # name: what an import leaves
  "$KIT/bin/fleet-goal" new "$(goalf "$1")" --goal "Write one line for $1." >/dev/null
  put "$1" "$(jq -nc --arg n "$1" --arg d "$T/work" --arg g "$(goalf "$1")" '{name:$n,cli:"claude",role:"worker",mode:"goal",
    dir:$d,status:"parked",parkedAt:"2026-12-01T00:00:00Z",at:"2026-12-01T00:00:00Z",goalFile:$g,goalState:"active",
    keepTools:"",blockedTools:"",startFromGoal:true}')"
}
starts() { if [ -f "$T/starts/$1" ]; then wc -l < "$T/starts/$1" | tr -d ' '; else echo 0; fi; }
reopen() { rc=0; out=$("$FLEET" reopen "$@" 2>&1) || rc=$?; }
msg() { python3 - "$KIT/lib" "$1" "$2" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import fleet_mesh
print(fleet_mesh.deliver("ROUTE", sys.argv[2], sys.argv[3]))
PY
}
inbox() { cat "$FLEET_STATE/inbox/$1.jsonl" 2>/dev/null; }
alive() { [ "$(get "$1" status)" = live ] && tmux -L "$FLEET_TMUX_SOCKET" list-panes -a -F '#{pane_id} #{pane_dead}' | grep -qx "$(get "$1" pane) 0"; }

# 0. control
SID=00000000-0000-4000-8000-000000001011
moved slg-old; put slg-old "{\"session_id\":\"$SID\",\"startFromGoal\":null}"
echo '{"type":"user","message":{"role":"user","content":"hello"}}' > "$HOME/.claude/projects/slug/$SID.jsonl"
reopen slg-old
eq "0 a lane with a session resumes it" "0 resume $SID" "$rc $(cat "$T/starts/slg-old" 2>/dev/null)"

# A. reopen, plain and --fresh
moved slg-plain
reopen slg-plain
eq "A plain reopen exits 0" 0 "$rc"; [ "$rc" = 0 ] || printf '  %s\n' "$out"
t "A the lane is live in its pane" alive slg-plain
eq "A one new session" "1 new" "$(starts slg-plain) $(cut -d' ' -f1 "$T/starts/slg-plain" 2>/dev/null)"
p=$(cat "$T/starts/slg-plain.prompt" 2>/dev/null)
has "A it starts on its goal" "$p" "/goal Work the living goal file $(goalf slg-plain). Read it before every action"
has "A the first prompt names the note" "$p" "$FLEET_STATE/handoff/slg-plain.md"
note=$(cat "$FLEET_STATE/handoff/slg-plain.md" 2>/dev/null)
has "A the note names the goal file" "$note" "$(goalf slg-plain)"
has "A the note names the inbox" "$note" "$FLEET_STATE/inbox/slg-plain.jsonl"
eq "A the mark is gone and a session is on the row" "/yes" "$(get slg-plain startFromGoal)/$([ -n "$(get slg-plain session_id)" ] && echo yes)"
moved slg-fresh
reopen slg-fresh --fresh
eq "A reopen --fresh starts it on its goal too" "0 1 yes" "$rc $(starts slg-fresh) $(grep -q '^/goal Work' "$T/starts/slg-fresh.prompt" 2>/dev/null && echo yes)"
moved slg-bare; put slg-bare '{"startFromGoal":null}'
reopen slg-bare
eq "A a row with no mark that never ran here starts too" "0 1" "$rc $(starts slg-bare)"

# B. a message
moved slg-msg
out=$(msg slg-msg "please look at item 7")
t "B the message starts the lane" alive slg-msg || printf '  %s\n' "$out"
has "B the sender is told" "$out" "reopened slg-msg"
eq "B one start" 1 "$(starts slg-msg)"
eq "B the message is in the inbox once" 1 "$(inbox slg-msg | grep -c 'please look at item 7')"
eq "B and still unread" 0 "$(cat "$FLEET_STATE/inbox/slg-msg.cursor" 2>/dev/null || echo 0)"
t "B the first prompt does not repeat the message" bash -c '[ -s "$1" ] && ! grep -q "item 7" "$1"' _ "$T/starts/slg-msg.prompt"
t "B the lane is told to read its inbox" until_ grep -q 'run peer_inbox' "$T/typed/slg-msg"

# C. two messages at once
moved slg-two
msg slg-two "first of two" > "$T/o1" 2>&1 & p1=$!
msg slg-two "second of two" > "$T/o2" 2>&1 & p2=$!
wait "$p1" "$p2"
t "C the lane runs" alive slg-two
eq "C one start for two messages" 1 "$(starts slg-two)"
eq "C each message is in the inbox once" "1 1" "$(inbox slg-two | grep -c 'first of two') $(inbox slg-two | grep -c 'second of two')"
t "C neither sender is told it failed" bash -c '! grep -q FAILED "$1" "$2"' _ "$T/o1" "$T/o2" || cat "$T/o1" "$T/o2"
t "C the lane is told to read its inbox" until_ grep -q 'run peer_inbox' "$T/typed/slg-two"

# D. nothing starts, and the reason is plain
refused() { # label name reason
  local label=$1 n=$2 before
  before=$(row "$n")
  reopen "$n"
  eq "D $label: reopen fails" 1 "$rc"
  has "D $label: reopen says why" "$out" "$3"
  out=$(msg "$n" "hello $n")
  has "D $label: the sender sees why" "$out" "$3"
  eq "D $label: the message is kept, once" 1 "$(inbox "$n" | grep -c "hello $n")"
  eq "D $label: nothing started" 0 "$(starts "$n")"
  eq "D $label: the row is as it was" "$before" "$(row "$n")"
}
moved slg-nodir; put slg-nodir "{\"dir\":\"$T/not-here\"}"
refused "folder missing" slg-nodir "its folder $T/not-here is not on this computer"
moved slg-bad; echo '{"goal": ""}' > "$(goalf slg-bad)"
refused "bad goal file" slg-bad "its goal file is not usable"
moved slg-nogoal; rm -f "$(goalf slg-nogoal)"
refused "goal file missing" slg-nogoal "its goal file is not usable"
moved slg-held
echo now > "$FLEET_STATE/schedule/hold"
refused "fleet on hold" slg-held "fleet schedule start"
SID2=00000000-0000-4000-8000-000000001012
moved slg-old2; put slg-old2 "{\"session_id\":\"$SID2\",\"startFromGoal\":null}"
cp "$HOME/.claude/projects/slug/$SID.jsonl" "$HOME/.claude/projects/slug/$SID2.jsonl"
reopen slg-old2
eq "D the hold does not stop a lane that has a session" "0 1" "$rc $(starts slg-old2)"
rm -f "$FLEET_STATE/schedule/hold"
reopen slg-held
eq "D after the hold the same lane starts" "0 1" "$rc $(starts slg-held)"

# E. it ran here and lost its session id
SID3=00000000-0000-4000-8000-000000001013
cp "$HOME/.claude/projects/slug/$SID.jsonl" "$HOME/.claude/projects/slug/$SID3.jsonl"
for how in launch lastWorking laneId; do
  n=slg-lost-$how
  moved "$n"; put "$n" '{"startFromGoal":null}'
  case $how in
    launch) mkdir -p "$FLEET_STATE/launch"; echo "{\"name\":\"$n\",\"sessionId\":\"$SID3\",\"env\":{}}" > "$FLEET_STATE/launch/$n.launch.json" ;;
    lastWorking) put "$n" "{\"lastWorking\":{\"claude\":{\"session_id\":\"$SID3\"}}}" ;;
    laneId) put "$n" '{"laneId":"11111111-0000-4000-8000-000000001013"}' ;;
  esac
  reopen "$n"
  has "E lost session ($how): reopen refuses as before" "$out" "lane $n has no session id; use: fleet reopen $n --fresh"
  out=$(msg "$n" "hello $n")
  has "E lost session ($how): so does a message" "$out" "has no session id"
  eq "E lost session ($how): nothing started, message kept" "0 1" "$(starts "$n") $(inbox "$n" | grep -c "hello $n")"
done

# F. the first start dies
moved slg-dies; touch "$T/starts/slg-dies.die"
export FLEET_PROOF_TIMEOUT=4
reopen slg-dies
export FLEET_PROOF_TIMEOUT=15
eq "F a start that dies fails" 1 "$rc"
eq "F the lane is parked with no session, marked, goal active" "parked//true/active" \
  "$(get slg-dies status)/$(get slg-dies session_id)/$(get slg-dies startFromGoal)/$(get slg-dies goalState)"
rm -f "$T/starts/slg-dies.die"
out=$(msg slg-dies "try again")
t "F a message then starts it" alive slg-dies || printf '  %s\n' "$out"
# three: the first launch tries twice, in fullscreen and then on the normal screen (#1071)
eq "F from the goal again, not a resume" "new new new" "$(cut -d' ' -f1 "$T/starts/slg-dies" | tr '\n' ' ' | sed 's/ $//')"
moved slg-late; touch "$T/starts/slg-late.dielate"
export FLEET_PROOF_TIMEOUT=4
reopen slg-late
export FLEET_PROOF_TIMEOUT=15
sid=$(get slg-late session_id)
t "F a start that dies after it set the goal keeps its session" [ -n "$sid" ]
rm -f "$T/starts/slg-late.dielate"
reopen slg-late
eq "F and the next start resumes it" "0 resume $sid" "$rc $(tail -1 "$T/starts/slg-late")"

[ "$FAILS" -eq 0 ] && echo "ALL PASS" || echo "$FAILS FAILED"
[ "$FAILS" -eq 0 ]
