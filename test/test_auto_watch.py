"""Issue #142, WATCH side: `fleet auto off watch` stops the scheduled poll loop, `fleet probe due --start`, the
live-nudge watcher's timer nudges and WATCH's LEARN-ITEM hand-off while learn is off; explicit commands still run.
Temp FLEET_STATE, a fixed clock via FLEET_AUTO_NOW, stubs for the engine and the sleep.
Run: python3 -m unittest test/test_auto_watch.py
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fleet_auto  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_probe as P  # noqa: E402
import fleet_watch as W  # noqa: E402
from test_watch import Clock, StateCase, ev, fake_source, jsonl  # noqa: E402
import test_live_nudge as _tln  # noqa: E402

NOW = "2026-11-20T12:00:00Z"
LATER = "2026-11-20T14:30:00Z"


def write_auto(state, doc):
    with open(os.path.join(state, "auto.json"), "w") as f:
        json.dump(doc, f)


def off(desk, until=None):
    return {desk: {"on": False, "since": "2026-11-20T11:00:00Z", "until": until, "by": "human", "why": None}}


class Stub:
    """Engine stand-in: counts run_once calls."""
    runs = 0

    def __init__(self, state, cfg, **kw):
        pass

    def run_once(self, force=False, only=None, scheduled=False):  # scheduled: issue #230's per-source gate
        Stub.runs += 1
        return {"polled": ["fake"], "ask": 0, "task-candidate": 0, "fyi": 0, "learn-item": 0, "held": 0,
                "failed": []}


class WatchCase(StateCase):
    def setUp(self):
        super().setUp()
        self._more = {k: os.environ.get(k) for k in ("FLEET_AUTO_NOW", "FLEET_WATCH_MAX_LOOPS", "FLEET_GH")}
        os.environ["FLEET_AUTO_NOW"] = NOW
        os.environ.pop("FLEET_WATCH_MAX_LOOPS", None)
        # hermetic: the scheduled active-repos refresh must never reach a real gh (rc 127 -> "refresh failed")
        os.environ["FLEET_GH"] = os.path.join(self.state, "no-such-gh")
        self.write_cfg({"sources": [{"name": "fake", "kind": "command", "argv": ["true"]}], "filters": []})
        Stub.runs = 0
        self._eng, self._sleep = W.Engine, W.time.sleep
        W.Engine = Stub
        self.sleeps = []
        W.time.sleep = self.fake_sleep

    def tearDown(self):
        W.Engine, W.time.sleep = self._eng, self._sleep
        for k, v in self._more.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        super().tearDown()

    def fake_sleep(self, s):
        self.sleeps.append(s)
        if len(self.sleeps) > 20:
            raise RuntimeError("loop did not stop: FLEET_WATCH_MAX_LOOPS not honored")
        step = getattr(self, "on_sleep", None)
        if step:
            step(len(self.sleeps))

    def run_loop(self, loops, once=False):
        os.environ["FLEET_WATCH_MAX_LOOPS"] = str(loops)
        a = argparse.Namespace(config=None, force=False, source=None, once=once, json=False)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = W.cmd_run(a)
        return rc, out.getvalue(), err.getvalue()


class TestScheduledPass(WatchCase):
    def test_no_auto_json_polls(self):
        rc, out, _ = self.run_loop(2)
        self.assertEqual((rc, Stub.runs), (0, 2))
        self.assertIn("polled fake", out)

    def test_off_polls_nothing_and_says_why_once(self):
        write_auto(self.state, off("watch"))
        rc, out, _ = self.run_loop(3)
        self.assertEqual(Stub.runs, 0)
        self.assertEqual(out.count("skipped: WATCH auto: off"), 1, out)
        self.assertIn("scheduled poll", out)
        self.assertTrue(self.sleeps and max(self.sleeps) <= 60, self.sleeps)

    def test_once_still_polls_while_off(self):
        write_auto(self.state, off("watch"))
        rc, out, _ = self.run_loop(1, once=True)
        self.assertEqual((rc, Stub.runs), (0, 1))
        self.assertNotIn("skipped", out)

    def test_poll_now_still_works_while_off(self):
        write_auto(self.state, off("watch"))
        with open(self.p("watch.json"), "w") as f:
            json.dump({"sources": [{"name": "fake", "kind": "command", "argv": ["true"]}], "filters": []}, f)
        os.makedirs(self.p("watch"), exist_ok=True)
        with open(self.p("watch", "cursors.json"), "w") as f:
            json.dump({"fake": {"nextPollAt": "2099-01-01T00:00:00Z"}}, f)
        a = argparse.Namespace(cmd="poll-now", name="fake")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = W.cmd_verb(a)
        self.assertEqual(rc, 0)
        cur = json.load(open(self.p("watch", "cursors.json")))
        self.assertNotEqual(cur["fake"]["nextPollAt"], "2099-01-01T00:00:00Z")

    def test_for_expiry_resumes_polling(self):
        write_auto(self.state, off("watch", until="2026-11-20T13:00:00Z"))
        self.on_sleep = lambda n: os.environ.__setitem__("FLEET_AUTO_NOW", LATER)
        rc, out, _ = self.run_loop(3)
        self.assertEqual(Stub.runs, 2, out)  # loop 1 skipped, loops 2 and 3 poll
        # #230: the pre-#230 WATCH off also migrated to LISTEN, so loop 1 says why once for each desk
        self.assertEqual((out.count("skipped: WATCH auto: off"), out.count("skipped: LISTEN auto: off")), (1, 1), out)

    def test_back_on_by_file_resumes(self):
        write_auto(self.state, off("watch"))
        self.on_sleep = lambda n: write_auto(self.state, {})
        self.run_loop(2)
        self.assertEqual(Stub.runs, 1)


class TestRetiredWatch(WatchCase):
    """Part of #505: once the move to 1.0 retires WATCH, a `fleet watch run` loop started outside its pane sees WATCH's
    automation as off and stops its scheduled work; nothing kills it."""

    def setUp(self):
        super().setUp()
        with open(self.p("roster.json"), "w") as f:  # a fleet that still runs WATCH, on any VERSION
            json.dump({"WATCH": {"name": "WATCH", "role": "watch", "status": "live"}}, f)

    def retire(self):
        with open(self.p("desks-off.json"), "w") as f:
            json.dump({"WATCH": {"retired": True, "at": NOW, "by": "fleet update", "prior": None}}, f)

    def test_a_retired_watch_counts_as_off_and_auto_on_does_not_undo_it(self):
        self.assertTrue(fleet_auto.is_on("watch"))
        self.retire()
        self.assertFalse(fleet_auto.is_on("watch"))
        fleet_auto.set_auto("watch", True, by="test")
        st = fleet_auto.state("watch")
        self.assertFalse(st["on"])
        self.assertEqual(st["text"], "auto: off (WATCH retired by the move to 1.0)")
        self.assertNotIn("fleet auto on", fleet_auto.why_skipped("watch", "scheduled poll"))
        self.assertTrue(fleet_auto.is_on("listen"))  # only WATCH's switch follows the retirement

    def test_a_loop_outside_the_pane_stops_sweeping_once_watch_retires(self):
        write_auto(self.state, {"listen": {"on": False, "since": NOW, "until": None, "by": "human", "why": None}})
        self.on_sleep = lambda n: self.retire() if n == 1 else None
        rc, out, _ = self.run_loop(4)
        self.assertEqual((rc, Stub.runs), (0, 1), out)
        self.assertEqual(out.count("scheduled poll skipped: WATCH auto: off (WATCH retired by the move to 1.0)"), 1, out)

    def test_a_scheduled_pass_skips_watch_sources_and_the_pr_sweep_once_retired(self):
        self.retire()
        eng = self._eng(self.state, W.C.load_config(self.p("watch.json")))
        res = eng.run_once(scheduled=True)
        self.assertEqual(res["polled"], [])
        self.assertIn("fake", res["skipped"])
        self.assertEqual(res.get("prSweep"), "skipped")

    def test_a_desks_off_json_that_cannot_be_read_counts_as_retired_on_1x_only(self):
        import fleet_desks_retired
        with open(self.p("desks-off.json"), "w") as f:
            f.write('{"WATCH": ')
        st = fleet_auto.state("watch")
        self.assertEqual(st["on"], fleet_desks_retired.kit_major() < 1, st)
        if not st["on"]:
            self.assertIn("can't tell whether WATCH is retired", st["text"])


class TestSnapshotAndPane(WatchCase):
    def setUp(self):
        super().setUp()
        with open(self.p("roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)

    def test_snapshot_carries_auto(self):
        self.assertEqual(W.snapshot(self.state)["auto"]["text"], "auto: on")
        write_auto(self.state, off("watch"))
        snap = W.snapshot(self.state)
        self.assertFalse(snap["auto"]["on"])
        self.assertIn("auto: off (since", W.render(snap))
        with open(self.p("decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)
        self.assertIn("auto: on", W.render(dict(snap, auto=fleet_auto.state("learn"))))

    def test_pane_key_a_toggles(self):
        self.assertIn("off", W.pane_key(self.state, "a", None))
        self.assertFalse(fleet_auto.is_on("watch"))
        self.assertIn("on", W.pane_key(self.state, "a", None))
        self.assertTrue(fleet_auto.is_on("watch"))
        self.assertIn("a auto", W.render(W.snapshot(self.state)))


class TestLearnHandoff(WatchCase):
    def setUp(self):
        super().setUp()
        W.Engine = self._eng

    def run_engine(self):
        Fake = fake_source(lambda s, c: ([ev(1, tags=["mention"])], None, None))
        cfg = {"me": {"names": ["Human_Example"], "ids": {"fake": "human-example"}},
               "sources": [{"name": "fake", "kind": "command", "argv": ["true"]}],
               "filters": [{"kind": "fyi", "when": {"any": True}}], "learn": {"minScore": 1}}
        return W.Engine(self.state, cfg, now=Clock(), sources={"command": Fake}).run_once(force=True)

    def lessons_on(self):
        with open(self.p("decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)

    def test_no_handoff_by_default(self):  # #977: lessons are off until the human turns them on
        self.learn_row()
        os.remove(self.p("decisions-lessons.json"))  # learn_row turns lessons on; a fresh install has no such file
        self.run_engine()
        self.assertEqual(jsonl(self.p("inbox", "LEARN.jsonl")), [])

    def test_handoff_sent_when_learn_on(self):
        self.lessons_on()
        self.learn_row()
        self.run_engine()
        self.assertEqual(len(jsonl(self.p("inbox", "LEARN.jsonl"))), 1)

    def test_handoff_skipped_while_learn_off_but_persisted_for_sync(self):
        self.learn_row()
        write_auto(self.state, off("learn"))
        res = self.run_engine()
        self.assertEqual(jsonl(self.p("inbox", "LEARN.jsonl")), [])
        self.assertEqual(res["learn-item"], 1)  # still counted
        self.assertEqual(len(jsonl(self.p("watch", "events.jsonl"))), 1)  # `fleet learn sync` reads this file

    def test_watch_off_alone_does_not_stop_the_handoff(self):
        self.lessons_on()
        self.learn_row()
        write_auto(self.state, off("watch"))
        self.run_engine()
        self.assertEqual(len(jsonl(self.p("inbox", "LEARN.jsonl"))), 1)


class TestProbeDue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="autowatch-probe-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "decide"))
        self.saved = dict(os.environ)
        os.environ.update({"FLEET_STATE": self.state, "FLEET_PROBE_NOW": "1795000000.0", "FLEET_AUTO_NOW": NOW,
                           "FLEET_ROLE": "decide"})
        for k in ("FLEET_NAME", "FLEET_DECIDE", "FLEET_ROUTE"):
            os.environ.pop(k, None)
        mesh._atomic_write(os.path.join(self.state, "decide", "probes.json"), json.dumps(
            {"targets": [{"target": "acme/widget", "what": "open bugs", "everySec": 600}]}))
        self.started = []
        self._start = P.start
        P.start = lambda target, cli="claude", what="", eid=None: (self.started.append(target) or ("p1", "line"))

    def tearDown(self):
        P.start = self._start
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_start_runs_when_on(self):
        self.assertEqual(len(P.due(True)), 1)
        self.assertEqual(self.started, ["acme/widget"])

    def test_due_start_starts_nothing_while_off_and_cli_says_why(self):
        # issue #230: scheduled probes are LISTEN's; a pre-#230 WATCH off migrates to LISTEN once, so they stop too
        write_auto(self.state, off("watch"))
        self.assertEqual(P.due(True), [])
        self.assertEqual(self.started, [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = P.main(["due", "--start"])
        self.assertEqual(rc, 0)
        self.assertIn("skipped: LISTEN auto: off", out.getvalue())
        self.assertEqual(self.started, [])

    def test_due_without_start_still_lists_while_off(self):
        write_auto(self.state, off("watch"))
        self.assertEqual([x["target"] for x in P.due()], ["acme/widget"])

    def test_explicit_start_still_works_while_off(self):
        write_auto(self.state, off("watch"))
        self.assertEqual(P.start("acme/widget"), ("p1", "line"))


class TestLiveNudgeOff(_tln.TestLiveNudge):
    """Reuses the live-nudge fixture: fake tmux, WATCH in the roster."""

    def test_no_nudge_while_off_then_nudge_when_on(self):
        write_auto(self.state, off("watch"))
        self.env["FLEET_AUTO_NOW"] = NOW
        self.new_live("call-a.jsonl")
        self.nudge("run", "--once")
        self.nudge("run", "--once")
        self.assertEqual(self.inbox(), [])
        lp = os.path.join(self.state, "log", "fleet.log")
        log = open(lp).read() if os.path.exists(lp) else ""
        self.assertEqual(log.count("live-nudge: auto off"), 1, log)
        write_auto(self.state, {})
        self.nudge("run", "--once")
        self.assertEqual(len(self.inbox()), 1)

    def test_ack_and_status_work_while_off(self):
        write_auto(self.state, off("watch"))
        self.assertIn("heartbeat refreshed", self.nudge("ack"))
        self.nudge("status")


for _n in [n for n in dir(_tln.TestLiveNudge) if n.startswith("test_")]:
    setattr(TestLiveNudgeOff, _n, None) if _n not in TestLiveNudgeOff.__dict__ else None


if __name__ == "__main__":
    unittest.main()
