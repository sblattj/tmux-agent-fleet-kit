"""Use the production fleet CLI with isolated desk, decisions, and worker-goal state."""

from contextlib import redirect_stderr, redirect_stdout
import datetime
import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

from test.test_decisions import Base, FLEET, GOAL, ROOT, scrubbed_env

sys.path.insert(0, str(Path(ROOT, "lib")))
import fleet_decide_queue as queue
import fleet_decisions as decisions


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

    def queue(self, width=80, env=None):
        return self.run_ok([FLEET, "decisions", "queue", "--width", str(width)],
                           env={"FLEET_ROLE": "decide", **(env or {})}).stdout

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
                self.assertIn("Skipped malformed goal file", out)
                compact = out.replace("\n", "")
                self.assertIn(str(worker), compact)
                self.assertIn(str(self.goal), compact)

    def test_long_cards_fit_and_keep_every_option_and_rec(self):
        for cid in ("Q10", "Q20"):
            self.opened(cid, question="A long question " * 17, options=[
                {"letter": letter, "text": "Choose this " * 7 + "route " + letter, "downside": "Long downside " * 12,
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

    def mcp(self, name, caller=None, **arguments):
        env = scrubbed_env(self.env)
        env.update({"FLEET_NAME": "lane-a"} if caller is None else caller)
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
        self.assertIn("Ignored malformed fields in goal file item 2", out)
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
        self.assertFalse(self.mcp("decision_open", question="Example",
                                  options=[{"text": "one", "downside": 5}]).get("isError"))
        self.assertFalse(self.mcp("decision_open", question="Example 2").get("isError"))
        lines = self.store.read_text().splitlines()
        ttl_row = json.loads(lines[-1])
        self.assertEqual(ttl_row["id"], "Q13")
        ttl_row["ttl"] = "9999999d"
        lines[-1] = json.dumps(ttl_row)
        self.store.write_text("\n".join(lines) + "\n")
        template = self.rows_to_write[0]
        for bad in (False, {"id": 5}, {"id": ["Q14"]}, {"id": "Q15", "aliases": 5},
                    {"id": "Q16", "from": []}, {"id": "Q17", "options": 5}, {"id": "Q18", "table": "bad"}):
            with self.store.open("a") as store:
                store.write(json.dumps(dict(template, **bad) if isinstance(bad, dict) else bad) + "\n")
        with self.store.open("a") as store:
            store.write("{broken\n")
        self.roster["lane-b"] = 7
        self.write_roster()
        stored = self.store.read_bytes()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10", "Q11"])
        self.assertIn("Ignored malformed fields in decision row Q12", out)
        self.assertIn("More notices", out)
        full = json.loads(self.fleet("ll", "--json").stdout)
        self.assertEqual([call["id"] for call in full["calls"]],
                         ["Q10", "Q11", "Q15", "Q16", "Q17", "Q18", "Q12", "Q13"])
        legacy = next(call for call in full["calls"] if call["id"] == "Q13")
        self.assertEqual(legacy["ttl"], "366d")
        self.assertEqual(self.store.read_bytes(), stored)
        self.assertEqual(len(full["warnings"]), 10)
        self.assertIn("Q13: stored TTL capped at 366d", self.fleet("ll").stdout)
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
            self.opened(cid, question="Pick an option " * 40, options=[
                {"text": "Choice %s " % n + "with shared details " * 14, "rec": n == 6} for n in range(7)])
        self.store_rows()
        goal = {"openCalls": [{"id": cid, "status": "open", "question": "My other question " * 40}
                              for cid in ("Q10", "Q20")]}
        Path(self.goal).write_text(json.dumps(goal))
        out = self.queue()
        self.assertLessEqual(len(out.splitlines()), 18)
        self.assertEqual(out.count("Warning:"), 2)
        self.assertIn("full options", out)
        self.assertEqual(out.count("g: Choice 6"), 2)
        self.assertEqual(out.count("(rec)"), 2)
        self.assertNotIn("Type Q", out)
        self.assertTrue(all(len(line) <= 80 for line in out.splitlines()))

    def test_urgent_overflow_within_thirty_minutes_even_if_shown_calls_are_sooner(self):
        self.opened("Q10", ttl="12m")
        self.opened("Q20", ttl="13m")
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
        self.assertEqual(self.ids(self.fleet("queue", "mode", "toggle").stdout), ["Q10"])
        self.assertEqual(json.loads(path.read_text()), {"notify": False, "quietQueue": True})

    def test_bare_mode_shows_the_view_and_writes_nothing(self):
        self.opened("Q10")
        self.store_rows()
        path = Path(self.state, "decisions-ui.json")
        path.write_text('{"notify": false, "quietQueue": false}')
        before = path.read_bytes()
        for _ in range(2):
            result = self.fleet("queue", "mode")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "DECIDE view: classic")
            self.assertEqual(path.read_bytes(), before)
        self.assertFalse(self.slots.exists())
        worker = self.fleet("queue", "mode", env={"FLEET_ROLE": "worker"})
        self.assertEqual(worker.returncode, 0, worker.stderr)
        self.assertEqual(worker.stdout.strip(), "DECIDE view: classic")
        path.unlink()
        self.assertEqual(self.fleet("queue", "mode").stdout.strip(), "DECIDE view: quiet")
        self.assertFalse(path.exists())

    def test_mode_set_says_what_changed_and_toggle_flips(self):
        self.opened("Q10")
        self.store_rows()
        path = Path(self.state, "decisions-ui.json")
        path.write_text('{"quietQueue": false}')
        out = self.fleet("queue", "mode", "quiet").stdout
        self.assertTrue(out.startswith("DECIDE view: quiet (was classic)\n"), out)
        self.assertEqual(self.ids(out), ["Q10"])
        out = self.fleet("queue", "mode", "quiet").stdout
        self.assertTrue(out.startswith("DECIDE view: quiet (unchanged)\n"), out)
        out = self.fleet("queue", "mode", "toggle").stdout
        self.assertTrue(out.startswith("DECIDE view: classic (was quiet)\n"), out)
        self.assertFalse(json.loads(path.read_text())["quietQueue"])
        denied = self.fleet("queue", "mode", "toggle", env={"FLEET_ROLE": "worker"})
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("only the human", denied.stderr)

    def test_urgent_overflow_sooner_than_shown_even_if_over_thirty_minutes(self):
        self.opened("Q10", ttl="2h")
        self.opened("Q20", ttl="3h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.opened("Q30", ttl="1h")
        self.store_rows()
        self.assertIn("Due Q30 in", self.queue())

    def test_closed_identity_survives_display_damage(self):
        self.opened("Q10")
        self.opened("Q11")
        self.opened("Q12")
        self.opened("Q11", status="answered", question=[], options=5)
        self.store_rows()
        Path(self.goal).write_text(json.dumps({"openCalls": [
            {"id": "Q10", "status": "answered", "from": [], "aliases": "invalid"},
        ]}))
        self.assertEqual(self.ids(self.queue()), ["Q12"])
        self.assertEqual(self.ids(self.fleet("ll").stdout), ["Q12"])
        for cid in ("Q10", "Q11"):
            result = self.fleet("desk", "check", cid, "a")
            self.assertEqual(result.returncode, 4, result.stdout + result.stderr)

    def test_closed_desk_alias_does_not_claim_an_open_store_id(self):
        self.opened("Q10")
        self.store_rows()
        Path(self.goal).write_text(json.dumps({"openCalls": [
            {"id": "Q99", "status": "answered", "aliases": ["Q10"]},
        ]}))
        self.assertEqual(self.ids(self.queue()), ["Q10"])
        self.assertEqual(self.fleet("desk", "check", "Q10", "a").returncode, 0)

    def test_mid_option_differences_survive_clipping(self):
        prefix = "Update the shared release checklist and routing records for "
        suffix = " and notify the release captain and post the result for everyone"
        downside = "Takes longer to complete " * 30
        self.opened("Q10", options=[
            {"text": prefix + target + suffix, "downside": downside, "rec": i == 0}
            for i, target in enumerate(("production-east", "production-west", "canary-one", "canary-two"))])
        self.opened("Q20", question="Second question " * 30)
        self.store_rows()
        out = self.queue()
        for target in ("production-east", "production-west", "canary-one", "canary-two"):
            self.assertIn(target, out)

    def test_compact_cards_disclose_omitted_downsides(self):
        choices = [
            "Merge the fix into the release branch tonight and restart both workers",
            "Keep the release as it is and ship the fix with the next weekly train",
            "Roll the release back to the last good build and reopen the ticket",
            "Turn the feature off for everyone until the owner is back on Monday",
        ]
        for cid in ("Q10", "Q20"):
            self.opened(cid, options=[{"text": choice, "downside": "needs a new test window"} for choice in choices])
        self.store_rows()
        out = self.queue()
        self.assertLessEqual(len(out.splitlines()), 18)
        self.assertTrue("Type ll for the full text." in out or out.count("needs a new test window") == 8, out)

    def test_compact_options_distinguish_both_changed_words_with_recommendation(self):
        middle = " and then wait for the owner on call to confirm the full rollout on the "
        ending = " control node and publish the final rollout report for the entire team"
        self.opened("Q10", options=[
            {"text": "Update " + region + middle + target + ending, "downside": "a separate check " * 12, "rec": i == 0}
            for i, (region, target) in enumerate((("east", "primary"), ("east", "standby"), ("west", "primary")))
        ])
        self.opened("Q20", question="Second question " * 35)
        self.store_rows()
        for width in (60, 80):
            with self.subTest(width=width):
                out = self.queue(width)
                if "ll for full options" not in out:
                    lines = [line for line in out.splitlines() if re.match(r"  [abc]: Update|  [abc]: …", line)]
                    self.assertEqual(len(lines), 3, out)
                    for line, words in zip(lines, (("east", "primary"), ("east", "standby"), ("west", "primary"))):
                        self.assertTrue(all(re.search(r"\b" + word + r"\b", line) for word in words), out)

    def test_compact_options_share_width_and_use_space_for_downsides(self):
        prefix = "Prepare the separate release record and notify the owner on call to "
        self.opened("Q10", options=[
            {"text": prefix + "start staging", "rec": True, "downside": "takes another hour " * 14},
            {"text": prefix + "start production", "downside": "needs a watcher " * 14},
            {"text": "Pause for sign-off", "downside": "keeps the fleet waiting " * 14},
        ])
        self.opened("Q20", question="A separate call")
        self.store_rows()
        out = self.queue(80)
        self.assertIn("staging (rec)", out)
        self.assertIn("production", out)
        self.assertIn("Pause for sign-off (downside: keeps the fleet waiting", out)
        self.assertTrue(all(len(line) <= 80 for line in out.splitlines()), out)

    def test_legacy_option_letters_match_real_pick(self):
        cases = [([{"text": ""}, "ship", "hold"], "hold"),
                 ([None, "ship", "hold"], "ship"),
                 (["ship", 5, "hold"], "5")]
        for i, (options, expected) in enumerate(cases):
            cid = "Q%d" % (10 + i)
            self.opened(cid, options=options)
            self.store_rows()
            with self.subTest(cid=cid):
                self.assertIn("b: " + expected, self.queue())
                full = json.loads(self.fleet("ll", "--json").stdout)
                selected = next(call for call in full["calls"] if call["id"] == cid)
                self.assertEqual(next(o["text"] for o in selected["options"] if o["letter"] == "b"), expected)
                self.run_ok([FLEET, "decisions", "pick", cid, "b"])
                self.assertIn("[answer %s] b: %s" % (cid, expected), self.answers_in("lane-a"))
            self.rows_to_write = list(self.rows().values())

    def test_extreme_recheck_warns_and_keeps_calls(self):
        self.opened("Q10", recheckAfter="9999-12-31T23:59:59-12:00")
        self.opened("Q20")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        full = json.loads(self.fleet("ll", "--json").stdout)
        self.assertEqual([call["id"] for call in full["calls"]], ["Q10", "Q20"])
        self.assertTrue(any("Ignored malformed fields in decision row Q10" in warning for warning in full["warnings"]))

    def require_depth_limit(self, nested):
        probe = self.sh(["python3", "-c", "import json, sys; json.loads(sys.stdin.read())"], stdin=nested)
        if probe.returncode == 0:
            self.skipTest("The fleet CLI's JSON parser accepts deeply nested arrays")
        self.assertIn("RecursionError", probe.stderr)

    def test_over_nested_config_warns_and_keeps_calls(self):
        self.opened("Q10", ttl=None)
        self.store_rows()
        nested = '{"nested":' + "[" * 2500 + "0" + "]" * 2500 + "}"
        self.require_depth_limit(nested)
        Path(self.state, "decisions-ui.json").write_text(nested)
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10"])
        self.assertIn("Invalid quietQueue settings. Using the quiet view.", out)
        refused = self.fleet("queue", "mode", "classic")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Could not read", refused.stderr + refused.stdout)
        answer = self.operator_input("Q10a", self.receipt())
        self.assertEqual(answer.returncode, 0, answer.stderr + answer.stdout)
        self.assertEqual(len(self.answers_in("lane-a")), 1)

    def test_nested_persisted_rows_do_not_block_a_pick_or_its_log(self):
        nested = '{"nested":' + "[" * 2500 + "0" + "]" * 2500 + "}\n"
        self.require_depth_limit(nested)
        self.opened("Q10", ttl=None)
        self.store_rows()
        with self.store.open("a") as stream:
            stream.write(nested)
        for name in ("watch/stale.jsonl", "decisions-log.jsonl", "decisions-ui-state.json"):
            path = Path(self.state, name)
            path.parent.mkdir(exist_ok=True)
            path.write_text(nested)
        self.assertIn("Q10", self.fleet("queue", "--receipt").stdout)
        picked = self.fleet("pick", "Q10", "b")
        self.assertEqual(picked.returncode, 0, picked.stdout + picked.stderr)
        self.assertEqual(len(self.answers_in("lane-a")), 1)
        log = decisions.latest_log()["Q10"]
        readable, opaque = self.store.read_text().splitlines(keepends=True)
        self.assertEqual(opaque, nested)
        self.assertEqual(log["deliveryId"], json.loads(readable)["answerDelivery"]["key"])

    def test_invalid_stored_ttl_uses_default_when_answering(self):
        self.opened("Q10", ttl="99999999999d")
        self.store_rows()
        listed = self.fleet("ll")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("Q10: malformed stored TTL", listed.stdout + listed.stderr)
        picked = self.fleet("pick", "Q10", "b")
        self.assertEqual(picked.returncode, 0, picked.stderr)
        self.assertEqual(len(self.answers_in("lane-a")), 1)

    def test_over_nested_goals_warn_and_keep_calls(self):
        self.opened("Q10")
        self.store_rows()
        worker = Path(self.state, "worker-depth.json")
        nested = '{"nested":' + "[" * 2500 + "0" + "]" * 2500 + "}"
        self.require_depth_limit(nested)
        for path in (worker, Path(self.goal)):
            path.write_text(nested)
        self.roster["lane-a"]["goalFile"] = str(worker)
        self.write_roster()
        self.assertEqual(self.ids(self.queue()), ["Q10"])
        out = self.queue()
        self.assertIn("Skipped malformed goal file:", out)
        self.assertIn("worker-depth.json", out.replace("\n", ""))
        self.assertIn("Skipped malformed goal file: " + self.goal,
                      json.loads(self.fleet("ll", "--json").stdout)["warnings"])

    def test_roles_preserve_existing_classic_numbers_and_example(self):
        for filename in ("decide.md", "decide.codex.toml"):
            role = Path(ROOT, "roles", filename).read_text()
            with self.subTest(filename=filename):
                self.assertIn("A number already shown never changes", role)
                self.assertIn("In classic mode, map `1a 2b`", role)

    def test_queue_does_not_follow_slots_symlink(self):
        self.opened("Q10")
        self.store_rows()
        target = Path(self.state, "slots-target")
        target.write_text('{"slots":[null,"Q10"]}')
        self.slots.symlink_to(target)
        out = self.queue()
        self.assertNotIn("First slot empty.", out)
        self.assertIn("Q10", out)
        denied = self.fleet("queue", "mode", "classic")
        self.assertNotEqual(denied.returncode, 0, denied.stdout)
        self.assertTrue(self.slots.is_symlink())
        self.assertEqual(target.read_text(), '{"slots":[null,"Q10"]}')

    def test_desk_check_refuses_tabled_item_and_resolves_a_store_alias(self):
        self.opened("Q10", aliases=["Q9"])
        self.store_rows()
        Path(self.goal).write_text(json.dumps({"openCalls": [{"id": "Q10", "status": "tabled"}]}))
        for cid in ("Q10", "Q9"):
            with self.subTest(cid=cid):
                result = self.fleet("desk", "check", cid, "a")
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)

    def test_identical_options_point_to_ll_with_the_recommendation(self):
        self.opened("Q10", options=[{"text": "Same choice"}, {"text": "Same choice", "rec": True}])
        self.store_rows()
        out = self.queue()
        self.assertIn("b: Same choice (rec)", out)
        self.assertIn("ll for full options", out)
        self.assertNotIn("a: Same choice", out)

    def test_invisible_option_has_visible_placeholder(self):
        self.opened("Q10", options=["\u200b\u2060\u0301", "visible"])
        self.store_rows()
        self.assertIn("a: (blank)", self.queue())

    def test_shortened_question_keeps_its_ending(self):
        for cid in ("Q10", "Q20"):
            self.opened(cid, question="Please choose " + "from the background " * 48 + "final question " + cid)
        self.store_rows()
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10", "Q20"])
        self.assertIn("final question Q10", out)
        self.assertIn("final question Q20", out)

    def test_ll_and_queue_recover_unpaired_surrogate(self):
        self.opened("Q10")
        self.store_rows()
        result = self.mcp("decision_open", question="half an emoji \ud800 kept", options=["one", "two"])
        self.assertIn("opened Q11", result["content"][0]["text"])
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q11"])
        full = self.run_ok([FLEET, "decisions", "ll"]).stdout
        self.assertEqual(self.ids(full), ["Q10", "Q11"])
        self.assertIn("half an emoji", full)
        self.assertIn("decision row Q11", full)

    def test_ll_and_queue_recover_invalid_refresh_timestamp(self):
        self.opened("Q10", refreshedAt="yesterday")
        self.opened("Q11")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q11"])
        full = self.run_ok([FLEET, "decisions", "ll"]).stdout
        self.assertEqual(self.ids(full), ["Q10", "Q11"])
        self.assertIn("not refreshed", full.split("Q11", 1)[0])
        self.assertIn("decision row Q10", full)

    def test_ll_and_queue_recover_invalid_utf8_on_one_line(self):
        self.opened("Q10")
        self.store_rows()
        with self.store.open("ab") as store:
            store.write(b'{"id":"Q12","status":"open","question":"bad byte \xff here"}\n{\xff}\n')
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q12"])
        full = self.run_ok([FLEET, "decisions", "ll"]).stdout
        self.assertEqual(self.ids(full), ["Q12", "Q10"])
        self.assertIn("Invalid UTF-8 in decision row Q12", full)
        self.assertIn("decision row line 3", full)

    def test_many_closed_calls_keep_overflow_and_conflict_visible(self):
        self.opened("Q10", ttl="1h")
        self.opened("Q20", ttl="2h")
        self.store_rows()
        self.assertEqual(self.ids(self.queue()), ["Q10", "Q20"])
        self.opened("Q30", ttl="15m")
        hidden = []
        for number in range(100, 175):
            cid = "Q" + str(number)
            self.opened(cid)
            hidden.append({"id": cid, "status": "answered"})
        self.store_rows()
        Path(self.goal).write_text(json.dumps({"openCalls": [
            {"id": "Q10", "status": "open", "question": "Different question"},
            *hidden,
        ]}))
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q10", "Q20"])
        self.assertIn("1 more open. Due Q30", out)
        self.assertIn("Warning:", out)
        self.assertIn("and 72 more", out)
        self.assertNotIn("Q174", out)
        self.assertLess(out.index("Due Q30"), out.index("Warning:"))

    def test_first_mode_switch_without_slots_file_is_clean(self):
        self.assertFalse(self.slots.exists())
        self.assertEqual(self.fleet("queue", "mode", "classic").returncode, 0)
        result = self.fleet("queue", "mode", "quiet")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "DECIDE view: quiet (was classic)\nNo open calls.")

    def test_mode_does_not_replace_config_symlink(self):
        path = Path(self.state, "decisions-ui.json")
        target = Path(self.state, "elsewhere.json")
        target.write_text("{}")
        path.symlink_to(target)
        result = self.fleet("queue", "mode", "classic")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_text(), "{}")
        self.assertFalse(self.slots.exists())

    def test_worker_role_cannot_change_mode(self):
        result = self.fleet("queue", "mode", "classic", env={"FLEET_ROLE": "worker"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("only the human", result.stderr)
        self.assertFalse(Path(self.state, "decisions-ui.json").exists())

    def test_unreadable_support_files_warn_and_keep_calls_visible(self):
        self.opened("Q10")
        self.store_rows()
        paths = {
            "roster.json": "Could not read the roster",
            "decisions-ui-state.json": "Could not read DECIDE UI state",
            "decisions-queue.json.lock": "Could not lock queue slots",
        }
        for name, warning in paths.items():
            with self.subTest(name=name):
                path = Path(self.state, name)
                backup = path.with_suffix(".previous")
                if path.exists():
                    path.rename(backup)
                path.mkdir()
                try:
                    out = self.queue()
                    self.assertEqual(self.ids(out), ["Q10"])
                    self.assertIn(warning, out)
                finally:
                    path.rmdir()
                    if backup.exists():
                        backup.rename(path)
        Path(self.state, "roster.json").write_text("[]")
        self.assertIn("Could not read the roster", self.queue())

    def test_legacy_open_call_keeps_its_existing_desk_path(self):
        Path(self.goal).write_text(json.dumps({"openForHuman": [
            {"id": "Q10", "status": "open", "question": "Legacy question"}]}))
        self.assertIn("fleet decisions desk open", self.queue())
        self.assertIn("Q10", self.run_ok([FLEET, "decisions", "desk", "open"]).stdout)


    def receipt(self, env=None):
        out = self.run_ok([FLEET, "decisions", "queue", "--receipt"], env=env).stdout
        return re.search(r"^View receipt: ([a-f0-9]+)$", out, re.M)[1]

    def subject_env(self, head="a" * 40):
        gh = Path(self.bin, "gh-unchanged")
        gh.write_text("#!/usr/bin/env python3\nimport json\n"
                      f"print(json.dumps(dict(headRefOid={head!r}, state='OPEN', reviewDecision='')))\n")
        gh.chmod(0o755)
        return {"FLEET_GH_BIN": str(gh)}

    def operator_input(self, words, shown=None, context=None, env=None, send_card=None):
        args = ["queue", "input"]
        if shown:
            args += ["--shown", shown]
        if context:
            args += ["--context", context]
        if send_card:
            args += ["--send-card", *send_card]
        return self.fleet(*args, "--", words, env={"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide", **(env or {})})

    def open_through_mcp(self, question, lane="lane-a", **args):
        result = self.mcp("decision_open", question=question, **{"from": lane}, **args)
        message = result["content"][0]["text"]
        self.assertFalse(result.get("isError"), message)
        return re.search(r"opened (Q[0-9]+)", message)[1]

    def test_inline_options_from_queue_receipt_match_the_delivered_answer(self):
        cid = self.open_through_mcp("Which tool? (a, rec) Brush (b) Roller")
        self.assertIn("b: Roller", self.queue())
        answer = self.operator_input("b", self.receipt())
        self.assertEqual(answer.returncode, 0, answer.stderr + answer.stdout)
        self.assertEqual([(line["id"], line["verbatim"]) for line in self.log_lines()], [(cid, "b: Roller")])
        self.assertIn("b: Roller", self.answers_in("lane-a")[0])

    def test_inline_options_from_ll_match_the_explicit_pick(self):
        cid = self.open_through_mcp("Which tool? (a, rec) Brush (b) Roller")
        card = json.loads(self.fleet("ll", "--json").stdout)["calls"][0]
        self.assertEqual(card["id"], cid)
        self.assertEqual(card["options"][1]["text"], "Roller")
        answer = self.fleet("pick", cid, "--version", card["pickVersion"], "b")
        self.assertEqual(answer.returncode, 0, answer.stderr + answer.stdout)
        self.assertIn("b: Roller", self.answers_in("lane-a")[0])

    def test_same_question_keeps_each_lanes_option_order(self):
        first = self.open_through_mcp("Which tool?", options=["Brush", "Roller"])
        second = self.open_through_mcp("Which tool?", lane="lane-b", options=["Roller", "Brush"])
        full = json.loads(self.fleet("ll", "--json").stdout)["calls"]
        shown = {card["id"]: card["options"][0]["text"] for card in full}
        self.assertEqual(shown, {first: "Brush", second: "Roller"})
        receipt = self.receipt()
        answer = self.operator_input("a", receipt)
        self.assertEqual(answer.returncode, 0, answer.stderr + answer.stdout)
        for lane, cid in (("lane-a", first), ("lane-b", second)):
            messages = self.answers_in(lane)
            self.assertEqual(len(messages), 1)
            self.assertIn("[answer %s] a: %s" % (cid, shown[cid]), messages[0])

    def three_calls_one_off_screen(self, **fields):
        """Issue #924: three open calls; the quiet queue shows two cards, the third is open but off screen."""
        for n, cid in enumerate(("Q41", "Q42", "Q43")):
            self.opened(cid, offset=n, **fields)
        self.store_rows()
        out = self.run_ok([FLEET, "decisions", "queue", "--receipt"]).stdout
        shown = re.search(r"^View receipt: ([a-f0-9]+)$", out, re.M)[1]
        on = self.ids(out)
        self.assertEqual(len(on), 2, out)
        off = [cid for cid in ("Q41", "Q42", "Q43") if cid not in on]
        self.assertEqual(len(off), 1, out)
        return shown, on, off[0]

    def test_numbered_pick_answers_an_open_call_that_is_off_screen(self):  # issue #924
        shown, _, off = self.three_calls_one_off_screen()
        out = self.operator_input(off + "a", shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual([(r["id"], r["verbatim"]) for r in self.log_lines()], [(off, "a: draft first")])
        self.assertEqual(self.answers_in("lane-a"), ["[answer %s] a: draft first" % off])

    def test_numbered_pick_off_screen_needs_no_receipt(self):  # issue #924
        _, _, off = self.three_calls_one_off_screen()
        out = self.operator_input(off.lower().lstrip("q") + "b")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual([(r["id"], r["verbatim"]) for r in self.log_lines()], [(off, "b: keep current")])

    def test_mixed_line_answers_the_card_on_screen_and_the_call_off_screen(self):  # issue #924
        shown, on, off = self.three_calls_one_off_screen()
        out = self.operator_input("%sb %sa" % (on[0], off), shown)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual(sorted((r["id"], r["verbatim"]) for r in self.log_lines()),
                         sorted([(on[0], "b: keep current"), (off, "a: draft first")]))
        self.assertEqual(sorted(self.answers_in("lane-a")),
                         sorted(["[answer %s] b: keep current" % on[0], "[answer %s] a: draft first" % off]))
        self.assertEqual(self.rows()[on[1]]["status"], "open")

    def test_numbered_pick_for_an_unknown_id_says_so_and_records_nothing(self):  # issue #924
        shown, on, _ = self.three_calls_one_off_screen()
        before = self.store.read_bytes()
        out = self.operator_input("%sa Q99b" % on[0], shown)
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn("no such call: Q99", out.stderr + out.stdout)
        self.assertNotIn("do not offer", out.stderr + out.stdout)
        self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual(self.log_lines(), [])
        self.assertEqual(self.answers_in("lane-a"), [])

    def test_numbered_pick_for_an_answered_off_screen_call_says_so_and_records_nothing(self):  # issue #924
        shown, on, off = self.three_calls_one_off_screen()
        first = self.fleet("pick", off, "a", env={"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"})
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        out = self.operator_input("%sa %sb" % (on[0], off), shown)
        self.assertNotEqual(out.returncode, 0, out.stdout)
        text = out.stderr + out.stdout
        self.assertIn("%s is already answered" % off, text)
        self.assertIn("a: draft first", text)
        self.assertEqual(self.rows()[on[0]]["status"], "open")
        self.assertEqual([r["id"] for r in self.log_lines()], [off])

    def test_numbered_pick_off_screen_on_a_revised_call_asks_for_its_version(self):  # issue #924
        shown, on, off = self.three_calls_one_off_screen(rev=2)
        out = self.operator_input("%sa %sb" % (on[0], off), shown)
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn("%s requires the displayed revision or pickVersion" % off, out.stderr + out.stdout)
        self.assertEqual(self.log_lines(), [])
        ok = self.operator_input(on[0] + "a", shown)
        self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
        self.assertEqual([r["id"] for r in self.log_lines()], [on[0]])

    def test_numbered_pick_off_screen_with_a_letter_it_lacks_names_the_call(self):  # issue #924
        shown, _, off = self.three_calls_one_off_screen()
        out = self.operator_input(off + "z", shown)
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn("%s has no option 'z'" % off, out.stderr + out.stdout)
        self.assertEqual(self.log_lines(), [])

    def test_batch_binds_exact_ids_and_delivers_each_option_once(self):
        self.opened("Q10", question="Proceed?", rev=2, options=["Merge the send feature"],
                    askers=["lane-a", "lane-c"])
        self.opened("Q20", question="Proceed?", rev=3, options=["Release the prepared package"], **{"from": "lane-b"})
        self.opened("Q30", options=["Delete the example record"])
        self.store_rows()
        shown = self.receipt()
        self.assertEqual(self.receipt(), shown)
        out = self.operator_input("a", shown)
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = [json.loads(line) for line in self.store.read_text().splitlines()]
        self.assertEqual([(r["id"], r["status"], r.get("answeredRev"), r.get("answer")) for r in rows],
                         [("Q10", "answered", 2, "a: Merge the send feature"),
                          ("Q20", "answered", 3, "a: Release the prepared package"), ("Q30", "open", None, None)])
        self.assertEqual([(r["id"], r["answeredRev"]) for r in self.log_lines()], [("Q10", 2), ("Q20", 3)])
        self.assertIn("[answer Q10]", self.inbox("lane-c")[0]["text"])
        self.assertIn("[answer Q20]", self.inbox("lane-b")[0]["text"])
        self.assertEqual(self.operator_input("a", shown).returncode, 4)
        self.assertEqual(len(self.log_lines()), 2)

    def test_changed_card_refuses_both_and_displays_its_new_revision(self):
        self.opened("Q10", options=["Delete the old example"])
        second = self.opened("Q20", options=["Grant authority for the pull request"])
        self.store_rows()
        shown = self.receipt()
        second.update(rev=2, question="Grant authority for the revised pull request?")
        self.store_rows()
        before = self.store.read_bytes()
        out = self.operator_input("a", shown)
        self.assertEqual(out.returncode, 4, out.stderr)
        self.assertIn("Q20  rev 2", out.stdout)
        self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual(self.log_lines(), [])
        self.assertEqual(self.operator_input("a", self.receipt()).returncode, 0)

    def test_pinned_standing_grant_keeps_current_cli_pick_provenance(self):
        head = "a" * 40
        self.opened("Q10", question="Authorize standing PR actions for example/widget#1 until stopped or closed?",
                    subject={"ref": "example/widget#1", "headSha": head, "state": "OPEN"},
                    options=[{"letter": "a", "text": "Yes, grant standing PR actions", "irreversible": True}])
        self.opened("Q20", options=["Release the prepared package"])
        self.store_rows()
        env = self.subject_env(head)
        out = self.operator_input("a", self.receipt(env), env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        grant = self.log_lines()[0]
        self.assertEqual((grant["via"], grant["frontend"], grant["kind"], grant["answeredRev"]),
                         ("quiet-queue", "cli", "pick", 1))
        self.assertIn("re-checked: unchanged", grant["subjectCheck"])
        self.assertNotIn("warning", grant)

    def test_revision_during_subject_read_refuses_at_commit(self):
        head = "a" * 40
        self.opened("Q10", subject={"ref": "example/widget#1", "headSha": head, "state": "OPEN"},
                    options=["Merge the prepared change"])
        self.opened("Q20", options=["Release the prepared package"])
        self.store_rows()
        shown = self.receipt(self.subject_env(head))
        gh = Path(self.bin, "gh-gate")
        gh.write_text("#!/usr/bin/env python3\n"
                      "import json, subprocess\n"
                      "from pathlib import Path\n"
                      "marker = Path(__file__).with_suffix('.revised')\n"
                      "if not marker.exists():\n"
                      f"    subprocess.run([{FLEET!r}, 'decisions', 'revise', 'Q20', '--options-json', "
                      "'[\"Release the prepared package\", \"Hold\"]', '--why', 'Updated context'], "
                      "check=True, capture_output=True)\n"
                      "    marker.touch()\n"
                      f"print(json.dumps(dict(headRefOid={head!r}, state='OPEN', reviewDecision='')))\n")
        gh.chmod(0o755)
        out = self.operator_input("a", shown, env={"FLEET_GH_BIN": str(gh)})
        self.assertEqual(out.returncode, 4, out.stderr)
        self.assertIn("shown calls changed", out.stdout)
        self.assertIn("Q20  rev 2", out.stdout)
        self.assertEqual(self.log_lines(), [])
        self.assertTrue(all(json.loads(line)["status"] == "open" for line in self.store.read_text().splitlines()))

    def test_clarification_background_and_reserved_routes_do_not_answer(self):
        self.opened("Q10", options=["Hold"], claims=[
            {"id": "c1", "text": "The example is reproducible", "source": "https://example.invalid/evidence"}])
        second = self.opened("Q20", options=[{"letter": "b", "text": "Retry"}])
        self.store_rows()
        shown = self.receipt()
        ambiguous = self.operator_input("a", shown)
        self.assertNotEqual(ambiguous.returncode, 0)
        self.assertIn("Which call did you mean?", ambiguous.stderr)
        for query in ("10", "10?"):
            background = self.operator_input(query)
            self.assertEqual(background.returncode, 0, background.stderr)
            self.assertIn("The example is reproducible", background.stdout)
            self.assertIn("https://example.invalid/evidence", background.stdout)
        for words in ("a", "send 42"):
            out = self.operator_input(words, shown, context="quiz")
            self.assertEqual(json.loads(out.stdout), {"route": "quiz", "text": words})
        for preview in (None, ("41", "draft-a", "shown-version")):
            self.assertIn("needs its displayed draft preview",
                          self.operator_input("send 42", shown, send_card=preview).stderr)
        send = self.operator_input("send  42", shown, send_card=("42", "draft-a", "shown-version"))
        self.assertEqual(json.loads(send.stdout), {"route": "send", "text": "send  42", "words": "send 42", "number": 42,
                                                  "label": "42", "id": "draft-a", "version": "shown-version"})
        second.update(question="Send the staged message?", options=["Approve"], sendApproval=True)
        self.store_rows()
        shown = self.receipt()
        guarded = self.operator_input("a", shown)
        self.assertIn("explicit send path", guarded.stderr)
        self.assertEqual(self.log_lines(), [])
        self.assertEqual(self.inbox("lane-a"), [])

    def test_later_clamps_to_deadline_and_existing_table_watcher_returns_it(self):
        first = self.opened("Q10", ttl="40m")
        self.opened("Q20")
        self.store_rows()
        shown = self.receipt()
        ambiguous = self.operator_input("later", shown)
        self.assertIn("Which call", ambiguous.stderr)
        postponed = self.operator_input("later Q10 until 2h", shown)
        self.assertEqual(postponed.returncode, 0, postponed.stderr)
        self.assertEqual(self.ids(self.queue()), ["Q20"])
        rows = [json.loads(line) for line in self.store.read_text().splitlines()]
        self.assertEqual(rows[0]["status"], "tabled")
        due = datetime.datetime.fromisoformat(rows[0]["table"]["trigger"]["ref"])
        self.assertLess(due, datetime.datetime.fromisoformat(first["at"].replace("Z", "+00:00")) + datetime.timedelta(minutes=40))
        # The fake tmux does not run a watcher. Simulate elapsed time in the persisted trigger,
        # then use the production one-sweep entry point against the same state.
        rows[0]["table"]["trigger"]["ref"] = self.at.isoformat()
        self.rows_to_write = rows
        self.store_rows()
        self.run_ok([FLEET, "account-dialog", "run", "--once"])
        self.assertEqual(set(self.ids(self.queue())), {"Q10", "Q20"})
        self.assertEqual(self.log_lines(), [])

    def test_shared_guard_for_all_gated_verbs(self):
        # Leave dispatch and the real permission check running. Stop at the first
        # operation after each check so successful controls cannot mutate state.
        verbs = (
            (["serve"], decisions, "load_config"),
            (["tui", "--plain"], decisions, "tui_plain"),
            (["pick", "Q10", "a"], decisions, "pick"),
            (["learn", "Q10"], decisions, "learn_this"),
            (["intake", "FYI example"], decisions, "intake"),
            (["forward"], decisions, "forward_answered"),
            (["retry", "Q10"], decisions, "retry"),
            (["snooze", "Q10"], decisions, "snooze"),
            (["refresh"], decisions, "refresh_all"),
            (["refresh", "choose", "Q10", "A"], decisions, "refresh_choose"),
            (["refresh", "confirm", "Q10"], decisions, "refresh_confirm"),
            (["queue", "--receipt"], queue, "show"),
            (["queue", "mode", "toggle"], queue, "queue_lock"),
            (["queue", "input", "--", "a"], queue, "answer"),
        )
        actors = (("", "", True), ("lane-a", "", False), ("DECIDE", "", False),
                  ("lane-a", "worker", False), ("lane-a", "decide", False), ("DECIDE", "decide", True))
        for argv, module, operation in verbs:
            for name, role, allowed in actors:
                with self.subTest(verb=argv, name=name, role=role):
                    stderr = io.StringIO()
                    with patch.dict(os.environ, FLEET_NAME=name, FLEET_ROLE=role, FLEET_DECIDE="DECIDE"), \
                            patch.object(module, operation, side_effect=ValueError("reached operation")) as invoked, \
                            redirect_stderr(stderr), redirect_stdout(io.StringIO()):
                        rc = decisions.main(["decisions", *argv])
                    self.assertEqual(invoked.call_count, int(allowed))
                    self.assertEqual(rc, 1 if allowed else 4)
                    self.assertIn("reached operation" if allowed else "only the human (or DECIDE)", stderr.getvalue())

    def test_explicit_pick_relays_to_asker_joined_before_mark(self):
        self.opened("Q10", options=["Keep the local setting"])
        self.store_rows()
        mark = decisions.mark_checked_pick

        def join_before_mark(card, *args, **kwargs):
            decisions.mesh.update_decision(card["id"], lambda row: row.update(askers=["lane-a", "lane-c"]))
            return mark(card, *args, **kwargs)

        with patch.object(decisions, "mark_checked_pick", side_effect=join_before_mark):
            decisions.pick("Q10", option="a")
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q10] a: Keep the local setting"])
        self.assertEqual(self.answers_in("lane-c"), ["[answer Q10] a: Keep the local setting"])

    def test_queue_lists_each_asker_and_distinguishes_pinned_subjects(self):
        self.opened("Q10", question="Proceed?", askers=["lane-a", "lane-b", "lane-c"],
                    subject={"ref": "example/widget#1"})
        self.opened("Q20", question="Proceed?", subject={"ref": "example/widget#2"})
        self.store_rows()
        out = self.queue(env=self.subject_env())
        self.assertEqual(self.ids(out), ["Q10", "Q20"])
        self.assertIn("Asked by lane-a, lane-b, lane-c", out)
        cards, _ = decisions.open_cards()
        self.assertEqual({card["subject"]["ref"] for card in cards}, {"example/widget#1", "example/widget#2"})

    def test_fact_change_hides_quiet_card_and_marks_the_full_card(self):
        self.opened("Q10", claims=[{"id": "c1", "text": "Review the pinned facts.",
                                    "refs": ["example/widget#1"]}])
        self.opened("Q20")
        self.store_rows()
        ledger = Path(decisions._stale_paths()["stale"])
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps({"id": "Q10", "at": decisions.mesh.now(), "claim": "c1",
                                      "ref": "example/widget#1", "type": "pr-updated"}) + "\n")
        out = self.queue()
        self.assertEqual(self.ids(out), ["Q20"])
        self.assertIn("1 more open (1 stale)", out)
        card = decisions.find_open("Q10")
        self.assertTrue(card["factsChanged"])
        self.assertIn("This call is out of date", "\n".join(decisions.Tui.render_card(None, card, True)))
        with self.assertRaisesRegex(ValueError, "changed facts"):
            decisions.pick("Q10", option="b", version=card["pickVersion"])
        self.assertEqual(self.log_lines(), [])

    def test_clarified_letter_only_answers_the_selected_call(self):
        self.opened("Q10", options=["Hold"])
        self.opened("Q20", options=[{"letter": "b", "text": "Retry"}])
        self.store_rows()
        shown = self.receipt()
        self.assertIn("Which call did you mean?", self.operator_input("a", shown).stderr)
        selected = self.operator_input("Q10a", shown)
        self.assertEqual(selected.returncode, 0, selected.stderr)
        self.assertEqual([(line["id"], line["verbatim"]) for line in self.log_lines()], [("Q10", "a: Hold")])
        self.assertEqual(decisions.mesh.get_decision("Q20")["status"], "open")

    def test_overtaken_delivers_to_members_from_committed_row(self):
        self.opened("Q10")
        self.store_rows()
        update = decisions.mesh.update_decision

        def join_before_close(cid, fn):
            update(cid, lambda row: row.update(askers=["lane-a", "lane-c"]))
            return update(cid, fn)

        with patch.object(decisions.mesh, "update_decision", side_effect=join_before_close):
            decisions.overtaken("Q10", "The change already landed elsewhere")
        self.assertTrue(any("overtaken Q10" in item["text"] for item in self.inbox("lane-c")))
        self.assertEqual(self.log_lines(), [])

    def test_revision_notifies_original_and_joined_askers_of_current_calls(self):
        self.opened("Q10", askers=["lane-a", "lane-c"])
        self.store_rows()
        decisions.revise("Q10", options=["Keep current settings"], why="New example", by=decisions.mesh.desk_name())
        self.assertTrue(any("revised Q10 rev 2" in item["text"] for item in self.inbox("lane-a")))
        split = next((row for row in decisions.mesh.decisions() if row.get("splitFrom") == "Q10"), None)
        notice = "split from Q10" if split else "revised Q10 rev 2"
        self.assertTrue(any(notice in item["text"] for item in self.inbox("lane-c")))
        if split:
            self.assertEqual(decisions.decision_askers(split), ["lane-c"])
            self.assertEqual(split["question"], "Choose for Q10")

    def test_live_recheck_only_checks_calls_about_to_be_shown(self):
        first = self.opened("Q10", subject={"ref": "example/widget#1"})
        self.opened("Q20", subject={"ref": "example/widget#2"})
        self.opened("Q30", subject={"ref": "example/widget#3"})
        self.store_rows()

        def recheck(row):
            if row["id"] == "Q10" and row.get("rev", 1) == 1:
                return {"state": "stale", "reasons": ["facts-changed"]}
            return {"state": "fresh", "reasons": []}

        def shown():
            output = io.StringIO()
            with redirect_stdout(output):
                queue.show(width=80, receipt=True)
            return output.getvalue()

        with patch.object(queue.mesh, "decision_recheck", side_effect=recheck, create=True) as check:
            out = shown()
            self.assertEqual(re.findall(r"^(Q\d+)  rev ", out, re.M), ["Q20"])
            self.assertIn("Q10 is out of date", out)
            self.assertEqual([call.args[0]["id"] for call in check.call_args_list], ["Q10", "Q20"])
            receipt = re.search(r"^View receipt: ([a-f0-9]+)$", out, re.M)[1]
            self.assertEqual([row["id"] for row, _ in queue.choices_for(receipt, "a")], ["Q20"])
            self.assertEqual(set(self.ids(shown())), {"Q20", "Q30"})
            first["rev"] = 2
            self.rows_to_write[-1]["status"] = "answered"
            self.store_rows()
            self.assertEqual(set(self.ids(shown())), {"Q10", "Q20"})

    def test_unavailable_pin_can_return_without_a_revision(self):
        self.opened("Q10", subject={"ref": "example/widget#1"})
        self.store_rows()
        results = [{"state": "stale", "subjectCheck": "unavailable", "reasons": ["subject-unavailable"]},
                   {"state": "fresh", "subjectCheck": "unchanged", "reasons": []}]
        with patch.object(queue.mesh, "decision_recheck", side_effect=results, create=True):
            first, second = io.StringIO(), io.StringIO()
            with redirect_stdout(first):
                queue.show(width=80, receipt=True)
            with redirect_stdout(second):
                queue.show(width=80, receipt=True)
        self.assertIn("could not be rechecked", first.getvalue())
        self.assertNotIn("View receipt", first.getvalue())
        self.assertIn("Q10  rev 1", second.getvalue())
        self.assertIn("View receipt", second.getvalue())

    def test_legacy_retry_delivers_to_missing_asker_without_repeating_a_written_answer(self):
        self.opened("Q10", options=["Keep current settings"])
        self.store_rows()
        decisions.pick("Q10", option="a")
        def as_legacy(row):
            row.pop("answerDelivery", None)
            row["askers"] = ["lane-a", "lane-c"]
        decisions.mesh.update_decision("Q10", as_legacy)
        decisions.retry("Q10")
        decisions.retry("Q10")
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q10] a: Keep current settings"])
        self.assertEqual(self.answers_in("lane-c"), ["[answer Q10] a: Keep current settings"])

    def test_explicit_pick_refuses_refresh_after_version_check(self):
        self.opened("Q10", options=["Apply local setting"])
        self.store_rows()
        shown = decisions.find_open("Q10")
        mark = decisions.mark_checked_pick

        def refresh_before_mark(card, *args, **kwargs):
            decisions.mesh.update_decision(card["id"], lambda row: row.update(refreshedAt=decisions.mesh.now()))
            return mark(card, *args, **kwargs)

        with patch.object(decisions, "mark_checked_pick", side_effect=refresh_before_mark):
            with self.assertRaises(decisions.PickChanged) as refused:
                decisions.pick("Q10", option="a", version=shown["pickVersion"])
        current = refused.exception.card
        self.assertEqual(current["rev"], shown["rev"])
        self.assertNotEqual(current["pickVersion"], shown["pickVersion"])
        self.assertEqual(self.log_lines(), [])
        self.assertEqual(self.answers_in("lane-a"), [])

    def test_tui_answers_displayed_card_even_if_store_revision_changes(self):
        self.opened("Q10", options=["Apply local setting"])
        self.store_rows()
        tui = decisions.Tui(io.StringIO())
        tui.screen()
        decisions.mesh.update_decision("Q10", lambda row: row.update(rev=2, options=["Change local setting"]))
        result = "\n".join(tui.do("a"))
        self.assertIn("Q10 changed", result)
        self.assertIn("Change local setting", result)
        self.assertEqual(self.log_lines(), [])

    def test_irreversible_explicit_pick_requires_version(self):
        self.opened("Q10", options=["Merge example/widget#1"])
        self.store_rows()
        with self.assertRaisesRegex(ValueError, "requires the displayed pickVersion"):
            decisions.pick("Q10", option="a", rev=1)
        self.assertEqual(self.log_lines(), [])

    def test_mode_toggle_preserves_other_settings_and_invalidates_old_receipt(self):
        self.opened("Q10")
        self.store_rows()
        shown = self.receipt()
        config = Path(self.state, "decisions-ui.json")
        config.write_text('{"notify": false}')
        self.assertIn("Classic DECIDE view", self.run_ok([FLEET, "decisions", "queue", "mode", "toggle"]).stdout)
        self.assertNotEqual(self.operator_input("a", shown).returncode, 0)
        self.assertIn("Q10", self.run_ok([FLEET, "decisions", "queue", "mode", "toggle"]).stdout)
        self.assertEqual(json.loads(config.read_text()), {"notify": False, "quietQueue": True})
        self.assertEqual(self.operator_input("a", shown).returncode, 4)
        self.assertEqual(self.log_lines(), [])

    def test_review_explicit_revision_required_and_mismatch_refused(self):
        from test.test_decisions import MESH

        self.opened("Q12", rev=2, question="Apply the updated settings?", options=["Yes", "No"])
        self.store_rows()
        desk = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])
        p = self.fleet("desk", "take", "Q12", env=desk)
        self.assertEqual(p.returncode, 0, p.stderr)
        for label, command in (
            ("pick", [FLEET, "decisions", "pick", "Q12", "a"]),
            ("desk check", [FLEET, "decisions", "desk", "check", "Q12", "a"]),
            ("desk answer", [FLEET, "decisions", "desk", "answer", "Q12", "a"]),
            ("mesh mark", [sys.executable, MESH, "decision", "mark", "Q12", "a"]),
        ):
            with self.subTest(path=label):
                self.store_rows()
                denied = self.sh(command, env=desk)
                self.assertNotEqual(denied.returncode, 0, denied.stdout)
                self.assertIn("displayed", denied.stderr + denied.stdout)
                self.assertEqual(self.answers_in("lane-a"), [])
        self.store_rows()
        with patch.dict(os.environ, desk):
            for rev in (None, 1):
                args = dict(id="Q12", answer="a")
                if rev is not None:
                    args["rev"] = rev
                denied = decisions.mesh.call_tool("decision_answer", args)
                self.assertTrue(denied["isError"], denied)
                self.assertEqual(self.answers_in("lane-a"), [])
            allowed = decisions.mesh.call_tool("decision_answer", dict(id="Q12", answer="a", rev=2))
        self.assertFalse(allowed["isError"], allowed)
        self.assertEqual(self.log_lines()[0]["answeredRev"], 2)

    def test_review_refresh_invalidates_token_in_cli_mesh_and_mcp(self):
        from test.test_decisions import MESH

        row = self.opened("Q12", options=["Keep settings"], subject={"ref": "example/widget#1",
                                                                   "headSha": "a" * 40})
        self.store_rows()
        displayed = decisions.find_open("Q12")["pickVersion"]
        row["refreshedAt"] = row["at"]
        self.store_rows()
        for path in (
            [FLEET, "decisions", "pick", "Q12", "--version", displayed, "a"],
            [sys.executable, MESH, "decision", "mark", "Q12", "a", "--version", displayed],
        ):
            denied = self.sh(path)
            self.assertNotEqual(denied.returncode, 0, denied.stdout)
            self.assertIn("changed", denied.stderr + denied.stdout)
        for proof in ({"rev": 1}, {"version": displayed}):
            denied = decisions.mesh.call_tool("decision_answer", dict(id="Q12", answer="a", **proof))
            self.assertTrue(denied["isError"], denied)
            self.assertEqual(self.answers_in("lane-a"), [])
        current = json.loads(self.fleet("ll", "--json").stdout)["calls"][0]["pickVersion"]
        self.assertNotEqual(current, displayed)
        self.assertIn(current, self.fleet("ll").stdout)
        self.assertIn(current, self.queue(env=self.subject_env()))
        with patch.dict(os.environ, self.subject_env()):
            allowed = decisions.mesh.call_tool("decision_answer", dict(id="Q12", answer="a", version=current))
        self.assertFalse(allowed["isError"], allowed)
        self.assertEqual(self.log_lines()[0]["shownVersion"], current)

    def test_review_numbered_letters_use_the_same_receipt(self):
        first = self.opened("Q1")
        self.opened("Q2", **{"from": "lane-b"})
        self.store_rows()
        receipt = self.receipt()
        first["rev"] = 2
        self.store_rows()
        for words in ("Q1a", "1a", "1a2b"):
            refused = self.operator_input(words, receipt)
            self.assertEqual(refused.returncode, 4, (words, refused.stdout, refused.stderr))
            self.assertIn("changed", refused.stdout)
        self.assertEqual(self.log_lines(), [])
        fresh = self.operator_input("1a2b", self.receipt())
        self.assertEqual(fresh.returncode, 0, fresh.stdout + fresh.stderr)
        self.assertEqual([(line["id"], line["verbatim"][:2]) for line in self.log_lines()],
                         [("Q1", "a:"), ("Q2", "b:")])

    def test_review_cut_off_call_refuses_both_answers(self):
        self.opened("Q10")
        self.opened("Q20", question="The actual question " * 30, options=["Confirm " * 20] * 7,
                    **{"from": "lane-b"})
        self.store_rows()
        size = {"LINES": "9", "COLUMNS": "60"}
        displayed = self.fleet("queue", "--receipt", env=size).stdout
        self.assertIn("Type Q20 for full options", displayed)
        shown = re.search(r"View receipt: (\w+)", displayed)[1]
        refused = self.operator_input("a", shown, env=size)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("in full", refused.stderr)
        self.assertEqual(self.log_lines(), [])
        self.assertEqual(self.answers_in("lane-a"), [])

    def picked_then_old_desk_file(self):
        """A call picked at the desk, then the desk file from before the pick put back."""
        self.opened("Q10", options=["Yes", "No"])
        self.store_rows()
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])
        self.run_ok([FLEET, "decisions", "desk", "add", "Q10", "lane-a", "Choose for Q10", "lane-a"])
        open_goal = Path(self.goal).read_bytes()
        version = json.loads(self.fleet("ll", "--json").stdout)["calls"][0]["pickVersion"]
        picked = self.fleet("pick", "Q10", "--version", version, "b")
        self.assertEqual(picked.returncode, 0, picked.stderr + picked.stdout)
        old = self.rows()["Q10"]
        self.assertEqual(old["shownVersion"], version)
        self.assertEqual(self.log_lines()[-1]["shownVersion"], version)
        # Reproduce a desk mirror that missed the store's answered transition.
        Path(self.goal).write_bytes(open_goal)
        return old

    def test_doctor_closes_a_stale_desk_copy_with_its_logged_answer(self):
        old = self.picked_then_old_desk_file()
        logged = self.log_lines()
        repaired = self.fleet("doctor", "--apply")
        self.assertEqual(repaired.returncode, 0, repaired.stderr + repaired.stdout)
        self.assertIn("stale Q10 closed on the desk with its logged answer", repaired.stdout)
        self.assertEqual(self.rows()["Q10"], old)
        self.assertEqual(self.log_lines(), logged)
        with open(self.goal) as f:
            goal = json.load(f)
        items = goal.get("openCalls") or goal.get("openForHuman")
        self.assertEqual([(i["status"], i["answer"]) for i in items if i["id"] == "Q10"],
                         [("answered", "b: No")])

    def test_doctor_reopen_clears_proof_before_a_pick_without_version(self):
        old = self.picked_then_old_desk_file()
        # With no answer in the log the call really reopens.
        Path(decisions.mesh.decisions_log_path()).write_text("")
        repaired = self.fleet("doctor", "--apply")
        self.assertEqual(repaired.returncode, 0, repaired.stderr + repaired.stdout)
        self.assertIn("stale Q10 reopened", repaired.stdout)
        reopened = self.rows()["Q10"]
        self.assertEqual(reopened["earlierAnswers"][0]["answer"], "b: No")
        self.assertEqual(reopened["earlierAnswers"][0]["answeredAt"], old["answeredAt"])
        fields = ("shownVersion", "subjectCheck", "answerDelivery", "via", "answerFrontend", "answerKind", "answeredRev")
        yes = self.fleet("pick", "Q10", "a")
        self.assertEqual(yes.returncode, 0, yes.stderr + yes.stdout)
        self.assertEqual(self.rows()["Q10"]["answer"], "a: Yes")
        self.assertEqual(self.log_lines()[-1]["verbatim"], "a: Yes")
        self.assertNotIn("shownVersion", self.rows()["Q10"])
        self.assertNotIn("shownVersion", self.log_lines()[-1])
        self.assertTrue(set(fields).isdisjoint(reopened))

    def test_pick_without_version_does_not_inherit_old_open_row_proof(self):
        self.opened("Q10", options=["Yes", "No"], shownVersion="4" * 32, subjectCheck="old check")
        self.store_rows()
        picked = self.fleet("pick", "Q10", "a")
        self.assertEqual(picked.returncode, 0, picked.stderr + picked.stdout)
        for record in (self.rows()["Q10"], self.log_lines()[-1]):
            self.assertNotIn("shownVersion", record)
            self.assertNotIn("subjectCheck", record)

    def test_pending_notice_removal_does_not_invalidate_a_shown_answer(self):
        for route in ("pick", "queue"):
            with self.subTest(route=route):
                self.rows_to_write = []
                row = self.opened("Q10", pendingNotices=[{"text": "fixture notice"}])
                self.store_rows()
                version = json.loads(self.fleet("ll", "--json").stdout)["calls"][0]["pickVersion"]
                shown = self.receipt()
                row.pop("pendingNotices")
                self.store_rows()
                if route == "pick":
                    result = self.fleet("pick", "Q10", "--version", version, "b")
                else:
                    result = self.operator_input("Q10b", shown)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(self.rows()["Q10"]["shownVersion"], version)

    def test_join_does_not_invalidate_a_shown_answer(self):
        row = self.opened("Q10", laneCall=True, **{"from": "lane-a"})
        self.store_rows()
        shown = self.receipt()
        row["askers"] = ["lane-a", "lane-b"]
        self.store_rows()
        result = self.operator_input("Q10b", shown)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for lane in ("lane-a", "lane-b"):
            self.assertEqual(len(self.answers_in(lane)), 1)

    def test_review_clipped_card_background_gives_a_working_pick(self):
        question = "Which plan? " + "Read all the details before deciding. " * 20
        self.opened("Q10", question=question, options=["First option", "Second option"])
        self.store_rows()
        size = {"LINES": "9", "COLUMNS": "60"}
        shown = self.receipt(env=size)
        refused = self.operator_input("Q10b", shown, env=size)
        self.assertIn("versioned pick command shown there", refused.stderr)
        self.assertEqual(self.log_lines(), [])
        full = self.operator_input("Q10", shown, env=size)
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertIn("b: Second option", full.stdout)
        command = re.search(r"fleet decisions pick Q10 --version ([0-9a-f]{32}) LETTER", full.stdout)
        self.assertIsNotNone(command, full.stdout)
        picked = self.fleet("pick", "Q10", "--version", command[1], "b")
        self.assertEqual(picked.returncode, 0, picked.stderr)
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q10] b: Second option"])

    def _ordinary_question(self, question):
        row = self.opened("Q10", options=["Approve", "Decline"])
        mesh_script = str(Path(ROOT, "lib/fleet_mesh.py"))
        outbox = Path(self.state, "outbox")
        outbox.mkdir()
        approvals = outbox / "approvals.jsonl"
        approvals.write_text("")
        for route in ("queue", "letter", "text", "mark", "mcp"):
            with self.subTest(question=question, route=route):
                row["question"] = question
                self.store_rows()
                version = decisions.mesh.decision_version(row)
                if route == "mcp":
                    result = self.mcp("decision_answer", caller={}, id="Q10", answer="a", version=version)
                    self.assertFalse(result.get("isError"), result)
                else:
                    if route == "queue":
                        result = self.operator_input("Q10a", self.receipt())
                    elif route == "letter":
                        result = self.fleet("pick", "Q10", "--version", version, "a")
                    elif route == "text":
                        result = self.fleet("pick", "Q10", "--version", version, "--text", "Approve")
                    else:
                        result = self.sh([sys.executable, mesh_script, "decision", "mark", "Q10", "a",
                                          "--version", version])
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(self.rows()["Q10"]["status"], "answered")

        self.assertEqual(list(outbox.iterdir()), [approvals])
        self.assertEqual(approvals.read_text(), "")

    def test_review_ordinary_post_reply_on_a_repo_issue_can_be_answered(self):
        self._ordinary_question('Post this reply on example/widget#12?')

    def test_review_ordinary_api_status_code_can_be_answered(self):
        self._ordinary_question('Should the API respond with 404 or 410?')

    def test_review_ordinary_email_validator_can_be_answered(self):
        self._ordinary_question('Should the email validator accept plus signs?')

    def test_review_ordinary_retry_sending_webhooks_can_be_answered(self):
        self._ordinary_question('Retry sending webhooks?')

    def test_review_ordinary_reply_to_a_repo_issue_can_be_answered(self):
        self._ordinary_question('Reply to Acme/widget#12?')

    def test_review_ordinary_reply_to_a_bare_issue_number_can_be_answered(self):
        self._ordinary_question('Reply to #12?')

    def test_review_ordinary_reply_to_a_person_on_a_repo_issue_can_be_answered(self):
        self._ordinary_question('Reply to Dana on example/widget#12?')

    def test_review_ordinary_send_the_chat_message_can_be_answered(self):
        self._ordinary_question('OK to send the chat message?')

    def test_review_ordinary_error_message_format_can_be_answered(self):
        self._ordinary_question('Which error message format do we use?')

    def _send_marker_guarded(self, marker):
        row = self.opened("Q12", question="Proceed?", options=["Approve", "Decline"])
        mesh_script = str(Path(ROOT, "lib/fleet_mesh.py"))
        # Issue #597: only the send markers count; who opened the call does not (OUTBOX as sender is covered in
        # test_decide_send_calls).
        row.update(marker)
        self.store_rows()
        version = decisions.mesh.decision_version(row)
        Path(self.goal).write_text(json.dumps({"openCalls": [row]}))
        for result in (
            self.operator_input("Q12a", self.receipt()),
            self.fleet("pick", "Q12", "--version", version, "a"),
            self.fleet("pick", "Q12", "--version", version, "--text", "Approve"),
            self.fleet("desk", "check", "Q12", "a", "--version", version),
            self.fleet("desk", "answer", "Q12", "a", "--version", version),
            self.sh([sys.executable, mesh_script, "decision", "mark", "Q12", "a", "--version", version]),
        ):
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("In DECIDE, type send NUMBER", result.stderr)
        result = self.mcp("decision_answer", caller={}, id="Q12", answer="a", version=version)
        self.assertTrue(result["isError"], result)
        self.assertIn("In DECIDE, type send NUMBER", result["content"][0]["text"])
        self.assertEqual(self.rows()["Q12"]["status"], "open")
        self.assertEqual(self.log_lines(), [])

    def test_review_structured_send_calls_are_guarded_with_send_approval_true(self):
        self._send_marker_guarded({"sendApproval": True})

    def test_review_structured_send_calls_are_guarded_with_a_damaged_send_approval(self):
        self._send_marker_guarded({"sendApproval": "damaged"})

    def test_review_structured_send_calls_are_guarded_with_an_outbox_draft_id(self):
        self._send_marker_guarded({"outboxDraftId": "draft-example"})

    def test_review_send_markers_are_written_when_opened(self):
        for fields in ({"sendApproval": True}, {"outboxDraftId": "draft-example"}):
            with self.subTest(fields=fields), patch.object(decisions.mesh, "deliver", return_value="delivered"):
                opened = decisions.mesh.t_decision_open(dict(question="Do we have the go-ahead?",
                                                             options=["Yes"], **fields, **{"from": "lane-a"}))
                cid = opened.split()[1].rstrip(";")
                row = decisions.mesh.get_decision(cid)
                self.assertIs(row.get("sendApproval"), True)
                if "outboxDraftId" in fields:
                    self.assertEqual(row["outboxDraftId"], fields["outboxDraftId"])
                denied = self.fleet("pick", cid, "a")
                self.assertIn("In DECIDE, type send NUMBER", denied.stderr)
                self.assertEqual(self.log_lines(), [])

    def _changed_claim_setup(self):
        stale = decisions.stale
        ref = "example/widget#1"
        row = self.opened("Q10", claims=[{"id": "c1", "text": "Relevant change", "refs": [ref]}])
        ledger = Path(self.state, "watch", "stale.jsonl")
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])
        goal = json.loads(Path(self.goal).read_text())
        mesh_script = str(Path(ROOT, "lib/fleet_mesh.py"))
        return stale, ref, row, ledger, goal, mesh_script

    def _changed_claim_refuses(self, route):
        stale, ref, row, ledger, goal, mesh_script = self._changed_claim_setup()
        ledger.unlink(missing_ok=True)
        self.store_rows()
        Path(self.goal).write_text(json.dumps(dict(goal, openCalls=[row])))
        previous_answers = self.answers_in("lane-a")
        previous_log = self.log_lines()
        receipt = self.receipt()
        version = decisions.mesh.decision_version(row)
        now = stale.utcnow()
        event = {"ref": ref, "eid": "changed", "type": "pr.review", "at": stale.iso(now)}
        self.assertEqual(len(stale.new_stale(str(ledger), stale.match([row], [event], now), now)), 1)
        if route == "mcp":
            result = self.mcp("decision_answer", caller={}, id="Q10", answer="a", version=version)
            self.assertTrue(result["isError"], result)
            self.assertIn("changed facts", result["content"][0]["text"])
        else:
            if route == "mark":
                result = self.sh([sys.executable, mesh_script, "decision", "mark", "Q10",
                                  "a", "--version", version])
            elif route == "desk":
                result = self.fleet("desk", "answer", "Q10", "a", "--version", version)
            elif route == "queue":
                result = self.operator_input("Q10a", receipt)
            else:
                option = ("a",) if route == "pick" else ("--text", "keep it")
                result = self.fleet("pick", "Q10", "--version", version, *option)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("changed", result.stdout + result.stderr)
        self.assertEqual(self.rows()["Q10"]["status"], "open")
        self.assertEqual(self.answers_in("lane-a"), previous_answers)
        self.assertEqual(self.log_lines(), previous_log)
        return stale, ref, row, ledger, goal, mesh_script

    def test_changed_claim_refuses_the_mcp_answer_route(self):
        self._changed_claim_refuses("mcp")

    def test_changed_claim_refuses_the_decision_mark_route(self):
        self._changed_claim_refuses("mark")

    def test_changed_claim_refuses_the_desk_answer_route(self):
        self._changed_claim_refuses("desk")

    def test_changed_claim_refuses_the_letter_pick_route(self):
        self._changed_claim_refuses("pick")

    def test_changed_claim_refuses_the_text_pick_route(self):
        self._changed_claim_refuses("text")

    def test_changed_claim_refuses_the_queue_input_route(self):
        self._changed_claim_refuses("queue")

    def test_changed_claim_still_allows_closing_elsewhere_or_overtaken(self):
        # The tail of the old all-routes test: it ran after a refused route, with the changed-claim ledger entry in place.
        # Reproduce that state with the last route (queue), then close the call both ways.
        _, _, _, _, _, mesh_script = self._changed_claim_refuses("queue")
        result = self.sh([sys.executable, mesh_script, "decision", "mark", "Q10", "already handled",
                          "answered-elsewhere"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rows()["Q10"]["status"], "answered-elsewhere")
        self.store_rows()
        result = self.fleet("overtaken", "Q10", "--reason", "The premise changed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.rows()["Q10"]["status"], "overtaken")

    def test_legacy_desk_only_answer_checks_changed_facts(self):
        stale = decisions.stale
        ref = "example/widget#1"
        row = self.opened("Q10", claims=[{"id": "c1", "text": "Relevant change", "refs": [ref]}])
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])
        goal = json.loads(Path(self.goal).read_text())
        Path(self.goal).write_text(json.dumps(dict(goal, openCalls=[row])))
        ledger = Path(self.state, "watch", "stale.jsonl")
        now = stale.utcnow()
        event = {"ref": ref, "eid": "changed", "type": "pr.review", "at": stale.iso(now)}
        self.assertEqual(len(stale.new_stale(str(ledger), stale.match([row], [event], now), now)), 1)
        result = self.fleet("desk", "answer", "Q10", "a")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("changed facts", result.stderr)
        self.assertEqual(self.log_lines(), [])
        ledger.unlink()
        result = self.fleet("desk", "answer", "Q10", "a")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_outbox_ordinary_questions_use_explicit_false(self):
        self.roster["OUTBOX"] = {"role": "outbox"}
        self.write_roster()
        outbox = Path(self.state, "outbox")
        outbox.mkdir()
        approvals = outbox / "approvals.jsonl"
        approvals.write_text("")
        # Issue #597: an OUTBOX question with no marker is an ordinary call too; only a send marker needs send NUMBER.
        for fields, allowed in (({"sendApproval": False}, True), ({}, True),
                                ({"sendApproval": True}, False),
                                ({"sendApproval": False, "outboxDraftId": "D12"}, False)):
            with self.subTest(fields=fields):
                opened = self.mcp("decision_open", caller={"FLEET_NAME": "OUTBOX", "FLEET_ROLE": "outbox"},
                                  question="Which wording for D12?", options=["Short", "Detailed"], **fields)
                self.assertFalse(opened["isError"], opened)
                cid = re.search(r"opened (Q\d+)", opened["content"][0]["text"])[1]
                row = self.rows()[cid]
                if allowed:
                    self.assertIs(row.get("sendApproval", False), False)
                picked = self.fleet("pick", cid, "a")
                self.assertEqual(picked.returncode == 0, allowed, picked.stderr)
        opened = self.fleet("ask", "Which recipient?", "--source", "OUTBOX", "--send-approval", "false",
                            "--options", "Team,Owner")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        cid = re.search(r"opened (Q\d+)", opened.stdout)[1]
        self.assertIs(self.rows()[cid]["sendApproval"], False)
        self.assertFalse(self.mcp("decision_answer", caller={}, id=cid, answer="a")["isError"])
        self.assertEqual(list(outbox.iterdir()), [approvals])
        self.assertEqual(approvals.read_text(), "")

    def test_marked_send_can_be_declined_without_approving_a_draft(self):
        self.opened("Q10", sendApproval=True, outboxDraftId="D12")
        self.store_rows()
        result = self.fleet("pick", "Q10", "--refuse", "Leave it staged")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.rows()["Q10"]["answerKind"], "refuse")
        self.assertEqual(self.answers_in("lane-a"), ["[answer Q10] (refused) Leave it staged"])
        self.assertFalse(Path(self.state, "outbox").exists())

    def test_watch_delayed_events_use_source_time_through_pick(self):
        stale = decisions.stale
        ref = "example/widget#1"
        row = self.opened("Q10", claims=[{"id": "c1", "text": "Relevant change", "refs": [ref]}])
        row["factsRefreshedAt"] = row["refreshedAt"] = stale.iso(self.at + datetime.timedelta(minutes=5))
        ledger = Path(self.state, "watch", "stale.jsonl")
        old = {"eid": "old", "ref": ref, "type": "pr-updated",
               "at": stale.iso(self.at + datetime.timedelta(minutes=1))}
        current = dict(old, eid="current", at=stale.iso(self.at + datetime.timedelta(minutes=6)))
        before_open = dict(old, eid="preopen", at=stale.iso(self.at - datetime.timedelta(minutes=1)))
        self.assertEqual(stale.match([row], [before_open]), [])
        unknown = dict(old, eid="unknown", at="invalid")
        untimed = dict(old, eid="untimed", at=None)
        for events, answerable in (([old], True), ([current, old], False), ([old, current], False),
                                   ([unknown], False), ([untimed], False)):
            with self.subTest(events=events):
                self.store_rows()
                ledger.unlink(missing_ok=True)
                received = stale.utcnow()
                for event in events:
                    hits = stale.match([row], [event], received)
                    self.assertEqual(len(stale.new_stale(str(ledger), hits, received)), 1)
                with ledger.open("a") as stream:
                    stream.write(json.dumps({"id": "Q10", "claim": [], "ref": ref, "at": stale.iso(stale.utcnow())}) + "\n")
                expected_at = events[0]["at"] if events[0] in (old, current) else stale.iso(received)
                self.assertEqual(stale.read_jsonl(ledger)[0]["eventAt"], expected_at)
                self.assertEqual("Q10" in self.ids(self.queue()), answerable)
                picked = self.fleet("pick", "Q10", "b")
                self.assertEqual(picked.returncode == 0, answerable, picked.stderr + picked.stdout)
                self.assertEqual(self.rows()["Q10"]["status"], "answered" if answerable else "open")

    def test_review_delivery_failure_does_not_lose_another_answer(self):
        self.opened("Q10")
        self.opened("Q20", **{"from": "lane-b"})
        self.store_rows()
        shown = self.receipt()
        deliver = decisions.mesh.deliver

        def break_first(frm, to, text, **kwargs):
            if to == "lane-a":
                raise OSError("synthetic transport failure")
            return deliver(frm, to, text, **kwargs)

        with patch.object(decisions.mesh, "deliver", side_effect=break_first):
            with redirect_stdout(io.StringIO()):
                queue.answer("a", shown)
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        self.assertEqual(self.answers_in("lane-a"), [])
        self.assertEqual(len(self.log_lines()), 2)
        self.assertFalse(decisions.mesh.get_decision("Q10")["answerDelivery"]["lanes"]["lane-a"]["inbox"])
        decisions.retry("Q10")
        decisions.retry("Q10")
        self.assertEqual(len(self.answers_in("lane-a")), 1)
        self.assertEqual(len(self.log_lines()), 2)

    def test_review_restart_recovers_answers_committed_before_any_relay(self):
        self.opened("Q10")
        self.opened("Q20", **{"from": "lane-b"})
        self.store_rows()
        shown = self.receipt()
        with patch.object(decisions, "relay_pick", side_effect=SystemExit(106)):
            with self.assertRaises(SystemExit):
                queue.answer("a", shown)
        self.assertEqual(self.log_lines(), [])
        self.assertTrue(all(row["status"] == "answered" for row in decisions.mesh.decisions()))
        self.assertEqual(self.fleet("retry", "Q10").returncode, 0)
        self.assertEqual(self.fleet("queue", "--receipt").returncode, 0)
        self.assertEqual(self.fleet("queue", "--receipt").returncode, 0)
        self.assertEqual(len(self.answers_in("lane-a")), 1)
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        lines = self.log_lines()
        self.assertEqual({line["id"] for line in lines}, {"Q10", "Q20"})
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertEqual(line["frontend"], "cli")
            self.assertEqual(line["shownVersion"], decisions.mesh.get_decision(line["id"])["shownVersion"])

    def test_review_popup_can_pick_letters_that_are_tui_commands(self):
        for letter in "efsx":
            with self.subTest(letter=letter):
                self.rows_to_write.clear()
                self.opened("Q10", options=[{"letter": letter, "text": "Use the local setting"}])
                self.store_rows()
                output = io.StringIO()
                native = decisions.subprocess.run

                def choose(argv, **kwargs):
                    if argv[0] == "gum":
                        return subprocess.CompletedProcess(argv, 0, stdout=letter + ": Use the local setting")
                    return native(argv, **kwargs)

                with patch.object(decisions.subprocess, "run", side_effect=choose), redirect_stdout(output):
                    result = decisions.tui_gum_one()
                self.assertEqual(result, 0, output.getvalue())
                self.assertEqual(decisions.mesh.get_decision("Q10")["answer"],
                                 letter + ": Use the local setting")

    def test_review_lane_call_ignores_old_desk_targets(self):
        self.opened("Q10", laneCall=True, **{"from": "lane-b"})
        self.store_rows()
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])
        take = self.fleet("desk", "take", "Q10", "lane-a")
        self.assertEqual(take.returncode, 0, take.stderr)
        shown = decisions.find_open("Q10")
        self.assertEqual(shown["askers"], ["lane-b"])
        refused = self.fleet("desk", "relayto", "Q10", "set", "lane-a")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        decisions.pick("Q10", option="a", version=shown["pickVersion"])
        decisions.retry("Q10")
        self.assertEqual(self.answers_in("lane-a"), [])
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_review_mcp_answer_requires_human_or_real_decide(self):
        self.opened("Q10")
        self.store_rows()
        for env in (
            {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"},
            {"FLEET_NAME": "DECISIONS"},
            {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide", "FLEET_SIDE": "s1"},
            {"FLEET_NAME": "ORCHESTRATOR", "FLEET_ROLE": "route"},
        ):
            with self.subTest(env=env), patch.dict(os.environ, env):
                result = decisions.mesh.call_tool("decision_answer", {"id": "Q10", "answer": "a"})
                self.assertTrue(result["isError"], result)
                self.assertIn("side run" if env.get("FLEET_SIDE") else "only DECIDE or the human", result["content"][0]["text"])
        for env in ({}, {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}):
            self.store_rows()
            with self.subTest(env=env), patch.dict(os.environ, env):
                result = decisions.mesh.call_tool("decision_answer", {"id": "Q10", "answer": "a"})
                self.assertFalse(result["isError"], result)

    def test_installed_codex_mcp_accepts_the_rostered_decide_identity(self):
        self.opened("Q10")
        self.roster["DECISIONS"]["role"] = "decide"
        self.roster["lane-a"]["role"] = "worker"
        self.write_roster()
        for caller, allowed in (
            ({"FLEET_NAME": "DECISIONS"}, True),
            ({"FLEET_NAME": "DECISIONS", "FLEET_ROLE": ""}, True),
            ({"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}, True),
            ({"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "worker"}, False),
            ({"FLEET_NAME": "DECISIONS", "FLEET_SIDE": "side-test"}, False),
            ({"FLEET_NAME": "lane-a"}, False),
            ({"FLEET_NAME": "lane-a", "FLEET_ROLE": "decide"}, False),
            ({"FLEET_ROLE": "decide"}, False),
            ({"FLEET_ROLE": ""}, True),
            ({}, True),
        ):
            with self.subTest(caller=caller):
                self.store_rows()
                result = self.mcp("decision_answer", caller=caller, id="Q10", answer="a")
                self.assertEqual(not result["isError"], allowed, result)
                self.assertEqual(self.rows()["Q10"]["status"], "answered" if allowed else "open")

    def test_legacy_retry_requires_the_current_answer(self):
        row = self.opened("Q10")
        log = {"id": "Q10", "verbatim": "a: Yes", "shownVersion": "f" * 32,
               "delivery": {"lane-a": "delivered"}, "relayedTo": ["lane-a"]}
        decisions.mesh._append_line(decisions.mesh.decisions_log_path(), json.dumps(log))
        for fields in ({"status": "open"}, {"status": "answered", "answer": "b: No"}):
            with self.subTest(fields=fields):
                row.update(fields)
                self.store_rows()
                result = self.fleet("retry", "Q10")
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(self.log_lines(), [log])
                self.assertEqual(self.answers_in("lane-a"), [])
        row["answer"] = log["verbatim"]
        self.store_rows()
        result = self.fleet("retry", "Q10")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.log_lines()[-1]["retry"])

    def test_review_later_reschedules_an_existing_deferral(self):
        self.opened("Q10")
        self.store_rows()
        self.assertEqual(self.operator_input("later Q10 1h").returncode, 0)
        first = decisions.mesh.get_decision("Q10")["table"]["trigger"]["ref"]
        second = self.operator_input("later Q10 2h")
        self.assertEqual(second.returncode, 0, second.stderr)
        table = decisions.mesh.get_decision("Q10")["table"]
        self.assertNotEqual(table["trigger"]["ref"], first)
        invalid = self.operator_input("later Q10 99:30")
        self.assertNotEqual(invalid.returncode, 0, invalid.stdout)
        self.assertIn("Use a valid local time", invalid.stderr)
        self.assertEqual(decisions.mesh.get_decision("Q10")["table"], table)

    def test_review_named_roleless_lane_cannot_access_app_or_hub(self):
        import fleet_app
        import fleet_ui

        env = {"FLEET_NAME": "lane-a"}
        for args in (("ui", "url"), ("decisions", "serve", "--bind", "192.0.2.1"), ("app", "urls"),
                     ("app", "tunnel"), ("app", "open")):
            with self.subTest(args=args):
                result = self.sh([FLEET, *args], env=env)
                self.assertEqual(result.returncode, 4, (result.stdout, result.stderr))
                self.assertIn("lane-a", result.stderr)
        with patch.object(fleet_ui, "ensure_hub", return_value="http://127.0.0.1:9/?t=fake"), \
             patch.object(fleet_ui.subprocess, "Popen") as launch, \
             patch.object(fleet_ui, "client_built", return_value=True), \
             patch.object(fleet_ui, "client_old", return_value=False), \
             patch.object(fleet_app, "alive", return_value=True), \
             patch.object(fleet_app, "desks", return_value=[]), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with patch.dict(os.environ, env):
                self.assertEqual(fleet_ui.main(["open", "--browser"]), 4)
                self.assertEqual(fleet_app.main(["serve"]), 4)
                launch.assert_not_called()
            self.assertEqual(fleet_ui.main(["open", "--browser"]), 0)
            self.assertEqual(fleet_app.main(["serve"]), 0)
            launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
