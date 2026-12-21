#!/usr/bin/env python3
"""Issue #1033: what isn't DECIDE's doing no longer carries DECIDE's name.

Closing, revising and refreshing a call store the real caller, and the notes to its asker are signed by it; each case
sits beside DECIDE doing the same under its own name. Relayed answers keep DECIDE's name: the log's `caller` differs.
Run: python3 -m unittest test/test_real_caller_name.py
"""
import json
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_answer_caller as base  # noqa: E402

CLI = [sys.executable, os.path.join(base.LIB, "fleet_decisions.py")]
DECIDE = base.DECIDE
SHELL = "plain-shell"


class RealCaller(base.Base):
    def inbox(self, name="asker"):
        return [r for r in self.rows("inbox/%s.jsonl" % name)]

    def ok(self, mode, *argv, **env):
        rc, out = self.as_(mode, CLI + list(argv), **env)
        self.assertEqual(rc, 0, out)
        return out

    def signed(self, tag):
        """The senders of the asker's notes that start with TAG."""
        return [r["from"] for r in self.inbox() if r["text"].startswith(tag)]

    def test_closing_a_call_from_a_shell_stores_the_shell(self):
        self.ok("human", "overtaken", "Q1", "--reason", "it landed")
        self.assertEqual(self.call()["overtakenBy"], SHELL)
        self.assertEqual(self.signed("[overtaken"), [SHELL])

    def test_closing_a_call_in_decide_stores_decide(self):
        self.ok("lane:decide:DECIDE", "overtaken", "Q1", "--reason", "it landed", **DECIDE)
        self.assertEqual(self.call()["overtakenBy"], "DECIDE")
        self.assertEqual(self.signed("[overtaken"), ["DECIDE"])

    def test_a_lane_that_closes_a_call_is_named(self):
        """The close itself is let through on the settings alone, as INTERFACES.md says; the record names the lane."""
        self.ok("lane:worker:W1", "overtaken", "Q1", "--reason", "it landed")
        self.assertEqual(self.call()["overtakenBy"], "W1")
        self.assertEqual(self.signed("[overtaken"), ["W1"])

    def test_revising_from_a_shell_stores_the_shell_and_tells_decide(self):
        self.ok("human", "revise", "Q1", "--question", "Which colour now?", "--why", "clearer")
        self.assertEqual(self.call()["revisions"][-1]["by"], SHELL)
        self.assertEqual(self.signed("[revised"), [SHELL])
        self.assertEqual([r["from"] for r in self.inbox("DECIDE") if r["text"].startswith("[revised")], [SHELL])

    def test_revising_in_decide_stores_decide(self):
        self.ok("lane:decide:DECIDE", "revise", "Q1", "--question", "Which colour now?", "--why", "clearer", **DECIDE)
        self.assertEqual(self.call()["revisions"][-1]["by"], "DECIDE")
        self.assertEqual(self.signed("[revised"), ["DECIDE"])

    def test_decides_own_mcp_server_uses_its_name_and_a_lanes_cant(self):
        calls = (("decision_refresh", {"id": "Q1", "note": "still holds", "from": "DECIDE"}),
                 ("decision_revise", {"id": "Q1", "question": "Which colour now?", "why": "clearer", "from": "DECIDE"}))
        for mode, env, refused in (("lane:worker:W1", {"FLEET_NAME": "W1", "FLEET_ROLE": "worker"}, True),
                                   ("lane:decide:DECIDE", DECIDE, False)):
            for tool, args in calls:
                with self.subTest(mode=mode, tool=tool):
                    ask = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}})
                    rc, out = self.as_(mode, ["sh", "-c", 'printf "%s\\n" "$1" | "$2" "$3" serve', "_", ask,
                                              sys.executable, os.path.join(base.LIB, "fleet_mesh.py")], **env)
                    reply = json.loads([x for x in out.splitlines() if x.startswith("{")][-1])["result"]
                    self.assertEqual(bool(reply["isError"]), refused, out)
        self.assertEqual(self.call()["refreshedBy"], "DECIDE")
        self.assertEqual([r["by"] for r in self.call()["revisions"]], ["DECIDE"])

    def test_the_asker_revises_and_refreshes_under_its_own_name(self):
        self.ok("lane:worker:asker", "revise", "Q1", "--question", "Which colour now?", "--why", "clearer",
                FLEET_NAME="asker", FLEET_ROLE="worker")
        self.assertEqual(self.call()["revisions"][-1]["by"], "asker")
        self.ok("lane:worker:asker", "refresh-call", "Q1", "--note", "still holds", FLEET_NAME="asker", FLEET_ROLE="worker")
        self.assertEqual(self.call()["refreshedBy"], "asker")

    def test_nobody_else_takes_the_desks_name(self):
        for verb, more in (("refresh-call", []), ("revise", ["--question", "Which colour now?", "--why", "clearer"])):
            for mode, env in (("human", {}), ("lane:worker:W1", {"FLEET_NAME": "W1", "FLEET_ROLE": "worker"}),
                              ("lane:worker:W1", DECIDE)):
                with self.subTest(verb=verb, mode=mode, env=env):
                    rc, out = self.as_(mode, CLI + [verb, "Q1", "--by", "DECIDE"] + more, **env)
                    self.assertNotEqual(rc, 0, out)
                    self.assertIn("as DECIDE", out)
        self.assertNotIn("refreshedBy", self.call())
        self.assertFalse(self.call().get("revisions"))

    def test_a_lane_is_not_taken_for_the_humans_shell(self):
        for verb, more in (("refresh-call", []), ("revise", ["--question", "Which colour now?", "--why", "clearer"])):
            for env in ({}, {"FLEET_NAME": "W1", "FLEET_ROLE": "worker"}):
                with self.subTest(verb=verb, env=env):
                    rc, out = self.as_("lane:worker:W1", CLI + [verb, "Q1", "--by", SHELL] + more, **env)
                    self.assertNotEqual(rc, 0, out)
                    self.assertIn("W1 can't", out)
        self.assertNotIn("refreshedBy", self.call())
        self.assertFalse(self.call().get("revisions"))
        self.ok("human", "refresh-call", "Q1", "--by", SHELL)
        self.assertEqual(self.call()["refreshedBy"], SHELL)

    def test_a_refresh_counts_as_asked_whoever_sent_it(self):
        ask = [sys.executable, "-c", "import sys; sys.path.insert(0, %r); import fleet_mesh as m, fleet_stale as s; "
               "m.ask_refresh(m.get_decision('Q1'), 'it moved'); "
               "print('ASKED', sorted(s.asks_in_inbox(m._inbox_path('asker'), m.desk_name())))" % base.LIB]
        for mode, env in (("human", {}), ("lane:worker:W1", {"FLEET_NAME": "W1", "FLEET_ROLE": "worker"})):
            with self.subTest(mode=mode):
                shutil.rmtree(os.path.join(self.state, "inbox"), ignore_errors=True)
                self.assertIn("ASKED ['Q1']", self.as_(mode, ask, **env)[1])
                self.assertEqual(len(self.inbox()), 1)

    def test_a_decide_session_the_roster_cant_vouch_for_keeps_its_name(self):
        self.ok("human", "refresh-call", "Q1", **DECIDE)
        self.assertEqual(self.call()["refreshedBy"], "DECIDE")

    def test_refreshing_a_call_in_decide_and_from_a_shell(self):
        self.ok("lane:decide:DECIDE", "refresh-call", "Q1", "--by", "DECIDE", **DECIDE)
        self.assertEqual(self.call()["refreshedBy"], "DECIDE")
        self.ok("human", "refresh-call", "Q1")
        self.assertEqual(self.call()["refreshedBy"], SHELL)

    def test_the_note_that_asks_for_a_refresh_is_signed_by_its_sender(self):
        ask = [sys.executable, "-c", "import sys; sys.path.insert(0, %r); import fleet_mesh as m; "
               "m.ask_refresh(m.get_decision('Q1'), 'it moved')" % base.LIB]
        for mode, env, who in (("human", {}, SHELL), ("lane:decide:DECIDE", DECIDE, "DECIDE")):
            self.assertEqual(self.as_(mode, ask, **env)[0], 0)
            self.assertEqual(self.signed("[refresh")[-1], who)

    def test_a_typed_answer_and_decides_answer_differ_in_the_log(self):
        self.recorded(self.as_("human", base.PICK), "no-terminal")
        self.py("import fleet_mesh as m; m.t_decision_open({'from': 'asker', 'question': 'Which size?', "
                "'options': ['big', 'small']})")
        pick = base.PICK[:-2] + ["Q2", "a"]
        self.assertEqual(self.as_("lane:decide:DECIDE", pick, **DECIDE)[0], 0)
        rows = self.rows("decisions-log.jsonl")
        self.assertEqual([(r["id"], r["by"], r["caller"]) for r in rows],
                         [("Q1", "DECIDE", "no-terminal"), ("Q2", "DECIDE", "decide")])


if __name__ == "__main__":
    unittest.main()
