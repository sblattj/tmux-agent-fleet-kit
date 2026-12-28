#!/usr/bin/env bash
# #424: exercise the launcher against a TUI that treats a startup prompt as text.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
T=$(mktemp -d "${TMPDIR:-/tmp}/codex-goal.XXXXXX")
. "$(dirname "$0")/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=codex-goal-$$ FLEET_TMUX_SESSION=codex-goal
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
goal="$T/codex.goal.json"
"$HERE/../bin/fleet-goal" new "$goal" --goal 'Codex goal regression' --report-to ROUTE >/dev/null
"$HERE/../bin/fleet-goal" condition "$goal" > "$T/condition.txt"

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}

verdict 'Codex classifies wide and narrow composer screens and refuses occupied input' \
  env PYTHONPATH="$HERE/../lib" python3 - <<'PY_SCREEN'
from unittest.mock import patch

import fleet_codex_goal as goal

placeholder = "› \x1b[2mAsk Codex to do anything\x1b[0m"
wide_footer = "\n\n  GPT-6.2-Sol default · /test/work · lane\n  ? for shortcuts    1 warning"
narrow_footer = ("\n\n  GPT-6.2-Sol default · /test/path/that/needs/to/wrap/onto/another/row/"
                 "\n  work · lane\n  ← for agents         Goal stalled (/goal resume) · 1 warning · f2 to view")
cases = [
    ("wide idle", placeholder + wide_footer, 2, 0, "empty", "empty"),
    ("narrow idle without a hint", placeholder + "\n\n  GPT-6.2-Sol default", 2, 0, "empty", "empty"),
    ("narrow stalled", placeholder + narrow_footer, 2, 0, "empty", "empty"),
    ("narrow running", "  Working (esc to interrupt)\n\n" + placeholder + narrow_footer,
     2, 2, "other", "busy"),
    ("narrow typed exact placeholder", "› Ask Codex to do anything" + narrow_footer, 2, 0, "other", "busy"),
]
failed = False
for label, screen, x, y, want_screen, _ in cases:  # issue #1175: with `running` an open turn is no obstacle, typed text is
    with patch.object(goal.mesh, "_read_screen", return_value=(screen, x, y, False)):
        got = goal._box_empty("%test"), goal._box_empty("%test", True)
        if got != (want_screen == "empty", want_screen == "empty" or label == "narrow running"):
            print(label, "box empty:", got)
            failed = True
with patch.object(goal.mesh, "_read_screen", return_value=("  Working (esc to interrupt)\n\n› Ask Codex to do anything\n\n  Pursuing goal", 2, 2, False)):
    failed = failed or bool(goal._box_empty("%test", True))  # typed by hand, not the dim hint
for label, screen, x, y, want_screen, want_report in cases:
    with patch.object(goal.mesh, "_read_screen", return_value=(screen, x, y, False)):
        result = goal._screen("%test")[0]
        try:
            reported = goal._reported_ui("%test", lambda: True, 0)
        except RuntimeError:
            reported = "undrawn"
    ok = (result, reported) == (want_screen, want_report)
    failed |= not ok
    print(f"{'PASS' if ok else 'FAIL'} {label}: composer={result}, startup={reported}")
raise SystemExit(failed)
PY_SCREEN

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
no_live_pane() {
  local pane listing
  pane=$(jq -r --arg lane "$1" '.[$lane].pane // empty' "$FLEET_STATE/roster.json")
  [ -n "$pane" ] || return 1
  listing=$(tmux -L "$FLEET_TMUX_SOCKET" list-panes -s -t "=$FLEET_TMUX_SESSION" -F '#{pane_id}') || return 1
  ! grep -qx "$pane" <<< "$listing"
}

has_codex_settings() {
  jq -e --arg model "$1" --arg effort "model_reasoning_effort=$2" '
    (index("-m") as $i | $i != null and .[$i + 1] == $model)
    and (index($effort) as $i | $i != null and .[$i - 1] == "-c")
  ' "$FLEET_STATE/CX424.argv.json" >/dev/null
}

printf '[cli]\ndesks = "codex"\n' > "$FLEET_ROLES_FILE"
rc=0
out=$("$FLEET" launch --dir "$T/work" CX424 goal "$T/condition.txt" 2>&1) || rc=$?
verdict 'typed /goal activates the pane session with the complete condition' check_active CX424 "$T/condition.txt"
verdict 'launcher reports the verified session as active' grep -q '^OK CX424 .*goal=active$' <<< "$out"
verdict 'goal launch inherits and records the Codex desk CLI' \
  test "$(jq -r .CX424.cli "$FLEET_STATE/roster.json")" = codex
verdict 'inherited Codex goal launch passes the kit model and effort' has_codex_settings gpt-6.2-sol medium
if [ "$rc" -ne 0 ]; then printf '%s\n' "$out"; fi

