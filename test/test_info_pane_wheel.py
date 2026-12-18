#!/usr/bin/env python3
"""Issue #763: with tmux mouse on, a mouse wheel over the info pane no longer drops it into copy-mode.

tmux's own WheelUpPane binding forwards the wheel to the pane (send-keys -M) only when the pane asked for mouse
events (mouse_any_flag), is on the alternate screen, or is already in a mode; otherwise it runs copy-mode -e, which
freezes the pane's frame until the person scrolls back down or presses q. The info pane asked for none of those, so
any wheel over it entered copy-mode (seen on tmux 3.6b; tmux 3.4 did not keep the pane in copy-mode). It now asks for
mouse reports (CSI ?1000h, SGR encoding ?1006h), so the wheel is forwarded to it, its key loop drops each report, and
it turns them off on every way out. Other panes keep tmux's normal wheel.

Live (a private tmux server, `-f /dev/null`, its own socket, mouse on): the info pane is made the way desks up makes
it (fleet_desk_layout.resolve_burn), beside a probe pane running cat, and a person's terminal
(test/info_pane_terminal.py) is attached through a pty. Checks: the pane asked for mouse events; a wheel-up typed into
the terminal as an SGR mouse event over the pane leaves it out of copy-mode, under tmux's default binding and under a
user binding that ignores alternate_on (so the alternate screen of #759 alone is not what holds); the same wheel over
the probe pane still enters copy-mode (the control); keys after the wheel still work; a click still focuses the pane
and a drag starts no copy-mode selection there; a wheel during quit? y/n keeps the prompt; q then y turns mouse events
off. A unit check: parse_keys reads SGR and legacy X10 mouse reports as one "mouse" token, never as keys.

Run: python3 -m unittest test/test_info_pane_wheel.py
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
sys.path.insert(0, LIB)
from lane_env import without_lane  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
import fleet_burn_pane  # noqa: E402
from fleet_tmux_keys import table_key  # noqa: E402

SESSION = "ipwheel"
# a binding many tmux.conf files carry (from before alternate_on was in the default): it forwards the wheel only to a
# pane that asked for the mouse or is in a mode
USER_WHEEL = ('if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } { copy-mode -e }')


def wait(fn, secs=20.0, step=0.1):
    """fn's first truthy value within secs, else None."""
    end = time.monotonic() + secs
    while True:
        got = fn()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


class ParseMouse(unittest.TestCase):
    def test_mouse_reports_are_no_keys(self):
        for name, buf in (("SGR wheel up", b"\x1b[<64;10;5M"), ("SGR wheel down", b"\x1b[<65;10;5M"),
                          ("SGR click release", b"\x1b[<0;10;5m"),
                          ("X10 wheel up at q,j", b"\x1b[M" + bytes([96, ord("q"), ord("j")])),
                          ("X10 click at G,k", b"\x1b[M" + bytes([32, ord("G"), ord("k")]))):
            tokens, rest = fleet_burn_pane.parse_keys(buf + b"j")
            ok = tokens == ["mouse", "j"] and rest == b""
            print("%s parse_keys(%s + j): %r rest=%r" % ("PASS" if ok else "FAIL", name, tokens, rest))
            self.assertEqual((tokens, rest), (["mouse", "j"], b""), name)

    def test_cut_x10_report_waits(self):
        tokens, rest = fleet_burn_pane.parse_keys(b"k\x1b[M`q")
        print("%s a cut X10 report waits: %r rest=%r" % ("PASS" if (tokens, rest) == (["k"], b"\x1b[M`q")
                                                         else "FAIL", tokens, rest))
        self.assertEqual((tokens, rest), (["k"], b"\x1b[M`q"))


