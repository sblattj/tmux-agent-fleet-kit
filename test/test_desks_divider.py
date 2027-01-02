#!/usr/bin/env python3
"""The divider between desk panes stays where the human put it (issue #1233), on private tmux servers with real pty
clients, mouse drags and keys included.

    python3 test/test_desks_divider.py                 # every test
    DIVIDER_FAULT=learn-any python3 test/...           # a planted fault (see FAULTS): the named tests must fail
"""
import fcntl
import json
import os
import pty
import random
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
T = os.path.realpath(tempfile.mkdtemp(prefix="divider."))
for name in [n for n in os.environ if n.startswith("FLEET_")] + ["TMUX", "TMUX_PANE"]:
    os.environ.pop(name, None)
os.environ.update({"FLEET_STATE": T + "/state", "FLEET_CONFIG_DIR": T + "/config", "HOME": T + "/home",
                   "FLEET_TMUX_SOCKET": "divider-%d" % os.getpid(), "FLEET_TMUX_SESSION": "dvd"})
for name in ("state", "config", "home"):
    os.makedirs(os.path.join(T, name))
# a planted fault changes a copy of lib, never the tree
LIB = os.path.join(ROOT, "lib")
FAULTS = {
    "learn-any": ("fleet_desk_divider.py", "        if self.hand is None:\n            return", "        if False:\n            return",
                  "foreign = now.other != was.other and not ours", "foreign = False"),
    "drag-lost": ("fleet_desk_divider.py", "if not (began and now.drag and now.drag_resized == str(now.resized)) or", "if True or"),
    "own-disarms": ("fleet_desk_divider.py", "foreign = now.other != was.other and not ours", "foreign = now.other != was.other"),
    "only-deska": ("fleet_desk_layout.py", 'matching_loop("W", DIVIDED_WINDOW,', 'matching_loop("W", DESK_WINDOW,'),
    "no-room-mark": ("fleet_account_dialog.py", '"@fleet-wake-room", "1"', '"@nothing", "1"'),
    "write-back": ("fleet_desk_divider.py", "mine[2] = layout\n", "mine[2] = layout\n                mine[1] = parse(layout)\n"),
    # three things keep a burst to one fix: the wait for the size to settle, batch()'s check of the window's size, and
    # reconcile()'s check that the window is still the one the watcher looked at
    "no-settle": ("fleet_desk_layout.py", "                        if settling:\n", "                        if False:\n",
                  "def batch(commands, target, snapshot, windows, geometry=None):\n",
                  "def batch(commands, target, snapshot, windows, geometry=None):\n    geometry = None\n",
                  "        if seen and not zoomed and", "        if False and"),
    "no-drag": ("fleet_desk_layout.py", 'if event == "human" and', 'if False and'),
    "endless-retry": ("fleet_desk_divider.py", "TRIES = 5 ", "TRIES = 10 ** 9 "),
    "no-hold": ("fleet_desk_divider.py", "GRAB = 2 ", "GRAB = 0 "),
    "keep-80": ("fleet_desk_layout.py", "if ratios is not None and width >= columns:", "if False:"),
}
fault = os.environ.get("DIVIDER_FAULT")
if fault:
    shutil.copytree(LIB, T + "/kit/lib")
    os.symlink(os.path.join(ROOT, "bin"), T + "/kit/bin")
    LIB = T + "/kit/lib"
    name, *changes = FAULTS[fault]
    with open(os.path.join(LIB, name)) as f:
        text = f.read()
    for old, new in zip(changes[::2], changes[1::2]):
        assert text.count(old) == 1, "the planted fault no longer fits: " + fault
        text = text.replace(old, new)
    with open(os.path.join(LIB, name), "w") as f:
        f.write(text)
sys.path.insert(0, LIB)
import fleet_desk_divider as dv  # noqa: E402
import fleet_desk_layout as dl  # noqa: E402
import fleet_info_pane_send as ips  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux  # noqa: E402

SOCKET = os.environ["FLEET_TMUX_SOCKET"]
LIVE_SIZES = [(80, 24), (86, 29), (107, 34), (176, 56)]  # terminals one person really attaches from
unittest.addModuleCleanup(shutil.rmtree, T, True)


def tm(*args, check=True):
    got = subprocess.run(["tmux", "-L", SOCKET, "-f", "/dev/null", *args], capture_output=True, text=True, timeout=20)
    if check and got.returncode:
        raise AssertionError("tmux %s: %s" % (args, got.stderr))
    return got.stdout.strip()


def until(what, probe, secs=15):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if probe():
            return
        time.sleep(.05)
    raise AssertionError("not within %ss: %s (%s)" % (secs, what, tm("list-panes", "-s", "-t", "dvd", "-F",
                                                                     "#{pane_id} #{@fleet-desk} #{window_layout}")))


class Client:
    def __init__(self, width, height):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ["TERM"] = "xterm-256color"
            os.execvp("tmux", ["tmux", "-L", SOCKET, "attach-session", "-t", "dvd"])
        self.size(width, height)
        threading.Thread(target=self.drain, daemon=True).start()
        until("client attached", lambda: str(self.pid) in tm("list-clients", "-F", "#{client_pid}").split())

    def drain(self):
        try:
            while os.read(self.fd, 65536):
                pass
        except OSError:
            pass

    def size(self, width, height):
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))

    def send(self, data):
        os.write(self.fd, data)

    def press(self, x, y):
        self.send(b"\x1b[<0;%d;%dM" % (x, y))

    def move(self, x, y):
        self.send(b"\x1b[<32;%d;%dM" % (x, y))

    def release(self, x, y):
        self.send(b"\x1b[<0;%d;%dm" % (x, y))

    def close(self):
        os.kill(self.pid, signal.SIGKILL)
        os.waitpid(self.pid, 0)
        os.close(self.fd)


def real_time(test):
    """A test of what happens between two looks of the watcher: it looks as often as it really does."""
    test.real_time = True
    return test


