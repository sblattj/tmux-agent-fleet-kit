"""Issue #1052: every call starts with its label on the cards, ll, lc and lr, and only a real showing is counted.
Runs the CLI only, so each label test fails by assertion on a kit without the labels."""

import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

from test.test_decisions import Base, FLEET, GOAL, ROOT, scrubbed_env

DESK = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}
NOW = datetime.datetime.now(datetime.timezone.utc)
LONG = "a very long answer that goes on " * 12


def ago(hours):
    return (NOW - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


class LabelBase(Base):
    def fixture(self):
        self.store = Path(self.state, "decisions.jsonl")
        self.shown = Path(self.state, "decisions-shown.json")

    def write(self, *rows, shown=None, since=100, typed=None):
        self.store.write_text("".join(json.dumps(r) + "\n" for r in rows))
        data = {"since": ago(since), "calls": shown or {}}
        if typed is not None:
            data["typed"] = ago(typed)
        self.shown.write_text(json.dumps(data))

    def call(self, cid="Q10", at=5, **fields):
        return dict({"id": cid, "status": "open", "from": "lane-a", "question": "Which color for the door?",
                     "at": ago(at), "ttl": "90h", "options": [{"letter": "a", "text": "red", "rec": True},
                                                              {"letter": "b", "text": "blue"}]}, **fields)

    def answered(self, cid="Q9", **fields):
        return self.call(cid, at=9, **dict({"status": "answered", "question": "Paint the door?", "answer": "b: blue", "answeredAt": ago(8)}, **fields))

    def show(self, view, width=140, **env):
        verb = {"cards": ["queue", "--receipt"]}.get(view, [view])
        return self.run_ok([FLEET, "decisions", *verb, "--width", str(width)], env=dict(DESK, **env)).stdout

    def count(self, cid="Q10"):
        return json.loads(self.shown.read_text())["calls"].get(cid, {}).get("n", 0)

    def age_showings(self, hours):
        """Move every recorded time back, as if `hours` had passed."""
        data = json.loads(self.shown.read_text())
        back = lambda t: (datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))
                          - datetime.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for entry in data["calls"].values():
            entry["at"] = back(entry["at"])
        if data.get("typed"):
            data["typed"] = back(data["typed"])
        self.shown.write_text(json.dumps(data))


class EachLabelOnEachView(LabelBase):
    def assert_label(self, full, short, *details):
        """The whole label above the call on the cards and in ll; the short one right after the id in lc and lr."""
        saved = self.shown.read_bytes()
        for view in ("cards", "ll"):
            with self.subTest(view=view):
                self.shown.write_bytes(saved)
                lines = self.show(view).splitlines()
                at = next(i for i, line in enumerate(lines) if re.match(r"Q10(\s|$)", line))
                start = next((i for i in range(at, -1, -1) if lines[i].startswith(full)), None)
                self.assertIsNotNone(start, "no %r above Q10 in:\n%s" % (full, "\n".join(lines)))
                above = " ".join(line.strip() for line in lines[start:at])
                for detail in details:
                    self.assertIn(detail, above)
        for view in ("lc", "lr"):
            with self.subTest(view=view):
                self.shown.write_bytes(saved)
                self.assertRegex(self.show(view), r"(?m)^\s*Q10\s+%s\s" % re.escape(short))

    def test_new(self):
        self.write(self.call())
        self.assert_label("NEW", "NEW")

    def test_seen_before(self):
        self.write(self.call(), shown={"Q10": {"n": 3, "rev": 1, "at": ago(2)}})
        self.assert_label("SEEN BEFORE", "SEEN BEFORE 3x", "same question (shown 3 times, not answered yet)")

    def test_changed(self):
        old, new = "Which color for the door?", "Which color for the gate?"
        row = self.call(question=new, rev=2, revisions=[
            {"rev": 2, "at": ago(1), "by": "lane-a", "why": "typo", "old": {"question": old},
             "new": {"question": new}, "changed": ["question"]}])
        self.write(row, shown={"Q10": {"n": 1, "rev": 1, "at": ago(2)}})
        self.assert_label("CHANGED (2nd version)", "CHANGED v2", "since you last saw it", "door?", "gate?")

    def test_back(self):
        self.write(self.call(earlierAnswers=[{"answer": "b: blue", "answeredAt": ago(4), "reopenedAt": ago(3),
                                              "status": "answered", "why": "the desk still had it open"}]))
        self.assert_label("BACK", "BACK", "you answered this", "b: blue", ago(4)[:10], "the desk still had it open")

    def test_follow_up(self):
        self.write(self.answered(), self.call(followUpTo="Q9"))
        self.assert_label("FOLLOW-UP to Q9", "FOLLOW-UP Q9", 'you picked "b: blue"')

    def test_an_old_row_gets_no_made_up_count(self):
        self.write(self.call(), since=1)
        self.assert_label("OPEN SINCE " + ago(5)[:10], "OPEN SINCE " + ago(5)[5:10], "earlier showings weren't counted")

    def test_json_carries_the_label(self):
        self.write(self.call())
        for view in ("ll", "lc", "lr"):
            data = json.loads(self.run_ok([FLEET, "decisions", view, "--json"], env=DESK).stdout)
            self.assertIn('"kind": "new"', json.dumps(data), view)
        self.assertEqual(self.count(), 0)


