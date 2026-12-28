"""At most one unsent wake pointer per pane (issue #618).

A lane's pane took every pasted `[fleet] message from X: run peer_inbox to read it` into its input box, but the box
read empty to the kit, so each paste was logged "in flight, not typed again" and, once the 30 s in-flight hold ran
out, the waker pasted another. Thirty-one pointers sat in the box and reached the lane later as one message.

Real tmux on a private socket (`tmux -L fleetpile-<pid>-<n>`), never the live fleet's server, and a scratch
FLEET_STATE. The pane runs test/stubs/hidden-box-prompt: while its HIDDEN file exists the box takes keys without
drawing them, and when HIDDEN goes away the box is submitted as one line. Every paste it takes is logged.
"""
import importlib.util
import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
STUB = os.path.join(ROOT, "test", "stubs", "hidden-box-prompt")
POINTER = "[fleet] message from alpha: run peer_inbox to read it"

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)

_N = [0]


def _wait(pred, timeout=8.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class WakePointerPileupTest(unittest.TestCase):
    def setUp(self):
        _N[0] += 1
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "wakepile-*"), "fleetpile")  # #913
        self.sock = "fleetpile-%d-%d" % (os.getpid(), _N[0])
        self.tmp = tempfile.mkdtemp(prefix="wakepile-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.log = os.path.join(self.tmp, "box.log")
        self.hidden = os.path.join(self.tmp, "hidden")
        open(self.log, "w").close()
        self.env = {"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_NAME": "alpha",
                    "FLEET_DECIDE": "DECISIONS", "FLEET_ROUTE": "ORCHESTRATOR",
                    "FLEET_CLAUDE_JSON": os.path.join(self.tmp, "claude.json"),
                    "FLEET_CLAUDE_SETTINGS": os.path.join(self.tmp, "claude.json"),  # not the settings of whoever runs this
                    "FLEET_CLAUDE_HOME": os.path.join(self.tmp, "claude"),
                    # short clocks: the old in-flight hold (1 s) runs out several times while the box is hidden
                    "FLEET_WAKE_DEFER_MAX": "8", "FLEET_WAKE_BACKOFF": "0.2", "FLEET_WAKE_QUIET": "0",
                    "FLEET_WAKE_INFLIGHT_MAX": "1", "FLEET_WAKE_ECHO_WAIT": "0.3", "FLEET_WAKE_SUBMIT_WAIT": "1",
                    "FLEET_NATIVE_GRACE": "120", "CLAUDECODE": "", "FLEET_WAKE_SPAWN": "1"}
        self._saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        with open(self.env["FLEET_CLAUDE_JSON"], "w") as f:
            json.dump({"editorMode": "normal"}, f)
        guard_own_tmux(self.sock, None, [self.tmp])  # #913: TERM, HUP, INT or exit stops the server, removes the dir
        self.addCleanup(kill_own_tmux, self.sock)  # registered before the server starts, so setUp failures reap too
        subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", "new-session", "-d", "-s", "w", "-x", "160",
                        "-y", "30", self.lane_cmd()], check=True)
        self.pane = self.tm("display-message", "-p", "-t", "w", "#{pane_id}").strip()
        roster = {"cl": {"name": "cl", "cli": "claude", "mode": "prompt", "pane": self.pane,
                         "session_id": "u-1", "port": None, "status": "running"}}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.assertTrue(_wait(lambda: self.cursor_line().startswith("❯")), "control: stub prompt never drew")

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.stop_wakers()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def opt(self, name):
        p = subprocess.run(["tmux", "-L", self.sock, "show-options", "-p", "-v", "-t", self.pane, name],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        return p.stdout.strip()

    def wakers(self):
        """pids of this test's detached wakers: matched by this test's own FLEET_STATE in their environment."""
        out = subprocess.run(["pgrep", "-f", "fleet_mesh.py wake-later cl"], stdout=subprocess.PIPE,
                             universal_newlines=True).stdout.split()
        mine = []
        for pid in out:
            env = subprocess.run(["ps", "eww", "-o", "command=", "-p", pid], stdout=subprocess.PIPE,
                                 universal_newlines=True).stdout
            if ("FLEET_STATE=%s " % self.state) in env:
                mine.append(pid)
        return mine

    def stop_wakers(self):
        for pid in self.wakers():
            subprocess.run(["kill", pid], stderr=subprocess.DEVNULL)

    def lane_cmd(self):
        """The pane command, started from the lane's own launch script the way the launcher does (issue #388)."""
        script = os.path.join(self.state, "launch", "cl.sh")
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w") as f:
            f.write("exec env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 python3 '%s' '%s' '%s'\n"
                    % (STUB, self.log, self.hidden))
        return "bash '%s'" % script

    def tm(self, *args):
        return subprocess.run(["tmux", "-L", self.sock] + list(args), stdout=subprocess.PIPE,
                              universal_newlines=True, check=True).stdout

    def cursor_line(self):
        cy = self.tm("display-message", "-p", "-t", self.pane, "#{cursor_y}").strip()
        return self.tm("capture-pane", "-p", "-t", self.pane, "-S", cy, "-E", cy).rstrip("\n").rstrip()

    def lines(self, kind):
        with open(self.log) as f:
            return [ln[len(kind) + 1:].rstrip("\n") for ln in f if ln.startswith(kind + ":")]

    def inbox_lines(self):
        with open(os.path.join(self.state, "inbox", "cl.jsonl")) as f:
            return [json.loads(ln)["text"] for ln in f if ln.strip()]

    def hide(self):
        open(self.hidden, "w").close()

    def show(self):
        os.remove(self.hidden)

    def test_busy_box_gets_one_pointer_not_one_per_retry(self):
        self.hide()
        for i in range(5):
            mesh.deliver("alpha", "cl", "message %d" % i)
            time.sleep(0.4)
        self.assertTrue(_wait(lambda: self.lines("PASTE"), timeout=5), "control: no pointer was ever pasted")
        time.sleep(4.0)  # several of the old 1 s in-flight holds run out while the box stays hidden
        pastes = self.lines("PASTE")
        self.show()  # the turn ends: whatever the box holds goes in as one message
        sub = _wait(lambda: self.lines("SUBMIT"), timeout=5)
        joined = sub[0] if sub else ""
        n = joined.count(POINTER)
        print("RESULT busy-box: pastes=%d pointers-in-submitted-message=%d" % (len(pastes), n))
        self.assertEqual(len(pastes), 1, "the box took %d pointers while it read empty, not one" % len(pastes))
        self.assertEqual(n, 1, "the lane got %d pointers in one message, not one: %r" % (n, joined[:200]))
        self.assertEqual(self.inbox_lines(), ["message %d" % i for i in range(5)], "a real message was lost")

        # the lane reads its inbox; a message that comes later wakes it at once, with one pointer
        self.assertEqual(len(mesh.read_inbox("cl", False)), 5)
        open(self.log, "w").close()
        mesh.deliver("alpha", "cl", "later")
        later = _wait(lambda: self.lines("SUBMIT"), timeout=5)
        print("RESULT later-message: submitted=%r" % (later,))
        self.assertTrue(len(later) == 1 and later[0].count(POINTER) == 1,
                        "a message after the box cleared did not wake the lane once: %r" % (later,))

    def test_a_box_hidden_past_the_bound_gets_a_notice_not_a_second_pointer(self):
        os.environ["FLEET_WAKE_DEFER_MAX"] = "2"
        self.hide()
        for i in range(3):
            mesh.deliver("alpha", "cl", "message %d" % i)
            time.sleep(0.3)
        self.assertTrue(self.wakers(), "control: no waker of this test was found running before the bound")
        badge = _wait(lambda: self.opt("@fleet_unread"), timeout=10)
        gone = _wait(lambda: not self.wakers(), timeout=10)
        pastes = self.lines("PASTE")
        print("RESULT past-bound: pastes=%d @fleet_unread=%r wakers-left=%r" % (len(pastes), badge, self.wakers()))
        self.assertEqual(len(pastes), 1, "the box took %d pointers before the bound, not one" % len(pastes))
        self.assertTrue(badge, "no notice was left once the bound passed")
        self.assertTrue(gone, "a waker still runs after the bound")

    def test_nothing_unread_releases_the_hold_without_an_inbox_read(self):
        """A SendMessage copy of every line reached the lane (nothing unread, the read cursor never moved): once the
        paste had its time to draw, the hold ends, so the next message wakes the lane at once."""
        self.hide()
        mesh.deliver("alpha", "cl", "first")
        self.assertTrue(_wait(lambda: self.lines("PASTE"), timeout=5), "control: no pointer was pasted")
        with open(os.path.join(self.state, "inbox", "cl.jsonl")) as f:
            ids = [json.loads(ln)["id"] for ln in f if ln.strip()]
        os.makedirs(os.path.dirname(mesh._native_path("cl")), exist_ok=True)
        with open(mesh._native_path("cl"), "a") as f:
            f.write("".join("read:%s\n" % i for i in ids))
        released = _wait(lambda: not os.path.exists(mesh._inflight_path(self.pane)), timeout=8)
        self.assertTrue(released, "the hold outlived a lane with nothing unread")
        self.stop_wakers()
        self.show()
        _wait(lambda: self.lines("SUBMIT"), timeout=5)
        open(self.log, "w").close()
        res = mesh.deliver("alpha", "cl", "second")
        sub = _wait(lambda: self.lines("SUBMIT"), timeout=5)
        print("RESULT native-read: deliver=%r submitted=%r" % (res, sub))
        self.assertTrue(len(sub) == 1 and sub[0].count(POINTER) == 1, "the next message did not wake the lane once")

    def test_idle_lane_is_woken_at_once(self):
        t0 = time.time()
        res = mesh.deliver("alpha", "cl", "hello")
        sub = _wait(lambda: self.lines("SUBMIT"), timeout=5)
        print("RESULT idle: deliver=%r submitted=%r after %.1fs" % (res, sub, time.time() - t0))
        self.assertTrue(len(sub) == 1 and sub[0].count(POINTER) == 1, "an idle lane was not woken with one pointer")
        self.assertIn("wake via tmux send-keys ok", res)

    def test_hold_does_not_outlive_the_pane_process(self):
        """Pane ids get reused: a hold left by a paste into the old process never silences the new one."""
        self.hide()
        mesh.deliver("alpha", "cl", "first")
        self.assertTrue(_wait(lambda: self.lines("PASTE"), timeout=5), "control: no pointer was pasted")
        self.stop_wakers()
        os.remove(self.hidden)
        self.tm("respawn-pane", "-k", "-t", self.pane, self.lane_cmd())
        self.assertTrue(_wait(lambda: self.cursor_line() == "❯"), "control: respawned stub never drew")
        open(self.log, "w").close()
        res = mesh.deliver("alpha", "cl", "second")
        sub = _wait(lambda: self.lines("SUBMIT"), timeout=5)
        print("RESULT respawned: deliver=%r submitted=%r" % (res, sub))
        self.assertTrue(len(sub) == 1 and sub[0].count(POINTER) == 1,
                        "a hold from the pane's old process blocked the new one's wake: %r" % (sub,))
        self.assertNotIn("in flight", res, "the new pane process waited on the old one's hold")

    def says(self, status):
        """Claude Code's own record of the lane's session."""
        d = os.path.join(self.tmp, "claude", "sessions")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "1.json"), "w") as f:
            json.dump({"pid": os.getpid(), "sessionId": "u-1", "name": "cl", "status": status}, f)

    def lost_paste(self):
        """A CLI that has only just started throws the first paste away: the box is empty, and stays so."""
        self.hide()
        mesh.deliver("alpha", "cl", "first")
        self.assertTrue(_wait(lambda: self.lines("PASTE"), timeout=5), "control: no pointer was pasted")
        self.tm("send-keys", "-t", self.pane, "C-u")

    def test_a_pointer_lost_as_the_lane_started_is_typed_once_more(self):
        self.says("idle")
        self.lost_paste()
        again = _wait(lambda: len(self.lines("PASTE")) > 1, timeout=6)
        self.assertTrue(again, "the lane waits on a pointer that is gone")
        time.sleep(3.0)  # the new one stays unseen too: several holds of 1 s run out
        self.assertEqual(len(self.lines("PASTE")), 2, "it is typed once more, not every time a hold runs out")

    def test_a_second_typing_that_tmux_refuses_is_still_to_come(self):
        self.says("idle")
        self.lost_paste()
        self.stop_wakers()
        time.sleep(1.2)
        real, mesh._deliver_text = mesh._deliver_text, lambda *a: (False, "tmux said no")
        self.addCleanup(setattr, mesh, "_deliver_text", real)
        note = POINTER
        res = mesh.type_wake(self.pane, note, "claude", still=lambda: True, lane="cl")
        self.assertEqual(res, (False, "tmux said no"), "control: the second typing was tried")
        mesh._deliver_text = real
        time.sleep(1.2)  # another hold runs out
        mesh.type_wake(self.pane, note, "claude", still=lambda: True, lane="cl")
        self.assertTrue(_wait(lambda: len(self.lines("PASTE")) == 2, timeout=3), "a pointer that was never typed keeps the next one out")

    def test_a_second_typing_that_may_have_landed_is_not_typed_a_third_time(self):
        self.says("idle")
        self.lost_paste()
        self.stop_wakers()
        time.sleep(1.2)
        real, mesh._deliver_text = mesh._deliver_text, lambda *a: (False, "timeout after 15s")
        self.addCleanup(setattr, mesh, "_deliver_text", real)
        res = mesh.type_wake(self.pane, POINTER, "claude", still=lambda: True, lane="cl")
        self.assertEqual(res[0], False, "control: the second typing was tried: %r" % (res,))
        mesh._deliver_text = real
        time.sleep(1.2)
        mesh.type_wake(self.pane, POINTER, "claude", still=lambda: True, lane="cl")
        time.sleep(0.5)
        self.assertEqual(len(self.lines("PASTE")), 1)

    def test_a_dead_waker_is_replaced_after_the_warning_too(self):
        self.says("busy")
        self.hide()
        mesh.deliver("alpha", "cl", "first")
        self.stop_wakers()
        mesh.note_deferred("cl", "busy")
        with open(mesh._deferred_path("cl")) as f:
            rec = json.load(f)
        rec["since"] = rec["alerted"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 480))
        os.environ["FLEET_WAKE_DEFER_MAX"] = "900"  # setUp's cleanup puts the environment back
        got, real = [], mesh.spawn_waker
        mesh.spawn_waker = lambda to, *a, **k: got.append(to)
        self.addCleanup(setattr, mesh, "spawn_waker", real)
        for refused in (False, True):
            rec["refused"] = refused
            with open(mesh._deferred_path("cl"), "w") as f:
                json.dump(rec, f)
            mesh.deferred_wake_tick()
        self.assertEqual(got, ["cl", "cl"])
        self.assertFalse(mesh.warn_deferred("cl", "x", "y", gave_up=True), "ROUTE was told before")
        mesh.deferred_wake_tick()
        self.assertEqual(got, ["cl", "cl"], "its waker gave up")

    def test_a_pointer_that_may_still_sit_in_a_busy_lane_is_not_typed_again(self):
        self.says("busy")
        self.lost_paste()
        time.sleep(3.0)
        self.assertEqual(len(self.lines("PASTE")), 1)

    def test_a_pointer_unseen_by_a_lane_that_runs_for_long_is_not_typed_again(self):
        os.environ["FLEET_WAKE_YOUNG"] = "0"
        self.addCleanup(os.environ.pop, "FLEET_WAKE_YOUNG", None)
        self.says("idle")
        self.lost_paste()
        time.sleep(3.0)
        self.assertEqual(len(self.lines("PASTE")), 1)


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class NarrowBoxTest(WakePointerPileupTest):
    """The same pane 80 columns wide, where a pointer wraps: test/stubs/claude-low-box clears one drawn row per C-k."""
    mode = "insert"

    def lane_cmd(self):
        script = os.path.join(self.state, "launch", "cl.sh")
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w") as f:
            f.write("exec env LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 python3 '%s' '%s' '%s' '%s'\n"
                    % (os.path.join(ROOT, "test", "stubs", "claude-low-box"), self.log, self.mode, self.hidden))
        return "bash '%s'" % script

    def lines(self, kind):
        with open(self.log) as f:
            rows = [ln.rstrip("\n").split(" ", 1)[1] for ln in f if " " in ln]
        return [r[len(kind) + 1:] for r in rows if r.startswith(kind + ":")]

    def narrow(self):
        path = os.path.join(self.state, "roster.json")
        with open(path) as f:
            row = json.load(f)
        row["cl"]["mesh"] = {}
        with open(path, "w") as f:
            json.dump(row, f)
        self.tm("resize-window", "-t", "w", "-x", "80", "-y", "30")
        time.sleep(0.4)
        self.says("idle")
        self.hide()

    def test_a_wrapped_pointer_the_box_held_unseen_is_taken_out_whole(self):
        os.environ["FLEET_WAKE_DEFER_MAX"] = "60"
        self.narrow()
        # the pointer names this test's dir, so its length depends on the temp path: three rows each, two of them in the box
        n = len(POINTER + " (sent 2026-12-24T10:00:00Z) (no peer_inbox tool? read %s/inbox/cl.jsonl)" % self.state)
        self.tm("resize-window", "-t", "w", "-x", str(n // 3 + 14), "-y", "30")
        mesh.deliver("alpha", "cl", "first")
        self.assertTrue(_wait(lambda: len(self.lines("PASTE")) > 1, timeout=9), "control: it is typed once more")
        self.assertGreater(len(self.lines("PASTE")[0]), 2 * (n // 3 + 8), "control: it wraps into three rows")
        self.show()
        self.assertTrue(_wait(lambda: self.lines("SUBMIT"), timeout=15), "a piece of the first one keeps every wake out:\n"
                        + self.tm("capture-pane", "-p", "-t", self.pane))
        self.assertEqual(self.lines("SUBMIT")[0].count("[fleet]"), 1, self.lines("SUBMIT"))

    def test_a_long_typing_that_tmux_refuses_leaves_no_hold(self):
        self.narrow()
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        real, mesh._deliver_text = mesh._deliver_text, lambda *a: (False, "tmux said no")
        self.addCleanup(setattr, mesh, "_deliver_text", real)
        note = POINTER.replace("alpha", "alpha" * 160)  # over half the screen: typed in pieces
        self.assertTrue(mesh._POINTER.match(mesh._squash(note)), "control: the kit's own pointer")
        self.assertEqual(self.wake(note), (False, "nothing was typed: tmux said no"))
        self.assertFalse(os.path.exists(mesh._inflight_path(self.pane)), "a pointer never typed keeps the next one out")

    def test_the_first_one_draws_while_the_second_is_on_its_way(self):
        self.narrow()
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        first, second = POINTER.replace("alpha", "alphabet"), POINTER
        self.wake(first)
        self.assertTrue(_wait(lambda: self.lines("PASTE")))
        time.sleep(1.2)
        real, late = mesh._deliver_text, []
        self.addCleanup(setattr, mesh, "_deliver_text", real)

        def slow(*a):  # tmux took it, the CLI has not read it yet
            late.append(a)
            if os.path.exists(self.hidden):
                self.show()
            return True, ""
        mesh._deliver_text = slow
        got = self.wake(second)
        self.assertTrue(late, "control: it was typed a second time")
        self.assertIn(mesh._squash(first), mesh._squash(self.tm("capture-pane", "-p", "-t", self.pane)),
                      "keys were pressed at the first one while the second was on its way")
        self.assertEqual((got[0], len(late)), (None, 1))
        mesh._deliver_text = real
        self.assertTrue(real(*late[0])[0])
        self.assertTrue(_wait(lambda: len(self.lines("PASTE")) == 2))
        time.sleep(0.3)
        self.wake(second)
        self.assertTrue(_wait(lambda: self.lines("SUBMIT")), "a piece of the first one blocks every wake")
        self.assertEqual([s.count("[fleet]") for s in self.lines("SUBMIT")], [1])

    def test_no_second_typing_after_a_person_pressed_a_key(self):
        self.key_pressed(early=False)

    def test_no_second_typing_after_a_key_in_the_echo_wait_of_the_first(self):
        os.environ["FLEET_WAKE_ECHO_WAIT"] = "4"
        self.key_pressed(early=True)

    def test_no_second_typing_after_a_key_when_the_hold_is_written_late(self):
        real = mesh._process_age  # read while the hold is made: a slow machine can take seconds there
        self.addCleanup(setattr, mesh, "_process_age", real)
        mesh._process_age = lambda pid: (time.sleep(5), real(pid))[1]
        self.key_pressed(early=True)

    def key_pressed(self, early):
        self.narrow()
        self.tm("resize-window", "-t", "w", "-x", "160", "-y", "30")
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        pid, tty = pty.fork()  # a real client: tmux counts its keys, not those of send-keys
        if not pid:
            os.environ["TERM"] = "xterm-256color"
            os.execvp("tmux", ["tmux", "-L", self.sock, "attach", "-t", "w"])

        def drain():
            try:
                while os.read(tty, 65536):
                    pass
            except OSError:
                pass
        reader = threading.Thread(target=drain)
        reader.daemon = True
        reader.start()
        self.addCleanup(os.waitpid, pid, 0)
        self.addCleanup(lambda: self.tm("detach-client", "-s", "w"))
        self.assertTrue(_wait(lambda: self.tm("list-clients").strip()), "control: the client attached")
        time.sleep(3.2)  # attaching counts as a key too
        def left():
            if _wait(lambda: self.lines("PASTE")):
                os.write(tty, b"\x1b[D" * 5)
        finger = threading.Thread(target=left)
        if early:
            finger.start()
        self.wake(POINTER)
        if not early:
            finger.start()
        finger.join()
        time.sleep(1.5)
        self.assertFalse(mesh.human_active(self.pane, 1), "control: the key is older than the usual quiet time")
        self.wake(POINTER)
        time.sleep(0.3)
        self.show()
        time.sleep(0.3)
        self.wake(POINTER)
        self.assertTrue(_wait(lambda: self.lines("SUBMIT")), "the second one inside the first one blocks every wake")
        self.assertEqual(self.lines("SUBMIT"), [POINTER])

    def test_the_second_typing_needs_letters_of_one_column(self):
        self.narrow()
        self.assertTrue(mesh._shows_two(self.pane, POINTER), "control")
        self.assertFalse(mesh._shows_two(self.pane, POINTER + " (no peer_inbox tool? read /tmp/\u6f22\u5b57/inbox/cl.jsonl)"))

    def test_no_second_typing_with_a_blank_in_the_state_path(self):
        self.narrow()
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        self.tm("resize-window", "-t", "w", "-x", "100", "-y", "30")
        spaced = os.path.join(self.state, "sp ace")
        os.mkdir(spaced)
        for name in os.listdir(self.state):
            if name != "sp ace":
                os.symlink(os.path.join(self.state, name), os.path.join(spaced, name))
        self.addCleanup(os.environ.__setitem__, "FLEET_STATE", os.environ["FLEET_STATE"])
        os.environ["FLEET_STATE"] = spaced
        note = POINTER + " (sent 2026-12-24T10:00:00Z) (no peer_inbox tool? read %s/inbox/cl.jsonl)" % ("/tmp/" + "x" * 50 + "/sp ace")
        self.wake(note)
        time.sleep(1.2)
        self.wake(note)
        time.sleep(0.3)
        self.assertEqual(len(self.lines("PASTE")), 1)
        self.show()
        time.sleep(0.3)
        self.wake(note)
        self.assertTrue(_wait(lambda: self.lines("SUBMIT")), "a piece of it blocks every wake")
        self.assertEqual(self.lines("SUBMIT"), [note])

    def test_no_second_typing_where_the_box_can_not_show_both(self):
        n = len(POINTER + " (sent 2026-12-24T10:00:00Z) (no peer_inbox tool? read /tmp//inbox/cl.jsonl)")
        long = POINTER + " (sent 2026-12-24T10:00:00Z) (no peer_inbox tool? read /tmp/" + "x" * (159 - n) + "/inbox/cl.jsonl)"
        self.assertEqual(len(long), 159)  # three rows of the box at 60 columns: one paste, not typed in pieces
        self.assertTrue(mesh._POINTER.match(mesh._squash(long)), "control: the kit's own pointer")
        self.narrow()
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        for cols, rows, note in ((80, 14, long), (60, 16, long), (100, 12, long), (50, 24, long), (40, 14, POINTER)):
            self.tm("resize-window", "-t", "w", "-x", str(cols), "-y", str(rows))
            time.sleep(0.3)
            sent = len(self.lines("SUBMIT"))
            n = len(self.lines("PASTE")) + 1
            self.wake(note)
            time.sleep(1.2)
            self.wake(note)
            time.sleep(0.3)
            self.assertEqual(len(self.lines("PASTE")), n, "%dx%d" % (cols, rows))
            self.show()
            time.sleep(0.3)
            self.wake(note)
            self.assertTrue(_wait(lambda: len(self.lines("SUBMIT")) == sent + 1), "%dx%d: it never went out" % (cols, rows))
            self.assertEqual(self.lines("SUBMIT")[-1], note)
            self.hide()

    def unseen(self, first):
        """One pointer in a box that has not drawn it, whose hold has run out. No waker."""
        self.narrow()
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        self.assertIsNone(mesh.type_wake(self.pane, first, "claude", still=lambda: True, lane="cl")[0])
        self.assertTrue(_wait(lambda: self.lines("PASTE")), "control: it was typed")
        time.sleep(1.2)

    def wake(self, note=POINTER):
        return mesh.type_wake(self.pane, note, "claude", still=lambda: True, lane="cl")

    def test_words_a_person_typed_unseen_are_not_deleted_by_the_second_typing(self):
        self.unseen(POINTER)
        self.tm("send-keys", "-t", self.pane, "-l", "my own words")
        self.wake()
        self.assertEqual(len(self.lines("PASTE")), 2, "control: it is typed once more")
        self.show()
        self.assertTrue(_wait(lambda: "my own words" in self.tm("capture-pane", "-p", "-t", self.pane)), "the words are gone")
        for _ in range(2):
            self.wake()
        self.assertIn("my own words", self.tm("capture-pane", "-p", "-t", self.pane))
        self.assertEqual(self.lines("SUBMIT"), [], "a person's words went out")

    def test_a_longer_first_pointer_is_taken_out_whole_too(self):
        self.unseen(POINTER.replace("alpha", "a-lane-" + "x" * 90))
        self.wake()
        self.assertEqual(len(self.lines("PASTE")), 2, "control: it is typed once more")
        for _ in range(3):  # a box that is slow to draw: these see an empty one, type nothing and are used up (#611)
            self.assertIsNone(self.wake()[0])
        self.assertEqual((len(self.lines("PASTE")), self.lines("SUBMIT")), (2, []))
        self.show()
        screen = lambda: self.tm("capture-pane", "-p", "-t", self.pane)
        self.assertTrue(_wait(lambda: screen().count("[fleet]") == 2, timeout=30), "control: both are drawn\n" + screen())
        for _ in range(3):  # now each one sees them, on a machine of any speed
            if not self.lines("SUBMIT"):
                self.wake()
        self.assertTrue(self.lines("SUBMIT"), screen())
        self.assertEqual(self.lines("SUBMIT")[0], POINTER, "a piece of the longer one is left")

    def test_no_hold_is_left_when_keys_were_eaten_and_cleared(self):
        self.narrow()
        os.environ["FLEET_WAKE_SPAWN"] = "0"
        self.show()
        mesh._set_inflight(self.pane, True, "cl", typed=time.time())
        time.sleep(1.2)
        real, busy, looks = mesh._deliver_text, mesh.pane_busy, []
        self.addCleanup(setattr, mesh, "_deliver_text", real)
        self.addCleanup(setattr, mesh, "pane_busy", busy)
        mesh._deliver_text = lambda pane, text, paste: real(pane, text[:30], paste)
        mesh.pane_busy = lambda *a, **k: looks.append(1) or ((True, "a turn runs") if len(looks) > 1 else busy(*a, **k))
        self.assertEqual(self.wake(), (None, "a turn runs"))
        self.assertFalse(os.path.exists(mesh._inflight_path(self.pane)), "a box read back empty keeps the next one out")

    def test_a_waker_that_gives_up_during_a_new_note_stays_marked(self):
        mesh._append_line(mesh._inbox_path("cl"), json.dumps({"id": "m1", "at": mesh.now(), "from": "alpha", "to": "cl", "text": "x"}))
        mesh.note_deferred("cl", "busy")
        real, sent, threads, told, died = mesh._waiting, mesh.deliver, [], [], []
        self.addCleanup(setattr, mesh, "_waiting", real)
        self.addCleanup(setattr, mesh, "deliver", sent)
        mesh.deliver = lambda *a, **k: told.append(a) or "ok"

        def give_up():
            try:
                mesh.warn_deferred("cl", "x", "y", True)
            except BaseException as e:  # a thread's error is only printed: the test has to fail on it (#611)
                died.append(e)

        def between(*a, **k):  # the marker is read and not yet written back
            if not threads:
                threads.append(threading.Thread(target=give_up))
                threads[0].start()
                threads[0].join(1)
            return real(*a, **k)
        mesh._waiting = between
        mesh.note_deferred("cl", "busy")
        self.assertTrue(threads, "control: it gave up in between")
        threads[0].join(30)
        self.assertFalse(threads[0].is_alive(), "it still waits for the marker")
        self.assertEqual(died, [], "it died on its way to telling ROUTE")
        self.assertEqual([m[:2] for m in told], [("fleet", "ORCHESTRATOR")])
        self.assertIn("(message m1)", told[0][2])
        rec = mesh._deferred("cl")
        self.assertEqual((rec.get("gaveUp"), rec.get("alerted")), (rec["since"], rec["since"]))

    def test_a_pointer_is_not_typed_again_where_it_can_not_be_taken_out(self):
        with open(self.env["FLEET_CLAUDE_JSON"], "w") as f:
            json.dump({"editorMode": "vim"}, f)
        self.assertTrue(mesh._claude_vim(), "control: vim mode")
        self.narrow()
        mesh.deliver("alpha", "cl", "first")
        self.assertTrue(_wait(lambda: self.lines("PASTE"), timeout=5), "control: a pointer was pasted")
        time.sleep(3.0)
        self.assertEqual(len(self.lines("PASTE")), 1)


for _name in dir(WakePointerPileupTest):  # those run once, in their own class
    if _name.startswith("test_"):
        setattr(NarrowBoxTest, _name, None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