out=$("$FLEET" launch --cli codex --dir "$T/work" CX424PROMPT prompt 'Echo ready.' 2>&1) || true
verdict 'prompt records its own session over a newer sibling in the same directory' \
  test "$(jq -r .CX424PROMPT.session_id "$FLEET_STATE/roster.json")" = "$(cat "$FLEET_STATE/CX424PROMPT.sid")"
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424NOSID prompt 'Echo ready.' 2>&1) || true
verdict 'prompt leaves id empty when only a sibling session can be found' \
  test "$(jq -r .CX424NOSID.session_id "$FLEET_STATE/roster.json")" = null
verdict 'prompt reports when the session id is pending' grep -q '^OK CX424NOSID .*session=pending ' <<< "$out"

# These launches share a directory and each starts before the other has finished.
"$FLEET" launch --cli codex --dir "$T/work" CX424PARPROMPT prompt 'Echo ready.' > "$T/parallel-prompt" 2>&1 &
prompt_pid=$!
"$FLEET" launch --cli codex --dir "$T/work" CX424PARGOAL goal "$T/condition.txt" > "$T/parallel-goal" 2>&1 &
goal_pid=$!
verdict 'simultaneous prompt launch succeeds' wait "$prompt_pid"
verdict 'simultaneous goal launch succeeds' wait "$goal_pid"
verdict 'simultaneous prompt records the pane session' \
  test "$(jq -r .CX424PARPROMPT.session_id "$FLEET_STATE/roster.json")" = "$(cat "$FLEET_STATE/CX424PARPROMPT.sid")"
verdict 'simultaneous goal activates the pane session' check_active CX424PARGOAL "$T/condition.txt"

rc=0
# Q822: an update menu that ignores Esc (its Skip) still fails the start; it never gets Enter ("Update now")
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424UPDATESTUCK goal "$T/condition.txt" 2>&1) || rc=$?
verdict 'launch reports the update menu' grep -q '^FAIL .*Codex shows its update menu' <<< "$out"
verdict 'failed launch reports the confirmed closure' grep -q '^FAIL .*pane .* was closed$' <<< "$out"
verdict 'update menu receives only Esc, never Enter' \
  test "$(od -An -c "$FLEET_STATE/CX424UPDATESTUCK.keys" | tr -d ' \n')" = '033033'
verdict 'failed activation leaves no live pane' no_live_pane CX424UPDATESTUCK
if [ "$rc" -ne 0 ]; then printf '%s\n' "$out"; fi
out=$("$FLEET" launch --cli codex --dir "$T/work" CX424TRUST goal "$T/condition.txt" 2>&1) || true
verdict 'trust question receives no input' test ! -s "$FLEET_STATE/CX424TRUST.keys"
verdict 'launch reports workspace trust' grep -q '^FAIL .*workspace trust' <<< "$out"

out=$("$FLEET" launch --cli codex --dir "$T/work" CX424MISSING goal "$T/condition.txt" 2>&1) || true
verdict 'an unrelated active goal cannot prove this pane' grep -q '^FAIL .*not recorded in the pane session' <<< "$out"
verdict 'a pane with an unproven goal is closed' no_live_pane CX424MISSING

# A tmux observation failure is not proof that a pane disappeared. A failed teardown is reported.
mkdir -p "$T/tmux-shim"
real_tmux=$(command -v tmux)
cat > "$T/tmux-shim/tmux" <<'SHIM'
#!/usr/bin/env bash
for arg in "$@"; do
  case $arg in list-panes|kill-pane) [ "${CX424_FAIL_TMUX:-}" != "$arg" ] || exit 1 ;; esac
done
exec "$CX424_REAL_TMUX" "$@"
SHIM
chmod +x "$T/tmux-shim/tmux"
export CX424_REAL_TMUX=$real_tmux
if PATH="$T/tmux-shim:$PATH" CX424_FAIL_TMUX=list-panes no_live_pane CX424UPDATESTUCK; then
  verdict 'pane absence requires a successful tmux listing' false
else
  verdict 'pane absence requires a successful tmux listing' true
fi
out=$(PATH="$T/tmux-shim:$PATH" CX424_FAIL_TMUX=kill-pane "$FLEET" launch --cli codex --dir "$T/work" CX424STOPUPDATESTUCK goal "$T/condition.txt" 2>&1) || true
verdict 'failed teardown names the surviving pane and recovery command' grep -q '^FAIL .*pane .* is still open; run fleet stop CX424STOPUPDATESTUCK' <<< "$out"
if no_live_pane CX424STOPUPDATESTUCK; then
  verdict 'failed teardown control left a pane alive' false
else
  verdict 'failed teardown control left a pane alive' true
fi

