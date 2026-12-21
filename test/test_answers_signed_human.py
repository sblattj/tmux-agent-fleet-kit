#!/usr/bin/env python3
"""Issue #1045: an answer given outside DECIDE is signed `human`, and DECIDE asks once about one it can't be sure of.

The name alone proves nothing: a lane can't take it, a message under it re-arms no goal, and the readers that act on an
answer also want the caller label the store holds. Each refusal sits beside a case that must pass.
Run: python3 -m unittest test/test_answers_signed_human.py
"""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_answer_caller as base  # noqa: E402
sys.path.insert(0, base.LIB)
import fleet_mesh as mesh  # noqa: E402
import fleet_names  # noqa: E402

DECIDE = base.DECIDE
FLEET = os.path.join(base.ROOT, "bin", "fleet")
SEND = [FLEET, "send", "receiver", "hi"]


def code(text):
    return [sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n%s" % (base.LIB, text)]


class Signed(base.Base):
    def inbox(self, name):
        return self.rows("inbox/%s.jsonl" % name)

    def asked(self):
        return [r for r in self.inbox("DECIDE") if "was this you?" in r["text"]]

    def told(self):
        return [r for r in self.inbox("DECIDE") if r["text"].startswith("ANSWERED-ELSEWHERE")]

    def test_every_way_of_answering_signs_human_and_asks_once(self):
        queue = code("import fleet_decide_queue as q\nq.answer('a', None, targets=[('Q1', 'a')])")
        ways = {"pick": base.PICK, "desk.sh": ["bash", base.DESK, "answer", "Q1", "a: red", "asker"],
                "mark": base.MESH + ["mark", "Q1", "a: red"], "queue": queue,
                "tool": code("m.t_decision_answer({'id': 'Q1', 'answer': 'a: red', 'rev': 1})")}
        for way, argv in ways.items():
            with self.subTest(way):
                self.doCleanups()
                self.setUp()
                if way == "desk.sh":
                    rc, out = self.as_("lane:decide:DECIDE", ["bash", base.DESK, "take", "Q1"], **DECIDE)
                    self.assertEqual(rc, 0, out)
                rc, out = self.as_("human", argv)
                self.assertEqual(rc, 0, out)
                row = self.call()
                self.assertEqual((row["status"], row["answer"], row["answerCaller"]), ("answered", "a: red", "no-terminal"))
                for line in self.log():
                    self.assertEqual((line["by"], line["caller"]), ("human", "no-terminal"))
                self.py("m = __import__('fleet_mesh'); m.flush_decision_notices(); m.flush_decision_notices()")
                self.assertEqual(len(self.asked()), 1, self.inbox("DECIDE"))
                self.assertEqual(len(self.told()), 1, "one line per answer, not two")
                note = self.asked()[0]
                for part in ("ANSWERED-ELSEWHERE Q1 ", '"a: red"', "no-terminal", row["answeredAt"]):
                    self.assertIn(part, note["text"])
                self.assertEqual({r["from"] for r in self.inbox("asker") if r["text"].startswith("[answer")} - {"human"},
                                 set())

    def test_decides_own_answer_keeps_its_name_and_asks_nothing(self):
        self.recorded(self.as_("lane:decide:DECIDE", base.PICK, **DECIDE), "decide")
        self.assertEqual([r["by"] for r in self.log()], ["DECIDE"])
        self.assertEqual({r["from"] for r in self.inbox("asker") if r["text"].startswith("[answer")}, {"DECIDE"})
        self.assertEqual(self.asked() + self.told(), [])

    def test_an_answer_with_no_stored_call_asks_once(self):
        rec = json.dumps({"id": "Q77", "verbatim": "yes", "relayedTo": []})
        argv = ["bash", "-c", 'printf "%s" "$1" | "${@:2}"', "_", rec] + base.MESH + ["append-log"]
        rc, out = self.as_("human", argv)
        self.assertEqual(rc, 0, out)
        line = [r for r in self.rows("decisions-log.jsonl") if r["id"] == "Q77"][-1]
        self.assertEqual((line["by"], line["caller"]), ("human", "no-terminal"))
        self.assertEqual(len(self.asked()), 1)

    def test_a_stored_answer_logged_again_asks_no_second_time(self):
        rc, out = self.as_("human", base.MESH + ["mark", "Q1", "a: red"])
        self.assertEqual(rc, 0, out)
        self.py("m = __import__('fleet_mesh'); m.flush_decision_notices()")
        rec = json.dumps({"id": "Q1", "verbatim": "a: red", "relayedTo": []})
        argv = ["bash", "-c", 'printf "%s" "$1" | "${@:2}"', "_", rec] + base.MESH + ["append-log"]
        rc, out = self.as_("human", argv)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.asked()), 1, self.inbox("DECIDE"))

    def test_a_desk_item_answered_elsewhere_asks_once(self):
        for mode, env, want in (("human", {}, 1), ("lane:decide:DECIDE", DECIDE, 0)):
            with self.subTest(mode):
                self.doCleanups()
                self.setUp()
                path = self.env["FLEET_DESK_GOAL"]
                with open(path) as f:
                    goal = json.load(f)
                key = "openCalls" if "openCalls" in goal else "openQuestions"
                goal.setdefault(key, []).append({"id": "D1", "at": "2026-01-01T00:00:00Z", "from": "asker",
                                                 "status": "open", "question": "Which size?", "relayTo": ["asker"]})
                with open(path, "w") as f:
                    json.dump(goal, f)
                rc, out = self.as_(mode, ["bash", base.DESK, "elsewhere", "D1", "large"], **env)
                self.assertEqual(rc, 0, out)
                self.assertEqual(len(self.asked()), want, out)

    def test_a_notice_that_cant_be_sent_never_fails_the_answer(self):
        with mock.patch.object(mesh, "deliver", side_effect=RuntimeError("no desk")), mock.patch.object(mesh, "log"):
            self.assertIsNone(mesh.tell_was_it_you({"id": "Q9", "caller": "no-terminal"}, "yes", "pick"))

    def test_an_addendum_is_signed_by_who_added_it(self):
        self.recorded(self.as_("lane:decide:DECIDE", base.PICK, **DECIDE), "decide")
        before = self.inbox("asker")
        rc, out = self.as_("human", ["bash", base.DESK, "amend", "Q1", "the dark one", "asker"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.inbox("asker"), before, "an addendum is only recorded: rare-cases.md has DECIDE send it")
        self.assertEqual([(r["by"], r["caller"]) for r in self.log()], [("DECIDE", "decide"), ("human", "no-terminal")])
        self.assertEqual(len(self.asked()), 1)
        self.assertIn("the dark one", self.asked()[0]["text"])

    def test_a_joined_call_asks_once(self):
        self.py("import fleet_mesh as m; m.t_decision_open({'from': 'other', 'question': 'Which colour is it?', "
                "'options': ['red', 'blue']})")
        rc, out = self.as_("lane:decide:DECIDE", [FLEET, "decisions", "join", "Q1", "Q2"], **DECIDE)
        self.assertEqual(rc, 0, out)
        rc, out = self.as_("human", base.PICK)
        self.assertEqual(rc, 0, out)
        both = [r for r in self.rows("decisions.jsonl") if r["id"] in ("Q1", "Q2")]
        self.assertEqual([r["status"] for r in both], ["answered"] * 2)
        self.py("m = __import__('fleet_mesh'); m.flush_decision_notices()")
        self.assertEqual(len(self.asked()), 1)

    def test_a_message_that_looks_like_the_answer_does_not_stand_in_for_it(self):
        """Only the desk's own line counts as an answer already relayed; one under `human` is not proof."""
        self.py("import fleet_mesh as m; m.deliver('human', 'asker', '[answer Q1] a: red')")
        rc, out = self.as_("human", base.PICK)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len([r for r in self.inbox("asker") if r["text"].startswith("[answer Q1]")]), 2)


