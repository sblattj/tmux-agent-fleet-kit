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
    # The shortcuts hint can disappear at narrow widths. The dim placeholder
    # at the prompt cursor identifies the empty composer independently of the footer.
    if (x == 2 and lines[y] == PLACEHOLDER and not mesh._solid(cells[y][2:])
            and not any("esc to interrupt" in line or "Pursuing goal" in line for line in lines[max(0, y - 2):])):
        return "empty", lines, x, y
    return "other", lines, x, y


def _draft(pane):
    """Visible composer text and whether its first rows are clipped."""
    state, lines, x, y = _screen(pane)
    if state != "other" or x < 2 or not lines[y]:
        return "", False
    rows = []
    for line in reversed(lines[:y + 1]):
        if line.startswith("› "):
            text = line[2:]
            # Codex redraws the prompt glyph on the first visible row and puts ↑ at its right edge.
            clipped = text.endswith("↑")
            rows.append(text.removesuffix("↑") if clipped else text)
            return mesh._squash("".join(reversed(rows))), clipped
        if not line.startswith("  "):
            break
        rows.append(line[2:])
    return "", False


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
        visible, clipped = _draft(pane)
        want = mesh._squash(text)
        return want.endswith(visible) and len(visible) >= 32 if clipped else want == visible

    if not _poll(ready, wait):
        raise RuntimeError("Codex did not show an empty input box")
    with mesh._PaneLock(pane) as locked:
        if not locked or not ready():
            raise RuntimeError("the input box became busy before typing")
        prefix, rest = command.split(" ", 1)
        attempted = prefix
        draw_wait = mesh._env_float("FLEET_GOAL_REARM_LAND", 5)
        try:
            ok, _ = mesh._deliver_text(pane, prefix + " ", paste=False)
            if not ok or not _poll(lambda: landed(prefix), draw_wait):
                raise RuntimeError("Codex did not display the typed slash command prefix")
            attempted = command
            ok, _ = mesh._deliver_text(pane, rest, paste=False)
            if not ok or not _poll(lambda: landed(command), draw_wait):
                raise RuntimeError("Codex did not display the typed slash command")
            ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "Enter"))
            if not ok:
                raise RuntimeError("could not submit the Codex slash command")
        except RuntimeError as error:
            # The composer was empty under our lock. Clear only a visible, unclipped prefix of our typing.
            if permitted() and not mesh.human_active(pane):
                visible, clipped = _draft(pane)
                if not clipped and visible.startswith(prefix) and mesh._squash(attempted).startswith(visible):
                    ok, _ = mesh._run(mesh._tmux_argv("send-keys", "-t", pane, "C-u"))
                    if ok and _poll(lambda: _screen(pane)[0] == "empty", 1):
                        raise RuntimeError(f"{error}; cleared its partial Codex draft") from error
            raise


