#!/usr/bin/env python3
"""The wait before an answer leaves the hub (#1078, lib/fleet_ui_hold.py): undo, batches, a closed page, a hub that
stops, and never the same answer twice. Run: python3 -m unittest test.test_ui_hold -v

The rules under test: an answer is `waiting` for WAIT seconds, then `sending`, `typed` and `recorded`; or it ends as
`undone`, `not-sent` (with the reason) or `unsure`. DECIDE records, so nothing here may change the decision store."""
import json
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import UiCase  # noqa: E402
import side_list_calls  # noqa: E402

import fleet_mesh  # noqa: E402
import fleet_ui_api  # noqa: E402
import fleet_ui_hold as hold  # noqa: E402
import fleet_ui_input  # noqa: E402

K = side_list_calls.KINDS
T0 = 2000000000.0  # the ledger's clock is passed in; the calls' own ages use the real clock


class Case(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        side_list_calls.fill(self.state)
        self.typed, self.breaks = [], None
        p = mock.patch.object(fleet_ui_input, "type_input", self.type_input)
        p.start()
        self.addCleanup(p.stop)

    def type_input(self, ctx, name, text, submit, images=None):
        if self.breaks:
            raise self.breaks
        self.typed.append(text)
        return 200, {"ok": True, "detail": "typed"}

    def store(self):
        return os.path.join(self.state, "decisions.jsonl")

    def raw(self):
        with open(self.store(), "rb") as f:
            return f.read()

    def row(self, cid):
        return next(r for r in map(json.loads, self.raw().decode().splitlines()) if r["id"] == cid)

    def edit(self, cid, **change):
        rows = [json.loads(ln) for ln in self.raw().decode().splitlines()]
        with open(self.store(), "w", encoding="utf-8") as f:
            f.write("".join(json.dumps(dict(r, **change) if r["id"] == cid else r) + "\n" for r in rows))

    def item(self, cid, letter="a", **over):
        return dict({"id": cid, "letter": letter, "version": fleet_mesh.decision_version(self.row(cid))}, **over)

    def put(self, *items, key="k1", now=T0):
        return hold.put(self.ctx(), {"key": key, "items": list(items)}, now=now)[1]["entry"]

    def refused(self, *items, key="k1", now=T0):
        with self.assertRaises(fleet_ui_api.ApiError) as e:
            hold.put(self.ctx(), {"key": key, "items": list(items)}, now=now)
        return e.exception

    def step(self, now):
        hold.step(self.ctx(), now=now)

    def entry(self, eid, now=T0):
        return next(e for e in hold.entries(self.ctx(), now=now)[1]["entries"] if e["id"] == eid)

    def until(self, ok, sec=20):
        end = hold.time.monotonic() + sec
        while not ok() and hold.time.monotonic() < end:
            hold.time.sleep(0.02)
        return ok()

    def undo(self, eid, now=T0):
        return hold.undo(self.ctx(), eid, now=now)[1]


class TestWaitAndUndo(Case):
    def test_an_answer_waits_then_is_typed_once_and_the_store_is_untouched(self):
        before = self.raw()
        e = self.put(self.item("Q217"))
        self.assertEqual((e["state"], e["leavesIn"]), ("waiting", hold.WAIT))
        self.step(T0 + hold.WAIT - 1)
        self.assertEqual(self.typed, [])
        for late in (0, 1, 60):
            self.step(T0 + hold.WAIT + late)
        self.assertEqual(self.typed, ["217a"])
        self.assertEqual(self.entry(e["id"])["state"], "typed")
        self.assertEqual(self.raw(), before)

    def test_undo_inside_the_wait_stops_it_for_good(self):
        e = self.put(self.item("Q217"))
        self.assertEqual(self.undo(e["id"], T0 + 5), {"ok": True, "undone": True, "state": "undone"})
        self.step(T0 + 100)
        self.assertEqual(self.typed, [])

    def test_the_wait_starts_when_it_is_booked_not_when_the_click_came_in(self):
        # DECIDE is slow: another answer is being typed and holds the store for longer than the whole wait
        clock, held, go = [T0], threading.Event(), threading.Event()
        ctx, out, item = self.ctx(), [], self.item("Q217")

        def slow(rows):
            held.set()
            go.wait(20)
        other = threading.Thread(target=lambda: ctx.mesh._with_decisions(slow, write=False, path=ctx.path("decisions.jsonl")))
        other.start()
        self.assertTrue(held.wait(20))
        with mock.patch.object(hold.time, "time", lambda: clock[0]):
            click = threading.Thread(target=lambda: out.append(hold.put(ctx, {"key": "k1", "items": [item]})[1]["entry"]))
            click.start()
            click.join(0.3)  # still kept waiting by the other one
            self.assertEqual(out, [])
            clock[0] = T0 + 12
            go.set()
            [t.join(20) for t in (click, other)]
        self.assertEqual(out[0]["leavesIn"], hold.WAIT)
        self.step(T0 + 13)
        self.assertEqual(self.typed, [])
        self.assertTrue(self.undo(out[0]["id"], T0 + 14)["undone"])

    def test_undo_after_it_went_says_so_and_changes_nothing(self):
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.undo(e["id"], T0 + 11), {"ok": True, "undone": False, "state": "typed"})
        self.assertEqual(self.entry(e["id"])["state"], "typed")

    def test_undo_while_it_is_being_typed_loses_and_says_so(self):
        e, got = self.put(self.item("Q217")), []
        real = self.type_input

        def typing(*a, **k):
            t = threading.Thread(target=lambda: got.append(self.undo(e["id"], T0 + 10)))
            t.start()
            t.join(20)
            return real(*a, **k)
        with mock.patch.object(fleet_ui_input, "type_input", typing):
            self.step(T0 + hold.WAIT)
        self.assertEqual(got, [{"ok": True, "undone": False, "state": "sending"}])
        self.assertEqual(self.typed, ["217a"])

    def test_after_undo_the_call_can_be_answered_again(self):
        self.undo(self.put(self.item("Q217"))["id"])
        self.put(self.item("Q217", "b"), key="k2")
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.typed, ["217b"])

    def test_own_words_wait_too(self):
        e = self.put(self.item("Q210", None, text="Say that nothing is here yet"))
        self.step(T0 + hold.WAIT)
        self.assertEqual((self.typed, self.entry(e["id"])["state"]),
                         (["Q210: Say that nothing is here yet"], "typed"))


