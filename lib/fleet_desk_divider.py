"""The divider between desk panes stays where the human put it (issue #1233). Python 3.9+ stdlib only.

tmux shares a window's size change equally between the panes side by side, not in proportion, so every zoom of the
terminal and every switch to a terminal of another size moved the divider. A watcher puts the split back after a resize:
the adaptive layout's own (lib/fleet_desk_layout.py) for deskA, and `Keeper` here for every other desk window and for a
fleet with that layout off.

Ratios live in desk-divider.json in the fleet state dir, as the two sizes the human left ([70, 105]), and are written
only for a move a person made. A restored or clamped size is never written back, so nothing drifts by rounding.

Who moved it: three tmux hooks at array index HOOK_INDEX only count, each with set-option on the window. HUMAN goes up for
a mouse drag (resize-pane -M, which does nothing without a mouse event) and for a resize key while its client is in the
prefix table (tmux's own C-arrow and M-arrow keys repeat, so they stay in it). OTHER goes up for any other resize-pane or
select-layout, RESIZED for a window resize. A command from a lane or the kit never counts as the human's. With the hooks
hidden or gone nothing is learned; the split is still put back."""
import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_cred_env as cred_env  # noqa: E402
import fleet_pane_owner as owner  # noqa: E402
import fleet_rows  # noqa: E402
from fleet_tmux_layout import checksum, plain_layout  # noqa: E402

FILE = "desk-divider.json"
LOCK, LAYOUT_LOCK = "desk-divider.watch.lock", "desk-layout.lock"
HOOK_INDEX = 1233
HUMAN, OTHER, RESIZED = "@fleet-divider-human", "@fleet-divider-other", "@fleet-divider-resized"
HOOKS_SET = "@fleet-divider-hooks"
ROOM = "@fleet-wake-room"  # lib/fleet_wake_box.py: a pane is grown for a moment
MIN_COLS, MIN_ROWS = 20, 6  # a pane keeps at least this much while the window has room for it
POLL, SETTLE, SETTLE_MAX = .5, .1, 20
COLUMNS, COLUMN = "ROUTE|DECIDE", "AUTH/ROUTE"
HALF = {COLUMNS: [1, 1], "WATCH|LEARN": [1, 1], COLUMN: [2, 3]}  # what `reset` puts in place
# The desk a column or row is named after: the first of these in it.
ORDER = ("DECIDE", "ROUTE", "WATCH", "LEARN", "LISTEN", "BROWSE", "OUTBOX", "INBOX", "AUTH")


def _count(name):
    return "set-option -w -F %s '#{e|+:#{?%s,#{%s},0},1}'" % (name, name, name)


_HUMAN = "#{||:#{?hook_flag_M,1,0},#{&&:#{client_prefix},#{||:#{||:%s},#{||:%s}}}}" % (
    "#{?hook_flag_L,1,0},#{?hook_flag_R,1,0}", "#{?hook_flag_U,1,0},#{?hook_flag_D,1,0}")
HOOKS = (
    ("after-resize-pane", 'if-shell -F \'%s\' "%s" "if-shell -F \'#{?hook_flag_Z,0,1}\' \\"%s\\""' % (
        _HUMAN, _count(HUMAN), _count(OTHER))),
    ("after-select-layout", _count(OTHER)),
    ("window-resized", _count(RESIZED)),
)


def note(message):
    logging.warning("%s", message)


# ---------------------------------------------------------------- what is remembered

def path():
    return os.path.join(owner.state_dir(), FILE)


def stamp():
    try:
        st = os.stat(path())
        return "%d.%d" % (st.st_mtime_ns, st.st_ino)
    except OSError:
        return ""


def load():
    """(on, {key: [a, b]}). A missing or unreadable file is on with nothing remembered."""
    try:
        with open(path()) as f:
            data = json.load(f)
        ratios = {k: [int(v[0]), int(v[1])] for k, v in dict(data.get("ratios") or {}).items()
                  if len(v) == 2 and int(v[0]) > 0 and int(v[1]) > 0}
        return data.get("keep") != "off", ratios
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return True, {}