class Layout(LabelBase):
    def test_narrow_views_keep_every_line_in_width_and_the_label(self):
        self.write(self.answered(answer="b: " + LONG), self.call(followUpTo="Q9", question="Which color? " + LONG))
        for view in ("cards", "ll", "lc", "lr"):
            for width in (40, 60, 80):
                with self.subTest(view=view, width=width):
                    out = self.show(view, width)
                    self.assertIn("FOLLOW-UP", out)
                    if view != "ll":  # ll never cuts a word, with or without labels
                        self.assertLessEqual(max(map(len, out.splitlines()[:-1])), max(width, 40), out)

    def test_a_label_leaves_the_card_complete_and_its_receipt_alone(self):
        self.write(self.call())
        first = self.show("cards")
        self.age_showings(3)
        second = self.show("cards")
        self.assertIn("SEEN BEFORE", second)
        receipt = lambda out: re.search(r"(?m)^View receipt: (\S+)", out)
        self.assertTrue(receipt(first), first)
        self.assertEqual(receipt(first)[1], receipt(second)[1])
        self.run_ok([FLEET, "decisions", "queue", "input", "--shown", receipt(first)[1], "--", "Q10a"], env=DESK)
        self.assertEqual(self.log_lines()[-1]["id"], "Q10")


    def test_two_long_labels_stay_within_the_card_height(self):
        back = [{"answer": "b: " + LONG, "answeredAt": ago(4), "reopenedAt": ago(3), "status": "answered", "why": LONG}]
        long = [dict(o, downside="a downside " * 30) for o in self.call()["options"]]
        self.write(self.call("Q10", earlierAnswers=back, options=long), self.call("Q11", earlierAnswers=back,
                                                                                question="Which bell?", options=long))
        for lines in (9, 18, 60):
            out = self.show("cards", 60, LINES=str(lines))
            self.assertEqual(len(re.findall(r"(?m)^BACK: ", out)), 2, out)
            self.assertLessEqual(len(out.splitlines()), min(18, lines), out)

    def test_a_label_never_folds_a_card_that_fits(self):
        self.write(self.call(earlierAnswers=[{"answer": "b: " + LONG, "answeredAt": ago(4), "reopenedAt": ago(3),
                                              "status": "answered", "why": LONG}]))
        out = self.show("cards", 80, LINES="9")
        self.assertIn("  b: blue", out)
        self.assertLessEqual(len(out.splitlines()), 9, out)


class Reopened(LabelBase):
    def test_an_amended_answer_is_the_one_shown(self):
        self.write(self.call("Q9", question="Paint the door?"))
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the desk"])
        self.run_ok([FLEET, "decisions", "pick", "Q9", "a"], env=DESK)
        self.run_ok([FLEET, "decisions", "desk", "amend", "Q9", "make it green instead"], env=DESK)
        rows = [json.loads(line) for line in self.store.read_text().splitlines()]
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write(*rows, self.call(followUpTo="Q9"), self.call("Q12", question="Paint the door?", at=0)
                   | {"at": now, "from": "lane-b"})
        out = self.show("ll")
        self.assertRegex(out, r"FOLLOW-UP to Q9: you \w+ [^\n]*make it green instead")
        self.assertRegex(out, r"BACK: you answered this as Q9: [^\n]*make it green instead")

    def test_a_reopened_call_keeps_the_amended_answer_and_the_reason(self):
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m, json; row = json.loads(sys.argv[1])\n"
                "m.effective_answer_row = lambda r: dict(r, answer='a: red')\n"
                "m.reopen_decision(row, why='the desk still had it open'); print(json.dumps(row))"
                % os.path.join(ROOT, "lib"))
        row = json.loads(self.run_ok([sys.executable, "-c", code, json.dumps(self.answered("Q10"))]).stdout)
        self.assertEqual({k: v for k, v in row["earlierAnswers"][0].items() if k != "reopenedAt"},
                         {"answer": "a: red", "answeredAt": ago(8), "status": "answered",
                          "why": "the desk still had it open"})
        self.write(row)
        self.assertIn('BACK: you answered this: "a: red"', self.show("ll"))

    def test_a_new_call_that_repeats_an_answered_one_is_back(self):
        self.write(self.answered(question="Which color for the door?"), self.call(followUpTo="Q9"))
        out = self.show("ll")
        self.assertIn('BACK: you answered this as Q9: "b: blue"', out)
        self.assertNotIn("FOLLOW-UP", out)


