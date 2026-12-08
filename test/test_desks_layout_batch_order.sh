#!/usr/bin/env bash
# Verify the generated commands without depending on tmux 3.8 crashing.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd -P)
ROOT=${DESKS_LAYOUT_TEST_ROOT:-$(cd "$HERE/.." && pwd -P)}
python3 - "$ROOT/lib" <<'PY'
import contextlib
import io
import random
import sys

sys.path.insert(0, sys.argv[1])
import fleet_desk_layout as layout

rng = random.Random(466)
destructive = {"join-pane", "move-pane", "move-window", "swap-window", "kill-window", "unlink-window"}
desks = {"ROUTE": "%1", "DECIDE": "%2", "AUTH": "%3", "INBOX": "%4", "OUTBOX": "%5"}
failures = {}
counts = {"reconcile": 0, "rollback": 0, "placement": 0}

def unexpected_server_call(*args, **kwargs):
    failures["unsafe batch reached tmux"] = args
    return ""

layout.tm = unexpected_server_call
try:
    layout.batch([["join-pane"], ["select-window"]], "$0", "$0/@1/%1/0|", {"@1"})
except ValueError as error:
    assert "select-window must precede" in str(error), error

for trial in range(300):
    locations = {"%1": "@1", "%2": "@1"}
    locations.update((pane, rng.choice(("@1", "@2", "@3", "@4"))) for pane in ("%3", "%4", "%5"))
    by_window = {wid: [pane for pane, window in locations.items() if window == wid]
                 for wid in sorted(set(locations.values()))}
    live = dict(desks)
    for name, pane in (("LEARN", "%6"), ("LISTEN", "%7"), ("BROWSER-JOBS", "%8")):
        if rng.choice((False, True)):
            live[name] = pane
            locations[pane] = "@" + pane[1:]
            by_window[locations[pane]] = [pane]
    slots = {i + 3: window for i, window in enumerate(by_window)}
    slots[0] = "@20"
    by_window["@20"] = ["%20"]
    linked = rng.choice((False, True))
    windows = {"$0": slots, "$1": dict(slots) if not linked else {7: "@1"}}
    window = rng.choice(tuple(by_window))
    if linked:
        windows["$1"][8] = window
    focus = {"$0": ("@20", "%20"), "$1": (window, rng.choice(by_window[window]))}
    requested = {name for name in layout.OPTIONAL if rng.choice((False, True))}
    attached = {"$1"} if rng.choice((False, True)) else set()

    def fmt(target, expression):
        if expression.startswith("#{window_id} "):
            return "@1 170 40 0 0 old-layout"
        if expression == "#{pane_id}":
            return by_window[target][0]
        return {"#{window_id}": locations.get(target), "#{window_name}": "desk", "#{pane_dead}": "0",
                "#{window_zoomed_flag}": "0"}[expression]

    def inspect(commands, *_):
        counts[operation] += 1
        seen_move = False
        remaining = {window: len(panes) for window, panes in by_window.items()}
        for cmd in commands:
            verb = cmd[0]
            if seen_move and verb == "select-window":
                failures.setdefault("late select-window", (operation, trial, commands))
            if verb == "break-pane":
                source = locations[cmd[cmd.index("-s") + 1]]
                if remaining[source] == 1:
                    failures.setdefault("last-pane break", (operation, trial, commands))
                remaining[source] -= 1
            seen_move = seen_move or verb in destructive
        return True

    layout.live_desks = lambda: live
    layout.panes_in = by_window.__getitem__
    layout.fmt = fmt
    layout.shown_desks = lambda *_: []
    layout.layout_summary = lambda *_: None
    def option(_, key):
        name = key.removeprefix(layout.REQUEST).upper()
        if name == "BROWSER-JOBS" and name in requested:
            return live.get(name, "")
        return str(int(name in requested))
    layout.option = option
    layout.tm = lambda *_: ""
    layout.focus_snapshot = lambda _: ("", focus, attached)
    layout.session_windows = lambda: ({sid: dict(value) for sid, value in windows.items()},
                                      {"$0": "fleet", "$1": "" if linked else "fleet"})
    layout.batch = inspect

    operation = "reconcile"
    with contextlib.redirect_stdout(io.StringIO()):
        layout.reconcile("$0", "refresh", None)
    operation = "rollback"
    restore = layout.plan_restore("$0")
    inspect(restore[1])
    operation = "placement"
    layout.place("$0", "@1", rng.choice((0, 1)))

assert all(count >= 250 for count in counts.values()), counts
for failure, details in failures.items():
    print("FAIL", failure, details)
assert not failures
print("PASS randomized batch ordering and pane counts", counts)
PY
