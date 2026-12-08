"""Read-only lane overview for ROUTE and desk attention records for DECIDE."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import unicodedata

import fleet_mesh as mesh
import fleet_pane_owner as panes
from fleet_items import condition_goal
from fleet_listen import is_secret
from fleet_ui_lanes import busy


DESK_TASKS = {
    "AUTH": "Handle sign-ins",
    "BROWSE": "Handle browser requests",
    "DECIDE": "Present decisions",
    "INBOX": "Watch incoming messages",
    "LEARN": "Record lessons",
    "LISTEN": "Follow live calls",
    "OUTBOX": "Prepare outgoing drafts",
    "ROUTE": "Route work",
    "WATCH": "Watch pull requests",
}
ATTENTION_DESKS = {"ROUTE", "OUTBOX"}
OPEN = {"open", "waiting", "pending"}
LANE_NAME = re.compile(r"[A-Za-z0-9_.-]+\Z")


RECORD_ERRORS = (OSError, ValueError, TypeError, RecursionError)
REDACTED = "[redacted]"
SECRET_ASSIGNMENT = re.compile(
    r"\b(?:password|passwd|passphrase|api[ _-]?key|secret|access[ _-]?token|auth[ _-]?token|token)\s*[:=]\s*\S",
    re.I,
)


def read_text(path, limit):
    # O_NONBLOCK closes the race between checking the file type and opening a FIFO.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("not a regular file")
        return stream.read(limit)


def read_object(path):
    obj = json.loads(read_text(path, 16 * 1024 * 1024))
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def optional_object(path):
    try:
        return read_object(path)
    except RECORD_ERRORS:
        return {}


def clean(value):
    if not isinstance(value, str):
        return ""
    value = " ".join("".join(
        " " if unicodedata.category(c).startswith("C") else c for c in value
    ).split())
    return REDACTED if is_secret(value) or SECRET_ASSIGNMENT.search(value) else value


def launch_text(root, name):
    try:
        return read_text(root / "launch" / (name + ".txt"), 8192)
    except RECORD_ERRORS:
        return ""


def wait_reason(marker, path, calls, root):
    if not path or not isinstance(marker.get("goal"), str):
        return ""
    try:
        if not os.path.samefile(path, marker["goal"]):
            return ""
        if os.path.getmtime(path) > float(marker["goalMtime"]) + 1:
            return ""
    except RECORD_ERRORS + (KeyError,):
        return ""
    loop = marker.get("prLoop")
    if isinstance(loop, str) and loop:
        loops = optional_object(root / "pr-loops.json").get("loops")
        entry = loops.get(loop) if isinstance(loops, dict) else None
        state = entry.get("state") if isinstance(entry, dict) else None
        if state not in ("waiting-on-us", "waiting-on-them"):
            return ""
        return "PR " + state.replace("-", " ")
    ids = marker.get("calls")
    return ", ".join(
        f"{clean(call.get('id'))} {clean(call.get('question'))}".strip()
        for call in calls if isinstance(ids, list) and str(call.get("id")) in ids
    )


def goal_details(name, row, root):
    marker = optional_object(root / "goal-wait" / (name + ".json"))
    if marker.get("lane") != name:
        marker = {}
    path = row.get("goalFile") or marker.get("goal")
    mode = row.get("mode")
    brief = ""
    if not path and mode == "goal":
        path = condition_goal(launch_text(root, name))
    elif not path and mode == "prompt" and name not in DESK_TASKS:
        brief = next((line for line in launch_text(root, name).splitlines() if line.strip()), "")
    goal = read_object(path) if path else {}
    task = goal.get("goal")
    if path and not isinstance(task, (str, dict)):
        raise ValueError("goal must be a string or object")
    if isinstance(task, dict):
        task = clean(task.get("title")) or clean(task.get("objective"))
    task = (clean(task) or clean(row.get("goal")) or DESK_TASKS.get(name)
            or clean(brief) or "Task unavailable")
    done = goal.get("done")
    calls = goal.get("openCalls", goal.get("openForHuman"))
    calls = [
        call for call in calls
        if isinstance(call, dict) and str(call.get("status", "")).lower() in OPEN
    ] if isinstance(calls, list) else []
    return (task, clean(goal.get("nextAction")), wait_reason(marker, path, calls, root),
            len(done) if isinstance(done, list) else None, len(calls) if goal else None)


def probe_acp(name, root):
    from fleet_acp_handoff import handoff_live
    from fleet_acp_host import paths, request

    handoff = optional_object(root / "acp" / (name + ".handoff.json"))
    if isinstance(handoff.get("pid"), int) and handoff["pid"] > 0 and handoff_live(name):
        return True, "starting" if handoff["state"] == "starting" else "unknown", None
    try:
        if not stat.S_ISSOCK(os.stat(paths(name)["sock"]).st_mode):
            return None, "unknown", "ACP status unverified"
        reply = request(name, {"verb": "status"}, timeout=0.5)
    except (FileNotFoundError, ConnectionRefusedError):
        return False, "stuck", "ACP host unavailable"
    except RECORD_ERRORS:
        return None, "unknown", "ACP status unverified"
    if not isinstance(reply, dict) or not reply.get("ok"):
        return None, "unknown", "ACP status unverified"
    state = reply.get("state")
    if state in ("failed", "stopped"):
        return True, "stuck", f"ACP agent {state}"
    if state == "starting":
        return True, "starting", None
    turn = reply.get("turn")
    return True, "working" if turn == "busy" else "idle" if turn == "idle" else "unknown", None


def pane_activity(pane):
    args = mesh._tmux_argv(
        "display-message", "-p", "-t", pane, "#{cursor_x} #{cursor_y} #{pane_in_mode}",
        ";", "capture-pane", "-p", "-e", "-t", pane,
    )
    try:
        out = subprocess.run(args, capture_output=True, text=True,
                             errors="replace", check=True, timeout=1).stdout
        info, _, screen = out.partition("\n")
        cx, cy, mode = map(int, info.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"
    if mode:
        return "unknown"
    if mesh.input_state(screen, cx, cy)[0] == "empty":
        return "idle"
    recent = [line for line in screen.splitlines() if line.strip()][-8:]
    return "working" if busy("\n".join(recent)) else "unknown"


def liveness(name, row, snapshot, root):
    if row.get("transport") == "acp":
        if row.get("status") == "parked":
            return False, "unknown", None
        return probe_acp(name, root)
    pane = row.get("pane")
    ownership = panes.state(name, pane, snapshot, no_dead=True)
    if ownership == panes.OWN:
        return True, pane_activity(pane), None
    if ownership == panes.UNKNOWN:
        return None, "unknown", "pane liveness unverified"
    reason = "pane belongs to another lane" if ownership == panes.OTHER else "pane exited or missing"
    return False, "stuck", reason


def valid_row(row):
    fields = ("pane", "status", "transport", "mode", "goalFile", "goal", "cli", "model")
    return isinstance(row, dict) and all(row.get(key) is None or isinstance(row[key], str) for key in fields)


def lane_record(name, row, snapshot, root):
    live, state, reason = None, "unknown", "record unreadable"
    task, action, wait, done, calls = "Task unavailable", "", "", None, None
    if valid_row(row):
        live, state, reason = liveness(name, row, snapshot, root)
        if row.get("status") == "parked" and live is not True:
            return None
        if live is False and name not in ATTENTION_DESKS:
            return None
        try:
            task, action, wait, done, calls = goal_details(name, row, root)
        except RECORD_ERRORS:
            if state != "stuck":
                state, reason = "unknown", "record unreadable"
        if wait and live is True and state != "stuck":
            state, reason = "waiting", wait
    return {
        "name": clean(name), "state": state, "task": task, "nextAction": action or None,
        "reason": reason, "live": live,
        "attention": name in ATTENTION_DESKS and state == "stuck",
        "cli": clean(row.get("cli")) or None if isinstance(row, dict) else None,
        "model": clean(row.get("model")) or None if isinstance(row, dict) else None,
        "done": done, "openCalls": calls,
    }


def records(roster, root):
    candidates = {}
    for name, row in sorted(roster.items()):
        if not LANE_NAME.fullmatch(name):
            continue
        if isinstance(row, dict):
            status = row.get("status")
            if status in ("done", "archived") or (status == "parked" and not row.get("pane")):
                continue
        candidates[name] = row
    if not candidates:
        return {}
    snapshot = panes.snapshot() if any(
        valid_row(row) and row.get("transport") != "acp" for row in candidates.values()
    ) else {}
    # Exclude parked owners before scheduling probes, without losing a pane
    # whose roster state lagged behind a reopen.
    candidates = {
        name: row for name, row in candidates.items()
        if not valid_row(row) or row.get("status") != "parked" or (
            row.get("transport") != "acp"
            and panes.state(name, row.get("pane"), snapshot, no_dead=True) == panes.OWN
        )
    }
    with ThreadPoolExecutor(max_workers=16) as pool:
        pending = {name: pool.submit(lane_record, name, row, snapshot, root)
                   for name, row in candidates.items()}
        return {name: row for name, work in pending.items() if (row := work.result()) is not None}


def columns(char):
    if unicodedata.category(char) in {"Mn", "Me"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def clip(text, width):
    if len(text) <= width and sum(map(columns, text)) <= width:
        return text
    used = 0
    for i, char in enumerate(text):
        used += columns(char)
        if used >= width or i >= width - 1:
            return text[:i] + "…"
    return text


def compact(row, width):
    state = ("!" if row["attention"] else "") + row["state"]
    name = clip(row["name"], max(4, width // 3))
    prefix = f"{name} {state}  "
    remaining = width - len(prefix)
    reason = row["reason"]
    task = row["nextAction"] or row["task"]
    if reason:
        # Reserve space for both the task and its dependency on narrow panes.
        reason = clip(reason, max((remaining - 3) // 2, remaining - 11))
        task = clip(task, remaining - sum(map(columns, reason)) - 3)
        return f"{prefix}{task} | {reason}"
    return prefix + clip(task, remaining)


def full(row):
    line = f'{row["name"]} {"!" if row["attention"] else ""}{row["state"]}  {row["task"]}'
    if row["reason"]:
        line += f' | {row["reason"]}'
    if row["nextAction"]:
        line += f' | Next: {row["nextAction"]}'
    details = " ".join(f"{key}={row[key] if row[key] is not None else '?'}"
                       for key in ("cli", "model", "done", "openCalls"))
    return f"{line} [{details}]"


def main():
    parser = argparse.ArgumentParser(prog="fleet lane-view", description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--full", action="store_true", help="show full task and goal details")
    output.add_argument("--json", action="store_true", help="emit records as a JSON array")
    parser.add_argument("--width", type=int, help="override the compact terminal width")
    args = parser.parse_args()
    if args.width is not None and (args.width < 24 or args.full or args.json):
        parser.error("--width requires compact output and at least 24 columns")

    root = Path(panes.state_dir())
    try:
        roster = read_object(root / "roster.json")
    except FileNotFoundError:
        roster = {}
    except RECORD_ERRORS as error:
        parser.exit(1, f"FAIL cannot read roster: {error}\n")

    rows = records(roster, root)
    if args.json:
        print(json.dumps(list(rows.values())))
    elif args.full:
        from fleet_side_roster import side_rows

        try:
            side_path = root / "sides.jsonl"
            sides = side_rows(roster) if side_path.is_file() else {}
        except RECORD_ERRORS:
            sides = {}
        for name, row in rows.items():
            print(full(row))
            for side in sides.get(name, []):
                print("  " + clean(side["line"]))
    else:
        width = args.width or max(24, shutil.get_terminal_size(fallback=(80, 24)).columns)
        for row in rows.values():
            print(compact(row, width))


if __name__ == "__main__":
    main()