def codex_home(name):
    try:
        with open(os.path.join(mesh.state_dir(), "launch", name + ".launch.json")) as f:
            override = (json.load(f).get("env") or {}).get("CODEX_HOME")
    except (OSError, ValueError):
        override = None
    return Path(override or os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()


def read_goal_row(db, sid):
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            return conn.execute("select status, objective, goal_id from thread_goals where thread_id=?", (sid,)).fetchone()
    except sqlite3.Error:
        return None


def goal_row(name, sid):
    return read_goal_row(codex_home(name) / "goals_1.sqlite", sid)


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
                        info = fd.parent.parent / "fdinfo" / fd.name
                        flags = next(line.split()[1] for line in info.read_text().splitlines()
                                     if line.startswith("flags:"))
                        if (int(flags, 8) & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR):
                            yield os.readlink(fd)
                    except (OSError, StopIteration):
                        continue
            except OSError:
                continue
    else:
        if not shutil.which("lsof"):
            raise RuntimeError("lsof is required to identify the Codex session on this host")
        out = subprocess.run(["lsof", "-nP", "-Ffan", "-p", ",".join(map(str, pids))],
                             capture_output=True, text=True, timeout=4).stdout
        writable = False
        for line in out.splitlines():
            if line.startswith(("f", "p")):
                writable = False
            elif line.startswith("a"):
                writable = line[1:] in ("w", "u")
            elif line.startswith("n") and writable:
                yield line[1:]


def pane_session(name, pane):
    """Use the writable rollout in this pane's tree. Readers and other panes cannot establish its session ID."""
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


def set_goal(name, pane, condition, wait, confirm, permitted, expected_sid=None, moving=False):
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
            if not moving:
                raise RuntimeError("the session already has a different active goal")
            _submit(pane, "/goal clear", wait, permitted)
            if not _poll(lambda: goal_row(name, expected_sid) is None, confirm):
                raise RuntimeError("the archived Codex session did not clear its prior goal")

    # A queued wake can start a turn while the native goal stays blocked. Resume that same objective in place.
    resume_existing = bool(previous and previous[:2] == ("blocked", objective))
    if resume_existing:
        command = "/goal resume"

    def same_session():
        return permitted() and (not expected_sid or pane_session(name, pane) == expected_sid)

    try:
        _submit(pane, command, wait, same_session)
    except RuntimeError as error:
        if expected_sid and permitted() and pane_session(name, pane) != expected_sid:
            raise RuntimeError("the Codex pane switched away from the roster session during re-arm") from error
        raise

    def confirmed():
        if not permitted():
            raise RuntimeError("the pane changed before the Codex goal was confirmed")
        sid = pane_session(name, pane)
        if not sid or (expected_sid and sid != expected_sid):
            return None
        row = goal_row(name, sid)
        if row and (row[0] == "active" or not moving and row[0] == "complete") and row[1] == objective:
            # Resume proves a status transition from blocked. Setting a new goal proves a new row identity.
            if resume_existing or not previous or row[2] != previous[2]:
                return sid
        return None

    sid = _poll(confirmed, confirm)
    if not sid:
        raise RuntimeError("the intended goal was not recorded in the pane session's database")
    return sid


def _reported_ui(pane, owned, wait):
    def drawn():
        if not owned():
            raise RuntimeError("Codex UI did not start in a live pane")
        state, lines, _, y = _screen(pane)
        if state in ("update menu", "workspace trust"):
            raise RuntimeError("Codex shows its %s" % state)
        if state == "empty":
            return "empty"
        if 0 <= y < len(lines) and lines[y].startswith("› "):
            return "busy"
        if any(line.startswith("  >_ OpenAI Codex") or "? for shortcuts" in line for line in lines):
            return "busy"
        return None

    state = _poll(drawn, wait)
    if not state:
        raise RuntimeError("Codex UI did not draw before the startup deadline")
    return state


def main(argv):
    if argv[0] == "check-db":
        row = read_goal_row(Path(argv[1]), argv[2])
        return 0 if row and row[0] in ("active", "complete") else 1

    action, name, pane, wait, *extra = argv
    stage = os.environ.get("FLEET_MOVE_STAGE")

    def owned():
        rows = json.loads(Path(stage).read_text()) if stage else mesh.load_roster()
        entry = rows.get(name) or {}
        po = mesh.pane_owner()
        return entry.get("pane") == pane and po.entry_state(name, entry, no_dead=True) == po.OWN

    try:
        if action == "session":
            if _reported_ui(pane, owned, float(wait)) == "empty":
                try:
                    _submit(pane, "/rename " + name, 0, owned)
                except RuntimeError:
                    _reported_ui(pane, owned, 0)
            sid = _poll(lambda: pane_session(name, pane) if owned() else None, float(wait))
            if not owned():
                raise RuntimeError("Codex UI exited before session discovery finished")
            if sid:
                print(sid)
        else:
            condition_file, confirm, *saved = extra
            _submit(pane, "/rename " + name, float(wait), owned)
            expected = saved[0] if saved and saved[0] else None
            print(set_goal(name, pane, Path(condition_file).read_text(), float(wait), float(confirm), owned,
                           expected_sid=expected, moving=bool(stage)))
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
