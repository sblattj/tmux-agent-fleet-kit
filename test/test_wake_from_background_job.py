"""A message from a program with no fleet variables wakes the desk, and a refused wake is tried again (issue #1060).

A launchd or cron job, or the MCP server Codex starts, has no FLEET_TMUX_SOCKET. The check before typing then asked tmux's
default server for the desk's pane, refused, and nothing tried again.

Real tmux servers under a private TMUX_TMPDIR, so "the default server" is this test's own. FLEET_TMUX_SOCKET_NAME stands
in for the name `fleet`. A scratch FLEET_STATE, test/stubs/claude-low-box in the panes, and every sender a process of
its own with a bare environment.
WAKE_JOB_TEST_KIT runs another tree (a red run against an older commit).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

KIT = os.path.abspath(os.environ.get("WAKE_JOB_TEST_KIT") or os.path.dirname(HERE))
LIB = os.path.join(KIT, "lib")
STUB = os.path.join(HERE, "stubs", "claude-low-box")
TMUX = shutil.which("tmux")
OWN = "wkjob-%d" % os.getpid()
SEND = "import sys; sys.path.insert(0, %r); import fleet_mesh as m; print(m.deliver(*sys.argv[1:4]))" % LIB
CALL = "import sys; sys.path.insert(0, %r); import fleet_mesh as m; print(%%s)" % LIB


def wait(pred, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


@unittest.skipUnless(TMUX, "needs tmux")
class Base(unittest.TestCase):
    def setUp(self):
        reap_dead_owners("/tmp/wkjob.*", "wkjob")
        self.tmp = tempfile.mkdtemp(prefix="wkjob.", dir="/tmp")
        self.tmux_dir = os.path.join(self.tmp, "x")
        self.state = os.path.join(self.tmp, "state")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.tmux_dir, self.bin, os.path.join(self.state, "launch"), os.path.join(self.tmp, "home")):
            os.makedirs(d)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.roster, self.socks, self.logs = {}, [], {}
        self.addCleanup(self.kill)
        # what launchd gives a job, plus the scratch folders and short waits
        self.job = {"HOME": os.path.join(self.tmp, "home"), "TMUX_TMPDIR": self.tmux_dir, "FLEET_STATE": self.state,
                    "PATH": self.bin + ":" + os.environ["PATH"], "FLEET_TMUX_SOCKET_NAME": OWN,
                    "PYTHONDONTWRITEBYTECODE": "1", "FLEET_WAKE_QUIET": "0", "FLEET_WAKE_BACKOFF": "0.2",
                    "FLEET_WAKE_DEFER_MAX": "15", "FLEET_WAKE_ECHO_WAIT": "2", "FLEET_WAKE_SUBMIT_WAIT": "2",
                    "FLEET_RESUME_DIALOG_AFTER": "0"}

    def kill(self):
        was, tmux = os.environ.get("TMUX_TMPDIR"), os.environ.pop("TMUX", None)
        os.environ["TMUX_TMPDIR"] = self.tmux_dir
        try:
            kill_own_tmux(*self.socks)
        finally:
            for k, v in (("TMUX_TMPDIR", was), ("TMUX", tmux)):
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def env(self, **more):
        return dict(self.job, **more)

    def tm(self, sock, *args):
        return subprocess.run([TMUX, "-u", "-L", sock] + list(args), env=self.env(), stdout=subprocess.PIPE, text=True,
                              check=True).stdout.strip()

    def pane(self, sock, cmd, session="fleet"):
        if sock not in self.socks:
            self.socks.append(sock)
            guard_own_tmux(sock, self.tmux_dir, [self.tmp])
            return self.tm(sock, "-f", "/dev/null", "new-session", "-d", "-x", "120", "-y", "30", "-s", session, "-P", "-F",
                           "#{pane_id}", cmd)
        return self.tm(sock, "new-window", "-d", "-t", "=" + session + ":", "-P", "-F", "#{pane_id}", cmd)

    def script(self, name, sock):
        log = self.logs[name] = os.path.join(self.tmp, name + ".log")
        open(log, "w").close()
        path = os.path.join(self.state, "launch", name + ".sh")
        with open(path, "w") as f:
            f.write("exec env FLEET_STATE=%s FLEET_TMUX_SESSION=fleet FLEET_TMUX_SOCKET=%s LC_ALL=en_US.UTF-8 '%s' '%s' '%s'\n"
                    % (self.state, sock, sys.executable, STUB, log))
        return "bash " + path

    def lane(self, name, sock=OWN, cmd=None, **row):
        run = self.script(name, sock)
        pane = self.pane(sock, cmd or run)
        self.row(name, name=name, cli="claude", pane=pane, session_id="s-" + name, status="running", **row)
        if not cmd:
            self.assertTrue(wait(lambda: self.logged(name, "SIZE") and self.tm(sock, "capture-pane", "-p", "-t", pane)))
        return pane

    def row(self, lane, **kv):
        self.roster.setdefault(lane, {}).update(kv)
        tmp = os.path.join(self.state, "roster.tmp")
        with open(tmp, "w") as f:
            json.dump(self.roster, f)
        os.replace(tmp, os.path.join(self.state, "roster.json"))

    def logged(self, name, kind="SUBMIT"):
        with open(self.logs[name]) as f:
            return [ln.split(" ", 1)[1][len(kind) + 1:].strip() for ln in f if " %s:" % kind in ln]

    def inbox(self, name):
        try:
            with open(os.path.join(self.state, "inbox", name + ".jsonl")) as f:
                return [json.loads(ln) for ln in f]
        except OSError:
            return []

    def run_job(self, argv, **more):
        p = subprocess.run(argv, env=self.env(**more), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, text=True, timeout=60, cwd=self.tmp)
        return p.stdout

    def send(self, to, text, frm="job", **more):
        return self.run_job([sys.executable, "-c", SEND, frm, to, text], **more)

    def call(self, expr, **more):
        return self.run_job([sys.executable, "-c", CALL % expr], **more)

    def marker(self, name):
        try:
            with open(os.path.join(self.state, "wake", name + ".deferred")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def ends(self):
        """What the detached wakers said as they ended, one line each."""
        try:
            with open(os.path.join(self.state, "log", "wake-later.log")) as f:
                return [ln.strip() for ln in f if ln.strip() in ("woke", "notice", "not live", "nothing to wake", "gave up")]
        except OSError:
            return []

    def ended(self, n=1):
        self.assertTrue(wait(lambda: len(self.ends()) >= n), "%d waker(s) ended: %s" % (len(self.ends()), self.ends()))

    def one_wake(self, name, out=""):
        self.assertTrue(wait(lambda: self.logged(name)), "%s was never woken; the sender said: %s" % (name, out))
        self.assertTrue(wait(lambda: self.marker(name) is None))
        self.assertEqual(len(self.logged(name)), 1, self.logged(name))
        self.assertEqual(len(self.logged(name, "PASTE")), 1)

    def break_tmux(self):
        """tmux as the job sees it fails to list panes until the returned file is removed."""
        flag = os.path.join(self.tmp, "broken")
        open(flag, "w").close()
        path = os.path.join(self.bin, "tmux")
        with open(path, "w") as f:
            f.write("#!/bin/sh\nif [ -e %s ]; then case \" $* \" in *' list-panes '*) echo 'server busy' >&2; exit 1 ;; esac; fi\n"
                    "exec %s \"$@\"\n" % (flag, TMUX))
        os.chmod(path, 0o755)
        return flag


class FindsTheServerTest(Base):
    def ask(self, *cmd, **more):
        return self.run_job([os.path.join(KIT, "bin", cmd[0])] + list(cmd[1:]) + ["ask", "--what", "sign-in failed"], **more)

    def test_a_job_wakes_the_desk_beside_a_default_server_with_the_same_pane_id(self):
        pane = self.lane("AUTH", role="auth")
        self.assertEqual(self.pane("default", "sleep 999 # it's", session="plain"), pane)
        self.tm("default", "new-session", "-d", "-t", "fleet", "-s", "other")  # a session group called fleet
        self.one_wake("AUTH", self.ask("fleet-auth", FLEET_WAKE_SPAWN="0"))

    def test_a_job_wakes_the_desk_when_no_default_server_runs(self):
        self.lane("AUTH", role="auth")
        self.one_wake("AUTH", self.ask("fleet-auth", FLEET_WAKE_SPAWN="0"))

    def test_a_job_wakes_a_window_linked_into_a_second_session(self):
        self.lane("AUTH", role="auth")
        self.tm(OWN, "new-session", "-d", "-s", "second")
        self.tm(OWN, "link-window", "-s", "fleet:0", "-t", "second:5")
        self.one_wake("AUTH", self.ask("fleet-auth", FLEET_WAKE_SPAWN="0"))

    def test_a_fleet_on_a_socket_of_another_name_is_found_by_both_commands(self):
        for n, cmd in enumerate((("fleet-auth",), ("fleet", "auth"))):
            with self.subTest(cmd):
                if n:
                    self.kill()
                    self.setUp()
                self.lane("AUTH", sock="alpha", role="auth")
                self.pane("default", "sleep 999", session="plain")
                self.one_wake("AUTH", self.ask(*cmd, FLEET_WAKE_SPAWN="0"))

    def test_the_env_codex_gives_its_mcp_server_is_enough(self):
        self.lane("ROUTE", role="route")
        out = self.send("ROUTE", "done", "lane-a", FLEET_NAME="lane-a", FLEET_ROLE="worker", FLEET_DECIDE="DECIDE",
                        FLEET_WAKE_SPAWN="0")
        self.one_wake("ROUTE", out)

    def test_another_fleets_pane_with_the_same_id_and_lane_name_is_never_typed_into(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(os.path.join(other, "launch"))
        run = self.script("AUTH", "default")
        theirs = os.path.join(other, "launch", "AUTH.sh")
        shutil.copy(run.split(" ", 1)[1], theirs)
        pane = self.pane("default", "bash " + theirs)
        self.assertTrue(wait(lambda: self.logged("AUTH", "SIZE")))
        self.row("AUTH", name="AUTH", cli="claude", role="auth", pane=pane, session_id="s", status="running")
        self.send("AUTH", "hello", FLEET_WAKE_DEFER_MAX="1", FLEET_NO_REOPEN="1")
        self.ended(1)
        self.assertEqual(self.logged("AUTH", "PASTE"), [])

    def test_two_servers_with_this_fleets_panes_are_an_error_not_a_guess(self):
        run = self.script("a", "alpha")
        self.assertEqual(self.pane("alpha", run, session="x"), self.pane("beta", run, session="x"))
        self.script("b", "beta")
        for name in "ab":
            self.row(name, name=name, cli="claude", pane="%0", session_id=name, status="running")
        self.row("b", pane="%7")
        out = self.run_job([sys.executable, os.path.join(LIB, "fleet_tmux_socket.py"), "pick"])
        self.assertIn("more than one tmux server (alpha, beta)", out)
        self.assertIn("FAIL tmux socket", self.run_job([os.path.join(KIT, "bin", "fleet"), "ls"]))


class RetryTest(Base):
    def test_a_refused_wake_lands_once_tmux_answers_again(self):
        self.lane("desk")
        flag = self.break_tmux()
        out = [self.send("desk", "m%d" % i) for i in range(3)]  # three senders, one waker
        self.assertIn("server busy", out[0])
        self.assertIn("FAILED", out[0])
        self.assertTrue(self.marker("desk"))
        self.assertEqual(self.logged("desk", "PASTE"), [])
        os.unlink(flag)
        self.one_wake("desk", out[0])
        self.assertIsNone(self.marker("desk"))

    def test_a_waker_that_died_with_its_job_is_started_again_by_tick(self):
        self.lane("desk")
        flag = self.break_tmux()
        self.send("desk", "m", FLEET_WAKE_SPAWN="0")
        os.unlink(flag)
        self.assertEqual(self.logged("desk"), [])
        self.assertIn("[]", self.call("m.deferred_wake_tick()"))
        self.one_wake("desk")

    def test_at_the_limit_route_hears_once_and_nothing_goes_on(self):
        self.lane("ROUTE", role="route")
        self.lane("desk", cmd="sleep 999 # it's")  # a start command that can't be read: never provably the lane's
        self.send("desk", "first", FLEET_WAKE_DEFER_MAX="1")
        first = self.inbox("desk")[0]["id"]
        self.assertTrue(wait(lambda: self.inbox("ROUTE")), "ROUTE was never told")
        self.ended(1)
        for _ in range(2):
            self.assertIn("WARN wake: desk", self.call("m.deferred_wake_tick()", FLEET_WAKE_DEFER_MAX="1",
                                                       FLEET_WAKE_DEFER_WARN_MIN="0"))
        self.send("desk", "second", FLEET_WAKE_DEFER_MAX="1")
        self.ended(2)
        told = [r["text"] for r in self.inbox("ROUTE")]
        self.assertEqual(len(told), 1, told)
        self.assertIn("WAKE-DEFERRED desk ", told[0])
        self.assertIn(first, told[0])
        self.one_wake("ROUTE")

    def test_the_tries_are_bounded_too(self):
        self.lane("ROUTE", role="route")
        self.lane("desk", cmd="sleep 999 # it's")
        self.send("desk", "m", FLEET_WAKE_TRIES="2", FLEET_WAKE_DEFER_MAX="600")
        self.assertTrue(wait(lambda: self.inbox("ROUTE")))
        self.assertIn("2 tries", self.inbox("ROUTE")[0]["text"])

    def test_route_itself_never_warns_itself(self):
        self.lane("ROUTE", role="route", cmd="sleep 999 # it's")
        self.send("ROUTE", "m", FLEET_WAKE_DEFER_MAX="1")
        self.ended(1)
        self.assertEqual([r["text"] for r in self.inbox("ROUTE")], ["m"])

    def test_read_parked_or_held_meanwhile_ends_it_with_nothing_typed(self):
        def read():
            self.call("m.read_inbox('desk', False)")

        def held():
            with open(os.path.join(self.state, "desks-off.json"), "w") as f:
                json.dump({"DESK": {"at": "2026-01-01T00:00:00Z"}}, f)
        for n, (why, act) in enumerate((("read", read), ("parked", lambda: self.row("desk", status="parked")),
                                        ("held", held))):
            with self.subTest(why):
                if n:
                    self.kill()
                    self.setUp()
                self.lane("desk")
                flag = self.break_tmux()
                self.send("desk", "m")
                self.assertTrue(self.marker("desk"))
                act()
                self.ended(1)
                os.unlink(flag)
                self.assertIsNone(self.marker("desk"))
                self.call("m.deferred_wake_tick()")
                self.assertEqual(len(self.ends()), 1, self.ends())
                self.assertEqual(self.logged("desk", "PASTE"), [])

    def test_the_desk_that_never_gets_typed_keys_still_does_not(self):
        self.lane("DECIDE", role="decide")
        flag = self.break_tmux()
        self.send("DECIDE", "m", FLEET_DECIDE_UNREAD_MIN="600")
        os.unlink(flag)
        self.assertIsNone(self.marker("DECIDE"))
        self.call("m.deferred_wake_tick()")
        self.assertEqual(self.ends(), [])
        self.assertEqual(self.logged("DECIDE", "PASTE"), [])

    def test_enter_pressed_but_not_seen_is_never_typed_again_for_the_same_lines(self):
        self.lane("desk")
        got = self.run_job([sys.executable, "-c", "import sys; sys.path.insert(0, %r)" % LIB + """
