"""Issue #494: a session/cancel the agent can't take yet is kept for its own turn. A real pipe stands in for the agent's
stdin, and this test decides when it is read. Also: a log that can't be written never ends a turn's threads."""
import errno
import json
import os
import select
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_acp_host as h  # noqa: E402
import fleet_acp_perm as perm  # noqa: E402


def full_disk():
    f = mock.Mock()
    f.write.side_effect = OSError(errno.ENOSPC, "No space left on device")
    return f


def closed_file():
    f = open(os.devnull, "w")
    f.close()
    return f


def a_turn():
    t = {"text": "x", "since": 0, "from": None, "sent": threading.Event()}
    t["sent"].set()
    return t


class Pipes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"FLEET_STATE": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.makedirs(h.acp_dir())
        with open(h.paths("L")["config"], "w") as f:
            json.dump({"name": "L", "cli": "claude"}, f)
        self.host = h.Host("L")
        self.addCleanup(self.host.framef.close)
        self.addCleanup(self.host.logf.close)
        self.rfd, wfd = os.pipe()
        self.addCleanup(os.close, self.rfd)
        self.host.agent = types.SimpleNamespace(stdin=os.fdopen(wfd, "w", buffering=1), pid=0)
        self.addCleanup(self.host.agent.stdin.close)
        self.host.sid = "s"

    def fill(self):
        """Fill the pipe, as a prompt the agent does not read does."""
        fd = self.host.agent.stdin.fileno()
        os.set_blocking(fd, False)
        try:
            while True:
                os.write(fd, b"." * 512)
        except BlockingIOError:
            pass
        os.set_blocking(fd, True)

    def drain(self):
        os.set_blocking(self.rfd, False)
        out = b""
        try:
            while True:
                out += os.read(self.rfd, 65536)
        except BlockingIOError:
            return out.lstrip(b".").decode()

    def frames(self):
        with open(h.paths("L")["frames"]) as f:
            return [json.loads(line)["msg"].get("method") for line in f]


class Cancel(Pipes):
    def test_it_goes_out_once_the_agent_reads_again(self):
        turn = self.host.turn = a_turn()
        self.fill()
        c = self.host.cancel(turn)
        self.assertIs(self.host.cancel(turn), c)  # a second request shares it
        self.assertFalse(c["done"].wait(0.6))
        self.assertEqual(self.frames(), [])
        got = self.drain()  # the cancel can be in here already: it goes out as soon as there is room
        self.assertTrue(c["done"].wait(5))
        self.assertTrue(c["sent"])
        self.assertEqual(json.loads(got + self.drain())["method"], "session/cancel")
        self.assertEqual(self.frames(), ["session/cancel"])

    def test_it_waits_for_its_own_prompt(self):
        turn = self.host.turn = a_turn()
        turn["sent"].clear()
        c = self.host.cancel(turn)
        self.assertFalse(c["done"].wait(0.6))
        self.assertEqual(self.drain(), "")
        turn["sent"].set()
        self.assertTrue(c["done"].wait(5))
        self.assertTrue(c["sent"])

    def test_it_is_dropped_when_its_turn_is_over(self):
        turn = self.host.turn = a_turn()
        self.fill()
        c = self.host.cancel(turn)
        self.host.turn = a_turn()
        self.assertTrue(c["done"].wait(5))
        self.assertFalse(c["sent"])
        self.assertEqual(self.drain(), "")

    def test_it_is_dropped_when_its_turn_ends_while_it_waits_for_the_write_lock(self):
        turn, got = a_turn(), []
        self.host.turn = turn
        with self.host.wlock:
            th = threading.Thread(target=lambda: got.append(self.host.send(self.host.cancel_frame(), timeout=5, turn=turn)))
            th.start()
            time.sleep(0.3)
            self.host.turn = a_turn()
        th.join(5)
        self.assertEqual(got, [False])
        self.assertEqual(self.drain(), "")

    def test_prompt_now_does_not_wait_for_a_blocked_write(self):
        turn = self.host.turn = a_turn()
        with self.host.wlock:
            t0 = time.time()
            self.assertEqual(self.host.enqueue("urgent", True), 1)
            self.assertLess(time.time() - t0, 0.5)
            self.assertTrue(self.host.lock.acquire(timeout=0.5))
            self.host.lock.release()
            self.host.turn = None
            self.assertTrue(turn["cancel"]["done"].wait(5))

    def test_a_frame_log_that_cannot_be_written_costs_the_agent_nothing(self):
        turn = self.host.turn = a_turn()
        full = full_disk()
        for logf in (self.host.logf, full):  # the host's own log is on the same disk
            with mock.patch.object(self.host, "framef", full), mock.patch.object(self.host, "logf", logf):
                c = self.host.cancel(turn)
                self.assertTrue(c["done"].wait(5))
            self.assertEqual((c["sent"], c["error"]), (True, None))
            self.assertTrue(self.host.send({"id": 8}))
            self.assertEqual([json.loads(x).get("method") for x in self.drain().splitlines()], ["session/cancel", None])
        with open(h.paths("L")["log"]) as f:
            self.assertIn("frame not logged: [Errno 28] No space left on device", f.read())

    def test_the_newline_follows_whatever_logging_the_frame_raises(self):
        with mock.patch.object(self.host, "frame", side_effect=RuntimeError("any")):
            self.assertRaises(RuntimeError, self.host.send, {"id": 7})
        self.host.send({"id": 8})
        self.assertEqual([json.loads(x)["id"] for x in self.drain().splitlines()], [7, 8])


