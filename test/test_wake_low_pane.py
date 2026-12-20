"""Wake pointers a low pane hides, and the piles they left (issue #1019).

Claude Code draws no input box in a pane under 6 rows, and one row of it looks like an empty prompt. The typed wake took
that for an empty box, pasted its pointer, never saw it, sent no Enter, and pasted the next one behind it. Twelve of them
then showed as one long text once the pane was tall again, which the short reader called a person's text.

Real tmux on a private socket, a scratch FLEET_STATE, and test/stubs/claude-low-box in both panes of an 86x50 window, the
desk layout on a narrow screen: the lane `lowdesk` on top in one row, a neighbour under it. A real client is attached
through a pty, so "someone is typing" is real client activity.
"""
import fcntl
import importlib.util
import json
import os
import pty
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
STUB = os.path.join(ROOT, "test", "stubs", "claude-low-box")
LANE = "lowdesk"

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)

_N = [0]


def ptr(i, frm="alpha"):
    return "[fleet] message from %s: run peer_inbox to read it (sent 2026-01-01T00:00:%02dZ)" % (frm, i)


def _wait(pred, timeout=8.0, step=0.03):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class Base(unittest.TestCase):
    def start(self, rows=1, mode="insert", cols=86, high=50, client=False, vim=True, status=1):
        """rows: the lane's pane height; 0 = the lane has the window to itself."""
        _N[0] += 1
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "wakelow-*"), "fleetlow")  # #913
        self.sock = "fleetlow-%d-%d" % (os.getpid(), _N[0])
        self.tmp = tempfile.mkdtemp(prefix="wakelow-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "launch"))
        self.hidden = os.path.join(self.tmp, "hidden")
        settings = os.path.join(self.tmp, "settings.json")
        with open(settings, "w") as f:
            json.dump({"editorMode": "vim"} if vim else {}, f)
        env = {"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_NAME": "alpha",
               "FLEET_DECIDE": "DECISIONS", "FLEET_ROUTE": "ORCHESTRATOR",
               "FLEET_CLAUDE_JSON": os.path.join(self.tmp, "claude.json"), "FLEET_CLAUDE_SETTINGS": settings,
               "FLEET_WAKE_DEFER_MAX": "3", "FLEET_WAKE_BACKOFF": "0.2", "FLEET_WAKE_QUIET": "0",
               "FLEET_WAKE_INFLIGHT_MAX": "1", "FLEET_WAKE_ECHO_WAIT": "0.6", "FLEET_WAKE_SUBMIT_WAIT": "1",
               "FLEET_NATIVE_GRACE": "120", "CLAUDECODE": "", "FLEET_WAKE_SPAWN": "0",
               "FLEET_RESUME_DIALOG_AFTER": "0"}
        saved = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.addCleanup(shutil.rmtree, self.tmp, True)
        guard_own_tmux(self.sock, None, [self.tmp])
        self.addCleanup(kill_own_tmux, self.sock)
        self.logs, self.status = {}, status
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", str(cols),
                        "-y", str(high), self.cmd(LANE, mode)], check=True)
        self.tm("set-option", "-g", "status", "off")
        self.pane = self.tm("display-message", "-p", "-t", "w", "#{pane_id}").strip()
        self.other = None
        if rows:
            self.other = self.tm("split-window", "-v", "-P", "-F", "#{pane_id}", "-t", self.pane,
                                 self.cmd("neighbour", "insert")).strip()
            self.tm("resize-pane", "-t", self.pane, "-y", str(rows))
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({LANE: {"name": LANE, "cli": "claude", "mode": "prompt", "pane": self.pane, "session_id": "u-1",
                              "port": None, "status": "running"}}, f)
        if client:
            self.attach(cols, high)
        if rows:
            self.assertEqual(self.rows(), rows, "the pane under test is not low: " + self.layout())
        self.assertTrue(_wait(lambda: self.rows() in self.sizes()[-1:] if rows else self.sizes()), "stub never drew")
        self.assertTrue(_wait(lambda: self.tm("capture-pane", "-p", "-t", self.pane).strip()), "stub drew nothing")
        self.before = self.layout()

    def cmd(self, name, mode):
        log = self.logs[name] = os.path.join(self.tmp, name + ".log")
        open(log, "w").close()
        script = os.path.join(self.state, "launch", name + ".sh")
        with open(script, "w") as f:
            f.write("exec env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 STATUS=%d '%s' '%s' '%s' %s '%s'\n" % (
                self.status, sys.executable, STUB, log, mode, self.hidden if name == LANE else ""))
        return "bash '%s'" % script

    def attach(self, cols, high):
        pid, self.tty = pty.fork()
        if pid == 0:
            os.environ["TERM"] = "xterm-256color"
            os.environ.pop("TMUX", None)
            # before tmux starts: a client that comes in at 80x24 first leaves the low pane with a share of the new rows
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", high, cols, 0, 0))
            os.execvp("tmux", ["tmux", "-L", self.sock, "attach", "-t", "w"])

        def drain():
            while True:
                try:
                    if not os.read(self.tty, 65536):
                        return
                except OSError:
                    return
        threading.Thread(target=drain, daemon=True).start()

        def gone():
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        self.addCleanup(gone)
        self.assertTrue(_wait(lambda: self.tm("list-clients", "-F", "#{client_name}").strip()), "no client attached")
        self.assertTrue(_wait(lambda: self.tm("display-message", "-p", "-t", self.pane, "#{window_width}x#{window_height}")
                              .strip() == "%dx%d" % (cols, high)), self.layout())

    def tm(self, *args):
        return subprocess.run(["tmux", "-u", "-L", self.sock] + list(args), stdout=subprocess.PIPE,
                              universal_newlines=True, check=True).stdout

    def layout(self):
        return self.tm("display-message", "-p", "-t", self.pane, "#{window_layout}").strip()

    def rows(self):
        return int(self.tm("display-message", "-p", "-t", self.pane, "#{pane_height}"))

    def logged(self, kind, name=LANE):
        with open(self.logs[name]) as f:
            return [ln.split(" ", 1)[1][len(kind) + 1:].rstrip("\n") for ln in f if " %s:" % kind in ln]

    def sizes(self):
        return [int(n) for n in self.logged("SIZE")]

    def grows(self):
        s = self.sizes()
        return sum(1 for a, b in zip(s, s[1:]) if a < 6 <= b)

    def paste(self, text, pane=None):
        self.tm("set-buffer", "-b", "t", "--", text)
        self.tm("paste-buffer", "-p", "-d", "-b", "t", "-t", pane or self.pane)

    def keys(self, *keys):
        self.tm("send-keys", "-t", self.pane, *keys)

    def put(self, *texts):
        """Text already in the box before the wake: each a paste of its own."""
        n = len(self.logged("PASTE"))
        for t in texts:
            self.paste(t)
        self.assertTrue(_wait(lambda: len(self.logged("PASTE")) == n + len(texts)))
        with open(self.logs[LANE]) as f:
            self.seen = len(f.read().splitlines())

    def box(self):
        """What the box really holds: the pane made tall, then one Enter, then what the stub logged."""
        if self.other:
            self.tm("kill-pane", "-t", self.other)
            self.other = None
        n = len(self.logged("SUBMIT"))
        self.paste("|")  # an empty box logs no SUBMIT; the mark makes every read answer
        self.assertTrue(_wait(lambda: "|" in self.logged("PASTE")))
        self.keys("Enter")
        self.assertTrue(_wait(lambda: len(self.logged("SUBMIT")) > n))
        return self.logged("SUBMIT")[-1].replace("|", "", 1)

    def unread(self, n=1):
        path = os.path.join(self.state, "inbox", LANE + ".jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            for i in range(n):
                f.write(json.dumps({"id": "m%d" % i, "from": "alpha", "to": LANE, "text": "t%d" % i,
                                    "at": mesh.now()}) + "\n")

    def wake(self, still=None, note=None):
        return mesh.type_wake(self.pane, note or ptr(59), "claude", still, LANE)


class LowPaneTest(Base):
    def test_one_row_pane_is_grown_for_one_wake_and_put_back(self):
        for mode in ("insert", "normal"):
            with self.subTest(mode):
                self.start(1, mode, client=True)
                self.assertEqual(self.wake(), (True, "ok"))
                self.assertEqual(self.logged("SUBMIT"), [ptr(59)])
                self.assertEqual(self.layout(), self.before)
                self.assertEqual(self.grows(), 1)
                self.assertEqual(self.box(), "")

    def test_several_messages_in_a_row_cost_one_grow_and_one_pointer(self):
        self.start(1, client=True)
        os.environ["FLEET_WAKE_SPAWN"] = "1"
        for i in range(6):
            mesh.deliver("alpha", LANE, "message %d" % i)
        self.assertTrue(_wait(lambda: self.logged("SUBMIT")))
        self.assertTrue(_wait(lambda: self.opt("@fleet_unread"), timeout=12), "no notice for the later ones")
        self.assertEqual(len(self.logged("PASTE")), 1)
        self.assertEqual(len(self.logged("SUBMIT")), 1)
        self.assertEqual(self.grows(), 1)
        self.assertEqual(self.layout(), self.before)
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        self.assertEqual(len(mesh.read_inbox(LANE, False)), 6)  # the lane read them: the next batch may grow again
        mesh.deliver("alpha", LANE, "later")
        self.assertEqual(len(self.logged("SUBMIT")), 2)
        self.assertEqual(self.grows(), 2)

    def opt(self, name):
        return subprocess.run(["tmux", "-L", self.sock, "show-options", "-pqv", "-t", self.pane, name],
                              stdout=subprocess.PIPE, universal_newlines=True).stdout.strip()

    def test_someone_typing_in_the_other_pane_is_not_disturbed(self):
        self.start(1, client=True)
        os.environ["FLEET_WAKE_QUIET"] = "2"
        self.tm("select-pane", "-t", self.other)
        stop, typed = threading.Event(), []

        def typing():
            while not stop.is_set():
                typed.append("abcdefghij"[len(typed) % 10])
                os.write(self.tty, typed[-1].encode())
                time.sleep(0.1)
        th = threading.Thread(target=typing)
        th.start()
        try:
            self.assertTrue(_wait(lambda: len(typed) > 3))
            end = time.time() + 3
            while time.time() < end:
                ok, why = self.wake()
                self.assertIsNone(ok)
                self.assertIn("typing in this window", why)
                self.assertEqual(self.layout(), self.before)
            self.assertEqual(self.sizes()[-1], 1)
            self.assertEqual((self.grows(), self.logged("PASTE")), (0, []))
        finally:
            stop.set()
            th.join()
        got = _wait(lambda: self.wake()[0], timeout=8, step=0.2)  # quiet again: the wake goes, nothing typed is lost
        self.assertIs(got, True)
        self.assertEqual(self.logged("SUBMIT"), [ptr(59)])
        self.assertEqual(self.layout(), self.before)
        os.write(self.tty, b"\r")
        self.assertTrue(_wait(lambda: self.logged("SUBMIT", "neighbour")))
        self.assertEqual(self.logged("SUBMIT", "neighbour"), ["".join(typed)])

    def test_typing_that_starts_during_the_grow_loses_no_key(self):
        self.start(1, client=True)
        self.tm("select-pane", "-t", self.other)
        stop, typed = threading.Event(), []

        def typing():
            while not stop.is_set():
                typed.append("abcdefghij"[len(typed) % 10])
                os.write(self.tty, typed[-1].encode())
                time.sleep(0.01)
        th = threading.Thread(target=typing)
        th.start()
        try:
            self.assertEqual(self.wake(), (True, "ok"))
        finally:
            stop.set()
            th.join()
        self.assertEqual(self.layout(), self.before)
        self.assertEqual(self.tm("display-message", "-p", "-t", "w", "#{pane_id}").strip(), self.other)
        os.write(self.tty, b"\r")
        self.assertTrue(_wait(lambda: self.logged("SUBMIT", "neighbour")))
        self.assertEqual(self.logged("SUBMIT", "neighbour"), ["".join(typed)])
        self.assertEqual(self.logged("SUBMIT"), [ptr(59)])

    def test_a_pane_that_cannot_grow_gets_a_notice_and_no_paste(self):
        for why, setup in (("alone", lambda: None), ("zoomed", lambda: self.tm("resize-pane", "-Z", "-t", self.other)),
                           ("off", lambda: os.environ.__setitem__("FLEET_WAKE_GROW", "0")),
                           ("scrolled back", lambda: self.tm("copy-mode", "-t", self.other))):
            with self.subTest(why):
                self.start(0 if why == "alone" else 1, high=4 if why == "alone" else 50)
                self.addCleanup(os.environ.pop, "FLEET_WAKE_GROW", None)
                setup()
                before = self.layout()
                self.unread()
                self.assertEqual(mesh.wake_later(LANE), "notice")
                self.assertEqual(self.logged("PASTE"), [])
                self.assertEqual(self.grows(), 0)
                self.assertEqual(self.layout(), before)
                self.assertEqual(self.opt("@fleet_unread"), "1 from alpha")

    def test_the_layout_comes_back_after_an_error_a_timeout_and_a_kill(self):
        self.start(1)
        real = mesh._deliver_text

        def broken(*a):
            self.assertGreaterEqual(self.rows(), 6)
            raise RuntimeError("broken")
        mesh._deliver_text = broken
        try:
            with self.assertRaises(RuntimeError):
                self.wake()
        finally:
            mesh._deliver_text = real
        self.assertEqual(self.layout(), self.before)

        self.start(1)
        open(self.hidden, "w").close()  # the box never draws
        self.assertIsNone(self.wake()[0])
        self.assertEqual(self.grows(), 1)
        self.assertEqual(self.layout(), self.before)
        self.assertIsNone(self.wake()[0])
        self.assertEqual(self.grows(), 1)  # and no second grow for the same messages

        self.start(1)
        code = ("import importlib.util,sys,time;s=importlib.util.spec_from_file_location('m',%r);m=importlib.util."
                "module_from_spec(s);s.loader.exec_module(m);m._deliver_text=lambda *a:time.sleep(60);"
                "m.type_wake(%r,%r,'claude',None,%r)" % (MESH, self.pane, ptr(59), LANE))
        p = subprocess.Popen([sys.executable, "-c", code], env=dict(os.environ, FLEET_WAKE_GROW_MAX="1.5"))
        self.assertTrue(_wait(lambda: self.rows() >= 6))
        p.kill()
        p.wait()
        self.assertTrue(_wait(lambda: self.layout() == self.before, timeout=10), self.layout())

    def test_the_layout_watcher_waits_and_a_wake_waits_for_it(self):
        self.start(1)
        seen = []
        real = mesh._deliver_text
        lock = os.path.join(self.state, "desk-layout.lock")

        def look(*a):
            with open(lock, "a") as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except OSError:
                    seen.append("held")
            return real(*a)
        mesh._deliver_text = look
        try:
            self.assertEqual(self.wake(), (True, "ok"))
        finally:
            mesh._deliver_text = real
        self.assertEqual(seen, ["held"])
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertIsNone(self.wake()[0])
        self.assertEqual(self.grows(), 1)

    def test_a_resized_window_still_gives_the_pane_its_rows_back(self):
        self.start(1)
        real = mesh._deliver_text

        def resized(*a):
            self.tm("resize-window", "-t", "w", "-x", "90", "-y", "44")
            return real(*a)
        mesh._deliver_text = resized
        try:
            self.wake()
        finally:
            mesh._deliver_text = real
        self.assertEqual(self.rows(), 1)

    def test_text_of_the_ui_into_a_low_pane_is_refused(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_claude_box
        self.start(1)
        with self.assertRaises(fleet_claude_box.NotSent):
            fleet_claude_box.send(lambda *a: mesh._run(mesh._tmux_argv(*a)), mesh, self.pane, LANE, "hello", True,
                                  (86, 1), lambda t: mesh._deliver_text(self.pane, t, True), vim=True)
        self.assertEqual(self.logged("PASTE"), [])

    def test_no_wake_is_typed_when_nothing_is_unread(self):
        self.start(1)
        ok, why = self.wake(still=lambda: False)
        self.assertTrue(ok and why.startswith("skipped"), why)
        self.assertEqual((self.grows(), self.logged("PASTE")), (0, []))


class PileTest(Base):
    """Pointers already in the box, in a pane tall enough to show it."""

    def test_a_pile_of_pointers_goes_out_as_one(self):
        for n, cols, high, mode in ((1, 85, 50, "insert"), (2, 85, 50, "insert"), (3, 85, 50, "normal"),
                                    (12, 85, 50, "insert"), (12, 85, 50, "normal"), (12, 86, 16, "insert"),
                                    (12, 40, 30, "insert"), (5, 86, 9, "insert"), (40, 85, 50, "insert")):
            with self.subTest((n, cols, high, mode)):
                self.start(0, mode, cols, high)
                self.put(*[ptr(i) for i in range(n)])
                ok, why = self.wake()
                self.assertIs(ok, True, why)
                self.assertEqual(len(self.logged("SUBMIT")), 1)
                self.assertIn(self.logged("SUBMIT")[0], [ptr(i) for i in range(n)] + [ptr(59)])
                self.assertEqual(self.box(), "")

    def test_a_pile_in_a_one_row_pane(self):
        for mode, status in (("insert", 1), ("normal", 1), ("insert", 6), ("normal", 6)):
            with self.subTest((mode, status)):
                self.start(1, mode, status=status)
                self.put(*[ptr(i) for i in range(12)])
                ok, why = self.wake()
                self.assertIs(ok, True, why)
                self.assertEqual(len(self.logged("SUBMIT")), 1)
                self.assertEqual(self.logged("SUBMIT")[0].count("[fleet]"), 1)
                self.assertEqual(self.grows(), 1)
                self.assertEqual(self.layout(), self.before)
                self.assertEqual(self.box(), "")

    def test_a_pile_nobody_needs_is_taken_out(self):
        self.start(0)
        self.put(*[ptr(i) for i in range(12)])
        ok, why = self.wake(still=lambda: False)
        self.assertTrue(ok and why.startswith("skipped"), why)
        self.assertEqual(self.logged("SUBMIT"), [])
        self.assertEqual(self.box(), "")

    def test_busy_then_idle_sends_one(self):
        self.start(0, cols=85)
        open(self.hidden, "w").close()
        self.unread()
        for i in range(4):
            mesh.deliver("alpha", LANE, "m")
        self.assertEqual(len(self.logged("PASTE")), 1)
        os.remove(self.hidden)
        self.assertEqual(mesh.wake_later(LANE), "woke")
        self.assertEqual(len(self.logged("SUBMIT")), 1)
        self.assertEqual(self.logged("SUBMIT")[0].count("[fleet]"), 1)

    def test_a_persons_text_is_never_sent_or_lost(self):
        P, two = ptr(1), ptr(1) + ptr(2)
        long = "please look at the second page first " * 14
        for name, parts, left in (
                ("before", ["half a line", P], "half a line"), ("before a pile", ["half a line"] + [P] * 12, "half a line"),
                ("after", [P, "half a line"], "half a line"), ("after two", [two, "half a line"], "half a line"),
                ("between", [P, "half a line", P], "half a line"), ("long, before", [long.strip(), P], long.strip()),
                ("alone", ["half a line"], "half a line"),
                ("in the middle", ["half ", P, "a line"], "half " + P + "a line"),
                ("a torn one", [P, P[:30]], P[:30].strip()), ("quoted", ["see: " + P[:40]], "see: " + P[:40])):
            for mode in ("insert", "normal"):
                with self.subTest((name, mode)):
                    self.start(0, mode)
                    self.put(*parts)
                    self.assertIsNone(self.wake()[0])
                    self.assertEqual(self.logged("SUBMIT"), [])
                    got = self.box()
                    if mode == "normal" and name in ("after", "after two", "between", "a torn one"):  # not cut into there
                        self.assertIn(left, got)
                    else:
                        self.assertEqual(got, left)

    def test_a_persons_text_in_a_one_row_pane(self):
        for mode, status in (("insert", 1), ("normal", 1), ("insert", 6), ("normal", 6)):
            with self.subTest((mode, status)):
                self.start(1, mode, status=status)
                self.put("half a line", ptr(1), ptr(2))
                self.assertIsNone(self.wake()[0])
                self.assertIsNone(self.wake()[0])
                self.assertEqual((self.logged("SUBMIT"), self.grows()), ([], 1))
                self.assertEqual(self.layout(), self.before)
                self.assertEqual(self.box(), "half a line")

    def test_a_key_typed_next_to_a_fresh_pointer(self):
        for where in ("before", "after"):
            with self.subTest(where):
                self.start(0)
                real = mesh._deliver_text

                def both(pane, note, paste):
                    if where == "before":
                        self.paste("wait")
                    got = real(pane, note, paste)
                    if where == "after":
                        self.paste("wait")
                    return got
                mesh._deliver_text = both
                try:
                    self.assertIsNone(self.wake()[0])
                finally:
                    mesh._deliver_text = real
                self.assertIsNone(self.wake()[0])
                self.assertEqual(self.logged("SUBMIT"), [])
                self.assertEqual(self.box(), "wait")

    def test_a_cursor_moved_into_the_pile_stops_the_clearing(self):
        self.start(0)
        self.put("half a line", ptr(1), ptr(2))
        self.keys("-N", "30", "Left")
        self.assertIsNone(self.wake()[0])
        self.assertEqual(self.box().replace(ptr(1), "").replace("|", ""), "half a line" + ptr(2))

    def test_sender_names_with_a_colon_or_an_at(self):
        for frm in ("side:ab12", "ROUTE@other"):
            with self.subTest(frm):
                self.start(0)
                self.put(ptr(1, frm), ptr(2, frm))
                self.assertIs(self.wake(note=ptr(59, frm))[0], True)
                self.assertEqual(len(self.logged("SUBMIT")), 1)
                self.assertEqual(self.box(), "")

    def test_pointers_that_name_the_inbox_file(self):
        long = ptr(1) + " (no peer_inbox tool? read /tmp/some/where/inbox/lowdesk.jsonl)"
        for parts, left in (([long] * 3, ""), (["half a line", long, long], "half a line"), ([long, "half a line"], "half a line")):
            with self.subTest(left):
                self.start(0)
                self.put(*parts)
                self.assertTrue(self.wake(still=lambda: False)[0] or left)
                self.assertEqual((self.logged("SUBMIT"), self.box()), ([], left))

    def test_a_pane_too_narrow_to_show_one_pointer_whole(self):
        for mode in ("insert", "normal"):
            with self.subTest(mode):
                self.start(0, mode, cols=26, high=14)
                self.assertEqual(self.wake(), (True, "ok"))
                self.assertEqual(self.logged("SUBMIT"), [ptr(59)])

    def test_vim_mode_without_its_footer_is_unknown_not_normal(self):
        rule = "\u2500" * 40
        old, mesh._claude_vim = mesh._claude_vim, lambda: True
        try:
            self.assertFalse(mesh._vim_normal("\u276f \n%s" % rule, 0))
            self.assertFalse(mesh._vim_normal("\u276f \n%s\n\n" % rule, 0))
            self.assertTrue(mesh._vim_normal("\u276f \n%s\n  status\n" % rule, 0))
        finally:
            mesh._claude_vim = old


if __name__ == "__main__":
    unittest.main(verbosity=2)