import fleet_mesh as m
typed = []
m.type_wake = lambda *a, **k: typed.append(1) or (False, 'it may or may not have been sent')
m.deliver('job', 'desk', 'a')
m.wake_later('desk')
same = len(typed)
m._append_line(m._inbox_path('desk'), '{"id": "b", "from": "job", "text": "b"}')
m.wake_later('desk')
print('typed', same, len(typed))
"""], FLEET_WAKE_SPAWN="0", FLEET_WAKE_DEFER_MAX="1", FLEET_TMUX_SOCKET=OWN)
        self.assertIn("typed 1 1", got)  # the second waker starts with both lines there and still does not guess

    def test_a_failed_codex_queue_is_tried_again_and_queued_once(self):
        self.lane("desk")
        self.row("desk", cli="codex")
        codex, log = os.path.join(self.bin, "codex"), os.path.join(self.tmp, "codex.log")
        with open(codex, "w") as f:
            f.write("#!/bin/sh\necho x >> %s.n\n[ $(wc -l < %s.n) -gt 2 ] || { echo down >&2; exit 1; }\necho queued >> %s\n"
                    % (log, log, log))
        os.chmod(codex, 0o755)
        self.send("desk", "m", FLEET_CODEX_BIN=codex)
        self.assertTrue(wait(lambda: os.path.exists(log)), "never tried again")
        self.ended(1)
        self.call("m.deferred_wake_tick()")
        self.assertEqual(self.ends(), ["woke"])
        with open(log) as f:
            self.assertEqual(f.read().split(), ["queued"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
