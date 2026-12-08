"""Use the production fleet CLI with isolated desk, decisions, and worker-goal state."""

import datetime
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

from test.test_decisions import Base, FLEET, ROOT, scrubbed_env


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
                compact = out.replace("\n", "")
                self.assertIn(str(worker), compact)
                self.assertIn(str(self.goal), compact)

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
        self.assertIn("In classic mode only", skill)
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

    def mcp(self, name, **arguments):
        env = scrubbed_env(self.env)
        env["FLEET_NAME"] = "lane-a"
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        p = subprocess.run([sys.executable, str(Path(ROOT, "lib/fleet_mesh.py")), "serve"], env=env,
                           input=json.dumps(init) + "\n" + json.dumps(req) + "\n",
                           capture_output=True, text=True, timeout=10, check=True)
        return json.loads(p.stdout.splitlines()[-1])["result"]

    def test_mcp_call_already_closed_on_desk_stays_hidden_and_check_refuses(self):
        self.opened("Q9", status="answered")
        self.store_rows()
        result = self.mcp("decision_open", question="Which local option?", options=["one", "two"])
        self.assertIn("opened Q10", result["content"][0]["text"])
        goal = {"done": ["old recorded action"], "openCalls": [
            {"id": "Q10", "status": "answered", "answer": "b: two"},
            {"id": "Q12", "short": 5},
        ]}
        Path(self.goal).write_text(json.dumps(goal))
        out = self.queue()
        self.assertEqual(self.ids(out), [])
        self.assertIn("Already closed on the desk: Q10", out)
        self.assertIn("Skipped malformed goal file item 2", out)
        result = self.fleet("desk", "check", "Q10", "a")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("already closed on the desk", result.stderr)
        self.assertEqual(self.answers_in("lane-a"), [])

    def test_ranking_honors_deadline_then_unfinished_work_with_mixed_legacy_done(self):
        for cid, ttl in (("Q10", "2h"), ("Q20", "30m"), ("Q30", "2h"), ("Q40", "2h")):
            self.opened(cid, ttl=ttl)
        self.store_rows()
        self.block_work("Q10", "Q30", "Q40")
        worker = Path(self.roster["lane-a"]["goalFile"])
        goal = json.loads(worker.read_text())
        goal["done"] = ["legacy", {"phase": "P1"}]
        goal["openCalls"][1]["blocks"] = ["P2"]
        goal["openCalls"].insert(0, "bad sibling")
        worker.write_text(json.dumps(goal))
        self.assertEqual(self.ids(self.queue()), ["Q20", "Q30"])

    def test_queue_uses_lock_and_rejects_non_string_saved_slots(self):
        self.opened("Q10")
        self.opened("Q20")
        self.store_rows()
        self.slots.write_text('{"slots": [{"invalid": true}, "Q20"]}')
        with open(str(self.slots) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = subprocess.Popen([FLEET, "decisions", "queue"], env=scrubbed_env(self.env),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    p.communicate(timeout=1)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                out, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(self.ids(out), ["Q10", "Q20"])
        self.assertIn("Invalid saved queue slots", out)
        self.assertEqual(json.loads(self.slots.read_text())["slots"], ["Q10", "Q20"])

    def test_malformed_store_and_roster_entries_keep_other_cards_visible(self):
        self.opened("Q10")
        self.opened("Q11", **{"from": "lane-b"})
        self.store_rows()
        for fields in ({"options": [{"text": "one", "downside": 5}]}, {"ttl": "9999999d"}):
            self.assertFalse(self.mcp("decision_open", question="Example", **fields).get("isError"))
        template = self.rows_to_write[0]
        for bad in (False, {"id": 5}, {"id": ["Q14"]}, {"id": "Q15", "aliases": 5},
                    {"id": "Q16", "from": []}, {"id": "Q17", "options": 5}, {"id": "Q18", "table": "bad"}):
            with self.store.open("a") as store:
                store.write(json.dumps(dict(template, **bad) if isinstance(bad, dict) else bad) + "\n")
        with self.store.open("a") as store:
            store.write("{broken\n")
        self.roster["lane-b"] = 7
        self.write_roster()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10", "Q11"])
        self.assertIn("Skipped malformed decision row Q12", out)
        self.assertIn("More notices", out)
        full = json.loads(self.fleet("ll", "--json").stdout)
        self.assertEqual([call["id"] for call in full["calls"]], ["Q10", "Q11"])
        self.assertEqual(len(full["warnings"]), 10)
        self.assertIn("Skipped malformed decision row line 12", full["warnings"])

    def test_unambiguous_long_options_and_wide_control_text_fit(self):
        prefix = "Post the change to the release branch and tell reviewers to check the latest change "
        self.opened("Q10", question="First line " + "詳細" * 35 + "\x1b[2J final question",
                    rev="1\nQ99", source="example\nQ98",
                    options=[prefix + "on staging", prefix + "on production"])
        self.opened("Q20", question="Second question")
        self.store_rows()
        out = self.queue()
        self.assertIn("on staging", out)
        self.assertIn("on production", out)
        self.assertIn("final question", out)
        self.assertNotIn("\x1b", out)
        self.assertEqual(self.ids(out), ["Q10", "Q20"])
        for line in out.splitlines():
            width = sum(2 if char in "詳細" else 1 for char in line)
            self.assertLessEqual(width, 80)

    def test_seven_options_and_two_long_conflicts_fit_pane(self):
        for cid in ("Q10", "Q20"):
            self.opened(cid, options=[str(n) for n in range(7)])
        self.store_rows()
        goal = {"openCalls": [{"id": cid, "status": "open", "question": "My other question " * 40}
                              for cid in ("Q10", "Q20")]}
        Path(self.goal).write_text(json.dumps(goal))
        out = self.queue()
        self.assertLessEqual(len(out.splitlines()), 18)
        self.assertEqual(out.count("Warning:"), 2)
        self.assertIn("full options", out)
        self.assertTrue(all(len(line) <= 80 for line in out.splitlines()))

    def test_urgent_overflow_names_call_without_moving_slots(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.opened("Q30", ttl="15m")
        self.store_rows()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10", "Q20"])
        self.assertRegex(out, r"1 more open\. Due Q30 in [0-9]+m")

    def test_mode_command_and_invalid_config_messages(self):
        self.opened("Q10")
        self.store_rows()
        path = Path(self.state, "decisions-ui.json")
        for broken in ('{"quietQueue":"false","notify":false}', '{"quietQueue":0}', '{"quietQueue":null}', '{bad'):
            path.write_text(broken)
            out = self.queue()
            self.assertIn("Using the quiet view", out)
            self.assertEqual(self.ids(out), ["Q10"])
        path.write_text('{"notify":false}')
        self.assertIn("Classic DECIDE view", self.fleet("queue", "mode", "classic").stdout)
        self.assertEqual(json.loads(path.read_text()), {"notify": False, "quietQueue": False})
        self.assertEqual(self.ids(self.fleet("queue", "mode").stdout), ["Q10"])
        self.assertEqual(json.loads(path.read_text()), {"notify": False, "quietQueue": True})

    def test_legacy_open_call_keeps_its_existing_desk_path(self):
        Path(self.goal).write_text(json.dumps({"openForHuman": [
            {"id": "Q10", "status": "open", "question": "Legacy question"}]}))
        self.assertIn("fleet decisions desk open", self.queue())
        self.assertIn("Q10", self.run_ok([FLEET, "decisions", "desk", "open"]).stdout)


if __name__ == "__main__":
    unittest.main()
