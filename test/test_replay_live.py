"""Replay a live call's probe finding until the human's answer reaches ROUTE, with the real fleet commands.

The probes' own tests stop at the opened call, and the queue's tests answer made-up calls. These check that a finding
starts no work before the yes, and starts it once after. ROUTE is an inbox file, and the calls, repos and GitHub are
made up. Run: python3 -m unittest test/test_replay_live.py
"""
# own-tmux: tmux is a fake on PATH; each fleet has private state.
import importlib.util
from pathlib import Path
import re
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("replay_probes", str(HERE / "test_call_probes.py"))
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)


class ReplayProbeFinding(P.Base):
    def setUp(self):
        super().setUp()
        self.call("Look at acme/widget#1")
        self.tick()
        row, = self.rows()
        self.found(row["id"])
        line, = self.got("DECIDE", "CALL-FINDING ")
        self.finding = line.split()[1]

    def desk(self, *argv, want=0):
        result = self.fleet_cmd(*argv, role="decide", name="DECIDE", want=want)
        return result.stdout + result.stderr

    def open(self):
        return re.search(r"call: (Q\d+)", self.desk("probe", "call", "open", self.finding)).group(1)

    def draw(self):
        return self.desk("decisions", "queue", "--receipt")

    def type(self, words, screen, want=0):
        receipt, = re.findall(r"^View receipt: (\S+)$", screen, re.M)
        return self.desk("decisions", "queue", "input", "--shown", receipt, "--", words, want=want)

    def tasks(self):
        return self.got("ROUTE", "TASK ")

    def everything_again(self, cid, words, screen):
        """Every step that could repeat the answer or its work, once more."""
        self.type(words, screen, want=None)
        self.desk("decisions", "retry", cid, want=None)
        self.desk("decisions", "forward")
        self.assertEqual(self.open(), cid)
        self.call("Look at acme/widget#1", ended=True)
        self.tick()

    def test_a_yes_starts_the_work_once(self):
        self.assertNotIn(self.finding, self.draw())
        cid = self.open()
        self.assertEqual(self.open(), cid)
        screen = self.draw()
        self.assertEqual(re.findall(r"^Q\d+", screen, re.M), [cid])
        self.assertEqual(self.tasks(), [])
        self.type("a", screen)
        task, = self.tasks()
        self.assertIn("acme/widget", task)
        self.everything_again(cid, "a", screen)
        self.assertEqual(self.tasks(), [task])
        self.assertNotIn(cid, self.draw())

    def test_a_no_starts_nothing(self):
        cid = self.open()
        screen = self.draw()
        self.type("b", screen)
        self.assertNotIn(cid, self.draw())
        self.everything_again(cid, "b", screen)
        self.assertEqual(self.tasks(), [])


if __name__ == "__main__":
    unittest.main()
