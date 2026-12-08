"""Read-only lane overview for ROUTE and desk attention records for DECIDE."""

import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import time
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


RECORD_ERRORS = (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError)
REDACTED = "[redacted]"
PROMPT_WIDTH = 160
PROMPT_READ_LIMIT = 1024 * 1024
SECRET_KEY = r"(?:password|passwd|passphrase|api[ _-]?key|secret|token)"
SECRET_CONTEXT = re.compile(
    rf'(?<![\w-])(?:[\w-]+[_-])?{SECRET_KEY}=\s*\S'
    rf'|\b[\w-]+[_-]{SECRET_KEY}\s*=\s*\S'
    rf'|["\'](?:[\w-]+[_-])?{SECRET_KEY}["\']\s*:\s*["\']'
    rf'|(?<![\w-])--(?:[\w-]+[_-])?{SECRET_KEY}(?:\s+|=)\S'
    r'|\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@'
    r'|\bAuthorization\s*:\s*Bearer\s+\S'
    r'|\bBearer\s+(?=[\w.+/=-]*[0-9+/_=.-])[\w.+/=-]{8,}'
    r'|\bglpat-[\w-]+',
    re.I,
)
TURN_LINE = re.compile(r'^(?:esc to interrupt|(?:[^\w\s"\'›❯]\s+)?Working\b|[^\w\s"\'›❯]\s+)', re.I)


@contextmanager
def regular_fd(path, *, nofollow=False, dir_fd=None):
    # Check the opened descriptor. A type change before open must not block.
    flags = os.O_RDONLY | os.O_NONBLOCK
    if nofollow:
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        yield fd
    finally:
        os.close(fd)


def read_text(path, limit, **options):
    with regular_fd(path, **options) as fd, open(fd, encoding="utf-8", closefd=False) as stream:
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
    return REDACTED if is_secret(value) or SECRET_CONTEXT.search(value) else value