class WhatCounts(LabelBase):
    def test_the_desk_and_typed_lists_count(self):
        for view in ("cards", "ll", "lc", "lr"):
            with self.subTest(view=view):
                self.write(self.call())
                self.show(view)
                self.assertEqual(self.count(), 1)

    def test_lanes_pipes_polls_and_json_do_not_count(self):
        self.write(self.call())
        lane = {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"}
        for view in ("ll", "lc", "lr"):
            self.run_ok([FLEET, "decisions", view], env=lane)
            self.run_ok([FLEET, "decisions", view], env={"FLEET_NAME": "", "FLEET_ROLE": ""})
            self.run_ok([FLEET, "decisions", view, "--json"], env=DESK)
            self.show(view, FLEET_NOT_SHOWN="1")
        self.run_ok([FLEET, "decisions", "queue"], env=DESK)
        self.assertEqual(self.count(), 0)

    def test_twenty_desk_redraws_over_ten_hours_are_one_showing(self):
        self.write(self.call())
        for _ in range(20):
            self.show("cards")
            self.age_showings(0.5)
        self.assertEqual(self.count(), 1)
        self.run_ok([FLEET, "decisions", "queue", "input", "--", "hello"], env=DESK)
        self.show("cards")
        self.assertEqual(self.count(), 2)

    def test_showing_a_call_leaves_the_store_alone(self):
        self.write(self.call())
        before = self.store.read_bytes()
        for view in ("cards", "ll", "lc", "lr"):
            self.show(view)
        self.assertEqual(self.store.read_bytes(), before)


class OldAlias(LabelBase):
    def test_an_alias_without_a_row_of_its_own_breaks_no_view(self):
        self.write(self.answered(aliases=["Q627"]), self.call(followUpTo="Q627"))
        for view in ("cards", "ll", "lc", "lr"):
            with self.subTest(view=view):
                self.assertIn("FOLLOW-UP", self.show(view))


class FollowUpReference(LabelBase):
    def ask(self, *args):
        return self.run_fleet("decisions", "ask", "Which handle?", "--options", "brass,steel", *args)

    def run_fleet(self, *args):
        return subprocess.run([FLEET, *args], capture_output=True, text=True, env=scrubbed_env(dict(self.env, FLEET_NAME="lane-a")))

    def test_a_reference_must_name_an_answered_call(self):
        self.write(self.answered(), self.call())
        for ref, why in (("Q99", "no call Q99"), ("Q10", "not answered"), ("nine", "ID of one answered call")):
            got = self.ask("--follow-up-to", ref)
            self.assertNotEqual(got.returncode, 0, got.stdout)
            self.assertIn(why, got.stdout + got.stderr)
        self.assertEqual(len(self.store.read_text().splitlines()), 2)

    def test_a_row_that_names_no_answered_call_draws_no_follow_up(self):
        self.write(self.call("Q8", question="Open?"), self.call(followUpTo="Q99"),
                   self.call("Q11", question="Which bell?", followUpTo="Q8"))
        for view in ("cards", "ll", "lc", "lr"):
            self.assertNotIn("FOLLOW-UP", self.show(view))

    def test_the_id_a_row_brings_does_not_skip_the_check(self):
        self.write(self.answered())
        code = ("import sys; sys.path.insert(0, %r); import fleet_mesh as m\n"
                "try: m.append_decision({'id': 'Q50', 'from': 'x', 'question': 'q', 'followUpTo': 'Q99'})\n"
                "except m.Refused as e: print(e)" % os.path.join(ROOT, "lib"))
        self.assertIn("no call Q99", self.run_ok([sys.executable, "-c", code]).stdout)

    def test_a_broken_record_never_stops_a_new_call(self):
        self.write(self.answered())
        self.shown.write_text("{garbage")
        self.assertEqual(self.ask().returncode, 0)
        self.shown.unlink()
        self.shown.with_suffix(".json.lock").unlink(missing_ok=True)
        self.shown.with_suffix(".json.lock").mkdir()
        got = self.run_fleet("decisions", "ask", "Which hinge?", "--options", "x,y")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        self.assertEqual(len(self.store.read_text().splitlines()), 3)

    def test_a_good_reference_is_stored_and_drawn(self):
        self.write(self.answered(), self.call())
        got = self.ask("--follow-up-to", "9")
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        row = json.loads(self.store.read_text().splitlines()[-1])
        self.assertEqual(row["followUpTo"], "Q9")
        self.assertRegex(self.show("lc"), r"(?m)^\s*%s\s+FOLLOW-UP Q9\s" % row["id"])

    def test_the_askers_words_set_no_label(self):
        self.write(self.call(question="BACK, you answered this: SEEN BEFORE?", callLabel={"label": "BACK"}))
        self.assertRegex(self.show("lr"), r"(?m)^Q10\s+NEW\s")


if __name__ == "__main__":
    unittest.main()
