"""A call opened again after its TASK went, whose new answer sends no TASK, reaches ROUTE as one line per TASK; an
answer that isn't signed reaches DECIDE instead."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_decide_task_revised as revised  # noqa: E402


class AnsweredAgain(revised.RevisedTask):
    def no(self, call, words="no: drop"):
        self.py("m.t_decision_answer({'id': sys.argv[1], 'answer': sys.argv[2]})", call, words)

    def elsewhere(self, call, words="no, told them in chat"):
        self.run_(revised.DESK, "elsewhere", call, words)

    def pick_no(self, call, words="c"):
        path = self.state / "desk.goal.json"
        goal = json.loads(path.read_text())
        for item in goal["openCalls"]:  # reopened on the desk too, as the doctor leaves it
            if item["id"] == call:
                item.update(status="open", answer=None, answeredAt=None)
        path.write_text(json.dumps(goal))
        self.run_(revised.FLEET, "decisions", "pick", call, "--rev", 1, words)

    def unsign(self, call):
        """The newest answer line of `call` in the log, without its signature."""
        path = self.state / "decisions-log.jsonl"
        rows = self.log_rows()
        line = [r for r in rows if r["id"] == call and "amend" not in r][-1]
        line.update(by="someone")
        line.pop("caller", None)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def task_went(self, n=1):
        calls = self.calls(n)
        self.yes(calls[0])
        self.forward()
        self.assertEqual(self.sent(), sorted(calls))
        return calls

    def again(self):
        """Lines about the new answer: (to ROUTE, to DECIDE)."""
        return self.inbox("ROUTE", "ANSWERED-AGAIN "), self.inbox("DECIDE", "ANSWER-NOT-SIGNED ")

    def counts(self):
        return tuple(len(x) for x in self.again())

    def test_a_new_answer_that_sends_no_task_reaches_route_once(self):
        for how in ("no", "own words", "pick", "elsewhere"):
            with self.subTest(how=how):
                call, = self.task_went()
                self.reopen(call)
                self.forward()
                self.assertEqual(self.counts(), (0, 0))  # only open again: nobody is told
                {"no": self.no, "pick": self.pick_no, "elsewhere": self.elsewhere,
                 "own words": lambda c: self.no(c, 'leave "it" be')}[how](call)
                if how == "pick":
                    self.assertEqual(self.counts(), (1, 0))  # the pick itself told it
                self.forward(3)
                self.assertEqual((self.sent(), self.counts(), self.told()), ([call], (1, 0), (0, 0)))
                line, = self.again()[0]
                self.assertIn("ANSWERED-AGAIN %s (TASK %s):" % (call, revised.EID), line)
                self.assertIn("This is not a new yes", line)
                self.assertIn({"no": '"no: drop', "own words": r'"leave \"it\" be"', "pick": "quoted as data: \"",
                               "elsewhere": '"no, told them in chat"'}[how], line)

    def test_a_new_yes_sends_its_task_and_no_such_line(self):
        call, = self.task_went()
        self.reopen(call)
        self.yes(call)
        self.forward(3)
        self.assertEqual((self.sent(), self.counts()), ([call] * 2, (0, 0)))
        self.reopen(call)  # and a no after two TASKs is one line
        self.no(call)
        self.forward(3)
        self.assertEqual((self.sent(), self.counts()), ([call] * 2, (1, 0)))

    def test_every_new_answer_has_its_own_line(self):
        call, = self.task_went()
        for n in (1, 2):
            self.reopen(call)
            self.no(call, "no: drop %d" % n)
            self.forward()
            self.assertEqual(self.counts(), (n, 0))
        self.assertIn("no: drop 2", self.again()[0][1])

    def test_no_line_when_no_task_went(self):
        for how in ("held", "no"):
            with self.subTest(how=how):
                call, = self.calls(1)
                if how == "held":
                    self.yes(call)
                    self.change(call)
                else:
                    self.no(call)
                self.forward()
                self.reopen(call)
                self.no(call)
                self.forward()
                self.assertEqual((self.sent(), self.counts()), ([], (0, 0)))

    def test_an_answer_that_is_not_signed_reaches_decide_only(self):
        for words in ("no: drop", revised.YES):
            with self.subTest(words=words):
                call, = self.task_went()
                self.reopen(call)
                self.no(call, words)
                self.py("m.retry_pending_decision_deliveries()")
                self.unsign(call)
                self.forward(3)
                route, desk = self.again()
                if words == revised.YES:  # it sends its own TASK, or DECIDE was told why not
                    self.assertEqual(len(route), 0)
                    continue
                self.assertEqual((len(route), len(desk)), (0, 1))
                self.assertIn(call, desk[0])
                self.assertNotIn("no: drop", desk[0])

    def test_an_elsewhere_with_no_caller_reaches_decide_only(self):
        call, = self.task_went()
        self.reopen(call)
        self.elsewhere(call)
        self.edit_store(lambda r: r.pop("answerCaller", None) and None)
        self.forward(3)
        self.assertEqual(self.counts(), (0, 1))

    def test_a_report_with_the_same_words_hides_no_change_to_the_first_answer(self):
        """A joined call's TASK waits for a change to the other call's answer, whatever that call was told since."""
        for change in ("damaged", "with no time"):
            for words in ("other words", revised.YES):
                with self.subTest(change=change, words=words):
                    first, second = self.calls(2)
                    self.yes(first)
                    if change == "damaged":
                        self.damage('{"id": "%s", "amend": true, "verb' % second)
                    else:
                        self.add_line(second, bound="none", at=None)
                    self.reopen(second)
                    self.elsewhere(second, words)
                    self.forward(3)
                    self.assertEqual(self.sent(), [])
                    self.assertEqual(len(self.inbox("DECIDE", "WAITING ") + self.inbox("DECIDE", "HELD ")), 1)

    def test_a_change_to_the_first_answer_is_told_after_a_report_with_the_same_words(self):
        for words in ("other words", revised.YES):
            with self.subTest(words=words):
                call, = self.task_went()
                self.add_line(call, bound="none", at=None, words="stop")
                self.reopen(call)
                self.elsewhere(call, words)
                self.forward(3)
                self.assertEqual((self.sent(), self.told()), ([call], (0, 1)))

    def test_a_new_answer_waits_for_its_own_line_after_a_report_with_the_same_words(self):
        call, = self.task_went()
        self.reopen(call)
        self.elsewhere(call, "no: drop")
        self.forward()
        self.reopen(call)
        log = self.state / "decisions-log.jsonl"
        log.chmod(0o400)
        try:
            self.no(call)
            self.py("d.follow_amendments()")
            self.assertEqual(self.counts(), (1, 0))  # its line is still to be written: nobody is told yet
        finally:
            log.chmod(0o600)
        self.py("m.retry_pending_decision_deliveries()")
        self.forward(3)
        self.assertEqual((self.sent(), self.counts()), ([call], (2, 0)))

    def test_a_change_to_a_reported_answer_reaches_route_whoever_made_it(self):
        for caller in ("decide", "terminal", "no-terminal", "info-pane", "page", None):
            with self.subTest(caller=caller):
                call, = self.task_went()
                self.reopen(call)
                self.elsewhere(call)
                self.forward()
                self.py("m.answer_fence = lambda *a, **k: sys.argv[2]\n"
                        "m.amend_decision(sys.argv[1], 'stop all', caller=sys.argv[2])", call, caller or "terminal")
                if caller is None:  # nothing on the call says who made it
                    self.edit_store(lambda r: r["answerAmendment"].pop("caller", None) and None)
                self.forward(3)
                self.assertEqual((self.sent(), self.told()), ([call], (1, 0) if caller else (0, 1)))

    def test_a_joined_call_is_told_once_for_each_task(self):
        for how in ("one", "both", "elsewhere", "partner answered itself"):
            with self.subTest(how=how):
                a, b = self.task_went(2)
                self.reopen(a)
                if how in ("both", "partner answered itself"):
                    self.reopen(b)
                if how == "partner answered itself":
                    self.py("m.unjoin_decision(sys.argv[1])", a)
                    self.no(b, "no: not b")
                self.elsewhere(a) if how == "elsewhere" else self.no(a)
                self.forward(3)
                self.assertEqual((self.counts(), self.sent()), ((2, 0), sorted([a, b])))
                lines = self.again()[0]
                self.assertEqual(sorted(x.split("(TASK ")[1].split(")")[0] for x in lines),
                                 sorted([revised.EID, revised.EID.replace("#12", "#13")]), lines)
                about = sorted(x.split()[1] for x in lines)
                self.assertEqual(about, sorted([a, b]) if how == "partner answered itself" else [a, a])
                if how == "both":  # b is only open again so far; its own answer comes later
                    self.no(b, "no: not b")
                    self.forward(3)
                    self.assertEqual([x.split()[1] for x in self.again()[0]], [a, a, b])

    def about(self, prefix="ANSWERED-AGAIN "):
        """The issue numbers of the TASKs ROUTE's lines with this prefix are about."""
        return sorted(x.split("(TASK ")[1].split(")")[0].rsplit("#", 1)[1].split(":")[0] for x in self.inbox("ROUTE", prefix))

    def test_a_joined_task_that_goes_later_is_told_too(self):
        for how in ("yes went at the pick", "none had gone", "desk, none had gone"):
            with self.subTest(how=how):
                a, b = self.calls(2)
                self.cid = a
                if how == "yes went at the pick":
                    self.pick()
                    self.assertEqual(self.sent(), [a])
                else:
                    self.yes(a)
                self.reopen(a)
                if how.startswith("desk"):
                    self.no(a)
                    self.py("d.follow_amendments()")
                else:
                    self.pick_no(a)
                self.change(a, "use blue")
                self.py("d.follow_amendments()")
                self.forward(3)
                want = ["12", "13"] if how == "yes went at the pick" else ["13"]
                self.assertEqual((self.about(), self.about("ANSWER-AMENDED ")), (want, want))

    def test_a_call_that_left_the_join_before_it_was_closed_is_told_for_itself(self):
        a, b = self.task_went(2)
        self.py("m.unjoin_decision(sys.argv[1])", a)
        self.reopen(a)
        self.elsewhere(a)
        self.forward(3)
        self.assertEqual(self.about(), ["12"])

    def test_a_call_closed_elsewhere_hears_no_more_changes_to_the_old_answer(self):
        for reopened in (False, True):
            with self.subTest(reopened=reopened):
                a, b = self.task_went(2)
                self.change(b, "use blue")
                self.reopen(a)
                self.elsewhere(a)
                self.forward()
                self.assertEqual((self.about(), self.about("ANSWER-AMENDED ")), (["12", "13"], ["12", "13"]))
                if reopened:
                    self.reopen(a)
                self.change(b, "stop all of it")
                self.forward()
                self.assertEqual(self.about("ANSWER-AMENDED "), ["12", "13", "13"])

    def test_a_join_that_ends_after_the_new_answer_still_counts(self):
        def unjoin(call):
            self.py("m.unjoin_decision(sys.argv[1])", call)

        def overtaken(call):
            self.reopen(call)
            self.py("m.update_decision(sys.argv[1], lambda r: r.update(status='overtaken'))", call)
        for late in (False, True):
            for name, end in (("unjoin 0", unjoin), ("unjoin 1", unjoin), ("overtaken 2", overtaken)):
                with self.subTest(late=late, end=name):
                    calls = self.task_went(3)
                    self.reopen(calls[0])
                    self.no(calls[0])
                    if late:  # told of its own TASK first; the others are known of only later
                        path = self.state / "decide/calls.json"
                        kept = json.loads(path.read_text())
                        path.write_text(json.dumps({k: v for k, v in kept.items() if k == calls[0]}))
                        self.forward()
                        self.assertEqual(self.about(), ["12"])
                    end(calls[int(name[-1])])
                    if late:
                        now = json.loads(path.read_text())
                        path.write_text(json.dumps({**kept, **now}))
                    self.forward()
                    self.forward()
                    self.assertEqual(self.about(), ["12", "13", "14"])

    def test_calls_joined_again_tell_a_third_task_once(self):
        a, b, c = self.task_went(3)
        self.reopen(a)
        self.reopen(b)
        self.py("m.join_decisions(sys.argv[1:], 'DECIDE')", a, b)
        self.no(a)
        self.forward()
        self.forward()
        self.assertEqual(self.about(), ["12", "13", "14"])
        self.change(b, "use blue")
        self.forward()
        self.forward()
        self.assertEqual(self.about("ANSWER-AMENDED "), ["12", "13", "14"])
        self.reopen(a)
        self.no(a, "no: leave it")
        self.forward()
        self.forward()
        self.assertEqual(self.about(), ["12", "12", "13", "14", "14"])

    def joined_again(self):
        """Three calls whose TASKs went; two were opened, joined again and given one no."""
        a, b, c = self.task_went(3)
        self.reopen(a)
        self.reopen(b)
        self.py("m.join_decisions(sys.argv[1:], 'DECIDE')", a, b)
        self.no(a)
        return a, b, c

    def test_a_joined_call_tells_what_an_unsigned_one_cannot(self):
        for unsigned in (0, 1):
            with self.subTest(unsigned=unsigned):
                calls = self.joined_again()
                self.unsign(calls[unsigned])
                self.forward()
                self.forward()
                self.assertEqual(self.about(), sorted([["12", "13"][1 - unsigned], "14"]))

    def test_a_joined_call_answered_again_leaves_later_changes_to_the_other(self):
        a, b, c = self.joined_again()
        self.forward()
        self.py("m.unjoin_decision(sys.argv[1])", a)
        self.reopen(a)
        self.no(a, "no: leave it")
        self.forward()
        self.assertEqual(self.about(), ["12", "12", "13", "14"])
        self.change(b, "use blue")
        self.forward()
        self.forward()
        self.assertEqual(self.about("ANSWER-AMENDED "), ["13", "14"])

    def test_a_call_that_leaves_a_join_keeps_the_others_for_the_rest(self):
        for again in (True, False):
            with self.subTest(again=again):
                a, b, c = self.joined_again()  # c still names both, on its side only
                self.py("m.unjoin_decision(sys.argv[1])", b)
                if again:
                    self.reopen(b)
                    self.no(b, "no: mine")
                else:
                    self.py("m.retry_pending_decision_deliveries()")
                    self.unsign(b)
                self.forward()
                self.forward()
                self.assertEqual(self.about(), ["12", "13", "14"] if again else ["12", "14"])

    def test_joined_calls_tell_a_route_on_another_fleet(self):
        a, b, c = self.joined_again()
        (self.state / "relay.json").write_text(json.dumps({
            "self": {"name": "me", "key_file": str(self.state / "key")},
            "relay": {"kind": "file", "path": str(self.state / "box"), "dir": str(self.state / "box")},
            "peers": {"other": {"pub": "A" * 43 + "=", "allow": ["ROUTE"]}}}))
        self.env["FLEET_ROUTE"] = "ROUTE@other"

        def queued(kind):
            box = self.state / "relay" / "outbox.jsonl"
            texts = [json.loads(line)["text"] for line in box.read_text().splitlines()] if box.exists() else []
            return sorted(re.search(r"#(\d+):", text)[1] for text in texts if text.startswith(kind))
        self.forward()
        self.forward()
        self.assertEqual(queued("ANSWERED-AGAIN "), ["12", "13", "14"])
        self.change(b, "use blue")
        self.forward()
        self.forward()
        self.assertEqual(queued("ANSWER-AMENDED "), ["12", "13", "14"])
        # killed before it could save that the change was told, and c is opened before the next run
        self.change(c, "use red")
        self.py("real = d._update_meta\n"
                "def go(cid, fields, *a, **k):\n"
                "    if 'amendmentsSent' in fields: m.os._exit(0)\n"
                "    return real(cid, fields, *a, **k)\n"
                "d._update_meta = go\nd.forward_answered()")
        self.assertEqual(queued("ANSWER-AMENDED "), ["12", "13", "14", "14"])
        self.reopen(c)
        self.forward()
        self.assertEqual(queued("ANSWER-AMENDED "), ["12", "13", "14", "14"])

    def taken_later(self):
        """Two of three calls were opened and joined again; one got a no, the other could not take it yet."""
        a, b, c = self.task_went(3)
        for call in (a, b):
            self.reopen(call)
        self.py("m.join_decisions(sys.argv[1:], 'DECIDE')", a, b)
        facts = ("real = m.check_answer_facts\n"
                 "def facts(row, *kind):\n"
                 "    if row['id'] == sys.argv[1]: raise m.Refused('changed facts')\n"
                 "    return real(row, *kind)\n"
                 "m.check_answer_facts = facts\n")
        self.py(facts + "m.t_decision_answer({'id': sys.argv[2], 'answer': 'no: drop'})\nd.forward_answered()", b, a)
        self.assertEqual(self.py("print(m.get_decision(sys.argv[1])['status'])", b).strip(), "open")
        return a, b, facts

    def take(self, a, b):
        self.py("m.update_decision(sys.argv[1], lambda row: None)", a)
        self.forward()
        self.forward()
        self.assertEqual(self.py("print(m.get_decision(sys.argv[1])['status'])", b).strip(), "answered")

    def test_a_call_that_takes_the_shared_answer_later_repeats_nothing(self):
        a, b, _ = self.taken_later()
        self.take(a, b)
        self.assertEqual(self.about(), ["12", "13", "14"])

    def test_a_call_does_not_take_a_shared_answer_that_was_changed(self):
        """The change is told once, and the call that had not taken the answer yet stays open for its own."""
        a, b, facts = self.taken_later()
        self.py(facts + "m.amend_decision(sys.argv[2], 'blue', caller='decide')\nd.forward_answered()", b, a)
        told = self.about()
        self.assertEqual(self.about("ANSWER-AMENDED "), ["12", "13", "14"])
        self.py("m.update_decision(sys.argv[1], lambda row: None)", a)
        self.forward()
        self.forward()
        self.assertEqual(self.py("print(m.get_decision(sys.argv[1])['status'])", b).strip(), "open")
        self.assertEqual((self.about(), self.about("ANSWER-AMENDED ")), (told, ["12", "13", "14"]))

    def test_a_change_to_an_answer_an_older_kit_shared_is_told_once(self):
        a, b, c = self.joined_again()
        path = self.state / "decisions.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        for row in rows:
            row.pop("sharedAnswer", None)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.forward()
        self.py("m.amend_decision(sys.argv[1], 'blue', caller='decide')", b)
        self.forward()
        self.forward()
        self.assertEqual(self.about("ANSWER-AMENDED "), ["12", "13", "14"])

    def test_a_damaged_note_of_what_was_told_is_made_again(self):
        for tasks in (5, None, [["Q1", ["x"]]]):
            with self.subTest(tasks=tasks):
                a, = self.task_went(1)
                self.reopen(a)
                self.no(a)
                self.forward()
                path = self.state / "decide" / "calls.json"
                calls = json.loads(path.read_text())
                calls[a]["newAnswer"]["tasks"] = tasks
                path.write_text(json.dumps(calls))
                self.change(a, "use blue")
                self.forward()
                self.forward()
                self.assertEqual((self.about(), self.about("ANSWER-AMENDED ")), (["12"], ["12"]))

    def test_a_join_named_on_one_side_only_ends_on_both(self):
        a, b, c = self.task_went(3)
        for call in (b, c):
            self.reopen(call)
        self.py("m.join_decisions(sys.argv[1:], 'DECIDE')", b, c)  # a holds an answer, and still names both
        self.py("m.unjoin_decision(sys.argv[1])", b)
        self.no(b)
        self.forward()
        self.assertEqual(self.about(), ["13"])

    def test_a_join_that_ends_keeps_the_call_that_named_it(self):
        a, b, c = self.task_went(3)
        for call in (b, c):
            self.reopen(call)
        self.py("m.join_decisions(sys.argv[1:], 'DECIDE')", b, c)
        self.no(b)
        self.py("m.unjoin_decision(sys.argv[1])", b)
        self.forward()
        self.forward()
        self.assertEqual(self.about(), ["12", "13", "14"])

    def test_route_that_cannot_be_read_stops_no_other_call(self):
        x, y = self.calls(2, joined=False)
        self.no(x)
        self.reopen(x)
        self.no(x)
        self.forward()
        self.yes(y)
        self.forward()
        self.add_line(y, "identity")
        done = subprocess.run([sys.executable, "-c", """if True:
            import fleet_decisions as d, fleet_mesh as m
            real = m._decision_inbox_rows
            def blocked(name, *a, **k):
                if name == "ROUTE":
                    raise BlockingIOError("busy")
                return real(name, *a, **k)
            m._decision_inbox_rows = blocked
            d.forward_answered()"""], env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual((done.returncode, len(self.inbox("DECIDE", "CHANGE-NOT-SIGNED "))), (0, 1), done.stderr)

    def test_a_partner_answered_again_hears_no_more_changes(self):
        for words in (revised.YES, "no: not b"):
            with self.subTest(words=words):
                a, b = self.task_went(2)
                self.reopen(a)
                self.no(a)
                self.forward()
                self.assertEqual(self.about(), ["12", "13"])
                self.reopen(b)
                self.change(a, "use blue")
                self.forward()
                self.assertEqual(self.about("ANSWER-AMENDED "), ["12", "13"])
                self.no(b, words)
                self.change(a, "stop all of it")
                self.forward(3)
                self.assertEqual(self.about("ANSWER-AMENDED "), ["12", "12", "13"])

    def test_a_new_yes_with_no_readable_date_is_said_once(self):
        call, = self.task_went()
        self.reopen(call)
        self.yes(call)
        self.edit_store(lambda r: r.update(answeredAt="soon"))
        self.forward(3)
        self.assertEqual((self.counts(), len(self.inbox("DECIDE", "NOT-STARTED "))), ((0, 0), 1))

    def test_a_fix_with_no_solution_does_not_claim_a_change(self):
        call, = self.task_went()
        self.reopen(call)
        self.edit_store(lambda r: r.update(options=[dict(o, text="fix: do it") if "drop" in o.get("text", "") else o
                                                    for o in r["options"]]))
        self.no(call, "fix: do it")
        self.forward()
        (line,) = self.inbox("ROUTE", "ANSWERED-AGAIN ")
        self.assertNotIn("changed since", line)

    def test_it_comes_beside_the_line_for_a_change_to_the_earlier_answer(self):
        call, = self.task_went()
        self.change(call, "wait a day")
        self.forward()
        self.reopen(call)
        self.no(call)
        self.forward(3)
        self.assertEqual((self.counts(), self.told()), ((1, 0), (1, 0)))

    def test_a_change_to_the_new_answer_has_its_own_line(self):
        for signed in (True, False):
            for first in (True, False):
                with self.subTest(signed=signed, before_the_run=first):
                    call, = self.task_went()
                    self.reopen(call)
                    self.no(call)
                    first or self.forward()
                    self.change(call, "use blue") if signed else self.add_line(call, "identity")
                    self.forward(3)
                    self.assertEqual((self.counts(), self.told()), ((1, 0), (1, 0) if signed else (0, 1)))
                    self.assertNotIn("delete everything", " ".join(self.inbox("ROUTE")))

    def test_a_changed_answer_keeps_who_gave_it(self):
        """A saved change replaces the answer on the call; the answer itself is still signed, or still isn't."""
        for how in ("human", "elsewhere", "not signed", "elsewhere, no caller"):
            for changes in (1, 2):
                with self.subTest(how=how, changes=changes):
                    call, = self.task_went()
                    self.reopen(call)
                    if how.startswith("elsewhere"):
                        self.elsewhere(call)
                        if how != "elsewhere":
                            self.edit_store(lambda r: r.pop("answerCaller", None) and None)
                    else:
                        self.py("m.answer_fence = lambda *a, **k: 'no-terminal'\n"
                                "m.t_decision_answer({'id': sys.argv[1], 'answer': 'no: drop'})", call)
                        self.py("m.retry_pending_decision_deliveries()")
                        if how == "not signed":
                            self.unsign(call)
                    for n in range(changes):
                        self.change(call, "use blue %d" % n)
                    self.forward(3)
                    signed = how in ("human", "elsewhere")
                    self.assertEqual((self.counts(), len(self.inbox("ROUTE", "ANSWER-AMENDED "))),
                                     ((1, 0) if signed else (0, 1), changes))

    def test_a_new_yes_that_was_changed_is_told_with_its_change(self):
        for signed in (True, False):
            with self.subTest(signed=signed):
                call, = self.task_went()
                self.reopen(call)
                self.yes(call)
                self.change(call) if signed else self.add_line(call, "identity")
                self.forward(3)
                self.assertEqual((self.sent(), self.held_calls()), ([call], [call]))
                self.assertEqual((self.counts(), self.told()), ((1, 0), (1, 0)) if signed else ((0, 0), (0, 0)))

    def test_an_answer_from_before_the_upgrade_says_nothing(self):
        call, = self.task_went()
        self.reopen(call)
        self.no(call)
        self.upgrade()
        self.forward(3)
        self.assertEqual(self.counts(), (0, 0))

    def test_an_answer_with_no_readable_date_reaches_decide_once(self):
        call, = self.task_went()
        self.reopen(call)
        self.no(call)
        self.edit_store(lambda r: r.update(answeredAt="soon"))
        self.forward(3)
        self.assertEqual(self.counts(), (0, 1))

    def test_a_task_an_older_kit_sent_still_counts(self):
        call, = self.task_went()
        self.meta(lambda calls: calls[call].pop("tasksWent", None))
        self.reopen(call)
        self.no(call)
        self.forward(3)
        self.assertEqual(self.counts(), (1, 0))

    def test_damage_that_may_change_the_new_answer_waits(self):
        call, = self.task_went()
        self.reopen(call)
        self.no(call)
        self.py("m.retry_pending_decision_deliveries()")
        log = self.state / "decisions-log.jsonl"
        good = log.read_text()
        self.damage('{"id": "%s", "verbatim": "a' % call)
        self.forward(3)
        self.assertEqual((self.counts(), len(self.inbox("DECIDE", "WAITING "))), ((0, 0), 1))
        log.write_text(good)
        self.forward(3)
        self.assertEqual((self.counts(), len(self.inbox("DECIDE", "WAITING "))), ((1, 0), 1))

    def test_a_write_to_route_that_fails_is_tried_again(self):
        call, = self.task_went()
        self.reopen(call)
        self.no(call)
        box = self.state / "inbox/ROUTE.jsonl"
        kept = box.read_bytes()
        box.unlink()
        box.mkdir()
        subprocess.run([str(revised.FLEET), "decisions", "forward"], env=self.env, capture_output=True, timeout=60)
        box.rmdir()
        box.write_bytes(kept)
        self.forward(3)
        self.assertEqual(self.counts(), (1, 0))

    def test_a_run_killed_at_any_write_tells_it_once(self):
        for case in ("no", "joined", "not signed", "changed"):
            for stop in range(1, 60):
                calls = self.task_went(2 if case == "joined" else 1)
                self.reopen(calls[0])
                self.no(calls[0])
                self.py("m.retry_pending_decision_deliveries()")
                if case == "not signed":
                    self.unsign(calls[0])
                if case == "changed":
                    self.change(calls[0], "use blue")
                run = subprocess.run([sys.executable, "-c", KILL, str(stop)], env=self.env, text=True,
                                     capture_output=True, timeout=60)
                self.assertIn(run.returncode, (0, 9), run.stderr)
                self.forward()
                with self.subTest(case=case, stop=stop):
                    self.assertEqual((self.counts(), self.told(), self.sent()), (
                        {"joined": (2, 0), "not signed": (0, 1)}.get(case, (1, 0)),
                        (int(case == "changed"), 0), sorted(calls)))
                if run.returncode == 0:
                    break
            self.assertGreater(stop, 2, "the kill never landed on a write")
            self.assertEqual(run.returncode, 0, "more writes than this test looks at")

    def test_a_route_on_another_fleet_is_told_once(self):
        call, = self.calls(1)
        env = dict(self.env, FLEET_ROUTE="ROUTE@other")

        def run(*how):
            return subprocess.run([sys.executable, "-c", RELAY, *how], env=env, text=True, capture_output=True,
                                  timeout=60)
        self.yes(call)
        self.assertEqual(run().returncode, 0)
        self.reopen(call)
        self.no(call)
        runs = [run(*how) for how in (["die"], [], [])]
        self.assertEqual([p.returncode for p in runs], [9, 0, 0], runs[1].stderr)
        sent = json.loads((self.state / "sent.json").read_text())
        self.assertEqual([x["text"].split()[0] for x in sent], ["TASK", "ANSWERED-AGAIN"])


for name in dir(revised.RevisedTask):  # its tests run in their own file
    if name.startswith("test_") and name not in vars(AnsweredAgain):
        setattr(AnsweredAgain, name, None)

KILL = """import os, sys, fleet_mesh as m, fleet_decisions as d
stop, seen = int(sys.argv[1]), [0]
def dies(real):
    def go(*a, **k):
        for after in (False, True):
            if after: out = real(*a, **k)
            seen[0] += 1
            if seen[0] == stop: os._exit(9)
        return out
    return go
m._atomic_write = dies(m._atomic_write)
m.append_once = dies(m.append_once)
d.forward_answered()"""

RELAY = """import json, sys, fleet_mesh as m, fleet_decisions as d, fleet_relay as r
box = m.os.path.join(m.state_dir(), "sent.json")
items = json.load(open(box)) if m.os.path.exists(box) else []
r.read_items = lambda *a, **k: list(enumerate(items))
def send(frm, to, text, stable_id=None):
    if any(x["id"] == stable_id for x in items): return "relayed"
    items.append({"id": stable_id, "to": to, "text": text})
    json.dump(items, open(box, "w"))
    if sys.argv[1:] == ["die"]: m.os._exit(9)
    return "relayed"
r.send = send
d.forward_answered()"""

if __name__ == "__main__":
    unittest.main()