class TestNeverTwice(Case):
    def test_the_same_click_sent_again_is_one_entry(self):
        a, b = self.put(self.item("Q217")), self.put(self.item("Q217"))
        self.assertEqual(a["id"], b["id"])
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.typed, ["217a"])

    def test_a_second_page_is_refused_while_it_waits_and_after_it_went(self):
        self.put(self.item("Q217"))
        self.assertEqual((self.refused(self.item("Q217", "b"), key="k2").status), 409)
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.refused(self.item("Q217", "b"), key="k3").code, "already_answered")
        self.step(T0 + 100)
        self.assertEqual(self.typed, ["217a"])

    def test_the_route_that_answers_at_once_looks_at_the_waiting_ones(self):
        self.put(self.item("Q217"))
        status, body, _ = fleet_ui_api.dispatch("POST", "/calls/Q217/answer", {}, self.item("Q217", "b"), self.ctx())
        self.assertEqual((status, body["error"], self.typed), (409, "already_answered", []))

    def at_once(self, cid, **body):
        status, out, _ = fleet_ui_api.dispatch("POST", "/calls/%s/answer" % cid, {}, body, self.ctx())
        return status, out.get("error")

    def test_an_answer_typed_at_once_counts_for_the_waiting_ones_too(self):
        self.assertEqual(self.at_once("Q217", letter="a", version=self.item("Q217")["version"]), (200, None))
        self.assertEqual(self.at_once("Q218", letter="a"), (200, None))  # an older client sends no version
        for cid in ("Q217", "Q218"):
            self.assertEqual(self.refused(self.item(cid)).code, "already_answered")
        self.assertEqual(self.typed, ["217a", "218a"])

    def test_an_answer_that_was_not_typed_at_once_leaves_the_call_free(self):
        self.breaks = fleet_ui_api.ApiError(409, "busy", "the box holds text")
        self.assertEqual(self.at_once("Q217", letter="a"), (409, "busy"))
        self.breaks = None
        self.put(self.item("Q217"))

    def test_a_joined_call_is_answered_with_its_partner(self):
        self.put(self.item(K["joinedA"]))
        self.assertEqual(self.refused(self.item(K["joinedB"]), key="k2").code, "already_answered")

    def test_a_call_that_changed_after_its_answer_went_can_be_answered_anew(self):
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.edit("Q217", question="Another question?")
        self.step(T0 + 20)
        got = self.entry(e["id"])
        self.assertEqual(got["state"], "unsure")
        self.assertIn("Q217 changed", got["reason"])
        self.put(self.item("Q217"), key="k2", now=T0 + 21)
        self.step(T0 + 21 + hold.WAIT)
        self.assertEqual(self.typed, ["217a", "217a"])

    def test_two_pages_at_the_same_moment_give_one_entry(self):
        out, gate, item = [], threading.Barrier(2), self.item("Q217")

        def go(key):
            gate.wait(20)
            try:
                out.append(hold.put(self.ctx(), {"key": key, "items": [item]}, now=T0)[0])
            except fleet_ui_api.ApiError as e:
                out.append(e.code)
        ts = [threading.Thread(target=go, args=(k,)) for k in ("k1", "k2")]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual(sorted(map(str, out)), ["200", "already_answered"])

    def test_two_hubs_stepping_at_once_type_it_once(self):
        self.put(self.item("Q217"))
        gate = threading.Barrier(4)

        def go():
            gate.wait(20)
            self.step(T0 + hold.WAIT)
        ts = [threading.Thread(target=go) for _ in range(4)]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        self.assertEqual(self.typed, ["217a"])


