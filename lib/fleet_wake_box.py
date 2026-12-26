#!/usr/bin/env python3
"""Wake pointers in a Claude Code box: a pane too low to show the box, and pointers left unsent in it (issue #1019).

Claude Code (2.1.353, measured) draws no input box in a pane under 6 rows, and a pane of one row looks like an empty
prompt whatever the box holds. A wake typed there was never read back, so it got no Enter, stayed in the box, and the
next one went in behind it. `Room` gives such a pane the rows it needs for the moment of the typing and puts the layout
back; when that can't be done without disturbing someone, nothing is typed and the caller leaves its notice.

`tidy` takes the kit's own pointers back out of a box that shows them between its two rules. A pointer is deleted with
exactly as many Backspaces as it has characters, from the end of the box, so a person's text before it stays. Only whole
pointers count, and only with the cursor right behind them: anything else is left alone.

`me` is the fleet_mesh module (or a namespace of its globals). Python 3.9+ stdlib only."""
import fcntl
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records
import fleet_claude_box as fcb  # noqa: E402
from fleet_tmux_layout import plain_layout  # noqa: E402

MIN_ROWS = fcb.MIN_ROWS
ROOM_ROWS = 14  # rows a low pane is given at least: from 12 on the footer with the vim mode shows
GROW_EVERY = 300  # seconds before a lane that has not read its inbox gets another grow (FLEET_WAKE_GROW_EVERY)
GROW_MAX = 20  # seconds after which the guard process puts the layout back itself (FLEET_WAKE_GROW_MAX)
BAD_FOR = 3600  # seconds without another grow after a layout that did not come back exactly
DRAW_SEC = 2.0  # seconds for the grown pane to show its box
LOCK_SEC = 1.0  # seconds to wait for the desk layout watcher to finish a look
DELETE_SEC = 4.0  # seconds for the Backspaces to show
ROUNDS = 60  # a pile taller than the pane goes a screenful at a time
OPTION = "@fleet-wake-room"
_PTR = (r"\[fleet\]messagefrom%s[A-Za-z0-9._?:@-]+):runpeer_inboxtoreadit"
        r"(?:\(sent%s\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\))?"
        r"(?:\(nopeer_inboxtool\?read%s[^()\[\]]+)\))?")  # squashed, like fleet_mesh's; %s opens a group
_ONE = re.compile(_PTR % (("(",) * 3))
_LAST = re.compile("(?:%s)+$" % _PTR % (("(?:",) * 3))
_FIRST = re.compile("^(?:%s)+" % _PTR % (("(?:",) * 3))


# ---------------------------------------------------------------- room for the box


def low(me, pane):
    """(cols, rows) when the pane is too low for Claude Code to draw its box, else None."""
    out = (me._tmux_out("display-message", "-p", "-t", pane, "#{pane_width}\t#{pane_height}") or "").strip().split("\t")
    if len(out) != 2 or not (out[0].isdigit() and out[1].isdigit()) or int(out[1]) >= MIN_ROWS:
        return None
    return int(out[0]), int(out[1])


