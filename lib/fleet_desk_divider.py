"""The divider between desk panes stays where the human put it (issue #1233). Python 3.9+ stdlib only.

tmux shares a window's size change equally between the panes side by side, not in proportion, so every zoom of the
terminal and every switch to a terminal of another size moved the divider. A watcher puts the split back after a resize:
the adaptive layout's own (lib/fleet_desk_layout.py) for deskA, and `Keeper` here for every other desk window and for a
fleet with that layout off.

Ratios live in desk-divider.json in the fleet state dir, as the two sizes the human left ([70, 105]), and are written
only for a move a person made. A restored or clamped size is never written back, so nothing drifts by rounding.

Who moved it: tmux hooks at array index HOOK_INDEX only write window options. HUMAN goes up for a mouse drag (resize-pane
-M, which does nothing without a mouse event) and for a resize key: no -t, and a client in the prefix table (tmux's own
C-arrow and M-arrow keys repeat, so they stay in it). DRAG is the layout a drag began with. OTHER goes up for any other
resize-pane, a select-layout and a split-window, RESIZED for a window resize, and OWN is the layout the kit set last
(own_mark). With the hooks hidden or gone nothing is learned; the split is still put back."""
import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_pane_owner as owner  # noqa: E402
import fleet_rows  # noqa: E402
from fleet_tmux_layout import checksum, plain_layout  # noqa: E402

FILE = "desk-divider.json"
LOCK, LAYOUT_LOCK = "desk-divider.watch.lock", "desk-layout.lock"
HOOK_INDEX = 1233
HUMAN, OTHER, RESIZED = "@fleet-divider-human", "@fleet-divider-other", "@fleet-divider-resized"
DRAG, OWN = "@fleet-divider-drag", "@fleet-divider-own"
HOOKS_SET = "@fleet-divider-hooks"
WATCH_CODE = "@fleet-divider-watch-code"
ROOM = "@fleet-wake-room"  # lib/fleet_wake_box.py: a pane is grown for a moment
MIN_COLS, MIN_ROWS = 20, 6  # a pane keeps at least this much while the window has room for it
DESK_COLS = {"DECIDE": 40}
GRAB = 2  # seconds to wait for the first move of a divider somebody has just taken hold of
HAND = 10  # seconds a hand may rest on the divider; tmux does not say when the button goes up
ROOM_MAX = 120  # a ROOM mark older than this was left by a process that died
try:  # seconds between two looks; the setting is for tests
    POLL = min(2, max(.1, float(os.environ.get("FLEET_DIVIDER_POLL") or .5)))
except ValueError:
    POLL = .5
SETTLE, SETTLE_MAX = .1, 20
TRIES = 5  # how often a split tmux refuses is tried, until the window has a new size or a person moves a divider
COLUMNS, COLUMN = "ROUTE|DECIDE", "AUTH/ROUTE"
HALF = {COLUMNS: [1, 1], "WATCH|LEARN": [1, 1], COLUMN: [2, 3]}  # what `reset` puts in place
# The desk a column or row is named after: the first of these in it.
ORDER = ("DECIDE", "ROUTE", "WATCH", "LEARN", "LISTEN", "BROWSE", "OUTBOX", "INBOX", "AUTH")


def _count(name):
    return "set-option -w -F %s '#{e|+:#{?%s,#{%s},0},1}'" % (name, name, name)


_KEY = "#{&&:#{client_prefix},#{&&:#{==:#{hook_flag_t},},#{||:#{||:%s},#{||:%s}}}}" % (
    "#{?hook_flag_L,1,0},#{?hook_flag_R,1,0}", "#{?hook_flag_U,1,0},#{?hook_flag_D,1,0}")
