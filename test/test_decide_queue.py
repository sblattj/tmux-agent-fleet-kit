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
        self.assertIn("Ignored malformed fields in decision row Q12", out)
        self.assertIn("More notices", out)
        full = json.loads(self.fleet("ll", "--json").stdout)
        self.assertEqual([call["id"] for call in full["calls"]],
                         ["Q10", "Q11", "Q15", "Q16", "Q17", "Q18", "Q12", "Q13"])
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
        self.assertEqual(self.ids(self.fleet("queue", "mode").stdout), ["Q10"])
        self.assertEqual(json.loads(path.read_text()), {"notify": False, "quietQueue": True})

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

    def test_over_nested_goals_warn_and_keep_calls(self):
        self.opened("Q10")
        self.store_rows()
        worker = Path(self.state, "worker-depth.json")
        nested = '{"nested":' + "[" * 2500 + "0" + "]" * 2500 + "}"
        try:
            json.loads(nested)
        except RecursionError:
            pass
        else:
            self.skipTest("This JSON parser accepts deeply nested arrays")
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
        self.assertEqual(result.stdout.strip(), "No open calls.")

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


if __name__ == "__main__":
    unittest.main()
