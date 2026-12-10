#!/usr/bin/env bash
# Q822: a Codex lane or desk never sits on Codex's update menu ("Update available ... › 1. Update now / 2. Skip /
# 3. Skip until next version / enter continue · esc skip"). Codex 0.169 held INBOX's resume on it for 6.5 minutes.
# Part 1 (switch-off): with $FLEET_STATE/stub-codex.update-unless-off the stub draws the menu unless its argv has
# -c check_for_update_on_startup=false, so every start path below (goal launch, prompt launch, reopen/resume, the desk
# launch and desk resume that fleet desks up runs, bin/fleet-desks:494 and :464) proves it passes the switch.
# Part 2 (Skip fallback): a Codex that draws the menu anyway gets Esc (its Skip), never Enter (Enter runs the
# preselected "Update now"), and starts; one that ignores Esc fails the start after two tries, as before.
# Private tmux server and temp state; never touches the live fleet. Exit 1 on any FAIL.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
. "$HERE/scrub_secret_env.sh"
for v in $(env | sed -n 's/^\(FLEET_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
T=$(mktemp -d "${TMPDIR:-/tmp}/codex-update.XXXXXX")
T=$(cd "$T" && pwd -P)
. "$HERE/reap_run_procs.sh"
export FLEET_TMUX_SOCKET=codex-update-$$ FLEET_TMUX_SESSION=codex-update
cleanup() {
  local rc=$?
  kill_own_tmux "$FLEET_TMUX_SOCKET" || rc=1
  reap_run_procs "$T"
  rm -rf "${T:?}"
  exit "$rc"
}
trap cleanup EXIT
export FLEET_STATE=$T/state FLEET_CONFIG_DIR=$T/config CODEX_HOME=$T/codex
export FLEET_NO_DESKS=1 FLEET_PROOF_TIMEOUT=6 FLEET_WAKE_QUIET=0 FLEET_STOP_WAIT=0
export FLEET_GOAL_REARM_NOW_WAIT=4 FLEET_GOAL_REARM_CONFIRM=4 FLEET_GOAL_REARM_LAND=2 FLEET_GOAL_REARM_WAIT=4 FLEET_GOAL_REARM_POLL=0.1
export FLEET_CODEX_UPDATE_SKIP_WAIT=1.5
export FLEET_ROLES_FILE=$T/roles.toml
export FLEET_CODEX_BIN=$HERE/stubs/codex-goal
FLEET=$HERE/../bin/fleet
mkdir -p "$CODEX_HOME" "$FLEET_STATE" "$FLEET_CONFIG_DIR" "$T/work"
printf '[cli]\ndesks = "codex"\n' > "$FLEET_ROLES_FILE"
goal="$T/codex.goal.json"
"$HERE/../bin/fleet-goal" new "$goal" --goal 'Codex update menu regression' --report-to ROUTE >/dev/null
"$HERE/../bin/fleet-goal" condition "$goal" > "$T/condition.txt"

fails=0
verdict() {
  local label=$1
  shift
  if "$@"; then printf 'PASS %s\n' "$label"
  else printf 'FAIL %s\n' "$label"; fails=$((fails + 1)); fi
}
has_switch() { jq -e 'index("check_for_update_on_startup=false") as $i | $i != null and .[$i - 1] == "-c"' \
  "$FLEET_STATE/$1.argv.json" >/dev/null; }
never_menu() { test ! -e "$FLEET_STATE/$1.menu" && test ! -e "$FLEET_STATE/$1.updated"; }
no_update_run() { test ! -e "$FLEET_STATE/$1.updated"; }
keys_only_esc() { [ "$(od -An -c "$FLEET_STATE/$1.keys" | tr -d ' \n')" = "$2" ]; }
goal_active() {
  local sid
  sid=$(jq -er --arg n "$1" '.[$n].session_id' "$FLEET_STATE/roster.json") || return 1
  python3 - "$sid" <<'PY'
import os, pathlib, sqlite3, sys
with sqlite3.connect(pathlib.Path(os.environ["CODEX_HOME"]) / "goals_1.sqlite") as db:
    row = db.execute("select status from thread_goals where thread_id=?", (sys.argv[1],)).fetchone()
raise SystemExit(row != ("active",))
PY
}

verdict 'the skip never types while a human is active, the pane lock is held, or the pane is not ours' \
  env PYTHONPATH="$HERE/../lib" python3 - <<'PY_GUARD'
from unittest.mock import patch

import fleet_codex_goal as goal

menu = ("  Update available · 0.174.0 → 9.0.0\n\n› 1. Update now (runs `npm install -g @openai/codex`)\n"
        "  2. Skip\n  3. Skip until next version\n\n  enter continue · esc skip")
failed = False
for label, human, locked, owned in [("human typing", True, True, True), ("pane lock busy", False, False, True),
                                    ("pane not ours", False, True, False), ("control: all clear", False, True, True)]:
    sent = []
    goal._update_skips.clear()
    class FakeLock:
        def __init__(self, pane):
            pass

        def __enter__(self, got=locked):
            return got

        def __exit__(self, *exc):
            return False

    lock = patch.object(goal.mesh, "_PaneLock", FakeLock)
    with patch.object(goal.mesh, "_read_screen", return_value=(menu, 2, 3, False)), \
         patch.object(goal.mesh, "human_active", return_value=human), \
         patch.object(goal.mesh, "_run", side_effect=lambda argv: sent.append(argv) or (True, "")), lock:
        try:
            goal._check_blocked("%t", "update menu", lambda: owned)
            got = "no error"
        except RuntimeError as exc:
            got = str(exc)
    want = 2 if label.startswith("control") else 0  # control: the menu never leaves, so both tries send Esc
    ok = got == "Codex shows its update menu" and [a[-1] for a in sent] == ["Escape"] * want
    failed |= not ok
    print(f"{'PASS' if ok else 'FAIL'} {label}: {got}, keys sent={sent}")
raise SystemExit(failed)
PY_GUARD

# ---- Part 1: every start path passes the switch, so the argv-sensitive stub never draws the menu
touch "$FLEET_STATE/stub-codex.update-unless-off"

out=$("$FLEET" launch --cli codex --dir "$T/work" CXU goal "$T/condition.txt" 2>&1) || true
verdict 'goal launch starts and activates its goal' grep -q '^OK CXU .*goal=active$' <<< "$out"
verdict 'goal launch passes -c check_for_update_on_startup=false' has_switch CXU
verdict 'goal launch never shows the update menu' never_menu CXU

out=$("$FLEET" launch --cli codex --dir "$T/work" CXUP prompt 'Echo ready.' 2>&1) || true
verdict 'prompt launch starts' grep -q '^OK CXUP ' <<< "$out"
verdict 'prompt launch passes the switch' has_switch CXUP
verdict 'prompt launch never shows the update menu' never_menu CXUP
psid=$(jq -r .CXUP.session_id "$FLEET_STATE/roster.json")
"$FLEET" stop CXUP >/dev/null 2>&1 || true
rm -f "$FLEET_STATE/CXUP.argv.json"
out=$("$FLEET" reopen CXUP 2>&1) || true
verdict 'reopen resumes the same session' grep -q "^OK CXUP .*session=$psid " <<< "$out"
resumed_with_switch() { jq -e --arg s "$2" \
  '(index("check_for_update_on_startup=false") != null) and .[-2:] == ["resume",$s]' "$FLEET_STATE/$1.argv.json" >/dev/null; }
verdict 'reopen passes the switch on its resume' resumed_with_switch CXUP "$psid"
verdict 'reopen never shows the update menu' never_menu CXUP

# fleet desks up runs exactly this launch for a desk (bin/fleet-desks:494), and this resume on restart (:464)
out=$("$FLEET" launch --cli codex --dir "$T/work" --no-desks --role inbox CXUINBOX desk 'You are the inbox desk.' 2>&1) || true
verdict 'desk launch starts' grep -q '^OK CXUINBOX ' <<< "$out"
verdict 'desk launch passes the switch' has_switch CXUINBOX
verdict 'desk launch never shows the update menu' never_menu CXUINBOX
dsid=$(jq -r .CXUINBOX.session_id "$FLEET_STATE/roster.json")
"$FLEET" stop CXUINBOX >/dev/null 2>&1 || true
rm -f "$FLEET_STATE/CXUINBOX.argv.json"
out=$("$FLEET" launch --cli codex --dir "$T/work" --no-desks --role inbox CXUINBOX resume "$dsid" 2>&1) || true
verdict 'desk resume starts on its own session' grep -q "^OK CXUINBOX .*session=$dsid " <<< "$out"
verdict 'desk resume passes the switch' has_switch CXUINBOX
verdict 'desk resume never shows the update menu' never_menu CXUINBOX

# Control: a codex that loses the switch from its argv draws the menu (the stub's flag is live), and the
# Skip fallback gets the desk past it with one Esc
cat > "$T/codex-drop-switch" <<SH
#!/usr/bin/env bash
args=()
for a in "\$@"; do [ "\$a" = check_for_update_on_startup=false ] || args+=("\$a"); done
exec "$HERE/stubs/codex-goal" "\${args[@]}"
SH
chmod +x "$T/codex-drop-switch"
out=$(FLEET_CODEX_BIN=$T/codex-drop-switch "$FLEET" launch --cli codex --dir "$T/work" --no-desks --role inbox CXUDROP desk 'You are the inbox desk.' 2>&1) || true
verdict 'control: without the switch the stub draws the update menu' test -e "$FLEET_STATE/CXUDROP.menu"
verdict 'control: the menu was skipped with Esc' test -e "$FLEET_STATE/CXUDROP.skipped"
verdict 'control: the desk still starts after Esc (Skip)' grep -q '^OK CXUDROP ' <<< "$out"
verdict 'control: no update was run' no_update_run CXUDROP
rm -f "$FLEET_STATE/stub-codex.update-unless-off"

# ---- Part 2: the Skip fallback
out=$("$FLEET" launch --cli codex --dir "$T/work" CXUSKIPUPDATE goal "$T/condition.txt" 2>&1) || true
verdict 'goal launch gets past an update menu and activates its goal' grep -q '^OK CXUSKIPUPDATE .*goal=active$' <<< "$out"
verdict 'goal launch skipped the menu with Esc' test "$(cat "$FLEET_STATE/CXUSKIPUPDATE.skipped" 2>/dev/null)" = esc
verdict 'goal launch never pressed Enter on the menu (no update run)' no_update_run CXUSKIPUPDATE
verdict 'goal is active in the pane session after the skip' goal_active CXUSKIPUPDATE
verdict 'the skip is logged' grep -q 'update menu: sent Esc (Skip) 1/2, skipped' "$FLEET_STATE/log/fleet.log"

out=$("$FLEET" launch --cli codex --dir "$T/work" CXUPRUPDATE prompt 'Echo ready.' 2>&1) || true
verdict 'prompt launch gets past an update menu' grep -q '^OK CXUPRUPDATE ' <<< "$out"
verdict 'prompt launch skipped with Esc, no update run' \
  sh -c 'test -e "$1/CXUPRUPDATE.skipped" && test ! -e "$1/CXUPRUPDATE.updated"' _ "$FLEET_STATE"

rc=0
out=$("$FLEET" launch --cli codex --dir "$T/work" CXUUPDATESTUCK goal "$T/condition.txt" 2>&1) || rc=$?
verdict 'a menu that ignores Esc still fails the start' grep -q '^FAIL .*Codex shows its update menu' <<< "$out"
verdict 'the failed start exits non-zero' test "$rc" -ne 0
verdict 'a stuck menu got exactly two Escapes and no Enter' keys_only_esc CXUUPDATESTUCK '033033'
verdict 'a stuck menu ran no update' no_update_run CXUUPDATESTUCK

exit "$((fails > 0))"
