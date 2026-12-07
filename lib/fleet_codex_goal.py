"""Guarded Codex TUI commands and session-bound goal proof (#424)."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time

import fleet_mesh as mesh

ROLLOUT_ID = re.compile(r"^rollout-.*-([0-9a-f-]{36})\.jsonl$")
PLACEHOLDER = "› Ask Codex to do anything"


def _screen(pane):
    """A known Codex composer or a blocking screen. Test the row at the cursor, not the scrollback."""
    got = mesh._read_screen(pane)
    if not got or not got[0] or got[3]:
        return "unknown", [], 0, 0
    screen, x, y, _ = got
    cells = [mesh.screen_cells(line) for line in screen.split("\n")]
    lines = [mesh._plain(row).rstrip() for row in cells]
    if any(re.search(r"^\s*(?:[›>❯]\s*)?(?:\d+[.)]\s*)?Update now\b", line, re.I) for line in lines):
        return "update menu", lines, x, y
    if any(re.search(r"trust (this|the) (folder|directory)|do you trust", line, re.I) for line in lines):
        return "workspace trust", lines, x, y
    if not 0 <= y < len(lines):
        return "unknown", lines, x, y
    footer = lines[y + 1:]
    if (x == 2 and lines[y] == PLACEHOLDER and any("? for shortcuts" in line for line in footer)
            and not mesh._solid(cells[y][2:])
            and not any("esc to interrupt" in line or "Pursuing goal" in line for line in lines[max(0, y - 2):])):
        return "empty", lines, x, y
    return "other", lines, x, y


def _draft(pane, command):
    state, lines, x, y = _screen(pane)
    if state != "other" or x < 2 or not lines[y]:
        return False
    rows = []
    for line in reversed(lines[:y + 1]):
        if line.startswith("› "):
            text = line[2:]
            # Codex redraws the prompt glyph on the first visible row and puts ↑ at its right edge.
            clipped = text.endswith("↑")
            rows.append(text.removesuffix("↑") if clipped else text)
            visible = "".join("".join(reversed(rows)).split())
            want = "".join(command.split())
            return want.endswith(visible) and len(visible) >= 32 if clipped else want == visible
        if not line.startswith("  "):
            return False
        rows.append(line[2:])
    return False


def _poll(check, seconds):
    until = time.monotonic() + seconds
    while True:
        result = check()
        if result or time.monotonic() >= until:
            return result
        time.sleep(0.15)


def _submit(pane, command, wait, permitted):
    if any(ord(c) < 32 or ord(c) == 127 for c in command):
        raise RuntimeError("Codex slash commands require a single line without control characters")

    def ready():
        if not permitted():
            raise RuntimeError("the pane no longer belongs to this lane or the lane is parking")
        state = _screen(pane)[0]
        if state in ("update menu", "workspace trust"):
            raise RuntimeError("Codex shows its %s" % state)
        return state == "empty" and not mesh.human_active(pane)

    def landed(text):
        if not permitted() or mesh.human_active(pane):
            raise RuntimeError("the input box is no longer available")
        return _draft(pane, text)

    if not _poll(ready, wait):
        raise RuntimeError("Codex did not show an empty input box")
    with mesh._PaneLock(pane) as locked:
        if not locked or not ready():
            raise RuntimeError("the input box became busy before typing")
        prefix, rest = command.split(" ", 1)
        ok, _ = mesh._deliver_text(pane, prefix + " ", paste=False)
        if not ok or not _poll(lambda: landed(prefix), 5):
            raise RuntimeError("Codex did not display the typed slash command prefix")
        ok, _ = mesh._deliver_text(pane, rest, paste=False)
        if not ok or not _poll(lambda: landed(command), 5):
            raise RuntimeError("Codex did not display the typed slash command")
        ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Enter"))
        if not ok:
            raise RuntimeError("could not submit the Codex slash command")


def codex_home(name):
    try:
        with open(os.path.join(mesh.state_dir(), "launch", name + ".launch.json")) as f:
            override = (json.load(f).get("env") or {}).get("CODEX_HOME")
    except (OSError, ValueError):
        override = None
    return Path(override or os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()


def goal_row(name, sid):
    db = codex_home(name) / "goals_1.sqlite"
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            return conn.execute("select status, objective, goal_id from thread_goals where thread_id=?", (sid,)).fetchone()
    except sqlite3.Error:
        return None


def _processes(root):
    rows = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True, timeout=3)
    children = {}
    for row in rows.splitlines():
        pid, parent = map(int, row.split())
        children.setdefault(parent, []).append(pid)
    pids = [root]
    for pid in pids:
        pids.extend(children.get(pid, ()))
    return pids


def _open_files(root):
    pids = _processes(root)
    if Path("/proc/self/fd").is_dir():
        for pid in pids:
            try:
                for fd in Path("/proc", str(pid), "fd").iterdir():
                    try:
                        yield os.readlink(fd)
                    except OSError:
                        continue
            except OSError:
                continue
    else:
        if not shutil.which("lsof"):
            raise RuntimeError("lsof is required to identify the Codex session on this host")
        out = subprocess.run(["lsof", "-nP", "-Fn", "-p", ",".join(map(str, pids))],
                             capture_output=True, text=True, timeout=4).stdout
        yield from (line[1:] for line in out.splitlines() if line.startswith("n"))


def pane_session(name, pane):
    """Use Codex's open rollout, tied to this pane's process tree. Another lane can share its cwd and goal."""
    root = mesh._tmux_out("display-message", "-p", "-t", pane, "#{pane_pid}")
    if not root or not root.strip().isdigit():
        return None
    home = codex_home(name) / "sessions"
    found = set()
    for raw in _open_files(int(root)):
        path = Path(raw)
        match = ROLLOUT_ID.fullmatch(path.name)
        if path.is_absolute() and match and home in path.parents:
            found.add(match[1])
    return next(iter(found)) if len(found) == 1 else None


def set_goal(name, pane, condition, wait, confirm, permitted, expected_sid=None):
    # Codex accepts /goal as a slash command in the composer, but treats a startup /goal as ordinary text.
    command = " ".join(condition.strip().splitlines())
    if not command.startswith("/goal "):
        raise RuntimeError("the Codex goal condition must start with /goal")
    objective = command[6:].strip()
    if not permitted():
        raise RuntimeError("the pane no longer belongs to this lane or the lane is parking")
    previous = None
    if expected_sid:
        claimed = _poll(lambda: pane_session(name, pane), min(wait, 5))
        if claimed != expected_sid:
            raise RuntimeError("the Codex pane does not own the roster session")
        previous = goal_row(name, expected_sid)
        if previous and previous[0] == "active":
            if previous[1] == objective:
                return expected_sid
            raise RuntimeError("the session already has a different active goal")

    _submit(pane, command, wait, permitted)

    def confirmed():
        if not permitted():
            raise RuntimeError("the pane changed before the Codex goal was confirmed")
        sid = pane_session(name, pane)
        if not sid or (expected_sid and sid != expected_sid):
            return None
        row = goal_row(name, sid)
        if row and (not previous or row[2] != previous[2]) and row[0] in ("active", "complete") and row[1] == objective:
            return sid
        return None

    sid = _poll(confirmed, confirm)
    if not sid:
        raise RuntimeError("the intended goal was not recorded in the pane session's database")
    return sid


def main(argv):
    action, name, pane, wait, *extra = argv

    def owned():
        entry = mesh.load_roster().get(name) or {}
        return entry.get("pane") == pane and not mesh.not_own_pane(name, entry)

    try:
        if action == "session":
            sid = _poll(lambda: pane_session(name, pane) if owned() else None, float(wait))
            if not sid:
                return 1
            print(sid)
        elif action == "rename":
            _submit(pane, "/rename " + name, float(wait), owned)
        else:
            condition_file, confirm = extra
            _submit(pane, "/rename " + name, float(wait), owned)
            print(set_goal(name, pane, Path(condition_file).read_text(), float(wait), float(confirm), owned))
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
