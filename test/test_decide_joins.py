"""Issue #925: a desk join of two same-text calls lives in the decision rows, so it outlasts the desk's conversation.

The desk compacting or restarting is modeled the only way that matters to the kit: every step after the join runs in a
new process that knows only FLEET_STATE (no desk memory, no desk goal file entry for the join). The join must show in
ll, lc, lr (text and --json) and on the queue card, and one answer from any answer path must reach both askers, each
under its own call id."""

import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

from test.test_decisions import Base, GOAL, ROOT, mesh, scrubbed_env

QUESTION = "Use UTC or local time in the log file names?"
OPTIONS = ["UTC", "local time"]


class TestDecideJoins(Base):
    def fixture(self):
        self.run_ok([GOAL, "new", self.goal, "--goal", "Run the decisions desk"])

    # ---- helpers (the same production paths a desk and a lane use)
    def mcp(self, name, caller, **arguments):
        env = scrubbed_env(self.env)
        env.update(caller)
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        p = subprocess.run([sys.executable, str(Path(ROOT, "lib/fleet_mesh.py")), "serve"], env=env,
                           input=json.dumps(init) + "\n" + json.dumps(req) + "\n",
                           capture_output=True, text=True, timeout=30, check=True)
        return json.loads(p.stdout.splitlines()[-1])["result"]

    def open_call(self, lane, options=OPTIONS, question=QUESTION):
        res = self.mcp("decision_open", {"FLEET_NAME": lane}, question=question, options=options, **{"from": lane})
        text = res["content"][0]["text"]
        self.assertFalse(res.get("isError"), text)
        return re.search(r"opened (Q[0-9]+)", text)[1]

    def desk(self, *args, env=None):
        return self.fleet(*args, env={"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide", **(env or {})})

    def two_calls(self):
        first, second = self.open_call("lane-a"), self.open_call("lane-b")
        self.assertNotEqual(first, second, "precondition: the mesh keeps same-text lane calls apart (#445)")
        return first, second

    def joined(self):
        first, second = self.two_calls()
        res = self.desk("join", first, second)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        return first, second

    def assert_both_answered(self, first, second, letter="a", text="UTC"):
        rows = self.rows()
        for cid, lane in ((first, "lane-a"), (second, "lane-b")):
            self.assertEqual(rows[cid]["status"], "answered", cid)
            self.assertEqual(rows[cid]["answer"], "%s: %s" % (letter, text), cid)
            got = self.answers_in(lane)
            self.assertEqual(len(got), 1, "%s inbox: %r" % (lane, got))
            self.assertTrue(got[0].startswith("[answer %s] %s: %s" % (cid, letter, text)), got[0])
        logged = sorted(line["id"] for line in self.log_lines())
        self.assertEqual(logged, sorted([first, second]))

    # ---- the join is stored and shown
    def test_join_is_stored_in_both_rows_and_keeps_the_versions(self):
        first, second = self.two_calls()
        before = {c["id"]: c["pickVersion"] for c in json.loads(self.desk("ll", "--json").stdout)["calls"]}
        res = self.desk("join", first, second)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = self.rows()
        self.assertEqual(rows[first]["joinedWith"], [second])
        self.assertEqual(rows[second]["joinedWith"], [first])
        after = {c["id"]: c["pickVersion"] for c in json.loads(self.desk("ll", "--json").stdout)["calls"]}
        self.assertEqual(before, after, "a join must not bounce a displayed card")

    def test_a_fresh_process_shows_the_join_in_ll_lc_lr_and_the_queue(self):
        first, second = self.joined()
        ll = self.desk("ll", "--width", "100").stdout
        self.assertIn("joined %s" % second, ll)
        self.assertIn("joined %s" % first, ll)
        for cmd in ("lc", "lr"):
            out = self.desk(cmd, "--width", "100").stdout
            line = {re.split(r"\s+", ln.strip())[0]: ln for ln in out.splitlines() if ln.strip().startswith("Q")}
            self.assertIn("joined %s" % second, line[first], cmd)
            self.assertIn("joined %s" % first, line[second], cmd)
            narrow = self.desk(cmd, "--width", "60").stdout
            self.assertIn("joined %s" % second, narrow, cmd + " at 60 columns")
            self.assertTrue(all(len(ln) <= 60 for ln in narrow.splitlines()), narrow)
        for cmd in ("ll", "lc", "lr"):
            calls = {c["id"]: c for c in json.loads(self.desk(cmd, "--json").stdout)["calls"]}
            self.assertEqual(calls[first]["joinedWith"], [second], cmd)
            self.assertEqual(calls[second]["joinedWith"], [first], cmd)
        queue = self.desk("queue", "--width", "80").stdout
        self.assertIn("Joined with %s" % second, queue)

    # ---- one answer reaches every joined asker, from each answer path
    def test_queue_input_answer_reaches_both_askers(self):
        first, second = self.joined()
        out = self.desk("queue", "--receipt").stdout
        receipt = re.search(r"^View receipt: ([a-f0-9]+)$", out, re.M)[1]
        res = self.desk("queue", "input", "--shown", receipt, "--", first[1:] + "a")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_both_answered(first, second)
        self.assertNotIn(second, [c["id"] for c in json.loads(self.desk("ll", "--json").stdout)["calls"]])

    def test_pick_of_the_second_call_answers_the_first(self):
        first, second = self.joined()
        res = self.desk("pick", second, "a")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_both_answered(first, second)

    def test_decision_answer_over_mcp_answers_both(self):
        first, second = self.joined()
        res = self.mcp("decision_answer", {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}, id=first, answer="a")
        self.assertFalse(res.get("isError"), res["content"][0]["text"])
        self.assert_both_answered(first, second)

    def test_desk_sh_answer_answers_both(self):
        first, second = self.joined()
        self.assertEqual(self.desk("desk", "take", first).returncode, 0)
        res = self.desk("desk", "answer", first, "a: UTC")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_both_answered(first, second)

    def test_typing_both_joined_ids_in_one_line_answers_each_once(self):
        first, second = self.joined()
        out = self.desk("queue", "--receipt").stdout
        receipt = re.search(r"^View receipt: ([a-f0-9]+)$", out, re.M)[1]
        res = self.desk("queue", "input", "--shown", receipt, "--", "%sa %sa" % (first[1:], second[1:]))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_both_answered(first, second)

    def test_lc_batch_names_only_the_first_of_a_join(self):
        recs = ["UTC (rec)", "local time"]
        first, second, third = (self.open_call(lane, options=recs) for lane in ("lane-a", "lane-b", "lane-c"))
        self.assertEqual(self.desk("join", first, second).returncode, 0)
        groups = json.loads(self.desk("lc", "--json").stdout)["groups"]
        batches = [g["batchExpands"].split() for g in groups if g.get("batchExpands")]
        self.assertEqual(batches, [[first[1:] + "a", third[1:] + "a"]])

    def test_tui_card_shows_the_join(self):
        first, second = self.joined()
        env = dict(scrubbed_env(self.env), FLEET_NAME="DECISIONS", FLEET_ROLE="decide")
        code = ("import sys; sys.path.insert(0, %r); import fleet_decisions as d; "
                "cards = {c['id']: c for c in d.open_cards()[0]}; print(cards[%r]['joinedWith'], cards[%r]['joinedWith'])"
                % (str(Path(ROOT, "lib")), first, second))
        p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout.strip(), "[%r] [%r]" % (second, first), p.stderr)

    def test_undo_leaves_the_calls_apart(self):
        first, second = self.joined()
        res = self.desk("join", "--undo", first)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(self.rows()[first].get("joinedWith"))
        self.assertFalse(self.rows()[second].get("joinedWith"))
        self.assertEqual(self.desk("pick", first, "a").returncode, 0)
        self.assertEqual(self.rows()[second]["status"], "open")
        self.assertEqual(self.answers_in("lane-b"), [])

    def test_join_refuses_an_answered_call(self):
        first, second = self.two_calls()
        self.assertEqual(self.desk("pick", first, "a").returncode, 0)
        res = self.desk("join", first, second)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("only open calls", res.stderr)

    # ---- refusals and splits
    def test_join_refuses_calls_whose_options_differ(self):
        first = self.open_call("lane-a")
        second = self.open_call("lane-b", options=["local time", "UTC"])
        before = Path(self.state, "decisions.jsonl").read_bytes()
        res = self.desk("join", first, second)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("options", res.stderr)
        self.assertEqual(Path(self.state, "decisions.jsonl").read_bytes(), before)

    def test_join_refuses_a_lane(self):
        first, second = self.two_calls()
        res = self.fleet("join", first, second, env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        self.assertNotEqual(res.returncode, 0)
        self.assertNotIn("joinedWith", self.rows()[first])

    def test_revise_splits_the_join(self):
        first, second = self.joined()
        res = self.fleet("revise", first, "--question", "Use UTC in the log file names?", "--why", "narrowed",
                         env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        rows = self.rows()
        self.assertFalse(rows[first].get("joinedWith"))
        self.assertFalse(rows[second].get("joinedWith"))
        self.assertEqual(self.desk("pick", second, "a").returncode, 0)
        self.assertEqual(self.rows()[first]["status"], "open")
        self.assertEqual(self.answers_in("lane-a"), [])

    def assert_split_left_open(self, first, second):
        rows = self.rows()
        self.assertFalse(rows[first].get("joinedWith"))
        self.assertFalse(rows[second].get("joinedWith"))
        self.assertEqual(rows[second]["status"], "open")
        self.assertEqual(self.answers_in("lane-b"), [])

    def test_overtaken_splits_the_join(self):
        first, second = self.joined()
        res = self.desk("overtaken", first, "--reason", "the log format landed another way")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_split_left_open(first, second)

    def test_answered_elsewhere_splits_the_join(self):
        first, second = self.joined()
        self.assertEqual(self.desk("desk", "take", first).returncode, 0)
        res = self.desk("desk", "elsewhere", first, "a: UTC (said in ROUTE)")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assert_split_left_open(first, second)

    def test_tabled_splits_the_join(self):
        first, second = self.joined()
        mesh.update_decision(first, lambda row: row.update(status=mesh.TABLED))
        self.assert_split_left_open(first, second)

    # ---- the desk's own copy and later edits follow the join
    def test_both_on_the_desk_close_together_and_doctor_stays_clean(self):
        first, second = self.joined()
        for cid in (first, second):
            self.assertEqual(self.desk("desk", "take", cid).returncode, 0)
        self.assertEqual(self.desk("desk", "answer", first, "a: UTC").returncode, 0)
        self.assert_both_answered(first, second)
        goal = json.loads(Path(self.goal).read_text())
        items = {i["id"]: i for k in ("openCalls", "openForHuman") for i in goal.get(k, [])}
        self.assertEqual((items[second]["status"], items[second]["answer"]), ("answered", "a: UTC"))
        self.assertEqual(self.desk("desk", "open").stdout.strip(), "")
        doctor = self.desk("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)

    def test_doctor_closes_a_missed_desk_copy_instead_of_reopening(self):
        first, second = self.joined()
        for cid in (first, second):
            self.assertEqual(self.desk("desk", "take", cid).returncode, 0)
        self.assertEqual(self.desk("desk", "answer", first, "a: UTC").returncode, 0)
        goal = json.loads(Path(self.goal).read_text())  # the desk copy the mirror would have closed, still open
        for key in ("openCalls", "openForHuman"):
            for item in goal.get(key, []):
                if item["id"] == second:
                    item.update(status="open", answer=None, answeredAt=None)
        Path(self.goal).write_text(json.dumps(goal, indent=2) + "\n")
        res = self.desk("doctor", "--apply")
        self.assertIn("closed on the desk with the answer of its join %s" % first, res.stdout + res.stderr)
        self.assertEqual(self.rows()[second]["status"], "answered")
        self.assertEqual(self.desk("doctor").returncode, 0)

    def test_amend_reaches_the_joined_call(self):
        first, second = self.joined()
        self.assertEqual(self.desk("desk", "take", first).returncode, 0)
        self.assertEqual(self.desk("desk", "answer", first, "a: UTC").returncode, 0)
        res = self.desk("desk", "amend", first, "and rotate daily")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        amended = sorted(line["id"] for line in self.log_lines() if line.get("amend"))
        self.assertEqual(amended, sorted([first, second]))
        for line in self.log_lines():
            if line.get("amend"):
                self.assertEqual(line["verbatim"], "a: UTC | amended: and rotate daily")

    def test_join_refuses_a_task_call(self):
        import fleet_decisions  # the lib dir is on sys.path through test.test_decisions
        first, second = self.two_calls()
        fleet_decisions._update_meta(first, {"kind": "task-candidate"})
        res = self.desk("join", first, second)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("forwards a task", res.stderr)
        self.assertNotIn("joinedWith", self.rows()[second])

    def test_relayto_on_a_lane_call_points_at_join(self):
        first, _ = self.two_calls()
        self.assertEqual(self.desk("desk", "take", first).returncode, 0)
        res = self.desk("desk", "relayto", first, "add", "lane-b")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("fleet decisions join", res.stderr)


if __name__ == "__main__":
    unittest.main()
