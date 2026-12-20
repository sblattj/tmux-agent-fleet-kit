"""Read-only lane overview for ROUTE and desk attention records for DECIDE."""

import argparse
import calendar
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
import sys
import time
import unicodedata

import fleet_mesh as mesh
import fleet_pane_owner as panes
from fleet_items import condition_goal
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
GOAL_LAUNCH_LIMIT = 8 * 1024
PROMPT_READ_LIMIT = 1024 * 1024
TEXT_LIMIT = 16 * 1024
CREDENTIAL = re.compile(
    r'(?<![\w-])(?P<flag>--)?(?P<quote>["\']?)'
    r'(?P<key>api[ _-]key|[A-Za-z][\w-]*)(?P=quote)'
    r'(?P<sep>\s*[:=]\s*|\s+is\s+|\s+)?',
    re.I,
)
KEY_END = re.compile(r'(?:password|passwd|passphrase|secret(?:[_-]?(?:access[_-]?)?key)?|token|api[ _-]?key)$', re.I)
SHORT_KEY = re.compile(r'(?:^|[_-])(?:pass|pwd|private[_-]?key)$', re.I)
VALUE = re.compile(r"""[^\s"'{}]+""")
TOKEN = re.compile(
    r'(?<![\w-])(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|'
    r'(?:glpat-|npm_|sk_live_|sk-)[a-z0-9_-]{8,}|AKIA[0-9A-Z]{16}|'
    r'xox[abposr]-[a-z0-9-]{10,}|AIza[a-z0-9_-]{30,}|'
    r'eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}\.[a-z0-9_-]{8,})(?![\w-])',
    re.I,
)
# Keep a query or fragment assignment after the authority. Otherwise
# allow raw ? or # in passwords, except after a host with a numeric port.
USERINFO = re.compile(
    r'((?<![\w+.-])[a-z][a-z0-9+.-]*://'
    r'(?!(?:\[[^\]\s]+\]|[^\s/@:?#]+):[0-9]+[?#])[^\s/@:?#]*:)'
    r'([^\s/?#]+(?=@[^\s/@?#]+[?#][\w.~%-]+=)|[^\s/]+)(?=@)'
    r'|((?<!\S)(?:-u|--user)\s+[^\s:@]*:)(\S+)', re.I,
)
AUTH = re.compile(
    r"""((?:\bAuthorization\s*:\s*)?\b(?:Bearer|Basic)\s+)([^\s"'{}]+)""", re.I,
)
CODE = re.compile(
    r'\b(?:(?:code|pin|otp)(?:\s+is)?[ :=]+(?P<after>\d{4,8})(?![-/]\d)'
    r'|(?<![/-])(?P<before>\d{4,8})[ -]+(?:code|pin|otp))\b', re.I,
)
PURSUING_GOAL = re.compile(r'\bPursuing goal\b', re.I)
CODEX_TURN = re.compile(r'^(?:[•◦]\s+)?(?:Working|Pursuing goal)\s*\([^)]*esc to interrupt\)\s*$', re.I)
CLAUDE_TURN = re.compile(r'^[✢✳✶✻✽·✺✹✸]\s+\S+.*(?:…|\.\.\.)')
CLAUDE_FOOTER = re.compile(r'^(?:[⏵⏸]+\s+.*? · )?esc to interrupt(?: · |$)')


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


def strong_value(value):
    # A punctuation mark ending a sentence does not make a word a secret.
    return bool(re.search(r'[0-9]|[^\w\s]|_', value.rstrip('.!?,;:')))


def mask_credentials(text):
    pieces = []
    end = 0
    for key in CREDENTIAL.finditer(text):
        name = key["key"]
        if key.start() < end or not (KEY_END.search(name) or SHORT_KEY.search(name)):
            continue
        separator = (key["sep"] or "").strip()
        start = key.end()
        quote = text[start:start + 1]
        if quote in ('"', "'"):
            start += 1
        if separator == "=":
            # Assignments have an explicit boundary. Internal quotes and
            # braces are data unless the value opens with a quote.
            stop = text.find(quote, start) if quote in ('"', "'") else -1
            if stop < 0:
                stop = text.find(" ", start)
                if stop < 0:
                    stop = len(text)
            if start == stop:
                continue
        else:
            value = VALUE.match(text, start)
            if not value or (key["flag"] and value[0].startswith("--")):
                continue
            stop = value.end()
            quoted = quote in ('"', "'")
            if quoted and not text.startswith(quote, stop) and name.lower().endswith("passphrase"):
                continue
            prefixed = name.lower() not in ("password", "passwd", "pwd", "passphrase",
                                            "secret", "token", "api key", "apikey")
            assigned = separator == ":" and (key["quote"] or quoted or prefixed or stop == len(text))
            bare_flag = key["flag"] and key.start() == 0 and stop == len(text)
            if not (strong_value(value[0]) or assigned or bare_flag):
                continue
        if text[start:stop] == REDACTED:
            continue
        pieces.extend((text[end:start], REDACTED))
        end = stop
    return "".join((*pieces, text[end:]))


