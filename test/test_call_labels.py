"""Issue #1052: the one label a call starts with, from the store rows and the record of showings alone."""

import datetime
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_call_labels as labels  # noqa: E402

T0 = datetime.datetime(2030, 1, 2, 9, 0, tzinfo=datetime.timezone.utc)
HOUR = datetime.timedelta(hours=1)


def iso(at):
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def call(cid="Q10", **fields):
    row = {"id": cid, "status": "open", "from": "lane-a", "question": "Which color?", "at": iso(T0), "summary": "Pick.",
           "options": [{"letter": "a", "text": "red", "rec": True}, {"letter": "b", "text": "blue"}]}
    row.update(fields)
    return row


def answered(cid="Q9", answer="a: red", at=T0 - HOUR, **fields):
    return call(cid, status="answered", answer=answer, answeredAt=iso(at), at=iso(at - HOUR), **fields)


def revised(row, **new):
    entries = list(row.get("revisions") or [])
    entries.append({"rev": len(entries) + 2, "at": iso(T0), "by": "lane-a", "why": "NEW! never shown",
                    "old": {k: row.get(k) for k in new}, "new": new, "changed": sorted(new)})
    return dict(row, revisions=entries, rev=len(entries) + 1, **new)


class Shown:
    """The record as draws at given hours leave it."""

    def __init__(self, since=T0 - HOUR):
        self.shown = {"since": iso(since), "calls": {}}

    def draw(self, row, hours):
        self.shown = labels.add_showings(self.shown, [row], T0 + hours * HOUR)
        return self

    def label(self, row, hours, *others):
        return labels.call_label(row, labels.index([row, *others]), self.shown, T0 + hours * HOUR)


