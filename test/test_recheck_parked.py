"""A recheck that is only about time waits in a parked lane's inbox; one the answer depends on reopens it (#1073).
Every lane is made up, on a temp FLEET_STATE. Wakes are counted by a stub codex and reopens by a stub fleet."""
import json
import os
from pathlib import Path
import unittest
from unittest import mock

import test_recheck_batch as batch

ago, DESK = batch.ago, batch.DESK
PARKED, LIVE = "rq-parked", "rq-live"
PIN = {"type": "pr", "ref": "acme/widget#7", "state": "open", "head": "a" * 40}


class Parked(unittest.TestCase):
    roster = batch.Batch.roster
    calls, lines, inbox, wakes, pinged, named = (batch.Batch.calls, batch.Batch.lines, batch.Batch.inbox,
                                                 batch.Batch.wakes, batch.Batch.pinged, batch.Batch.named)

    def setUp(self):
        batch.Batch.setUp(self)
        self.reopen_log = self.state / "reopens.log"
        stub = self.state / "fleet"
        stub.write_text('#!/bin/sh\nprintf "%%s\\n" "$2" >> "%s"\n' % self.reopen_log)  # reopen NAME --for-message
        stub.chmod(0o700)
        os.environ.update(FLEET_BIN=str(stub), FLEET_RECHECK_WAVE_GAP="0", FLEET_GOAL_REARM_SPAWN="0")
        self.lanes(**{PARKED: "parked", LIVE: "live"})

    def lanes(self, **lanes):
        lanes[DESK] = "live"
        (self.state / "roster.json").write_text(json.dumps(
            {n: {"status": s, "cli": "codex", "session_id": n} for n, s in lanes.items()}))

    def reopens(self, name):
        return self.reopen_log.read_text().split().count(name) if self.reopen_log.exists() else 0

    def card(self, cid):
        return next(c for c in self.dec.open_cards()[0] if c["id"] == cid)

    def held_calls(self, n=2, **kw):
        ids = self.calls(n, PARKED, **kw)
        self.dec.intake(self.lines(ids))
        return ids

    # ------------------------------------------------------------ time only

    def test_time_alone_leaves_a_parked_lane_parked_with_one_message(self):
        ids = self.held_calls(3)
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED), self.wakes(PARKED)), (1, 0, 0))
        self.assertEqual(self.named(self.inbox(PARKED)[0]["text"]), set(ids))
        self.assertTrue(all(r.get("held") for r in self.pinged()))

    def test_the_card_says_not_rechecked_with_its_age(self):
        cid, = self.held_calls(1)
        card = self.card(cid)
        self.assertEqual(card["notRechecked"], [PARKED])
        text = "\n".join(self.dec.stale_card_lines(card))
        self.assertIn("not rechecked: %s is parked" % PARKED, text)
        self.assertIn("open 3d", text)

    def test_a_live_lane_is_still_woken(self):
        self.dec.intake(self.lines(self.calls(2, LIVE)))
        self.assertEqual((len(self.inbox(LIVE)), self.wakes(LIVE), self.reopens(LIVE)), (1, 1, 0))

    # ------------------------------------------------------------ the answer depends on it

    def test_a_moved_subject_reopens(self):
        ids = self.calls(2, PARKED)
        self.dec.intake(self.lines(ids[:1], "moved: state open -> merged") + "\n" + self.lines(ids[1:]))
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (1, 1))

    def test_an_urgent_call_reopens(self):
        self.dec.intake(self.lines(self.calls(1, PARKED, urgent=True)))
        self.assertEqual(self.reopens(PARKED), 1)

    def test_a_call_that_acts_outside_the_fleet_reopens(self):
        self.dec.intake(self.lines(self.calls(1, PARKED, options=["merge the pull request", "wait"])))
        self.assertEqual(self.reopens(PARKED), 1)

    def test_a_pin_that_moves_after_the_quiet_recheck_reopens_once(self):
        cid, = self.held_calls(1, subject=PIN)
        self.assertEqual(self.reopens(PARKED), 0)
        moved = dict(PIN, state="merged")
        with mock.patch.object(self.stale, "read_subject", return_value=moved):
            self.watch_upkeep()
            self.watch_upkeep()
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (2, 1))
        self.assertIn("moved:", self.inbox(PARKED)[1]["text"])
        self.assertIn(cid, self.inbox(PARKED)[1]["text"])

    def test_upkeep_alone_never_reopens_for_time(self):
        self.held_calls(2)
        self.watch_upkeep()
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (1, 0))

    def test_changed_facts_reopen_from_upkeep(self):
        cid, = self.calls(1, PARKED, at=ago(minutes=5))
        with mock.patch.object(self.stale, "facts_changed", return_value=True):
            self.watch_upkeep()
            self.watch_upkeep()
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (1, 1))
        self.assertIn(cid, self.inbox(PARKED)[0]["text"])

    def test_answering_on_changed_facts_reopens_and_keeps_the_answer_in_view(self):
        cid, = self.held_calls(1)
        with mock.patch.object(self.stale, "facts_changed", return_value=True), \
                mock.patch.object(self.mesh, "answer_fence", lambda **_: "decide"):
            with self.assertRaises(self.mesh.Refused):
                self.dec.pick(cid, option="a", via="cli", frontend="cli")
            self.assertEqual(self.reopens(PARKED), 1)
            self.assertEqual(self.mesh.get_decision(cid)["status"], "open")
            last = self.inbox(PARKED)[-1]["text"]
            self.assertIn("not recorded", last)
            self.assertIn("yes", last)
            self.assertIn("was not recorded", "\n".join(self.dec.stale_card_lines(self.card(cid))))

    def watch_upkeep(self):
        self.watch.Engine(str(self.state), {})._held(self.stale.utcnow())

    # ------------------------------------------------------------ pause

    def test_nothing_is_reopened_while_paused(self):
        (self.state / "pause.json").write_text(json.dumps({"at": ago(minutes=1), "by": "test"}))
        self.held_calls(2)
        self.dec.intake(self.lines(self.calls(1, "rq-other", start=50, urgent=True)))
        self.lanes(**{PARKED: "parked", "rq-other": "parked"})
        self.dec.intake(self.lines(self.calls(1, "rq-other", start=60, urgent=True)))
        self.assertEqual((self.reopens(PARKED), self.reopens("rq-other"), self.wakes(LIVE)), (0, 0, 0))
        marks = sorted(p.name for p in (self.state / "pause-held").glob("*.json"))
        self.assertNotIn(PARKED + ".json", marks)
        self.assertIn("rq-other.json", marks)

    # ------------------------------------------------------------ waves

    def test_live_askers_are_woken_in_groups_with_a_gap(self):
        names = ["rq-w%d" % i for i in range(5)]
        self.lanes(**{n: "live" for n in names})
        os.environ.update(FLEET_RECHECK_WAVE_SIZE="2", FLEET_RECHECK_WAVE_GAP="3")
        lines = [self.lines(self.calls(1, n, start=100 + i)) for i, n in enumerate(names)]
        order = []
        with mock.patch.object(self.dec.time, "sleep", side_effect=lambda s: order.append(("gap", s))), \
                mock.patch.object(self.mesh, "deliver", side_effect=lambda f, t, x, **k: order.append(t) or "ok"):
            self.dec.intake("\n".join(lines))
        self.assertEqual(order, [names[0], names[1], ("gap", 3.0), names[2], names[3], ("gap", 3.0), names[4]])


if __name__ == "__main__":
    unittest.main()