def _tmux(argv, *args):
    """stdout of a tmux command, or None when it failed."""
    try:
        p = subprocess.run(argv + list(args), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           universal_newlines=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout.rstrip("\n") if p.returncode == 0 else None


def _look(argv, pane):
    """{window, size, rows, zoomed, layout} of the pane now, or None."""
    out = (_tmux(argv, "display-message", "-p", "-t", pane, "#{window_id}\t#{window_width}x#{window_height}\t"
                 "#{pane_height}\t#{window_zoomed_flag}\t#{window_layout}") or "").split("\t")
    if len(out) != 5 or not out[2].isdigit():
        return None
    return {"window": out[0], "size": out[1], "rows": int(out[2]), "zoomed": out[3] == "1",
            "layout": plain_layout(out[4])}


def put_back(argv, pane, was):
    """The layout `was` again. True when it is exactly that; a window resized meanwhile only gives the pane its rows."""
    now = _look(argv, pane)
    if now is None:
        return False
    if now["layout"] != was["layout"]:
        if now["size"] == was["size"]:
            _tmux(argv, "select-layout", "-t", was["window"], was["layout"])
        else:
            _tmux(argv, "resize-pane", "-t", pane, "-y", str(was["rows"]))
        now = _look(argv, pane) or {}
    return now.get("layout") == was["layout"] or (
        now.get("size") != was["size"] and now.get("rows") == was["rows"])


class Room(object):
    """with Room(me, pane, note, lane) as why: why is None when the pane shows its box now, else why it can't."""

    def __init__(self, me, pane, note, lane=None):
        self.me, self.pane, self.note, self.lane = me, pane, note, lane
        self.argv = me._tmux_argv()
        self.was = self.lock = self.since = None
        self.stamp = os.path.join(me.state_dir(), "wake", "pane-%s.grown" % re.sub(r"[^A-Za-z0-9_-]", "_", pane))

    def __enter__(self):
        try:
            why = self.grow()
        except BaseException:
            self.leave()
            raise
        if why:
            self.leave()
            self.me.log("wake room %s: %s" % (self.pane, why))
        return why

    def __exit__(self, *exc):
        self.leave()
        return False

    def spent(self):
        """Why this batch of messages already had its grow, or None. The lane reading its inbox ends a batch."""
        try:
            with open(self.stamp) as f:
                last = json.load(f)
            age = time.time() - float(last["at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if last.get("bad"):
            return "its layout did not come back exactly the last time" if age < BAD_FOR else None
        if age >= self.me._env_float("FLEET_WAKE_GROW_EVERY", GROW_EVERY):
            return None
        if self.lane and self.me.read_cursor(self.lane) > int(last.get("cursor") or 0):
            return None
        return "it was already grown %ds ago for these messages" % age

    def mark(self, **more):
        try:
            self.me._ensure_write_dir(self.stamp)
            self.me._atomic_write(self.stamp, json.dumps(dict(
                {"at": time.time(), "cursor": self.me.read_cursor(self.lane) if self.lane else 0}, **more)) + "\n")
            return True
        except OSError as e:
            self.me.log("wake room %s: %s" % (self.pane, e))
            return False

    def typing(self, window):
        """True when a client that shows this window sent a key in the last FLEET_WAKE_QUIET seconds."""
        quiet, now = self.me._env_float("FLEET_WAKE_QUIET", 3), time.time()
        for ln in (_tmux(self.argv, "list-clients", "-F", "#{window_id}\t#{client_activity}") or "").splitlines():
            win, _, act = ln.partition("\t")
            if win == window and act.isdigit() and now - int(act) < quiet:
                return True
        return False

    def grow(self):
        here = "the pane is too low to show the input box and "
        if os.environ.get("FLEET_WAKE_GROW", "1") == "0":
            return here + "growing it is off (FLEET_WAKE_GROW=0)"
        now = _look(self.argv, self.pane)
        if now is None:
            return "could not read pane %s" % self.pane
        panes = (_tmux(self.argv, "list-panes", "-t", now["window"], "-F", "#{pane_in_mode}") or "").split()
        cols = int((self.me._wraps(self.pane, "\n") or (80, 0))[0])
        lines = sum(len(ln) // max(1, cols - 6) + 1 for ln in self.note.split("\n"))
        need = max(ROOM_ROWS, 2 * (lines + 1) + 10)  # a box shows about rows / 2 - 5 of its rows
        if len(panes) < 2 or now["zoomed"] or int(now["size"].split("x")[1]) < need + 4:
            return here + "its window has no room to grow it"
        if any(p != "0" for p in panes):
            return here + "a pane beside it is scrolled back"
        why = self.spent()
        if why:
            return here + why
        if self.typing(now["window"]):
            return here + "someone is typing in this window"
        why = self.take_lock()
        if why:
            return here + why
        now = _look(self.argv, self.pane)  # the watcher may have changed it while we waited
        if now is None or now["zoomed"] or now["rows"] >= MIN_ROWS:
            return "the pane changed size just now"
        if not self.mark():  # without the stamp every message would grow it again
            return here + "its state folder can't be written"
        was = dict(now, need=need)
        token = "%d-%d" % (os.getpid(), time.time() * 1000)
        if _tmux(self.argv, "set-option", "-w", "-t", now["window"], OPTION, token) is None:
            return here + "tmux did not take the note to put it back"
        try:  # first the guard, then the grow: a killed waker must not leave the pane tall
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "guard", str(os.getpid()),
                              str(self.me._env_float("FLEET_WAKE_GROW_MAX", GROW_MAX)), token, self.pane,
                              json.dumps(was), json.dumps(self.argv)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            return here + "its guard did not start (%s)" % e
        self.was, self.since = was, time.time()
        _tmux(self.argv, "resize-pane", "-t", self.pane, "-y", str(need))
        tall = _look(self.argv, self.pane)
        if tall is None or tall["rows"] < need:
            return here + "its window has no room to grow it"
        end, last = time.time() + DRAW_SEC, None
        while time.time() < end:
            box = fcb.read(self.me, self.pane)
            key = box and box.ruled and (fcb._text(box.every), box.cursor)
            if key and key == last:
                return None
            last = key
            time.sleep(fcb.POLL)
        return "the pane shows no input box"

    def take_lock(self):
        """desk-layout.lock: the layout watcher skips its looks while we hold it, so it never sees the grown pane."""
        self.lock = open(os.path.join(self.me.state_dir(), "desk-layout.lock"), "a")
        end = time.time() + LOCK_SEC
        while True:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return None
            except OSError:
                if time.time() > end:
                    return "its layout is being changed"
                time.sleep(0.05)

    def leave(self):
        if self.was is not None:
            was, self.was = self.was, None
            exact = put_back(self.argv, self.pane, was)
            took = time.time() - self.since
            if not exact and _look(self.argv, self.pane) is not None:
                self.mark(bad=True)
            self.me.log("wake room %s: %d rows for %.2fs, then %s" % (
                self.pane, was["need"], took, "the old layout" if exact else "NOT the old layout"))
            _tmux(self.argv, "set-option", "-wu", "-t", was["window"], OPTION)
        if self.lock is not None:
            self.lock.close()
            self.lock = None


def guard(pid, seconds, token, pane, was, argv):
    """A process of its own: puts the layout back when the one that grew the pane is gone or takes too long."""
    end = time.time() + seconds
    while _tmux(argv, "show-options", "-wqv", "-t", was["window"], OPTION) == token:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            end = 0
        except OSError:
            pass
        if time.time() > end:
            now = _look(argv, pane)
            if now and now["rows"] == was["need"]:  # else somebody gave it other rows since
                put_back(argv, pane, was)
            _tmux(argv, "set-option", "-wu", "-t", was["window"], OPTION)
            return
        time.sleep(0.2)


# ---------------------------------------------------------------- pointers left in the box


def inserting(me, pane):
    """True when typed keys go in as text for certain. No `-- INSERT --` does not mean NORMAL: a tall status line pushes it
    off a low pane (measured: 6 status rows, 16 rows), so False is "not known"."""
    if not me._claude_vim():
        return True
    got = me._read_screen(pane)
    return bool(got) and got[0] is not None and any(
        "-- INSERT --" in me._plain(me.screen_cells(ln)) for ln in got[0].split("\n")[got[2] + 1:])


def _typed(squashed):
    """The pointers in `squashed` as they were typed, blanks included."""
    out = []
    for frm, sent, path in _ONE.findall(squashed):
        out.append("[fleet] message from %s: run peer_inbox to read it" % frm)
        out.append(" (sent %s)" % sent if sent else "")
        out.append(" (no peer_inbox tool? read %s)" % path if path else "")
    return "".join(out)


def _at_end(box, normal=False):
    """True when the cursor stands right behind the last character (on it, in vim NORMAL mode). A cursor further on, or on
    the next row, means blanks or a line break a person typed (a row filled to its edge keeps the cursor, measured)."""
    _, r, c = box.every[-1]
    x, y = box.cursor
    return (y == r and x == c + 1) or (normal and (x, y) == (c, r))


def tidy(me, pane, keep):
    """Take the kit's unsent pointers out of a Claude box. Under the pane lock.

    "one": it holds one pointer alone, and keep is true: press its Enter. "empty": nothing is left in it. "text": there
    is other text, with no pointer behind it any more. None: no such box on the screen, or no pointer in it.
    "stuck": a pointer is still there."""
    if me.human_active(pane):
        return None
    box = fcb.read(me, pane)  # one look first: most busy boxes hold no pointer, and waiting for a still screen takes 0.4 s
    if box is None or not box.ruled or "[fleet]" not in fcb._text(box.every):
        return None
    run = fcb.Typing(lambda *a: me._run(me._tmux_argv(*a)), me, pane, None, vim=True)
    found, back = False, False
    try:
        for _ in range(ROUNDS):
            box = run.settled() if not found else run.read()
            if box is None or not box.ruled:
                return "stuck" if found else None
            text = fcb._text(box.every) if box.solid else ""
            if not text:
                return "empty" if found else None
            if "(nopeer_inboxtool?" in text and re.search(r"\s", me.state_dir()):
                return "stuck" if found else None  # a path with blanks in it: how many characters is not known
            m = _LAST.search(text)
            if not m:
                m = None if box.cut else _FIRST.match(text)
                if not m:
                    return "text" if found else None
                if not inserting(me, pane) or back:
                    return "text"
                run.before, run.piece, found = "", _typed(m.group(0)), True
                return "text" if run.take_back() else "stuck"
            rest, ours = text[:m.start()], _typed(m.group(0))
            if keep and not found and not rest and not box.cut and len(_ONE.findall(text)) == 1:
                return "one"
            sure, found = back or inserting(me, pane), True
            if me.human_active(pane) or not _at_end(box, not sure):
                return "stuck"
            n = len(ours)
            if not sure:  # one Backspace tells: in INSERT it takes the last character, in vim NORMAL it only moves
                run.delete(1, 0)

                def look(b):  # the cursor counts from the last character: the whole box can move on the screen
                    return (fcb._text(b.every), b.cut) + ((b.cursor[0] - b.every[-1][2], b.cursor[1] - b.every[-1][1])
                                                          if b.every else ())
                was = look(box)
                box = run.wait(lambda b: b is not None and look(b) != was, DELETE_SEC)[1]
                now = fcb._text(box.every) if box is not None else None
                if now == text:
                    if look(box) == was:
                        return "stuck"
                    me._run(me._tmux_argv("send-keys", "-t", pane, "A"))
                    back = True
                    ok, box = run.wait(lambda b: b is not None and _at_end(b), fcb.MOVE_SEC * 2)
                    if not ok or fcb._text(box.every) != text:
                        return "stuck"
                elif now is not None and (now == text[:-1] or (box.cut and now.endswith(text[-40:-1]))):
                    n -= 1
                else:
                    return "stuck"
            if not _delete(me, run, pane, n, rest, box.cut):
                return "stuck"
        return "stuck"
    finally:
        if back:
            me._run(me._tmux_argv("send-keys", "-t", pane, "Escape"))


def _delete(me, run, pane, n, rest, cut):
    """n Backspaces; True once the box shows they are all done and what stood before is still there."""
    def empty(b):
        return b is not None and b.ruled and not b.cut and not b.solid
    if not cut:
        run.delete(n, 0)
        return run.wait(empty if not rest else
                        lambda b: b is not None and fcb._text(b.every) == rest and bool(b.solid), DELETE_SEC)[0]

    # A box taller than the pane shows other rows after each delete, so the text can't tell that all the Backspaces are
    # done. One step left behind them can: the cursor stands on the last character only then.
    def done(b):
        return empty(b) or (b is not None and bool(b.every) and tuple(b.cursor) == (b.every[-1][2], b.every[-1][1]))
    me._run(me._tmux_argv("send-keys", "-t", pane, "-N", str(n), "BSpace", ";", "send-keys", "-t", pane, "Left"))
    ok, box = run.wait(done, DELETE_SEC)
    me._run(me._tmux_argv("send-keys", "-t", pane, "Right"))
    if not ok:
        return False
    ok, box = run.wait(lambda b: empty(b) or (b is not None and bool(b.every) and _at_end(b)), fcb.MOVE_SEC)
    if not ok:
        return False
    left = fcb._text(box.every) if box.solid else ""
    return left.endswith(rest) or (bool(left) and rest.endswith(left))


if __name__ == "__main__" and sys.argv[1:2] == ["guard"]:
    guard(int(sys.argv[2]), float(sys.argv[3]), sys.argv[4], sys.argv[5], json.loads(sys.argv[6]),
          json.loads(sys.argv[7]))