class Name(base.Base):
    def sent(self, mode, argv=SEND, **env):
        rc, out = self.as_(mode, argv, **env)
        self.assertEqual(rc, 0, out)
        return self.rows("inbox/receiver.jsonl")[-1]["from"]

    def test_a_lane_never_signs_as_the_human(self):
        self.assertEqual(self.sent("human"), "human")
        self.assertEqual(self.sent("lane:worker:W1"), "W1")
        self.assertEqual(self.sent("lane:worker:W1", FLEET_NAME="human"), "W1")
        self.assertEqual(self.sent("lane:worker:W1", FLEET_NAME=" human "), "W1")
        self.assertEqual(self.sent("env:worker"), "unnamed")

    def test_only_the_registered_desk_signs_a_message_as_the_desk(self):
        self.assertEqual(self.sent("lane:decide:DECIDE"), "DECIDE")
        self.assertEqual(self.sent("env:decide"), "unnamed")

    def test_a_tick_wake_goes_out_whatever_name_it_inherited(self):
        argv = code("import fleet_tick_hooks as t\nassert t._send(t._sender(), 'receiver', 'hi')[0]")
        for name, want in ((None, "fleet-tick"), ("DECIDE", "fleet-tick"), ("human", "fleet-tick"), ("ROUTE", "ROUTE")):
            with self.subTest(name):
                self.assertEqual(self.sent("human", argv, **({"FLEET_NAME": name} if name else {})), want)

    def test_the_internal_send_checks_a_reserved_sender(self):
        def argv(frm):
            return [sys.executable, os.path.join(base.LIB, "fleet_mesh.py"), "send", frm, "receiver", "hi"]
        for frm in ("DECIDE", "human", "plain-shell", "human ", "DECIDE ", "decide", "Unnamed"):
            with self.subTest(frm):
                rc, out = self.as_("lane:worker:W1", argv(frm))
                self.assertEqual(rc, 4, out)
        self.assertEqual(self.rows("inbox/receiver.jsonl"), [])
        self.assertEqual(self.sent("lane:decide:DECIDE", argv("DECIDE")), "DECIDE")
        self.assertEqual(self.sent("human", argv("plain-shell")), "human")
        for frm in ("desk-restart", "fleet-tick", "account-rollover"):
            self.assertEqual(self.sent("lane:worker:W1", argv(frm)), frm)

    def test_a_lane_cant_revise_or_refresh_as_the_human(self):
        cli = [sys.executable, os.path.join(base.LIB, "fleet_decisions.py")]
        for name in ("human", "plain-shell", "Human"):
            with self.subTest(name):
                rc, out = self.as_("lane:worker:W1", cli + ["refresh-call", "Q1", "--by", name])
                self.assertNotEqual(rc, 0, out)
                self.assertIn("W1 can't", out)
                rc, out = self.as_("human", cli + ["refresh-call", "Q1", "--by", name])
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.call()["refreshedBy"], "human")

    def test_no_lane_may_take_a_reserved_name(self):
        names = [sys.executable, os.path.join(base.LIB, "fleet_names.py"), "lane"]
        for name, want in (("human", 3), ("HUMAN", 3), ("plain-shell", 3), ("unnamed", 3), ("humans", 0), ("a b", 1)):
            with self.subTest(name):
                self.assertEqual(subprocess.run(names + [name], timeout=30).returncode, want)
        r = subprocess.run([FLEET, "launch", "Human", "prompt", "/dev/null"], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("reserved", r.stdout + r.stderr)
        self.assertEqual(fleet_names.is_source("human"), True, "a call's source may still say human")

    def test_the_name_alone_rearms_no_goal(self):
        waits = {"calls": ["Q1"]}
        self.assertIsNone(mesh.rearm_reason("human", "go ahead", waits))
        self.assertIsNone(mesh.rearm_reason("human", "go", {"calls": ["R1"], "holds": {"R1": "ROUTE"}}))
        self.assertEqual(mesh.rearm_reason("human", "[answer Q1] a: red", waits), "answer Q1")


class Readers(unittest.TestCase):
    """fleet_mesh.answer_signed, which PR grants, task forwarding and the watched-repo list all ask."""

    def test_who_counts_as_having_signed(self):
        desk = mesh.desk_name()
        row = {"answerCaller": "terminal"}
        cases = (({"by": desk}, True), ({"by": desk, "caller": "terminal"}, True),  # rows from before #1045
                 ({"by": "human", "caller": "terminal"}, True), ({"by": "human", "caller": "page"}, False),
                 ({"by": "human"}, False), ({"by": "human", "caller": "decide"}, False),
                 ({"by": "plain-shell", "caller": "terminal"}, False), ({"by": "W1", "caller": "terminal"}, False), ({}, False))
        for line, want in cases:
            with self.subTest(line):
                self.assertIs(mesh.answer_signed(line, row), want)
        self.assertFalse(mesh.answer_signed({"by": "human", "caller": "terminal"}, {}), "the store must hold the label")

    def test_only_doubtful_callers_are_asked_about(self):
        import fleet_caller
        self.assertEqual(set(mesh.DOUBTFUL_CALLERS), {"fleet-pane", "no-terminal"})
        self.assertLessEqual(set(mesh.DOUBTFUL_CALLERS) | set(mesh.DECIDE_CALLERS), set(fleet_caller.CALLERS))
        self.assertEqual({c for c in fleet_caller.CALLERS if mesh.answer_sender(c) == mesh.desk_name()},
                         set(mesh.DECIDE_CALLERS))


if __name__ == "__main__":
    unittest.main()