class TestHubStops(Case):
    def test_a_waiting_answer_survives_a_restart_and_goes_once(self):
        e = self.put(self.item("Q217"))
        hold.recover(self.ctx(), now=T0 + 300)  # a new hub starts
        self.assertEqual(self.entry(e["id"])["state"], "waiting")
        self.step(T0 + 300)
        self.step(T0 + 301)
        self.assertEqual(self.typed, ["217a"])

    def test_a_hub_that_died_while_typing_is_unsure_and_never_sends_again(self):
        e = self.put(self.item("Q217"))
        with mock.patch.object(fleet_ui_input, "type_input", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.step(T0 + hold.WAIT)
        hold.recover(self.ctx(), now=T0 + 20)
        self.step(T0 + 500)
        got = self.entry(e["id"], T0 + 500)
        self.assertEqual((got["state"], self.typed), ("unsure", []))
        self.assertIn("DECIDE", got["reason"])  # what to do next: look at the call there

    def test_an_unsure_answer_stays_until_it_is_settled(self):
        self.breaks = fleet_ui_api.ApiError(409, "unsure", "Enter was pressed")
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.entry(e["id"], T0 + 9e6)["state"], "unsure")
        self.assertEqual(self.refused(self.item("Q217", "b"), key="k2").code, "already_answered")
        hold.settle(self.ctx(), e["id"], now=T0 + 60)  # the human looked and says it did not arrive
        self.breaks = None
        self.put(self.item("Q217"), key="k3", now=T0 + 61)
        self.step(T0 + 61 + hold.WAIT)
        self.assertEqual(self.typed, ["217a"])

    def test_an_unsure_answer_settles_itself_when_decide_records_it(self):
        self.breaks = fleet_ui_api.ApiError(409, "unsure", "Enter was pressed")
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.edit("Q217", status="answered", answer="217a", answeredAt="2026-12-01T10:00:00Z")
        self.step(T0 + 20)
        self.assertEqual(self.entry(e["id"])["state"], "recorded")

    def test_a_typed_answer_nobody_recorded_can_be_settled_after_two_minutes(self):
        e = self.put(self.item("Q217"))
        self.step(T0 + 10)
        self.assertFalse(self.entry(e["id"], T0 + 60)["unrecorded"])
        with self.assertRaises(fleet_ui_api.ApiError):
            hold.settle(self.ctx(), e["id"], now=T0 + 60)
        self.assertTrue(self.entry(e["id"], T0 + 10 + hold.UNRECORDED)["unrecorded"])
        hold.settle(self.ctx(), e["id"], now=T0 + 10 + hold.UNRECORDED)
        self.put(self.item("Q217"), key="k2", now=T0 + 200)

    def test_an_answer_whose_hub_was_off_for_hours_does_not_leave(self):
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT + hold.LATE + 1)
        self.assertEqual((self.entry(e["id"])["state"], self.typed), ("not-sent", []))

    def test_a_waiting_answer_cannot_be_settled_away(self):
        e = self.put(self.item("Q217"))
        with self.assertRaises(fleet_ui_api.ApiError):
            hold.settle(self.ctx(), e["id"], now=T0)
        self.assertEqual(self.entry(e["id"])["state"], "waiting")

    def test_a_ledger_that_cannot_be_read_types_nothing_and_is_kept(self):
        self.put(self.item("Q217"))
        with open(hold.path(self.ctx()), "w") as f:
            f.write("{half")
        with self.assertRaises(fleet_ui_api.ApiError):
            hold.put(self.ctx(), {"key": "k2", "items": [self.item("Q218")]}, now=T0)
        self.step(T0 + 100)
        with open(hold.path(self.ctx())) as f:
            self.assertEqual((f.read(), self.typed), ("{half", []))


