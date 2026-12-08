"""Read-only lane overview for ROUTE and desk attention records for DECIDE."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import unicodedata

import fleet_pane_owner as panes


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


def read_object(path):
    with path.open(encoding="utf-8") as stream:
        obj = json.load(stream)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def optional_object(path):
    try:
        return read_object(path)
    except (OSError, ValueError):
        return {}


def clean(value):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(
        " " if unicodedata.category(c).startswith("C") else c for c in value
    ).split())


def goal_details(name, row, root):
    marker = optional_object(root / "goal-wait" / (name + ".json"))
    if marker.get("lane") != name:
        marker = {}
    path = row.get("goalFile") or marker.get("goal")
    path = os.path.abspath(path) if isinstance(path, str) and path else None
    goal = optional_object(Path(path)) if path else {}
    task = goal.get("goal")
    if isinstance(task, dict):
        task = clean(task.get("title")) or clean(task.get("objective"))
    task = (clean(task) or clean(row.get("goal")) or DESK_TASKS.get(name)
            or "Task unavailable")
    done = goal.get("done")
    calls = goal.get("openCalls", goal.get("openForHuman"))
    calls = [
        call for call in calls
        if isinstance(call, dict) and str(call.get("status", "")).lower() in OPEN
    ] if isinstance(calls, list) else []
    wait = ""
    if path and marker.get("goal") == path:
        ids = marker.get("calls")
        reasons = [
            "%s %s" % (clean(call.get("id")), clean(call.get("question")))
            for call in calls if isinstance(ids, list) and str(call.get("id")) in ids
        ]
        if reasons:
            wait = ", ".join(reasons)
        elif marker.get("prLoop") and clean(marker.get("prLoopState")):
            wait = "PR " + clean(marker["prLoopState"])
    return task, wait, len(done) if isinstance(done, list) else None, len(calls) if goal else None


def acp_states(names):
    if not names:
        return {}
    from fleet_acp_host import request

    def status(name):
        try:
            reply = request(name, {"verb": "status"}, timeout=0.5)
        except (OSError, ValueError):
            return False, "ACP host unavailable"
        if not isinstance(reply, dict) or not reply.get("ok"):
            return False, "ACP host unavailable"
        state = reply.get("state")
        if state in ("failed", "stopped"):
            return True, f"ACP agent {state}"
        return True, ""

    with ThreadPoolExecutor(max_workers=16) as pool:
        return dict(zip(names, pool.map(status, names)))


def records(roster, root):
    candidates = {
        name: row for name, row in roster.items()
        if LANE_NAME.fullmatch(name) and isinstance(row, dict)
        and row.get("status") not in ("parked", "done", "archived")
    }
    snapshot = panes.snapshot() if any(
        row.get("transport") != "acp" for row in candidates.values()
    ) else {}
    hosts = acp_states([
        name for name, row in candidates.items() if row.get("transport") == "acp"
    ])
    for name, row in sorted(candidates.items()):
        if name in hosts:
            live, failure = hosts[name]
        else:
            state = panes.state(name, row.get("pane"), snapshot, no_dead=True)
            live = state == panes.OWN
            failure = {
                panes.GONE: "pane exited or missing",
                panes.OTHER: "pane belongs to another lane",
                panes.UNKNOWN: "pane liveness unverified",
            }.get(state, "")
        attention = name in ATTENTION_DESKS and bool(failure)
        if not live and not attention:
            continue
        task, wait, done, calls = goal_details(name, row, root)
        yield {
            "name": name,
            "state": "stuck" if failure else "waiting" if wait else "working",
            "task": task,
            "reason": failure or wait or None,
            "live": live,
            "attention": attention,
            "cli": clean(row.get("cli")) or None,
            "model": clean(row.get("model")) or None,
            "done": done,
            "openCalls": calls,
        }


def columns(char):
    if unicodedata.category(char) in {"Mn", "Me"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def clip(text, width):
    if sum(map(columns, text)) <= width:
        return text
    used = 0
    for i, char in enumerate(text):
        used += columns(char)
        if used >= width:
            return text[:i] + "…"
    return text


def compact(row, width):
    state = ("!" if row["attention"] else "") + row["state"]
    name = clip(row["name"], max(4, width // 3))
    prefix = f"{name} {state}  "
    remaining = width - len(prefix)
    reason = row["reason"]
    if reason:
        # Reserve space for both the task and its dependency on narrow panes.
        reason = clip(reason, max((remaining - 3) // 2, remaining - 11))
        task = clip(row["task"], remaining - sum(map(columns, reason)) - 3)
        return f"{prefix}{task} | {reason}"
    return prefix + clip(row["task"], remaining)


def full(row):
    line = f'{row["name"]} {"!" if row["attention"] else ""}{row["state"]}  {row["task"]}'
    if row["reason"]:
        line += f' | {row["reason"]}'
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
    except (OSError, ValueError) as error:
        parser.exit(1, f"FAIL cannot read roster: {error}\n")

    rows = list(records(roster, root))
    if args.json:
        print(json.dumps(rows))
    else:
        width = args.width or max(24, shutil.get_terminal_size(fallback=(80, 24)).columns)
        for row in rows:
            print(full(row) if args.full else compact(row, width))


if __name__ == "__main__":
    main()
