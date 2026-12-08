#!/usr/bin/env bash
# Issue #496 with the real launcher: a shared PR lane and a dedicated one start, sleep, park, wake with the same session
# and (the shared one) start fresh. Private tmux server, scratch state and homes, stub claude. Exit 1 on any FAIL.
set -u
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
GOALBIN=$HERE/../bin/fleet-goal
T=$(cd "$(mktemp -d "${TMPDIR:-/tmp}/prlanes.XXXXXX")" && pwd -P)
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset TMUX
. "$HERE/no_host_tick.sh"
no_host_tick "$T"  # issue #383: fleet tick never reads the host's browser or home
export FLEET_TMUX_SOCKET=prlanes-$$
export FLEET_TMUX_SESSION=prlanes
export FLEET_STATE=$T/state
export FLEET_CLAUDE_HOME=$HOME/.claude
export CODEX_HOME=$T/codex
export KIRO_HOME=$T/kiro
export FLEET_AGY_HOME=$T/agy
export FLEET_CONFIG_DIR=$T/config
export FLEET_TICK_NO_MESH_SCAN=1 FLEET_SIDE_WATCH_SPAWN=0 FLEET_GOAL_REARM_SPAWN=0 FLEET_STOP_WAIT=1 FLEET_NO_DESKS=1
export FLEET_CLAUDE_BIN=$T/claude
W=$T/work
mkdir -p "$FLEET_STATE" "$FLEET_CLAUDE_HOME/projects/slug" "$CODEX_HOME" "$KIRO_HOME" "$FLEET_CONFIG_DIR" "$W"
printf '%s\n' '{"prSweep": {"repos": ["example/one"]}}' > "$FLEET_STATE/watch.json"
# The launcher's proof of a start: a transcript with the goal, and the registration of a resumed session.
cat > "$T/claude" <<'EOF'
#!/usr/bin/env bash
sid=; prev=
for a in "$@"; do case $prev in --session-id|--resume) sid=$a ;; esac; prev=$a; done
mkdir -p "$FLEET_CLAUDE_HOME/sessions"
f=$FLEET_CLAUDE_HOME/projects/slug/$sid.jsonl
printf '%s\n' '{"type":"user","message":{"role":"user","content":"<local-command-stdout>Goal set: pr lane</local-command-stdout>"}}' >> "$f"
printf '{"pid": %s, "sessionId": "%s"}\n' $$ "$sid" > "$FLEET_CLAUDE_HOME/sessions/$$.json"
printf '> '
while IFS= read -r _line; do printf '> '; done
EOF
chmod +x "$T/claude"
. "$(dirname "$0")/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
tmux -L "$FLEET_TMUX_SOCKET" -f /dev/null new-session -d -s "$FLEET_TMUX_SESSION" -n home -x 200 -y 50 -c "$T" || { echo "FAIL could not start private tmux"; exit 1; }