class TestLookedAtAgainWhenItLeaves(Case):
    def gone(self, cid, word, letter="a"):
        e = self.put(self.item(cid, letter))
        yield e
        self.step(T0 + hold.WAIT)
        got = self.entry(e["id"])
        self.assertEqual((got["state"], self.typed), ("not-sent", []))
        self.assertIn(word, got["reason"])

    def test_a_call_that_changed_is_not_sent(self):
        for _ in self.gone("Q217", "changed"):
            self.edit("Q217", question="Another question?")

    def test_a_call_answered_elsewhere_is_not_sent(self):
        for _ in self.gone("Q217", "closed"):
            self.edit("Q217", status="answered", answer="217b", answeredAt="2026-12-01T10:00:00Z")

    def test_a_call_marked_urgent_is_not_sent(self):
        for _ in self.gone("Q217", "changed"):
            self.edit("Q217", urgent=True)

    def test_a_call_that_comes_within_30_minutes_of_its_due_time_is_not_sent(self):
        for _ in self.gone(K["nearlyDue"], "urgent"):  # its version stays the same: only the clock moved
            self.addCleanup(mock.patch.stopall)
            later = hold.stale.utcnow() + side_list_calls.dt.timedelta(minutes=2)
            mock.patch.object(hold.stale, "utcnow", lambda: later).start()

    def test_a_call_that_goes_out_of_date_is_not_sent(self):
        for _ in self.gone(K["dueSoon"], "out of date"):
            self.addCleanup(mock.patch.stopall)
            later = hold.stale.utcnow() + side_list_calls.dt.timedelta(hours=1)
            mock.patch.object(hold.stale, "utcnow", lambda: later).start()

    def test_a_call_that_was_urgent_when_clicked_goes(self):
        self.put(self.item(K["urgent"]))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.typed, ["201a"])

    def test_a_busy_box_is_not_sent_and_not_tried_again(self):
        self.breaks = fleet_ui_api.ApiError(409, "busy", "the box holds text")
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.breaks = None
        self.step(T0 + 100)
        got = self.entry(e["id"])
        self.assertEqual((got["state"], got["reason"], self.typed), ("not-sent", "the box holds text", []))

    def test_a_failure_nobody_planned_for_is_unsure(self):
        self.breaks = RuntimeError("boom")
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.entry(e["id"])["state"], "unsure")

    def test_typed_but_enter_failed_is_unsure(self):
        self.breaks = fleet_ui_api.ApiError(502, "tmux_failed", "typed, but Enter failed")
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.entry(e["id"])["state"], "unsure")


class TestOutOfDateAndSendCalls(Case):
    def test_an_old_version_is_refused_at_the_click(self):
        old = self.item("Q217")
        self.edit("Q217", question="Another question?")
        self.assertEqual(self.refused(old).code, "stale_version")

    def test_a_version_is_required(self):
        self.assertEqual(self.refused({"id": "Q217", "letter": "a"}).code, "bad_body")

    def test_an_out_of_date_call_goes_only_from_a_page_that_showed_it_as_such(self):
        self.assertEqual(self.refused(self.item(K["stale"])).code, "out_of_date")
        self.put(self.item(K["stale"], sawStale=True))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.typed, ["204a"])

    def test_a_send_call_is_never_answered_here(self):
        err = self.refused(self.item(K["send"]))
        self.assertEqual(err.code, "send_call")
        self.assertIn("send NUMBER", err.detail)

    def test_a_letter_the_call_does_not_have(self):
        self.assertEqual(self.refused(self.item("Q217", "z")).code, "bad_letter")