_HAND = "%s ; set-option -w -F %s '#{?hook_flag_M,#{%s}:#{window_layout},}'" % (_count(HUMAN), DRAG, RESIZED)
HOOKS = (
    ("after-resize-pane", 'if-shell -F \'#{||:#{?hook_flag_M,1,0},%s}\' "%s" "if-shell -F \'#{?hook_flag_Z,0,1}\' \\"%s\\""' % (
        _KEY, _HAND, _count(OTHER))),
    ("after-select-layout", _count(OTHER)),
    ("after-split-window", _count(OTHER)),
    ("window-resized", _count(RESIZED)),
)


def own_mark(window):
    """The command right after a select-layout of the kit's own: whose the last OTHER was, and the layout it gave."""
    return ["set-option", "-w", "-F", "-t", window, OWN, "#{%s}:#{window_layout}" % OTHER]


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


def _pair(value):
    try:
        a, b = value
        a, b = int(a), int(b)
        return [a, b] if 0 < a < 10 ** 6 and 0 < b < 10 ** 6 else None
    except (ValueError, TypeError, OverflowError):
        return None


def load():
    """(on, {key: [a, b]}). A missing or unreadable file is on with nothing remembered; a bad ratio is left out."""
    try:
        with open(path()) as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return True, {}
    ratios = data.get("ratios") if isinstance(data.get("ratios"), dict) else {}
    return data.get("keep") != "off", {k: _pair(v) for k, v in ratios.items() if _pair(v)}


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
    # the first cell too: a border below the second one (the browser pane under ROUTE) is another divider
    return {k: v for k, v in after.items() if k in before and before[k][0] != v[0] and before[k][1] != v[1]
            and (only is None or k in only)}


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


def _least(node, kind, names):
    if node.kind == "p":
        return DESK_COLS.get(names.get(node.pane), MIN_COLS) if kind == "h" else MIN_ROWS
    lows = [_least(k, kind, names) for k in node.kids]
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
                      [_least(k, node.kind, names) for k in node.kids])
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

FIELDS = ("#{window_id}", "#{window_width}", "#{window_height}", "#{window_zoomed_flag}",
          *("#{%s}" % o for o in (HUMAN, OTHER, RESIZED, ROOM, DRAG, OWN)))
LOOK = "|".join((*FIELDS, "#{window_layout}"))


def _number(text):
    return int(text) if text.isdigit() else 0


class Look(object):
    def __init__(self, row):
        self.window, w, h, zoom, human, other, resized, room, drag, own, layout = row.split("|", 10)
        self.width, self.height = int(w), int(h)
        self.human, self.other, self.resized = _number(human), _number(other), _number(resized)
        self.zoomed, self.room = zoom == "1", bool(room)
        self.drag_resized, _, drag = drag.partition(":")
        self.drag = plain_layout(drag) if drag else None
        self.own_other, _, own = own.partition(":")
        self.own = plain_layout(own) if own else None
        self.sum = layout[:4]
        self.layout = plain_layout(layout)
        self.tree = parse(layout)
        self.shape = self.tree.shape() if self.tree else None

    def still(self):
        """A tmux condition: nobody moved a divider of this window since this look."""
        same = "#{==:#{?%s,#{%s},0},%d}" % (HUMAN, HUMAN, self.human)
        if re.match(r"[0-9a-f]{4}$", self.sum):
            same = "#{&&:%s,#{==:#{=4:window_layout},%s}}" % (same, self.sum)
        return same