for suffix in DEAD BLANK; do
  out=$(FLEET_PROOF_TIMEOUT=2 "$FLEET" launch --cli codex --dir "$T/work" "CX424PROMPT$suffix" prompt 'Echo ready.' 2>&1) || true
  verdict "prompt rejects Codex startup $suffix" grep -q '^FAIL .*Codex UI' <<< "$out"
  out=$(FLEET_PROOF_TIMEOUT=2 "$FLEET" launch --cli codex --dir "$T/work" "CX424RESUME$suffix" resume 00000000-0000-4000-8000-000000000424 2>&1) || true
  verdict "resume rejects Codex startup $suffix" grep -q '^FAIL .*Codex UI' <<< "$out"
done

out=$("$FLEET" launch --cli codex --dir "$T/work" CX424BUSY prompt 'Echo ready.' 2>&1) || true
verdict 'busy Codex startup still proves its session' \
  grep -q "^OK CX424BUSY .*session=$(cat "$FLEET_STATE/CX424BUSY.sid") " <<< "$out"
verdict 'busy startup skips the cosmetic rename' test ! -e "$FLEET_STATE/CX424BUSY.keys"

out=$("$FLEET" launch --cli codex --dir "$T/work" CX424READER goal "$T/condition.txt" 2>&1) || true
verdict 'descendant reading another rollout does not obscure the Codex writer' check_active CX424READER "$T/condition.txt"

# issue #1125: a desk resumed on a session that holds a goal gets it cleared
"$FLEET" launch --cli codex --dir "$T/work" CX424DESK goal "$T/condition.txt" >/dev/null 2>&1 || true
dsid=$(cat "$FLEET_STATE/CX424DESK.sid")
tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$(jq -r .CX424DESK.pane "$FLEET_STATE/roster.json")"
out=$("$FLEET" launch --cli codex --role route --dir "$T/work" CX424DESK resume "$dsid" 2>&1) || true
verdict 'the clear was typed while the resumed turn ran' grep -qx '/goal clear' "$FLEET_STATE/CX424DESK.submitted"
verdict 'a resumed desk says its codex goal was cleared' grep -q 'cleared the goal its codex session held' <<< "$out"
verdict 'and its codex session holds no goal' python3 - "$dsid" <<'PY_DB'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    assert db.execute("select 1 from thread_goals where thread_id=?", (sys.argv[1],)).fetchone() is None
PY_DB