class TestRoutes(Case):
    def go(self, method, path, body=None):
        status, out, _ = fleet_ui_api.dispatch(method, path, {}, body or {}, self.ctx())
        return status, out

    def test_the_whole_way_over_the_routes(self):
        self.assertIn("answers", fleet_ui_api.features())
        status, out = self.go("POST", "/answers", {"key": "k", "items": [self.item("Q217")]})
        self.assertEqual((status, out["entry"]["state"]), (200, "waiting"))
        eid = out["entry"]["id"]
        self.assertEqual([e["id"] for e in self.go("GET", "/answers")[1]["entries"]], [eid])
        self.assertEqual(self.go("POST", "/answers/%s/settle" % eid)[0], 409)
        self.assertEqual(self.go("POST", "/answers/%s/undo" % eid)[1]["undone"], True)
        self.assertEqual(self.go("POST", "/answers/0000/undo")[0], 404)
        for bad in ({}, {"key": "k"}, {"key": "k", "items": []}, {"key": 3, "items": [{}]}, {"key": "k", "items": ["Q1"]}):
            self.assertEqual(self.go("POST", "/answers", bad)[0], 400, bad)

    def test_the_hub_sends_a_waiting_answer_by_itself(self):
        with mock.patch.object(hold, "WAIT", 0):
            self.go("POST", "/answers", {"key": "k", "items": [self.item("Q217")]})
        stop = threading.Event()
        t = threading.Thread(target=hold.loop, args=(stop, self.ctx(), 0.02))
        t.start()
        self.addCleanup(lambda: (stop.set(), t.join(20)))
        self.assertTrue(self.until(lambda: self.typed == ["217a"]))

    def test_the_calls_say_what_the_page_needs(self):
        rows = {c["id"]: c["facts"] for c in self.go("GET", "/calls")[1]["calls"]}
        self.assertEqual({k for k, f in rows.items() if f["now"]}, {K["urgent"], K["auth"], K["dueSoon"]})
        self.assertEqual((rows[K["differ"]]["askerRec"], rows[K["differ"]]["deskRec"]), ("b", "a"))
        self.assertEqual(rows[K["posts"]]["posts"], ["a"])
        self.assertEqual(rows[K["waits"]]["lanes"], ["demo-api"])
        self.assertTrue(rows[K["send"]]["send"])
        self.assertEqual(rows[K["unchecked"]]["unchecked"], ["nothing reads the table"])
        self.assertIsNone(rows["Q217"]["alone"])

    def test_the_page_and_the_hub_agree_on_what_goes_in_a_batch(self):
        cards = [c for c in self.go("GET", "/calls")[1]["calls"] if c["id"] != "Q218"]
        for n, c in enumerate(cards):
            rec = next((o["letter"] for o in c["options"] if o["rec"]), "a")
            items = [self.item("Q218"), self.item(c["id"], rec)]
            if c["facts"]["alone"]:
                self.assertEqual(self.refused(*items, key="n%d" % n).code, "not_in_a_batch", c["id"])
            else:
                self.undo(self.put(*items, key="n%d" % n)["id"])