class Tracker(object):
    """Tells who changed a window's layout between two looks."""

    def __init__(self):
        self.seen = None
        self.base = None  # the tree a person moved a divider in, after a "human" step
        self.hand = None  # when a person last moved it: a drag counts once at its start, then only moves the layout
        self.grab = None  # when a person took hold of it, until it moves

    def step(self, now):
        """first, zoomed, shape (panes came or went), resized, same, held (a hand on the divider, no move yet), human or
        kit (anyone but a person)."""
        if now.zoomed:  # the look before the zoom stays, so what happened meanwhile is seen after it
            return "zoomed"
        was, self.seen = self.seen, now
        if was is None:
            return "first"
        if now.shape != was.shape:
            self.hand = self.grab = None
            return "shape"
        began, at = now.human != was.human, time.monotonic()
        ours = now.other == was.other + 1 and now.own_other == str(now.other) and now.own is not None
        foreign = now.other != was.other and not ours
        if began:
            self.hand = self.grab = at
        elif foreign or (self.hand is not None and at - self.hand > HAND):
            self.hand = None
        if (now.width, now.height, now.resized) != (was.width, was.height, was.resized):
            if not (began and now.drag and now.drag_resized == str(now.resized)) or now.other != was.other:
                if now.drag_resized != str(now.resized):
                    self.grab = None
                return "resized"
            base = now.drag  # the drag began after the last resize
        elif foreign:
            return "kit"
        else:
            base = now.own if ours else was.layout
        if now.layout == base:  # a fix now would pull the divider out of the hand
            return "held" if self.grab is not None and at - self.grab < GRAB else "same"
        self.grab = None
        if self.hand is None:
            return "kit"
        self.hand, self.base = at, parse(base)
        return "human" if self.base and self.base.shape() == now.shape else "kit"


def gave_up(window, why):
    """The one log line of a split that tmux keeps refusing."""
    note("divider: the split of %s did not go through %d times (%s); tried again after a new window size or a move by hand"
         % (window, TRIES, (getattr(why, "stderr", None) or str(why)).strip()))


class Keeper(object):
    """Keeps the splits of the desk windows."""

    def __init__(self, target):
        self.target = target
        # id -> [tracker, the layout to scale from, what was set last, a fix is due, the desks' names, fixes refused]
        self.windows = {}
        self.stamp = None
        self.rooms = {}  # id -> when its ROOM mark was first seen

    def rows(self):
        looks, names = {}, {}
        for row in fleet_rows.split(tm("list-panes", "-s", "-t", self.target, "-F", "#{pane_id} #{@fleet-desk} |" + LOOK)):
            head, _, look = row.partition("|")
            pane, _, desk = head.strip().partition(" ")
            window = look.partition("|")[0]
            looks.setdefault(window, look)
            names.setdefault(window, {})[pane] = desk.strip().upper()
        return {w: (Look(look), names[w]) for w, look in looks.items()
                if len(names[w]) > 1 and set(names[w].values()) & set(ORDER)}

    def due(self):
        """A fix still has to be made: tmux refused it fewer than TRIES times, or the size never stayed put for long
        enough."""
        return any(mine[3] for mine in self.windows.values())

    def run(self, apply, skip=()):
        """One pass over every window but one with a desk of SKIP in it (the adaptive layout runs deskA). APPLY(look,
        layout) sets a layout. True while a resize has not settled: look again soon."""
        on, ratios = load()
        if not on:
            return False
        stamp_now = stamp()
        found, busy = self.rows(), False
        for gone in set(self.windows) - set(found):
            del self.windows[gone]
        if stamp_now != self.stamp:  # other ratios: every window is due until its own fix is made
            self.stamp = stamp_now
            for mine in self.windows.values():
                mine[3], mine[5] = True, 0
        for window, (now, names) in found.items():
            if set(names.values()) & set(skip):
                self.windows.pop(window, None)
                continue
            since = self.rooms.setdefault(window, time.monotonic()) if now.room else self.rooms.pop(window, None)
            if now.tree is None or now.room and time.monotonic() - since < ROOM_MAX:
                continue
            mine = self.windows.setdefault(window, [Tracker(), None, None, False, names, 0])
            if mine[4] != names:  # desks up names a pane only after its launch: only now is its ratio known
                mine[3], mine[4], mine[5] = True, names, 0
            was = mine[0].seen
            event = mine[0].step(now)
            if event == "zoomed":
                continue
            if event in ("resized", "human", "shape") or was and was.resized != now.resized:  # "held" can hide a resize
                mine[5] = 0  # another size, a person's move or other panes: no longer the split tmux refused
            if event == "held":
                mine[3] = True  # the window may have a new size since the last look
                continue
            if event == "resized":
                mine[3] = busy = True  # once the size stays put, one fix for the whole burst
                continue
            if event == "human":
                moved = learned(mine[0].base, now.tree, names)
                mine[1], mine[3] = now.tree, True  # a floor is kept once the hand rests
                if moved:
                    ratios.update(moved)
                    save(on, ratios)
                    self.stamp = stamp()
                continue
            if event in ("first", "shape") or (event == "kit" and now.layout != mine[2]):
                mine[1], mine[3] = now.tree, True
            if mine[5] >= TRIES:
                mine[3] = False
            if not mine[3]:
                continue
            layout = fit(mine[1], now.width, now.height, names, ratios)
            if layout and layout != now.layout:
                mine[2] = layout
                why = "the window or the focus kept changing"
                try:
                    mine[3] = not apply(now, layout)
                except (OSError, ValueError, subprocess.SubprocessError) as err:  # still due; the other windows go on
                    why = err
                mine[5] = mine[5] + 1 if mine[3] else 0
                if mine[5] >= TRIES:
                    mine[3] = False
                    gave_up(window, why)
            else:
                mine[3] = False
        return busy