class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("no tmux")
        reap_dead_owners("/tmp/ipw.*", "ipwheel")  # #913: what an earlier run killed with KILL left behind
        cls.T = T = os.path.realpath(tempfile.mkdtemp(prefix="ipw.", dir="/tmp"))
        cls.addClassCleanup(shutil.rmtree, T, True)
        cls.sock = "ipwheel-%d" % os.getpid()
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
        cls.tmux("set-option", "-g", "mouse", "on")
        # the whole listing: tmux 3.7c prints nothing for any filtered `list-keys -T root <key>` (#810)
        cls.default_wheel = table_key(cls.tmux("list-keys"), "root", "WheelUpPane")
        print("%s, default %s" % (cls.tmux("-V", check=False).strip(), cls.default_wheel))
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
        # as deskA holds it: joined above another pane. The window then follows the attached pty (80x24), so the
        # person's wheel lands on both panes by their screen position
        cls.tmux("join-pane", "-d", "-v", "-b", "-s", cls.info, "-t", cls.probe)
        cls.human = cls.terminal("human")
        assert wait(lambda: cls.tmux("display", "-p", "-t", SESSION, "#{window_width}x#{window_height}").strip()
                    in ("80x24", "80x23")), "the window never took the terminal's size"  # less tmux's status row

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

    def var(self, name, pane=None):
        return self.tmux("display", "-p", "-t", pane or self.info, "#{%s}" % name).strip()

    def leave_mode(self, pane):
        if self.var("pane_in_mode", pane) == "1":
            self.tmux("send-keys", "-t", pane, "-X", "cancel")
        self.assertTrue(wait(lambda: self.var("pane_in_mode", pane) == "0"))

    def wheel(self, pane, label):
        """Three wheel-ups typed by the person over pane; True when it entered copy-mode."""
        self.addCleanup(self.leave_mode, pane)
        x, y = int(self.var("pane_left", pane)) + 5, int(self.var("pane_top", pane)) + 3
        for _ in range(3):
            self.type("\x1b[<64;%d;%dM" % (x + 1, y + 1))  # SGR mouse is 1-based: wheel up over the pane
        # the wheel's effect lands once tmux has read it: copy-mode at once, or nothing at all
        entered = bool(wait(lambda: self.var("pane_in_mode", pane) == "1", secs=3))
        print("  %s: pane_in_mode=%s mouse_any_flag=%s alternate_on=%s" % (
            label, self.var("pane_in_mode", pane), self.var("mouse_any_flag", pane), self.var("alternate_on", pane)))
        return entered

    # ---- tests (in order: the last one quits the pane)
    def test_1_pane_asks_for_the_mouse(self):
        flag = wait(lambda: self.var("mouse_any_flag") == "1", secs=5)
        print("%s the info pane asked for mouse events: mouse_any_flag=%s" % ("PASS" if flag else "FAIL",
                                                                               self.var("mouse_any_flag")))
        self.assertTrue(flag)

    def test_2_wheel_keeps_the_info_pane_out_of_copy_mode(self):
        self.tmux("select-pane", "-t", self.info)
        self.assertTrue(wait(lambda: self.var("pane_active") == "1"))
        self.assertTrue(wait(lambda: "[1 lanes]" in self.screen()), self.screen())
        entered = self.wheel(self.info, "wheel over the info pane, default binding")
        print("%s a wheel over the info pane (default binding) enters no copy-mode" % ("FAIL" if entered else "PASS"))
        self.assertFalse(entered)

    def test_3_wheel_under_a_user_binding(self):
        self.tmux("bind-key", "-n", "WheelUpPane", USER_WHEEL)
        self.addCleanup(self.tmux, "bind-key", "-n", "WheelUpPane", self.default_wheel.split("WheelUpPane", 1)[1])
        entered = self.wheel(self.info, "wheel over the info pane, user binding")
        print("%s a wheel over the info pane (binding without alternate_on) enters no copy-mode"
              % ("FAIL" if entered else "PASS"))
        self.assertFalse(entered)

    def test_4_other_panes_keep_the_wheel(self):
        entered = self.wheel(self.probe, "wheel over the probe pane")
        print("%s control: a wheel over another pane still enters copy-mode" % ("PASS" if entered else "FAIL"))
        self.assertTrue(entered)

    def test_5_keys_still_work_after_the_wheel(self):
        self.tmux("select-pane", "-t", self.info)
        self.assertTrue(wait(lambda: self.var("pane_active") == "1"))
        self.wheel(self.info, "wheel before a key")
        self.type("?")
        got = wait(lambda: "switch view" in self.screen(), secs=10)
        print("%s ? after the wheel opens the legend" % ("PASS" if got else "FAIL"))
        self.assertTrue(got, self.screen())
        self.type("?")
        self.assertTrue(wait(lambda: "[1 lanes]" in self.screen()), self.screen())

    def test_5b_click_focuses_and_drag_selects_nothing(self):
        """A click still focuses the pane (tmux's MouseDown1Pane selects it before it forwards the click). A drag is
        forwarded too, so it starts no tmux copy-mode selection (which froze the frame until q)."""
        self.tmux("select-pane", "-t", self.probe)
        self.assertTrue(wait(lambda: self.var("pane_active") == "0"))
        self.addCleanup(self.leave_mode, self.info)
        x, y = int(self.var("pane_left")) + 3, int(self.var("pane_top")) + 2
        self.type("\x1b[<0;%d;%dM\x1b[<0;%d;%dm" % (x, y, x, y))  # left press and release over the pane
        focused = wait(lambda: self.var("pane_active") == "1", secs=5)
        print("%s a click on the info pane focuses it: pane_active=%s pane_in_mode=%s" % (
            "PASS" if focused else "FAIL", self.var("pane_active"), self.var("pane_in_mode")))
        self.assertTrue(focused)
        self.type("\x1b[<0;%d;%dM\x1b[<32;%d;%dM\x1b[<32;%d;%dM\x1b[<0;%d;%dm"
                  % (x, y, x + 6, y, x + 12, y + 1, x + 12, y + 1))  # press, drag right and down, release
        entered = bool(wait(lambda: self.var("pane_in_mode") == "1", secs=3))
        print("%s a drag over the info pane starts no copy-mode selection: pane_in_mode=%s" % (
            "FAIL" if entered else "PASS", self.var("pane_in_mode")))
        self.assertFalse(entered)
        self.type("?")
        got = wait(lambda: "switch view" in self.screen(), secs=10)
        print("%s ? after the click and drag opens the legend" % ("PASS" if got else "FAIL"))
        self.assertTrue(got, self.screen())
        self.type("?")
        self.assertTrue(wait(lambda: "[1 lanes]" in self.screen()), self.screen())

    def test_6_quit_turns_the_mouse_off(self):
        self.tmux("select-pane", "-t", self.info)
        self.type("q")
        self.assertTrue(wait(lambda: "quit? y/n" in self.screen()), self.screen())
        self.wheel(self.info, "wheel during quit? y/n")
        time.sleep(0.5)  # the reports are read by now (they reach the pane at once); the prompt must still be up
        kept = "quit? y/n" in self.screen() and self.var("pane_dead") == "0"
        print("%s a wheel during quit? y/n keeps the prompt" % ("PASS" if kept else "FAIL"))
        self.assertTrue(kept, self.screen())
        self.type("y")
        self.assertTrue(wait(lambda: self.var("pane_dead") == "1"), self.screen())
        flag = self.var("mouse_any_flag")
        print("%s after q y: mouse_any_flag=%s" % ("PASS" if flag == "0" else "FAIL", flag))
        self.assertEqual(flag, "0")


if __name__ == "__main__":
    unittest.main()