class TestWhenThingsFail(Case):
    """Each of these once ended in a wrong or a missing word about what was typed."""

    def fails_from(self, state):
        """The disk is full from the moment an answer would be saved as `state`."""
        real = fleet_mesh._atomic_write

        def write(path, text, **k):
            if path.endswith(hold.FILE) and '"state": "%s"' % state in text:
                raise OSError(28, "No space left on device")
            return real(path, text, **k)
        return mock.patch.object(fleet_mesh, "_atomic_write", write)

    def test_a_full_disk_after_the_typing_ends_as_unsure_and_types_no_more(self):
        e = self.put(self.item("Q217"))
        with self.fails_from("typed"):
            self.step(T0 + hold.WAIT)
        self.assertEqual((self.typed, self.entry(e["id"])["state"]), (["217a"], "sending"))
        self.step(T0 + 12)
        self.assertEqual((self.typed, self.entry(e["id"])["state"]), (["217a"], "unsure"))

    def test_a_full_disk_when_the_hub_starts_does_not_end_its_thread(self):
        dead = hold.claim(self.ctx(), "Q218", "v", "218a", "a", None, [])  # left by a hub that died while typing
        stop, wrote, disk = threading.Event(), [], self.fails_from("unsure")
        with mock.patch.object(fleet_mesh, "log", wrote.append):
            with disk:
                t = threading.Thread(target=hold.loop, args=(stop, self.ctx(), 0.02))
                t.start()
                self.addCleanup(lambda: (stop.set(), t.join(20)))
                self.assertTrue(self.until(lambda: wrote or not t.is_alive()))
            with mock.patch.object(hold, "WAIT", 0):
                self.put(self.item("Q217"), now=None)
            self.assertTrue(self.until(lambda: self.typed == ["217a"], 5), "the thread is gone")
        self.assertEqual(self.entry(dead)["state"], "unsure")

    def test_a_full_disk_is_said_and_books_nothing(self):
        with self.fails_from("waiting"):
            self.assertEqual(self.refused(self.item("Q217")).code, "ledger_failed")
        e = self.put(self.item("Q217"))
        with self.fails_from("undone"), self.assertRaises(fleet_ui_api.ApiError) as err:
            self.undo(e["id"])
        self.assertEqual((err.exception.code, self.entry(e["id"])["state"]), ("ledger_failed", "waiting"))

    def test_an_answer_being_typed_by_another_hub_is_not_taken_for_lost(self):
        e, seen, t = self.put(self.item("Q217")), [], []
        real = self.type_input

        def typing(*a, **k):
            t.append(threading.Thread(target=lambda: self.step(T0 + 10)))
            t[0].start()  # the other hub's turn has to wait for the store's lock
            t[0].join(0.3)
            seen.append((t[0].is_alive(), self.entry(e["id"])["state"]))
            return real(*a, **k)
        with mock.patch.object(fleet_ui_input, "type_input", typing):
            self.step(T0 + hold.WAIT)
        t[0].join(20)
        self.assertEqual((seen, self.typed, self.entry(e["id"])["state"]), ([(True, "sending")], ["217a"], "typed"))

    def test_text_left_in_the_box_is_unsure(self):
        e = self.put(self.item("Q217"))
        self.breaks = fleet_ui_input._maybe_left("Part of your text may still be in its input box")
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.entry(e["id"])["state"], "unsure")

    def test_the_box_code_says_when_text_was_left(self):
        box = fleet_ui_input.fleet_claude_box
        self.assertTrue(box.NotSent("x." + box._left(False)).left)
        self.assertTrue(box.Undrawn("x").left)
        self.assertFalse(box.NotSent("x." + box._left(True)).left)

    def test_a_call_missing_from_the_store_is_not_called_recorded(self):
        e = self.put(self.item("Q217"))
        self.step(T0 + hold.WAIT)
        os.rename(self.store(), self.store() + ".away")
        self.step(T0 + 12)
        self.assertEqual(self.entry(e["id"])["state"], "typed")

    def test_a_clock_set_back_starts_the_wait_again_and_no_more(self):
        e = self.put(self.item("Q217"))
        self.step(T0 - 7200)
        self.assertEqual((self.typed, self.entry(e["id"], T0 - 7200)["leavesIn"]), ([], hold.WAIT))
        self.step(T0 - 7200 + hold.WAIT)
        self.assertEqual(self.typed, ["217a"])

    def test_a_call_joined_during_the_wait_is_not_sent(self):
        e = self.put(self.item("Q217"))
        self.edit("Q217", joinedWith=["Q218"])
        self.step(T0 + hold.WAIT)
        self.assertEqual((self.entry(e["id"])["state"], self.typed), ("not-sent", []))
        self.assertIn("joined", self.entry(e["id"])["reason"])

    def test_the_same_key_for_another_answer_is_refused(self):
        self.put(self.item("Q217"))
        self.assertEqual(self.refused(self.item("Q217", "b")).code, "key_used")

    def test_words_that_cannot_be_typed_are_refused_at_the_click(self):
        self.assertEqual(self.refused(self.item("Q210", None, text="a\x1b[31m")).code, "bad_text")
        self.assertEqual(self.refused(self.item("Q210", None, text="x" * hold.MAX_TEXT)).code, "too_long")
        self.put(self.item("Q210", None, text="two\nlines"))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.typed, ["Q210: two lines"])


