#!/usr/bin/env python3
"""Issue #759: the info pane keeps no tmux history, so a mouse wheel or trackpad has nothing to scroll.

The pane draws its frame in place (cursor home, each line, erase below). On the normal screen tmux keeps a history
for it: each time the pane gets shorter (desks up joins it into deskA, a layout change, a terminal resize) tmux
pushes the frame's top rows into that history, because the cursor sits on the last row. A wheel then enters
copy-mode and scrolls up into stale frame rows, as if the pane were padded past its content. The pane now draws on
the alternate screen (as `fleet decisions lc --tui` already does), clears the history it starts with, and leaves
the alternate screen on every way out.

Live (a private tmux server, `-f /dev/null`, its own socket, mouse on): the info pane is made the way desks up makes
it (fleet_desk_layout.resolve_burn), joined above a probe pane (its height drops from 50 to about 25 rows), and a
person's terminal (test/info_pane_terminal.py) is attached through a pty. Checks: the pane is on the alternate screen
with history_size 0 after the join and after two more shrinks; a wheel-up typed into the terminal as an SGR mouse
event over the pane scrolls nothing (scroll_position 0, the screen unchanged); q then y leaves the alternate screen.

Run: python3 -m unittest test/test_info_pane_no_overscroll.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, HERE)
from lane_env import without_lane  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

SESSION = "ipoverscroll"


def wait(fn, secs=20.0, step=0.1):
    """fn's first truthy value within secs, else None."""
    end = time.monotonic() + secs
    while True:
        got = fn()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("no tmux")
        reap_dead_owners("/tmp/ipo.*", "ipoverscroll")  # #913: what an earlier run killed with KILL left behind
        cls.T = T = os.path.realpath(tempfile.mkdtemp(prefix="ipo.", dir="/tmp"))
        cls.addClassCleanup(shutil.rmtree, T, True)
        cls.sock = "ipoverscroll-%d" % os.getpid()
        guard_own_tmux(cls.sock, None, [T])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        env = without_lane(os.environ, "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "CODEX_THREAD_ID",
                           "CODEX_SESSION_ID", "FLEET_BIN", "NO_COLOR", "FLEET_INFO_PIECES_OFF",
                           "FLEET_BURN_PANE_COMMAND")
        env.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home",
                   FLEET_CLAUDE_HOME=T + "/claude", CODEX_HOME=T + "/codex", FLEET_TMUX_SOCKET=cls.sock,
                   FLEET_TMUX_SESSION=SESSION, FLEET_CDP_URL="http://127.0.0.1:1", FLEET_SIDE_WATCH_SPAWN="0",
                   FLEET_INFO_ACH="", FLEET_BURN_NOW="2026-12-13T12:00:00Z", FLEET_ROLES_FILE=T + "/config/roles.toml",
                   FLEET_INFO_PIECES_OFF="oneglance")
        for d in ("state", "config", "home", "claude/projects", "codex"):
            os.makedirs(os.path.join(T, d), exist_ok=True)
        with open(T + "/config/roles.toml", "w") as f:
            f.write('deska_info_pane = "on"\n')
        cls.env = env
        cls.tmux("-f", "/dev/null", "new-session", "-d", "-s", SESSION, "-x", "160", "-y", "50", "-e", "FLEET_ROLE=",
                 "exec cat")
        cls.addClassCleanup(kill_own_tmux, cls.sock)
        cls.tmux("set-option", "-g", "mouse", "on")  # the wheel is tmux's: WheelUpPane enters copy-mode
        cls.probe = cls.tmux("display", "-p", "-t", SESSION, "#{pane_id}").strip()
        code = ("import fleet_desk_layout as d; t = d.fmt('=' + %r + ':', '#{session_id}'); d.resolve_burn(t)"
                % SESSION)
        p = subprocess.run([sys.executable, "-c", code], cwd=LIB, env=dict(env, PYTHONPATH=LIB),
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        assert p.returncode == 0, p.stdout + p.stderr
        cls.info = cls.tmux("show-options", "-v", "-t", SESSION, "@fleet-desk-burn-pane").strip()
        assert cls.info.startswith("%") and cls.info != cls.probe, cls.info
        assert wait(lambda: "INFO" in cls.screen()), cls.screen()
        cls.tmux("set-option", "-p", "-t", cls.info, "remain-on-exit", "on")  # its screen stays after q y
        # as deskA holds it: the info pane joined into a window, above another pane, so its height drops
        cls.tmux("join-pane", "-d", "-v", "-b", "-s", cls.info, "-t", cls.probe)
        cls.human = cls.terminal("human")
        cls.tmux("resize-window", "-t", SESSION, "-x", "160", "-y", "50")  # not the attached pty's 80x24

    # ---- helpers
    @classmethod
    def tmux(cls, *args, check=True):
        p = subprocess.run(["tmux", "-L", cls.sock, *args], env=cls.env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        if check and p.returncode:
            raise AssertionError("tmux %s: %s" % (" ".join(args), p.stderr))
        return p.stdout

    @classmethod
    def terminal(cls, name):
        fifo, ready = os.path.join(cls.T, name + ".in"), os.path.join(cls.T, name + ".pid")
        os.mkfifo(fifo)
        argv = [sys.executable, os.path.join(HERE, "info_pane_terminal.py"), cls.sock, SESSION, fifo, ready]
        subprocess.run(argv, env=cls.env, stdin=subprocess.DEVNULL, timeout=20, check=True)
        pid = wait(lambda: os.path.exists(ready) and open(ready).read().strip())
        assert pid, "the terminal never started"
        assert wait(lambda: cls.tmux("list-clients", "-F", "#{client_pid}").split().count(pid) == 1), "no client"
        cls.addClassCleanup(cls.quit, fifo)
        return fifo

    @classmethod
    def type(cls, text):
        fd = os.open(cls.human, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, text.encode())
        finally:
            os.close(fd)

    @classmethod
    def quit(cls, fifo):
        try:
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.write(fd, b"QUIT\n")
            os.close(fd)
        except OSError:
            pass

    @classmethod
    def screen(cls):
        return cls.tmux("capture-pane", "-p", "-t", cls.info)

    def var(self, name):
        return self.tmux("display", "-p", "-t", self.info, "#{%s}" % name).strip()

    def drawn_at(self, height):
        """The pane is `height` rows and its frame was drawn for that height (the view bar sits where it should)."""
        return wait(lambda: self.var("pane_height") == str(height) and "[1 lanes]" in self.screen()
                    and len(self.screen().rstrip("\n").split("\n")) >= height - 2)

    def no_history(self, when):
        got = (self.var("alternate_on"), self.var("history_size"))
        print("%s %s: alternate_on=%s history_size=%s" % ("PASS" if got == ("1", "0") else "FAIL", when, *got))
        self.assertEqual(got, ("1", "0"), when)

    # ---- tests (in order: the last one quits the pane)
    def test_1_no_history_after_join_and_shrinks(self):
        height = int(self.var("pane_height"))
        self.assertLess(height, 50)  # the join made it shorter than the window it was born in
        self.assertTrue(self.drawn_at(height), self.screen())
        self.no_history("after the join into a window (%d rows)" % height)
        for less in (6, 4):
            height -= less
            self.tmux("resize-pane", "-t", self.info, "-y", str(height))
            self.assertTrue(self.drawn_at(height), self.screen())
            self.no_history("after a shrink to %d rows" % height)

    def test_2_wheel_scrolls_nothing(self):
        self.tmux("select-pane", "-t", self.info)
        self.assertTrue(wait(lambda: self.var("pane_active") == "1"))
        self.assertTrue(wait(lambda: "FOCUSED" in self.screen().split("\n")[0]), self.screen())
        before = self.screen()
        self.addCleanup(lambda: self.var("pane_in_mode") == "1" and self.tmux("send-keys", "-t", self.info, "-X",
                                                                               "cancel"))
        x, y = int(self.var("pane_left")) + 5, int(self.var("pane_top")) + 3
        for _ in range(3):
            self.type("\x1b[<64;%d;%dM" % (x, y))  # SGR mouse: wheel up over the pane, typed by the person
        # the wheel's effect lands once tmux has read it: a copy-mode entry, or nothing at all when it can't scroll
        wait(lambda: self.var("pane_in_mode") == "1", secs=3)
        pos = self.var("scroll_position") or "0"
        print("%s a wheel-up over the pane: pane_in_mode=%s scroll_position=%s" % (
            "PASS" if pos == "0" else "FAIL", self.var("pane_in_mode"), pos))
        self.assertEqual(pos, "0")
        shown = self.screen().split("\n")
        self.assertEqual(shown[1:], before.split("\n")[1:])  # row 0 holds tmux's copy-mode position marker
        if self.var("pane_in_mode") == "1":
            self.tmux("send-keys", "-t", self.info, "-X", "cancel")
        self.assertTrue(wait(lambda: self.var("pane_in_mode") == "0"))
        self.assertTrue(wait(lambda: self.screen() == before), self.screen())  # back to the frame, no row moved

    def test_3_quit_leaves_the_alternate_screen(self):
        self.tmux("select-pane", "-t", self.info)
        self.type("q")
        self.assertTrue(wait(lambda: "quit? y/n" in self.screen()), self.screen())
        self.type("y")
        self.assertTrue(wait(lambda: self.var("pane_dead") == "1"), self.screen())
        print("%s after q y: alternate_on=%s" % ("PASS" if self.var("alternate_on") == "0" else "FAIL",
                                                 self.var("alternate_on")))
        self.assertEqual(self.var("alternate_on"), "0")


if __name__ == "__main__":
    unittest.main()