def launch_text(root, name):
    try:
        directory = os.open(root / "launch", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return read_text(name + ".txt", PROMPT_READ_LIMIT, nofollow=True, dir_fd=directory)
        finally:
            os.close(directory)
    except RECORD_ERRORS:
        return ""


def prompt_task(launch):
    # A truncated first line can end partway through a credential.
    for line in launch.splitlines(keepends=True):
        if line.strip():
            if len(launch) == PROMPT_READ_LIMIT and not line.endswith(("\n", "\r")):
                return REDACTED
            return clip(clean(line), PROMPT_WIDTH)
    return ""


def wait_reason(marker, path, calls, root):
    if not path or not isinstance(marker.get("goal"), str):
        return ""
    try:
        if not os.path.samefile(path, marker["goal"]):
            return ""
        goal_mtime = float(marker["goalMtime"])
        if not math.isfinite(goal_mtime):
            raise ValueError("invalid wait marker timestamp")
        if os.path.getmtime(path) > goal_mtime + 1:
            return ""
    except OSError:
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
        brief = prompt_task(launch_text(root, name))
    goal = read_object(path) if path else {}
    task = goal.get("goal")
    if path and not isinstance(task, (str, dict)):
        raise ValueError("goal must be a string or object")
    if isinstance(task, dict):
        task = clean(task.get("title")) or clean(task.get("objective"))
    task = (clean(task) or clean(row.get("goal")) or DESK_TASKS.get(name)
            or brief or "Task unavailable")
    done = goal.get("done")
    calls = goal.get("openCalls", goal.get("openForHuman"))
    calls = [
        call for call in calls
        if isinstance(call, dict) and str(call.get("status", "")).lower() in OPEN
    ] if isinstance(calls, list) else []
    return (task, clean(goal.get("nextAction")), wait_reason(marker, path, calls, root),
            len(done) if isinstance(done, list) else None, len(calls) if goal else None)


def acp_status(address):
    # Per-read timeouts alone let a slowly dripping reply hold a worker forever.
    deadline = time.monotonic() + 0.5
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(0.5)
        client.connect(address)
        client.settimeout(max(0.001, deadline - time.monotonic()))
        client.sendall(b'{"verb":"status"}\n')
        response = bytearray()
        while len(response) < 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            client.settimeout(remaining)
            chunk = client.recv(65536 - len(response))
            if not chunk:
                break
            response += chunk
            if b"\n" in chunk:
                return json.loads(response.partition(b"\n")[0])
    return None


def probe_acp(name, root):
    from fleet_acp_handoff import pid_alive
    from fleet_acp_host import paths

    handoff_path = root / "acp" / (name + ".handoff.json")
    try:
        handoff = read_object(handoff_path)
    except FileNotFoundError:
        handoff = {}
    transition, pid = handoff.get("state"), handoff.get("pid")
    if transition == "starting" and pid is None and time.time() - handoff_path.stat().st_mtime < 180:
        return True, "starting", "ACP handoff starting"
    if transition in ("starting", "tui", "reopening") and pid is not None:
        if type(pid) is not int or pid <= 0:
            raise ValueError("invalid handoff PID")
        if pid_alive(pid):
            if transition == "tui":
                return True, "unknown", None
            return True, "starting", "ACP handoff " + transition

    address = os.path.realpath(paths(name)["sock"])
    try:
        if not stat.S_ISSOCK(os.stat(address).st_mode):
            return None, "unknown", "ACP status unverified"
    except FileNotFoundError:
        return False, "stuck", "ACP host unavailable"
    except OSError:
        return None, "unknown", "ACP status unverified"
    try:
        reply = acp_status(address)
    except RECORD_ERRORS:
        # A full listen queue can refuse connections on macOS. An extant
        # socket with no usable reply does not establish that a host exited.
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


def pane_activity(pane, cli):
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
    if mode or cli not in (None, "", "claude", "codex"):
        return "unknown"
    lines = [mesh._plain(mesh.screen_cells(line)).strip() for line in screen.splitlines()]
    recent = [line for line in lines if line][-8:]
    if any(TURN_LINE.match(line) and busy(line) for line in recent):
        return "working"
    if cli in ("claude", "codex") and mesh.input_state(screen, cx, cy)[0] == "empty":
        return "idle"
    return "unknown"


def liveness(name, row, snapshot, root):
    if row.get("transport") == "acp":
        if row.get("status") == "parked":
            return False, "unknown", None
        return probe_acp(name, root)
    pane = row.get("pane")
    ownership = panes.state(name, pane, snapshot, no_dead=True)
    if ownership == panes.OWN:
        return True, pane_activity(pane, row.get('cli')), None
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
    try:
        if valid_row(row):
            if row.get("status") == "parked" and (
                row.get("transport") == "acp"
                or panes.state(name, row.get("pane"), snapshot, no_dead=True) != panes.OWN
            ):
                return None
            live, state, reason = liveness(name, row, snapshot, root)
            if live is False and name not in ATTENTION_DESKS:
                return None
            task, action, wait, done, calls = goal_details(name, row, root)
            if wait and live is True and state != "stuck":
                state, reason = "waiting", wait
    except RECORD_ERRORS:
        state, reason = "unknown", "record unreadable"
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
    fields = [row["task"]]
    separators = []
    if row["nextAction"]:
        fields.append(row["nextAction"])
        separators.append("→")
    if row["reason"]:
        fields.append(row["reason"])
        separators.append("|")
    name = clip(row["name"], min(width // 3, width - len(state) - 3 - 2 * len(fields)))
    prefix = f"{name} {state}  "
    remaining = width - len(prefix)
    if remaining >= 4 * len(fields) + 3:
        separators = [f" {separator} " for separator in separators]
    remaining -= sum(map(len, separators))
    limits = [max(len(field), sum(map(columns, field))) for field in fields]
    widths = [1] * len(fields)
    # Share the available width, then give spare columns from shorter fields
    # back to fields that still need them.
    while sum(widths) < remaining:
        pending = [i for i, limit in enumerate(limits) if widths[i] < limit]
        if not pending:
            break
        share = max(1, (remaining - sum(widths)) // len(pending))
        for i in pending:
            widths[i] += min(share, limits[i] - widths[i], remaining - sum(widths))
    parts = [clip(field, budget) for field, budget in zip(fields, widths)]
    return prefix + parts[0] + "".join(sep + part for sep, part in zip(separators, parts[1:]))


def full(row):
    line = f'{row["name"]} {"!" if row["attention"] else ""}{row["state"]}  {row["task"]}'
    if row["reason"]:
        line += f' | {row["reason"]}'
    if row["nextAction"]:
        line += f' | Next: {row["nextAction"]}'
    details = " ".join(f"{key}={row[key] if row[key] is not None else '?'}"
                       for key in ("cli", "model", "done", "openCalls"))
    return f"{line} [{details}]"


def lane_sides(root, roster):
    from fleet_side_roster import _key, line, visible

    try:
        raw = read_text(root / "sides.jsonl", 16 * 1024 * 1024)
    except RECORD_ERRORS:
        return {}
    sides = {}
    for raw_row in raw.split("\n"):
        try:
            row = json.loads(raw_row)
            if not isinstance(row, dict) or not isinstance(row.get("parent"), str) or not visible(row):
                continue
            result = row.get("result")
            safe_row = dict(row, result=None)
            if result and (row.get("tokensIn") is None or row.get("tokensOut") is None):
                try:
                    # The existing formatter can read the checked descriptor
                    # without reopening the original path.
                    with regular_fd(result) as fd:
                        rendered = line(dict(row, result=f"/dev/fd/{fd}"), roster)
                except (OSError, TypeError, ValueError):
                    rendered = line(safe_row, roster)
            else:
                rendered = line(safe_row, roster)
            sides.setdefault(row["parent"], []).append((_key(row), clean(rendered)))
        except RECORD_ERRORS:
            continue
    return {parent: [rendered for _, rendered in sorted(children)] for parent, children in sides.items()}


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
        sides = lane_sides(root, roster)
        for name, row in rows.items():
            print(full(row))
            for side in sides.get(name, []):
                print("  " + side)
    else:
        width = args.width or max(24, shutil.get_terminal_size(fallback=(80, 24)).columns)
        for row in rows.values():
            print(compact(row, width))


if __name__ == "__main__":
    main()
