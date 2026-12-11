"""Issue #606: decision_open refuses a second open call from the same lane with the same question.

Two actors in one lane (a Kiro goal lane's main session and its goal workflow share one lane name) both opened the
same call, so the desk showed it twice. A lane that asks again while its call is still open now gets a refusal naming
the open call, and nothing is written. Another lane asking the same words, a different question, or the same question
after the first was answered still opens a call.

Every test runs on a temp FLEET_STATE (test/test_decisions.py Base). Run: python3 -m unittest test/test_decision_open_same_lane.py
"""
import json
import unittest

from test.test_call_ttl import HEAD1, HEAD2, TD, TtlBase, mesh

Q = "Which icon fits the demo?"
OPTS = ["round icon", "line icon"]


class SameLaneSameQuestion(TtlBase):
    def open(self, lane, question=Q, options=None):
        return mesh.call_tool("decision_open", {"from": lane, "question": question, "options": options or OPTS})

    def opened(self, lane, question=Q, options=None):
        res = self.open(lane, question, options)
        self.assertFalse(res["isError"], res)
        return self.text(res).split()[1].rstrip(";")

    def open_rows(self):
        return {cid: r for cid, r in self.rows().items() if r.get("status") == "open"}

    def test_second_open_from_the_same_lane_is_refused_and_writes_nothing(self):
        first = self.opened("lane-a")
        before = dict(self.rows())
        again = self.open("lane-a", "  which icon   fits the demo?  ")
        self.assertTrue(again["isError"], again)
        self.assertIn(first, self.text(again))
        self.assertIn("already open", self.text(again))
        self.assertEqual(self.rows(), before)
        self.assertEqual([cid for cid, r in self.open_rows().items() if r["from"] == "lane-a" and r["question"] == Q], [first])

    def test_through_the_mcp_server_with_the_lane_name_from_env(self):
        # the Kiro case: both sessions run the fleet MCP server with the same FLEET_NAME and pass no `from`
        def rpc():
            req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "decision_open", "arguments": {"question": Q, "options": OPTS}}}
            out = self.run_ok(["python3", TD.MESH, "serve"], env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"},
                              stdin=json.dumps(req) + "\n")
            return json.loads(out.stdout)["result"]
        first = rpc()
        self.assertFalse(first["isError"], first)
        second = rpc()
        self.assertTrue(second["isError"], second)
        self.assertEqual(len([r for r in self.open_rows().values() if r["from"] == "lane-a" and r["question"] == Q]), 1)

    def test_same_words_about_another_subject_or_choice_still_open(self):
        # a shared PR lane asks the same words about two PRs; another set of options is another call
        first = self.opened("lane-a")
        self.assertNotEqual(self.opened("lane-a", options=["round icon", "solid icon"]), first)
        ids = []
        for ref in ("acme/widget#12", "acme/widget#13"):
            res = mesh.call_tool("decision_open", {"from": "lane-a", "question": "Post the review?", "options": OPTS,
                                                   "subject": {"ref": ref, "headSha": HEAD1, "state": "open"}})
            self.assertFalse(res["isError"], res)
            ids.append(self.text(res).split()[1].rstrip(";"))
        self.assertNotEqual(ids[0], ids[1])

    def test_a_pinned_call_whose_head_moved_opens_a_new_call(self):
        def pin(head):
            return mesh.call_tool("decision_open", {"from": "lane-a", "question": "Post the review?", "options": OPTS,
                                                    "subject": {"ref": "acme/widget#12", "headSha": head,
                                                                "state": "open"}})
        first = pin(HEAD1)
        self.assertFalse(first["isError"], first)
        self.pr(HEAD2)
        moved = pin(HEAD2)
        self.assertFalse(moved["isError"], moved)
        self.assertNotEqual(self.text(moved).split()[1], self.text(first).split()[1])
        again = pin(HEAD2)  # asked again at the same head: a pinned call joins the open one (no second row)
        self.assertFalse(again["isError"], again)
        self.assertEqual(self.text(again).split()[1].rstrip(";"), self.text(moved).split()[1].rstrip(";"))

    def test_other_lane_other_question_and_after_answer_still_open(self):
        first = self.opened("lane-a")
        self.assertNotEqual(self.opened("lane-b"), first)
        self.assertNotEqual(self.opened("lane-a", "Which color fits the demo?"), first)
        res = self.answer(first, "a")
        self.assertFalse(res["isError"], res)
        self.assertNotEqual(self.opened("lane-a"), first)


if __name__ == "__main__":
    unittest.main()