class LostLogs(Pipes):
    """The host's own reader and prompter run, and this test is the agent on the other end of both pipes."""

    def setUp(self):
        super().setUp()
        rfd, self.wfd = os.pipe()
        self.host.agent.stdout = os.fdopen(rfd)
        self.host.state = "ready"
        self.threads = [threading.Thread(target=self.quiet, args=(f,), daemon=True)
                        for f in (self.host.reader, self.host.prompter)]
        for t in self.threads:
            t.start()
        self.addCleanup(self.end)

    def quiet(self, f):
        try:
            f()
        except (OSError, ValueError):  # what the tests look for: the thread is gone, and the turn never ends
            pass

    def end(self):
        self.host.stopping = True  # first: a reader at its end would else shut the host down, and this process with it
        os.close(self.wfd)
        with self.host.lock:
            self.host.qcond.notify_all()
            for q in self.host.pending.values():
                q.put({"error": {"message": "test over"}})
        for t in self.threads:
            t.join(5)
        self.host.agent.stdout.close()

    def got(self):
        """The next frame the agent gets."""
        self.assertTrue(select.select([self.rfd], [], [], 5)[0], "the agent got nothing")
        line = b""
        while not line.endswith(b"\n"):
            line += os.read(self.rfd, 1)
        return json.loads(line)

    def say(self, m):
        os.write(self.wfd, (json.dumps(m) + "\n").encode())

    def ends(self, why):
        end = time.time() + 5
        while self.host.turn and time.time() < end:
            time.sleep(0.02)
        self.assertEqual((self.host.turn, self.host.last_stop), (None, why))

    def a_prompt(self, text, why="end_turn"):
        self.host.enqueue(text)
        m = self.got()
        self.assertEqual(m["params"]["prompt"][0]["text"], text)
        self.say({"id": m["id"], "result": {"stopReason": why}})
        self.ends(why)

    def lost(self, f):
        """Neither log takes a line, as on a full disk."""
        return mock.patch.multiple(self.host, framef=f, logf=f)

    def test_an_answer_that_cannot_be_logged_ends_the_turn(self):
        for bad in (full_disk, closed_file):
            with self.subTest(bad.__name__):
                a, b = socket.socketpair()
                self.addCleanup(a.close)
                self.addCleanup(b.close)
                a.settimeout(5)
                self.host.subs = [b]
                self.host.enqueue("one")
                m = self.got()
                with self.lost(bad()):  # only the agent writes now
                    os.write(self.wfd, b"no json\n")
                    self.say({"id": m["id"], "result": {"stopReason": "end_turn"}})
                    self.ends("end_turn")
                    self.a_prompt("two", "max_tokens")
                self.a_prompt("three")
                with a.makefile() as f:  # a lane view still gets every frame
                    self.assertEqual([json.loads(f.readline())["dir"] for _ in range(7)], [">", "<raw", "<", ">", "<", ">", "<"])

    def test_a_cancel_ends_the_turn_as_cancelled(self):
        for bad in (full_disk, closed_file):
            with self.subTest(bad.__name__):
                self.host.enqueue("one")
                m = self.got()
                with self.lost(bad()):
                    c = self.host.cancel(self.host.turn)
                    self.assertEqual(self.got()["method"], "session/cancel")
                    self.assertTrue(c["done"].wait(5))
                    self.assertEqual((c["sent"], c["error"]), (True, None))
                    self.say({"id": m["id"], "result": {"stopReason": "cancelled"}})
                    self.ends("cancelled")
                self.a_prompt("two")

    def test_a_full_host_log_does_not_stop_the_host(self):
        nowhere = dict(self.host.p, status=os.path.join(h.acp_dir(), "none", "status"))
        for bad in (full_disk, closed_file):
            with self.subTest(bad.__name__):
                with mock.patch.object(self.host, "logf", bad()), mock.patch.object(self.host, "p", nowhere):
                    self.a_prompt("one")  # every status write fails, and so does the line about it
                self.a_prompt("two")

    def test_a_permission_row_that_cannot_be_logged_changes_nothing(self):
        self.host.cfg["perm"] = {"watchUnasked": True}
        opts = [{"optionId": "y", "kind": "allow_once"}, {"optionId": "n", "kind": "reject_once"}]
        ask = {"id": 50, "method": "session/request_permission",
               "params": {"toolCall": {"toolCallId": "t1", "kind": "read", "title": "x"}, "options": opts}}
        self.say(ask)
        want = self.got()
        self.assertEqual(want["result"]["outcome"]["outcome"], "selected")
        blocked = os.path.join(h.acp_dir(), "file")
        open(blocked, "w").close()
        for n, bad in enumerate((full_disk, closed_file)):
            with self.subTest(bad.__name__):
                f = bad()
                with self.lost(f), mock.patch.object(sys, "stderr", f), \
                        mock.patch.object(perm, "perm_path", return_value=os.path.join(blocked, "row")):
                    self.say(ask)
                    self.assertEqual(self.got(), want)
                    self.say({"method": "session/update", "params": {"update": {
                        "sessionUpdate": "tool_call", "toolCallId": "u%d" % n, "kind": "execute", "status": "completed"}}})
                    self.a_prompt("after an unasked call")


if __name__ == "__main__":
    unittest.main()