class TestBatch(Case):
    def alone(self, why, **change):
        """Q220 with `change` is refused beside Q218, for that reason, and goes in without it."""
        self.undo(self.put(self.item("Q218"), self.item("Q220", self.rec("Q220")), key="before")["id"])
        self.edit("Q220", **change)
        err = self.refused(self.item("Q218"), self.item("Q220", self.rec("Q220")))
        self.assertEqual(err.code, "not_in_a_batch", change)
        self.assertIn("Q220 " + why, err.detail)

    def rec(self, cid):
        return hold.ui_calls.recommended(self.row(cid))

    def test_a_post_written_in_the_question_stays_out(self):
        self.alone("can post outside", options=[], question="Ready? (a, rec) merge the PR (b) hold")

    def test_a_post_named_only_in_the_impact_line_stays_out(self):
        self.alone("can post outside", options=[{"letter": "a", "text": "Yes", "rec": True, "impact": "Merges acme#12"},
                                                {"letter": "b", "text": "No"}])

    def test_a_call_its_asker_marked_external_stays_out(self):
        self.alone("can post outside", external=True)

    def test_a_call_joined_to_an_unfit_one_stays_out(self):
        self.alone("is answered together with " + K["unchecked"], joinedWith=[K["unchecked"]])

    def test_a_call_joined_to_one_with_another_recommendation_stays_out(self):
        self.assertNotEqual(self.rec("Q219"), self.rec("Q220"))
        self.alone("is answered together with Q219, which has another recommendation", joinedWith=["Q219"])

    def test_a_batch_is_one_line_and_one_undo(self):
        e = self.put(self.item("Q217", "b"), self.item("Q218"), self.item("Q219", "b"))
        self.step(T0 + hold.WAIT)
        self.assertEqual(self.typed, ["217b 218a 219b"])
        self.assertEqual([i["id"] for i in self.entry(e["id"])["items"]], ["Q217", "Q218", "Q219"])

    def test_undo_takes_back_the_whole_batch(self):
        self.undo(self.put(self.item("Q217", "b"), self.item("Q218"))["id"])
        self.step(T0 + 100)
        self.assertEqual(self.typed, [])

    def test_one_call_that_may_not_go_in_refuses_all_and_says_which(self):
        for kind in ("posts", "send", "stale", "unchecked", "urgent", "auth", "subject", "differ"):
            err = self.refused(self.item("Q218"), self.item(K[kind], sawStale=True))
            self.assertEqual(err.code, "not_in_a_batch", kind)
            self.assertIn(K[kind], err.detail)
            self.assertNotIn("Q218", err.detail)
        self.assertEqual(hold.entries(self.ctx(), now=T0)[1]["entries"], [])

    def test_a_batch_takes_the_recommended_letter_only(self):
        self.assertEqual(self.refused(self.item("Q217", "a"), self.item("Q218")).code, "not_in_a_batch")  # Q217 recs b

    def test_own_words_do_not_go_in_a_batch(self):
        self.assertEqual(self.refused(self.item("Q218"), self.item("Q220", None, text="yes")).code, "not_in_a_batch")

    def test_joined_calls_go_in_once(self):
        self.assertEqual(self.refused(self.item(K["joinedA"]), self.item(K["joinedB"])).code, "not_in_a_batch")

    def test_the_same_call_twice(self):
        self.assertEqual(self.refused(self.item("Q218"), self.item("Q218")).code, "not_in_a_batch")

    def test_one_call_that_changes_during_the_wait_stops_the_whole_batch(self):
        e = self.put(self.item("Q217", "b"), self.item("Q218"))
        self.edit("Q218", question="Another question?")
        self.step(T0 + hold.WAIT)
        got = self.entry(e["id"])
        self.assertEqual((got["state"], self.typed), ("not-sent", []))
        self.assertIn("Q218", got["reason"])


if __name__ == "__main__":
    unittest.main()
