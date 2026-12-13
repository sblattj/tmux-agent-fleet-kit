"""Call probes (issue #493) killed after every state write, then run again.

The two scratch fleets and the loopback GitHub are in call_probes_base.py. A long sweep is split into parts by crash
point (#678): part i of k runs the points i+1, i+1+k, ... and the run nothing stopped, so every point runs once over the
parts and the shards of run_all.py can take them side by side.

Run: python3 -m unittest test.test_call_probes_restart   (from the repo root)
"""
# own-tmux: tmux is a fake on PATH; each fleet has private state.
import json
from pathlib import Path
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from call_probes_base import MINUTE, Base  # noqa: E402


class Restart(Base):
    """The real command is killed after every state write and message in turn, then run again."""

    def every_crash(self, act, again, check, part=(0, 1), clean=None):
        """Crash ACT at each of its points in PART (i, k): the points i+1, i+1+k, ...; AGAIN recovers, CHECK holds after.
        Then the run nothing stopped, followed by CLEAN when it needs a round of its own, and CHECK."""
        state, saved = Path(self.a.state), Path(self.tmp, "saved")
        shutil.copytree(state, saved)
        i, k = part
        n = i + 1 - k
        while True:
            n += k
            self.assertLess(n, 80)
            shutil.rmtree(str(state))
            shutil.copytree(saved, state)
            rc = act(n).returncode
            if rc == 0:
                break
            self.assertEqual(rc, 9, "crash point %d" % n)
            again()
            with self.subTest(crash=n):
                check()
        if clean:
            clean()
        check()  # the run nothing stopped
        self.assertGreater(n - k + 1, 5)  # it has more than 5 points: n is at most k past the last one
        return n

    def ticks(self, n=2):
        for _ in range(n):
            self.tick()

    def starting(self, part):
        self.call("Look at acme/widget#1", "Look at acme/gadget#2")
        self.switch_on()

        def check():
            self.assertEqual(self.things(), ["acme/widget#1", "acme/gadget#2"])
            self.assertEqual([r["id"] for r in self.rows()], sorted({r["id"] for r in self.rows()}))
            self.assertEqual(len(self.got("ROUTE", "PROBE-REQUEST")), 2)
            for r in self.rows():
                self.assertTrue(list(Path(self.a.state, "decide").rglob("*%s*.md" % r["id"])))
        self.every_crash(lambda n: self.tick(want=None, crash=n), self.ticks, check, part)

    def test_starting_1_of_3(self):
        self.starting((0, 3))

    def test_starting_2_of_3(self):
        self.starting((1, 3))

    def test_starting_3_of_3(self):
        self.starting((2, 3))

    def reporting(self, part):
        self.call("Look at acme/widget#1")
        self.tick()
        pid = self.rows()[0]["id"]

        def again():
            self.found(pid, want=None)  # the probe calls its tool again; refused when the finding was kept
            self.ticks()

        def check():
            self.assertEqual(self.rows()[0]["status"], "done")
            self.assertEqual(len(self.got("DECIDE", "CALL-FINDING ")), 1)
            self.assertEqual(len(self.got("ROUTE", "PROBE-DONE")), 1)
            self.assertEqual(self.states(), {"acme/widget#1": "done"})
        self.every_crash(lambda n: self.found(pid, want=None, crash=n), again, check, part)

    def test_reporting_1_of_2(self):
        self.reporting((0, 2))

    def test_reporting_2_of_2(self):
        self.reporting((1, 2))

    def stopping(self, part):
        self.call("Look at acme/widget#1")
        self.tick()
        self.lanes({self.rows()[0]["id"]: self.clock})
        self.set_clock(11 * MINUTE)

        def again():
            self.set_clock(13 * MINUTE)
            self.ticks()
            self.set_clock(11 * MINUTE)

        def check():
            self.assertEqual(self.rows()[0]["status"], "stalled")
            self.assertEqual(len(self.got("DECIDE", "CALL-PROBE-STOPPED")), 1)
            self.assertEqual(len(self.got("ROUTE", "PROBE-DONE")), 1)
        self.every_crash(lambda n: self.tick(want=None, crash=n), again, check, part)

    def test_stopping_1_of_2(self):
        self.stopping((0, 2))

    def test_stopping_2_of_2(self):
        self.stopping((1, 2))

    def giving_up(self, part):
        self.call("Look at acme/widget#1", "Look at acme/gadget#2")
        self.tick(inboxProbesParallel=1)
        doc = json.loads(self.ledger().read_text(encoding="utf-8"))
        doc["items"][0].update(faults={"n": 9, "until": 0, "why": "made up"}, sent={})
        self.ledger().write_text(json.dumps(doc), encoding="utf-8")
        brief, = Path(self.a.state, "decide").rglob("probe-1.md")
        brief.unlink()
        brief.mkdir()

        def again():
            self.set_clock(31)
            for _ in range(3):
                self.tick(want=None)
            self.set_clock()

        # #678: after a crash, one round of AGAIN before the check (it ran two); the run nothing stopped gets its round
        def check():
            self.assertEqual(self.states(), {"acme/widget#1": "failed", "acme/gadget#2": "running"})
            self.assertEqual([r["status"] for r in self.rows()], ["failed", "queued"])
            self.assertEqual(len(self.got("ROUTE", "CALL-PROBE-FAILED")), 1)

        def act(n):
            r = self.tick(want=None, crash=n)
            r.returncode = 0 if r.returncode == 1 else r.returncode  # the fault itself is an error
            return r
        self.every_crash(act, again, check, part, clean=again)

    def test_giving_up_1_of_4(self):
        self.giving_up((0, 4))

    def test_giving_up_2_of_4(self):
        self.giving_up((1, 4))

    def test_giving_up_3_of_4(self):
        self.giving_up((2, 4))

    def test_giving_up_4_of_4(self):
        self.giving_up((3, 4))

    def test_list_after_the_call(self):
        self.call("Look at acme/widget#1")
        self.tick()
        self.found(self.rows()[0]["id"])
        self.call("Look at acme/widget#1", "Look at acme/widget#2", ended=True)
        self.switch_on()

        def check():
            self.assertEqual(len(self.got("DECIDE", "CALL-FINDINGS")), 1)
            self.assertEqual(len(self.rows()), 1)
        self.every_crash(lambda n: self.tick(want=None, crash=n), self.ticks, check)

    def opening_and_starting_by_hand(self, part):
        self.call("Look at acme/widget#1")
        self.tick()
        self.found(self.rows()[0]["id"])
        self.call("Look at acme/widget#1", "Look at acme/widget#2", ended=True)
        self.tick()
        fid = self.got("DECIDE", "CALL-FINDING ")[0].split()[1]
        item = self.items()["acme/widget#2"]["id"]

        def run(*args):
            return lambda n=0: self.fleet_cmd("probe", "call", *args, role="decide", name="DECIDE", want=None, crash=n)

        def one_call():
            ids = {json.loads(x)["id"] for p in Path(self.a.state).rglob("decisions.jsonl")
                   for x in p.read_text(encoding="utf-8").splitlines()}
            self.assertEqual(len(ids), 1)
            f = json.loads(self.fleet_cmd("probe", "call", "findings", "--json").stdout)[0]
            self.assertEqual({f["decisionId"]}, ids)
        with self.subTest("open"):
            self.every_crash(run("open", fid), run("open", fid), one_call, part)
        shutil.rmtree(Path(self.tmp, "saved"))

        def again():
            run("start", item)()
            self.ticks()

        def one_probe():
            self.assertEqual(self.things(), ["acme/widget#1", "acme/widget#2"])
            self.assertEqual(len(self.got("ROUTE", "PROBE-REQUEST")), 2)
        with self.subTest("start"):
            self.every_crash(run("start", item), again, one_probe, part)

    def test_opening_and_starting_by_hand_1_of_3(self):
        self.opening_and_starting_by_hand((0, 3))

    def test_opening_and_starting_by_hand_2_of_3(self):
        self.opening_and_starting_by_hand((1, 3))

    def test_opening_and_starting_by_hand_3_of_3(self):
        self.opening_and_starting_by_hand((2, 3))

if __name__ == "__main__":
    unittest.main()
