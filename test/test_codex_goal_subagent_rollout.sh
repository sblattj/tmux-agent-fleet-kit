#!/usr/bin/env bash
# #871: a Codex lane whose process also writes a subagent thread's rollout still owns its roster session, so
# goal-rearm works; a second unrelated root rollout in the same pane still refuses.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
T=$(mktemp -d "${TMPDIR:-/tmp}/codex-subagent.XXXXXX")
. "$(dirname "$0")/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=codex-subagent-$$ FLEET_TMUX_SESSION=codex-subagent
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex
export FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=5 FLEET_WAKE_QUIET=0 FLEET_STOP_WAIT=0
export FLEET_GOAL_REARM_NOW_WAIT=4 FLEET_GOAL_REARM_CONFIRM=4 FLEET_GOAL_REARM_LAND=2 FLEET_GOAL_REARM_WAIT=4 FLEET_GOAL_REARM_POLL=0.1
export FLEET_ROLES_FILE=$T/roles.toml
export FLEET_CODEX_BIN=$HERE/stubs/codex-goal
FLEET=$HERE/../bin/fleet
mkdir -p "$CODEX_HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work"
printf '[cli]\ndesks = "codex"\n' > "$FLEET_ROLES_FILE"
goal="$T/codex.goal.json"
"$HERE/../bin/fleet-goal" new "$goal" --goal 'Codex subagent rollout regression' --report-to ROUTE >/dev/null
"$HERE/../bin/fleet-goal" condition "$goal" > "$T/condition.txt"
"$HERE/../bin/fleet-goal" condition "$goal" --turns 11 > "$T/rearm.txt"

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}

verdict 'pane_session keeps one root and drops only subagents of a root open beside it' \
  env PYTHONPATH="$HERE/../lib" CODEX_HOME="$T/unit-codex" python3 - <<'PY_UNIT'
import json, pathlib, os
from unittest.mock import patch

import fleet_codex_goal as goal

home = pathlib.Path(os.environ["CODEX_HOME"])
day = home / "sessions" / "2026" / "01" / "01"
day.mkdir(parents=True)
ROOT, SUB, DEEP, OTHER, OTHERSUB = ("00000000-0000-4000-8000-%012d" % n for n in range(1, 6))


def rollout(sid, meta=True, **payload):
    path = day / f"rollout-2026-01-01T00-00-00-{sid}.jsonl"
    line = {"type": "session_meta", "payload": {"id": sid, "session_id": sid, "base_instructions": {"text": "x" * 70000},
                                                **payload}}
    path.write_text((json.dumps(line) if meta else "") + "\n")
    return str(path)


def sub(sid, parent, root, depth=1):
    return rollout(sid, session_id=root, parent_thread_id=parent, thread_source="subagent",
                   source={"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": depth}}})


cases = [
    ("root with its subagent", [rollout(ROOT, thread_source="user"), sub(SUB, ROOT, ROOT)], ROOT),
    ("root with depth-2 subagents", [rollout(ROOT), sub(SUB, ROOT, ROOT), sub(DEEP, SUB, ROOT, 2)], ROOT),
    ("two unrelated roots", [rollout(ROOT), rollout(OTHER)], None),
    ("a subagent of a root open elsewhere", [rollout(ROOT), sub(OTHERSUB, OTHER, OTHER)], None),
    ("root with a subagent of another root", [rollout(ROOT), rollout(OTHER), sub(SUB, ROOT, ROOT)], None),
    ("rollouts with no meta keep their filename ids", [rollout(ROOT, meta=False), rollout(OTHER, meta=False)], None),
    ("one rollout with no meta", [rollout(ROOT, meta=False)], ROOT),
]
failed = False
for label, files, want in cases:
    with patch.object(goal.mesh, "_tmux_out", return_value="4242\n"), \
         patch.object(goal, "codex_home", return_value=home.resolve()), \
         patch.object(goal, "_open_files", return_value=iter([str(pathlib.Path(f).resolve()) for f in files])):
        got = goal.pane_session("unit", "%1")
    ok = got == want
    failed |= not ok
    print(f"{'PASS' if ok else 'FAIL'} {label}: got {got}, want {want}")
raise SystemExit(failed)
PY_UNIT

check_active() {
  local lane=$1 condition=$2 sid
  sid=$(jq -er --arg n "$lane" '.[$n].session_id' "$FLEET_STATE/roster.json") || return 1
  python3 - "$sid" "$FLEET_STATE/$lane.sid" "$condition" <<'PY'
import os, pathlib, sqlite3, sys
sid, written, condition = sys.argv[1:]
assert sid == pathlib.Path(written).read_text()
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    row = db.execute("select status, objective from thread_goals where thread_id=?", (sid,)).fetchone()
assert row == ("active", pathlib.Path(condition).read_text().strip().removeprefix("/goal "))
PY
}
mark_complete() {
  python3 - "$(cat "$FLEET_STATE/$1.sid")" <<'PY_DB'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    db.execute("update thread_goals set status='complete' where thread_id=?", (sys.argv[1],))
PY_DB
}
spawned() {
  : > "$FLEET_STATE/$1.spawn"
  for ((i=0; i<50; i++)); do
    [ -s "$FLEET_STATE/$1.extra" ] && return 0
    sleep 0.1
  done
  return 1
}

for lane in CX871SUBAGENT CX871ROGUE; do
  out=$("$FLEET" launch --dir "$T/work" "$lane" goal "$T/condition.txt" 2>&1) || true
  verdict "$lane launch activates its goal" check_active "$lane" "$T/condition.txt"
  verdict "$lane opened its second writable rollout" spawned "$lane"
  mark_complete "$lane"
done

out=$("$FLEET" goal-rearm CX871SUBAGENT --turns 11 2>&1) || true
printf '%s\n' "$out"
verdict 're-arm beside a subagent rollout proves the roster session' \
  grep -q "^OK goal-rearm CX871SUBAGENT: .*$(cat "$FLEET_STATE/CX871SUBAGENT.sid")" <<< "$out"
verdict 're-arm beside a subagent rollout stores the new condition' check_active CX871SUBAGENT "$T/rearm.txt"

out=$("$FLEET" goal-rearm CX871ROGUE --turns 11 2>&1) || true
printf '%s\n' "$out"
verdict 'a second unrelated root rollout still refuses the re-arm' \
  grep -q '^FAIL .*does not own the roster session' <<< "$out"
verdict 'the refused re-arm typed nothing more into the pane' \
  test "$(grep -c '^/goal ' "$FLEET_STATE/CX871ROGUE.submitted")" -eq 1
[ "$fails" -eq 0 ]