FAILS=0
t() { local label=$1; shift; if "$@" >/dev/null 2>&1; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS+1)); return 1; fi; }
eq() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (expected '$2', got '$3')"; FAILS=$((FAILS+1)); fi; }
has() { printf '%s' "$1" | grep -qF -- "$2"; }
R=$FLEET_STATE/roster.json
P=$FLEET_STATE/pr-loops.json
rget() { jq -r --arg n "$1" --arg f "$2" '.[$n][$f] // ""' "$R"; }
owner() { jq -r --arg k "$1" '.loops[$k].lane' "$P"; }
act() { "$FLEET" tick --json | jq -r --arg n "$1" '.[]|select(.name==$n)|.action'; }
snap() { # number build state
  jq -cn --arg k "example/one#$1" --arg b "$2" --arg s "$3" \
    '{pr: {key: $k, state: $s, headSha: ("a" * 40), author: "fixture-author", host: "github", build: $b,
      reviewState: "pending", url: "https://github.com/example/one/pull/1"}, me: {ids: ["fixture-author"]}, threads: [], tasks: []}' \
    > "$T/snap-$1.json"
}
as() { local lane=$1; shift; FLEET_NAME=$lane FLEET_ROLE=worker "$@"; }
# what Claude leaves in the transcript when a goal ends on GOAL WAIT
slept() { # lane wait-output
  python3 - "$FLEET_CLAUDE_HOME/projects/slug/$(rget "$1" session_id).jsonl" "$2" <<'PY'
import json, sys
cond = "/goal pr lane. Or stop after 3 turns."
rows = [{"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Goal set: pr lane</local-command-stdout>"}},
        {"type": "attachment", "attachment": {"type": "goal_status", "met": False, "sentinel": True, "condition": cond}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": sys.argv[2]}]}},
        {"type": "attachment", "attachment": {"type": "goal_status", "met": True, "condition": cond, "reason": "GOAL WAIT"}}]
with open(sys.argv[1], "w") as f:
    for r in rows:
        f.write(json.dumps(r) + "\n")
PY
}
mail() { FLEET_NAME=$1 python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh; print(fleet_mesh.read_inbox(sys.argv[2]))' "$HERE/../lib" "$1"; }
goal_of() { printf '%s/pr-loops/%s.goal.json' "$FLEET_STATE" "$1"; }

"$FLEET" pr-lanes on >/dev/null || { echo "FAIL on"; exit 1; }

# ---- two PRs, one real shared lane
for n in 1 2; do
  snap "$n" passing open
  out=$("$FLEET" pr-loop start "example/one#$n" "$T/snap-$n.json" --as author --cli claude --dir "$W" 2>&1); rc=$?
  eq "start of PR $n exits 0" 0 "$rc"
  [ "$rc" = 0 ] || printf '%s\n' "$out" | sed 's/^/    | /'
done
eq "both PRs belong to the shared lane" "prs-authored prs-authored" "$(owner example/one#1) $(owner example/one#2)"
eq "one lane runs" prs-authored "$(jq -r 'keys|join(" ")' "$R")"
eq "its roster row has the kit's goal" "$(goal_of prs-authored)" "$(rget prs-authored goalFile)"
t "its window is on the private server" bash -c 'tmux -L "$1" list-windows -t "$2" -F "#{window_name}" | grep -qx prs-authored' _ "$FLEET_TMUX_SOCKET" "$FLEET_TMUX_SESSION"

# ---- the shared lane, a worker, moves a PR with a failing check to its own real lane
snap 1 failing open
as prs-authored "$FLEET" pr-loop update example/one#1 "$T/snap-1.json" >/dev/null
out=$(as prs-authored "$FLEET" launch --no-proof --cli claude --dir "$W" sneaky prompt hi 2>&1); rc=$?
t "control: the shared lane can't launch anything itself" test "$rc" != 0
out=$(as prs-authored "$FLEET" pr-lanes dedicate example/one#1 --why "the build needs a code fix" 2>&1); rc=$?
eq "dedicate exits 0" 0 "$rc"
[ "$rc" = 0 ] || printf '%s\n' "$out" | sed 's/^/    | /'
own=$(owner example/one#1)
t "the PR has its own lane" test "$own" != prs-authored
eq "two lanes run" 2 "$(jq length "$R")"
eq "the new lane is a worker on its own goal" "worker $(goal_of "$own")" "$(rget "$own" role) $(rget "$own" goalFile)"
eq "the shared lane keeps the other PR" prs-authored "$(owner example/one#2)"

# ---- each lane may use only its own goal file
out=$(as "$own" "$GOALBIN" wait "$(goal_of prs-authored)" 2>&1); rc=$?
t "the dedicated lane can't wait on the shared lane's goal" test "$rc" != 0

# ---- sleep: the shared lane with nothing to do is parked
jq '.loops["example/one#2"].state="waiting-on-us"' "$P" > "$T/p" && mv "$T/p" "$P"
out=$(as prs-authored "$GOALBIN" wait "$(goal_of prs-authored)" 2>&1); rc=$?
t "control: no wait while a PR waits on us" test "$rc" != 0
jq '.loops["example/one#2"].state="waiting-on-them"' "$P" > "$T/p" && mv "$T/p" "$P"
out=$(as prs-authored "$GOALBIN" wait "$(goal_of prs-authored)" 2>&1); rc=$?
t "the shared lane ends on GOAL WAIT" has "$out" "GOAL WAIT: every PR of prs-authored waits on them" || printf '%s\n' "$out" | sed 's/^/    | /'
slept prs-authored "$out"
eq "control: tick leaves it up while its mail is unread" - "$(act prs-authored)"
mail prs-authored >/dev/null
eq "tick says park" park "$(act prs-authored)"
sid=$(rget prs-authored session_id)
out=$("$FLEET" park prs-authored --no-compact 2>&1); rc=$?
eq "park exits 0" 0 "$rc"
[ "$rc" = 0 ] || printf '%s\n' "$out" | sed 's/^/    | /'
eq "it is parked" parked "$(rget prs-authored status)"

# ---- wake: same session; after enough PRs left, a fresh one that keeps its unread mail
out=$("$FLEET" send prs-authored "PR-LOOP WAKE example/one#2 [t1]: needs-work" 2>&1)
eq "a wake reopens it" live "$(rget prs-authored status)"
eq "with the same session" "$sid" "$(rget prs-authored session_id)"
slept prs-authored "GOAL WAIT: every PR of prs-authored waits on them"
out=$("$FLEET" park prs-authored --no-compact --force 2>&1)
eq "parked again" parked "$(rget prs-authored status)"
jq '.prSweep.lanes.rebuildAfter=1' "$FLEET_STATE/watch.json" > "$T/w" && mv "$T/w" "$FLEET_STATE/watch.json"
jq '.lanesSession["prs-authored"]="2020-01-01T00:00:00Z"' "$P" > "$T/p" && mv "$T/p" "$P"
before=$(wc -l < "$FLEET_STATE/inbox/prs-authored.jsonl")
out=$("$FLEET" send prs-authored "PR-LOOP WAKE example/one#2 [t2]: needs-work" 2>&1)
eq "the next wake reopens it too" live "$(rget prs-authored status)"
t "with a fresh session" test "$(rget prs-authored session_id)" != "$sid"
eq "in goal mode" goal "$(rget prs-authored mode)"
eq "on the kit's goal" "$(goal_of prs-authored)" "$(rget prs-authored goalFile)"
eq "no mail is lost" $((before + 1)) "$(($(wc -l < "$FLEET_STATE/inbox/prs-authored.jsonl")))"
out=$(mail prs-authored)
t "both wakes are unread in the fresh session" bash -c 'printf "%s" "$1" | grep -q "\[t1\]" && printf "%s" "$1" | grep -q "\[t2\]"' _ "$out"

# ---- the dedicated lane closes with its PR
snap 1 passing merged
as "$own" "$FLEET" pr-loop update example/one#1 "$T/snap-1.json" >/dev/null
out=$("$FLEET" pr-lanes status 2>&1)
t "status names the lane to retire" has "$out" "RETIRE $own"
out=$("$FLEET" park "$own" --no-compact 2>&1); rc=$?
eq "and it parks without --force" "0 parked" "$rc $(rget "$own" status)"

echo "---"
if [ "$FAILS" -eq 0 ]; then echo "ALL PASS test_pr_lanes_tmux.sh"; exit 0; fi
echo "$FAILS FAIL(S) test_pr_lanes_tmux.sh"; exit 1
