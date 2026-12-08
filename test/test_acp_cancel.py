"""Issue #494: a session/cancel the agent can't take yet is kept for its own turn. A real pipe stands in for the agent's
stdin, and this test decides when it is read."""
import errno
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_acp_host as h  # noqa: E402


def a_turn():
    t = {"text": "x", "since": 0, "from": None, "sent": threading.Event()}
    t["sent"].set()
    return t


class Cancel(unittest.TestCase):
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

    def test_it_goes_out_once_the_agent_reads_again(self):
        turn = self.host.turn = a_turn()
        self.fill()
        c = self.host.cancel(turn)
        self.assertIs(self.host.cancel(turn), c)  # a second request shares it
        self.assertFalse(c["done"].wait(0.6))
        self.assertEqual(self.frames(), [])
        self.drain()
        self.assertTrue(c["done"].wait(5))
        self.assertTrue(c["sent"])
        self.assertEqual(json.loads(self.drain())["method"], "session/cancel")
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
        full = mock.Mock()
        full.write.side_effect = OSError(errno.ENOSPC, "No space left on device")
        for logf in (self.host.logf, full):  # the host's own log is on the same disk
            with mock.patch.object(self.host, "framef", full), mock.patch.object(self.host, "logf", logf):
                c = self.host.cancel(turn)
                self.assertTrue(c["done"].wait(5))
            self.assertEqual((c["sent"], c["error"]), (True, None))
            self.assertTrue(self.host.send({"id": 8}))
            self.assertEqual([json.loads(x).get("method") for x in self.drain().splitlines()], ["session/cancel", None])
        with open(h.paths("L")["log"]) as f:
            self.assertIn("frame not logged: [Errno 28] No space left on device", f.read())

    def test_the_newline_follows_whatever_the_frame_log_raises(self):
        with mock.patch.object(self.host, "frame", side_effect=ValueError("closed file")):
            self.assertRaises(ValueError, self.host.send, {"id": 7})
        self.host.send({"id": 8})
        self.assertEqual([json.loads(x)["id"] for x in self.drain().splitlines()], [7, 8])


if __name__ == "__main__":
    unittest.main()
