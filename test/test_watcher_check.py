"""Issue #408: with account_dialog or limit_resume on, the fleet's mesh servers start a dead watcher again, with no
tick, launch, desks up or re-arm check. Scratch HOME and FLEET_STATE; a fake tmux on PATH that logs its calls, or a real
one on a socket of its own.
"""
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path[:0] = [LIB, os.path.join(ROOT, "test")]
import fleet_watcher_check as wc  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

BOUND = 60  # seconds a poll may take; it returns as soon as the thing is there
FAKE_TMUX = """#!/bin/sh
printf '%s\\n' "$*" >> "$0.log"
[ -e "$0.hang" ] && { echo $PPID >> "$0.hung"; exec sleep 300; }
case "$*" in *has-session*) exit 1 ;; *new-session*|*new-window*) echo %9 ;; esac
"""


def until(fn, bound=BOUND):
    end = time.monotonic() + bound
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


class Case(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "watcher-check-*"), "watcher-check")  # #913: killed runs
        self.d = tempfile.mkdtemp(prefix="watcher-check-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.state, self.bin = os.path.join(self.d, "state"), os.path.join(self.d, "bin")
        for p in (self.state, self.bin, os.path.join(self.d, "home")):
            os.makedirs(p)
        self.tmux = os.path.join(self.bin, "tmux")
        with open(self.tmux, "w") as f:
            f.write(FAKE_TMUX)
        os.chmod(self.tmux, 0o755)
        self.roles = os.path.join(self.d, "roles.toml")
        self.setting('account_dialog = "fresh"\n')
        self.roster({"W1": {"pane": "%7"}})
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "XDG_", "CLAUDE"))}
        self.env.update(HOME=os.path.join(self.d, "home"), PATH=self.bin + ":" + os.environ["PATH"],
                        FLEET_STATE=self.state, FLEET_ROLES_FILE=self.roles, FLEET_NAME="W1", TMUX_PANE="%7",
                        FLEET_TMUX_SOCKET="watcher-check-%d" % os.getpid(), FLEET_WATCHER_CHECK="0.3")

    def setting(self, text):
        with open(self.roles, "w") as f:
            f.write(text)

    def roster(self, rows):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(rows, f)

    def stamp(self):
        return os.path.join(self.state, "account-dialog", "check.stamp")

    def calls(self, word="new-session"):
        try:
            with open(self.tmux + ".log") as f:
                return [ln for ln in f if word in ln]
        except OSError:
            return []

    def serve(self, **env):
        p = subprocess.Popen([sys.executable, os.path.join(LIB, "fleet_mesh.py"), "serve"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=dict(self.env, **env), bufsize=0)
        self.addCleanup(self.stop, p)
        return p

    def stop(self, p):
        p.stdin.close()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p.stdout.close()

    def ping(self, i):
        return (json.dumps({"jsonrpc": "2.0", "id": i, "method": "ping"}) + "\n").encode()

    def replies(self, p, n, bound=BOUND):
        buf, end = b"", time.monotonic() + bound
        while buf.count(b"\n") < n and time.monotonic() < end:
            if select.select([p.stdout], [], [], 0.2)[0]:
                buf += os.read(p.stdout.fileno(), 65536)
        return [json.loads(ln)["id"] for ln in buf.splitlines()]  # anything on stdout that is no reply fails here


class Starts(Case):
    def test_a_dead_watcher_is_started(self):
        self.serve()
        self.assertTrue(until(self.calls), "no server started the watcher")
        self.assertIn("fleet_account_dialog.py run", self.calls()[0])

    def test_limit_resume_alone_counts_too(self):
        self.setting('limit_resume = "on"\n')
        self.serve()
        self.assertTrue(until(self.calls))

    def test_both_settings_off_starts_nothing(self):
        self.setting('account_dialog = "off"\nlimit_resume = "off"\n')
        self.serve()
        self.assertTrue(until(lambda: os.path.exists(self.stamp())), "control: the check did not run")
        time.sleep(2)
        self.assertEqual(self.calls(""), [])

    def test_many_servers_start_one_watcher(self):
        for i in range(8):
            self.serve(FLEET_WATCHER_CHECK="6")
        self.assertTrue(until(self.calls))
        time.sleep(3)  # every server's first check is past, the next round is not due
        self.assertEqual(len(self.calls()), 1)

    def test_only_a_server_in_its_own_lanes_pane(self):
        other = os.path.join(self.d, "other")
        os.makedirs(other)
        for env in ({"TMUX_PANE": "%8"}, {"TMUX_PANE": ""}, {"FLEET_NAME": "W2"}, {"FLEET_STATE": other}):
            p = self.serve(**env)
            time.sleep(1.5)
            p.stdin.write(self.ping(1))
            self.assertEqual(self.replies(p, 1), [1])
            self.assertEqual(self.calls(""), [], env)
            self.assertFalse(os.path.exists(self.stamp()), env)
            self.assertFalse(os.path.exists(os.path.join(other, "account-dialog")), env)


class Claim(Case):
    def test_stamps(self):
        self.assertTrue(wc.claim(self.state, 60), "no stamp yet")
        self.assertFalse(wc.claim(self.state, 60), "a fresh one")
        for off, what in ((-61, "a dead server's old one"), (86400, "one dated in the future")):
            t = time.time() + off
            os.utime(self.stamp(), (t, t))
            self.assertTrue(wc.claim(self.state, 60), what)
            self.assertFalse(wc.claim(self.state, 60), "now fresh again after " + what)


class Messages(Case):
    def test_two_in_one_read_and_one_in_pieces(self):
        p = self.serve(FLEET_WATCHER_CHECK="0.05")
        p.stdin.write(self.ping(1) + self.ping(2))
        self.assertEqual(self.replies(p, 2), [1, 2])
        m = self.ping(3)
        for part in (m[:9], m[9:20], m[20:] + self.ping(4)[:5], self.ping(4)[5:]):
            p.stdin.write(part)
            time.sleep(0.4)  # several checks come due in between
        self.assertEqual(self.replies(p, 2), [3, 4])

    def end_hung(self):
        """The server's `ensure` leads a process group of its own."""
        with open(self.tmux + ".hung") as f:
            for pid in set(f.read().split()):
                try:
                    os.killpg(int(pid), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_a_hung_ensure_holds_up_no_message(self):
        open(self.tmux + ".hang", "w").close()
        self.addCleanup(self.end_hung)
        p = self.serve()
        self.assertTrue(until(lambda: self.calls("has-session")), "control: ensure is not hanging in tmux")
        t = time.monotonic()
        p.stdin.write(self.ping(1))
        self.assertEqual(self.replies(p, 1, 10), [1])
        self.assertLess(time.monotonic() - t, 10)

    def test_ensure_ends_by_its_own_limit(self):
        open(self.tmux + ".hang", "w").close()
        p = subprocess.Popen([sys.executable, os.path.join(LIB, "fleet_account_dialog.py"), "ensure", "--max", "2"],
                             env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            self.assertEqual(p.wait(12), -signal.SIGALRM)  # _run's own tmux timeout is 15 s
        finally:
            os.killpg(p.pid, signal.SIGKILL)


@unittest.skipUnless(shutil.which("tmux"), "no tmux")
class RealTmux(Case):
    def setUp(self):
        Case.setUp(self)
        os.remove(self.tmux)
        guard_own_tmux(self.env["FLEET_TMUX_SOCKET"], None, [self.d])  # #913: TERM, HUP, INT or exit stops the server
        self.addCleanup(kill_own_tmux, self.env["FLEET_TMUX_SOCKET"])

    def t(self, *a):
        return subprocess.run(["tmux", "-L", self.env["FLEET_TMUX_SOCKET"]] + list(a), env=self.env,
                              capture_output=True, text=True).stdout

    def pid(self):
        """The watcher's pid, once it is alive."""
        try:
            with open(os.path.join(self.state, "account-dialog", "run.pid")) as f:
                n = int(f.read())
            os.kill(n, 0)
            return n
        except (OSError, ValueError):
            return 0

    def test_a_killed_watcher_comes_back(self):
        self.serve(FLEET_WATCHER_CHECK="3")
        self.assertTrue(until(self.pid), "never started")
        first = self.pid()
        self.t("kill-session", "-t", "=fleet-bg")
        self.assertTrue(until(lambda: self.pid() not in (0, first)), "killed, and it stayed dead")


if __name__ == "__main__":
    unittest.main()