class Base(unittest.TestCase):
    """Desk panes that run sleep, tagged as desks up tags them. The watcher looks three times as often as it really does,
    so a wait for it is short, but for the tests marked real_time."""
    adaptive = True

    def setUp(self):
        shutil.rmtree(os.environ["FLEET_STATE"], ignore_errors=True)
        os.makedirs(os.environ["FLEET_STATE"])
        slow = hasattr(getattr(self, self._testMethodName), "real_time")
        self.quiet = 1.3 if slow else .8
        poll = mock.patch.dict(os.environ, FLEET_DIVIDER_POLL="0.5" if slow else "0.15")
        poll.start()
        self.addCleanup(poll.stop)
        guard_own_tmux(SOCKET, dirs=[T])  # a run that is killed leaves no server
        self.addCleanup(self.stop)
        self.clients = []
        self.make()

    def make(self):
        tm("new-session", "-d", "-s", "dvd", "-n", "deskA", "-x", "177", "-y", "51",
           self.script("ROUTE"))
        tm("set-option", "-g", "mouse", "on")
        tm("set-option", "-g", "status", "off")
        self.route = tm("display-message", "-p", "-t", "dvd:", "#{pane_id}")
        self.decide = tm("split-window", "-d", "-h", "-P", "-F", "#{pane_id}", "-l", "126", "-t", self.route,
                         self.script("DECIDE"))
        self.auth = tm("split-window", "-d", "-v", "-b", "-l", "20", "-P", "-F", "#{pane_id}", "-t", self.route,
                       self.script("AUTH"))
        for pane, desk in ((self.route, "route"), (self.decide, "decide"), (self.auth, "auth")):
            tm("set-option", "-p", "-t", pane, "@fleet-desk", desk)
        self.window = tm("display-message", "-p", "-t", self.decide, "#{window_id}")
        self.target = tm("display-message", "-p", "-t", "dvd:", "#{session_id}")
        self.roster()
        if self.adaptive:
            self.assertEqual({"ROUTE", "DECIDE", "AUTH"}, set(dl.live_desks()))
            self.cli("enable")
        else:
            self.cli("divider", "ensure")
        until("a watcher runs", self.watching)
        self.rest()

    def script(self, name):
        """A desk's pane is known by its launch script (lib/fleet_pane_owner.py)."""
        os.makedirs(os.environ["FLEET_STATE"] + "/launch", exist_ok=True)
        path = "%s/launch/%s.sh" % (os.environ["FLEET_STATE"], name)
        with open(path, "w") as f:
            f.write("exec cat\n")
        return "bash " + path

    def roster(self):
        rows = {}
        for pane, desk in ((self.route, "ROUTE"), (self.decide, "DECIDE"), (self.auth, "AUTH")):
            pid = tm("display-message", "-p", "-t", pane, "#{pane_pid}")
            rows[desk] = {"pane": pane, "pid": int(pid), "panePid": int(pid), "role": desk.lower()}
        with open(os.environ["FLEET_STATE"] + "/roster.json", "w") as f:
            json.dump(rows, f)

    def cli(self, *args):
        got = subprocess.run([sys.executable, os.path.join(LIB, "fleet_desk_layout.py"), *args], capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(0, got.returncode, got.stderr)
        return got.stdout

    def holder(self):
        rows = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout.splitlines()
        script = "fleet_desk_layout.py watch" if self.adaptive else "fleet_desk_divider.py watch"
        return [int(r.split()[0]) for r in rows if script in r and "env " not in r
                and r.endswith(" " + tm("display-message", "-p", "-t", self.target, "#{pid}"))]

    def watching(self):
        name = dl.WATCH_LOCK if self.adaptive else dv.LOCK
        with open(os.path.join(os.environ["FLEET_STATE"], name), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def stop(self):
        if os.environ.get("DIVIDER_LOG") and os.path.exists(os.environ["FLEET_STATE"] + "/desk-layout.log"):
            with open(os.environ["FLEET_STATE"] + "/desk-layout.log") as f:
                sys.stderr.write(f.read())
            sys.stderr.write(tm("list-panes", "-s", "-F", "#{window_name} #{pane_id} #{@fleet-desk} #{window_layout}", check=False) + "\n")
        for client in self.clients:
            client.close()
        kill_own_tmux(SOCKET)
        until_gone = time.monotonic() + 10
        while (self.adaptive is not None and self.watching()) and time.monotonic() < until_gone:
            time.sleep(.05)

    def attach(self, width, height):
        tm("set-option", "-wu", "-t", self.window, "window-size")  # resize-window sets it to manual on the window
        client = Client(width, height)
        self.clients.append(client)
        return client

    def width(self, pane=None):
        return int(tm("display-message", "-p", "-t", pane or self.route, "#{pane_width}"))

    def height(self, pane):
        return int(tm("display-message", "-p", "-t", pane, "#{pane_height}"))

    def window_height(self):
        return int(tm("display-message", "-p", "-t", self.window, "#{window_height}"))

    def columns(self):
        return int(tm("display-message", "-p", "-t", self.window, "#{window_width}"))

    def resize(self, width, height=50):
        tm("resize-window", "-t", self.window, "-x", str(width), "-y", str(height))

    def remembered(self):
        return dv.load()[1]

    def rest(self, quiet=None):
        """Wait until the layout has been the same for longer than two looks of the watcher."""
        quiet = quiet or self.quiet
        last, since, end = None, time.monotonic(), time.monotonic() + 20
        while time.monotonic() < end:
            now = tm("display-message", "-p", "-t", self.window, "#{window_layout}") + dv.stamp()
            if now != last:
                last, since = now, time.monotonic()
            elif time.monotonic() - since > quiet:
                return
            time.sleep(.05)
        raise AssertionError("the layout never came to rest")

    def drag(self, client, to, pause=.02, hold=0):
        """Drag the divider right of ROUTE's column until it is TO columns wide."""
        x = self.width() + 1  # the border's column, counted from 1
        y = tm("display-message", "-p", "-t", self.decide, "#{pane_height}")
        y = int(y) - 2
        client.press(x, y)
        time.sleep(.1)
        step = 1 if to + 1 > x else -1
        for at in range(x + step, to + 1 + step, step):
            client.move(at, y)
            time.sleep(pause)
        time.sleep(hold)
        client.release(to + 1, y)

    def near(self, want, got, what=""):
        self.assertLessEqual(abs(want - got), 1, "%s: wanted %s within one column, got %s" % (what, want, got))


class Adaptive(Base):
    def test_half_and_half_with_nothing_remembered(self):
        for width in (176, 107, 101, 140, 107):
            self.resize(width)
            self.rest()
            self.near((width - 1) / 2, self.width(), width)
        self.assertEqual({}, self.remembered())

    def test_a_drag_stays_and_holds_over_ten_sizes(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        self.assertEqual(105, self.width(), "the watcher put a drag back")
        want = {dv.COLUMNS: [105, 70]}
        self.assertEqual(want, self.remembered())
        for width in (107, 176, 120, 101, 250, 133, 107, 199, 111, 176):
            client.size(width, 50)
            until("size %d" % width, lambda: self.columns() == width)
            self.rest()
            self.near((width - 1) * .6, self.width(), width)
        self.assertEqual(105, self.width(), "drifted by rounding")
        self.assertEqual(want, self.remembered())

    @real_time
    def test_ten_sizes_in_a_row_with_no_wait(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 60)
        self.rest()
        want = self.remembered()
        self.assertEqual({dv.COLUMNS: [60, 115]}, want)
        for _ in range(3):
            for width in (107, 176, 120, 90, 250, 133, 60, 199, 111, 176):
                client.size(width, 50)
                time.sleep(.03)
        until("the last size", lambda: self.columns() == 176)
        self.rest()
        self.assertEqual(60, self.width())
        self.assertEqual(want, self.remembered())

    @real_time
    def test_live_sizes_in_random_order_two_clients_taking_turns(self):
        one, two = self.attach(176, 56), self.attach(107, 34)
        one.send(b"x")
        until("the big client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(one, 100)
        self.rest()
        want = self.remembered()
        self.assertEqual({dv.COLUMNS: [100, 75]}, want)
        rng = random.Random(1233)
        sizes = LIVE_SIZES * 3
        rng.shuffle(sizes)
        for n, (width, height) in enumerate(sizes):
            client = (one, two)[n % 2]
            client.size(width, height)
            client.send(b"x")  # the latest client is the one that typed last
            until("size %d" % width, lambda: self.columns() == width)
            if rng.random() < .5:
                continue
            self.rest()
            if width < 101:
                self.assertEqual((width, 1), (self.width(), self.height(self.route)), "the narrow view is as before")
            else:
                self.near((width - 1) * 100 / 175, self.width(), width)
        for client, size in ((one, (176, 56)), (two, (107, 34))) * 6:  # faster than the watcher looks
            client.size(*size)
            client.send(b"x")
            time.sleep(.1)
        one.send(b"x")
        until("the big client's size", lambda: self.columns() == 176)
        self.rest()
        self.assertEqual(100, self.width())
        self.assertEqual(want, self.remembered())

    def test_the_last_of_two_drags_wins(self):
        one, two = self.attach(176, 50), self.attach(120, 50)
        one.send(b"x")
        until("one's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(one, 100)
        self.rest()
        two.send(b"x")
        until("two's size", lambda: self.columns() == 120)
        self.rest()
        self.near(119 * 100 / 175, self.width())
        self.drag(two, 40)
        self.rest()
        self.assertEqual({dv.COLUMNS: [40, 79]}, self.remembered())
        one.send(b"x")
        until("one's size", lambda: self.columns() == 176)
        self.rest()
        self.near(175 * 40 / 119, self.width())

    @real_time
    def test_a_slow_drag_is_not_fought(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 120, pause=.06, hold=1.5)
        self.assertEqual(120, self.width(), "snapped back while the button was down")
        self.rest()
        self.assertEqual(120, self.width())
        self.assertEqual({dv.COLUMNS: [120, 55]}, self.remembered())

    def test_past_the_floors(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 165)
        self.rest()
        self.assertEqual(40, self.width(self.decide), "DECIDE keeps 40 columns")
        self.drag(client, 90)
        self.rest()
        self.assertEqual(90, self.width())

    def test_resize_keys_count(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        start = self.width()
        client.send(b"\x02")
        for _ in range(4):
            time.sleep(.05)
            client.send(b"\x1b[1;5D")  # C-Left repeats in the prefix table
        self.rest()
        self.assertEqual(start - 4, self.width())
        self.assertEqual({dv.COLUMNS: [start - 4, 175 - start + 4]}, self.remembered())

    def test_only_a_person_changes_it(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        want = self.remembered()

        def lane():
            tm("resize-pane", "-t", self.route, "-L", "9")

        def zoom():
            tm("resize-pane", "-Z", "-t", self.decide)
            self.rest()
            client.size(120, 50)
            until("size", lambda: self.columns() == 120)
            self.rest()
            self.assertEqual("1", tm("display-message", "-p", "-t", self.window, "#{window_zoomed_flag}"))
            client.size(176, 50)
            until("size", lambda: self.columns() == 176)
            tm("resize-pane", "-Z", "-t", self.decide)

        def repair():
            tm("select-layout", "-t", self.window, "even-horizontal")

        def wake_box():
            self.grow_and_put_back(self.route)

        def comes_and_goes():
            self.cli("show", "AUTH")
            self.rest()
            self.assertEqual(self.window, tm("display-message", "-p", "-t", self.auth, "#{window_id}"))
            self.near(105, self.width(), "with AUTH shown")
            self.cli("hide", "AUTH")

        def desk_restart():
            pane = tm("split-window", "-d", "-h", "-P", "-F", "#{pane_id}", "-t", self.decide,
                      self.script("DECIDE"))
            tm("set-option", "-p", "-t", pane, "@fleet-desk", "decide")
            tm("kill-pane", "-t", self.decide)
            self.decide = pane
            self.roster()

        for step in (lane, zoom, repair, wake_box, comes_and_goes, desk_restart):
            with self.subTest(step.__name__):
                step()
                self.rest()
                self.assertEqual(want, self.remembered())
                self.assertEqual(105, self.width())

    def grow_and_put_back(self, pane):
        import fleet_mesh as mesh
        import fleet_wake_box as wake
        with mock_low(wake), wake.Room(mesh, pane, "a note") as why:
            self.assertEqual("the pane shows no input box", why)  # it grew: a cat draws no box
        return why

    def ready(self, width=176):
        client = self.attach(width, 50)
        until("the client's size", lambda: self.columns() == width)
        self.rest()
        return client

    @real_time
    def test_held_past_the_floor_then_dragged_back(self):
        """The kit's own fix of a split past the floor, made with the button still down, is not the end of the drag."""
        client = self.ready()
        x = self.width() + 1
        client.press(x, 40)
        time.sleep(.1)
        for at in range(x + 1, 167):
            client.move(at, 40)
            time.sleep(.01)
        time.sleep(1.5)
        for at in range(165, 90, -1):
            client.move(at, 40)
            time.sleep(.04)
        client.release(91, 40)
        self.rest()
        self.near(90, self.width(), "where the button went up")
        self.near(90, self.remembered()[dv.COLUMNS][0], "remembered")

    @real_time
    def test_a_drag_right_after_a_resize(self):
        client = self.ready()
        for gap in (.05, .2, .35, .5):
            width = 150 if self.columns() == 176 else 176
            client.size(width, 50)
            until("the size", lambda: self.columns() == width)
            time.sleep(gap)
            for _ in range(5):  # the border may be put back just before the press, which then misses it
                x = self.width() + 1
                to = x + (25 if x < width / 2 else -25)
                step = 1 if to > x else -1
                moves = tm("show-options", "-wqv", "-t", self.window, dv.HUMAN)
                client.press(x, 40)
                client.move(x + step, 40)
                time.sleep(.1)
                if tm("show-options", "-wqv", "-t", self.window, dv.HUMAN) != moves:
                    break
                client.release(x + step, 40)
            else:
                self.fail("the border was never grabbed")
            for at in range(x + step, to + step, step):
                client.move(at, 40)
                time.sleep(.05)
            client.release(to, 40)
            self.rest()
            self.near(to - 1, self.width(), "a drag %ss after a resize" % gap)
            self.near(to - 1, self.remembered()[dv.COLUMNS][0], "remembered")

    def test_a_resize_and_a_grab_in_one_look(self):
        client = self.ready()
        self.drag(client, 105)  # so tmux's own split after a resize isn't the remembered one
        self.rest()
        until("its lock", self.watching)
        watcher = self.holder()[0]
        os.kill(watcher, signal.SIGSTOP)
        try:
            client.size(150, 50)
            until("the size", lambda: self.columns() == 150)
            x, moves = self.width() + 1, tm("show-options", "-wqv", "-t", self.window, dv.HUMAN)
            client.press(x, 40)
            client.move(x - 1, 40)
            until("the grab", lambda: tm("show-options", "-wqv", "-t", self.window, dv.HUMAN) != moves)
            grabbed = self.width()
        finally:
            os.kill(watcher, signal.SIGCONT)
        end = time.monotonic() + 1
        while time.monotonic() < end:
            self.assertEqual(grabbed, self.width(), "set while a hand was on it")
            time.sleep(.05)
        for at in range(x - 2, x - 31, -1):
            client.move(at, 40)
            time.sleep(.02)
        client.release(x - 30, 40)
        self.rest()
        self.near(x - 31, self.width(), "where the button went up")
        self.near(x - 31, self.remembered()[dv.COLUMNS][0], "remembered")

    @real_time
    def test_what_follows_a_drag_is_not_the_drag(self):
        client = self.ready()
        self.drag(client, 105)
        self.rest()
        want = self.remembered()
        for _ in range(3):
            tm("split-window", "-d", "-f", "-h", "-t", self.route, "true")  # gone before the watcher looks
            self.rest()
        self.assertEqual((want, 105), (self.remembered(), self.width()), "a pane that came and went")
        client.send(b"\x02")
        until("the prefix", lambda: tm("list-clients", "-F", "#{client_prefix}") == "1")
        tm("resize-pane", "-t", self.route, "-L", "30")
        self.rest()
        self.assertEqual((want, 105), (self.remembered(), self.width()), "a lane's command while a client waits in the prefix")
        client.send(b"\x1b")
        self.cli("divider", "off")
        self.rest()
        tm("resize-pane", "-Z", "-t", self.decide)
        self.cli("divider", "on")
        time.sleep(1)
        tm("resize-pane", "-Z", "-t", self.decide)
        self.rest()
        self.assertEqual((want, 105), (self.remembered(), self.width()), "off, zoom, on")

    def desk_b(self):
        watch = tm("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "dvd:", "-n", "deskB", "cat")
        learn = tm("split-window", "-d", "-h", "-P", "-F", "#{pane_id}", "-t", watch, "cat")
        for pane, desk in ((watch, "watch"), (learn, "learn")):
            tm("set-option", "-p", "-t", pane, "@fleet-desk", desk)
        self.window = tm("display-message", "-p", "-t", watch, "#{window_id}")
        return watch, learn

    def test_a_drag_in_a_window_too_narrow_for_the_ratio(self):
        client = self.ready()
        self.drag(client, 105)
        self.rest()
        want = self.remembered()
        client.size(90, 19)
        until("the size", lambda: (self.columns(), self.window_height()) == (90, 18))
        self.rest()
        self.drag(client, 39)
        self.rest()
        self.assertEqual(want, self.remembered())
        client.size(176, 50)
        until("the size", lambda: self.columns() == 176)
        self.rest()
        self.assertEqual(105, self.width())

    def test_desk_b_too(self):
        client = self.ready()
        watch, self.decide = self.desk_b()
        self.route, route = watch, self.route
        tm("select-window", "-t", self.window)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        self.assertEqual({"WATCH|LEARN": [105, 70]}, self.remembered())
        for width in (140, 110, 176):
            client.size(width, 50)
            until("the size", lambda: self.columns() == width)
            self.rest()
            self.near((width - 1) * .6, self.width(), width)
        self.route = route

    def test_the_account_dialog_keeps_its_room(self):
        watch, _ = self.desk_b()
        room(self, watch)

    def test_auth_over_route(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.cli("show", "AUTH")
        self.rest()
        self.assertEqual(19, self.height(self.auth))
        y = 20
        client.press(10, y)
        time.sleep(.1)
        for at in range(y, 31):
            client.move(10, at)
            time.sleep(.03)
        client.release(10, 30)
        self.rest()
        self.assertEqual(29, self.height(self.auth))
        self.assertEqual({dv.COLUMN: [29, 19]}, self.remembered(), "only the divider that moved")
        for height in (30, 56, 24, 50):
            client.size(176, height)
            until("height %d" % height, lambda: self.window_height() == height - 1)  # the status row takes one
            self.rest()
            self.near((height - 2) * 29 / 48, self.height(self.auth), height)
        self.cli("hide", "AUTH")
        self.cli("show", "AUTH")
        self.rest()
        self.assertEqual(29, self.height(self.auth))

    def test_a_new_server_and_a_new_watcher(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        old = dl.watcher_running() and open(os.environ["FLEET_STATE"] + "/" + dl.WATCH_PID).read()
        tm("set-option", "-t", self.target, dl.WATCH_CODE, "older")  # an update: the watcher runs the old code
        self.cli("enable")
        until("a new watcher", lambda: open(os.environ["FLEET_STATE"] + "/" + dl.WATCH_PID).read() != old)
        again = open(os.environ["FLEET_STATE"] + "/" + dl.WATCH_PID).read()
        self.cli("enable")
        self.assertEqual(again, open(os.environ["FLEET_STATE"] + "/" + dl.WATCH_PID).read(), "replaced for nothing")
        self.rest()
        self.assertEqual(105, self.width())
        self.stop()
        self.clients = []
        self.make()
        self.assertNotEqual(105, self.width())  # the control: the new server's window is 177 wide
        self.near(176 * .6, self.width())

    def test_reset_off_and_on(self):
        client = self.attach(107, 50)
        until("the client's size", lambda: self.columns() == 107)
        self.rest()
        self.drag(client, 64)
        self.rest()
        self.assertIn("60% / 40%", self.cli("divider", "status"))
        self.cli("divider", "reset")
        self.rest()
        self.assertEqual(53, self.width())
        self.drag(client, 64)
        self.rest()
        self.cli("divider", "off")
        self.rest()
        self.assertEqual((26, 80), (self.width(), self.width(self.decide)), "off is what the kit did before")
        self.assertNotIn("1233", tm("show-hooks", "-g"))
        self.cli("divider", "on")
        self.rest()
        self.assertEqual(64, self.width())

    @real_time
    def test_quiet(self):
        """No key typed, focus and zoom left alone, and one fix for a burst."""
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        tm("select-pane", "-t", self.route)
        screens = [tm("capture-pane", "-p", "-t", p) for p in (self.route, self.decide)]
        before = int(tm("show-options", "-wqv", "-t", self.window, dv.OTHER) or 0)
        for n in range(25):
            client.size(110 + n * 3, 50)
            time.sleep(.04)
        until("the last size", lambda: self.columns() == 182)
        self.rest()
        # every layout the kit sets counts once in OTHER
        self.assertEqual(1, int(tm("show-options", "-wqv", "-t", self.window, dv.OTHER)) - before, "fixes for one burst")
        self.assertEqual(self.route, tm("display-message", "-p", "-t", self.window, "#{pane_id}"))
        self.assertEqual("0", tm("display-message", "-p", "-t", self.window, "#{window_zoomed_flag}"))
        self.assertEqual(screens, [tm("capture-pane", "-p", "-t", p) for p in (self.route, self.decide)])


def room(test, pane):
    """A pane the account dialog made wider stays so until it is done, then the split comes back."""
    import fleet_account_dialog as ad
    test.resize(140, 50)
    test.rest()
    was, look, ad._look = test.width(pane), ad._look, lambda pane: ("x", None)
    try:
        with ad._room(pane):
            grown = test.width(pane)
            time.sleep(1.5)
            test.assertGreater(grown, was)
            test.assertEqual(grown, test.width(pane))
    finally:
        ad._look = look
    test.rest()
    test.assertEqual(was, test.width(pane))


class mock_low(object):
    """A pane of a fleet too big for the wake box to grow: let it grow any pane."""

    def __init__(self, wake):
        self.wake, self.rows = wake, wake.ROOM_ROWS

    def __enter__(self):
        os.environ["FLEET_WAKE_QUIET"] = "0"
        self.min, self.wake.MIN_ROWS = self.wake.MIN_ROWS, 999

    def __exit__(self, *exc):
        self.wake.MIN_ROWS = self.min
        os.environ.pop("FLEET_WAKE_QUIET", None)
        return False


class Plain(Base):
    """The adaptive layout off: AUTH over ROUTE | DECIDE, and deskB, kept by a watcher of its own."""
    adaptive = False

    def test_the_split_before_the_resize_comes_back(self):
        tm("resize-pane", "-t", self.route, "-x", "60")
        self.rest()
        layout = tm("display-message", "-p", "-t", self.window, "#{window_layout}")
        for width, height in ((107, 50), (176, 30), (60, 50), (30, 12), (250, 50), (86, 29), (177, 51)):
            self.resize(width, height)
            self.rest()
            if width >= 86:
                self.near((width - 1) * 60 / 176, self.width(), width)
            if width == 60:
                self.assertEqual(20, self.width(), "a pane keeps 20 columns")
        self.assertEqual(layout, tm("display-message", "-p", "-t", self.window, "#{window_layout}"))
        self.assertEqual({}, self.remembered())

    def test_drag_then_repair_then_resizes(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        want = self.remembered()
        self.assertEqual({dv.COLUMNS: [105, 70]}, want)
        tm("resize-pane", "-t", self.route, "-L", "9")
        self.rest()
        self.assertEqual(want, self.remembered(), "a command that names its pane was learned")
        tm("select-layout", "-t", self.window, "even-horizontal")
        tm("resize-pane", "-t", self.route, "-R", "3")
        self.rest()
        tm("resize-pane", "-Z", "-t", self.decide)
        self.rest()
        tm("resize-pane", "-Z", "-t", self.decide)
        for width in (107, 90, 176, 60, 120, 200, 101, 86, 133, 176):
            client.size(width, 50)
            time.sleep(.05)
        until("the last size", lambda: self.columns() == 176)
        self.rest()
        self.assertEqual(want, self.remembered())

    def test_reset_halves_every_split_a_person_set(self):
        dv.save(True, {"LISTEN|BROWSE": [130, 46], dv.COLUMNS: [3, 1]})
        self.cli("divider", "reset")
        self.assertEqual({"LISTEN|BROWSE": [1, 1], **dv.HALF}, self.remembered())

    def test_desk_b(self):
        watch = tm("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "dvd:", "-n", "deskB", "cat")
        learn = tm("split-window", "-d", "-h", "-P", "-F", "#{pane_id}", "-t", watch, "cat")
        inbox = tm("split-window", "-d", "-v", "-P", "-F", "#{pane_id}", "-t", learn, "cat")
        for pane, desk in ((watch, "watch"), (learn, "learn"), (inbox, "inbox")):
            tm("set-option", "-p", "-t", pane, "@fleet-desk", desk)
        self.window = tm("display-message", "-p", "-t", watch, "#{window_id}")
        self.resize(177, 51)
        tm("resize-pane", "-t", watch, "-x", "60")
        tm("resize-pane", "-t", learn, "-y", "30")
        self.rest()
        for width, height in ((107, 30), (200, 60), (177, 51)):
            self.resize(width, height)
            self.rest()
            self.near((width - 1) * 60 / 176, self.width(watch), width)
            self.near((height - 1) * 30 / 50, self.height(learn), height)
        self.assertEqual((60, 30), (self.width(watch), self.height(learn)))

    def test_the_account_dialog_keeps_its_room(self):
        room(self, self.route)

    def test_decide_keeps_forty(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 165)
        self.rest()
        self.assertEqual(40, self.width(self.decide))

    def test_new_code_and_a_restart_replace_the_watcher(self):
        until("one watcher", lambda: len(self.holder()) == 1)
        old = self.holder()
        self.cli("divider", "ensure")
        self.assertEqual(old, self.holder(), "replaced for nothing")
        tm("set-option", "-t", self.target, dv.WATCH_CODE, "other code")
        until("the one with other code ends", lambda: not self.watching())
        self.cli("divider", "ensure")
        until("a new watcher", lambda: self.holder() not in (old, []))
        old = self.holder()
        got = subprocess.run([sys.executable, LIB + "/fleet_watchers.py", "restart", "desk-layout"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(0, got.returncode, got.stdout + got.stderr)
        self.assertIn("divider watcher restarted", got.stdout)
        until("another one", lambda: self.holder() not in (old, []))

        until("its lock", self.watching)  # before that it is still starting, and stopping it holds nobody up
        self.rest()
        old = self.holder()
        os.kill(old[0], signal.SIGSTOP)
        try:
            tm("set-option", "-t", self.target, dv.WATCH_CODE, "other code")
            got = subprocess.run([sys.executable, LIB + "/fleet_desk_layout.py", "divider", "ensure"],
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual((1, "FAIL desk layout: the old divider watcher did not end; run this again\n"),
                             (got.returncode, got.stderr))
        finally:
            os.kill(old[0], signal.SIGCONT)
        until("the old one ends", lambda: not self.watching())
        self.cli("divider", "ensure")
        until("a new one", self.watching)

    def test_a_desk_opened_again_gets_the_ratio_back(self):
        """desks up splits the pane first and names it only after the launch."""
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        tm("kill-pane", "-t", self.auth)
        tm("kill-pane", "-t", self.decide)
        self.rest()
        self.decide = tm("split-window", "-d", "-h", "-P", "-F", "#{pane_id}", "-t", self.route, self.script("DECIDE"))
        self.rest()
        self.assertNotEqual(105, self.width(), "the control: no name yet")
        tm("set-option", "-p", "-t", self.decide, "@fleet-desk", "decide")
        self.rest()
        self.assertEqual(105, self.width())

    def test_off_ends_the_watcher_and_the_layout_takes_over(self):
        self.cli("divider", "off")
        until("the watcher ends", lambda: not self.watching())
        self.cli("divider", "on")
        until("it is back", self.watching)
        self.cli("enable")
        until("the adaptive layout takes over", lambda: not self.watching())
        self.assertTrue(dl.watcher_running())
        self.cli("disable")
        until("and hands back", self.watching)


class Refusing(Base):
    """A tmux that refuses every new split while the file REFUSE is there, and counts them in REFUSED."""
    tries = 5
    REFUSE, REFUSED = T + "/refuse", T + "/refused"

    def setUp(self):
        os.makedirs(T + "/tool", exist_ok=True)
        for folder in os.environ["PATH"].split(":"):  # the program itself: a script in its place may look for the next tmux
            real = os.path.join(folder, "tmux")
            if os.access(real, os.X_OK):
                with open(real, "rb") as f:
                    if f.read(2) != b"#!":
                        break
        with open(T + "/tool/tmux", "w") as f:
            f.write("""#!/bin/sh
if [ -e '%s' ]; then
  case " $* " in *" source-file "*)
    text=$(cat)
    case "$text" in *select-layout*) echo x >> '%s'; echo "refused by the test" >&2; exit 1 ;; esac
    printf '%%s\\n' "$text" | '%s' "$@"
    exit ;;
  esac
fi
exec '%s' "$@"
""" % (self.REFUSE, self.REFUSED, real, real))
        os.chmod(T + "/tool/tmux", 0o755)
        path = mock.patch.dict(os.environ, PATH=T + "/tool:" + os.environ["PATH"])
        path.start()  # the server and its watcher find this tmux first
        self.addCleanup(path.stop)
        for name in (self.REFUSE, self.REFUSED):
            self.addCleanup(lambda name=name: os.path.exists(name) and os.unlink(name))
        super().setUp()

    def refuse(self, on):
        if on:
            open(self.REFUSE, "w").close()
        else:
            os.unlink(self.REFUSE)

    def refused(self):
        try:
            with open(self.REFUSED) as f:
                return len(f.readlines())
        except FileNotFoundError:
            return 0

    def given_up(self):
        with open(os.environ["FLEET_STATE"] + "/desk-layout.log") as f:
            return [line for line in f if "refused by the test" in line]

    def test_a_split_tmux_refuses_is_given_up(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        self.rest()
        self.drag(client, 105)
        self.rest()
        part = self.width() / 175
        self.refuse(True)
        client.size(140, 50)
        until("the tries", lambda: self.refused() >= self.tries)
        self.rest(1.5)
        self.assertEqual(self.tries, self.refused(), "tried without end")
        self.assertEqual(1, len(self.given_up()), self.given_up())
        self.assertIn("did not go through %d times" % self.tries, self.given_up()[0])
        self.refuse(False)
        left = self.width()
        self.rest()
        self.assertEqual(left, self.width(), "tried again with nothing new")
        client.size(160, 50)  # a new size
        until("size", lambda: self.columns() == 160)
        self.rest()
        self.near(159 * part, self.width(), "after a new size")
        self.refuse(True)
        self.drag(client, 5)  # a person's move, under ROUTE's least width: it has to be put at 20
        until("given up after a move", lambda: len(self.given_up()) >= 2)
        self.rest()
        tries, lines = self.refused(), len(self.given_up())  # a hand that rests on its way gets tries of its own
        self.rest(1.5)
        self.assertEqual((tries, lines), (self.refused(), len(self.given_up())), "tried without end after a move")
        self.refuse(False)
        self.drag(client, 6)
        self.rest()
        self.assertEqual(20, self.width(), "after a move")

    def test_given_up_through_a_zoom_until_a_pane_goes(self):
        client = self.attach(176, 50)
        until("the client's size", lambda: self.columns() == 176)
        if self.adaptive:
            self.cli("show", "AUTH")
        self.rest()
        self.drag(client, 105)
        self.rest()
        self.refuse(True)
        client.size(140, 50)
        until("given up", lambda: self.given_up())
        for _ in range(2):
            tm("resize-pane", "-Z", "-t", self.decide)
            self.rest(1.5)
            tm("resize-pane", "-Z", "-t", self.decide)
            self.rest(1.5)
        self.assertEqual(1, len(self.given_up()), "a zoom is no new size")
        before = self.refused()
        tm("kill-pane", "-t", self.auth)
        until("given up again", lambda: len(self.given_up()) >= 2)
        self.assertGreaterEqual(self.refused(), before + self.tries, "a pane went: five new tries")


class RefusingPlain(Refusing):
    adaptive = False


class InfoPane(Base):
    """The one-time hook install and the info pane's check that a person typed (lib/fleet_info_pane_send.py)."""

    def mark(self):
        return ips.mark_state(lambda *a: tm(*a, check=False), self.route)

    def test_the_mark_only_ever_refuses(self):
        dv.remove_hooks()
        self.assertTrue(ips.install_hooks(lambda *a: tm(*a, check=False)))
        idle = self.mark()
        self.assertEqual((None, None), idle[1:])
        self.cli("divider", "on")
        during = self.mark()
        # a turn whose keys were typed before the install and approved after it: the two marks differ, so it is refused
        self.assertNotEqual(idle[0], during[0])
        self.assertEqual((None, None), during[1:], "the pane goes on by itself: no red alert, no reopen")
        with self.assertRaises(ips.Refused) as refused:
            ips.require_keys(lambda *a: tm(*a, check=False), self.route, idle[0], time.time())
        self.assertIn("type it again yourself", str(refused.exception))
        # nothing that was refused before is let through after it
        tm("send-keys", "-t", self.route, "x")
        self.assertNotEqual(during[0], self.mark()[0], "typed by a command: still seen")
        client = self.attach(176, 50)  # sets a window option itself
        until("the client's size", lambda: self.columns() == 176)
        typed = self.mark()
        for again in (("divider", "ensure"), ("enable",), ("refresh",), ("divider", "on")):
            self.cli(*again)
        self.assertEqual(typed, self.mark(), "a second run sets no hook")
        self.rest()
        self.drag(client, 105)
        self.rest()
        self.assertEqual(typed, self.mark(), "neither a drag nor a resize touches the mark")
        tm("set-option", "-p", "-t", self.route, ips.COUNTER, "0")
        self.assertEqual("tamper", self.mark()[1], "a set key counter is still a red alert")

    def test_the_humans_own_hooks_stay(self):
        for name, _ in dv.HOOKS:
            tm("set-hook", "-g", name + "[0]", "set-option -g @mine 1")
        self.cli("divider", "off")
        self.cli("divider", "on")
        for name, _ in dv.HOOKS:
            lines = tm("show-hooks", "-g", name)
            self.assertIn("[0] set-option -g @mine 1", lines)
            self.assertIn("[%d] " % dv.HOOK_INDEX, lines)


class Pure(unittest.TestCase):
    def test_share(self):
        for total in range(2, 300):
            for weights in ([1, 1], [105, 70], [1, 9], [3, 4, 5]):
                got = dv.share(total, weights, [20] * len(weights)) if total >= len(weights) else None
                self.assertEqual(total, sum(got) if got else total)
                if got:
                    self.assertGreaterEqual(min(got), min(20, total // len(weights)))
        self.assertIsNone(dv.share(1, [1, 1], [1, 1]))

    def test_fit_gives_the_same_layout_back(self):
        for body in ("177x51,0,0{88x51,0,0[88x20,0,0,2,88x30,0,21,0],88x51,89,0,1}", "80x24,0,0,3",
                     "90x40,0,0[90x6,0,0,1,90x26,0,7,2,90x6,0,34,3]"):
            layout = dl.checksum(body)
            tree = dv.parse(layout)
            self.assertEqual(layout, dv.fit(tree, tree.w, tree.h, {}, {}))

    def look(self, width, left, human=0, resized=0, drag="", room=""):
        body = "%dx50,0,0{%dx50,0,0,1,%dx50,%d,0,2}" % (width, left, width - 1 - left, left + 1)
        return dv.Look("|".join(map(str, ("@1", width, 50, 0, human, 0, resized, room, drag, "", dl.checksum(body)))))

    def test_a_resize_and_a_whole_drag_between_two_looks(self):
        before = self.look(177, 88)
        for drag, want in (("1:" + self.look(151, 75).layout, "human"), ("0:" + before.layout, "resized")):
            tracker = dv.Tracker()
            tracker.step(before)
            self.assertEqual(want, tracker.step(self.look(151, 110, 1, 1, drag)), drag)

    def test_a_divider_just_taken_hold_of_is_left_alone(self):
        before, share = self.look(177, 60), self.look(151, 47)
        held = self.look(151, 47, 1, 1, "1:" + share.layout)
        tracker, keeper, names, calls = dv.Tracker(), dv.Keeper("$1"), {"%1": "WATCH", "%2": "LEARN"}, []
        dv.save(True, {})
        with mock.patch.object(dv.time, "monotonic", lambda: clock):
            for clock, now, want, fixes in ((0, before, "first", 0), (1, held, "held", 0), (2, held, "held", 0),
                                            (4, held, "same", 1)):  # nobody moved it: the split after the resize is put right
                with self.subTest(clock):
                    self.assertEqual(want, tracker.step(now))
                    keeper.rows = lambda: {"@1": (now, names)}
                    keeper.run(lambda now, layout: calls.append(layout) or True)
                    self.assertEqual(fixes, len(calls))
        tracker = dv.Tracker()
        for now, want in ((before, "first"), (held, "held"), (self.look(151, 90, 1, 1, "1:" + share.layout), "human")):
            self.assertEqual(want, tracker.step(now))

    def test_a_failed_fix_is_made_again(self):
        keeper, names = dv.Keeper("$1"), {"%1": "WATCH", "%2": "LEARN"}
        dv.save(True, {})
        looks = [self.look(177, 60), self.look(121, 32, resized=1), self.look(121, 32, resized=1)]
        calls = []

        def apply(now, layout):
            calls.append(layout)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("tmux", 10)
            return True
        for now in looks:
            keeper.rows = lambda now=now: {"@1": (now, names)}
            try:
                keeper.run(apply)
            except subprocess.TimeoutExpired:
                pass
        self.assertEqual(1, len(calls))
        keeper.run(apply)
        self.assertEqual(2, len(calls), "not tried again")
        self.assertEqual(41, dv.parse(calls[1]).kids[0].w)

    def test_new_ratios_reach_every_window_after_a_failure(self):
        names = {"%1": "WATCH", "%2": "LEARN"}
        for broken in ("the list", "a fix", "a pane with more room"):
            with self.subTest(broken):
                dv.save(True, {"WATCH|LEARN": [2, 1]})
                keeper, now, calls = dv.Keeper("$1"), self.look(177, 117), []
                found = {"@1": (now, names), "@2": (now, names)}
                keeper.rows = lambda: dict(found)
                keeper.run(lambda *a: True)
                dv.save(True, dict(dv.HALF))
                if broken == "the list":
                    keeper.rows = mock.Mock(side_effect=subprocess.TimeoutExpired("tmux", 10))
                    self.assertRaises(subprocess.TimeoutExpired, keeper.run, None)
                elif broken == "a fix":
                    keeper.run(mock.Mock(side_effect=subprocess.TimeoutExpired("tmux", 10)))
                else:
                    roomy = self.look(177, 117, room="1")
                    self.assertTrue(roomy.room)
                    keeper.rows = lambda: {"@1": (roomy, names), "@2": (roomy, names)}
                    keeper.run(lambda *a: self.fail("a fix while a pane has more room"))
                keeper.rows = lambda: dict(found)
                keeper.run(lambda look, layout: calls.append(dv.parse(layout).kids[0].w) or True)
                self.assertEqual([88, 88], calls)

    def test_one_window_that_fails_does_not_hold_up_the_others(self):
        names, calls = {"%1": "WATCH", "%2": "LEARN"}, []
        dv.save(True, dict(dv.HALF))
        keeper, now = dv.Keeper("$1"), self.look(177, 117)
        keeper.rows = lambda: {"@1": (now, names), "@2": (now, names)}

        def apply(look, layout):
            calls.append(layout)
            if len(calls) % 2:
                raise subprocess.CalledProcessError(1, "tmux")
            return True
        keeper.run(apply)
        self.assertEqual(2, len(calls))
        self.assertTrue(keeper.due())

    def test_a_fix_that_never_goes_through_ends(self):
        for how in ("an error", "a window that keeps changing"):
            with self.subTest(how), mock.patch.object(dv, "note") as note, mock.patch.object(dv, "GRAB", .05):
                names = {"%1": "WATCH", "%2": "LEARN"}
                dv.save(True, {})
                keeper, calls = dv.Keeper("$1"), []

                def apply(now, layout):
                    calls.append(layout)
                    if how == "an error":
                        raise subprocess.CalledProcessError(1, "tmux", stderr="no")
                    return False

                def passes(now, count=20):
                    calls.clear()
                    keeper.rows = lambda: {"@1": (now, names)}
                    for _ in range(count):
                        keeper.run(apply)
                    return len(calls)
                keeper.rows = lambda: {"@1": (self.look(177, 88), names)}
                keeper.run(apply)
                self.assertEqual((5, 1), (passes(self.look(121, 32, resized=1)), note.call_count))
                self.assertFalse(keeper.due())
                self.assertEqual((0, 1), (passes(self.look(121, 32, resized=1)), note.call_count))
                self.assertEqual((5, 2), (passes(self.look(141, 42, resized=2)), note.call_count), "a new size")
                self.assertEqual((5, 3), (passes(self.look(141, 5, 1, 2)), note.call_count), "a person's move")
                share = self.look(161, 15)
                grabbed = self.look(161, 15, 2, 3, "3:" + share.layout)
                self.assertEqual((0, 3), (passes(grabbed, 1), note.call_count), "a hand on it")
                time.sleep(.1)
                self.assertEqual((5, 4), (passes(grabbed), note.call_count), "a new size seen with a grab")
                dv.save(True, dict(dv.HALF))
                self.assertEqual((5, 5), (passes(grabbed), note.call_count), "divider reset")
                names = {"%1": "WATCH", "%2": "AUTH"}
                self.assertEqual((5, 6), (passes(grabbed), note.call_count), "another desk")

    def test_a_bad_poll_setting(self):
        for value, want in (("", .5), ("soon", .5), ("0", .1), ("-1", .1), ("nan", .1), ("inf", 2), ("0.15", .15)):
            got = subprocess.run([sys.executable, "-c", "import fleet_desk_divider as d; print(d.POLL)"], cwd=LIB,
                                 env=dict(os.environ, FLEET_DIVIDER_POLL=value), capture_output=True, text=True, timeout=30)
            self.assertEqual(str(want), got.stdout.strip(), (value, got.stderr))

    def test_auth_keeps_six_rows(self):
        desks = {"ROUTE": "%1", "DECIDE": "%2", "AUTH": "%3", "BROWSER-JOBS": "%4"}
        for height in range(18, 40):
            _, body = dl.plan(176, height, desks, {"AUTH", "BROWSER-JOBS"}, None, {dv.COLUMN: [2, 3]})
            left = dv.parse(dl.checksum(body)).kids[0]
            self.assertGreaterEqual(min(k.h for k in left.kids), 6, height)

    def test_only_the_divider_that_moved(self):
        names = {"%1": "AUTH", "%2": "ROUTE", "%3": "BROWSER-JOBS"}
        before, lower, upper = (dv.parse(dl.checksum("80x50,0,0[80x%d,0,0,1,80x%d,0,%d,2,80x%d,0,%d,3]" % (
            a, b, a + 1, c, a + b + 2))) for a, b, c in ((20, 20, 8), (20, 14, 14), (14, 26, 8)))
        self.assertEqual({}, dv.learned(before, lower, names), "the border below ROUTE")
        self.assertEqual({dv.COLUMN: [14, 26]}, dv.learned(before, upper, names))

    def test_one_bad_ratio_leaves_the_rest(self):
        for bad in ("[1e999, 1]", "[Infinity, 2]", "[1]", "null", "[" * 50 + "]" * 50):
            with open(dv.path(), "w") as f:
                f.write('{"keep": "off", "ratios": {"a": %s, "b": [2, 3]}}' % bad)
            self.assertEqual((False, {"b": [2, 3]}), dv.load(), bad)
        with open(dv.path(), "w") as f:
            f.write("[" * 200000)
        self.assertEqual((True, {}), dv.load())
        os.unlink(dv.path())

    def test_a_bad_file_is_on_with_nothing(self):
        for text in ("", "[]", "{", '{"ratios": 3}', '{"ratios": {"a": [0, 1]}}', '{"ratios": {"a": "xy"}}'):
            with open(dv.path(), "w") as f:
                f.write(text)
            self.assertEqual((True, {}), dv.load(), text)
        os.unlink(dv.path())


if __name__ == "__main__":
    unittest.main(verbosity=2)
