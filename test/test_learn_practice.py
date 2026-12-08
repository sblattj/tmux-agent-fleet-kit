"""Practice acceptance through fleet learn, with fresh processes and a temporary ledger."""

import datetime
import json
import os
import random
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor


FLEET = Path(__file__).resolve().parents[1] / "bin" / "fleet"
LIB = FLEET.parent.parent / "lib"
START = datetime.datetime(2026, 1, 1, 12, tzinfo=datetime.timezone.utc)
MIDNIGHT = -12 * 3600


class PracticeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.env = dict(os.environ, FLEET_STATE=str(root / "state"), TZ="UTC",
                        FLEET_CONFIG_DIR=str(root / "config"), XDG_CONFIG_HOME=str(root / "xdg"))
        self.env.pop("FLEET_ROLE", None)
        self.state = root / "state" / "learn"
        self.state.mkdir(parents=True)
        self.config = {"cardLevel": "detail", "cardFormats": ["recall"], "scheduler": "fixed"}
        (self.state / "learn.json").write_text(json.dumps(self.config))

    def run_cli(self, *argv, day=0, seconds=0, role=None):
        now = START + datetime.timedelta(days=day, seconds=seconds)
        env = dict(self.env, FLEET_LEARN_NOW=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if role:
            env["FLEET_ROLE"] = role
        return subprocess.run([str(FLEET), "learn", *argv], env=env, capture_output=True, text=True, timeout=15)

    def run_ok(self, *argv, **kwargs):
        result = self.run_cli(*argv, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def practice(self, *argv, **kwargs):
        return json.loads(self.run_ok("practice", *argv, **kwargs))

    def add(self, label, topic, *, quote=None, **kwargs):
        return self.run_ok("add", "--kind", "decision", "--origin", "outside", "--source", "manual:" + label,
                           "--topic", topic, "--title", "Why use " + label + "?",
                           "--quote", quote or "Use %s for the sample batch." % label, "--teach", **kwargs)

    def next(self, **kwargs):
        return self.practice("next", **kwargs)

    def act(self, card, action, *argv, **kwargs):
        return self.practice("act", card["token"], action, *argv, **kwargs)

    def library(self, script, *args, day=0):
        now = START + datetime.timedelta(days=day)
        env = dict(self.env, PYTHONPATH=str(LIB), FLEET_LEARN_NOW=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        result = subprocess.run([sys.executable, "-c", script, *args], env=env, capture_output=True, text=True,
                                timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def configure(self, *, level="detail", formats=("recall",)):
        self.config = {"cardFormats": list(formats), "scheduler": "fixed"}
        if level is not None:
            self.config["cardLevel"] = level
        (self.state / "learn.json").write_text(json.dumps(self.config))

    def offers(self, day=0):
        return json.loads(self.library("""
import json
import fleet_learn as learn
import fleet_learn_practice as practice
print(json.dumps([o.view for o in practice._offers(learn._now(), practice._events()[0])]))
""", day=day))

    def test_first_quiz_waits_one_day_then_miss_returns_lesson(self):
        self.add("blue trays", "packing")
        first = self.next()
        self.assertEqual(first["kind"], "lesson")
        self.assertEqual(first, self.next(seconds=1))
        self.assertFalse((self.state / "practice.jsonl").exists())
        self.act(first, "seen")
        self.assertIsNone(self.next(day=1, seconds=MIDNIGHT - 1))
        quiz = self.next(day=1)
        self.assertEqual(quiz["kind"], "quiz")
        self.assertEqual(quiz["cid"], first["cid"])
        self.assertNotIn("answer", quiz)
        self.assertNotIn("lesson", quiz)
        failed = self.act(quiz, "answer", "--answer", "green trays", "--grade", "fail", day=1)
        self.assertEqual(failed["review"]["grade"], "fail")
        self.assertIsNone(self.next(day=2, seconds=MIDNIGHT - 1))
        correction = self.next(day=2)
        self.assertEqual((correction["kind"], correction["reason"]), ("lesson", "miss"))
        self.act(correction, "seen", day=2)
        self.assertEqual(self.next(day=3)["kind"], "quiz")

    def test_correct_answer_has_two_spaced_lesson_returns_then_completes(self):
        self.add("paper trays", "packing")
        days = (0, 8, 39)
        for day in days:
            with self.subTest(day=day):
                lesson = self.next(day=day)
                self.assertEqual(lesson["kind"], "lesson")
                self.act(lesson, "seen", day=day)
                quiz = self.next(day=day + 1)
                passed = self.act(quiz, "answer", "--answer", "paper trays", "--grade", "pass", day=day + 1)
                self.assertEqual(passed["review"]["grade"], "pass")
                boundary = {0: 8, 8: 39, 39: 100}[day]
                self.assertIsNone(self.next(day=boundary, seconds=-1))
        history = self.practice("history")["practice"]
        self.assertEqual([r["passes"] for r in history if r["action"] == "answer"], [1, 2, 3])
        self.assertEqual(history[-1]["reason"], "complete")

    def test_alternative_formats_share_one_lesson_and_bad_lesson_keeps_its_quiz(self):
        self.config["cardFormats"].append("source")
        (self.state / "learn.json").write_text(json.dumps(self.config))
        self.add("lined trays", "packing")
        initial = self.next()
        self.act(initial, "seen")
        self.assertIsNone(self.next())
        quiz = self.next(day=1)
        self.act(quiz, "answer", "--answer", "lined trays", "--grade", "pass", day=1)
        self.assertIsNone(self.next(day=1))
        repeat = self.next(day=8)
        self.assertEqual((repeat["kind"], repeat["reason"]), ("lesson", "repeat"))
        event = self.act(repeat, "bad", day=8)
        self.assertTrue(event["lessonRetired"])
        retry = self.next(day=9)
        self.assertEqual((retry["kind"], retry["cid"]), ("quiz", quiz["cid"]))
        self.act(retry, "answer", "--answer", "unlined trays", "--grade", "fail", day=9)
        self.assertEqual(self.next(day=10)["kind"], "quiz")
        event = self.act(self.next(day=10), "bad", day=10)
        self.assertEqual((event["nextKind"], event["due"]), ("quiz", "2026-01-11T12:00:00Z"))
        alternate = self.next(day=10)
        self.assertIsNotNone(alternate)
        self.assertEqual((alternate["kind"], alternate["format"]), ("quiz", "source"))
        self.assertNotEqual(alternate["cid"], retry["cid"])
        self.run_ok("rebuild", day=11)
        self.assertEqual(self.next(day=100)["cid"], alternate["cid"])
        self.act(self.next(day=100), "bad", day=100)
        self.assertIsNone(self.next(day=101))

    def test_format_added_after_quiz_retirement_is_still_available(self):
        self.add("linen trays", "packing")
        self.act(self.next(), "seen")
        old_quiz = self.next(day=1)
        self.act(old_quiz, "bad", day=1)
        self.assertIsNone(self.next(day=2))
        self.configure(formats=("recall", "source"))
        self.library("import fleet_learn as learn; learn.make_cards()", day=2)
        alternate = self.next(day=2)
        self.assertEqual((alternate["kind"], alternate["format"]), ("quiz", "source"))
        self.assertNotEqual(alternate["cid"], old_quiz["cid"])

    def test_skip_quiz_defers_and_bad_retires_across_restart_and_rebuild(self):
        self.add("red trays", "packing")
        first = self.next()
        self.act(first, "seen")
        quiz = self.next(day=1)
        skipped = self.act(quiz, "skip", day=1)
        self.assertEqual(skipped["nextKind"], "quiz")
        self.assertIsNone(self.next(day=2, seconds=MIDNIGHT - 1))
        later = self.next(day=2)
        self.assertEqual(later["cid"], quiz["cid"])
        self.assertNotEqual(later["token"], quiz["token"])
        refused = self.run_cli("practice", "act", quiz["token"], "bad", day=2)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("was handled already", refused.stderr)
        self.act(later, "bad", day=2)
        self.run_ok("rebuild", day=3)
        self.assertIsNone(self.next(day=80))
        events = self.practice("history")["practice"]
        self.assertEqual([r["action"] for r in events], ["seen", "skip", "bad"])
        self.assertEqual(events[-1]["cid"], later["cid"])

    def test_bad_alone_leaves_similar_cards_and_explicit_reduction_persists(self):
        for label, topic in (("paper", "packing"), ("wooden", "PACKING"), ("steel", "Packing"), ("tubs", "storage")):
            self.add(label, topic)
        first = self.next()
        self.act(first, "bad")
        other = self.next()
        self.assertNotEqual(other["cid"], first["cid"])
        self.assertEqual(other["topic"].lower(), "packing")
        self.act(other, "bad-similar")
        unrelated = self.next()
        self.assertEqual(unrelated["topic"], "storage")
        self.act(unrelated, "bad")
        self.assertIsNone(self.next(day=7, seconds=-1))
        self.assertEqual(self.next(day=7)["topic"].lower(), "packing")
        self.add("lids", "storage", day=7)
        self.assertEqual(self.next(day=7)["topic"], "storage")

    def test_legacy_seen_and_grades_are_available_without_changing_legacy_due(self):
        self.add("glass trays", "packing")
        cid = self.next()["cid"]
        self.run_ok("seen", "--lid", "L1")
        self.assertEqual(self.next(day=1)["kind"], "quiz")
        self.run_ok("review", cid, "--grade", "pass", day=1)
        legacy_due = json.loads(self.run_ok("due", "--json", day=2))
        self.assertEqual([r["cid"] for r in legacy_due], [cid])
        self.assertIsNone(self.next(day=8, seconds=-1))
        repeat = self.next(day=8)
        self.assertEqual((repeat["kind"], repeat["reason"]), ("lesson", "repeat"))
        self.act(repeat, "skip", day=8)
        self.assertIsNone(self.next(day=9, seconds=MIDNIGHT - 1))
        log = self.practice("history")
        self.assertEqual([r["cid"] for r in log["reviews"]], [cid])
        self.assertEqual([r["lid"] for r in log["seen"]], ["L1"])
        self.assertEqual([r["action"] for r in log["practice"]], ["skip"])
        self.assertEqual(json.loads(self.run_ok("due", "--json", day=9)), legacy_due)

    def test_curated_quiz_grades_answer_without_exposing_expected_text(self):
        self.config["cardFormats"].append("short")
        (self.state / "learn.json").write_text(json.dumps(self.config))
        self.add("the dispatch check", "packing", quote="Use crimped trays for the sample batch.")
        self.run_ok("curate", "L1", "--answer", "crimped trays")
        self.act(self.next(), "seen")
        quiz = self.next(day=1)
        self.assertEqual(quiz["format"], "short")
        self.assertNotIn("expected", quiz)
        self.assertNotIn("crimped trays", json.dumps(quiz))
        self.assertNotIn("Use crimped trays for the sample batch.", json.dumps(quiz))
        refused = self.run_cli("practice", "act", quiz["token"], "answer", day=1)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("--answer", refused.stderr)
        self.assertEqual(self.next(day=1), quiz)
        self.assertEqual([r["action"] for r in self.practice("history")["practice"]], ["seen"])
        event = self.act(quiz, "answer", "--answer", "crimped trays", day=1)
        self.assertEqual((event["review"]["grade"], event["review"]["gradedBy"]), ("pass", "keywords"))
        self.assertEqual(event["expected"], "crimped trays")

    def test_default_outcome_waits_for_new_cited_material_to_be_seen(self):
        del self.config["cardLevel"]
        (self.state / "learn.json").write_text(json.dumps(self.config))
        source = "goal:widget-dry-run.goal.json:done"
        first_facts = "Stored the dispatch counter in a blue ledger."
        new_facts = "Completed the safety report with a zinc manifest."
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--source", source + "[0]", "--quote", first_facts,
                    "--teach")
        initial = self.next()
        self.assertEqual(initial["kind"], "lesson")
        self.act(initial, "seen")
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--source", source + "[1]", "--quote", new_facts,
                    "--teach", day=1, seconds=-3600)
        updated = next(o for o in self.offers(day=1) if o["lid"] == "L2")
        self.assertEqual((updated["cid"], updated["kind"]), (initial["cid"], "lesson"))
        self.assertIn(new_facts, json.dumps(updated["lesson"]))
        self.act(updated, "seen", day=1)
        self.assertFalse(any(o["lid"] == "L2" for o in self.offers(day=1)))
        quiz = next(o for o in self.offers(day=2) if o["lid"] == "L2")
        self.assertEqual((quiz["kind"], quiz["format"]), ("quiz", "outcome"))
        for secret in (first_facts, new_facts, "blue ledger", "zinc manifest"):
            self.assertNotIn(secret, json.dumps(quiz))
        self.act(quiz, "answer", "--answer", new_facts, "--rating", "good", day=2)

    def test_later_legacy_exposure_waits_for_its_next_local_day(self):
        self.configure(level=None)
        source = "goal:dispatch-counter.goal.json:done"
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--source", source + "[0]",
                    "--quote", "Stored the spare counter.", "--teach")
        self.act(self.next(), "seen")
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--source", source + "[1]",
                    "--quote", "Stored the revised counter.", "--teach", day=1, seconds=-3600)
        self.run_ok("seen", "--lid", "L2", day=1, seconds=-3600)
        self.assertFalse(any(o["lid"] == "L2" for o in self.offers(day=1)))
        updated = next(o for o in self.offers(day=2) if o["lid"] == "L2")
        self.assertEqual((updated["kind"], updated["due"]), ("quiz", "2026-01-03T00:00:00Z"))

    def test_new_outcome_material_reopens_retired_lesson(self):
        self.configure(level=None)
        source = "goal:dispatch-counter.goal.json:done"
        old = "Stored the spare counter."
        new = "Checked the revised manifest."
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--source", source + "[0]",
                    "--quote", old, "--teach")
        self.act(self.next(), "bad")
        self.assertIsNone(self.next(day=1))
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--source", source + "[1]",
                    "--quote", new, "--teach", day=1)
        lesson = self.next(day=1)
        self.assertIsNotNone(lesson)
        self.assertEqual(lesson["kind"], "lesson")
        self.assertIn(new, json.dumps(lesson))
        self.assertNotIn(old, json.dumps(lesson))
        self.act(lesson, "seen", day=1)
        self.assertIsNone(self.next(day=2, seconds=MIDNIGHT - 1))
        self.assertEqual(self.next(day=2)["kind"], "quiz")

    def test_join_preserves_retirement_repeat_and_unrelated_material(self):
        for joined in (False, True):
            for case in ("quiz bad", "quiz passed", "other lesson bad"):
                with self.subTest(joined=joined, case=case):
                    with tempfile.TemporaryDirectory() as root:
                        old_env, old_state = self.env, self.state
                        self.env = dict(self.env, FLEET_STATE=root)
                        self.state = Path(root) / "learn"
                        self.state.mkdir()
                        try:
                            self.check_join(joined, case)
                        finally:
                            self.env, self.state = old_env, old_state

    def check_join(self, joined, case):
        self.configure(level=None)
        first, second = "Packed bronze bearings in the sample bin.", "Sealed cobalt jars for the sample batch."
        self.library("""
import sys
import fleet_learn as learn
for number, quote in zip((7, 8), sys.argv[1:]):
    learn.add_item("closed", "outside", quote,
                   {"type": "watch", "ref": "fixture-%s" % number, "itemRef": "example/widget#%s" % number},
                   topic="packing", teach="yes")
learn.make_cards()
""", first, second)
        initial = self.offers()
        seven = next(offer for offer in initial if first in json.dumps(offer))
        eight = next(offer for offer in initial if second in json.dumps(offer))
        if case == "other lesson bad":
            self.act(seven, "bad")
            eight = next(offer for offer in self.offers() if second in json.dumps(offer))
        self.act(eight, "seen")
        quiz = next(offer for offer in self.offers(day=1) if offer["cid"] == eight["cid"])
        if case == "quiz bad":
            self.act(quiz, "bad", day=1)
        else:
            self.act(quiz, "answer", "--answer", second, "--rating", "good", day=1)
        quote = "Folded example/widget#8 into example/widget#7." if joined else "Shipped a separate carton."
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--source", "manual:join-fixture",
                    "--quote", quote, "--teach", day=2)
        if joined:
            cards = [json.loads(line) for line in (self.state / "cards.jsonl").read_text().splitlines()]
            live = [c for c in cards if c["format"] == "outcome" and not c.get("retired")]
            self.assertEqual(len(live), 1)
            self.assertIn("item:example/widget#7", live[0]["keys"])
            self.assertIn("item:example/widget#8", live[0]["keys"])
        early = self.offers(day=2)
        self.assertTrue(all(o["kind"] == "lesson" for o in early), early)
        self.assertNotIn(second, json.dumps(early))
        late = self.offers(day=8)
        repeats = [o for o in late if o["reason"] == "repeat"]
        if case == "quiz bad":
            self.assertEqual(repeats, [])
            self.assertNotIn(second, json.dumps(late))
            self.assertIn(first, json.dumps(late))
            while offer := self.next(day=8):
                self.act(offer, "seen", day=8)
            while remaining := self.next(day=9):
                event = self.act(remaining, "answer", "--answer", "sample", "--rating", "good", day=9)
                self.assertNotIn(second.rstrip("."), event["expected"])
        else:
            self.assertEqual(len(repeats), 1, late)
            repeat = repeats[0]
            self.assertEqual((repeat["kind"], repeat["due"]), ("lesson", "2026-01-09T12:00:00Z"))
            self.assertIn(second, json.dumps(repeat))
            if case == "other lesson bad" and joined:
                self.assertNotIn(first, json.dumps(repeat))
            self.act(repeat, "seen", day=8)
            retry = next(o for o in self.offers(day=9) if o["cid"] == repeat["cid"])
            event = self.act(retry, "answer", "--answer", second, "--rating", "good", day=9)
            self.assertIn(second.rstrip("."), event["expected"])
            self.assertEqual(event["passes"], 2)

    def test_picked_option_is_shown_before_recall_and_outcome_quizzes(self):
        for level in ("detail", None):
            with self.subTest(level=level):
                self.setUp()
                self.configure(level=level)
                (Path(self.env["FLEET_STATE"]) / "decisions.jsonl").write_text(json.dumps({
                    "id": "Q357", "question": "What should the crew do?", "options": [
                        {"letter": "a", "text": "scrap both machines"}
                    ]
                }) + "\n")
                self.library("""
import fleet_learn as learn
learn.add_item("decision", "fleet", "357a but check the spare belts first",
               {"type": "decisions-log", "ref": "Q357", "asker": "machine-audit"}, teach="yes")
learn.make_cards()
""")
                if level is None:
                    self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                                "--source", "goal:machine-audit.goal.json:done[0]",
                                "--quote", "The crew tagged both machines for collection.")
                lessons = self.offers()
                self.assertIn("scrap both machines", json.dumps([o["lesson"] for o in lessons]))
                for lesson in lessons:
                    self.act(lesson, "seen")
                shown = self.practice("history")["practice"]
                self.assertTrue(any("L1" == r["lid"] or len(r.get("lessonKeys", [])) > 1 for r in shown))
                quiz = next(o for o in self.offers(day=1) if o["lid"] == "L1" or len(shown) == 1)
                self.assertEqual(quiz["format"], "recall" if level else "outcome")
                for secret in ("scrap both machines", "spare belts"):
                    self.assertNotIn(secret, json.dumps(quiz))
                answer = self.act(quiz, "answer", "--answer", "scrap both machines", "--rating", "good", day=1)
                self.assertIn("scrap both machines", answer["expected"])

    def test_legacy_grades_keep_their_schedule_when_material_needs_more_study(self):
        for fmt, passes in (("recall", 3), ("apply", 1)):
            with self.subTest(format=fmt, passes=passes):
                self.setUp()
                self.configure(formats=(fmt,))
                if fmt == "recall":
                    (Path(self.env["FLEET_STATE"]) / "decisions.jsonl").write_text(json.dumps({
                        "id": "Q357", "options": [{"letter": "a", "text": "replace brass mesh"}]
                    }) + "\n")
                    self.library("""
import fleet_learn as learn
learn.add_item("decision", "fleet", "357a after inventory",
               {"type": "decisions-log", "ref": "Q357"}, teach="yes")
learn.make_cards()
""")
                else:
                    self.run_ok("add", "--kind", "decision", "--origin", "outside", "--teach",
                                "--source", "manual:intake", "--quote", "We tested the shutters.",
                                "--why", "The incoming draft jammed the meter.")
                cid = self.next()["cid"]
                self.run_ok("seen", "--lid", "L1")
                for day in (1, 10, 45)[:passes]:
                    self.run_ok("review", cid, "--grade", "pass", day=day)
                if passes == 3:
                    self.assertIsNone(self.next(day=46))
                    self.assertIsNone(self.next(day=400))
                else:
                    self.assertIsNone(self.next(day=2))
                    lesson = self.next(day=8)
                    self.assertEqual((lesson["kind"], lesson["reason"]), ("lesson", "repeat"))
                    self.assertIn("incoming draft jammed", json.dumps(lesson))
                    self.assertEqual(self.act(lesson, "seen", day=8)["passes"], 1)
                    self.assertEqual(self.next(day=9)["kind"], "quiz")

    def test_legacy_seen_does_not_cover_picked_option_or_command_summary(self):
        self.configure(level=None)
        self.library("""
import fleet_learn as learn
r = learn.add_item("done", "fleet", "The manifest says the bearings were packed.",
                   {"type": "goal", "ref": "manifest-check.goal.json:done[0]"}, teach="yes")
g = learn.work_items([r])[0]
learn._append("outcomes.jsonl", {"key": g["key"], "members": learn.members_hash(g),
              "answer": "the bearings were packed", "cited": [learn.skey(r)]})
learn.make_cards()
""")
        self.run_ok("seen", "--lid", "L1")
        lesson = self.next(day=1)
        self.assertEqual(lesson["kind"], "lesson")
        self.assertEqual(lesson["lesson"]["study"][0]["text"], "the bearings were packed")
        self.act(lesson, "seen", day=1)
        quiz = self.next(day=2)
        self.assertEqual(quiz["kind"], "quiz")
        self.assertEqual(self.act(quiz, "answer", "--answer", "packed", "--rating", "good", day=2)["expected"],
                         "the bearings were packed")

        self.setUp()
        self.library("""
import json
from pathlib import Path
import fleet_learn as learn
Path(learn.mesh.state_dir(), "decisions.jsonl").write_text(json.dumps({
    "id": "Q357", "options": [{"letter": "a", "text": "replace brass mesh"}]
}) + "\\n")
learn.add_item("decision", "fleet", "357a after inventory",
               {"type": "decisions-log", "ref": "Q357"}, teach="yes")
learn.make_cards()
""")
        self.run_ok("seen", "--lid", "L1")
        lesson = self.next(day=1)
        self.assertEqual(lesson["kind"], "lesson")
        self.assertIn("replace brass mesh", json.dumps(lesson))

    def test_local_day_turns_at_midnight_after_late_lesson_and_miss(self):
        self.env["TZ"] = "America/Los_Angeles"
        self.add("tin trays", "packing")
        self.act(self.next(), "seen", seconds=19 * 3600)
        self.assertIsNone(self.next(seconds=20 * 3600 - 1))
        self.assertEqual(self.next(seconds=20 * 3600)["kind"], "quiz")
        quiz = self.next(day=1, seconds=19 * 3600)
        self.act(quiz, "answer", "--answer", "wood", "--grade", "fail", day=1, seconds=19 * 3600)
        self.assertIsNone(self.next(day=1, seconds=20 * 3600 - 1))
        self.assertEqual(self.next(day=1, seconds=20 * 3600)["reason"], "miss")

    def test_clock_skew_does_not_extend_skip_past_one_week_from_due(self):
        self.add("stacked trays", "packing")
        offer = self.next()
        record = self.act(offer, "skip", day=400)
        self.assertEqual(record["due"], "2027-02-06T00:00:00Z")
        self.assertIsNone(self.next(day=400))
        self.assertIsNone(self.next(day=1))
        self.assertEqual(self.next(day=7, seconds=MIDNIGHT)["cid"], offer["cid"])
        self.setUp()
        self.add("wooden trays", "packing")
        self.act(self.next(), "seen", day=400)
        self.act(self.next(day=401), "skip", day=401)
        self.assertEqual(self.next(day=7, seconds=MIDNIGHT)["kind"], "lesson")

    def test_skip_overdue_offer_moves_it_past_now(self):
        self.add("overdue trays", "packing")
        offer = self.next(day=60)
        record = self.act(offer, "skip", day=60)
        self.assertEqual(record["due"], "2026-03-03T00:00:00Z")
        self.assertIsNone(self.next(day=60))
        self.assertEqual(self.next(day=61)["cid"], offer["cid"])

    def test_future_dated_events_do_not_postpone_unrelated_work(self):
        for action in ("seen", "answer", "bad-similar"):
            with self.subTest(action=action):
                self.setUp()
                self.add("future trays", "packing")
                if action == "answer":
                    self.act(self.next(), "seen")
                args = ("--answer", "trays", "--rating", "good") if action == "answer" else ()
                original = self.next(day=1)
                self.act(original, action, *args, day=400)
                current = self.next(day=1)
                self.assertIsNotNone(current)
                self.assertEqual((current["lid"], current["kind"]), (original["lid"], original["kind"]))

    def test_short_prompt_fallback_has_context_without_revealing_answer(self):
        self.configure(formats=("short",))
        self.run_ok("add", "--kind", "decision", "--origin", "outside", "--teach",
                    "--source", "manual:trays", "--quote", "Copper trays", "--title", "Pick Copper trays?")
        self.run_ok("curate", "L1", "--answer", "Copper trays")
        self.act(self.next(), "seen")
        quiz = self.next(day=1)
        self.assertIn("decision", quiz["prompt"])
        self.assertNotIn("copper trays", quiz["prompt"].casefold())

    def test_each_outcome_quiz_expects_one_fact_with_its_own_prompt(self):
        self.configure(level=None)
        self.library("""
import fleet_learn as learn
for n in range(8):
    learn.add_item("done", "fleet", "The sample report records field %d." % n,
                   {"type": "goal", "ref": "packing.goal.json:done[%d]" % n},
                   title="Sample report", teach="yes")
learn.make_cards()
""")
        prompts = set()
        while lesson := self.next():
            prompts.update(fact.get("prompt") for fact in lesson["lesson"]["study"])
            self.act(lesson, "seen")
        offers = self.offers(day=1)
        self.assertEqual(len(offers), 8)
        self.assertEqual(len({o["prompt"] for o in offers}), 8)
        self.assertEqual({o["prompt"] for o in offers}, prompts)
        for offer in offers:
            event = self.act(offer, "answer", "--answer", "report", "--grade", "pass", day=1)
            self.assertEqual(len(event["lessonKeys"]), 1)
            self.assertEqual(event["expected"].rstrip("."), "The sample report records field %d" % (int(offer["lid"][1:]) - 1))

    def test_outcome_quiz_prompt_hides_answer_even_when_title_is_the_quote(self):
        self.configure(level=None)
        quote = "Packed bronze bearings in the sample bin"
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                    "--source", "goal:packing.goal.json:done[0]", "--quote", quote, "--title", quote)
        lesson = self.next()
        self.act(lesson, "seen")
        quiz = self.next(day=1)
        self.assertNotIn(quote, json.dumps(quiz))
        self.assertEqual(quiz["kind"], "quiz")
        self.assertIn(quote, self.act(quiz, "answer", "--answer", quote, "--rating", "good", day=1)["expected"])

    def test_split_preserves_scoped_retirement_and_repeat_with_shared_card_keys(self):
        for first in ("goal", "release"):
            for action in ("bad", "answer"):
                with self.subTest(first=first, action=action):
                    self.setUp()
                    self.configure(level=None)
                    records = [
                        ("goal:guard-work.goal.json:done[0]", "The guard shipped in v1.2.0 with the test build."),
                        ("release:example/widget@v1.2.0", "The sample release added copper hinges."),
                    ]
                    if first == "release":
                        records.reverse()
                    for source, quote in records:
                        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                                    "--source", source, "--quote", quote)
                    while shown := self.next():
                        self.act(shown, "seen")
                    args = ("--answer", "guard and hinges", "--rating", "good") if action == "answer" else ()
                    while quiz := self.next(day=1):
                        prior = self.act(quiz, action, *args, day=1)
                        self.assertEqual(len(prior["lessonKeys"]), 1)
                    self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                                "--source", "goal:vent-work.goal.json:done[0]", "--quote",
                                "The vent filter also shipped in v1.2.0 with the test build.", day=6)
                    early = self.offers(day=6)
                    self.assertEqual([o["lesson"]["lids"] for o in early if o["kind"] == "lesson"], [["L3"]])
                    self.assertTrue(all(o["kind"] == "lesson" for o in early))
                    self.act(early[0], "bad", day=6)
                    late = self.offers(day=8)
                    if action == "bad":
                        self.assertEqual(late, [])
                    else:
                        self.assertEqual({tuple(o["lesson"]["lids"]) for o in late}, {("L1",), ("L2",)})
                        self.assertTrue(all(o["reason"] == "repeat" for o in late))
                        self.assertEqual(len({o["cid"] for o in late}), 2)

    def seed_issue_outcomes(self):
        self.configure(level=None)
        self.library("""
import fleet_learn as learn
for number, quote in ((7, "Packed bronze bearings."), (8, "Sealed cobalt jars.")):
    learn.add_item("closed", "outside", quote,
                   {"type": "watch", "ref": "fixture-%s" % number, "itemRef": "example/widget#%s" % number},
                   teach="yes")
learn.make_cards()
""")

    def join_issue_outcomes(self, joined=True):
        quote = "Folded example/widget#8 into example/widget#7." if joined else "Packed a separate test carton."
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                    "--source", "manual:scope-join", "--quote", quote, day=2)

    def test_join_preserves_missed_fact_and_other_facts_keep_their_schedule(self):
        for joined in (False, True):
            for missed in ("L1", "L2"):
                with self.subTest(joined=joined, missed=missed):
                    self.setUp()
                    self.seed_issue_outcomes()
                    for lesson in self.offers():
                        self.act(lesson, "seen")
                    quizzes = {o["lid"]: o for o in self.offers(day=1)}
                    passed = "L1" if missed == "L2" else "L2"
                    self.act(quizzes[missed], "answer", "--answer", "wrong", "--rating", "again", day=1)
                    self.act(quizzes[passed], "answer", "--answer", "right", "--rating", "good", day=1, seconds=60)
                    self.join_issue_outcomes(joined)
                    corrections = [o for o in self.offers(day=2) if o["reason"] == "miss"]
                    self.assertEqual([o["lesson"]["lids"] for o in corrections], [[missed]])
                    self.act(corrections[0], "seen", day=2)
                    quiz = next(o for o in self.offers(day=3) if o["reason"] == "miss")
                    answer = self.act(quiz, "answer", "--answer", "right", "--rating", "good", day=3)
                    self.assertEqual(answer["passes"], 1)
                    repeats = [o for o in self.offers(day=9) if o["reason"] == "repeat"]
                    self.assertEqual([o["lesson"]["lids"] for o in repeats], [[passed]])

    def test_joined_legacy_pass_via_absorbed_key_credits_only_old_fact(self):
        self.seed_issue_outcomes()
        absorbed = next(o for o in self.offers() if o["lid"] == "L2")
        self.run_ok("seen", "--lid", "L2")
        self.run_ok("review", absorbed["cid"], "--grade", "pass", day=1)
        self.join_issue_outcomes()
        cards_file = self.state / "cards.jsonl"
        cards = [json.loads(line) for line in cards_file.read_text().splitlines()]
        self.assertTrue(any(c.get("retired") for c in cards if c["format"] == "outcome"))
        cards_file.write_text("".join(json.dumps(c) + "\n" for c in cards if not c.get("retired")))
        early = self.offers(day=2)
        self.assertTrue(any("L1" in o["lesson"]["lids"] for o in early if o["kind"] == "lesson"))
        self.assertFalse(any(o["lid"] == "L2" for o in early))
        self.assertFalse(any(o["reason"] == "repeat" for o in early))
        repeats = [o for o in self.offers(day=8) if o["reason"] == "repeat"]
        self.assertEqual([o["lesson"]["lids"] for o in repeats], [["L2"]])
        self.assertEqual(self.act(repeats[0], "seen", day=8)["passes"], 1)

    def test_ambiguous_joined_legacy_miss_includes_a_later_member(self):
        self.seed_issue_outcomes()
        self.join_issue_outcomes()
        self.library("""
import fleet_learn as learn
c = next(c for c in learn._cards() if c["format"] == "outcome" and not c.get("retired"))
learn._append("reviews.jsonl", {"cid": c["cid"], "lid": c["lid"], "ckey": learn.ckey(c),
              "skey": c["skey"], "at": learn._iso(learn._now()), "grade": "fail"})
""", day=2)
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                    "--source", "manual:later-packing", "--quote", "Audited example/widget#7 with new bins.", day=3)
        offers = self.offers(day=3)
        missed = set().union(*(set(o["lesson"]["lids"]) for o in offers if o["reason"] == "miss"))
        self.assertEqual(missed, {"L1", "L2", "L3", "L4"})

    def historical_reviews(self):
        path = self.state / "reviews.jsonl"
        reviews = [json.loads(line) for line in path.read_text().splitlines()]
        for row in reviews:
            row.pop("sourceKeys", None)
        path.write_text("".join(json.dumps(row) + "\n" for row in reviews))
        return path, path.read_bytes()

    def test_legacy_history_survives_curate_and_drop_readd(self):
        for level in (None, "detail"):
            for change in ("curate", "drop"):
                for grade in ("pass", "fail"):
                    with self.subTest(level=level, change=change, grade=grade):
                        self.setUp()
                        self.configure(level=level)
                        source = ("--source", "goal:dispatch.goal.json:done[0]", "--quote", "Shipped tin trays.")
                        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach", *source)
                        self.run_ok("seen", "--lid", "L1")
                        card = self.next(day=1)["cid"]
                        for day in (1, 10, 45):
                            self.run_ok("review", card, "--grade", "pass", day=day)
                        if grade == "fail":
                            self.run_ok("review", card, "--grade", "fail", day=46)
                        path, original = self.historical_reviews()
                        if change == "curate":
                            self.run_ok("curate", "L1", "--answer", "tin trays", day=50)
                        else:
                            self.run_ok("drop", "L1", "--reason", "redo sample ingest", day=50)
                            self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach", *source, day=51)
                        offer = self.next(day=52)
                        if grade == "pass":
                            self.assertIsNone(offer)
                        else:
                            self.assertEqual((offer["kind"], offer["reason"]), ("lesson", "miss"))
                        self.assertEqual(path.read_bytes(), original)

    def test_old_miss_follows_groups_including_members_that_join_later(self):
        self.seed_issue_outcomes()
        first, second = self.offers()
        self.run_ok("seen", "--lid", first["lid"])
        for day in (1, 10, 45):
            self.run_ok("review", first["cid"], "--grade", "pass", day=day)
        self.run_ok("review", second["cid"], "--grade", "fail", day=50)
        path, original = self.historical_reviews()
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                    "--source", "manual:late-join", "--quote",
                    "Folded example/widget#8 into example/widget#7.", day=51)
        misses = [o["lesson"]["lids"] for o in self.offers(day=52) if o["reason"] == "miss"]
        self.assertEqual({lid for group in misses for lid in group}, {"L1", "L2", "L3"})
        self.assertEqual(path.read_bytes(), original)

    def test_ambiguous_old_miss_uses_historical_anchor_group_when_key_is_gone(self):
        self.seed_issue_outcomes()
        self.join_issue_outcomes()
        self.library("""
import fleet_learn as learn
learn._append("reviews.jsonl", {"ckey": "outcome:lane:gone/outcome", "lid": "L1", "grade": "fail",
                              "at": learn._iso(learn._now())})
""", day=3)
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                    "--source", "manual:late-packing", "--quote", "Audited example/widget#7 with new bins.", day=4)
        missed = {lid for offer in self.offers(day=4) if offer["reason"] == "miss" for lid in offer["lesson"]["lids"]}
        self.assertEqual(missed, {"L1", "L2", "L3", "L4"})

    def test_old_pass_stays_with_the_fact_cited_before_a_newer_lane_row(self):
        self.configure(level=None)
        source = "goal:lane-report.goal.json:done"
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                    "--source", source + "[0]", "--quote", "Reported the copper shipment.")
        self.run_ok("add", "--kind", "decision", "--origin", "fleet", "--teach",
                    "--source", source + "[9]", "--quote", "Decided to keep the wooden crates.")
        card = self.next()["cid"]
        self.run_ok("seen", "--lid", "L1")
        self.run_ok("seen", "--lid", "L2")
        for day in (1, 10, 45):
            self.run_ok("review", card, "--grade", "pass", day=day)
        self.historical_reviews()
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                    "--source", source + "[1]", "--quote", "Reported the zinc shipment.", day=50)
        self.assertEqual(self.offered_lids(day=51), {"L2", "L3"})

    def write_watch_group(self, *, teach_in_source):
        watch = self.state.parent / "watch" / "events.jsonl"
        watch.parent.mkdir(exist_ok=True)
        quotes = ["Packed bronze bearings for the sample batch.", "Sorted cobalt jars for the test bench.",
                  "Labelled zinc lids for the trial shipment."]
        self.config["teach"] = {"subjects": ["example/widget"]}
        (self.state / "learn.json").write_text(json.dumps(self.config))
        watch.write_text("".join(json.dumps(dict(
            eid="fixture-%d" % i, type="issue-closed", kind="fyi", origin="outside", score=99,
            ref="example/widget#7", source="fixture", sourceKind="github",
            quote=quote + (" learn: teach" if teach_in_source else ""), title="Sample report", tags=[],
        )) + "\n" for i, quote in enumerate(quotes)))
        self.run_ok("sync")

    def offered_lids(self, day, reason=None):
        return {lid for offer in self.offers(day=day) if reason is None or offer["reason"] == reason
                for lid in offer.get("lesson", {}).get("lids", [offer["lid"]])}

    def missed_lids(self, day):
        return self.offered_lids(day, reason="miss")

    def test_review_after_rebuild_with_curated_rows(self):
        self.configure(level=None)
        self.write_watch_group(teach_in_source=False)
        for lid in ("L1", "L2", "L3"):
            self.run_ok("curate", lid, "--teach", "yes", day=1)
        self.run_ok("rebuild", day=9)
        card = self.next(day=10)
        self.run_ok("review", card["cid"], "--grade", "fail", day=14)
        self.historical_reviews()
        self.assertEqual(self.missed_lids(15), {"L1", "L2", "L3"})

    def test_exact_review_pass_names_cited_sources_and_leaves_other_members_new(self):
        self.configure(level=None)
        self.write_watch_group(teach_in_source=False)
        for lid in ("L1", "L2", "L3"):
            self.run_ok("curate", lid, "--teach", "yes", day=1)
        self.run_ok("add", "--kind", "decision", "--origin", "outside", "--source", "manual:packing-choice",
                    "--quote", "Keep the ash boxes for example/widget#7.", "--teach", day=2)
        self.run_ok("rebuild", day=9)
        cid = self.next(day=10)["cid"]
        cited = json.loads(self.library("""
import fleet_learn as fl, json, sys
print(json.dumps({lid: fl.skey(fl.item(lid)) for lid in fl.taught_by(fl.card(sys.argv[1]))}))
""", cid))
        self.assertGreater(len(cited), 1)
        for day in (12, 22, 62):
            self.run_ok("review", cid, "--grade", "pass", day=day)
        path = self.state / "reviews.jsonl"
        self.assertTrue(all(set(json.loads(line).get("sourceKeys") or ()) == set(cited.values())
                            for line in path.read_text().splitlines()))
        for lid in cited:
            self.run_ok("seen", "--lid", lid, day=11)
        remaining = {"L1", "L2", "L3", "L4"} - cited.keys()
        self.assertEqual(self.offered_lids(day=65), remaining)
        path, original = self.historical_reviews()
        anchor = json.loads(original.decode().splitlines()[0])["lid"]
        self.assertEqual(self.offered_lids(day=65), {"L1", "L2", "L3", "L4"} - {anchor})
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_miss_follows_item_through_both_stack_moves(self):
        self.configure(level=None)
        self.write_watch_group(teach_in_source=True)
        self.run_ok("stack", "L1", "--manual", day=1)
        manual = next(o["cid"] for o in self.offers(day=1) if o["lid"] == "L1")
        self.run_ok("seen", "--lid", "L1", day=1)
        for day in (2, 12, 45):
            self.run_ok("review", manual, "--grade", "pass", day=day)
        outcome = next(o["cid"] for o in self.offers(day=46) if o["lid"] != "L1")
        self.run_ok("review", outcome, "--grade", "fail", day=50)
        path, original = self.historical_reviews()
        self.assertEqual(self.missed_lids(51), {"L1", "L2", "L3"})
        self.run_ok("stack", "L1", "--auto", day=52)
        self.run_ok("stack", "L2", "--manual", day=53)
        self.assertEqual(self.missed_lids(54), {"L1", "L2", "L3"})
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_miss_includes_initially_manual_item_when_it_joins_auto(self):
        self.configure(level=None)
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                    "--source", "goal:packing.goal.json:done[0]", "--quote", "Filed the sample receipt.")
        self.run_ok("add", "--kind", "done", "--origin", "fleet", "--manual", "--teach",
                    "--source", "goal:packing.goal.json:done[1]", "--quote", "Filed the batch receipt.")
        cid = next(o["cid"] for o in self.offers() if o["lid"] == "L1")
        self.run_ok("review", cid, "--grade", "fail", day=1)
        self.historical_reviews()
        self.assertEqual(self.missed_lids(2), {"L1"})
        self.run_ok("stack", "L2", "--auto", day=3)
        self.assertEqual(self.missed_lids(4), {"L1", "L2"})

    def test_legacy_miss_coverage_survives_two_and_three_rebuilds(self):
        self.configure(level=None)
        self.write_watch_group(teach_in_source=True)
        self.run_ok("review", self.next()["cid"], "--grade", "fail", day=2)
        path, original = self.historical_reviews()
        for day in (10, 20, 30):
            self.run_ok("rebuild", day=day)
            self.assertEqual(self.missed_lids(day), {"L1", "L2", "L3"})
        self.assertEqual(path.read_bytes(), original)

    def test_legacy_miss_reads_saved_ledger_then_preserves_it_across_rebuilds(self):
        self.seed_issue_outcomes()
        self.run_ok("review", self.next()["cid"], "--grade", "fail", day=1)
        self.historical_reviews()
        self.library("""
import json
from pathlib import Path
import fleet_learn as fl
# Only this saved ledger retains the join. Current ledger, cards and kept inputs never recorded it.
ledger = Path(fl._p("ledger.jsonl"))
old = ledger.parent / "rebuild-prev"
old.mkdir()
bridge = dict(fl.item("L1"), lid="L91", quote="Folded example/widget#7 into example/widget#8.")
(old / "ledger.jsonl").write_text(ledger.read_text() + json.dumps(bridge) + chr(10))
# Make the separate source items survive the real rebuild.
for row in fl.items():
    fl._append("adds.jsonl", fl._add_record(row, row["at"]))
""")
        self.assertEqual(self.missed_lids(2), {"L1", "L2"})
        for day in (10, 20, 30):
            self.run_ok("rebuild", day=day)
            self.assertEqual(self.missed_lids(day), {"L1", "L2"})

    def test_legacy_miss_reads_all_saved_summaries_but_pass_does_not_guess(self):
        self.seed_issue_outcomes()
        self.run_ok("review", self.next()["cid"], "--grade", "fail", day=1)
        self.historical_reviews()
        self.library("""
import fleet_learn as fl
a, b = fl.items()
for cited in ([fl.skey(a), fl.skey(b)], [fl.skey(a)]):
    fl._append("outcomes.jsonl", dict(key=fl.item_key(a), members="old-summary", cited=cited))
""")
        self.assertEqual(self.missed_lids(2), {"L1", "L2"})
        summary = self.state / "outcomes.jsonl"
        summary.write_text("\n".join(reversed(summary.read_text().splitlines())) + "\n")
        self.assertEqual(self.missed_lids(2), {"L1", "L2"})
        reviews = self.state / "reviews.jsonl"
        reviews.write_text(reviews.read_text().replace('"fail"', '"pass"'))
        self.assertEqual([o["lid"] for o in self.offers(day=2)], ["L2"])

    def test_shuffling_historical_membership_evidence_keeps_coverage(self):
        self.seed_issue_outcomes()
        self.run_ok("review", self.next()["cid"], "--grade", "fail", day=3)
        self.historical_reviews()
        self.library("""
import json
from pathlib import Path
import fleet_learn as fl
old = Path(fl._p("rebuild-prev"))
old.mkdir()
bridge = dict(fl.item("L1"), lid="L91", quote="Folded example/widget#7 into example/widget#8.")
# Both versions kept the same at, as stack moves do.
(old / "ledger.jsonl").write_text(chr(10).join(map(json.dumps, (dict(bridge, stack="manual"), bridge))) + chr(10))
""")
        before = self.missed_lids(5)
        self.assertEqual(before, {"L1", "L2"})
        file = self.state / "rebuild-prev" / "ledger.jsonl"
        lines = file.read_text().splitlines()
        rng = random.Random(1)
        rng.shuffle(lines)
        file.write_text("\n".join(lines) + "\n")
        self.assertEqual(self.missed_lids(5), before)

    def test_legacy_miss_survives_a_second_lane_naming_the_release_version(self):
        self.configure(level=None)

        def add(source, quote, day=0):
            self.run_ok("add", "--kind", "done", "--origin", "fleet", "--teach",
                        "--source", source, "--quote", quote, day=day)

        def groups():
            return json.loads(self.library("""
import json
import fleet_learn as fl
print(json.dumps([[r["lid"] for r in g["rows"]] for g in fl.work_items(fl.items())]))
"""))

        add("release:example/crate@v1.0.1", "Zinc trays stack safely.")
        add("release:example/widget@v1.0.1", "Oak lids fit every crate.")
        self.run_ok("seen", "--lid", "L1", "--lid", "L2")
        for offer in self.offers(day=1):
            for day in (1, 11, 49):
                self.run_ok("review", offer["cid"], "--grade", "pass", day=day)
        add("goal:packing.goal.json:done[0]", "Shipped the tin tray kit in 1.0.1 today.", day=51)
        self.assertEqual(groups(), [["L1", "L2", "L3"]])
        self.run_ok("seen", "--lid", "L3", day=51)
        cid = self.next(day=54)["cid"]
        self.run_ok("review", cid, "--grade", "fail", day=54)
        self.historical_reviews()
        self.assertEqual(self.missed_lids(55), {"L1", "L2", "L3"})
        add("goal:labels.goal.json:done[0]", "Printed labels for the 1.0.1 crates.", day=55)
        self.assertEqual({tuple(g) for g in groups()}, {("L1",), ("L2",), ("L3",), ("L4",)})
        self.assertEqual(self.missed_lids(60), {"L1", "L2", "L3", "L4"})

    def test_generated_legacy_miss_coverage_only_grows_as_rows_arrive(self):
        self.library("""
import random
import fleet_learn as fl
import fleet_learn_practice as practice

rng = random.Random(812)
rows = []
for i, version in enumerate(("1.0.1", "1.1.1", "2.0.1", "2.1.1"), 1):
    for name in ("crate", "tray"):
        rows.append(({"type": "release", "ref": f"example/{name}@v{version}"}, f"Released {name} #{i}"))
    rows.append(({"type": "watch", "ref": f"issue-{i}", "itemRef": f"example/crate#{i}"}, f"Closed issue {i}"))
    for name in ("packing", "labels", "shipping"):
        rows.append(({"type": "goal", "ref": f"{name}-{i}.goal.json:done[0]"}, f"Shipped {version} today"))
rng.shuffle(rows)
reviews, previous = [], {}
for i, (source, quote) in enumerate(rows, 1):
    row = dict(lid=f"L{i}", status="confirmed", source=source, quote=quote)
    fl._append("ledger.jsonl", row)
    if source["type"] == "release":
        reviews.append(dict(lid=row["lid"], skey="outcome:" + fl.item_key(row), format="outcome", grade="fail"))
    snapshot = practice.LegacyReviews(reviews, [])
    for review in reviews:
        lid = review["lid"]
        covered = snapshot.keys_for(review)
        assert previous.get(lid, set()) <= covered, (i, lid, previous.get(lid, set()) - covered)
        previous[lid] = covered
assert sorted(map(len, previous.values())) == [6] * 8, previous
""")

    def test_legacy_miss_reads_saved_cards(self):
        self.seed_issue_outcomes()
        self.run_ok("review", self.next()["cid"], "--grade", "fail", day=1)
        self.historical_reviews()
        self.assertEqual(self.missed_lids(2), {"L1"})
        self.library("""
import json
from pathlib import Path
import fleet_learn as fl
old = Path(fl._p("rebuild-prev"))
old.mkdir()
card = next(c for c in fl._cards() if c["format"] == fl.OUTCOME and c["lid"] == "L1")
(old / "cards.jsonl").write_text(json.dumps(dict(card, lids=["L1", "L2"])) + chr(10))
""")
        self.assertEqual(self.missed_lids(2), {"L1", "L2"})

    def test_legacy_miss_reads_kept_input_rows(self):
        for name in ("manual.jsonl", "adds.jsonl"):
            with self.subTest(name=name):
                self.setUp()
                self.seed_issue_outcomes()
                self.run_ok("review", self.next()["cid"], "--grade", "fail", day=1)
                self.historical_reviews()
                self.assertEqual(self.missed_lids(2), {"L1"})
                self.library("""
import sys
import fleet_learn as fl
bridge = dict(fl.item("L1"), quote="Folded example/widget#7 into example/widget#8.")
record = fl._add_record(bridge, bridge["at"])
if sys.argv[1] == "manual.jsonl":
    record["stack"] = "auto"
fl._append(sys.argv[1], record)
""", name)
                self.assertEqual(self.missed_lids(2), {"L1", "L2"})

    def test_generic_row_quiz_uses_safe_topic_or_source_context(self):
        self.configure(level=None)
        for name, topic, answer in (("tray inventory", "warehouse packing", "Oak lids"),
                                    ("bin inventory", "Copper trays", "Copper trays")):
            self.run_ok("add", "--kind", "change", "--origin", "outside", "--manual",
                        "--source", "manual:" + name, "--topic", topic, "--quote", answer)
        while lesson := self.next():
            self.act(lesson, "seen")
        offers = {o["lid"]: o for o in self.offers(day=1)}
        self.assertIn("warehouse packing", offers["L1"]["prompt"])
        self.assertIn("bin inventory", offers["L2"]["prompt"])
        self.assertNotIn("copper trays", json.dumps(offers["L2"]).casefold())

    def test_quiz_is_omitted_when_no_real_question_hides_answer(self):
        self.configure(formats=("recall",))
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                    "--source", "manual:packing", "--quote", "here")
        self.act(self.next(), "seen")
        self.assertIsNone(self.next(day=1))

    def test_quiz_omits_topic_that_gives_away_most_of_the_answer(self):
        self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                    "--source", "manual:bin inventory", "--topic", "Copper trays",
                    "--quote", "Copper trays in bin 4.")
        self.act(self.next(), "seen")
        quiz = self.next(day=1)
        self.assertIn("bin inventory", quiz["prompt"])
        self.assertEqual(quiz["topic"], "")
        self.assertNotIn("copper trays", json.dumps(quiz).casefold())

    def test_generic_quiz_shortens_source_ref_and_drops_url_query(self):
        sources = (
            ("https://inventory.example.invalid/" + "/old-warehouse-records" * 6 + "/bin-list?hidden=quartz", "bin-list"),
            ("https://inventory.example.invalid/stock?hidden=quartz", "inventory.example.invalid/stock"),
            ("/archive/old-warehouse-records" * 6 + "/tray-index", "tray-index"),
        )
        for ref, label in sources:
            with self.subTest(ref=ref):
                self.setUp()
                self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                            "--source", "manual:" + ref, "--quote", "Oak lids fit the square crates.")
                self.act(self.next(), "seen")
                quiz = self.next(day=1)
                self.assertIn(label, quiz["prompt"])
                for field in ("prompt", "topic"):
                    self.assertNotIn("hidden=quartz", quiz[field])
                    self.assertNotIn("old-warehouse-records", quiz[field])

    def test_quiz_action_preserves_ledger_topic_in_history(self):
        cases = (
            ("https://inventory.example.invalid/bins?lookup=west#record", "", "https://inventory.example.invalid/bins"),
            ("bin inventory", "Copper trays", ""),
        )
        for source, topic, displayed in cases:
            with self.subTest(source=source):
                self.setUp()
                args = ("--topic", topic) if topic else ()
                self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                            "--source", "manual:" + source, "--quote", "Copper trays in bin 4.", *args)
                ledger_topic = self.library("""
import fleet_learn as fl
print(fl.topic_of(fl.item("L1")))
""").strip()
                self.assertEqual(ledger_topic, topic or source)
                self.act(self.next(), "seen")
                quiz = self.next(day=1)
                self.assertEqual(quiz["topic"], displayed)
                self.act(quiz, "answer", "--answer", "Copper trays in bin 4", "--grade", "pass", day=1)
                event = self.practice("history", day=1)["practice"][-1]
                self.assertEqual((event["action"], event["topic"]), ("answer", ledger_topic))

    def test_quiz_context_hides_overlap_in_non_latin_scripts(self):
        cases = (
            ("Медные лотки лежат", "Медные лотки лежат в ящике."),
            ("銅製のトレーを棚", "銅製のトレーを棚に置く。"),
        )
        for topic, answer in cases:
            with self.subTest(topic=topic):
                self.setUp()
                self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                            "--source", "manual:stock inventory", "--topic", topic, "--quote", answer)
                self.act(self.next(), "seen")
                quiz = self.next(day=1)
                self.assertEqual(quiz["topic"], "")
                self.assertIn("stock inventory", quiz["prompt"])
                self.assertNotIn(topic, quiz["prompt"])

    def test_quiz_cleans_embedded_urls_and_keeps_slashes_in_prose(self):
        cases = (
            ("See https://demo:fixture@inventory.example.invalid/p?lookup=west#record",
             "See https://inventory.example.invalid/p"),
            ("Warehouse plan for shipping and/or receiving in the north hall next month",
             "Warehouse plan for shipping and/or receiving"),
        )
        for topic, label in cases:
            with self.subTest(topic=topic):
                self.setUp()
                self.run_ok("add", "--kind", "change", "--origin", "outside", "--teach",
                            "--source", "manual:inventory", "--topic", topic, "--quote", "Oak lids fit square crates.")
                self.act(self.next(), "seen")
                quiz = self.next(day=1)
                for field in ("prompt", "topic"):
                    self.assertIn(label, quiz[field])
                    self.assertNotIn("demo:fixture@", quiz[field])
                    self.assertNotIn("lookup=west", quiz[field])
                    self.assertNotIn("#record", quiz[field])

    def test_row_quiz_prompts_identify_their_source(self):
        for fmt in ("recall", "short"):
            with self.subTest(format=fmt):
                self.setUp()
                self.configure(level=None, formats=(fmt,))
                answers = ("8080", "12") if fmt == "short" else ("Tin trays", "Oak lids")
                for i, answer in enumerate(answers, 1):
                    args = ("--title", "Is it %s?" % answer) if fmt == "short" else ()
                    kind = "decision" if fmt == "short" else "change"
                    self.run_ok("add", "--kind", kind, "--origin", "outside", "--manual",
                                "--source", "manual:fixture-%d" % i, "--quote",
                                "%s is the recorded value." % answer, *args)
                    if fmt == "short":
                        self.run_ok("curate", "L%d" % i, "--answer", answer)
                while lesson := self.next():
                    self.act(lesson, "seen")
                offers = self.offers(day=1)
                self.assertEqual(len({o["prompt"] for o in offers}), 2)
                for offer, answer in zip(sorted(offers, key=lambda o: o["lid"]), answers):
                    self.assertIn("Source " + offer["lid"], offer["prompt"])
                    self.assertNotIn(answer, offer["prompt"])
                    event = self.act(offer, "answer", "--answer", answer, "--rating", "good", day=1)
                    self.assertIn(answer, event["expected"])

    def test_retirement_tracks_original_text_and_format(self):
        self.configure(level=None)
        cmd = ("add", "--kind", "done", "--origin", "fleet", "--teach",
               "--source", "goal:dispatch-test.goal.json:done[0]", "--quote")
        self.run_ok(*cmd, "Filed the copper manifest.")
        self.act(self.next(), "bad")
        self.run_ok(*cmd, "Filed the copper manifest.", day=1)
        self.assertIsNone(self.next(day=1))
        self.run_ok(*cmd, "Filed the revised cobalt manifest.", day=2)
        updated = self.next(day=2)
        self.assertIn("revised cobalt", json.dumps(updated["lesson"]))
        self.assertNotIn("copper manifest", json.dumps(updated["lesson"]))
        self.configure(level="detail")
        old_format = next(o for o in self.offers(day=3) if "copper manifest" in json.dumps(o))
        self.assertEqual(old_format["kind"], "lesson")

    def test_removing_final_period_does_not_revive_retired_material(self):
        self.add("period trays", "packing", quote="Use copper trays for testing.")
        self.act(self.next(), "seen")
        self.act(self.next(day=1), "bad", day=1)
        self.add("period trays", "packing", quote="Use copper trays for testing", day=2)
        self.assertIsNone(self.next(day=2))

    def test_bad_retires_repeat_lesson_if_legacy_seen_lacked_study(self):
        self.configure(formats=("apply",))
        self.run_ok("add", "--kind", "decision", "--origin", "outside", "--teach",
                    "--source", "manual:tray-mount", "--quote", "The tray stays level.",
                    "--why", "Keep the sample from spilling")
        self.run_ok("seen", "--lid", "L1")
        card = self.next()["cid"]
        self.run_ok("review", card, "--grade", "pass", day=1)
        repeat = self.next(day=8)
        self.assertEqual((repeat["kind"], repeat["reason"]), ("lesson", "repeat"))
        self.assertIsNone(self.act(repeat, "bad", day=8)["nextKind"])
        self.assertIsNone(self.next(day=9))

    def test_mixed_legacy_and_practice_passes_in_one_sitting_count_once(self):
        self.add("ribbed trays", "packing")
        self.act(self.next(), "seen")
        quiz = self.next(day=1)
        self.act(quiz, "answer", "--answer", "ribbed trays", "--rating", "good", day=1)
        self.run_ok("review", quiz["cid"], "--grade", "pass", day=1, seconds=60)
        repeat = self.next(day=8, seconds=60)
        self.assertIsNotNone(repeat)
        self.assertEqual(repeat["reason"], "repeat")
        self.assertEqual(self.act(repeat, "seen", day=8, seconds=60)["passes"], 1)

    def test_curated_why_and_what_are_shown_for_apply_and_explain(self):
        for fmt, field, expected in (("apply", "why", "reduce dust in the vents"),
                                     ("explain", "what", "replace the intake screen")):
            with self.subTest(format=fmt):
                self.configure(formats=(fmt,))
                self.run_ok("add", "--kind", "decision", "--origin", "outside", "--teach",
                            "--source", "manual:" + fmt, "--quote", "The equipment passed a sample inspection.",
                            "--" + field, expected)
                lesson = self.next()
                self.assertIn(expected, json.dumps(lesson["lesson"]))
                self.act(lesson, "seen")
                quiz = self.next(day=1)
                self.assertEqual(quiz["format"], fmt)
                self.assertNotIn(expected, json.dumps(quiz))
                answer = self.act(quiz, "answer", "--answer", expected, "--grade", "pass", day=1)
                self.assertEqual(answer["expected"], expected)

    def test_imported_miss_after_three_spaced_passes_still_returns(self):
        self.add("lined trays", "packing")
        cid = self.next()["cid"]
        self.run_ok("seen", "--lid", "L1")
        for day in (1, 10, 45):
            self.run_ok("review", cid, "--grade", "pass", day=day)
        self.assertIsNone(self.next(day=46))
        self.run_ok("review", cid, "--grade", "fail", day=48)
        self.assertIsNone(self.next(day=49, seconds=MIDNIGHT - 1))
        correction = self.next(day=49)
        self.assertIsNotNone(correction)
        self.assertEqual((correction["reason"], correction["kind"]), ("miss", "lesson"))

    def test_imported_formats_in_one_sitting_count_as_one_pass(self):
        self.config["cardFormats"] += ["source", "short"]
        (self.state / "learn.json").write_text(json.dumps(self.config))
        self.add("folded trays", "packing")
        self.run_ok("curate", "L1", "--answer", "folded trays")
        self.run_ok("seen", "--lid", "L1")
        cards = [json.loads(row) for row in (self.state / "cards.jsonl").read_text().splitlines()]
        answers = {"recall": ("--grade", "pass"), "short": ("--answer", "folded trays"),
                   "source": ("--answer", "Use folded trays for the sample batch.")}
        for seconds, card in enumerate(c for c in cards if c["format"] in answers):
            self.run_ok("review", card["cid"], *answers[card["format"]], day=1, seconds=seconds)
        self.assertEqual([r["grade"] for r in self.practice("history")["reviews"]], ["pass"] * 3)
        repeat = self.next(day=9)
        self.assertIsNotNone(repeat)
        self.assertEqual((repeat["kind"], repeat["reason"]), ("lesson", "repeat"))
        self.assertEqual(self.act(repeat, "seen", day=9)["passes"], 1)

    def test_imported_sitting_with_any_failed_format_counts_as_miss(self):
        self.configure(formats=("recall", "source"))
        self.add("folded trays", "packing")
        cid = self.next()["cid"]
        self.run_ok("seen", "--lid", "L1")
        self.run_ok("review", cid, "--grade", "fail", day=1)
        cards = [json.loads(line) for line in (self.state / "cards.jsonl").read_text().splitlines()]
        source = next(c for c in cards if c["format"] == "source")
        self.run_ok("review", source["cid"], "--answer", "Use folded trays for the sample batch.", day=1, seconds=1)
        self.assertEqual([r["grade"] for r in self.practice("history")["reviews"]], ["fail", "pass"])
        self.assertIsNone(self.next(day=2, seconds=MIDNIGHT - 1))
        repeat = self.next(day=2, seconds=MIDNIGHT)
        self.assertIsNotNone(repeat)
        self.assertEqual((repeat["kind"], repeat["reason"]), ("lesson", "miss"))
        self.assertEqual(self.act(repeat, "seen", day=2, seconds=MIDNIGHT)["passes"], 0)

    def test_later_old_path_miss_overrides_practice_repeat_due(self):
        self.add("ribbed trays", "packing")
        lesson = self.next()
        self.act(lesson, "seen")
        self.run_ok("seen", "--lid", "L1")
        quiz = self.next(day=1)
        self.act(quiz, "answer", "--answer", "ribbed trays", "--grade", "pass", day=1)
        self.run_ok("review", quiz["cid"], "--grade", "fail", day=2)
        correction = self.next(day=3)
        self.assertIsNotNone(correction)
        self.assertEqual((correction["kind"], correction["reason"]), ("lesson", "miss"))
        self.assertEqual(self.act(correction, "seen", day=3)["passes"], 1)

    def test_malformed_cards_are_skipped_and_reported(self):
        self.add("white trays", "packing")
        self.add("woven trays", "packing")
        self.add("shallow trays", "packing")
        old = self.next()
        cards = self.state / "cards.jsonl"
        rows = [json.loads(line) for line in cards.read_text().splitlines()]
        recalls = [r for r in rows if r.get("format") == "recall"]
        next(r for r in recalls if r["cid"] == old["cid"]).pop("format")
        next(r for r in recalls if r["cid"] != old["cid"])["format"] = "unrecognized"
        cards.write_text("".join(json.dumps(r) + "\n" for r in rows))
        good = self.next()
        self.assertNotEqual(good["cid"], old["cid"])
        self.act(good, "seen")
        log = self.practice("history")
        self.assertEqual(log["skippedCardRows"], 2)
        self.assertEqual([row["cid"] for row in log["practice"]], [good["cid"]])

    def test_malformed_ledger_rows_are_skipped_and_reported(self):
        self.add("tin trays", "packing")
        good = self.next()
        ledger = self.state / "practice.jsonl"
        ledger.write_text('{}\nnull\n[]\n{"action":"seen","practiceKey":"fake"}\n{broken\n')
        self.assertEqual(self.next(), good)
        self.act(good, "seen")
        log = self.practice("history")
        self.assertEqual(log["skippedPracticeRows"], 5)
        self.assertEqual(log["skippedCardRows"], 0)
        self.assertEqual([row["cid"] for row in log["practice"]], [good["cid"]])

    def test_torn_tail_does_not_lose_next_action(self):
        self.add("ribbed trays", "packing")
        offer = self.next()
        (self.state / "practice.jsonl").write_bytes(b'{"at":"2026-01-01T12:')
        self.act(offer, "skip")
        log = self.practice("history")
        self.assertEqual([r["action"] for r in log["practice"]], ["skip"])
        self.assertEqual(log["skippedPracticeRows"], 1)
        self.assertIsNone(self.next())
        repeated = self.run_cli("practice", "act", offer["token"], "skip")
        self.assertEqual(repeated.returncode, 1, repeated.stderr)

    def test_binary_and_missing_identity_damage_is_skipped_without_erasing_rows(self):
        self.add("tin trays", "packing")
        card = self.next()
        self.run_ok("seen", "--lid", "L1")
        self.run_ok("review", card["cid"], "--grade", "pass", day=1)
        card = self.next(day=8)
        cards = self.state / "cards.jsonl"
        valid = next(json.loads(line) for line in cards.read_bytes().splitlines()
                     if json.loads(line)["format"] == "recall")
        damage = {"cards.jsonl": b"null\n" + b"".join(
            (json.dumps({k: v for k, v in valid.items() if k != missing}) + "\n").encode()
            for missing in ("lid", "cid")),
            "seen.jsonl": b"null\n", "reviews.jsonl": b"null\n", "practice.jsonl": b"\xff\n"}
        contents = {}
        for name, bad in damage.items():
            path = self.state / name
            contents[name] = bad + (path.read_bytes() if path.exists() else b"")
            path.write_bytes(contents[name])
        self.assertEqual(self.next(day=8), card)
        self.act(card, "seen", day=8)
        history = self.practice("history")
        for key, count in (("skippedCardRows", 3), ("skippedSeenRows", 1), ("skippedReviewRows", 1),
                           ("skippedPracticeRows", 1)):
            self.assertEqual(history[key], count)
        self.assertEqual([len(history[k]) for k in ("seen", "reviews", "practice")], [1, 1, 1])
        for name, original in contents.items():
            actual = (self.state / name).read_bytes()
            self.assertEqual(actual[:len(original)] if name == "practice.jsonl" else actual, original)

    def test_deeply_nested_rows_are_skipped_and_kept(self):
        self.add("tin trays", "packing")
        card = self.next()
        nested = b"[" * 100000 + b"]" * 100000 + b"\n"  # valid JSON, too deep for every supported Python
        contents = {}
        for name in ("cards.jsonl", "practice.jsonl", "seen.jsonl", "reviews.jsonl"):
            path = self.state / name
            contents[name] = nested + (path.read_bytes() if path.exists() else b"")
            path.write_bytes(contents[name])
            self.assertEqual(self.next(), card, name)
        self.act(card, "seen")
        history = self.practice("history")
        for key in ("skippedCardRows", "skippedPracticeRows", "skippedSeenRows", "skippedReviewRows"):
            self.assertEqual(history[key], 1, key)
        self.assertEqual([row["cid"] for row in history["practice"]], [card["cid"]])
        for name, original in contents.items():
            self.assertTrue((self.state / name).read_bytes().startswith(original), name)

    def test_damaged_scope_and_overflow_date_are_skipped_and_ckey_can_stand_alone(self):
        for case in ("bad practice lid", "overflowing legacy date", "legacy missing cid"):
            with self.subTest(case=case):
                self.setUp()
                self.add("foil trays", "packing")
                offer = self.next()
                if case == "bad practice lid":
                    name = "practice.jsonl"
                    row = {"at": "2026-01-01T12:00:00Z", "cid": "C1", "lid": [], "ckey": "old/recall",
                           "practiceKey": "old", "reason": "first", "kind": "lesson", "action": "skip",
                           "nextKind": "lesson", "due": "2026-01-02T12:00:00Z", "passes": 0}
                    field, skipped, day = "skippedPracticeRows", 1, 0
                else:
                    name = "reviews.jsonl"
                    self.run_ok("seen", "--lid", "L1")
                    row = self.library("""
import json
import fleet_learn as learn
c = next(c for c in learn._cards() if c["format"] == "recall")
print(json.dumps({"skey": c["skey"], "ckey": learn.ckey(c), "lid": c["lid"], "grade": "fail",
                  "at": "2026-01-02T12:00:00Z"}))
""")
                    row = json.loads(row)
                    day = 2
                    if case == "overflowing legacy date":
                        row.update(cid=offer["cid"], at="9999-12-31T12:00:00Z")
                    field, skipped = "skippedReviewRows", int(case == "overflowing legacy date")
                path = self.state / name
                original = (json.dumps(row) + "\n").encode()
                path.write_bytes(original)
                displayed = self.next(day=day)
                self.assertIsNotNone(displayed)
                if case == "legacy missing cid":
                    self.assertEqual((displayed["kind"], displayed["reason"]), ("lesson", "miss"))
                self.act(displayed, "skip", day=day)
                self.assertEqual(self.practice("history")[field], skipped)
                self.assertTrue(path.read_bytes().startswith(original))

    def test_randomized_outcome_joins_and_splits_match_per_source_model(self):
        self.configure(level=None)
        self.library("""
import datetime as dt
import random
import fleet_learn as learn
import fleet_learn_practice as practice

rng = random.Random(165101)
start = learn._now().replace(hour=0)
day = dt.timedelta(days=1)
rows = {}
for n in range(12):
    row = learn.add_item("done", "outside", "A fixture holds sample %d." % n,
                         {"type": "manual", "ref": "sample-%d" % n}, teach="yes", now=start)
    rows[learn.skey(row)] = row

# A fact begins with a lesson. A pass earns at most two more returns.
model = {key: ("lesson", start, 0, "first") for key in rows}
operations = set()
clock = start
for turn in range(110):
    mode = rng.choice(("join", "split", "mix"))
    operations.add(mode)
    groups = {}
    for key in rows:
        bucket = 0 if mode == "join" else key if mode == "split" else rng.randrange(4)
        groups.setdefault(bucket, []).append(key)
    cards = []
    for n, keys in enumerate(groups.values(), 101):
        source = [rows[k] for k in keys]
        lead = source[0]
        cards.append({"cid": "C%d" % n, "lid": lead["lid"], "format": "outcome",
                      "skey": "outcome:fixture", "lids": [r["lid"] for r in source],
                      "prompt": "What did the project deliver?", "answer": lead["quote"],
                      "grounding": {"rows": [{"lid": r["lid"], "quote": r["quote"]} for r in source]}})
    learn._save_cards(cards)
    due = {k for k, (_, when, _, _) in model.items() if when <= clock}
    offers = practice._offers(clock, practice._events()[0])
    observed = {}
    for offer in offers:
        coverage = [f.key for f in offer.facts] if hasattr(offer, "facts") else offer.lesson_keys
        for key in coverage:
            assert key not in observed, (turn, "duplicated offer", key)
            observed[key] = offer.view["kind"], offer.view["reason"]
    expected = {k: (model[k][0], model[k][3]) for k in due}
    assert observed == expected, (turn, mode, observed, expected)
    if offers:
        offer = rng.choice(offers)
        coverage = [f.key for f in offer.facts] if hasattr(offer, "facts") else offer.lesson_keys
        kind = offer.view["kind"]
        if rng.random() < 0.09:
            action, args, operation = "bad", {}, "bad"
        elif kind == "lesson":
            action, args, operation = "seen", {}, "seen"
        else:
            operation = rng.choice(("pass", "pass", "fail"))
            action, args = "answer", {"answer": "fixture", "grade": operation}
        operations.add(operation)
        record = practice.act(offer.view["token"], action, now=clock, **args)
        assert set(record["lessonKeys"]) == set(coverage), (turn, record, coverage)
        midnight = clock.replace(hour=0)
        for key in coverage:
            _, _, passes, reason = model[key]
            if operation == "bad" or operation == "pass" and passes == 2:
                del model[key]
            elif operation == "seen":
                model[key] = "quiz", midnight + day, passes, reason
            elif operation == "fail":
                model[key] = "lesson", midnight + day, passes, "miss"
            else:
                model[key] = "lesson", clock + (7 if passes == 0 else 30) * day, passes + 1, "repeat"
    clock += rng.choice((dt.timedelta(0), dt.timedelta(hours=6), day, 2 * day))
assert operations == {"join", "split", "mix", "bad", "seen", "pass", "fail"}, operations
""")

    def test_act_flushes_and_fsyncs_appended_event_before_return(self):
        self.add("stamped trays", "packing")
        self.library("""
import json
import os
import random
import sys
import fleet_learn as learn
import fleet_learn_practice as practice

original = os.fsync
synced = []

def verify(fd):
    if os.path.samestat(os.fstat(fd), os.stat(learn._p("practice.jsonl"))):
        row = json.loads(os.pread(fd, os.fstat(fd).st_size, 0))
        assert row["action"] == "skip", row
        synced.append(row)
    original(fd)

practice.os.fsync = verify
result = learn.main(["practice", "act", sys.argv[1], "skip"])
assert len(synced) == 1, "practice event was not fsynced"
raise SystemExit(result)
""", self.next()["token"])

    def test_action_holds_exclusive_lock_when_tokens_are_checked(self):
        self.add("waxed trays", "packing")
        token = self.next()["token"]
        script = """
import fcntl
import sys
import fleet_learn as learn
import fleet_learn_practice as practice

original = practice._offers

def check_lock(*args):
    with open(learn._p(".lock"), "a") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("token validation did not hold the learning lock")
    return original(*args)

practice._offers = check_lock
raise SystemExit(learn.main(["practice", "act", sys.argv[1], "skip"]))
"""
        env = dict(self.env, PYTHONPATH=str(LIB), FLEET_LEARN_NOW=START.strftime("%Y-%m-%dT%H:%M:%SZ"))
        result = subprocess.run([sys.executable, "-c", script, token], env=env, capture_output=True, text=True,
                                timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual([r["action"] for r in self.practice("history")["practice"]], ["skip"])

    def test_only_one_of_two_concurrent_actions_can_apply(self):
        self.add("nested trays", "packing")
        card = self.next()
        args = ("practice", "act", card["token"], "skip")
        role = self.run_cli(*args, role="decide")
        self.assertEqual(role.returncode, 4, role.stderr)
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.run_cli, *args) for _ in range(2)]
        self.assertEqual(sorted(p.result().returncode for p in attempts), [0, 1])
        self.assertEqual(len(self.practice("history")["practice"]), 1)


if __name__ == "__main__":
    unittest.main()
