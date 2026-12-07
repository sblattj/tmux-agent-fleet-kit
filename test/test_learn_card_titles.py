#!/usr/bin/env python3
"""test_learn_card_titles.py: a decisions-log card's prompt names what was decided (issue #253).

Before the fix the prompt came from question_title(), which kept only the first sentence ending in "?": a desk
question that opens with its subject and then asks a generic "Accept, edit, drop or split?" became just that
generic line, and a question with no short "?" sentence got no title at all. decision_title() reads the whole
desk item, and `fleet learn curate <lid> --title` retitles a row by hand, kept through a rebuild.
Every test runs in its own mktemp -d FLEET_STATE. Made-up text only (the repo is public).
Run: python3 -m unittest test/test_learn_card_titles.py -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEARN = os.path.join(ROOT, "bin", "fleet-learn")
sys.path.insert(0, LIB)

import fleet_learn as fl  # noqa: E402

GENERIC = ("Widget export capability EX-02, header row. Accept, edit, drop or split? The rule: the export keeps "
           "its header row on every sheet, even an empty one, and the importer reads it back unchanged before it "
           "maps any column, so a round trip never shifts the data by one row.\n\nChecks: one empty sheet, one full.")
NO_Q = ("Cache warmup for the report service: (a, rec) warm the top 50 report keys at deploy; (b) warm nothing and "
        "let the first reader pay; (c) warm every key the last day touched, which is slow on a cold box.")
INLINE = ("Stop the two stale widget workers 101 and 102, never the live 103? (a, rec) stop both; (b) stop only 101; "
          "(c) leave them")
CALLS = [
    {"id": "Q1", "question": GENERIC, "asker": "widget-lane",
     "options": [{"letter": "a", "text": "Accept as written", "rec": True}, {"letter": "b", "text": "Edit"}]},
    {"id": "Q2", "question": NO_Q, "asker": "cache-lane",
     "options": [{"letter": "a", "text": "warm the top 50 keys", "rec": True}, {"letter": "b", "text": "warm none"}]},
    {"id": "Q3", "question": INLINE, "asker": "worker-lane"},
    {"id": "Q4", "question": "Widget export header row: keep it on empty sheets?", "asker": "widget-lane",
     "options": [{"letter": "a", "text": "keep it everywhere"}, {"letter": "b", "text": "drop it on empty sheets"}]},
]
LOG = [
    {"id": "Q1", "asker": "widget-lane", "verbatim": "a: Accept as written, header row stays on every sheet"},
    {"id": "Q2", "asker": "cache-lane", "verbatim": "warm the top 50 report keys at deploy, nothing more"},
    {"id": "Q3", "asker": "worker-lane", "verbatim": "3a but be careful with the live one"},
    {"id": "Q4", "asker": "widget-lane", "verbatim": "a falling back on the old header when a sheet is empty"},
]


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learntitles-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed"}, f)
        for name, rows in (("decisions.jsonl", CALLS), ("decisions-log.jsonl", LOG)):
            with open(os.path.join(self.state, name), "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in rows)
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-03T09:00:00Z"

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *args):
        p = subprocess.run([FLEARN] + list(args), capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def row(self, did):
        return [r for r in fl.items() if (r.get("source") or {}).get("ref") == did][0]

    def recall_prompt(self, lid):
        return [c for c in fl._cards() if c["lid"] == lid and c["format"] == "recall"][0]["prompt"]


class TestDecisionTitles(Tmp):
    def test_a_generic_question_keeps_its_subject(self):
        fl.sync()
        fl.curate(self.row("Q1")["lid"], teach="decide")  # a bare "accept as written" is history otherwise (#396)
        fl.make_cards()
        r = self.row("Q1")
        # main: "Accept, edit, drop or split?" alone, which says nothing about what was accepted
        self.assertIn("EX-02, header row", r["title"])
        self.assertIn("accept, edit, drop or split?", r["title"].lower())
        self.assertIn("EX-02, header row", self.recall_prompt(r["lid"]))

    def test_a_question_with_no_short_question_sentence_still_gets_a_title(self):
        fl.sync()
        r = self.row("Q2")
        # main: "" (no "?" sentence), so the card fell back to a generic template
        self.assertTrue(r["title"])
        self.assertIn("Cache warmup for the report service", r["title"])
        self.assertNotIn("(a, rec)", r["title"])

    def test_titles_stay_inside_the_limit_and_never_name_the_lane(self):
        long_q = "Widget " + "very " * 80 + "long subject. Ship it?"
        t = fl.decision_title(long_q, lane="widget-lane")
        self.assertLessEqual(len(t), fl.TITLE_MAX)
        self.assertTrue(t.endswith("ship it?"))
        self.assertEqual(fl.decision_title("widget-lane: ship it?", lane="widget-lane"), "")
        self.assertEqual(fl.decision_title(""), "")


class TestPickedOption(Tmp):
    def recall_answer(self, did):
        lid = self.row(did)["lid"]
        return [c for c in fl._cards() if c["lid"] == lid and c["format"] == "recall"][0]["answer"]

    def test_a_letter_pick_shows_its_option_on_the_answer_side_only(self):
        fl.sync()
        fl.make_cards()
        r = self.row("Q3")
        self.assertEqual(r["quote"], "3a but be careful with the live one")  # the quote, and so the lid, unchanged
        self.assertEqual(self.recall_answer("Q3"), "3a but be careful with the live one  [picked a: stop both]")
        self.assertNotIn("stop both", r["title"])  # the prompt never gives the answer away
        self.assertIn("101 and 102", r["title"])

    def test_prose_and_answers_that_carry_their_text_get_no_pick(self):
        fl.sync()
        fl.make_cards()
        self.assertEqual(self.recall_answer("Q4"), "a falling back on the old header when a sheet is empty")
        self.assertEqual(fl.picked_option("Q1", "a: Accept as written, header row stays", [None]), "")
        self.assertEqual(fl.picked_option("Q3", "9a", [None]), "")  # another call's number is not this call's pick

    def test_inline_options(self):
        self.assertEqual(fl.inline_options(INLINE), [{"letter": "a", "text": "stop both"},
                                                     {"letter": "b", "text": "stop only 101"},
                                                     {"letter": "c", "text": "leave them"}])


class TestCurateTitle(Tmp):
    def test_a_title_edit_survives_a_rebuild(self):
        fl.sync()
        lid = self.row("Q1")["lid"]
        fl.curate(lid, teach="decide")
        fl.make_cards()
        self.cli("curate", lid, "--title", "Widget export EX-02: keep the header row on an empty sheet?")
        self.assertEqual(fl.item(lid)["title"], "Widget export EX-02: keep the header row on an empty sheet?")
        self.assertEqual(self.recall_prompt(lid), "Widget export EX-02: keep the header row on an empty sheet?")
        quote = fl.item(lid)["quote"]
        fl.rebuild(source_events={"events": []})
        r = self.row("Q1")
        self.assertEqual(r["lid"], lid)  # the quote did not change, so neither did the lid
        self.assertEqual(r["quote"], quote)
        self.assertEqual(r["title"], "Widget export EX-02: keep the header row on an empty sheet?")
        self.assertEqual(self.recall_prompt(lid), "Widget export EX-02: keep the header row on an empty sheet?")
        fl.rebuild(source_events={"events": []})
        self.assertEqual(self.row("Q1")["title"], "Widget export EX-02: keep the header row on an empty sheet?")

    def test_an_empty_title_is_refused(self):
        fl.sync()
        lid = self.row("Q1")["lid"]
        p = subprocess.run([FLEARN, "curate", lid, "--title", "   "], capture_output=True, text=True,
                           env=dict(os.environ), timeout=60)
        self.assertNotEqual(p.returncode, 0)


if __name__ == "__main__":
    unittest.main()