if [ -s "$FLEET_STATE/CX424.sid" ] && ! no_live_pane CX424; then
  original=$(cat "$FLEET_STATE/CX424.sid")
  pane=$(jq -r .CX424.pane "$FLEET_STATE/roster.json")
  tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$pane"
  mkdir -p "$FLEET_STATE/handoff"
  printf 'Test handoff\n' > "$FLEET_STATE/handoff/CX424.md"
  cp "$T/condition.txt" "$FLEET_STATE/handoff/CX424.goal.txt"
  saved_home=$(cd "$CODEX_HOME" && pwd -P)
  verdict 'launch persists the effective absolute Codex home' \
    test "$(jq -r .env.CODEX_HOME "$FLEET_STATE/launch/CX424.launch.json")" = "$saved_home"
  mkdir -p "$T/other-codex"
  printf '[cli]\ndesks = "claude"\n[model]\ncodex = "new-model"\n[effort]\ncodex = "high"\n' > "$FLEET_ROLES_FILE"
  out=$("$FLEET" launch --dry-run --cli codex --dir "$T/work" CX424 resume 00000000-0000-4000-8000-000000000424 2>&1) || true
  verdict 'a different session under the same name uses current settings' \
    grep -Eq -- '-m new-model .*model_reasoning_effort=high' <<< "$out"
  out=$("$FLEET" reopen CX424 --fresh --with-goal 2>&1) || true
  verdict 'fresh reopen sets an active goal in its new pane' grep -q '^OK CX424 .*goal=active$' <<< "$out"
  current=$(cat "$FLEET_STATE/CX424.sid")
  verdict 'fresh reopen has a new session' test "$current" != "$original"
  verdict 'fresh reopen proves the new session own goal' check_active CX424 "$T/condition.txt"
  verdict 'goal reopen keeps its saved Codex model and effort after defaults change' has_codex_settings gpt-6.2-sol medium

  out=$("$FLEET" launch --cli codex --env CODEX_HOME=../codex --dir "$T/work" CX424HOME prompt 'Echo ready.' 2>&1) || true
  verdict 'explicit relative home resolves against the lane directory' \
    test "$(jq -r .env.CODEX_HOME "$FLEET_STATE/launch/CX424HOME.launch.json")" = "$saved_home"
  pane=$(jq -r .CX424HOME.pane "$FLEET_STATE/roster.json")
  tmux -L "$FLEET_TMUX_SOCKET" kill-pane -t "$pane"
  printf 'Test handoff\n' > "$FLEET_STATE/handoff/CX424HOME.md"
  out=$(CODEX_HOME="$T/other-codex" "$FLEET" reopen CX424HOME --fresh 2>&1) || true
  verdict 'reopen restores the recorded home for its own session' \
    test -s "$CODEX_HOME/sessions/rollout-stub-$(cat "$FLEET_STATE/CX424HOME.sid").jsonl"

  mark_complete() {
    python3 - "$current" <<'PY_DB'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    db.execute("update thread_goals set status='complete' where thread_id=?", (sys.argv[1],))
PY_DB
  }
  mark_complete
  "$HERE/../bin/fleet-goal" condition "$goal" --turns 11 > "$T/rearm.txt"
  out=$(CODEX_HOME="$T/other-codex" "$FLEET" goal-rearm CX424 --turns 11 2>&1) || true
  verdict 're-arm uses the recorded Codex home from a different caller' grep -q '^OK goal-rearm CX424:' <<< "$out"
  mark_complete
  out=$("$FLEET" goal-rearm CX424 --turns 11 2>&1) || true
  verdict 'manual re-arm proves it set the goal on the same session' grep -q "^OK goal-rearm CX424: .*$current" <<< "$out"
  verdict 'manual re-arm stores the regenerated condition' check_active CX424 "$T/rearm.txt"

  blocked_goal_id=$(python3 - "$current" <<'PY_DB'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    db.execute("update thread_goals set status='blocked' where thread_id=?", (sys.argv[1],))
    print(db.execute("select goal_id from thread_goals where thread_id=?", (sys.argv[1],)).fetchone()[0])
PY_DB
  )
  FLEET_NAME=CX424 "$HERE/../bin/fleet-goal" wait "$goal" --on ROUTE --reason "PUBLISH GO" > "$T/wait.txt"
  verdict 'Codex lane registered its wait' grep -q '^GOAL WAIT' "$T/wait.txt"
  FLEET_NAME=ROUTE "$FLEET" send CX424 'PUBLISH GO' > "$T/wake.txt"
  for ((i=0; i<50; i++)); do
    [ -e "$FLEET_STATE/goal-wait/CX424.json" ] || break
    sleep 0.1
  done
  verdict 'answer re-arms and clears the wait marker' test ! -e "$FLEET_STATE/goal-wait/CX424.json"
  verdict 'answer resumes the blocked goal in the same session with its turn bound' check_active CX424 "$T/rearm.txt"
  verdict 'answer uses the native resume command' grep -q '/goal resume' "$FLEET_STATE/CX424.keys"
  verdict 'answer preserves the blocked goal ID' python3 - "$current" "$blocked_goal_id" <<'PY_DB'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    assert db.execute("select goal_id from thread_goals where thread_id=?", (sys.argv[1],)).fetchone() == (sys.argv[2],)
PY_DB

  mark_complete
  : > "$FLEET_STATE/CX424.drop"
  out=$("$FLEET" goal-rearm CX424 --turns 12 2>&1) || true
  verdict 'failed re-arm reports clearing its partial draft' grep -q '^FAIL .*cleared its partial Codex draft' <<< "$out"
  pane=$(jq -r .CX424.pane "$FLEET_STATE/roster.json")
  verdict 'failed re-arm restores the empty composer' grep -q '^› Ask Codex to do anything$' \
    <<< "$(tmux -L "$FLEET_TMUX_SOCKET" capture-pane -p -t "$pane")"
  rm -f "$FLEET_STATE/CX424.drop"
  # If red left a partial draft, clear it inside this test's pane so the switch case can still run.
  if ! tmux -L "$FLEET_TMUX_SOCKET" capture-pane -p -t "$pane" | grep -q '^› Ask Codex to do anything$'; then
    tmux -L "$FLEET_TMUX_SOCKET" send-keys -t "$pane" C-u
  fi
  : > "$FLEET_STATE/CX424.switch"
  out=$("$FLEET" goal-rearm CX424 --turns 12 2>&1) || true
  verdict 'same-pane switch really happened during re-arm' test -s "$FLEET_STATE/CX424.switched"
  verdict 're-arm reports the session switch' grep -q '^FAIL .*switched away from the roster session' <<< "$out"
  if [ -s "$FLEET_STATE/CX424.switched" ]; then
    verdict 'same-pane switch refuses to set the other session goal' \
      python3 - "$CODEX_HOME/goals_1.sqlite" "$(cat "$FLEET_STATE/CX424.switched")" <<'PY_DB'
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    assert db.execute("select 1 from thread_goals where thread_id=?", (sys.argv[2],)).fetchone() is None
PY_DB
  fi
else
  verdict 'reopen and re-arm checks require a live baseline lane' false
fi
[ "$fails" -eq 0 ]
