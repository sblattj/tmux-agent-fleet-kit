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
                    "FLEET_WAKE_DEFER_MAX": "15", "FLEET_WAKE_ECHO_WAIT": "2", "FLEET_WAKE_SUBMIT_WAIT": "10",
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
        self.row(name, name=name, cli="claude", pane=pane, session_id="s-" + name, status="live", **row)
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
        self.assertFalse(wait(lambda: len(self.logged(name, "PASTE")) > 1, timeout=2), "woken twice")
        self.assertEqual(len(self.logged(name)), 1, self.logged(name))
        self.assertEqual(len(self.logged(name, "PASTE")), 1)

    def stub(self, name, body):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        return path

    def codex(self, first="", name="desk"):
        """A codex lane whose `codex queue` runs `first`, then writes one line to the returned log per queued message."""
        self.lane(name)
        self.row(name, cli="codex")
        log = os.path.join(self.tmp, "codex.log")
        self.job["FLEET_CODEX_BIN"] = self.stub("codex", "%s\necho queued >> %s\n" % (first, log))


        def queued():
            try:
                with open(log) as f:
                    return f.read().split()
            except OSError:
                return []
        return queued

    def break_tmux(self):
        """tmux as the job sees it fails to list panes until the returned file is removed."""
        flag = os.path.join(self.tmp, "broken")
        open(flag, "w").close()
        self.stub("tmux", "if [ -e %s ]; then case \" $* \" in *' list-panes '*) echo 'server busy' >&2; exit 1 ;; esac; fi\n"
                  "exec %s \"$@\"\n" % (flag, TMUX))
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
        self.row("AUTH", name="AUTH", cli="claude", role="auth", pane=pane, session_id="s", status="live")
        self.assertIn("reopen FAILED", self.send("AUTH", "hello", FLEET_NO_REOPEN="1"))
        self.assertIn("notice", self.call("m.note_deferred('AUTH', 'refused', refused=True) or m.wake_later('AUTH')",
                                          FLEET_WAKE_DEFER_MAX="1"))
        self.assertEqual(self.logged("AUTH", "PASTE"), [])

    def test_two_servers_with_this_fleets_panes_are_an_error_not_a_guess(self):
        run = self.script("a", "alpha")
        self.assertEqual(self.pane("alpha", run, session="x"), self.pane("beta", run, session="x"))
        self.script("b", "beta")
        for name in "ab":
            self.row(name, name=name, cli="claude", pane="%0", session_id=name, status="live")
        self.row("b", pane="%7")
        out = self.run_job([sys.executable, os.path.join(LIB, "fleet_tmux_socket.py"), "pick"])
        self.assertIn("more than one tmux server (alpha, beta)", out)
        self.assertIn("FAIL tmux socket", self.run_job([os.path.join(KIT, "bin", "fleet"), "ls"]))

    def shell(self, script, **more):
        """SCRIPT in the system's own bash (3.2 on a Mac), after sourcing the shell's socket pick."""
        env = dict({"PATH": os.environ["PATH"], "HOME": self.tmp, "TMUX_TMPDIR": self.tmp, "FLEET_STATE": self.tmp,
                    "FLEET_TMUX_SOCKET_NAME": "own"}, **more)
        return subprocess.run(["/bin/bash", "-c", 'set -euo pipefail; . "$0"; ' + script,
                               os.path.join(LIB, "fleet_tmux_socket.sh")],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_the_shell_pick_with_a_python_that_prints_too_much_or_nothing(self):
        with open(os.path.join(self.tmp, "roster.json"), "w") as f:
            json.dump({"desk": {"pane": "%0", "status": "live"}}, f)
        fake = os.path.join(self.tmp, "fake")
        os.makedirs(fake)
        for body, want in (("", "own"), ("echo hook on; echo alpha", "alpha"), ("echo default", ""),
                           ("echo half; exit 1", "own"), ("echo hook on; echo FAIL two; exit 3", None)):
            with open(os.path.join(fake, "python3"), "w") as f:
                f.write("#!/bin/sh\n%s\n" % body)
            os.chmod(os.path.join(fake, "python3"), 0o755)
            got = self.shell("fleet_tmux_socket_pick", PATH=fake + ":" + os.environ["PATH"])
            with self.subTest(body=body):
                if want is None:
                    self.assertEqual((1, "", "FAIL two\n"), (got.returncode, got.stdout, got.stderr))
                else:
                    self.assertEqual((0, want, ""), (got.returncode, got.stdout, got.stderr))

    def test_the_shell_pick_reads_a_long_roster_quickly(self):
        # bash 3.2 took 25 s for the last of 200 rows; every command without FLEET_TMUX_SOCKET waits for this
        rows = {"L%03d" % i: {"pane": None, "status": "parked", "why": "é" + "x" * 900} for i in range(200)}
        rows["L199"].update(pane="%7", status="live")
        with open(os.path.join(self.tmp, "roster.json"), "w") as f:
            json.dump(rows, f, indent=2, ensure_ascii=False)
        ask = 'fleet_tmux_socket_holds "$FLEET_STATE" "%s bash $FLEET_STATE/launch/L199.sh" && echo yes || echo no'
        begin = time.time()
        self.assertEqual("yes\n", self.shell(ask % "%7", LC_ALL="en_US.UTF-8").stdout)
        self.assertLess(time.time() - begin, 8)
        self.assertEqual("no\n", self.shell(ask % "%8").stdout)
        # a hundred lanes whose recorded ids are all others: python is asked after a few, not after all of them
        ask = ('P=; for i in $(seq 100 199); do P="$P%8 bash $FLEET_STATE/launch/L$i.sh"$\'\\n\'; done; '
               'fleet_tmux_socket_holds "$FLEET_STATE" "$P" && echo yes || echo no')
        begin = time.time()
        self.assertEqual("no\n", self.shell(ask, LC_ALL="en_US.UTF-8").stdout)
        self.assertLess(time.time() - begin, 8)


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
        # parked or held: it waits for the lane until its limit, and says nothing to ROUTE
        for n, (why, act) in enumerate((("read", read), ("parked", lambda: self.row("desk", status="parked")),
                                        ("held", held))):
            with self.subTest(why):
                if n:
                    self.kill()
                    self.setUp()
                self.lane("desk")
                flag = self.break_tmux()
                self.send("desk", "m", FLEET_WAKE_DEFER_MAX="4")
                self.assertTrue(self.marker("desk"))
                act()
                self.ended(1)
                os.unlink(flag)
                self.assertIsNone(self.marker("desk"))
                self.call("m.deferred_wake_tick()")
                self.assertEqual(len(self.ends()), 1, self.ends())
                self.assertEqual(self.logged("desk", "PASTE"), [])
                self.assertFalse(os.path.exists(os.path.join(self.state, "inbox", "ROUTE.jsonl")))

    def test_the_desk_that_never_gets_typed_keys_still_does_not(self):
        self.lane("DECIDE", role="decide")
        flag = self.break_tmux()
        self.send("DECIDE", "m", FLEET_DECIDE_UNREAD_MIN="600")
        os.unlink(flag)
        self.assertIsNone(self.marker("DECIDE"))
        self.call("m.deferred_wake_tick()")
        self.assertEqual(self.ends(), [])
        self.assertEqual(self.logged("DECIDE", "PASTE"), [])

    def in_process(self, body, **more):
        out = self.run_job([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n" % LIB + body],
                           **dict({"FLEET_WAKE_SPAWN": "0", "FLEET_WAKE_DEFER_MAX": "1", "FLEET_TMUX_SOCKET": OWN}, **more))
        return out.strip().splitlines()[-1]

    def test_enter_pressed_but_not_seen_is_never_typed_again_for_the_same_lines(self):
        self.lane("desk")
        self.assertEqual("typed 1 1 2", self.in_process("""
typed = []
m.type_wake = lambda *a, **k: typed.append(1) or (False, 'it may or may not have been sent')
m.deliver('job', 'desk', 'a', message_key='k')
m.wake_later('desk')
same = len(typed)
m.deliver('job', 'desk', 'a', message_key='k', wake_existing=True)  # a decision's own retry of the same line
again = len(typed)
m._append_line(m._inbox_path('desk'), '{"id": "b", "from": "job", "text": "b"}')  # its sender died before the wake
m.wake_later('desk')
print('typed', same, again, len(typed))
"""))

    def test_a_quiet_line_is_no_reason_to_send_a_maybe_sent_wake_again(self):
        self.lane("desk")
        for cli in ("claude", "codex"):
            with self.subTest(cli):
                self.row("desk", cli=cli)
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                shutil.rmtree(os.path.join(self.state, "wake"), True)
                self.assertEqual("1 1 2", self.in_process("""
import json
sent = []
def unseen(*a, **k):
    sent.append(1)
    return False, 'it ' + m.MAYBE_SENT
m.type_wake = unseen
run = m._run
m._run = lambda argv, *a, **k: unseen() if 'queue' in argv else run(argv, *a, **k)
m.deliver('job', 'desk', 'a')
m.deliver('job', 'desk', 'note', record_only=True)
m.wake_later('desk')
got = [len(sent)]
m._append_line(m._inbox_path('desk'), json.dumps({'id': 'n', 'from': 'x', 'text': 'n', 'via': 'native'}))
m.wake_later('desk')
got.append(len(sent))
m._append_line(m._inbox_path('desk'), json.dumps({'id': 'b', 'from': 'x', 'text': 'b'}))
m.wake_later('desk')
print(*got, len(sent))
"""))

    def test_a_new_lane_with_an_old_name_is_woken_from_its_first_message(self):
        self.lane("desk")
        os.makedirs(os.path.join(self.state, "wake"), exist_ok=True)
        with open(os.path.join(self.state, "wake", "desk.woken"), "w") as f:
            f.write("3")
        self.assertEqual("4", self.in_process("""
typed = []
def one(pane, note, cli=None, still=None, lane=None, landed=None, **k):
    if not still():
        return True, 'skipped (0 unread at fire time)'
    typed.append(1)
    landed()
    return True, 'typed'
m.type_wake = one
for n in range(4):
    m.deliver('job', 'desk', str(n))
print(len(typed))
"""))

    def test_opencode_goes_on_with_the_line_that_was_never_sent(self):
        self.lane("desk")
        self.row("desk", cli="opencode", port=1)
        self.assertEqual("a b b", self.in_process("""
import contextlib, json, urllib.error
posts = []
class Answer:
    getcode = staticmethod(lambda: 204)
def post(req, timeout=None):
    posts.append(json.loads(req.data)['parts'][0]['text'][-1])
    if len(posts) == 1:
        raise TimeoutError('timed out')
    if len(posts) == 2:
        raise urllib.error.URLError('refused')
    return contextlib.nullcontext(Answer)
m.urllib.request.urlopen = post
m.opencode_confirm = lambda name: set()
m.deliver('job', 'desk', 'a')
m.deliver('job', 'desk', 'b')
m.wake_later('desk')
print(*posts)
"""))

    def test_a_line_refused_while_a_waker_was_ending_keeps_its_retry(self):
        self.lane("desk")
        self.assertEqual("woke 1", self.in_process("""
import json
typed, settle, late = [], m.settle_box, []
m.type_wake = lambda *a, **k: typed.append(1) or (True, 'typed')
def look(to, entry):
    if not late:
        late.append(1)
        m._append_line(m._inbox_path('desk'), json.dumps({'id': 'a', 'from': 'job', 'text': 'a'}))
        m.note_deferred('desk', 'refused', refused=True, entry=entry)
    return settle(to, entry)
m.settle_box = look
print(m.wake_later('desk'), len(typed))
""", FLEET_WAKE_BACKOFF="0.1"))

    def test_tick_leaves_a_refused_wake_of_a_parked_lane_until_its_limit(self):
        # its waker may have been started a moment ago and hold no lock yet
        self.lane("desk")
        self.row("desk", status="parked")
        self.assertEqual("True False", self.in_process("""
import json
m._append_line(m._inbox_path('desk'), json.dumps({'id': 'a', 'from': 'job', 'text': 'a'}))
m.note_deferred('desk', 'refused', refused=True)
m.deferred_wake_tick()
young = bool(m._deferred('desk'))
import os
os.environ['FLEET_WAKE_DEFER_MAX'] = '0'
m.deferred_wake_tick()
print(young, bool(m._deferred('desk')))
""", FLEET_WAKE_DEFER_MAX="60"))

    def test_an_enter_taken_late_is_not_typed_again(self):
        self.lane("desk")
        self.assertEqual("typed 1", self.in_process("""
typed = []
real = m._deliver_text
m._deliver_text = lambda *a, **k: typed.append(1) or real(*a, **k)
run = m._run  # Enter goes nowhere in time, and the clearing keys then find the box as they left it: empty
m._run = lambda argv: (True, 'ok') if argv[-1] == 'Enter' else run(argv)
m.deliver('job', 'desk', 'a')
m.wake_later('desk')
print('typed', len(typed))
""", FLEET_WAKE_SUBMIT_WAIT="0.3"))

    def test_a_line_that_cannot_be_read_does_not_spin(self):
        self.lane("desk")
        self.row("desk", cli="opencode", port=1)
        self.assertEqual("notice True", self.in_process("""
import time
m._append_line(m._inbox_path('desk'), '{"id": "a", "fro')
m.note_deferred('desk', 'refused', refused=True)
looks = []
real = m.load_roster
m.load_roster = lambda *a, **k: looks.append(1) or real(*a, **k)
got = m.wake_later('desk')
print(got, len(looks) < 40)
"""))

    def test_opencode_queued_or_unanswered_prompts_are_not_posted_again(self):
        self.lane("desk")
        self.row("desk", cli="opencode", port=1)
        for name, first, held, want in (("refused, then sent", "urllib.error.URLError('refused')", False, 2),
                                        ("no answer in time", "TimeoutError('timed out')", False, 1),
                                        ("queued in a running turn", "urllib.error.URLError('refused')", True, 1)):
            with self.subTest(name):
                shutil.rmtree(os.path.join(self.state, "inbox"), True)
                shutil.rmtree(os.path.join(self.state, "wake"), True)
                self.assertEqual("posts %d" % want, self.in_process("""
import contextlib, urllib.error
posts = []
class Answer:
    getcode = staticmethod(lambda: 204)
def post(req, timeout=None):
    posts.append(1)
    if len(posts) == 1:
        raise %s
    return contextlib.nullcontext(Answer)
m.urllib.request.urlopen = post
m.opencode_confirm = lambda name: {0} if %r else set()
m.deliver('job', 'desk', 'a')
m.wake_later('desk')
m.wake_later('desk')
print('posts', len(posts))
""" % (first, held)))

    def test_opencode_posts_the_refused_line_not_the_one_that_got_through(self):
        self.lane("desk")
        self.row("desk", cli="opencode", port=1)
        self.assertEqual("a b b", self.in_process("""
import contextlib, json, urllib.error
posts = []
class Answer:
    getcode = staticmethod(lambda: 204)
def post(req, timeout=None):
    posts.append(json.loads(req.data)['parts'][0]['text'][-1])
    if len(posts) == 2:
        raise urllib.error.URLError('refused')
    return contextlib.nullcontext(Answer)
m.urllib.request.urlopen = post
m.opencode_confirm = lambda name: set()
m.deliver('job', 'desk', 'a')
m.deliver('job', 'desk', 'b')
m.wake_later('desk')
print(*posts)
"""))

    def test_a_repeated_wake_stops_once_the_waker_got_there(self):
        queued = self.codex()
        self.in_process("""
real, m._run = m._run, lambda argv: (False, 'exit 1: down')
m.deliver('job', 'desk', 'a', message_key='k')
m._run = real
m.wake_later('desk')
m.deliver('job', 'desk', 'a', message_key='k', wake_existing=True)
import fleet_call_probes
fleet_call_probes.send('desk', 'a', 'k')
print('ok')
""")
        self.assertEqual(queued(), ["queued"])

    def test_a_codex_queue_that_timed_out_is_not_queued_again(self):
        queued = self.codex()
        self.in_process("""
real = m._run
def slow(argv):
    real(argv)
    return False, 'timeout after 15s'
m._run = slow
m.deliver('job', 'desk', 'a')
m.wake_later('desk')
print('ok')
""")
        self.assertEqual(queued(), ["queued"])

    def test_a_later_message_that_gets_through_ends_the_retry(self):
        flag = os.path.join(self.tmp, "down")
        open(flag, "w").close()
        queued = self.codex("[ ! -e %s ] || exit 1" % flag)
        self.send("desk", "a", FLEET_WAKE_BACKOFF="3")
        self.assertTrue(self.marker("desk"))
        os.unlink(flag)
        self.send("desk", "b")
        self.assertIsNone(self.marker("desk"))
        self.ended(1)
        self.assertEqual(self.ends(), ["nothing to wake"])
        self.assertEqual(queued(), ["queued"])

    def test_a_new_refusal_after_everything_was_read_is_a_new_deferral(self):
        self.lane("desk")
        self.assertEqual("True True False", self.in_process("""
import json
def note():
    m.note_deferred('desk', 'refused', refused=True)
    return m._deferred('desk')
def add(i):
    m._append_line(m._inbox_path('desk'), json.dumps({'id': i, 'from': 'job', 'text': i}))
add('a')
rec = note()
rec.update(since='2026-01-01T00:00:00Z', alerted='2026-01-01T00:00:00Z')
m._atomic_write(m._deferred_path('desk'), json.dumps(rec))
add('b')
kept = note()['since'] == '2026-01-01T00:00:00Z'
m._move_cursor('desk', 2)
add('c')
new = note()
print(kept, new['since'] > '2026-01-01T00:00:00Z', 'alerted' in new)
"""))

    def test_a_live_lane_the_reopen_could_not_see_is_tried_again(self):
        self.lane("desk")
        self.in_process("""
m.stopped = lambda *a: True
m.reopen_or_heal = lambda f, t, e: (None, e, m.ALREADY_LIVE + ': exit 1')
m.deliver('job', 'desk', 'a')
print('ok')
""")
        self.assertTrue((self.marker("desk") or {}).get("refused"))

    def test_a_guess_made_while_tmux_was_down_is_dropped_on_the_next_try(self):
        self.lane("desk", sock="alpha")
        self.pane("default", "sleep 999", session="plain")
        flag = self.break_tmux()
        self.send("desk", "m")
        path = os.path.join(self.state, "wake", "desk.deferred")
        first = os.stat(path).st_mtime_ns
        self.assertTrue(wait(lambda: os.stat(path).st_mtime_ns != first), "the waker never tried")  # and it guessed
        os.unlink(flag)
        self.one_wake("desk")

    def test_tick_leaves_a_running_waker_alone(self):
        self.lane("desk")
        flag = self.break_tmux()
        self.send("desk", "m")
        self.assertEqual("0", self.in_process("""
import fcntl
def running():
    with open(m._waker_lock_path("desk"), "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
end = m.time.time() + 10
while not running() and m.time.time() < end:  # its waker takes the lock a moment after the sender ends
    m.time.sleep(0.05)
spawned = []
m.spawn_waker = lambda to: spawned.append(to)
m.deferred_wake_tick()
print(len(spawned))
""", FLEET_WAKE_DEFER_MAX="15"))
        os.unlink(flag)
        self.one_wake("desk")

    def test_a_lane_on_the_move_is_woken_when_it_is_back(self):
        self.lane("desk")
        flag = self.break_tmux()
        self.send("desk", "m", FLEET_WAKE_BACKOFF="0.2")
        moving = os.path.join(self.state, "moves", "desk")
        os.makedirs(moving)
        open(os.path.join(moving, "transaction.json"), "w").close()
        os.unlink(flag)
        self.assertFalse(wait(lambda: self.ends() or self.logged("desk", "PASTE"), timeout=1.5))
        shutil.rmtree(moving)
        self.one_wake("desk")

    def test_a_lane_parked_for_a_moment_is_woken_when_it_is_back(self):
        pane = self.lane("desk")
        flag = self.break_tmux()
        self.send("desk", "m", FLEET_WAKE_BACKOFF="0.2")
        self.row("desk", status="parked")
        os.unlink(flag)
        self.call("m.deferred_wake_tick()")
        self.assertTrue(self.marker("desk"), "tick dropped what the waker still works from")
        self.assertFalse(wait(lambda: self.ends() or self.logged("desk", "PASTE"), timeout=1.5))
        self.row("desk", status="live", pane=pane)
        self.one_wake("desk")

    def test_a_newer_line_gets_the_full_time_and_route_still_hears_of_the_first(self):
        self.lane("desk")
        self.assertEqual("notice True 1 1", self.in_process("""
import json, time
m.type_wake = lambda *a, **k: (False, 'down')
m.not_own_pane = lambda *a, **k: None
def add(i, **more):
    m._append_line(m._inbox_path('desk'), json.dumps(dict({'id': i, 'from': 'job', 'text': i}, **more)))
add('a')
m.note_deferred('desk', 'refused', refused=True)
tell, told, begin, sleep = m.deliver, [], time.time(), time.sleep
m.deliver = lambda frm, to, text, **k: told.append(time.time() - begin)
added = []
def pause(s):
    sleep(s)
    if not added and time.time() - begin > 2:
        added.append(time.time() - begin)
        add('b')
    if len(added) == 1 and time.time() - begin > added[0] + 1:
        added.append(time.time() - begin)
        add('c', quiet='record-only')  # asks for no wake, so it buys no time
m.time.sleep = pause
got = m.wake_later('desk')
took = time.time() - begin
# 3 s from b, and not 3 s from c; ROUTE heard of a at a's own limit, before the end
print(got, took - added[0] >= 2.9 and took - added[1] < 3, len(told), int(3 <= told[0] < took - 1))
""", FLEET_WAKE_DEFER_MAX="3", FLEET_WAKE_BACKOFF="0.2"))

    def test_a_waker_that_waited_for_the_pane_sees_the_wake_may_have_landed(self):
        self.lane("desk")
        self.assertEqual("typed 1 None", self.in_process("""
import json
typed = []
m._type_wake_locked = lambda pane, note, cli, still, *a, **k: (
    (typed.append(1) or (False, 'it ' + m.MAYBE_SENT)) if still() else (True, 'skipped (0 unread at fire time)'))
m._append_line(m._inbox_path('desk'), json.dumps({'id': 'a', 'from': 'job', 'text': 'a'}))
entry = m.load_roster()['desk']
real = m._PaneLock
class Lock(real):  # the first one through is another sender, right before this one gets the lock
    def __enter__(self):
        if m._PaneLock is Lock:
            m._PaneLock = real
            m.type_pointer('job', 'desk', entry, m._wake_needed)
        return super().__enter__()
m._PaneLock = Lock
ok, why = m.type_pointer('job', 'desk', entry, m._wake_needed)
print('typed', len(typed), ok)
"""))

    def test_a_cli_move_wakes_for_what_the_old_session_did_not_read(self):
        self.codex()
        self.send("desk", "a")
        self.row("desk", cli="claude")
        self.call("__import__('fleet_move').mesh_wake('desk', False)", FLEET_TMUX_SOCKET=OWN)
        self.one_wake("desk")

    def test_an_agy_dialog_is_never_typed_into_by_the_waker(self):
        self.lane("desk", cmd="printf 'Terms of Service\\n'; sleep 999")
        self.row("desk", cli="agy")
        self.assertEqual("typed 0", self.in_process("""
typed = []
m.not_own_pane = lambda *a, **k: None
m.type_wake = lambda *a, **k: typed.append(1) or (True, 'ok')
m.deliver('job', 'desk', 'a')
m.wake_later('desk')
print('typed', len(typed))
"""))

    def test_a_repeat_of_a_line_its_waker_woke_for_queues_nothing(self):
        def fail():
            return "if [ ! -e %s/once ]; then touch %s/once; echo busy >&2; exit 1; fi" % (self.tmp, self.tmp)
        with self.subTest("an answer sent again"):
            queued = self.codex(fail())
            self.send("desk", "answer")
            self.ended()
            self.assertIn("its wake has landed", self.call("__import__('fleet_decisions').rewake('job', 'desk', 'answer')"))
            self.assertEqual(["queued"], queued())
        with self.subTest("the live-call notice"):
            self.kill()
            self.setUp()
            queued = self.codex(fail(), "INBOX")
            src = os.path.join(self.tmp, "call.jsonl")
            with open(src, "w") as f:
                f.write(json.dumps({"meta": {"started": int(time.time()) - 5, "updated": time.time(), "ended": False,
                                             "stale": False}}) + "\n")
            poll = ("[__import__('listen_sources.live_intake', fromlist=['x']).Intake(lambda t: True)"
                    ".ingest(__import__('pathlib').Path(%r)), len(m._read_lines(m._inbox_path('INBOX')))][1]" % src)
            self.assertEqual("1", self.call(poll).strip().splitlines()[-1])
            self.ended()
            self.assertEqual("1", self.call(poll).strip().splitlines()[-1])
            self.assertEqual(["queued"], queued())

    def test_a_sender_and_the_waker_never_queue_at_the_same_time(self):
        def job(code, *argv):
            p = subprocess.Popen([sys.executable, "-c", code] + list(argv), env=self.env(FLEET_WAKE_SPAWN="0"),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.addCleanup(p.stdout.close)
            self.addCleanup(p.wait)
            self.addCleanup(p.kill)
            return p
        waker = CALL % "m.wake_later('desk')"
        for who, first, second, says in (
                ("a newer line's sender is at it", (SEND, "job", "desk", "L2"), (waker,), "nothing to wake"),
                ("the waker is at it", (waker,), (CALL % "m.wake('job', 'desk', 'L1', m.load_roster()['desk'])",), "skipped")):
            with self.subTest(who):
                if says == "skipped":
                    self.kill()
                    self.setUp()
                tries, go = os.path.join(self.tmp, "n"), os.path.join(self.tmp, "go")
                queued = self.codex("echo x >> %s\n[ $(($(wc -l < %s))) != 1 ] || { echo busy >&2; exit 1; }\n"
                                    "while [ ! -e %s ]; do sleep 0.05; done" % (tries, tries, go))

                def tried():
                    with open(tries) as f:
                        return f.read().count("x")
                self.send("desk", "L1", FLEET_WAKE_SPAWN="0")
                one = job(*first)
                self.assertTrue(wait(lambda: tried() == 2))
                two = job(*second)
                self.assertFalse(wait(lambda: tried() > 2, timeout=2), "both at once")
                open(go, "w").close()
                one.wait(20)
                self.assertIn(says, two.communicate(timeout=20)[0])
                self.assertEqual(["queued"], queued())

    def test_a_sender_that_comes_after_the_waker_queues_nothing(self):
        queued = self.codex()
        self.row("desk", status="parked")
        self.assertEqual("1 1 1", self.in_process("""
def back(frm, to, entry):  # the row is live as soon as the pane is there; the launcher itself ends later
    roster = m.load_roster()
    roster["desk"]["status"] = "live"
    with open(m.os.path.join(m.state_dir(), "roster.json"), "w") as f:
        m.json.dump(roster, f)
    m.note_deferred("desk", "refused", refused=True)
    m.wake_later("desk")
    return "reopened desk; ", roster["desk"], ""
m.reopen_or_heal = back
def queued():
    return len(open(%r).read().split())
m.deliver("job", "desk", "a", message_id="k")
got = [queued()]
m.deliver("job", "desk", "a", message_id="k", wake_duplicate=True)
got.append(queued())
m.wake("job", "desk", "a", m.load_roster()["desk"])  # a caller that does not know the id
print(*got, queued())
""" % os.path.join(self.tmp, "codex.log")))
        self.assertEqual(["queued"], queued())

    def test_a_repeat_after_a_reopen_wakes_the_new_session(self):
        for says in ("m.deliver('job', 'desk', 'a', message_id='k', wake_duplicate=True)",
                     "m.deliver('job', 'desk', 'a', message_key='k', wake_existing=True)",
                     "__import__('fleet_decisions').rewake('job', 'desk', 'a')",
                     "__import__('fleet_decisions').rewake('job', 'desk', 'words no line has')"):
            with self.subTest(says):
                self.kill()
                self.setUp()
                queued = self.codex()
                self.call("m.deliver('job', 'desk', 'a', %s='k')" % ("message_key" if "message_key" in says else "message_id"))
                self.assertEqual(["queued"], queued())
                self.row("desk", status="parked")
                self.in_process("""
m.reopen_or_heal = lambda frm, to, entry: ("reopened desk; ", dict(entry, status="live", session_id="new"), None)
print(%s)
""" % says)
                self.assertEqual(["queued"] * 2, queued())

    def test_a_late_acp_answer_covers_only_the_lines_before_it(self):
        self.codex()
        self.row("desk", transport="acp")
        self.assertEqual("1 1", self.in_process("""
import fleet_acp_host
def request(to, msg, timeout):  # the host queued it; its answer comes after the agent read, and after one more line
    with open(m._cursor_path("desk"), "w") as f:
        f.write("1")
    m._append_line(m._inbox_path("desk"), m.json.dumps({"id": "b", "at": m.now(), "from": "x", "text": "L2"}))
    return {"ok": True, "queued": 1}
fleet_acp_host.request = request
m.acp_alive = lambda name: True
m.deliver("job", "desk", "L1")
print(m._woken("desk"), m._wake_needed("desk")[0])
"""))

    def test_two_lines_with_one_id_both_get_a_wake(self):
        """Two senders chose their id in the same second, with the same number of lines there; the first line was read."""
        queued = self.codex()
        self.assertEqual("1", self.in_process("""
m.now = lambda: "2030-01-02T03:04:05Z"
m._append_line(m._inbox_path("desk"), m.json.dumps({"id": m.now() + "-desk-2", "at": m.now(), "from": "a", "text": "L1"}))
with open(m._cursor_path("desk"), "w") as f:
    f.write("1")
m.deliver("b", "desk", "L2")
print(len({m.json.loads(line)["id"] for line in m._read_lines(m._inbox_path("desk"))}))
"""))
        self.assertEqual(["queued"], queued())

    def test_what_an_earlier_lane_of_that_name_was_woken_for_counts_for_nothing(self):
        queued = self.codex()
        os.makedirs(os.path.join(self.state, "wake"), exist_ok=True)
        with open(os.path.join(self.state, "wake", "desk.woken"), "w") as f:
            f.write("2")
        self.call("m.deliver('job', 'desk', 'a note', record_only=True)")
        self.assertEqual([], queued())
        self.send("desk", "L2")
        self.assertEqual(["queued"], queued())
        self.send("desk", "L3")
        self.assertEqual("3", self.call("m._woken('desk')").strip().splitlines()[-1])

    def old_count(self, n):
        os.makedirs(os.path.join(self.state, "wake"), exist_ok=True)
        with open(os.path.join(self.state, "wake", "desk.woken"), "w") as f:
            f.write(str(n))

    def test_an_old_count_does_not_cover_a_later_line_once_there_are_that_many(self):
        queued = self.codex()
        os.makedirs(os.path.join(self.state, "inbox"), exist_ok=True)
        with open(os.path.join(self.state, "inbox", "desk.jsonl"), "a") as f:  # an older kit wrote these two
            for n in "12":
                f.write(json.dumps({"id": n, "at": "2026-01-01T00:00:00Z", "from": "x", "to": "desk", "text": n}) + "\n")
        self.old_count(3)
        self.send("desk", "L3")
        self.assertEqual(["queued"], queued())

    def test_an_old_count_does_not_cover_a_table_notice(self):
        queued = self.codex()
        self.old_count(1)
        self.call("__import__('fleet_table')._write_notice('desk', [{'token': 'abc'}], 'back')")
        self.assertEqual("0", self.call("m._woken('desk')").strip().splitlines()[-1])
        self.call("__import__('fleet_table')._wake('desk', 'T1')")
        self.assertEqual(["queued"], queued())

    def test_an_acp_desk_that_takes_its_prompt_counts_as_woken(self):
        self.codex(name="DECIDE")
        self.row("DECIDE", transport="acp", role="decide")
        self.assertEqual("1", self.in_process("""
import fleet_acp_host
fleet_acp_host.request = lambda to, msg, timeout: {"ok": True, "queued": 1}
m.acp_alive = lambda name: True
m.deliver("job", "DECIDE", "L1")
print(m._woken("DECIDE"))
"""))

    @unittest.skipIf(os.geteuid() == 0, "root writes anywhere")
    def test_a_wake_folder_it_cannot_write_to_costs_no_wake(self):
        queued = self.codex()
        folder = os.path.join(self.state, "wake")
        os.makedirs(folder, exist_ok=True)
        os.chmod(folder, 0o555)
        try:
            self.send("desk", "L1")
        finally:
            os.chmod(folder, 0o755)
        self.assertEqual(["queued"], queued())

    def test_senders_that_mark_at_the_same_time_keep_the_highest_count(self):
        self.codex()
        self.assertEqual("40", self.in_process("""
import threading
for n in range(40):
    m._append_line(m._inbox_path("desk"), m.json.dumps({"id": str(n), "at": m.now(), "from": "x", "text": "t"}))
read, other, real = threading.Event(), threading.Event(), m._woken
def woken(to):
    got = real(to)
    if threading.current_thread() is older and not read.is_set():
        read.set()
        other.wait(1)  # the newer mark lands here when nothing keeps the two apart
    return got
m._woken = woken
older = threading.Thread(target=lambda: m.mark_woken("desk", 1))
older.start()
read.wait(20)
m.mark_woken("desk", 40)
other.set()
older.join(20)
print(real("desk"))
"""))

    def test_a_native_line_near_the_end_of_an_older_retry_is_still_woken_for(self):
        for read in (False, True):
            with self.subTest(read=read):
                if read:
                    self.kill()
                    self.setUp()
                self.lane("desk")
                self.assertEqual("woke 1", self.in_process("""
typed = []
broken = True
own, m.not_own_pane = m.not_own_pane, lambda to, entry: "tmux is busy" if broken else own(to, entry)
m.type_wake = lambda *a, **k: typed.append(1) or k["landed"]() or (True, "typed")
m.deliver("job", "desk", "L1")
m._append_line(m._inbox_path("desk"), m.json.dumps({"id": "b", "at": m.now(), "from": "x", "text": "L2", "native": "pending"}))
if %r:
    with open(m._cursor_path("desk"), "w") as f:
        f.write("1")
start = m.time.time()
sleep = m.time.sleep
def nap(s):
    global broken
    if m.time.time() - start > 2:  # past the older line's limit, inside the newer one's grace
        broken = False
    sleep(s)
m.time.sleep = nap
print(m.wake_later("desk"), len(typed))
""" % read, FLEET_NATIVE_GRACE="4"))

    def test_what_a_maybe_sent_wake_covers_never_shrinks(self):
        self.lane("desk")
        self.assertEqual("True True 2 False", self.in_process("""
import json
path, entry = m._inbox_path("desk"), m.load_roster()["desk"]
def line(**kv):
    m._append_line(path, json.dumps(dict({"id": m.uuid.uuid4().hex, "at": m.now(), "from": "job", "to": "desk", "text": "x"}, **kv)))
line(); line()
m.note_deferred("desk", m.MAYBE_SENT, refused=True, entry=entry, upto=2)
was = m.maybe_sent("desk", entry)
line(native="pending")  # its own SendMessage may still land
grace = m.maybe_sent("desk", entry)
m.note_deferred("desk", m.MAYBE_SENT, refused=True, entry=entry, upto=1)
lines = m._deferred("desk")["maybe"]["lines"]
m.os.environ["FLEET_NATIVE_GRACE"] = "0"
print(was, grace, lines, m.maybe_sent("desk", entry))
"""))

    def test_a_waker_that_waits_for_a_busy_box_takes_on_the_wake_refused_meanwhile(self):
        """The lane moves to Codex while it waits, and the first queue there fails: that sender's waker found this one."""
        pane = self.lane("desk")
        self.job.update(FLEET_WAKE_BACKOFF="0.3")
        self.tm(OWN, "send-keys", "-t", pane, "-l", "human text")
        self.assertTrue(wait(lambda: "human text" in self.tm(OWN, "capture-pane", "-p", "-t", pane)))
        self.assertIn("deferred", self.send("desk", "m"))
        self.assertTrue(wait(lambda: self.marker("desk")))
        self.assertFalse(self.marker("desk").get("refused"))
        calls = os.path.join(self.tmp, "calls")
        self.job["FLEET_CODEX_BIN"] = self.stub("codex", 'echo x >> %s\n[ $(wc -l < %s) -gt 1 ]\n' % (calls, calls))
        self.row("desk", cli="codex", session_id="new")
        self.assertIn("retrying", self.send("desk", "n"))
        self.ended()
        # on a busy machine that sender's own waker starts after this one is done, and finds nothing left to wake for
        self.assertIn(self.ends(), (["woke"], ["woke", "nothing to wake"]))
        with open(calls) as f:
            self.assertEqual(2, len(f.readlines()))

    def test_a_failed_codex_queue_is_tried_again_and_queued_once(self):
        n = os.path.join(self.tmp, "n")
        queued = self.codex("echo x >> %s; [ $(wc -l < %s) -gt 2 ] || { echo down >&2; exit 1; }" % (n, n))
        self.send("desk", "m")
        self.assertTrue(wait(queued), "never tried again")
        self.ended(1)
        self.call("m.deferred_wake_tick()")
        self.assertEqual(self.ends(), ["woke"])
        self.assertEqual(queued(), ["queued"])


# the fleet's pause as `fleet pause` leaves it, and the part of `fleet resume` that sends what it held (lib/fleet_pause.py)
PAUSE = "__import__('fleet_pause').write({'since': '2030-01-01T00:00:00Z', 'by': 'test'})"
RESUME = "(__import__('os').unlink(__import__('fleet_pause').path()), __import__('fleet_pause').flush(resume=True))"


class PausedFleetTest(Base):
    """A pause holds the retry of a refused wake too, and the resume brings that wake once (issues #1053 and #1060)."""

    def refused_then_paused(self, name):
        out = self.send(name, "m")
        self.assertIn("FAILED", out)
        self.call(PAUSE)
        held = "held: "
        log = os.path.join(self.state, "log", "wake-later.log")

        def stopped():
            with open(log) as f:
                return any(ln.startswith(held) for ln in f)
        self.assertTrue(wait(stopped), "its waker goes on in a paused fleet")

    def test_a_typed_wake(self):
        self.lane("desk")
        flag = self.break_tmux()
        self.refused_then_paused("desk")
        os.unlink(flag)  # it could land now
        self.assertIn("deferred", self.call("m.wake('job', 'desk', 'm', m.load_roster()['desk'])"))
        self.call("m.deferred_wake_tick()")
        self.assertFalse(wait(lambda: self.logged("desk", "PASTE"), timeout=2), "typed into a paused lane")
        out = self.call(RESUME)
        self.one_wake("desk", out)
        self.assertEqual(os.listdir(os.path.join(self.state, "pause-held")).count("desk.json"), 0, out)

    def test_a_typed_wake_still_refused_at_the_resume(self):
        self.lane("desk")
        flag = self.break_tmux()
        self.refused_then_paused("desk")
        self.assertIn("FAILED", self.call(RESUME))
        os.unlink(flag)
        self.assertTrue(wait(lambda: self.logged("desk")), "the wake was lost")
        self.call("__import__('fleet_pause').flush(automatic=True)")  # the next tick finds its pointer sent already
        self.one_wake("desk")
        self.assertFalse(os.path.exists(os.path.join(self.state, "pause-held", "desk.json")))

    def test_a_codex_queue(self):
        down = os.path.join(self.tmp, "down")
        open(down, "w").close()
        queued = self.codex("[ ! -e %s ] || { echo down >&2; exit 1; }" % down)
        self.refused_then_paused("desk")
        os.unlink(down)
        self.assertFalse(wait(queued, timeout=2), "queued into a paused lane")
        out = self.call(RESUME)
        self.assertTrue(wait(queued), out)
        self.call("m.deferred_wake_tick()")
        self.assertFalse(wait(lambda: len(queued()) > 1, timeout=2), "queued twice")

    def test_a_pause_that_begins_while_a_sender_waits_its_turn(self):
        """wake() has looked for a pause already and waits for the lane's channel; the send itself looks again."""
        queued = self.codex()
        out = self.call("""[exec("""
"""'class L(m._ChannelLock):\\n'"""
"""' def __enter__(self):\\n'"""
"""'  import fleet_pause\\n'"""
"""'  fleet_pause.write(dict(since="2030-01-01T00:00:00Z", by="test"))\\n'"""
"""'  return super().__enter__()\\n'"""
"""'m._ChannelLock = L'), m.wake('job', 'desk', 'm', m.load_roster()['desk'])][1]""")
        self.assertIn("deferred", out)
        self.assertEqual(queued(), [])
        self.assertTrue(os.path.exists(os.path.join(self.state, "pause-held", "desk.json")), "nothing for the resume to send")



if __name__ == "__main__":
    unittest.main(verbosity=2)