def clean(value):
    if not isinstance(value, str):
        return ""
    truncated = len(value) > TEXT_LIMIT
    prefix = value[:TEXT_LIMIT]
    if truncated and not value[TEXT_LIMIT].isspace() and not prefix[-1].isspace():
        # The last visible run may be only the beginning of a credential.
        prefix = re.sub(r'(?<!\S)\S+$', "", prefix)
    value = " ".join("".join(
        " " if unicodedata.category(c).startswith("C") else c for c in prefix
    ).split())
    value = USERINFO.sub(lambda m: (m[1] or m[3]) + REDACTED, value)
    value = mask_credentials(value)
    value = AUTH.sub(lambda m: m[1] + REDACTED if ":" in m[1] or strong_value(m[2]) else m[0], value)
    value = TOKEN.sub(REDACTED, value)
    value = CODE.sub(lambda m: m[0].replace(m["after"] or m["before"], REDACTED, 1), value)
    return value + ("…" if truncated else "")


def launch_text(root, name, limit):
    try:
        directory = os.open(root / "launch", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            return read_text(name + ".txt", limit, nofollow=True, dir_fd=directory)
        finally:
            os.close(directory)
    except RECORD_ERRORS:
        return ""


def prompt_task(launch):
    for line in launch.splitlines():
        if line.strip():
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
    if isinstance(marker.get("prLanes"), str) and not marker.get("calls"):  # issue #496
        return "PRs waiting on them"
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
    try:
        marker = read_object(root / "goal-wait" / (name + ".json"))
    except FileNotFoundError:
        marker = {}
    if marker.get("lane") != name:
        marker = {}
    path = row.get("goalFile") or marker.get("goal")
    mode = row.get("mode")
    brief = ""
    if not path and mode == "goal":
        path = condition_goal(launch_text(root, name, GOAL_LAUNCH_LIMIT))
    elif not path and mode == "prompt" and name not in DESK_TASKS:
        brief = prompt_task(launch_text(root, name, PROMPT_READ_LIMIT))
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


def process_matches(pid, recorded, *, allow_undated=False):
    """Check whether a running PID could be the process that wrote the record."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        return None
    if recorded is None:
        return True if allow_undated else None
    try:
        written = (int(recorded) if type(recorded) in (int, float)
                   else calendar.timegm(time.strptime(recorded, "%Y-%m-%dT%H:%M:%SZ")))
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
            timeout=0.5, check=True, env=dict(os.environ, LC_ALL="C", TZ="UTC"),
        )
        started = calendar.timegm(time.strptime(result.stdout.strip(), "%a %b %d %H:%M:%S %Y"))
    except (OSError, ValueError, TypeError, OverflowError, subprocess.SubprocessError):
        return None
    # On Linux a wall clock step can move the lstart reported by ps.
    return started <= written + 2


def probe_acp(name, root):
    from fleet_acp_host import paths

    handoff_path = root / "acp" / (name + ".handoff.json")
    try:
        handoff = read_object(handoff_path)
        age = time.time() - handoff_path.stat().st_mtime
        transition, pid = handoff.get("state"), handoff.get("pid")
        if transition == "starting" and pid is None and 0 <= age < 180:
            return True, "starting", "ACP handoff starting"
        if transition in ("starting", "tui", "reopening") and pid is not None:
            matches = process_matches(pid, handoff.get("at"), allow_undated=True)
            if matches is None:
                return None, "unknown", "ACP handoff liveness unverified"
            if matches:
                if transition == "tui":
                    return True, "unknown", None
                return True, "starting", "ACP handoff " + transition
    except RECORD_ERRORS:
        pass  # An unreadable handoff cannot establish liveness.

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
    except ConnectionRefusedError:
        # A full queue can also refuse connections on macOS. A missing
        # process, or a PID reused since the status was written, is dead.
        status = optional_object(root / "acp" / (name + ".status.json"))
        if process_matches(status.get("hostPid"), status.get("startedAt")) is False:
            return False, "stuck", "ACP host exited"
        return None, "unknown", "ACP status unverified"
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


def pane_screen(pane):
    """(cursor x, cursor y, in a tmux mode, the screen with its escapes) of one pane, None when it can't be read."""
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
        return None
    return cx, cy, mode, screen


def pane_activity(pane, cli):
    got = pane_screen(pane)
    if got is None:
        return "unknown"
    cx, cy, mode, screen = got
    if mode or cli not in (None, "", "claude", "codex"):
        return "unknown"
    lines = [mesh._plain(mesh.screen_cells(line)).strip() for line in screen.splitlines()]
    if cli == "codex" and any(CODEX_TURN.fullmatch(line) for line in lines[:cy]):
        return "working"
    if cli == "claude":
        # During streaming Claude can keep only its footer indicator, below
        # the prompt and its bottom rule.
        footer = 0 <= cy < len(lines) and lines[cy].startswith("❯") and any(
            CLAUDE_FOOTER.match(line) and lines[i - 1].startswith("──")
            for i, line in enumerate(lines) if i > cy
        )
        spinner = any(CLAUDE_TURN.match(line) and busy(line) for line in lines[:cy])
        if footer or spinner:
            return "working"
    if not cli and any(line == "esc to interrupt" for line in lines):
        return "working"
    if any(busy(line) or PURSUING_GOAL.search(line) for line in lines):
        return "unknown"
    if cli in ("claude", "codex") and mesh.input_state(screen, cx, cy)[0] == "empty":
        return "idle"
    return "unknown"


def liveness(name, row, snapshot, root):
    if row.get("transport") == "acp":
        if row.get("status") in ("parked", "done"):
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


def valid_row(row, fields):
    return isinstance(row, dict) and all(row.get(key) is None or isinstance(row[key], str) for key in fields)


def lane_record(name, row, snapshot, root):
    live, state, reason = None, "unknown", "record unreadable"
    task, action, wait, done, calls = DESK_TASKS.get(name, "Task unavailable"), "", "", None, None
    try:
        if valid_row(row, ("pane", "status", "transport")):
            if row.get("status") in ("parked", "done") and (
                row.get("transport") == "acp"
                or panes.state(name, row.get("pane"), snapshot, no_dead=True) != panes.OWN
            ):
                return None
            live, state, reason = liveness(name, row, snapshot, root)
            if live is True and isinstance(row.get("stalled"), dict):  # issue #975: fleet_compact_loop's mark
                state, reason = "stuck", clean(row["stalled"].get("why")) or "compacting with no progress"
    except RECORD_ERRORS:
        pass
    if live is False and name not in ATTENTION_DESKS:
        return None
    try:
        if not valid_row(row, ("mode", "goalFile", "goal", "cli", "model")):
            raise ValueError("invalid lane details")
        task, action, wait, done, calls = goal_details(name, row, root)
        if wait and live is True and state != "stuck":
            state, reason = "waiting", wait
    except RECORD_ERRORS:
        if state == "stuck":
            reason += " (record unreadable)"
        else:
            state, reason = "unknown", "record unreadable"
    return {
        "name": "".join(c for c in name if unicodedata.category(c) != "Cc"), "state": state, "task": task, "nextAction": action or None,
        "reason": reason, "live": live,
        "attention": name in ATTENTION_DESKS and state == "stuck",
        "cli": clean(row.get("cli")) or None if isinstance(row, dict) else None,
        "model": clean(row.get("model")) or None if isinstance(row, dict) else None,
        "done": done, "openCalls": calls,
    }


def pane_snapshot():
    try:
        result = subprocess.run(
            panes.list_argv(), capture_output=True, encoding="utf-8", errors="replace", timeout=3,
        )
        if result.returncode:
            return {} if any(message in result.stderr for message in panes.NO_SERVER) else None
        return panes.parse(result.stdout) or None
    except RECORD_ERRORS + (subprocess.SubprocessError,):
        return None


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
    snapshot = pane_snapshot() if any(
        valid_row(row, ("pane", "status", "transport")) and row.get("transport") != "acp" for row in candidates.values()
    ) else {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        pending = {name: pool.submit(lane_record, name, row, snapshot, root)
                   for name, row in candidates.items()}
        return {name: row for name, work in pending.items() if (row := work.result()) is not None}


def columns(char):
    if unicodedata.category(char) in {"Mn", "Me"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1


def clip(text, width, ellipsis="…"):
    if len(text) <= width and sum(map(columns, text)) <= width:
        return text
    used = 0
    for i, char in enumerate(text):
        used += columns(char)
        if used >= width or i >= width - 1:
            return text[:i] + ellipsis
    return text


def compact(row, width, arrow="→", ellipsis="…"):
    state = ("!" if row["attention"] else "") + row["state"]
    fields = [row["task"]]
    separators = []
    if row["nextAction"]:
        fields.append(row["nextAction"])
        separators.append(arrow)
    if row["reason"]:
        fields.append(row["reason"])
        separators.append("|")
    name = clip(row["name"], min(width // 3, width - len(state) - 4 - 2 * len(fields)), ellipsis)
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
    parts = [clip(field, budget, ellipsis) for field, budget in zip(fields, widths)]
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
    run("fleet lane-view", __doc__, records, full, compact, lane_sides)


def run(prog, doc, records, full, compact, sides_of):
    """The command line of lane-view and its twin desk-view (lib/fleet_desk_view.py): one set of options and one look."""
    parser = argparse.ArgumentParser(prog=prog, description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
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
    encoding = sys.stdout.encoding or "utf-8"
    if args.json:
        print(json.dumps(list(rows.values())))
    elif args.full:
        sys.stdout.reconfigure(errors="replace")
        sides = sides_of(root, roster)
        for name, row in rows.items():
            print(full(row))
            for side in sides.get(name, []):
                print("  " + side)
    else:
        width = args.width or max(24, shutil.get_terminal_size(fallback=(80, 24)).columns)
        try:
            "→…".encode(encoding)
        except UnicodeEncodeError:
            arrow, ellipsis = "->", "."
        else:
            arrow, ellipsis = "→", "…"
        for row in rows.values():
            line = compact(row, width, arrow, ellipsis)
            print(line.encode(encoding, errors="replace").decode(encoding))


if __name__ == "__main__":
    main()