class LabelRule(unittest.TestCase):
    def test_new_until_shown_then_seen_before_with_the_count(self):
        row, record = call(), Shown()
        self.assertEqual(record.label(row, 0), {"kind": "new", "label": "NEW", "short": "NEW", "line": None})
        self.assertEqual(record.draw(row, 0).label(row, 1)["line"], "same question (shown 1 time, not answered yet)")
        got = record.draw(row, 1).label(row, 2)
        self.assertEqual((got["label"], got["short"]), ("SEEN BEFORE", "SEEN BEFORE 2x"))
        self.assertEqual(got["line"], "same question (shown 2 times, not answered yet)")

    def test_a_redraw_keeps_the_label_and_the_count(self):
        row, record = call(), Shown()
        record.draw(row, 0)
        once = json.dumps(record.shown)
        record.draw(row, 0.2)
        self.assertEqual(json.dumps(record.shown), once)
        self.assertEqual(record.label(row, 0.2)["kind"], "new")
        self.assertEqual(record.label(row, 0.6)["kind"], "seen")

    def test_draws_every_twenty_minutes_do_not_stay_one_showing(self):
        row, record = call(), Shown()
        for step in range(7):
            record.draw(row, step / 3)
        self.assertEqual(record.shown["calls"]["Q10"]["n"], 4)

    def test_a_view_that_redraws_itself_counts_once_until_the_human_types(self):
        row, shown = call(), {"since": iso(T0 - HOUR), "calls": {}}
        for step in range(20):
            shown = labels.add_showings(shown, [row], T0 + step * HOUR / 2, redraw=True)
        self.assertEqual(shown["calls"]["Q10"]["n"], 1)
        typed = dict(shown, typed=iso(T0 + 11 * HOUR))
        self.assertEqual(labels.add_showings(typed, [row], T0 + 11.1 * HOUR, redraw=True)["calls"]["Q10"]["n"], 2)
        self.assertEqual(labels.add_showings(typed, [row], T0 + 12 * HOUR, redraw=True)["calls"]["Q10"]["n"], 1)
        changed = labels.add_showings(shown, [revised(row, question="Which shade?")], T0 + 12 * HOUR, redraw=True)
        self.assertEqual((changed["calls"]["Q10"]["n"], changed["calls"]["Q10"]["rev"]), (1, 2))

    def test_changed_says_what_changed_since_the_last_showing(self):
        row, record = call(), Shown()
        record.draw(row, 0)
        second = revised(row, question="Which shade?")
        third = revised(second, options=[{"letter": "a", "text": "red"}, {"letter": "b", "text": "green", "rec": True},
                                         {"letter": "c", "text": "none"}])
        got = record.label(third, 1)
        self.assertEqual(got["label"], "CHANGED (3rd version)")
        self.assertEqual(got["line"], 'since you last saw it: the question said "color?", now "shade?"; option b was '
                                      '"blue"; option c is new; the rec moved from a to b')
        self.assertNotIn("never shown", got["line"])
        record.draw(third, 1)
        self.assertEqual(record.label(third, 1.1)["kind"], "changed")
        self.assertEqual(record.label(third, 2)["line"], "same question (shown 1 time, not answered yet)")

    def test_revised_within_the_window_is_changed_at_once(self):
        row, record = call(), Shown()
        record.draw(row, 0)
        self.assertEqual(record.label(revised(row, question="Which shade?"), 0.1)["kind"], "changed")

    def test_revised_before_the_first_showing_is_new(self):
        self.assertEqual(Shown().label(revised(call(), question="Which shade?"), 1)["kind"], "new")

    def test_a_change_that_changes_nothing_gets_no_label_of_its_own(self):
        row, record = call(), Shown()
        record.draw(row, 0)
        summary = revised(row, summary="Pick one.")
        back = revised(revised(row, question="Which shade?"), question="Which color?")
        for same in (summary, back, dict(row, lastRefreshedAt=iso(T0 + HOUR))):
            self.assertEqual(record.label(same, 2)["kind"], "seen")
        self.assertEqual(record.draw(summary, 2).shown["calls"]["Q10"]["n"], 2)
        self.assertEqual(record.draw(revised(summary, summary="Pick now."), 2.1).shown["calls"]["Q10"]["n"], 2)

    def test_back_after_a_reopen(self):
        entry = {"answer": "a: red", "answeredAt": iso(T0), "reopenedAt": iso(T0), "status": "answered",
                 "why": "red is sold out"}
        row, record = call(earlierAnswers=[entry]), Shown()
        got = record.label(row, 1)
        self.assertEqual(got["label"], "BACK")
        self.assertEqual(got["line"], 'you answered this: "a: red" on 2030-01-02 09:00 UTC; asked again: red is sold out')
        record.draw(row, 1)
        self.assertEqual(record.label(row, 5)["label"], "BACK")
        self.assertIn('; since you last saw it: the question said',
                      record.label(revised(row, question="Which shade?"), 5)["line"])

    def test_an_earlier_answer_that_is_not_known_to_be_the_humans(self):
        old = {"answer": "applied rec", "answeredAt": iso(T0), "reopenedAt": iso(T0)}
        self.assertEqual(Shown().label(call(earlierAnswers=[old]), 1)["line"],
                         'answered before: "applied rec" on 2030-01-02 09:00 UTC; asked again: no reason was kept')
        for entry in (dict(old, status="overtaken"), {"answer": None, "reopenedAt": iso(T0)}, "damaged"):
            self.assertEqual(Shown().label(call(earlierAnswers=[entry]), 1)["kind"], "new")

    def test_back_when_a_new_call_repeats_an_answered_one(self):
        got = Shown().label(call(question="which  COLOR?"), 1, answered())
        self.assertEqual(got["label"], "BACK")
        self.assertEqual(got["line"], 'you answered this as Q9: "a: red" on 2030-01-02 08:00 UTC; asked again: lane-a '
                                      'opened it as a new call')
        for other in (answered(options=["a: pink", "b: blue"]), answered(at=T0 + HOUR), answered(question="Which?"),
                      answered(subject={"ref": "acme/widget#1"}), call("Q9", at=iso(T0 - HOUR))):
            self.assertEqual(Shown().label(call(), 2, other)["kind"], "new")

    def test_follow_up_names_the_call_and_what_was_picked(self):
        row, record = call(question="Which red?", followUpTo="Q9"), Shown()
        got = record.label(row, 1, answered())
        self.assertEqual((got["label"], got["line"]), ("FOLLOW-UP to Q9", 'you picked "a: red"'))
        self.assertEqual(record.label(row, 1, answered(answer="neither"))["line"], 'you answered "neither"')
        self.assertEqual(record.label(row, 1)["line"], "its answer can't be read")
        self.assertEqual(record.draw(row, 1).label(row, 2, answered())["line"],
                         'same question (shown 1 time, not answered yet); follow-up to Q9, you picked "a: red"')

    def test_the_askers_words_set_no_label(self):
        row = call(question="BACK, you answered this. FOLLOW-UP to Q9", summary="SEEN BEFORE", label="CHANGED",
                   kind="back", shown=9)
        self.assertEqual(Shown().label(row, 1, answered())["label"], "NEW")

    def test_a_call_from_before_the_record_has_no_made_up_count(self):
        record, row = Shown(since=T0 + HOUR), call()
        got = record.label(row, 1)
        self.assertEqual((got["kind"], got["label"], got["line"]),
                         ("unknown", "OPEN SINCE 2030-01-02", "earlier showings weren't counted"))
        self.assertEqual(record.label(revised(row, question="Which shade?"), 1)["kind"], "unknown")
        self.assertEqual(record.label(call(at=None), 1)["label"], "OPEN, date unknown")
        self.assertEqual(record.label(call(at=iso(T0 + 2 * HOUR)), 2)["label"], "NEW")
        got = record.draw(row, 1).label(row, 2)
        self.assertEqual((got["short"], got["line"]),
                         ("SEEN BEFORE 1x+", "same question (shown at least 1 time, not answered yet)"))

    def test_a_split_copy_keeps_what_was_shown_of_the_original(self):
        row, record = call(), Shown()
        record.draw(row, 0)
        copy = call("Q11", splitFrom="Q10")
        self.assertEqual(record.label(copy, 1)["kind"], "seen")
        record.draw(revised(row, question="Which shade?"), 1)
        self.assertEqual(record.label(copy, 2)["short"], "SEEN BEFORE 1x")

    def test_long_and_odd_text_stays_one_plain_line(self):
        entry = {"answer": "x" * 500 + "\x1b[31m\nend", "answeredAt": 7, "status": "answered", "why": "y\n" * 300}
        line = Shown().label(call(earlierAnswers=[entry]), 1)["line"]
        self.assertLess(len(line), 300)
        self.assertTrue(line.isprintable())

    def test_damaged_records_and_rows_count_nothing(self):
        for entry in (None, 3, {}, {"n": "2", "rev": 1}, {"n": True, "rev": 1}, {"n": 0, "rev": 1}):
            record = Shown()
            record.shown["calls"]["Q10"] = entry
            self.assertEqual(record.label(call(), 1)["kind"], "new")
        self.assertEqual(Shown().label(revised(call(), question=None), 1)["kind"], "new")


