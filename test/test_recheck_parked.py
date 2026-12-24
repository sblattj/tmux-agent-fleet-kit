"""A recheck that is only about time waits in a parked lane's inbox; one the answer depends on reopens it (#1073).
Every lane is made up, on a temp FLEET_STATE. Wakes are counted by a stub codex and reopens by a stub fleet."""
import contextlib
import datetime
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # run as test.test_recheck_parked too
import test_recheck_batch as batch

ago, DESK = batch.ago, batch.DESK
PARKED, LIVE = "rq-parked", "rq-live"
HOUR = datetime.timedelta(hours=1)
PIN = {"type": "pr", "ref": "acme/widget#7", "state": "open", "headSha": "a" * 40}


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

    def clock(self, sleep):
        """SLEEP for the module under test only: a patch on time.sleep would also hit subprocess's own waits."""
        return mock.patch.object(self.dec, "time",
                                 types.SimpleNamespace(sleep=sleep, time=time.time, monotonic=time.monotonic))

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
        self.assertTrue(all(r.get("held") for r in self.pinged() if not r.get("sending")))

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

    def test_changed_facts_on_a_held_call_reopen_once(self):
        cid, = self.held_calls(1)
        with mock.patch.object(self.stale, "facts_changed", return_value=True):
            self.watch_upkeep()
            self.watch_upkeep()
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (2, 1))
        self.assertIn(cid, self.inbox(PARKED)[1]["text"])

    def test_a_call_that_is_not_due_is_left_to_the_desk(self):
        self.calls(1, PARKED, at=ago(minutes=5))
        with mock.patch.object(self.stale, "facts_changed", return_value=True):
            self.watch_upkeep()
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (0, 0))

    def test_one_change_reopens_once_however_it_is_seen(self):
        self.dec.intake(self.lines(self.calls(1, PARKED), "moved: state open -> merged"))
        with mock.patch.object(self.stale, "facts_changed", return_value=True):
            self.watch_upkeep()
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (1, 1))

    def test_an_unchanged_held_pin_is_refreshed_once(self):
        cid, = self.held_calls(1, subject=PIN)
        with mock.patch.object(self.stale, "read_subject", return_value=dict(PIN)) as read:
            self.watch_upkeep()
            version = self.mesh.decision_version(self.mesh.get_decision(cid))
            self.watch_upkeep()
        self.assertEqual(read.call_count, 1)
        self.assertEqual(self.mesh.decision_version(self.mesh.get_decision(cid)), version)

    def test_a_moved_head_reopens(self):
        self.held_calls(1, subject=PIN)
        with mock.patch.object(self.stale, "read_subject", return_value=dict(PIN, headSha="b" * 40)):
            self.watch_upkeep()
        self.assertEqual(self.reopens(PARKED), 1)
        self.assertIn("head", self.inbox(PARKED)[-1]["text"])

    def test_a_failed_reopen_is_tried_again_and_bounded(self):
        cid, = self.held_calls(1)
        stub = self.state / "fleet"
        stub.write_text('#!/bin/sh\nprintf "%%s\\n" "$2" >> "%s"\nexit 1\n' % self.reopen_log)
        with mock.patch.object(self.stale, "facts_changed", return_value=True):
            for _ in range(6):
                self.watch_upkeep()
        self.assertEqual(self.reopens(PARKED), 3)

    def test_held_rechecks_never_sleep_and_take_a_group_a_pass(self):
        names = ["rq-h%d" % i for i in range(3)]
        self.lanes(**{n: "parked" for n in names})
        for i, n in enumerate(names):
            self.dec.intake(self.lines(self.calls(1, n, start=200 + i)))
        os.environ.update(FLEET_RECHECK_WAVE_SIZE="2", FLEET_RECHECK_WAVE_GAP="9")
        with mock.patch.object(self.stale, "facts_changed", return_value=True), \
                self.clock(mock.Mock(side_effect=AssertionError("slept"))):
            self.watch_upkeep()
            first = sum(self.reopens(n) for n in names)
            self.watch_upkeep()
        self.assertEqual((first, sum(self.reopens(n) for n in names)), (2, 3))

    def test_the_intake_lock_is_free_while_lanes_are_told(self):
        free = []

        def deliver(*a, **k):
            with open(os.path.join(self.dec.decide_dir(), ".intake.lock"), "a+") as lk:
                try:
                    fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free.append(True)
                except BlockingIOError:
                    free.append(False)
            return "ok"

        with mock.patch.object(self.mesh, "deliver", side_effect=deliver):
            self.dec.intake(self.lines(self.calls(1, LIVE)))
        self.assertEqual(free, [True])

    def test_upkeep_during_a_send_does_not_tell_the_asker_twice(self):
        real, inside = self.mesh.deliver, []

        def deliver(*a, **k):
            if not inside:
                inside.append(1)
                self.watch_upkeep()
            return real(*a, **k)

        with mock.patch.object(self.stale, "facts_changed", return_value=True), \
                mock.patch.object(self.mesh, "deliver", side_effect=deliver):
            self.dec.intake(self.lines(self.calls(1, PARKED)))
        self.assertEqual((len(self.inbox(PARKED)), self.reopens(PARKED)), (1, 1))

    def test_a_call_marked_external_is_not_held(self):
        self.dec.intake(self.lines(self.calls(1, PARKED, external=True)))
        self.assertEqual(self.reopens(PARKED), 1)

    # ------------------------------------------------------------ the human sees it

    def test_a_held_call_stays_on_the_two_card_screen(self):
        import fleet_decide_queue as queue
        cid, = self.held_calls(1)
        slots = queue.view(self.mesh.decisions(), [])[0]
        self.assertIn(cid, slots)

    def test_a_held_card_gives_its_slot_to_a_fresh_call(self):
        import fleet_decide_queue as queue
        held = self.held_calls(2)
        slots = queue.view(self.mesh.decisions(), [])[0]
        fresh, = self.calls(1, LIVE, at=ago(minutes=5), start=300, urgent=True)
        after = queue.view(self.mesh.decisions(), slots)[0]
        self.assertEqual(sorted(slots), sorted(held))
        self.assertIn(fresh, after)
        self.assertEqual(queue.view(self.mesh.decisions(), slots, fill=False)[0], slots)

    def fresh_beside_held(self, **patches):
        import fleet_decide_queue as queue
        self.held_calls(2)
        fresh = self.calls(2, LIVE, at=ago(minutes=5), start=300)
        first = queue.view(self.mesh.decisions(), [])[0]
        with mock.patch.object(queue.hold, "busy_until", return_value=self.stale.utcnow() + HOUR):
            busy = queue.view(self.mesh.decisions(), first)[0]
        return queue, fresh, first, busy

    def test_held_cards_only_fill_slots_fresh_calls_leave(self):
        queue, fresh, first, busy = self.fresh_beside_held()
        self.assertEqual((sorted(first), sorted(busy)), (fresh, fresh))
        self.assertEqual(queue.view(self.mesh.decisions(), first)[0], first)

    def test_an_urgent_call_takes_a_held_slot_and_the_held_one_stays_in_the_other(self):
        import fleet_decide_queue as queue
        held = self.held_calls(2)
        slots = queue.view(self.mesh.decisions(), [])[0]
        urgent, = self.calls(1, LIVE, at=ago(minutes=5), start=300, urgent=True)
        after = queue.view(self.mesh.decisions(), slots)[0]
        self.assertEqual(sorted(slots), sorted(held))
        self.assertIn(urgent, after)
        self.assertIn(after[1 - after.index(urgent)], held)
        self.assertEqual(queue.view(self.mesh.decisions(), after)[0], after)
        self.assertEqual(queue.view(self.mesh.decisions(), after, fill=False)[0], after)

    def test_the_open_call_says_not_rechecked(self):
        import contextlib
        import io
        import fleet_decide_queue as queue
        cid, = self.held_calls(1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            queue.background(cid)
        self.assertIn("not rechecked: %s is parked" % PARKED, out.getvalue())

    def test_the_fleet_ui_page_gets_both_notes(self):
        """The hub's card says them too, and a roster it can't read costs the notes, never the card."""
        import fleet_ui_calls
        cid, live = self.held_calls(1)[0], self.calls(1, LIVE, start=9, at=ago(minutes=5))[0]
        card = lambda c: fleet_ui_calls._card(self.mesh.get_decision(c))
        self.assertEqual((card(cid)["notRechecked"], card(cid)["refusedAnswer"]), ([PARKED], None))
        self.assertEqual((card(live)["notRechecked"], card(live)["refusedAnswer"]), ([], None))
        self.mesh.refused_answer(self.mesh.get_decision(cid), "a: yes", "out of date", False)
        refused = card(cid)["refusedAnswer"]
        self.assertEqual((refused["answer"], set(refused)), ("a: yes", {"answer", "at"}))
        with mock.patch.object(self.mesh, "load_roster", side_effect=ValueError("torn")):
            self.assertEqual((card(cid)["id"], card(cid)["notRechecked"]), (cid, []))

    def test_a_letter_on_facts_that_changed_after_display_is_kept(self):
        import fleet_decide_queue as queue
        cid, = self.calls(1, PARKED, at=ago(minutes=5))
        row = self.mesh.get_decision(cid)
        with mock.patch.object(queue, "require_view", side_effect=queue.Changed("changed")), \
                mock.patch.object(self.stale, "facts_changed", return_value=True), \
                mock.patch.object(self.mesh, "answer_fence", lambda **_: "decide"), \
                mock.patch.object(queue, "quiet_setting", return_value={}):
            with self.assertRaises(queue.Changed):
                queue.answer("a", "0" * 64, target=row["id"])
        self.assertEqual(self.reopens(PARKED), 1)
        self.assertEqual(self.mesh.refused_answer_of(self.mesh.get_decision(cid))["answer"], "a: yes")

    def shown_receipt(self, queue):
        out = io.StringIO()
        with mock.patch.object(queue, "quiet_setting", return_value={}), contextlib.redirect_stdout(out):
            queue.show(width=100, receipt=True)
        return out.getvalue().split("View receipt: ")[1].split()[0]

    def bare_a_on_changed_cards(self, receipt=None):
        import fleet_decide_queue as queue
        first, second = self.calls(2, PARKED, at=ago(minutes=5))
        shown = self.shown_receipt(queue)
        with mock.patch.object(queue, "require_view", side_effect=queue.Changed("changed")), \
                mock.patch.object(self.stale, "facts_changed", side_effect=lambda row, *_: row["id"] == first), \
                mock.patch.object(self.mesh, "answer_fence", lambda **_: "decide"), \
                mock.patch.object(queue, "quiet_setting", return_value={}):
            with self.assertRaises(queue.Changed):
                queue.answer("a", receipt or shown)
        return [self.mesh.refused_answer_of(self.mesh.get_decision(c)) for c in (first, second)]

    def test_a_bare_letter_with_an_old_receipt_is_credited_to_no_call(self):
        self.assertEqual(self.bare_a_on_changed_cards("0" * 64), [None, None])

    def test_a_bare_letter_names_the_cards_shown_not_a_later_plain_redraw(self):
        import fleet_decide_queue as queue
        shown_ids = self.calls(2, PARKED, at=ago(minutes=5))
        shown = self.shown_receipt(queue)
        with queue.queue_lock() as path:
            state = queue.queue_state(path)
            self.mesh._atomic_write(path, json.dumps(dict(state, slots=["Q900", shown_ids[1]])))
        self.assertEqual(sorted(queue.named_picks("a", shown, None, None)), shown_ids)

    def test_a_bare_letter_for_two_cards_is_kept_when_one_changed(self):
        first, second = self.bare_a_on_changed_cards()
        self.assertEqual((first["answer"], second), ("a: yes", None))
        self.assertEqual(self.reopens(PARKED), 1)

    def test_a_long_refused_answer_is_clipped_on_the_card(self):
        note, = self.mesh.recheck_notes({"refusedAnswer": {"answer": "x" * 900, "at": "T"}})
        self.assertLess(len(note), 200)

    def test_a_watch_pin_refresh_keeps_the_refused_answer(self):
        cid, = self.held_calls(1)
        self.mesh.refused_answer(self.mesh.get_decision(cid), "a: yes", "out of date", False)
        self.mesh.update_decision(cid, lambda r: r.update(refreshedAt=ago(minutes=-5)))
        self.assertIsNotNone(self.mesh.refused_answer_of(self.mesh.get_decision(cid)))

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

    def test_the_two_card_screen_says_not_rechecked(self):
        import fleet_calls_table
        import fleet_decide_queue as queue
        cid, = self.held_calls(1)
        row = self.mesh.get_decision(cid)
        groups = queue.card_lines(fleet_calls_table.call_entry(row), row, 100)
        self.assertIn("not rechecked: %s is parked" % PARKED, "\n".join(groups[0]))

    def test_a_held_call_with_an_unreadable_pin_stays_on_screen(self):
        import contextlib
        import io
        import fleet_decide_queue as queue
        cid, = self.held_calls(1, subject=PIN)
        out = io.StringIO()
        with mock.patch.object(self.stale, "read_subject", side_effect=RuntimeError("gh is down")), \
                contextlib.redirect_stdout(out):
            queue.show(width=100)
        self.assertIn("Made-up question %s?" % cid, out.getvalue())

    def test_an_interrupted_send_comes_back(self):
        cid, = self.calls(1, PARKED)
        row = self.mesh.get_decision(cid)
        path = self.stale.ledger_paths(str(self.state))["pinged"]
        base = {"id": cid, "recheckAfter": self.stale.due_iso(row), "to": PARKED, "sending": True}
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.stale.append_jsonl(path, [dict(base, at=ago(minutes=20))])
        self.assertEqual(len(self.stale.recheck_again(path, self.stale.utcnow())), 1)
        self.stale.append_jsonl(path, [dict(base, at=ago(minutes=1))])
        self.assertEqual(self.stale.recheck_again(path, self.stale.utcnow()), {})

    def test_a_lane_that_parked_after_it_was_asked_is_still_checked(self):
        self.lanes(**{PARKED: "live"})
        self.dec.intake(self.lines(self.calls(1, PARKED, subject=PIN)))
        self.lanes(**{PARKED: "parked"})
        with mock.patch.object(self.stale, "read_subject", return_value=dict(PIN, state="merged")):
            self.watch_upkeep()
        self.assertEqual(self.reopens(PARKED), 1)

    def test_the_intake_lock_is_free_while_pins_are_read(self):
        self.held_calls(1, subject=PIN)
        free = []

        def read(*a, **k):
            with open(os.path.join(self.dec.decide_dir(), ".intake.lock"), "a+") as lk:
                try:
                    fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free.append(True)
                except BlockingIOError:
                    free.append(False)
            return dict(PIN)

        with mock.patch.object(self.stale, "read_subject", side_effect=read):
            self.watch_upkeep()
        self.assertEqual(free, [True])

    # ------------------------------------------------------------ pause

    def test_nothing_is_reopened_while_paused(self):
        (self.state / "pause.json").write_text(json.dumps({"at": ago(minutes=1), "since": ago(minutes=1), "by": "test"}))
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
        with self.clock(lambda s: order.append(("gap", s))), \
                mock.patch.object(self.mesh, "deliver", side_effect=lambda f, t, x, **k: order.append(t) or "ok"):
            self.dec.intake("\n".join(lines))
        self.assertEqual(order, [names[0], names[1], ("gap", 3.0), names[2], names[3], ("gap", 3.0), names[4]])


if __name__ == "__main__":
    unittest.main()
