"""Use the production fleet CLI with isolated desk, decisions, and worker-goal state."""

import datetime
import json
from pathlib import Path
import re
import unittest

from test.test_decisions import Base, FLEET


class TestDecideQueue(Base):
    def fixture(self):
        self.at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
        self.store = Path(self.state, "decisions.jsonl")
        self.slots = Path(self.state, "decisions-queue.json")
        self.rows_to_write = []

    def opened(self, cid, offset=0, ttl="24h", **fields):
        at = self.at + datetime.timedelta(minutes=offset)
        row = {"id": cid, "status": "open", "from": "lane-a", "question": "Choose for " + cid,
               "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "ttl": ttl,
               "options": [{"letter": "a", "text": "draft first", "downside": "takes more time"},
                           {"letter": "b", "text": "keep current", "rec": True, "downside": "loses detail"}]}
        row.update(fields)
        self.rows_to_write.append(row)
        return row

    def store_rows(self):
        self.store.write_text("".join(json.dumps(row) + "\n" for row in self.rows_to_write))

    def queue(self, width=80):
        return self.run_ok([FLEET, "decisions", "queue", "--width", str(width)],
                           env={"FLEET_ROLE": "decide"}).stdout

    def ids(self, out):
        return re.findall(r"^(Q\d+)(?:\s|$)", out, re.M)

    def block_work(self, *ids):
        path = Path(self.state, "worker-goal.json")
        path.write_text(json.dumps({"openCalls": [
            {"id": cid, "status": "open", "blocks": ["P1"]} for cid in ids]}))
        self.roster["lane-a"]["goalFile"] = str(path)
        self.write_roster()

    def test_ranking_and_full_list_control(self):
        self.opened("Q10", ttl="2h")
        self.opened("Q20", ttl="60m")
        self.opened("Q40", offset=1, ttl="59m")
        self.opened("Q30", offset=2, ttl="58m")
        self.block_work("Q10", "Q40", "Q30")
        self.store_rows()
        before = self.store.read_bytes(), list(self.log_lines())
        out = self.queue(60)
        self.assertEqual(self.ids(out), ["Q40", "Q30"])
        self.assertIn("a: draft first (downside: takes more time)", out)
        self.assertIn("b: keep current (rec) (downside: loses detail)", out)
        self.assertIn("2 more open. Type ll for the full list.", out)
        self.assertTrue(all(len(line) <= 60 for line in out.splitlines()))
        full = self.run_ok([FLEET, "decisions", "ll", "--width", "60"]).stdout
        self.assertEqual(self.ids(full), ["Q10", "Q20", "Q40", "Q30"])
        self.assertIn("oldest first", full)
        self.assertEqual((self.store.read_bytes(), self.log_lines()), before)

    def test_open_calls_recover_after_exit_with_stable_slots_and_current_revision(self):
        self.opened("Q10", ttl="1h")
        second = self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])

        self.opened("Q30", ttl="15m", options=[])
        second.update(rev=2, question="Updated question for Q20")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.assertEqual(json.loads(self.slots.read_text())["slots"], ["Q10", "Q20"])
        self.assertIn("Q20  rev 2", self.queue())
        self.assertIn("Updated question for Q20", self.queue())

        self.run_ok([FLEET, "decisions", "pick", "Q10", "b"])
        self.assertEqual(self.log_lines()[0]["id"], "Q10")
        self.assertIn("keep current", self.log_lines()[0]["verbatim"])
        after = self.queue()
        self.assertEqual(self.ids(after), ["Q30", "Q20"])
        self.assertIn("Answer in your own words.", after)
        self.assertNotIn("more open", after)

    def test_stale_snoozed_ghost_and_tabled_calls(self):
        self.opened("Q10", ttl="1m")
        self.opened("Q20", ttl="20m")
        self.opened("Q30", ttl="21m")
        self.opened("Q40", ttl="22m", status="tabled")
        self.opened("Q50")
        self.store_rows()
        Path(self.goal).write_text(json.dumps({"openCalls": [{"id": "Q30", "status": "answered"}]}))
        Path(self.state, "decisions-ui-state.json").write_text(json.dumps(
            {"snoozed": {"Q20": (self.at + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}}))
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q50"])
        self.assertIn("2 more open (1 stale).", out)
        self.assertEqual(self.ids(self.run_ok([FLEET, "decisions", "ll"]).stdout), ["Q10", "Q20", "Q50"])

    def test_empty_first_slot_stays_visible_until_filled(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.run_ok([FLEET, "decisions", "pick", "Q10", "b"])
        out = self.queue()
        self.assertTrue(out.startswith("First slot empty."))
        self.assertEqual(self.ids(out), ["Q20"])
        self.opened("Q30", ttl="15m")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q30", "Q20"])

    def test_bad_goal_files_leave_store_calls_visible(self):
        self.opened("Q10")
        self.opened("Q20")
        self.store_rows()
        self.block_work("Q10")
        worker = Path(self.roster["lane-a"]["goalFile"])
        for invalid in ({"done": 5}, {"openCalls": 7},
                        {"openCalls": [{"id": "Q10", "blocks": [{"id": "P1"}]}]}):
            with self.subTest(worker=invalid):
                worker.write_text(json.dumps(invalid))
                Path(self.goal).write_text('{"openCalls": ["not an item"]}')
                out = self.queue()
                self.assertEqual(self.ids(out), ["Q10", "Q20"])
                self.assertEqual(out.count("Skipped malformed goal file"), 2)
                self.assertIn(str(worker), out)
                self.assertIn(str(self.goal), out)

    def test_long_cards_fit_and_keep_every_option_and_rec(self):
        for cid in ("Q10", "Q20"):
            self.opened(cid, question="A long question " * 17, options=[
                {"letter": letter, "text": "Choose this " * 7, "downside": "Long downside " * 12,
                 "rec": letter == "c"} for letter in "abc"])
        self.store_rows()
        out = self.queue()
        self.assertLessEqual(len(out.splitlines()), 18)
        self.assertTrue(all(len(line) <= 80 for line in out.splitlines()))
        for letter in "abc":
            self.assertEqual(len(re.findall(r"^  " + letter + ": ", out, re.M)), 2)
        self.assertEqual(out.count("(rec)"), 2)
        self.assertIn("…", out)
        self.assertIn("ll for the full", out)
        self.assertIn("Long downside Long downside", self.run_ok([FLEET, "decisions", "ll"]).stdout)

    def test_store_and_goal_question_conflict_is_visible(self):
        self.opened("Q10")
        self.store_rows()
        Path(self.goal).write_text(json.dumps({"openCalls": [
            {"id": "Q10", "status": "open", "question": "A different proposition"}]}))
        out = self.queue()
        self.assertIn("desk goal file has a different call under Q10", out)
        self.assertIn("Choose for Q10", out)

    def test_queue_docs_use_real_ids_and_put_detail_in_background(self):
        repo = Path(FLEET).resolve().parents[1]
        skill = (repo / "skills/running-the-decisions-desk/SKILL.md").read_text()
        self.assertNotIn("fixed offset", skill)
        self.assertIn("Use the real Q id", skill)
        self.assertIn("age and claim sources in background", skill)
        text = (repo / "INTERFACES.md").read_text()
        for token in ("fleet decisions queue", "decisions-queue.json", "quietQueue"):
            self.assertIn(token, text)

    def test_classic_mode_leaves_slot_state_alone_and_ll_still_shows_calls(self):
        self.opened("Q10")
        self.store_rows()
        config = Path(self.state, "decisions-ui.json")
        config.write_text('{"quietQueue": false}')
        self.assertEqual(self.queue(), "Classic DECIDE view is enabled.\n")
        self.assertFalse(self.slots.exists())
        self.assertEqual(self.ids(self.run_ok([FLEET, "decisions", "ll"]).stdout), ["Q10"])
        config.write_text('{"quietQueue": true}')
        self.assertEqual(self.ids(self.queue()), ["Q10"])

    def test_legacy_open_call_keeps_its_existing_desk_path(self):
        Path(self.goal).write_text(json.dumps({"openForHuman": [
            {"id": "Q10", "status": "open", "question": "Legacy question"}]}))
        self.assertIn("fleet decisions desk open", self.queue())
        self.assertIn("Q10", self.run_ok([FLEET, "decisions", "desk", "open"]).stdout)


if __name__ == "__main__":
    unittest.main()