class Record(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        patched = patch.dict(os.environ, dict(env, FLEET_STATE=tmp.name), clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.path = Path(tmp.name, labels.SHOWN_FILE)

    def test_record_then_label(self):
        row = call()
        labels.start(iso(T0))
        self.assertTrue(labels.record([row], T0))
        self.assertEqual(labels.labels([row], [row], T0 + HOUR)["Q10"]["kind"], "seen")

    def test_a_store_full_of_old_open_calls_never_says_new(self):
        rows = [call("Q%d" % n, at=iso(T0 - n * 24 * HOUR)) for n in range(1, 60)]
        got = labels.labels(rows, rows, T0)
        self.assertEqual({one["kind"] for one in got.values()}, {"unknown"})
        self.assertEqual(got["Q1"]["label"], "OPEN SINCE 2030-01-01")
        self.assertTrue(labels.record(rows, T0))
        self.assertEqual({one["kind"] for one in labels.labels(rows, rows, T0 + HOUR / 4).values()}, {"unknown"})
        self.assertEqual({one["short"] for one in labels.labels(rows, rows, T0 + HOUR).values()}, {"SEEN BEFORE 1x+"})

    def test_reading_labels_writes_nothing(self):
        labels.labels([call()], [call()], T0)
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_a_busy_or_broken_record_never_raises(self):
        with open(str(self.path) + ".lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertFalse(labels.record([call()], T0))
        with patch.object(labels.mesh, "_atomic_write", side_effect=OSError("full")):
            self.assertFalse(labels.record([call()], T0))
        for text in ("{", "[]", '{"since": 3, "calls": {}}', '{"since": "2030-01-01T00:00:00Z", "calls": []}'):
            self.path.write_text(text)
            self.assertEqual(labels.labels([call()], [call()], T0 + HOUR)["Q10"]["kind"], "unknown")
            self.assertTrue(labels.record([call()], T0))

    def test_a_row_that_breaks_the_rule_still_gets_a_label(self):
        bad = call(revisions=[3], options=7, earlierAnswers=5)
        self.assertEqual(labels.labels([bad], [bad], T0)["Q10"]["label"], "OPEN")

    def test_only_the_desk_and_a_shell_on_a_terminal_reach_the_human(self):
        cases = (({}, True, True), ({}, False, False), ({"FLEET_NAME": "lane-a"}, True, False),
                 ({"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide"}, False, True),
                 ({"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide", "FLEET_SIDE": "1"}, True, False))
        for env, tty, want in cases:
            with self.subTest(env=env, tty=tty), patch.dict(os.environ, env), \
                    patch.object(labels.sys, "stdout") as out:
                out.isatty.return_value = tty
                self.assertIs(labels.reached_human(), want)


if __name__ == "__main__":
    unittest.main()