# ---------------------------------------------------------------- the watcher of a fleet with the adaptive layout off

def watch(target, server_pid):
    import fleet_desk_layout as dl
    state = owner.state_dir()
    with open(os.path.join(state, LOCK), "a") as alone:
        try:
            fcntl.flock(alone, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        code = dl.option(target, WATCH_CODE)
        keeper, wait, fast, outage = Keeper(target), POLL, 0, False
        while True:
            time.sleep(wait)
            wait = POLL
            try:  # before the layout lock: who replaces this watcher holds it
                pid, layout_on, now_code = tm("display-message", "-p", "-t", target + ":", "#{pid}/#{%s}/#{%s}" % (
                    dl.ENABLED, WATCH_CODE)).split("/")
            except subprocess.CalledProcessError:
                return  # the session or its server is gone
            except (OSError, ValueError, subprocess.SubprocessError):
                wait = 2
                continue
            if pid != str(server_pid) or layout_on == "1" or now_code != code or not load()[0]:
                return
            with open(os.path.join(state, LAYOUT_LOCK), "a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held while the wake box grows a pane
                except BlockingIOError:
                    continue
                try:
                    fast = fast + 1 if keeper.run(lambda now, layout: dl.set_split(target, now, layout)) \
                        and fast < SETTLE_MAX else 0
                    if fast:
                        wait = SETTLE
                    outage = False
                except (OSError, ValueError, subprocess.SubprocessError) as err:
                    if not outage:
                        note("divider: " + (getattr(err, "stderr", None) or str(err)).strip())
                    outage, wait = True, 2


def ensure(target):
    """Start the watcher when nothing else keeps the split: the switch on, the adaptive layout off, none running. One with
    older code ends by itself once WATCH_CODE changes. False when it did not, so no new one could start."""
    import fleet_desk_layout as dl
    if not load()[0]:
        return True
    install_hooks()
    if dl.option(target, dl.ENABLED) == "1":
        return True
    code = dl.watch_code()
    if dl.option(target, WATCH_CODE) != code:
        tm("set-option", "-t", target, WATCH_CODE, code)
        end = time.monotonic() + 5
        while running():
            if time.monotonic() > end:
                tm("set-option", "-u", "-t", target, WATCH_CODE)  # the next ensure tries again
                note("divider: the old watcher did not end")
                return False
            time.sleep(.05)
    if not running():
        dl.start_script(target, os.path.abspath(__file__), "watch")
    return True


def restart(target):
    """fleet watchers restart: the watcher of a fleet with the adaptive layout off ends, and a new one starts."""
    tm("set-option", "-t", target, WATCH_CODE, "restart")
    end = time.monotonic() + 5
    while running():
        if time.monotonic() > end:
            return False
        time.sleep(.05)
    return ensure(target)


def running():
    with open(os.path.join(owner.state_dir(), LOCK), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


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
