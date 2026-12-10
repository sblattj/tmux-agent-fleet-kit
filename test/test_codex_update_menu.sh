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
goal._skip_on_start = True  # main() sets it for a start; this unit calls the skip directly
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

verdict 'review: Esc only on the full menu, only at start, no self-lock, lock free during the redraw wait' \
  env PYTHONPATH="$HERE/../lib" python3 - <<'PY_REVIEW'
# Q822 review: the Esc fallback presses only on the full menu, only at start, never re-opens a held pane lock,
# and leaves the pane lock free while it waits for the redraw.
import fcntl, os, time
from unittest.mock import patch

import fleet_codex_goal as goal

menu = ("  Update available · 0.174.0 → 9.0.0\n\n› 1. Update now (runs `npm install -g @openai/codex`)\n"
        "  2. Skip\n  3. Skip until next version\n\n  enter continue · esc skip")
approval = ("• I will edit the docs.\n  1. Update now the README section\n\n  Would you like to run this command?\n\n"
            "› 1. Yes, proceed\n  2. No, and tell Codex what to do differently (esc)")
lone = "• Plan:\n  1. Update now the README section\n  2. Then run the tests"
empty = "\n\n› \x1b[2m" + goal.PLACEHOLDER[2:] + "\x1b[0m"  # the placeholder is dim
failed = False


def report(ok, label, detail):
    global failed
    failed |= not ok
    print(f"{'PASS' if ok else 'FAIL'} {label}: {detail}")


def run(screen, start=True, read=None):
    sent = []
    goal._update_skips.clear()
    goal._skip_on_start = start
    reader = read or (lambda pane: (screen, 2, 5, False))
    with patch.object(goal.mesh, "_read_screen", side_effect=reader), \
         patch.object(goal.mesh, "human_active", return_value=False), \
         patch.object(goal.mesh, "_run", side_effect=lambda argv: sent.append(argv[-1]) or (True, "")):
        try:
            goal._check_blocked("%q", goal._screen("%q")[0], lambda: True)
            got = "no error"
        except RuntimeError as exc:
            got = str(exc)
    return got, sent


with patch.object(goal.mesh, "_read_screen", return_value=(approval, 2, 5, False)):
    state = goal._screen("%q")[0]
report(state == "approval prompt", "an approval screen with a chat line '1. Update now ...' is an approval prompt", state)
got, sent = run(approval)
report(sent == [], "that approval screen gets no key at start", f"{got}, keys={sent}")
# The full menu quoted in the transcript (tool output, a code block) above a live approval is the approval: the
# real menu is modal, its esc-skip footer the last line on screen.
quoted = ("• Ran cat menu.txt\n  │ " + menu.replace("\n", "\n  │ ") + "\n\n  Would you like to run this command?\n\n"
          "› 1. Yes, proceed\n  2. No, and tell Codex what to do differently (esc)")
with patch.object(goal.mesh, "_read_screen", return_value=(quoted, 2, 5, False)):
    state = goal._screen("%q")[0]
report(state == "approval prompt", "the full menu quoted above a live approval is an approval prompt", state)
got, sent = run(quoted)
report(sent == [], "that quoted menu above a live approval gets no key at start", f"{got}, keys={sent}")
quoted_bare = menu + "\n\n  Would you like to run this command?\n\n› 1. Yes, proceed\n  2. No (esc)"
got, sent = run(quoted_bare)
report(sent == [], "an unindented quoted menu above a live approval gets no key either", f"{got}, keys={sent}")
quoted_tail = "• Output:\n" + menu + "\n  echo done"
got, sent = run(quoted_tail)
report(sent == [], "a quoted menu with any non-menu line after its footer gets no key", f"{got}, keys={sent}")
got, sent = run(lone)
report(sent == [] and got == "Codex shows its update menu",
       "a lone 'Update now' line (no header, no esc-skip footer) still blocks but gets no key", f"{got}, keys={sent}")
got, sent = run(menu, start=False)
report(sent == [] and got == "Codex shows its update menu",
       "outside a start (a goal re-arm on a live lane) the full menu is reported, never pressed", f"{got}, keys={sent}")
got, sent = run(menu)
report(sent == ["Escape", "Escape"], "control: at start the full menu gets Esc (both tries, it never leaves)",
       f"{got}, keys={sent}")

# The redraw wait runs with the pane lock released: after Esc, another sender can take the lock at once.
free_after_esc = []
lock_path = goal.mesh._PaneLock("%q").path


def read_and_probe(pane):
    if sent_box and sent_box[-1] == "Escape" and len(free_after_esc) < len(sent_box):
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                free_after_esc.append(True)
            except OSError:
                free_after_esc.append(False)
    return (menu, 2, 5, False)


sent_box = []
goal._update_skips.clear()
goal._skip_on_start = True
with patch.object(goal.mesh, "_read_screen", side_effect=read_and_probe), \
     patch.object(goal.mesh, "human_active", return_value=False), \
     patch.object(goal.mesh, "_run", side_effect=lambda argv: sent_box.append(argv[-1]) or (True, "")):
    try:
        goal._check_blocked("%q", "update menu", lambda: True)
    except RuntimeError:
        pass
report(free_after_esc == [True, True], "the pane lock is free while the skip waits for the redraw",
       f"probes={free_after_esc}, keys={sent_box}")

# _submit: the menu draws after the unlocked ready() saw an empty composer. The locked re-check must not open the
# pane lock a second time (that waits 8 s on our own flock); it fails at once, with no key typed.
reads = iter([empty] + [menu] * 50)
sent = []
goal._update_skips.clear()
goal._skip_on_start = True
t0 = time.monotonic()
with patch.object(goal.mesh, "_read_screen", side_effect=lambda pane: (next(reads), 2, 2, False)), \
     patch.object(goal.mesh, "human_active", return_value=False), \
     patch.object(goal.mesh, "_run", side_effect=lambda argv: sent.append(argv[-1]) or (True, "")), \
     patch.object(goal.mesh, "_deliver_text", side_effect=lambda *a, **k: sent.append("TEXT") or (True, "")):
    try:
        goal._submit("%q", "/rename X", 1, lambda: True)
        got = "no error"
    except RuntimeError as exc:
        got = str(exc)
took = time.monotonic() - t0
report(took < 3 and got == "Codex shows its update menu" and sent == [],
       "a menu drawn under _submit's pane lock fails at once with no key (no self-lock stall)",
       f"{got}, {took:.1f}s, keys={sent}")
raise SystemExit(failed)
PY_REVIEW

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
