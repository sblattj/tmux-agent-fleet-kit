"""Read-only view of every standing desk this box has set up, healthy or not (issue #995). The twin of lane-view.

States: live, parked, stopped, stuck, off, unknown. A desk that should be up and is not comes first, marked !, with the
reason. A live desk shows what it does now (working, idle, waiting, starting) in place of `live` when that can be read.

How it differs from `fleet desks status`: both use the same rules for up, down, off and parked (desk-view asks desks
status). desks status prints one plain line for every desk, set up here or not, and the WATCH, LEARN and LISTEN
automation. desk-view leaves out a desk this box does not use, looks inside a live one (stuck at a dialog, a failed
agent), and adds its task, next action and unread messages. Lanes are in `fleet lane-view`.
"""
import os
from pathlib import Path
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import fleet_desks_retired as retired
import fleet_lane_view as lanes
import fleet_mesh as mesh
import fleet_ui_lanes as ui_lanes

ROOT = Path(__file__).resolve().parents[1]
STATES = ("live", "parked", "stopped", "stuck", "off", "unknown")
RANK = {False: 0, None: 1, True: 2}  # healthy -> place in the list
STATE_RANK = {"live": 0, "parked": 1, "off": 2}
UP = "fleet desks up starts it"


def status_keys():
    """[(desk, key, set up here, text)] from `fleet desks status --keys` of this checkout: the one rule set for up, down,
    off and parked. SystemExit when it can't be read: an empty list would read as a box with no desks."""
    try:
        got = subprocess.run(["bash", str(ROOT / "bin/fleet-desks"), "status", "--keys"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"FAIL cannot read fleet desks status: {error}")
    rows = [line.split("\t", 3) for line in got.stdout.splitlines()]
    if got.returncode or not rows or any(len(row) != 4 for row in rows):
        raise SystemExit("FAIL cannot read fleet desks status: " + (lanes.clean(got.stderr) or f"rc {got.returncode}"))
    return [(name, key, setup == "yes", text) for name, key, setup, text in rows]


def unread(name, root):
    """(unread messages, seconds the oldest has waited in the inbox or None). Reads only, never confirms a delivery."""
    ctx = SimpleNamespace(path=lambda *parts: os.path.join(str(root), *parts), mesh=mesh)
    rows = ui_lanes.unread_rows(ctx, name)
    times = [when for when in (mesh._parse_ts(row.get("at")) for row in rows) if when]
    return len(rows), max(0, int(time.time() - min(times))) if times else None


def dialog(row):
    """The dialog a live desk's pane sits at, so it reads no message until someone answers it, else None."""
    got = lanes.pane_screen(row["pane"]) if row.get("pane") and row.get("transport") != "acp" else None
    why = mesh._install_dialog(got[3].split("\n")) if got else None
    return "its pane sits at " + why.split(" (")[0].split(";")[0] if why else None


def observe(name, key, text, row, snapshot, root):
    """(state, activity, healthy, reason, live) of one desk. healthy None: it can't be told from here."""
    if key == "off":
        return "off", None, True, text, False
    if key == "parked":
        return "parked", None, True, text, False
    if key == "unsure":
        return "unknown", None, None, text, None
    if key == "paneless":
        return "live", "unknown", True, None, True
    if key == "stuck":  # issue #1050
        return "stuck", None, False, text, True
    acp = row.get("transport") == "acp" and row.get("status") not in ("parked", "done", "archived")
    if key != "live" and not acp:
        if row.get("status") == "parked":
            why = "parked, but not by idle_park or fleet desks off"
        elif key == "down":
            why = lanes.liveness(name, row, snapshot, root)[2] or "pane exited or missing"
        else:
            why = "not launched"
        return "stopped", None, False, f"{why}; {UP}", False
    live, activity, reason = lanes.liveness(name, row, snapshot, root)
    if live is None:
        return "unknown", None, None, reason, None
    if live is False:
        return "stopped", None, False, f"{reason or 'not running'}; {UP}", False
    if isinstance(row.get("stalled"), dict):  # issue #975
        activity, reason = "stuck", lanes.clean(row["stalled"].get("why")) or "compacting with no progress"
    elif activity != "stuck" and (why := dialog(row)):
        activity, reason = "stuck", why
    if activity == "stuck":
        return "stuck", None, False, reason, True
    return "live", activity, True, reason, True


def desk_record(name, key, text, row, snapshot, root, labels=None):
    task, action, wait, done, calls = lanes.DESK_TASKS[name], "", "", None, None
    readable = lanes.valid_row(row, ("pane", "status", "transport"))
    try:
        if not readable:
            raise ValueError("invalid desk row")
        state, activity, healthy, reason, live = observe(name, key, text, row, snapshot, root)
    except lanes.RECORD_ERRORS:
        state, activity, healthy, reason, live = "unknown", None, None, "record unreadable", None
    try:
        if not lanes.valid_row(row, ("mode", "goalFile", "goal", "cli", "model")):
            raise ValueError("invalid desk details")
        task, action, wait, done, calls = lanes.goal_details(name, row, root, labels)
    except lanes.RECORD_ERRORS:
        reason = reason or "goal details unreadable"
    if wait and state == "live":
        activity, reason = "waiting", wait
    count, age = unread(name, root)
    row = row if isinstance(row, dict) else {}
    return {
        "name": name, "state": state, "activity": activity, "healthy": healthy, "reason": reason, "task": task,
        "nextAction": action or None, "live": live, "unread": count, "unreadAge": age,
        "cli": lanes.clean(row.get("cli")) or None, "model": lanes.clean(row.get("model")) or None,
        "done": done, "openCalls": calls,
    }


def records(roster, root):
    """{desk: record}, the desks that should be up and are not first. A desk this box does not use is left out, unless it
    runs, is off or is parked. A desk 1.0 retired is never listed, not even while its old session still runs."""
    off = {} if retired.damage() else None  # unreadable: only the desks gone without a record, as desks status does
    shown = [(name, key, text) for name, key, setup, text in status_keys()
             if name in lanes.DESK_TASKS and (setup or key in ("live", "stuck", "paneless", "off", "parked"))
             and not retired.gone(name, roster, off)]
    snapshot = lanes.pane_snapshot()
    labels = lanes.fleet_call_shown.DeskLabels(root)
    with ThreadPoolExecutor(max_workers=9) as pool:
        rows = list(pool.map(lambda d: desk_record(*d, roster.get(d[0], {}), snapshot, root, labels), shown))
    rows.sort(key=lambda r: (RANK[r["healthy"]], STATE_RANK.get(r["state"], 0)))  # stable: else in desks status order
    return {row["name"]: row for row in rows}


def in_words(secs):
    return "%ds" % secs if secs < 120 else "%dm" % (secs // 60) if secs < 7200 else \
        "%dh" % (secs // 3600) if secs < 172800 else "%dd" % (secs // 86400)


def as_lane(row):
    """The record as lane-view's formatters take it."""
    activity = row["activity"] if row["activity"] not in (None, "unknown") else None
    mail = f'{row["unread"]} unread' if row["unread"] else ""
    if mail and row["unreadAge"] is not None:
        mail += f', oldest {in_words(row["unreadAge"])}'
    return dict(row, state=activity or row["state"], attention=row["healthy"] is False,
                reason="; ".join(part for part in (row["reason"], mail) if part) or None)


def compact(row, *args):
    return lanes.compact(as_lane(row), *args)


def full(row):
    return lanes.full(as_lane(row))


def main():
    lanes.run("fleet desk-view", __doc__, records, full, compact, lanes.lane_sides)


if __name__ == "__main__":
    main()
