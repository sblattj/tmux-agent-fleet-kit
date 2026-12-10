#!/usr/bin/env bash
# Issue #559: fleet launch NAME goal on a Claude lane proves the goal started by finding "Goal set:" in the lane's
# transcript. The transcript of a real lane passes 64 KB within a second of the goal row (the session's first rows
# carry the skills and tools listings), and the check ran `tail | grep -q` under `set -o pipefail`: grep -q quit at
# the match, tail died of SIGPIPE (141) and pipefail made the whole check false on every poll, so the launch printed
# FAIL "no 'Goal set:'" after the proof timeout for a goal that was active.
#   A  goal row, then 200 KB more transcript       -> OK ... goal=active (red before the fix)
#   B  goal row in a small transcript (control)     -> OK ... goal=active
#   C  no goal row ever, 200 KB transcript          -> exit 1 and the "no 'Goal set:'" FAIL text (the FAIL path stays)
# Private tmux server, scratch HOME and FLEET_STATE, a stub claude. Exit 1 on any FAIL.
set -u
. "$(dirname "$0")/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
. "$(dirname "$0")/no_host_roles.sh"
unset TMUX TMUX_PANE
HERE=$(cd "$(dirname "$0")" && pwd -P)
FLEET=$HERE/../bin/fleet
GOAL=$HERE/../bin/fleet-goal
T=$(mktemp -d "${TMPDIR:-/tmp}/fleet-goalset.XXXXXX")
T=$(cd "$T" && pwd -P)
export HOME=$T/home FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config FLEET_DIR=$T
export FLEET_TMUX_SOCKET=goalset-$$ FLEET_TMUX_SESSION=goalset FLEET_NO_DESKS=1 FLEET_STOP_WAIT=0
export FLEET_PROOF_TIMEOUT=8 FLEET_CLAUDE_BIN=$T/stub-claude
mkdir -p "$HOME/.claude/projects/slug" "$FLEET_STATE" "$T/work"
. "$HERE/reap_run_procs.sh"
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"; rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT

# The stub writes its transcript the way Claude does for a goal launch: a few header rows, then the /goal command's
# "Goal set:" row (unless the lane's mode file says nogoal), then the rest of the session's start at once. A bash
# script, so the launcher's env proof skips the env checks it cannot read on macOS and keeps the argv ones.
cat > "$FLEET_CLAUDE_BIN" <<'SH'
#!/usr/bin/env bash
sid= prev= prompt=
for a in "$@"; do [ "$prev" != --session-id ] || sid=$a; prev=$a; prompt=$a; done
mode=$(cat "$FLEET_STATE/$FLEET_NAME.stubmode" 2>/dev/null || echo big)
python3 - "$HOME/.claude/projects/slug/$sid.jsonl" "$mode" "$prompt" <<'PY'
import json, sys
path, mode, prompt = sys.argv[1:]
rows = [{"type": "custom-title"}, {"type": "attachment", "attachment": {"type": "x"}}]
if mode != "nogoal" and prompt.startswith("/goal "):
    rows.append({"type": "user", "message": {"role": "user",
                 "content": "<local-command-stdout>Goal set: %s</local-command-stdout>" % prompt[6:]}})
else:
    rows.append({"type": "user", "message": {"role": "user", "content": prompt}})
if mode != "small":
    rows.append({"type": "attachment", "attachment": {"type": "skill_listing", "content": "s" * 200000}})
with open(path, "a") as f:
    f.write("".join(json.dumps(r) + "\n" for r in rows))
PY
printf '> '
while IFS= read -r _line; do printf '> '; done
sleep 300
SH
chmod +x "$FLEET_CLAUDE_BIN"

goal=$T/goal.json
"$GOAL" new "$goal" --goal 'Prove the goal starts.' >/dev/null
"$GOAL" condition "$goal" > "$T/condition.txt"

FAILS=0
verdict() { # label cond...
  local label=$1; shift
  if "$@"; then echo "PASS $label"; else echo "FAIL $label"; FAILS=$((FAILS + 1)); fi
}
launch() { # lane mode -> sets out and rc
  printf '%s\n' "$2" > "$FLEET_STATE/$1.stubmode"
  rc=0; out=$("$FLEET" launch --cli claude --dir "$T/work" "$1" goal "$T/condition.txt" 2>&1) || rc=$?
  "$FLEET" stop "$1" >/dev/null 2>&1 || true
}

launch gsp-big big
verdict "A: goal row then 200 KB of transcript -> launch exits 0" [ "$rc" = 0 ]
verdict "A: launch prints OK gsp-big ... goal=active" grep -q '^OK gsp-big .* goal=active$' <<< "$out"
verdict "A: no 'Goal set:' FAIL text" bash -c '! grep -q "no '"'"'Goal set:'"'"'" <<< "$1"' _ "$out"
[ "$FAILS" = 0 ] || printf '  A output: %s\n' "$out"

launch gsp-small small
verdict "B: goal row in a small transcript -> OK ... goal=active" grep -q '^OK gsp-small .* goal=active$' <<< "$out"

launch gsp-none nogoal
verdict "C: goal never set -> launch exits non-zero" [ "$rc" != 0 ]
verdict "C: the FAIL names the missing 'Goal set:'" grep -q "no 'Goal set:' in its transcript after 8s" <<< "$out"
verdict "C: no OK line" bash -c '! grep -q "^OK gsp-none" <<< "$1"' _ "$out"

echo "summary: $FAILS failure(s)"
[ "$FAILS" = 0 ]
