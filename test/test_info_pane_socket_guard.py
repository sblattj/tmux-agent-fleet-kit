#!/usr/bin/env python3
"""Issue #720: an info pane aims its own tmux calls at the server it runs in, never at FLEET_TMUX_SOCKET_PATH.

A lane carries FLEET_TMUX_SOCKET_PATH, the live fleet's socket path (#680). A test run from a lane once handed it to
the info pane it started on a private server, and own_tmux() preferred it: the pane retitled the live fleet's pane
with the same %N and set the kit's global hooks there.

Two private tmux servers, each with its first pane %0. The decoy plays the live fleet: one pane running cat. The home
server runs `fleet info-pane` with FLEET_TMUX_SOCKET_PATH set to the decoy's socket and a real $TMUX of its own. The
decoy's pane title, global hooks and global options are snapshotted before the pane starts and must not change; the
home server must get the INFO title and the #683 hooks, so the pane did make its calls. Only a lane's decoy $TMUX
(.../no-fleet-server) may fall back to FLEET_TMUX_SOCKET_PATH (#680); the unit cases check both shapes.

Run: python3 -m unittest test/test_info_pane_socket_guard.py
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

FLEET = os.path.join(ROOT, "bin", "fleet")


def wait(fn, secs=30.0, step=0.1):
    """fn's first truthy value within secs, else its last value."""
    end = time.monotonic() + secs
    while True:
        got = fn()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


class OwnTmux(unittest.TestCase):
    """fleet_burn_pane.own_tmux picks the socket from $TMUX unless $TMUX is a lane's decoy."""

    def pick(self, **env):
        import fleet_burn_pane as bp
        keep = dict(os.environ)
        try:
            for k in ("TMUX", "TMUX_PANE", "FLEET_TMUX_SOCKET_PATH"):
                os.environ.pop(k, None)
            os.environ.update(env)
            argv = bp.own_tmux("display-message", "-p", "-t", "{pane}", "x")
        finally:
            os.environ.clear()
            os.environ.update(keep)
        return argv and argv[3]

    def test_tmux_wins_over_the_inherited_path(self):
        self.assertEqual(self.pick(TMUX="/tmp/t/home,1,0", TMUX_PANE="%0", FLEET_TMUX_SOCKET_PATH="/tmp/t/live"),
                         "/tmp/t/home")

    def test_a_lane_decoy_falls_back_to_the_path(self):  # #680
        self.assertEqual(self.pick(TMUX="/tmp/fleet-lt-1/lane/no-fleet-server,1,0", TMUX_PANE="%3",
                                   FLEET_TMUX_SOCKET_PATH="/tmp/t/live"), "/tmp/t/live")

    def test_none_outside_tmux(self):
        self.assertIsNone(self.pick(FLEET_TMUX_SOCKET_PATH="/tmp/t/live", TMUX_PANE="%0"))
        self.assertIsNone(self.pick(TMUX="/tmp/t/home,1,0"))


