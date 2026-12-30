#!/usr/bin/env python3
"""Issue #1045: an answer given outside DECIDE is signed `human`, and DECIDE asks once about one it can't be sure of.

The name alone proves nothing: a lane can't take it, a message under it re-arms no goal, and the readers that act on an
answer also want the caller label the store holds. Each refusal sits beside a case that must pass.
Run: python3 -m unittest test/test_answers_signed_human.py
"""
import functools
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_answer_caller as base  # noqa: E402
sys.path.insert(0, base.LIB)
import fleet_mesh as mesh  # noqa: E402
import fleet_names  # noqa: E402

DECIDE = base.DECIDE
FLEET = os.path.join(base.ROOT, "bin", "fleet")
SEND = [FLEET, "send", "receiver", "hi"]
WAY_OUT = ". To stop these questions, ROUTE or the human can run `fleet desks adopt DECIDE`."


def code(text):
    return [sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n%s" % (base.LIB, text)]


def each_caller_in_doubt(test):
    """Run TEST(self, mode, env, label) on a fresh call for each kind of caller that is asked about."""
    @functools.wraps(test)
    def run(self):
        for mode, env, label in (("env:decide", DECIDE, "decide-unverified"), ("human", {}, "no-terminal")):
            with self.subTest(answered=mode):
                self.doCleanups()
                self.setUp()
                test(self, mode, env, label)
    return run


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

    # ---- what the asker sees of an answer given without a terminal
    NOTE = "[answer Q1] (given without a terminal) a: red"

    def lines(self, lane="asker"):
        return [r["text"] for r in self.inbox(lane) if r["text"].startswith("[answer")]

    def test_the_asker_sees_that_an_answer_came_without_a_terminal(self):
        self.recorded(self.as_("human", base.PICK), "no-terminal")
        self.assertEqual(self.lines(), [self.NOTE])

    def test_any_other_answer_reads_as_before(self):
        self.recorded(self.as_("lane:decide:DECIDE", base.PICK, **DECIDE), "decide")
        self.assertEqual(self.lines(), ["[answer Q1] a: red"])
        for caller in [None, "terminal", "page", "fleet-pane", "decide-unverified"]:
            for row in ({"answerCaller": caller}, {"caller": caller}, {"answerAmendment": {"caller": caller}}, {}, None):
                self.assertEqual(mesh.decision_answer_line("Q1", "a: red", "", None, row), "[answer Q1] a: red")
        self.assertEqual(mesh.decision_answer_line("Q1", "no", "late", "refuse", {"caller": "no-terminal"}),
                         "[answer Q1] (refused; late; given without a terminal) no")

    def test_an_asker_reached_later_sees_it_too(self):
        self.recorded(self.as_("human", base.PICK), "no-terminal")
        self.py("import fleet_mesh as m, fleet_decisions as d\n"
                "m.update_decision('Q1', lambda r: (r.pop('answerDelivery'), r.pop('laneCall', None), r.update(askers=['asker', 'late'])))\n"
                "d.retry('Q1')")
        self.assertEqual((self.lines(), self.lines("late")), ([self.NOTE], [self.NOTE]))

    def test_an_answer_with_no_stored_delivery_carries_it_too(self):
        self.py("import fleet_mesh as m, fleet_decisions as d\n"
                "card = {'id': 'Q7', 'askerOf': {'Q7': ['asker']}, 'askers': ['asker'], 'from': 'asker', 'options': [], 'question': 'x'}\n"
                "for caller in ('no-terminal', 'terminal'):\n"
                "    d._relay_pick(card, ['Q7'], 'a: red', {'answerKind': 'pick', 'via': 'ui', 'answeredRev': 1, 'answerCaller': caller}, "
                "'web', '', {}, None, {}, None)")
        self.assertEqual(self.lines(), ["[answer Q7] (given without a terminal) a: red", "[answer Q7] a: red"])

    def test_an_amended_answer_keeps_it(self):
        self.recorded(self.as_("human", base.PICK), "no-terminal")
        rc, out = self.as_("lane:decide:DECIDE", ["bash", base.DESK, "amend", "Q1", "the dark one"], **DECIDE)
        self.assertEqual(rc, 0, out)
        row = self.call()
        self.assertEqual((row.get("answerCaller"), row["answerAmendment"]["caller"]), (None, "decide"))
        text = "a: red | amended: the dark one"
        self.assertEqual(mesh.decision_answer_line("Q1", text, "", "pick", row), "[answer Q1] (given without a terminal) " + text)
        for caller, want in (("no-terminal", True), ("decide", False)):  # words added to DECIDE's own answer
            row = {"answer": text, "changedAnswerCaller": "decide", "answerAmendment": {"caller": caller}}
            self.assertIs(mesh.given_without_terminal(row), want)

    def settle_later(self, *between):
        """Q2 can't take Q1's answer at first; it gets its chance at the next write, after the steps in `between`."""
        def q2():
            return [r for r in self.rows("decisions.jsonl") if r["id"] == "Q2"][-1]
        self.py("import fleet_mesh as m; m.t_decision_open({'from': 'second', 'question': 'Which colour for the door?', "
                "'options': ['red', 'blue']})")
        held = ("real = m.check_answer_facts\ndef facts(row, kind='pick'):\n    if row['id'] == 'Q2':\n        raise m.Refused('later')\n"
                "    return real(row, kind)\nm.check_answer_facts = facts\nimport fleet_decisions as d\nd.main(['decisions', 'pick', 'Q1', 'a'])")
        steps = [("lane:decide:DECIDE", [FLEET, "decisions", "join", "Q1", "Q2"], DECIDE), ("human", code(held), {}), *between]
        for by, argv, env in steps:
            rc, out = self.as_(by, argv, **env)
            self.assertEqual(rc, 0, out)
        self.assertEqual((self.lines(), self.lines("second"), q2()["status"]), ([self.NOTE], [], "open"))
        self.py("import fleet_mesh as m; m.update_decision('Q1', lambda r: None)")
        rc, out = self.as_("lane:decide:DECIDE", [FLEET, "decisions", "upkeep"], **DECIDE)
        self.assertEqual(rc, 0, out)
        return q2()

    def test_a_joined_call_that_settles_later_sees_it_too(self):
        row = self.settle_later()
        self.assertEqual((row["status"], row["answerCaller"]), ("answered", "no-terminal"))
        self.assertEqual(self.lines("second"), [self.NOTE.replace("Q1", "Q2")])

    def test_a_joined_call_takes_no_changed_answer_and_gets_no_line(self):
        row = self.settle_later(("lane:decide:DECIDE", ["bash", base.DESK, "amend", "Q1", "the dark one"], DECIDE))
        self.assertEqual((row["status"], self.lines("second")), ("open", []))

    def test_every_asker_of_joined_calls_sees_it(self):
        self.py("import fleet_mesh as m; m.t_decision_open({'from': 'second', 'question': 'Which colour for the door?', "
                "'options': ['red', 'blue']})")
        rc, out = self.as_("lane:decide:DECIDE", [FLEET, "decisions", "join", "Q1", "Q2"], **DECIDE)
        self.assertEqual(rc, 0, out)
        self.recorded(self.as_("human", base.PICK), "no-terminal")
        self.assertEqual((self.lines(), self.lines("second")), ([self.NOTE], [self.NOTE.replace("Q1", "Q2")]))

    def test_decides_own_answer_keeps_its_name_and_asks_nothing(self):
        self.recorded(self.as_("lane:decide:DECIDE", base.PICK, **DECIDE), "decide")
        self.assertEqual([r["by"] for r in self.log()], ["DECIDE"])
        self.assertEqual({r["from"] for r in self.inbox("asker") if r["text"].startswith("[answer")}, {"DECIDE"})
        self.assertEqual(self.asked() + self.told(), [])

    def unverified(self, argv, setting=None):
        """Run ARGV as a DECIDE session the roster can't vouch for, with decide_was_this_you as SETTING."""
        if setting is not None:
            with open(self.env["FLEET_ROLES_FILE"], "w") as f:
                f.write(setting)
        rc, out = self.as_("env:decide", argv, **DECIDE)
        self.assertEqual(rc, 0, out)
        self.py("m = __import__('fleet_mesh'); m.flush_decision_notices(); m.flush_decision_notices()")
        return out

    def test_an_unverified_decide_is_asked_about_once_and_keeps_its_name(self):
        """Issue #1093: on by default, also when the setting can't be read; "off" is what it was before."""
        ways = {"pick": base.PICK, "desk.sh": ["bash", base.DESK, "answer", "Q1", "a: red", "asker"],
                "mark": base.MESH + ["mark", "Q1", "a: red"],
                "tool": code("m.t_decision_answer({'id': 'Q1', 'answer': 'a: red', 'rev': 1})")}
        settings = ((None, 1), ('decide_was_this_you = "on"\n', 1), ('decide_was_this_you = "maybe"\n', 1),
                    ("decide_was_this_you = [\n", 1), ('decide_was_this_you = "off"\n', 0))
        for way, setting, want in [(w, s, n) for w in ways for s, n in settings if w == "pick" or s in (None, settings[-1][0])]:
            with self.subTest(way=way, setting=setting):
                self.doCleanups()
                self.setUp()
                if way == "desk.sh":
                    rc, out = self.as_("lane:decide:DECIDE", ["bash", base.DESK, "take", "Q1"], **DECIDE)
                    self.assertEqual(rc, 0, out)
                self.unverified(ways[way], setting)
                row = self.call()
                self.assertEqual((row["status"], row["answer"], row["answerCaller"]),
                                 ("answered", "a: red", "decide-unverified"))
                self.assertEqual({(r["by"], r["caller"]) for r in self.log()}, {("DECIDE", "decide-unverified")})
                self.assertEqual({r["from"] for r in self.inbox("asker") if r["text"].startswith("[answer")}, {"DECIDE"})
                self.assertEqual(len(self.asked()), want, self.inbox("DECIDE"))
                self.assertEqual(len(self.told()), want, "never a second line for the same answer")
                for note in self.asked():
                    for part in ("ANSWERED-ELSEWHERE Q1 ", '"a: red"', "decide-unverified", row["answeredAt"] + WAY_OUT):
                        self.assertIn(part, note["text"])

    def test_an_unverified_decides_other_records_ask_once_too(self):
        rec = json.dumps({"id": "Q77", "verbatim": "yes", "relayedTo": []})
        ways = {"no store row": ["bash", "-c", 'printf "%s" "$1" | "${@:2}"', "_", rec] + base.MESH + ["append-log"],
                "amend": ["bash", base.DESK, "amend", "Q1", "the dark one", "asker"]}
        for way, argv in ways.items():
            for setting, want in ((None, 1), ('decide_was_this_you = "off"\n', 0)):
                with self.subTest(way=way, setting=setting):
                    self.doCleanups()
                    self.setUp()
                    if way == "amend":
                        self.recorded(self.as_("lane:decide:DECIDE", base.PICK, **DECIDE), "decide")
                    self.unverified(argv, setting)
                    line = self.rows("decisions-log.jsonl")[-1]
                    self.assertEqual((line["by"], line["caller"]), ("DECIDE", "decide-unverified"))
                    self.assertEqual(len(self.asked()), want, self.inbox("DECIDE"))

    def cut_off(self, mode, way, when, **env):
        """Answer Q1 as MODE and die at WHEN: "both" before anything is sent, "question" when only DECIDE's is left,
        "mark" when that one is sent and the store doesn't say so yet."""
        die = {"both": "True", "question": "to == m.desk_name()", "mark": "to == m.desk_name() and send(frm, to, *a, **k)"}[when]
        act = {"pick": "import fleet_decisions as d\nd.main(['decisions', 'pick', 'Q1', 'a'])",
               "tool": "m.t_decision_answer({'id': 'Q1', 'answer': 'a: red', 'rev': 1})"}[way]
        rc, out = self.as_(mode, code("import os\nsend = m.deliver\ndef deliver(frm, to, *a, **k):\n"
                                      "    if %s:\n        os._exit(17)\n    return send(frm, to, *a, **k)\n"
                                      "m.deliver = deliver\n%s" % (die, act)), **env)
        self.assertEqual(rc, 17, out)

    def answers(self):
        return [r["text"] for r in self.inbox("asker") if r["text"].startswith("[answer Q1]")]

    def recover(self, *cmd):
        for _ in range(2):
            rc, out = self.as_("lane:decide:DECIDE", [FLEET, "decisions", *cmd], **DECIDE)
            self.assertEqual(rc, 0, out)

    def test_a_death_between_the_answer_and_the_question_loses_and_repeats_neither(self):
        """Issue #1093: the answer goes first, so a death can only leave the question waiting."""
        for mode, env in (("env:decide", DECIDE), ("human", {})):
            for way in ("pick", "tool"):
                for when, sent in (("question", 1), ("both", 0)):
                    for cmd in (("upkeep",), ("retry", "Q1")):
                        with self.subTest(mode=mode, way=way, when=when, cmd=cmd[0]):
                            self.doCleanups()
                            self.setUp()
                            self.cut_off(mode, way, when, **env)
                            self.assertEqual((len(self.answers()), len(self.asked())), (sent, 0))
                            self.recover(*cmd)
                            self.assertEqual((len(self.answers()), len(self.asked())), (1, 1), self.inbox("DECIDE"))
                            self.assertIn("a: red", self.answers()[0])

    def test_an_amendment_before_the_question_makes_it_ask_about_the_current_answer(self):
        now = "a: red | amended: the dark one"
        for mode, env in (("env:decide", DECIDE), ("human", {})):
            for by, by_env in (("lane:decide:DECIDE", DECIDE), ("human", {})):
                with self.subTest(answered=mode, amended=by):
                    self.doCleanups()
                    self.setUp()
                    self.cut_off(mode, "pick", "question", **env)
                    self.assertEqual(len(self.answers()), 1)
                    rc, out = self.as_(by, ["bash", base.DESK, "amend", "Q1", "the dark one", "asker"], **by_env)
                    self.assertEqual(rc, 0, out)
                    rc, out = self.as_("lane:decide:DECIDE", [FLEET, "send", "asker", "[answer Q1] amended: the dark one"],
                                       **DECIDE)
                    self.assertEqual(rc, 0, out)
                    self.recover("upkeep")
                    self.assertEqual(self.call()["answer"], now)
                    first = self.NOTE if mode == "human" else "[answer Q1] a: red"
                    self.assertEqual(self.answers(), [first, "[answer Q1] amended: the dark one"])
                    self.assertEqual(len(self.asked()), 1, self.inbox("DECIDE"))
                    self.assertIn('Answer: "%s"' % now, self.asked()[0]["text"])

    def test_only_an_unregistered_decides_question_says_how_to_stop_it(self):
        """Issue #1093: every answer of such a session is asked about, so the line names the way out, at its end."""
        import fleet_caller
        for caller in fleet_caller.CALLERS:
            for answer in ("a: red", "x" * 5000):
                with self.subTest(caller=caller, length=len(answer)):
                    text = mesh.was_it_you("Q1", caller, answer, "2030-01-02T03:04:05Z", "info-pane")
                    before, _, hint = text.partition("At: 2030-01-02T03:04:05Z")
                    self.assertTrue(before.startswith("ANSWERED-ELSEWHERE Q1 "))
                    self.assertEqual(hint, WAY_OUT if caller == "decide-unverified" else "")
                    self.assertNotIn("\n", text)
                    self.assertLess(len(text), 700)

    def amend(self, text):
        rc, out = self.as_("lane:decide:DECIDE", ["bash", base.DESK, "amend", "Q1", text, "asker"], **DECIDE)
        self.assertEqual(rc, 0, out)

    @each_caller_in_doubt
    def test_more_amendments_keep_the_question_about_the_caller_in_doubt(self, mode, env, label):
        self.cut_off(mode, "pick", "question", **env)
        for text in ("one", "two", "three"):
            self.amend(text)
        self.recover("upkeep")
        self.assertEqual(len(self.asked()), 1, self.inbox("DECIDE"))
        self.assertIn('Answer: "a: red | amended: one | amended: two | amended: three". Caller: %s (' % label,
                      self.asked()[0]["text"])
        self.assertEqual(self.asked()[0]["text"].endswith(WAY_OUT), label == "decide-unverified")

    @each_caller_in_doubt
    def test_a_new_answer_after_a_reopen_leaves_the_first_ones_question_alone(self, mode, env, label):
        self.cut_off(mode, "pick", "question", **env)
        self.py("import fleet_mesh as m; m.update_decision('Q1', lambda r: m.reopen_decision(r, why='test'))")
        rc, out = self.as_("lane:decide:DECIDE", code(
            "m.flush_decision_notices = lambda **k: {}\nm.t_decision_answer({'id': 'Q1', 'answer': 'b: blue', 'rev': 1})"),
            **DECIDE)
        self.assertEqual(rc, 0, out)
        self.amend("the dark one")
        self.recover("upkeep")
        self.assertEqual(self.call()["answer"], "b: blue | amended: the dark one")
        self.assertEqual(len(self.asked()), 1, self.inbox("DECIDE"))
        self.assertIn('Answer: "a: red". Caller: %s (' % label, self.asked()[0]["text"])

    @each_caller_in_doubt
    def test_an_amendment_after_the_question_went_out_asks_no_second_time(self, mode, env, label):
        self.cut_off(mode, "pick", "mark", **env)
        self.assertEqual(len(self.asked()), 1)
        self.amend("the dark one")
        self.recover("upkeep")
        self.assertEqual(len(self.asked()), 1, self.inbox("DECIDE"))
        self.assertFalse(self.call().get("pendingNotices"))

    @each_caller_in_doubt
    def test_a_joined_call_gets_its_answer_before_the_question(self, mode, env, label):
        self.py("import fleet_mesh as m; m.t_decision_open({'from': 'other', 'question': 'Which colour is it?', "
                "'options': ['red', 'blue']})")
        rc, out = self.as_("lane:decide:DECIDE", [FLEET, "decisions", "join", "Q1", "Q2"], **DECIDE)
        self.assertEqual(rc, 0, out)
        self.cut_off(mode, "pick", "question", **env)
        self.assertEqual(len(self.answers()), 1, "died at the question, so the answer had to be out")
        self.recover("upkeep")
        other = [r["text"] for r in self.inbox("other") if r["text"].startswith("[answer ")]
        self.assertEqual((len(self.answers()), len(other), len(self.asked())), (1, 1, 1), self.inbox("DECIDE"))

    def test_the_setting_changes_no_other_caller(self):
        for mode, env, want in (("human", {}, 1), ("lane:decide:DECIDE", DECIDE, 0)):
            for value in ("on", "off"):
                with self.subTest(mode=mode, value=value):
                    self.doCleanups()
                    self.setUp()
                    with open(self.env["FLEET_ROLES_FILE"], "w") as f:
                        f.write('decide_was_this_you = "%s"\n' % value)
                    rc, out = self.as_(mode, base.PICK, **env)
                    self.assertEqual(rc, 0, out)
                    self.assertEqual(len(self.asked()), want, self.inbox("DECIDE"))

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
        self.assertEqual(mesh.rearm_reason("human", "[answer Q1] (given without a terminal) a: red", waits), "answer Q1")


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
        import fleet_roles
        always = {"fleet-pane", "no-terminal"}
        for value, want in (("on", always | {"decide-unverified"}), ("off", always)):
            with self.subTest(value), mock.patch.object(fleet_roles, "resolve", return_value=(value, "file")):
                self.assertEqual({c for c in fleet_caller.CALLERS if mesh.asks_was_it_you(c)}, want)
                self.assertFalse(mesh.asks_was_it_you(None))
        with mock.patch.object(fleet_roles, "resolve", side_effect=OSError("no file")), mock.patch.object(mesh, "log"):
            self.assertTrue(mesh.asks_was_it_you("decide-unverified"), "a setting that can't be read is the default")
        self.assertLessEqual(always | set(mesh.DECIDE_CALLERS), set(fleet_caller.CALLERS))
        self.assertEqual({c for c in fleet_caller.CALLERS if mesh.answer_sender(c) == mesh.desk_name()},
                         set(mesh.DECIDE_CALLERS))


if __name__ == "__main__":
    unittest.main()
