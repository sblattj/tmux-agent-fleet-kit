"""Practice acceptance through fleet learn, with fresh processes and a temporary ledger."""

import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor


FLEET = Path(__file__).resolve().parents[1] / "bin" / "fleet"
LIB = FLEET.parent.parent / "lib"
START = datetime.datetime(2026, 1, 1, 12, tzinfo=datetime.timezone.utc)


class PracticeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.env = dict(os.environ, FLEET_STATE=str(root / "state"),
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

    def test_first_quiz_waits_one_day_then_miss_returns_lesson(self):
        self.add("blue trays", "packing")
        first = self.next()
        self.assertEqual(first["kind"], "lesson")
        self.assertEqual(first, self.next(seconds=1))
        self.assertFalse((self.state / "practice.jsonl").exists())
        self.act(first, "seen")
        self.assertIsNone(self.next(day=1, seconds=-1))
        quiz = self.next(day=1)
        self.assertEqual(quiz["kind"], "quiz")
        self.assertEqual(quiz["cid"], first["cid"])
        self.assertNotIn("answer", quiz)
        self.assertNotIn("lesson", quiz)
        failed = self.act(quiz, "answer", "--answer", "green trays", "--grade", "fail", day=1)
        self.assertEqual(failed["review"]["grade"], "fail")
        self.assertIsNone(self.next(day=2, seconds=-1))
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
        self.act(self.next(day=10), "bad", day=10)
        alternate = self.next(day=10)
        self.assertIsNotNone(alternate)
        self.assertEqual((alternate["kind"], alternate["format"]), ("quiz", "source"))
        self.assertNotEqual(alternate["cid"], retry["cid"])
        self.run_ok("rebuild", day=11)
        self.assertEqual(self.next(day=100)["cid"], alternate["cid"])
        self.act(self.next(day=100), "bad", day=100)
        self.assertIsNone(self.next(day=101))

    def test_skip_quiz_defers_and_bad_retires_across_restart_and_rebuild(self):
        self.add("red trays", "packing")
        first = self.next()
        self.act(first, "seen")
        quiz = self.next(day=1)
        skipped = self.act(quiz, "skip", day=1)
        self.assertEqual(skipped["nextKind"], "quiz")
        self.assertIsNone(self.next(day=2, seconds=-1))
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
        self.assertIsNone(self.next(day=9, seconds=-1))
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
        updated = self.next(day=1)
        self.assertEqual((updated["cid"], updated["kind"]), (initial["cid"], "lesson"))
        self.assertIn(new_facts, json.dumps(updated["lesson"]))
        self.act(updated, "seen", day=1)
        self.assertIsNone(self.next(day=2, seconds=-1))
        quiz = self.next(day=2)
        self.assertEqual((quiz["kind"], quiz["format"]), ("quiz", "outcome"))
        for secret in (first_facts, new_facts, "blue ledger", "zinc manifest"):
            self.assertNotIn(secret, json.dumps(quiz))
        self.act(quiz, "answer", "--answer", new_facts, "--rating", "good", day=2)

    def test_imported_miss_after_three_spaced_passes_still_returns(self):
        self.add("lined trays", "packing")
        cid = self.next()["cid"]
        self.run_ok("seen", "--lid", "L1")
        for day in (1, 10, 45):
            self.run_ok("review", cid, "--grade", "pass", day=day)
        self.assertIsNone(self.next(day=46))
        self.run_ok("review", cid, "--grade", "fail", day=48)
        self.assertIsNone(self.next(day=49, seconds=-1))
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