class Live(unittest.TestCase):
    def setUp(self):
        if not shutil.which("tmux"):
            raise unittest.SkipTest("no tmux")
        reap_dead_owners("/tmp/ipg.*", "ipghome")  # #913: what an earlier run killed with KILL left behind
        reap_dead_owners(None, "ipgdecoy")  # #913: the decoy's server too
        self.T = T = os.path.realpath(tempfile.mkdtemp(prefix="ipg.", dir="/tmp"))  # short: socket paths max ~104
        self.addCleanup(shutil.rmtree, T, True)
        os.makedirs(T + "/tmx", mode=0o700)
        keep_tmpdir = os.environ.get("TMUX_TMPDIR")
        os.environ["TMUX_TMPDIR"] = T + "/tmx"  # kill_own_tmux looks for the servers here
        self.addCleanup(lambda: os.environ.pop("TMUX_TMPDIR") if keep_tmpdir is None
                        else os.environ.update(TMUX_TMPDIR=keep_tmpdir))
        self.home, self.decoy = "ipghome-%d" % os.getpid(), "ipgdecoy-%d" % os.getpid()
        guard_own_tmux(self.home, T + "/tmx", [T])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        guard_own_tmux(self.decoy, T + "/tmx")  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        env = without_lane(os.environ, "FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "CODEX_THREAD_ID",
                           "CODEX_SESSION_ID", "FLEET_BIN", "NO_COLOR", "FLEET_INFO_PIECES_OFF")
        env.update(FLEET_STATE=T + "/state", FLEET_CONFIG_DIR=T + "/config", HOME=T + "/home",
                   FLEET_CLAUDE_HOME=T + "/claude", CODEX_HOME=T + "/codex", TMUX_TMPDIR=T + "/tmx",
                   FLEET_TMUX_SOCKET=self.home, FLEET_TMUX_SESSION="ipg", FLEET_CDP_URL="http://127.0.0.1:1",
                   FLEET_SIDE_WATCH_SPAWN="0", FLEET_INFO_ACH="", FLEET_BURN_NOW="2026-12-13T12:00:00Z",
                   FLEET_ROLES_FILE=T + "/config/roles.toml")
        for d in ("state", "config", "home", "claude/projects", "codex"):
            os.makedirs(os.path.join(T, d), exist_ok=True)
        self.env = env
        self.addCleanup(kill_own_tmux, self.home, self.decoy)
        self.tmux(self.decoy, "-f", "/dev/null", "new-session", "-d", "-s", "live", "-x", "120", "-y", "40", "cat")
        self.decoy_path = self.tmux(self.decoy, "display", "-p", "#{socket_path}").strip()
        self.assertTrue(self.decoy_path.endswith("/" + self.decoy), self.decoy_path)

    def tmux(self, sock, *args, check=True):
        p = subprocess.run(["tmux", "-L", sock, *args], env=self.env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        if check and p.returncode:
            raise AssertionError("tmux -L %s %s: %s" % (sock, " ".join(args), p.stderr))
        return p.stdout

    def snapshot(self, sock):
        return (self.tmux(sock, "display", "-p", "-t", "%0", "#{pane_title}").strip(),
                self.tmux(sock, "show-hooks", "-g"), self.tmux(sock, "show-options", "-g"))

    def test_the_decoy_server_is_untouched(self):
        before = self.snapshot(self.decoy)
        self.assertEqual(self.tmux(self.decoy, "display", "-p", "-t", "%0", "#{pane_id}").strip(), "%0")
        pane = "exec %s info-pane --watch 30" % FLEET
        self.tmux(self.home, "-f", "/dev/null", "new-session", "-d", "-s", "ipg", "-x", "120", "-y", "40",
                  "-e", "FLEET_TMUX_SOCKET_PATH=" + self.decoy_path, "-e", "FLEET_ROLE=", pane)
        self.assertEqual(self.tmux(self.home, "display", "-p", "-t", "ipg", "#{pane_id}").strip(), "%0")  # same %N
        home_title = lambda: self.tmux(self.home, "display", "-p", "-t", "%0", "#{pane_title}").strip()  # noqa: E731
        home_hooks = lambda: "[683]" in self.tmux(self.home, "show-hooks", "-g")  # noqa: E731
        # the pane's calls land somewhere: its own server (fixed) or the decoy (the leak); wait for either
        wait(lambda: (home_title() == "INFO" and home_hooks()) or self.snapshot(self.decoy) != before)
        time.sleep(0.5)  # a call in flight after the first sign
        after = self.snapshot(self.decoy)
        self.assertEqual(after[0], before[0], "the decoy's %0 was retitled")
        self.assertEqual(after[1], before[1], "hooks were set on the decoy server")
        self.assertEqual(after[2], before[2], "global options changed on the decoy server")
        print("PASS the decoy server (FLEET_TMUX_SOCKET_PATH) is untouched: title, global hooks, global options")
        self.assertEqual(home_title(), "INFO")
        self.assertTrue(home_hooks(), self.tmux(self.home, "show-hooks", "-g"))
        print("PASS the info pane titled itself and set its #683 hooks on the server it runs in")


if __name__ == "__main__":
    unittest.main()