def save(on, ratios):
    data = {"keep": "on" if on else "off", "ratios": ratios, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = "%s.%d.tmp" % (path(), os.getpid())
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.write("\n")
    os.replace(tmp, path())


# ---------------------------------------------------------------- tmux

def tm(*args, stdin=None):
    socket = os.environ.get("FLEET_TMUX_SOCKET")
    command = ["tmux", *(["-uL", socket] if socket else ["-u"]), *args]
    return fleet_rows.run(command, check=True, capture_output=True, timeout=10, input=stdin).stdout.removesuffix("\n")


def hooks_set():
    want = hashlib.sha256(repr(HOOKS).encode()).hexdigest()[:12]
    if tm("show-options", "-gqv", HOOKS_SET) != want:
        return want, False
    return want, all(re.search(r"^%s\[%d\] " % (name, HOOK_INDEX), tm("show-hooks", "-g", name), re.M)
                     for name, _ in HOOKS)


def install_hooks():
    """At their own array index, so the human's hooks stay. Only when they are not there yet: every set-hook adds to the
    info pane's tamper mark (lib/fleet_info_pane_send.py), which would refuse a send typed in that very moment."""
    try:
        want, there = hooks_set()
        if there:
            return
        args = ["set-option", "-g", HOOKS_SET, want]
        for name, command in HOOKS:
            args += [";", "set-hook", "-g", "%s[%d]" % (name, HOOK_INDEX), command]
        tm(*args)
    except (OSError, subprocess.SubprocessError) as err:
        note("divider: a moved divider is not remembered, tmux took no hook (%s)" % (
            (getattr(err, "stderr", None) or str(err)).strip()))


def remove_hooks():
    for name, _ in HOOKS:
        try:
            if re.search(r"^%s\[%d\] " % (name, HOOK_INDEX), tm("show-hooks", "-g", name), re.M):
                tm("set-hook", "-gu", "%s[%d]" % (name, HOOK_INDEX))
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        tm("set-option", "-gu", HOOKS_SET)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- layouts as trees

class Node(object):
    """A cell of a window layout: kind "p" (a pane, with its id), "h" (children side by side) or "v" (stacked)."""

    def __init__(self, kind, w, h, pane=None, kids=()):
        self.kind, self.w, self.h, self.pane, self.kids = kind, w, h, pane, list(kids)

    def size(self, kind):
        return self.w if kind == "h" else self.h

    def shape(self):
        return self.pane if self.kind == "p" else "%s(%s)" % (self.kind, ",".join(k.shape() for k in self.kids))

    def panes(self):
        return [self.pane] if self.kind == "p" else [p for k in self.kids for p in k.panes()]


_CELL = re.compile(r"(\d+)x(\d+),\d+,\d+")


def parse(layout):
    """The tree of a #{window_layout} in any tmux's form, or None."""
    body = plain_layout(layout).partition(",")[2]

    def read(at):
        m = _CELL.match(body, at)
        w, h, at = int(m.group(1)), int(m.group(2)), m.end()
        if body[at] == ",":
            m = re.compile(r",(\d+)").match(body, at)
            return Node("p", w, h, "%" + m.group(1)), m.end()
        kind, kids = "h" if body[at] == "{" else "v", []
        while body[at] not in "}]":
            kid, at = read(at + 1)
            kids.append(kid)
        return Node(kind, w, h, kids=kids), at + 1
    try:
        tree, end = read(0)
    except (AttributeError, IndexError):
        return None
    return tree if end == len(body) else None


def key(node, names):
    """What a split of two desks is remembered under ("ROUTE|DECIDE", "AUTH/ROUTE"), and its two cells; None for any
    other split. The browser pane under ROUTE is not counted."""
    kids, mains = [], []
    for kid in node.kids:
        inside = {names.get(p) for p in kid.panes()}
        if inside == {"BROWSER-JOBS"}:
            continue
        kids.append(kid)
        mains.append(next((n for n in ORDER if n in inside), None))
    if len(kids) != 2 or None in mains:
        return None, None
    return ("|" if node.kind == "h" else "/").join(mains), kids


def ratios_of(tree, names):
    out = {}

    def walk(node):
        if node.kind == "p":
            return
        name, kids = key(node, names)
        if name:
            out[name] = [k.size(node.kind) for k in kids]
        for kid in node.kids:
            walk(kid)
    walk(tree)
    return out


def learned(was, now, names, only=None):
    """The ratios a person just changed: only the dividers that moved, so a cell that was clamped is not taken over."""
    before, after = ratios_of(was, names), ratios_of(now, names)
    return {k: v for k, v in after.items() if k in before and before[k] != v and (only is None or k in only)}


def share(total, weights, least):
    """TOTAL cells split by WEIGHTS, each at least its LEAST while there is room for all of them."""
    if total < len(weights):
        return None
    if sum(least) > total:
        scale = sum(least)
        least = [max(1, n * total // scale) for n in least]
    all_, sizes, done, seen = sum(weights), [], 0, 0
    for weight in weights:
        seen += weight
        edge = (2 * total * seen + all_ - 1) // (2 * all_)  # round half down, on the running edge: no sum to repair
        sizes.append(edge - done)
        done = edge
    for i, low in enumerate(least):
        while sizes[i] < low:
            j = max(range(len(sizes)), key=lambda n: sizes[n] - least[n])
            take = min(low - sizes[i], sizes[j] - least[j])
            if take <= 0:
                break
            sizes[i] += take
            sizes[j] -= take
    return sizes


def _least(node, kind):
    if node.kind == "p":
        return MIN_COLS if kind == "h" else MIN_ROWS
    lows = [_least(k, kind) for k in node.kids]
    return sum(lows) + len(lows) - 1 if node.kind == kind else max(lows)


def fit(tree, width, height, names, ratios):
    """TREE's split at WIDTH x HEIGHT with the remembered RATIOS, as a tmux layout, or None when it can't be."""
    def cell(node, w, h, x, y):
        head = "%dx%d,%d,%d" % (w, h, x, y)
        if node.kind == "p":
            return head + "," + node.pane[1:]
        weights = [k.size(node.kind) for k in node.kids]
        name, kids = key(node, names)
        if name in ratios:
            a, b = ratios[name]
            both = sum(k.size(node.kind) for k in kids)
            # the two desks share what they have together; a third cell keeps its own part
            weights = [both * (a if k is kids[0] else b) if k in kids else k.size(node.kind) * (a + b)
                       for k in node.kids]
        sizes = share((w if node.kind == "h" else h) - len(node.kids) + 1, weights,
                      [_least(k, node.kind) for k in node.kids])
        if sizes is None:
            raise ValueError("no room")
        out = []
        for kid, size in zip(node.kids, sizes):
            out.append(cell(kid, size, h, x, y) if node.kind == "h" else cell(kid, w, size, x, y))
            x, y = (x + size + 1, y) if node.kind == "h" else (x, y + size + 1)
        return "%s%s%s%s" % (head, "{" if node.kind == "h" else "[", ",".join(out), "}" if node.kind == "h" else "]")
    try:
        return checksum(cell(tree, width, height, 0, 0))
    except ValueError:
        return None


# ---------------------------------------------------------------- one window over time

FIELDS = ("#{window_id}", "#{window_width}", "#{window_height}", "#{window_zoomed_flag}", "#{%s}" % HUMAN,
          "#{%s}" % OTHER, "#{%s}" % RESIZED, "#{%s}" % ROOM)
LOOK = " ".join("#{?%s,%s,-}" % (f[2:-1], f) if "@" in f else f for f in FIELDS) + " #{window_layout}"


class Look(object):
    def __init__(self, row):
        self.window, w, h, zoom, self.human, self.other, self.resized, room, layout = row.split(" ", 8)
        self.width, self.height = int(w), int(h)
        self.zoomed, self.room = zoom == "1", room != "-"
        self.layout = plain_layout(layout)
        self.tree = parse(layout)
        self.shape = self.tree.shape() if self.tree else None


class Tracker(object):
    """Tells who changed a window's layout between two looks."""

    def __init__(self):
        self.seen = self.was = None
        self.armed = False  # a person's drag is under way: it counts once at its start, then only moves the layout

    def step(self, now):
        """first, zoomed, shape (panes came or went), resized, same, human or kit."""
        if now.zoomed:  # the look before the zoom stays, so what happened meanwhile is seen after it
            return "zoomed"
        self.was, self.seen = self.seen, now
        was = self.was
        if was is None:
            return "first"
        if now.shape != was.shape:
            self.armed = False
            return "shape"
        if (now.width, now.height, now.resized) != (was.width, was.height, was.resized):
            self.armed = False
            return "resized"
        if now.other != was.other:
            self.armed = False
        elif now.human != was.human:
            self.armed = True
        if now.layout == was.layout:
            return "same"
        return "human" if self.armed else "kit"


class Keeper(object):
    """Keeps the splits of the desk windows, all but SKIP (deskA while the adaptive layout runs it)."""

    def __init__(self, target):
        self.target = target
        self.windows = {}  # id -> [tracker, the layout to scale from, what was set last, a fix is due]
        self.stamp = None

    def rows(self):
        looks, names = {}, {}
        for row in fleet_rows.split(tm("list-panes", "-s", "-t", self.target, "-F", "#{pane_id} #{@fleet-desk} |" + LOOK)):
            head, _, look = row.partition("|")
            pane, _, desk = head.strip().partition(" ")
            window = look.partition(" ")[0]
            looks.setdefault(window, look)
            names.setdefault(window, {})[pane] = desk.strip().upper()
        return {w: (Look(look), names[w]) for w, look in looks.items()
                if len(names[w]) > 1 and set(names[w].values()) & set(ORDER)}

    def due(self):
        """A fix still has to be made: tmux refused it, or the size never stayed put for long enough."""
        return any(mine[3] for mine in self.windows.values())

    def run(self, apply, skip=None):
        """One pass. APPLY(look, layout) sets a layout. True while a resize has not settled: look again soon."""
        on, ratios = load()
        if not on:
            return False
        stamp_now = stamp()
        fresh, self.stamp = stamp_now != self.stamp, stamp_now
        found, busy = self.rows(), False
        for gone in set(self.windows) - set(found):
            del self.windows[gone]
        for window, (now, names) in found.items():
            if window == skip:
                self.windows.pop(window, None)
                continue
            if now.room or now.tree is None:
                continue
            mine = self.windows.setdefault(window, [Tracker(), None, None, False])
            event = mine[0].step(now)
            if event == "zoomed":
                mine[3] = mine[3] or fresh
                continue
            if event == "resized":
                mine[3] = busy = True  # once the size stays put, one fix for the whole burst
                continue
            if event == "human":
                moved = learned(mine[0].was.tree, now.tree, names)
                mine[1] = now.tree
                if moved:
                    ratios.update(moved)
                    save(on, ratios)
                    self.stamp = stamp()
                continue
            if event in ("first", "shape") or (event == "kit" and now.layout != mine[2]):
                mine[1], mine[3] = now.tree, True
            if not (mine[3] or fresh):
                continue
            mine[3] = False
            layout = fit(mine[1], now.width, now.height, names, ratios)
            if layout and layout != now.layout:
                mine[2] = layout
                mine[3] = not apply(now, layout)
        return busy


# ---------------------------------------------------------------- the watcher of a fleet with the adaptive layout off

def watch(target, server_pid):
    import fleet_desk_layout as dl

    def apply(now, layout):
        snapshot, _, _ = dl.focus_snapshot(target)
        return dl.batch([["select-layout", "-t", now.window, layout]], target, snapshot, {now.window},
                        (now.window, now.width, now.height))

    state = owner.state_dir()
    with open(os.path.join(state, LOCK), "a") as alone:
        try:
            fcntl.flock(alone, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        keeper, wait, fast, outage = Keeper(target), POLL, 0, False
        while True:
            time.sleep(wait)
            wait = POLL
            with open(os.path.join(state, LAYOUT_LOCK), "a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held while the wake box grows a pane
                except BlockingIOError:
                    continue
                try:
                    try:
                        pid, _, layout_on = tm("display-message", "-p", "-t", target + ":",
                                               "#{pid}/#{%s}" % dl.ENABLED).partition("/")
                    except subprocess.CalledProcessError:
                        return  # the session or its server is gone
                    if pid != str(server_pid) or layout_on == "1" or not load()[0]:
                        return
                    fast = fast + 1 if keeper.run(apply) and fast < SETTLE_MAX else 0
                    if fast:
                        wait = SETTLE
                    outage = False
                except (OSError, ValueError, subprocess.SubprocessError) as err:
                    if not outage:
                        note("divider: " + (getattr(err, "stderr", None) or str(err)).strip())
                    outage, wait = True, 2


def ensure(target):
    """Start the watcher when nothing else keeps the split: the switch on, the adaptive layout off, none running."""
    import fleet_desk_layout as dl
    if not load()[0]:
        return
    install_hooks()
    if dl.option(target, dl.ENABLED) == "1":
        return
    with open(os.path.join(owner.state_dir(), LOCK), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
    dl.start_script(target, os.path.abspath(__file__), "watch")


def status():
    on, ratios = load()
    lines = ["divider: %s" % ("kept over a resize" if on else "off (fleet desks layout divider on)")]
    for name, (a, b) in sorted(ratios.items()):
        lines.append("  %s %d%% / %d%%" % (name, round(100 * a / (a + b)), 100 - round(100 * a / (a + b))))
    if on and not ratios:
        lines.append("  nothing moved by hand yet")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("action", choices=("watch",))
    parser.add_argument("target")
    parser.add_argument("server", type=int)
    args = parser.parse_args()
    try:
        logging.basicConfig(filename=os.path.join(owner.state_dir(), "desk-layout.log"), format="%(asctime)s %(message)s")
    except OSError:
        logging.disable(logging.CRITICAL)
    watch(args.target, args.server)
    return 0


if __name__ == "__main__":
    sys.exit(main())
