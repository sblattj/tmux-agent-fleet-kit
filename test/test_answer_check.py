#!/usr/bin/env python3
"""One check for everything that acts on the human's answer (fleet_mesh.check_answer): the answer's own line in the
decisions log decides. Every way to answer counts; an answer whose line is late waits; if the line is missing, nothing is
done and one plain line says why. The places that act on it have their own test beside their other tests:
test_watch_repos, test_pr_sweep_repos, test_inbox_sources, test_account_routing, test_outbox_send_delivered and
test_outbox_living_unclear. Run: python3 test/test_answer_check.py"""
import io
import json
import os
import signal
import subprocess
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "test")]
from lane_env import run_as_person  # noqa: E402

run_as_person()  # these tests answer as the human or DECIDE, so no lane may be above them

import test_decisions as TD  # noqa: E402
from answer_log_tools import relog, unlog  # noqa: E402
import fleet_decisions as D  # noqa: E402

mesh = TD.mesh
DESK = {"FLEET_NAME": "DECISIONS", "FLEET_ROLE": "decide"}
LANE = {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"}


def open_text(path):
    with open(path) as f:
        return f.read()


class Base(TD.Base):
    def check(self, cid="Q1", **kw):
        return mesh.check_answer(mesh.get_decision(cid), **kw)

    def counts(self, cid="Q1"):
        check = self.check(cid)
        self.assertTrue(check.ok, check)
        self.assertEqual((check.wait, check.why), (False, ""))
        return check

    def mcp(self, tool, args, env):
        code = ("import json, sys; sys.path.insert(0, %r); import fleet_mesh as m; "
                "print(json.dumps(m.call_tool(%r, json.loads(sys.argv[1]))))" % (os.path.join(ROOT, "lib"), tool))
        out = json.loads(self.run_ok([sys.executable, "-c", code, json.dumps(args)], env=env).stdout.splitlines()[-1])
        self.assertFalse(out.get("isError"), out)
        return out["content"][0]["text"]


class EveryWayToAnswer(Base):
    def test_typed_at_the_desk(self):
        self.mcp("decision_answer", {"id": "Q1", "answer": "a"}, DESK)
        self.counts()

    def test_the_desk_script(self):
        self.run_ok(["bash", TD.DESK, "add", "-", "lane-a", "Keep the old cache folder?"], env=DESK)
        cid = next(k for k, r in self.rows().items() if r["question"] == "Keep the old cache folder?")
        self.run_ok(["bash", TD.DESK, "answer", cid, "yes, keep it"], env=DESK)
        self.counts(cid)

    def test_picked_on_the_page(self):
        D.pick("Q1", option="a", via="ui", frontend="web")
        self.assertEqual(self.counts().by, "human via ui")

    def test_picked_in_the_pane(self):
        D.pick("Q1", option="a", via="ui", frontend="tui")
        self.counts()

    def test_picked_on_the_command_line(self):
        self.assertEqual(self.fleet("pick", "Q1", "a").returncode, 0)
        self.counts()

    def test_his_own_words(self):
        D.pick("Q1", text="retry it twice", kind="own")
        self.counts()

    def test_changed_later(self):
        D.pick("Q1", option="a")
        mesh.amend_decision("Q1", "and tell me", caller="decide")
        check = self.counts()
        self.assertEqual(check.line["verbatim"], mesh.get_decision("Q1").get("answer").split(" | amended")[0])

    def test_asked_again_and_answered_again(self):
        D.pick("Q1", option="a")
        mesh.update_decision("Q1", mesh.reopen_decision)
        self.assertFalse(self.check().ok)
        D.pick("Q1", option="b")
        self.counts()

    def test_a_joined_call(self):
        ids = []
        for lane in ("lane-a", "lane-b"):
            text = self.mcp("decision_open", {"question": "Keep the old cache folder?", "options": ["keep", "drop"],
                                             "summary": "Keep the old cache folder?"},
                            {"FLEET_NAME": lane, "FLEET_ROLE": "worker"})
            ids.append(text.split()[1].strip(";"))
        if ids[0] != ids[1]:
            self.assertEqual(self.fleet("join", *ids, env=DESK).returncode, 0)
        D.pick(ids[0], option="a")
        for cid in ids:
            self.counts(cid)

    def test_a_joined_call_answered_under_an_old_id(self):
        """The doctor renamed the answered call: its line has the old id, and the joined call still takes the answer."""
        ids = [mesh.append_decision({"from": lane, "question": "Keep the old cache folder?", "options": ["keep", "drop"],
                                     "origin": "desk", "status": "open", "at": mesh.now()})["id"] for lane in ("lane-a", "lane-b")]
        p = self.fleet("join", *ids, env=DESK)
        self.assertEqual(p.returncode, 0, p.stderr)
        at = mesh.now()
        relog(self.state, [{"id": "Q900", "by": mesh.desk_name(), "at": at, "verbatim": "a: keep", "asker": "lane-a"}])
        signal.signal(signal.SIGALRM, lambda *_: self.fail("the check waits for a lock this process holds"))
        signal.alarm(60)
        self.addCleanup(signal.alarm, 0)
        mesh.update_decision(ids[0], lambda row: row.update(status="answered", answer="a: keep", answeredAt=at, givenAt=at,
                                                            aliases=["Q900"], sameCallIds=["Q900"],
                                                            at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z"))
        self.counts(ids[0])
        self.assertEqual(self.rows()[ids[1]]["status"], "answered")
        self.counts(ids[1])

    def test_a_line_from_an_older_kit(self):
        """Before delivery ids: the desk's name, the words and the time."""
        D.pick("Q1", option="a")
        line = unlog(self.state, "Q1")[0]
        relog(self.state, [{"id": "Q1", "by": mesh.desk_name(), "at": line["at"], "verbatim": line["verbatim"]}])
        self.counts()


class JoinedAndRepeated(Base):
    """An answer a call takes from its joined call, or that is given again, gets its own signed line or isn't taken."""
    YES = "a: yes: keep"

    def pair(self, join=True):
        ids = [mesh.append_decision({"from": lane, "question": "Keep the old cache folder?", "options": ["yes: keep", "no: drop"],
                                     "origin": "desk", "status": "open", "at": mesh.now()})["id"] for lane in ("lane-a", "lane-b")]
        if join:
            self.join(ids)
        return ids

    def join(self, ids):
        p = self.fleet("join", *ids, env=DESK)
        self.assertEqual(p.returncode, 0, p.stderr)

    def line(self, cid, **more):
        return dict({"id": cid, "by": mesh.desk_name(), "at": mesh.now(), "verbatim": self.YES, "asker": "lane-a"}, **more)

    def close(self, cid, answered, **more):
        mesh.update_decision(cid, lambda row: row.update(dict(status="answered", answer=self.YES, answeredAt=answered, **more)))

    def upkeep(self):
        mesh.retry_pending_decision_deliveries()

    def told(self, cid):
        row = mesh.get_decision(cid)
        return [m["text"] for m in self.inbox(row["from"]) if m["text"].startswith("[answer %s]" % cid)]

    def took_it(self, cid, caller):
        """The joined call holds the answer, its asker heard once, and its own line is signed with CALLER."""
        self.upkeep()
        check = self.counts(cid)
        row = mesh.get_decision(cid)
        self.assertEqual((row["via"], row["answerCaller"], check.line["caller"]), ("join", caller, caller))
        self.assertEqual(check.line["by"], mesh.answer_sender(caller))
        self.assertTrue(row["answerDelivery"]["logged"])
        self.assertEqual(len([x for x in self.log_lines() if x["id"] == cid]), 1)
        self.assertEqual(len(self.told(cid)), 1)

    def test_the_doctor_closed_the_first_call(self):
        ids, at = self.pair(), mesh.now()
        with open(self.goal) as f:
            goal = json.load(f)
        for n, cid in enumerate(ids):
            row = mesh.get_decision(cid)
            item = {k: row[k] for k in ("id", "from", "question", "options", "at")}
            goal["openCalls"].append(dict(item, status="open") if n else dict(item, status="answered", answer=self.YES, answeredAt=at))
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        relog(self.state, [self.line(ids[0], at=at, caller="decide", relayedTo=["lane-a"])])
        p = self.fleet("doctor", "--apply")
        self.assertEqual(mesh.get_decision(ids[0]).get("via"), "doctor", p.stdout + p.stderr)
        self.counts(ids[0])
        self.took_it(ids[1], "decide")

    def test_the_first_call_was_renamed(self):
        ids, at = self.pair(), mesh.now()
        relog(self.state, [self.line("Q900", at=at, caller="decide")])
        self.close(ids[0], at, givenAt=at, via="doctor", aliases=["Q900"], sameCallIds=["Q900"],
                   at="2026-12-19T10:00:00Z", appendedAt="2026-12-19T10:00:00Z")
        self.assertEqual(self.counts(ids[0]).line["id"], "Q900")
        self.took_it(ids[1], "decide")

    def test_the_first_answer_has_no_label(self):
        """Its line is signed in the desk's name: from an older kit."""
        ids, at = self.pair(), mesh.now()
        relog(self.state, [self.line(ids[0], at=at)])
        self.close(ids[0], at, via="desk")
        self.took_it(ids[1], "decide")

    def blocked(self, cid, on=True):
        """While ON, the call has changed facts, so it can't take an answer."""
        def edit(row):
            if on:
                row.update(subject={"ref": "o/r#1", "headSha": "a" * 40}, claims=[], subjectChangedAt=mesh.now())
            else:
                del row["subjectChangedAt"], row["subject"]
        mesh.update_decision(cid, edit)

    def changed(self, log_only=False, ids=None):
        """The first call is answered and then changed, while the joined call can't take an answer yet."""
        ids = ids or self.pair()
        self.blocked(ids[1])
        D.pick(ids[0], option="a")
        before = mesh.get_decision(ids[0])
        mesh.amend_decision(ids[0], "but not yet", caller="decide")
        if log_only:
            def undo(rows):
                row = next(r for r in rows if r["id"] == ids[0])
                row.clear()
                row.update(before)
            mesh._with_decisions(undo)
            self.assertNotIn("answerAmendment", mesh.get_decision(ids[0]))
        self.assertEqual(mesh.effective_answer_row(mesh.get_decision(ids[0]))["answer"], self.YES + " | amended: but not yet")
        self.counts(ids[0])
        with mock.patch.object(mesh, "log") as said:
            self.blocked(ids[1], on=False)
        self.assertTrue([c for c in said.call_args_list if "was changed later, so" in str(c)], said.call_args_list)
        return ids

    def readers(self, cid):
        """Whether the account routing and the question about an unclear send act on what the call holds now."""
        import fleet_account_routing as routing
        import fleet_outbox_living as living
        ask = {"call": cid, "state": "open"}
        routing._read_answer(ask)
        waiting = {"try": {}}
        with mock.patch.object(living, "find_question", lambda *a: mesh.get_decision(cid)), \
                mock.patch.object(living, "undone_at", lambda *a: None), \
                mock.patch.object(living, "plain_answer", lambda row: "sent"), \
                mock.patch.object(living, "settle", return_value="settled") as settle:  # any words would do: only the check stops it
            living.apply_answer({}, waiting, "try", {"id": "d1"})
        self.assertEqual(settle.called, not waiting)
        return "choice" in ask, settle.called

    def nobody_acts(self, cid):
        self.assertEqual(self.readers(cid), (False, False))

    def test_both_readers_act_on_an_answer_that_was_not_changed(self):
        ids = self.pair()
        D.pick(ids[0], option="a")
        self.assertEqual(mesh.get_decision(ids[1])["via"], "join")
        for cid in ids:
            self.assertEqual(self.readers(cid), (True, True))

    def test_a_changed_answer_is_given_to_no_joined_call(self):
        for log_only in (False, True):
            with self.subTest(log_only=log_only):
                ids = self.pair()
                D.register_call(ids[1], "task-candidate", task={"eid": "e1", "ref": "o/r#1", "quote": "x", "url": "u"})
                self.changed(log_only, ids)
                self.upkeep()
                D.forward_answered()
                row = mesh.get_decision(ids[1])
                self.assertEqual((row["status"], row["joinedWith"], row.get("answerDelivery")), ("open", [ids[0]], None))
                self.assertEqual((self.told(ids[1]), self.tasks()), ([], []))
                self.nobody_acts(ids[1])

                first = mesh.effective_answer_row(mesh.get_decision(ids[0]))["answer"]
                D.pick(ids[1], option="a")  # the human answers it on its own
                for _ in range(2):
                    self.upkeep()
                    D.forward_answered()
                self.counts(ids[1])
                self.assertEqual(mesh.get_decision(ids[1])["answer"], self.YES)
                self.assertEqual(len([x for x in self.log_lines() if x["id"] == ids[1]]), 1)
                self.assertEqual((len(self.told(ids[1])), len(self.tasks())), (1, 1))
                self.assertEqual(mesh.effective_answer_row(mesh.get_decision(ids[0]))["answer"], first)
                os.remove(mesh._inbox_path("ORCHESTRATOR"))

    def test_an_answer_that_was_not_changed_is_taken_later(self):
        ids = self.pair()
        self.blocked(ids[1])
        D.pick(ids[0], option="a")
        self.assertEqual(mesh.get_decision(ids[1])["status"], "open")
        self.blocked(ids[1], on=False)
        self.took_it(ids[1], mesh.get_decision(ids[0])["answerCaller"])

    def test_a_third_joined_call_waits_once_one_answer_was_changed(self):
        """Two calls of the join have their own answer and one was changed: the open one takes neither, whichever is first
        in the file and whichever was answered first."""
        for changed, other in ((0, 1), (1, 0)):
            for changed_first in (True, False):
                for log_only in (False, True):
                    with self.subTest(changed=changed, changed_first=changed_first, log_only=log_only):
                        ids = [mesh.append_decision({"from": lane, "question": "Keep the old cache folder?",
                                                     "options": ["yes: keep", "no: drop"], "origin": "desk", "status": "open",
                                                     "at": mesh.now()})["id"] for lane in ("lane-a", "lane-b", "lane-c")]
                        self.join(ids)
                        D.register_call(ids[2], "task-candidate", task={"eid": "e1", "ref": "o/r#1", "quote": "x", "url": "u"})
                        for cid in ids:
                            self.blocked(cid)

                        def answer(n, option):
                            mesh.update_decision(ids[n], lambda row: (row.pop("subjectChangedAt"), row.pop("subject")))
                            D.pick(ids[n], option=option)

                        def change():
                            before = mesh.get_decision(ids[changed])
                            mesh.amend_decision(ids[changed], "but not yet", caller="decide")
                            if log_only:
                                mesh._with_decisions(lambda rows: [(r.clear(), r.update(before)) for r in rows
                                                                   if r["id"] == ids[changed]])
                        # Both have their own answer, so the first one must not go to the other through the join.
                        if changed_first:
                            answer(changed, "a")
                            change()
                            answer(other, "b")
                        else:
                            with mock.patch.object(mesh, "_settle_joins", lambda *a: []):
                                answer(other, "b")
                                answer(changed, "a")
                            change()
                        self.assertEqual(mesh.get_decision(ids[other])["answer"], "b: no: drop")
                        self.assertTrue(mesh.answer_changed(mesh.get_decision(ids[changed])))
                        self.blocked(ids[2], on=False)
                        self.upkeep()
                        D.forward_answered()
                        row = mesh.get_decision(ids[2])
                        self.assertEqual((row["status"], row["joinedWith"], row.get("answerDelivery")), ("open", ids[:2], None))
                        self.assertEqual((self.told(ids[2]), self.tasks()), ([], []))
                        self.nobody_acts(ids[2])

    def test_a_third_joined_call_takes_an_answer_nobody_changed(self):
        ids = [mesh.append_decision({"from": lane, "question": "Keep the old cache folder?", "options": ["yes: keep", "no: drop"],
                                     "origin": "desk", "status": "open", "at": mesh.now()})["id"] for lane in ("lane-a", "lane-b", "lane-c")]
        self.join(ids)
        self.blocked(ids[2])
        D.pick(ids[0], option="a")
        self.assertEqual([mesh.get_decision(cid)["status"] for cid in ids], ["answered", "answered", "open"])
        self.blocked(ids[2], on=False)
        self.took_it(ids[2], mesh.get_decision(ids[0])["answerCaller"])

    def test_a_change_after_the_joined_call_took_the_answer(self):
        """It reaches both calls, so nobody acts on the first words."""
        for changed in (0, 1):
            with self.subTest(changed=changed):
                ids = self.pair()
                D.pick(ids[0], option="a")
                self.assertEqual(mesh.get_decision(ids[1])["via"], "join")
                mesh.amend_decision(ids[changed], "but not yet", caller="decide")
                for cid in ids:
                    self.assertTrue(mesh.answer_changed(mesh.get_decision(cid)))
                    self.nobody_acts(cid)

    def tasks(self):
        return [m for m in self.inbox("ORCHESTRATOR") if m["text"].startswith("TASK")]

    def test_a_joined_task_goes_out_once(self):
        mesh.answer_rule_since()  # recorded long before any answer on a running fleet
        ids, at = self.pair(), mesh.now()
        D.register_call(ids[1], "task-candidate", task={"eid": "e1", "ref": "o/r#1", "quote": "x", "url": "u"})
        relog(self.state, [self.line(ids[0], at=at)])
        self.close(ids[0], at, via="desk")
        for _ in range(3):
            D.forward_answered()
        self.assertEqual(len(self.tasks()), 1)
        self.counts(ids[1])

    def test_an_answer_that_is_not_on_record_is_not_taken(self):
        for name, change in (("unsigned", {"by": "lane-a"}), ("other words", {"verbatim": "b: no: drop"}), ("no line", None),
                             ("a label nobody knows", {"caller": "somebody"})):
            with self.subTest(name):
                ids, at = self.pair(), mesh.now()
                if change:
                    relog(self.state, [self.line(ids[0], at=at, **change)])
                with mock.patch.object(mesh, "log") as said:
                    self.close(ids[0], at, via="desk")
                self.assertTrue([c for c in said.call_args_list if "%s stays open though joined %s" % (ids[1], ids[0]) in str(c)])
                self.upkeep()
                row = mesh.get_decision(ids[1])
                self.assertEqual((row["status"], row["joinedWith"], row.get("answer")), ("open", [ids[0]], None))
                self.assertEqual(self.told(ids[1]), [])
                self.assertEqual([x for x in self.log_lines() if x["id"] == ids[1]], [])

    def asked(self, cid):
        """How often DECIDE was asked whether this answer was the human's."""
        return len([m for m in self.inbox(mesh.desk_name()) if "%s a (" % cid in m["text"] and "was this you" in m["text"]])

    def repeat(self, cid, caller="decide"):
        with mock.patch.object(mesh, "caller_fence", return_value=caller):
            out = mesh.call_tool("decision_answer", {"id": cid, "answer": "a"})
        self.assertFalse(out.get("isError"), out)
        return out["content"][0]["text"]

    def test_given_again_after_the_doctor(self):
        """A closed call with no line gets one from the repeat, under the label of whoever repeats it."""
        for held in ({}, {"answerCaller": None}, {"answerCaller": "somebody"}):
            for caller in ("decide", "no-terminal"):
                with self.subTest(held=held, caller=caller):
                    cid = self.pair(join=False)[0]
                    mesh.update_decision(cid, lambda r: mesh.set_decision_answer(
                        r, self.YES, dict({"via": "doctor", "givenAt": mesh.now()}, **held), recorded=True))
                    self.assertFalse(self.check(cid).ok)
                    self.assertTrue(self.repeat(cid, caller).startswith("answered %s; " % cid))
                    self.assertEqual(self.counts(cid).line["caller"], caller)
                    self.assertEqual(len(self.told(cid)), 1)
                    self.assertEqual(self.asked(cid), int(caller == "no-terminal"))
                    self.assertTrue(self.repeat(cid, caller).startswith("answered %s; " % cid))
                    self.assertEqual(len([x for x in self.log_lines() if x["id"] == cid]), 1)

    def test_given_again_with_a_line(self):
        """The line that is there says who gave the answer, whoever repeats it."""
        cid, at = self.pair(join=False)[0], mesh.now()
        relog(self.state, [self.line(cid, at=at, caller="decide", deliveryId="d1")])
        self.close(cid, at, via="doctor", givenAt=at)
        self.counts(cid)
        for _ in range(2):
            self.assertTrue(self.repeat(cid, "no-terminal").startswith("answered %s; " % cid))
        self.assertEqual(self.counts(cid).line["caller"], "decide")
        self.assertTrue(mesh.get_decision(cid)["answerDelivery"]["logged"])
        self.assertEqual((len([x for x in self.log_lines() if x["id"] == cid]), len(self.told(cid)), self.asked(cid)), (1, 1, 0))

    def test_given_again_names_who_gives_it(self):
        """The call names somebody, but its answer has no line and no receipt: the line is about the repeat."""
        cid, at = self.pair(join=False)[0], mesh.now()
        self.close(cid, at, via="doctor", givenAt=at, answerCaller="decide")
        self.assertTrue(self.repeat(cid, "no-terminal").startswith("answered %s; " % cid))
        self.assertEqual((self.counts(cid).line["caller"], self.asked(cid)), ("no-terminal", 1))

    def test_the_call_says_who_gave_it_before_the_line_does(self):
        ids, at = self.pair(), mesh.now()
        relog(self.state, [self.line(ids[0], at=at)])
        self.close(ids[0], at, via="desk", answerCaller="no-terminal")
        self.took_it(ids[1], "no-terminal")

    def test_given_again_while_the_log_is_busy(self):
        """The line comes later, also for an old answer: the tool says so and doesn't say to ask again."""
        for days in (0, 2):
            with self.subTest(days=days):
                cid = self.pair(join=False)[0]
                at = mesh.now() if not days else "2026-12-20T10:00:00Z"
                mesh.update_decision(cid, lambda r: (r.update(at="2026-12-19T10:00:00Z"), mesh.set_decision_answer(
                    r, self.YES, {"via": "doctor", "givenAt": at}, stamp=at, recorded=True)))
                with mock.patch.object(mesh, "_recover_answer_logs", side_effect=BlockingIOError(35, "busy")):
                    text = self.repeat(cid)
                self.assertIn("not on record yet: upkeep tries again", text)
                self.upkeep()
                self.counts(cid)

    def test_given_again_but_not_on_record(self):
        """It has a receipt that can't make a line. The tool doesn't say it is answered."""
        for held in (None, "somebody"):
            with self.subTest(held):
                cid = self.pair(join=False)[0]
                D.pick(cid, option="a")
                unlog(self.state, cid, late=True)
                mesh.update_decision(cid, lambda r: r.update(answerCaller=held))
                text = self.repeat(cid)
                self.assertFalse(text.startswith("answered"), text)
                self.assertIn("not on record as the human's answer", text)
                self.assertFalse(self.check(cid).ok)

    def test_a_line_that_is_there_is_seen_once(self):
        """An older line without a delivery id, also one from before the time on the call: marked logged on the first
        pass, and nothing is said about it."""
        for cid, early in (("Q1", False), ("Q2", True)):
            with self.subTest(early=early):
                D.pick(cid, option="a")
                line = unlog(self.state, cid, late=True)[0]
                relog(self.state, [{"id": cid, "by": mesh.desk_name(), "at": "2026-12-20T10:00:00Z" if early else line["at"],
                                    "verbatim": line["verbatim"]}])
                mesh.update_decision(cid, lambda r: (r.pop("answerCaller"),
                                                     r["answerDelivery"].update({"from": mesh.desk_name()})))
                self.counts(cid)
                with mock.patch.object(mesh, "log") as said:
                    self.upkeep()
                self.assertEqual([c for c in said.call_args_list if "log line" in str(c)], [])
                self.assertTrue(mesh.get_decision(cid)["answerDelivery"]["logged"])
                self.assertEqual(len([x for x in self.log_lines() if x["id"] == cid]), 1)

    def test_upkeep_never_waits_for_its_own_log(self):
        """Upkeep starts with nothing read yet, and it may have just written another call's line: it still ends."""
        D.pick("Q1", option="a")
        unlog(self.state, "Q1", late=True)
        D.pick("Q2", option="a")
        line = unlog(self.state, "Q2", late=True)[0]
        relog(self.state, [{"id": "Q2", "by": mesh.desk_name(), "at": "2026-12-20T10:00:00Z", "verbatim": line["verbatim"]}])
        mesh.update_decision("Q2", lambda r: (r.pop("answerCaller"), r["answerDelivery"].update({"from": mesh.desk_name()})))
        code = ("import sys, faulthandler; sys.path.insert(0, %r); import fleet_mesh as m\n"
                "faulthandler.dump_traceback_later(60, exit=True); m.retry_pending_decision_deliveries()" % os.path.join(ROOT, "lib"))
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-1500:])
        for cid in ("Q1", "Q2"):
            self.assertTrue(mesh.get_decision(cid)["answerDelivery"]["logged"], cid)
            self.assertEqual(len([x for x in self.log_lines() if x["id"] == cid]), 1, cid)

    def test_given_again_beside_a_line_that_does_not_fit(self):
        """The log is busy, and the call has a signed line of something else: upkeep still writes the answer's own."""
        early = "2026-12-20T10:00:00Z"
        for name, odd, later in (("other words", {"verbatim": "no: drop"}, True), ("other version", {"answeredRev": 7}, True),
                                 ("early, other kind", {"at": early, "kind": "own"}, True), ("other kind", {"kind": "own"}, False)):
            with self.subTest(name):
                cid, at = self.pair(join=False)[0], mesh.now()
                relog(self.state, [dict(self.line(cid, at=at, caller="decide"), **odd)])
                mesh.update_decision(cid, lambda r: (r.update(at="2026-12-19T10:00:00Z"), mesh.set_decision_answer(
                    r, self.YES, {"via": "doctor", "givenAt": at, "answerKind": "pick", "answeredRev": 1}, stamp=at,
                    recorded=True)))
                with mock.patch.object(mesh, "_recover_answer_logs", side_effect=BlockingIOError(35, "busy")):
                    text = self.repeat(cid)
                self.assertIn("upkeep tries again" if later else "ask again in a new call", text)
                self.upkeep()
                self.assertEqual(self.check(cid).ok, later)

    def test_two_lines_with_an_empty_id_are_two_answers(self):
        for empty in ("", " "):
            with self.subTest(repr(empty)):
                ids, at = [self.pair(join=False)[0] for _ in range(2)], mesh.now()  # one lane asked both
                relog(self.state, [self.line(cid, at=at, caller="decide", deliveryId=empty) for cid in ids])
                for cid in ids:
                    self.close(cid, at, via="doctor", givenAt=at)
                    self.repeat(cid)
                self.assertEqual([len(self.told(cid)) for cid in ids], [1, 1])

    def test_a_line_whose_id_is_not_text_is_no_key(self):
        cid, at = self.pair(join=False)[0], mesh.now()
        relog(self.state, [self.line(cid, at=at, caller="decide", deliveryId=7)])
        self.close(cid, at, via="doctor", givenAt=at)
        self.repeat(cid)
        self.assertIsInstance(mesh.get_decision(cid)["answerDelivery"]["key"], str)
        self.assertEqual(len(self.told(cid)), 1)

    def test_somebody_elses_line_does_not_stand_in(self):
        """A lane's line with the same words doesn't keep the answer's own line out of the log."""
        D.pick("Q1", option="a")
        line = unlog(self.state, "Q1", late=True)[0]
        relog(self.state, [{"id": "Q1", "by": "lane-a", "at": line["at"], "verbatim": line["verbatim"]}])
        self.upkeep()
        self.counts()


class TheLogDecides(Base):
    def setUp(self):
        super().setUp()
        D.pick("Q1", option="a")

    def test_a_late_line_is_waited_for(self):
        lines = unlog(self.state, "Q1", late=True)
        check = self.check()
        self.assertEqual((check.ok, check.wait), (False, True), check)
        self.assertIn("isn't written yet", check.why)
        relog(self.state, lines)
        self.counts()

    def test_the_wait_ends(self):
        unlog(self.state, "Q1", late=True)
        self.assertTrue(self.check().wait)
        with mock.patch.object(mesh, "ANSWER_LINE_WAIT", -1):  # as if its time were over
            check = self.check()
        self.assertEqual((check.ok, check.wait), (False, False), check)

    def test_no_line_does_not_count(self):
        unlog(self.state, "Q1")
        check = self.check()
        self.assertEqual((check.ok, check.wait), (False, False))
        self.assertIn("no line", check.why)

    def test_the_line_must_be_signed_and_say_the_same(self):
        line = unlog(self.state, "Q1")[0]
        for change in ({"by": "lane-a"}, {"by": None}, {"caller": None}, {"verbatim": "b: something else"},
                       {"kind": "refuse"}, {"id": "Q2"}):
            with self.subTest(change):
                relog(self.state, [dict(line, **change)])
                check = self.check()
                self.assertEqual((check.ok, check.wait), (False, False), check)
                self.assertTrue(check.why)
                path = os.path.join(self.state, "decisions-log.jsonl")
                rows = self.log_lines()[:-1]
                with open(path, "w") as f:
                    f.writelines(json.dumps(r) + "\n" for r in rows)
        relog(self.state, [line])
        self.counts()

    def test_a_line_from_before_the_call_was_asked_again(self):
        old = unlog(self.state, "Q1")[0]
        relog(self.state, [old])
        mesh.update_decision("Q1", mesh.reopen_decision)
        D.pick("Q1", option="a")
        self.counts()
        unlog(self.state, "Q1")
        for line in (old, dict({k: v for k, v in old.items() if k != "deliveryId"}, at="2026-12-19T10:00:00Z")):
            relog(self.state, [line])
            self.assertFalse(self.check().ok)
        self.assertIn("before the call was asked again", self.check().why)

    def test_not_an_answer(self):
        for row in (None, {}, {"id": "Q9", "status": "open"}, {"id": "Q9", "status": "overtaken"},
                    {"id": "Q9", "status": "answered", "answer": None}):
            check = mesh.check_answer(row)
            self.assertEqual((check.ok, check.wait), (False, False), row)

    def test_the_doctor_and_the_check_agree_on_these_lines(self):
        """The desk still shows the answered call as open: what the doctor does then fits what the check says."""
        import fleet_decisions_doctor as doctor
        mesh = doctor.mesh  # the doctor's own copy of the module, so both sides read the same files
        line, call = unlog(self.state, "Q1")[0], mesh.get_decision("Q1")
        plain = {k: line[k] for k in ("id", "at", "verbatim")}
        cases = {  # what the log has: (its lines, does the answer count, what the doctor does)
            "the answer": ([line], True, "close"),
            "no delivery id": ([{k: v for k, v in line.items() if k != "deliveryId"}], True, "close"),
            "an older kit's line": ([dict(plain, by=mesh.desk_name())], True, "close"),
            "a retry after it": ([line, dict(line, retry=True)], True, "close"),
            "an action after it": ([line, {"id": "Q1", "action": "report", "at": line["at"], "by": "lane-a"}], True, "close"),
            "a lane's line before it": ([dict(line, by="lane-a"), line], True, "close"),
            "no line": ([], False, "reopen"),
            "a lane's line": ([dict(line, by="lane-a")], False, "reopen"),
            "nobody's line": ([dict(line, by=None)], False, "reopen"),
            "no caller": ([dict(line, caller=None)], False, "reopen"),
            "a lane's line after it": ([line, dict(plain, by="lane-a")], False, "reopen"),
            "a report": ([dict(line, kind="elsewhere")], False, "reopen"),
            "other words": ([dict(line, verbatim="b: something else")], False, "leave"),
            "other words after it": ([line, dict(line, verbatim="b: something else")], False, "leave"),
        }
        paths = [os.path.join(self.state, name) for name in ("decisions.jsonl", "decisions-log.jsonl", "desk.goal.json")]
        with open(paths[2]) as f:
            goal = json.load(f)
        key = next(k for k in doctor.KEYS if k in goal)
        goal[key] = [it for it in goal[key] if it.get("id") != "Q1"] + [
            dict({k: call[k] for k in ("id", "from", "question", "options", "at")}, status="open")]
        with open(paths[2], "w") as f:
            json.dump(goal, f)
        saved = [open_text(path) for path in paths]
        for name, (lines, counts, does) in cases.items():
            for path, text in zip(paths, saved):
                with open(path, "w") as f:
                    f.write(text)
            relog(self.state, lines)
            with self.subTest(name):
                self.assertEqual(mesh.check_answer(mesh.get_decision("Q1")).ok, counts)
                said = [x for x in doctor.apply()[1] if x.startswith("stale Q1 ")]
                self.assertEqual(len(said), 1, said)
                self.assertIn({"close": "closed on the desk", "reopen": "reopened", "leave": "left as it is"}[does], said[0])
                self.assertEqual(mesh.get_decision("Q1")["status"], "open" if does == "reopen" else "answered")

    def test_a_damaged_call_does_not_count_and_stops_nobody(self):
        damages = ({"earlierAnswers": 3}, {"earlierAnswers": [{"answer": 3, "reopenedAt": 5}]}, {"answerDelivery": ["x"]},
                   {"answeredAt": 5}, {"answerAmendment": {"verbatim": 5}}, {"rev": []}, {"rev": float("inf")},
                   {"answer": 5}, {"id": ["Q1"]})
        for damage in damages:
            with self.subTest(damage):
                check = mesh.check_answer(dict(mesh.get_decision("Q1"), **damage))
                self.assertTrue(check.ok or check.why, check)
        self.assertIn("can't be read (OverflowError", mesh.check_answer(dict(mesh.get_decision("Q1"), rev=float("inf"))).why)
        self.counts()
        line = unlog(self.state, "Q1")[0]
        old = {k: v for k, v in line.items() if k != "deliveryId"}
        relog(self.state, [old])
        self.counts()  # an older kit's line, for a call never asked again
        check = mesh.check_answer(dict(mesh.get_decision("Q1"), earlierAnswers=[3]))
        self.assertIn("asked again", check.why)  # nobody can say when it was asked again
        unlog(self.state, "Q1")
        for damage in damages:
            with self.subTest(damage, logged=False):
                check = mesh.check_answer(dict(mesh.get_decision("Q1"), **damage))
                self.assertFalse(check.ok, check)
                self.assertTrue(check.why, check)

    def test_upkeep_writes_the_line_after_a_crash(self):
        unlog(self.state, "Q1", late=True)
        D.recover_answer_deliveries()
        self.counts()

    def test_the_repo_lists_take_a_pick_only_with_its_line(self):
        import fleet_pr_repos as P
        import fleet_watch_repos as W
        watch = {"changes": [{"account": "octo-dev", "private": False, "add": ["octo-dev/kit"], "drop": []}]}
        places = {"watch": lambda row: W.apply_answer(self.state, watch, row)[:2],
                  "pr": lambda row: P.apply_answer(self.state, {"offered": ["octo-dev/kit"]}, row)}
        D.pick("Q2", text="+octo-dev/kit", kind="own")
        lines = unlog(self.state, "Q2")
        for name, apply in places.items():
            with self.subTest(name):
                by, said = apply(mesh.get_decision("Q2"))
                self.assertIsNone(by)
                self.assertIn("doesn't count", said)
        relog(self.state, lines)
        self.assertEqual(places["watch"](mesh.get_decision("Q2"))[0], "human via ui")

    def test_find_says_when_an_answer_is_not_on_record(self):
        question = mesh.get_decision("Q1")["question"]
        self.assertNotIn("not on record", mesh.t_decision_find({"text": question}))
        lines = unlog(self.state, "Q1", late=True)
        self.assertIn("not on record yet", mesh.t_decision_find({"text": question}))
        relog(self.state, lines)
        unlog(self.state, "Q1")
        self.assertIn("not on record as", mesh.t_decision_find({"text": question}))

    def test_a_joined_call_stays_open_without_the_line(self):
        ids = [mesh.append_decision({"from": lane, "question": "Keep the old cache folder?", "options": ["keep", "drop"],
                                     "origin": "desk", "status": "open", "at": mesh.now()})["id"] for lane in ("lane-a", "lane-b")]
        self.assertEqual(self.fleet("join", *ids, env=DESK).returncode, 0)
        mesh.update_decision(ids[0], lambda row: row.update(status="answered", answer="a: keep", answeredAt=mesh.now()))
        self.assertEqual(self.rows()[ids[1]]["status"], "open")
        mesh.update_decision(ids[0], mesh.reopen_decision)
        with open(os.path.join(self.state, "decisions-log.jsonl"), "a") as f:
            f.write('{"id": "%s", "verb' % ids[0])  # a log that can't be read for it doesn't stand in for the line
        mesh.update_decision(ids[0], lambda row: row.update(status="answered", answer="a: keep", answeredAt=mesh.now()))
        self.assertTrue(self.check(ids[0]).wait)
        self.assertEqual(self.rows()[ids[1]]["status"], "open")

    def test_ask_looks_at_an_answer_only_the_desk_holds(self):
        at = "2026-12-20T00:01:00Z"
        for name, status, line, code, said in (
                ("signed", "answered", {"by": mesh.desk_name()}, 0, "answered before: Q77"),
                ("not signed", "answered", {"by": "lane-a"}, 0, "doesn't count"),
                ("reported", "answered-elsewhere", {"by": "answered-elsewhere", "kind": "answered-elsewhere"}, 1,
                 "answered before: Q77")):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                with open(self.goal) as f:
                    goal = json.load(f)
                goal["openCalls"].append({"id": "Q77", "at": at, "from": "lane-a", "status": status, "answer": "a: yes",
                                          "question": "Only on the desk?", "options": ["yes", "no"], "answeredAt": at})
                with open(self.goal, "w") as f:
                    json.dump(goal, f)
                relog(self.state, [dict({"id": "Q77", "at": at, "verbatim": "a: yes"}, **line)])
                before = set(self.rows())
                out = self.fleet("ask", "Only on the desk?", "--options", "yes,no")
                self.assertEqual(out.returncode, code, out.stdout + out.stderr)
                self.assertIn(said, out.stdout)
                self.assertEqual(len(set(self.rows()) - before), 1 if name == "not signed" else 0)

    def test_ask_and_wait_says_only_what_holds_at_the_end(self):
        call, out = mesh.get_decision("Q1"), io.StringIO()
        unlog(self.state, "Q1", late=True)
        looks, sleep = [], D.time.sleep

        def sleeps(seconds):
            looks.append(seconds)
            if len(looks) == 1:
                mesh.update_decision("Q1", mesh.reopen_decision)
            sleep(seconds)
        with mock.patch.object(D.time, "sleep", sleeps):
            code = D.ask(call["question"], ["yes", "no"], None, True, 2, False, out=out)
        self.assertEqual(code, 2, out.getvalue())
        self.assertTrue(looks)
        self.assertIn("no answer yet for Q1", out.getvalue())
        self.assertNotIn("isn't written yet", out.getvalue())

    def test_ask_and_wait_waits_for_the_line_of_an_earlier_answer(self):
        call, out = mesh.get_decision("Q1"), io.StringIO()
        lines = unlog(self.state, "Q1", late=True)
        looks = []

        def sleeps(seconds):
            looks.append(seconds)
            if len(looks) == 2:
                relog(self.state, lines)
        with mock.patch.object(D.time, "sleep", sleeps):
            code = D.ask(call["question"], ["yes", "no"], None, True, 60, False, out=out)
        self.assertEqual((code, len(looks)), (0, 2), out.getvalue())
        self.assertIn("Q1 answered: ", out.getvalue())

    def test_ask_takes_an_earlier_answer_only_with_its_line(self):
        call = mesh.get_decision("Q1")
        ask = lambda: self.fleet("ask", call["question"], "--options", ",".join(  # noqa: E731
            o if isinstance(o, str) else o["text"] for o in call["options"]))
        out = ask()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("answered before: Q1", out.stdout)
        lines = unlog(self.state, "Q1", late=True)
        out = ask()
        self.assertEqual(out.returncode, 2, out.stdout + out.stderr)
        self.assertIn("isn't written yet", out.stdout)
        relog(self.state, lines)
        unlog(self.state, "Q1")
        before = set(self.rows())
        out = ask()
        self.assertIn("doesn't count", out.stdout)
        self.assertNotIn("answered before", out.stdout)
        self.assertEqual(len(set(self.rows()) - before), 1)

    def ask_and_wait(self, answered):
        out = io.StringIO()
        opened = D.mesh.t_decision_open

        def opens(args, **kw):
            said = opened(args, **kw)
            cid = said.split()[1].strip(";")
            D.pick(cid, option="a")
            answered(cid)
            return said
        with mock.patch.object(D.mesh, "t_decision_open", opens):
            code = D.ask("Ship the small fix?", ["yes", "no"], None, True, 1.5, False, out=out, summary="Ship the small fix?")
        return code, out.getvalue()

    def test_ask_and_wait_takes_an_answer_only_with_its_line(self):
        for name, answered, code, said in (
                ("line", lambda cid: None, 0, "answered: a: yes"),
                ("late", lambda cid: unlog(self.state, cid, late=True), 2, "isn't written yet"),
                ("none", lambda cid: unlog(self.state, cid), 2, "doesn't count")):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                got, out = self.ask_and_wait(answered)
                self.assertEqual(got, code, out)
                self.assertIn(said, out)

    def test_a_task_waits_for_the_line_and_then_goes_out_once(self):
        cid = mesh.append_decision({"from": "lane-a", "question": "Do the small fix?", "options": ["yes", "no"],
                                    "origin": "desk", "status": "open", "at": mesh.now()})["id"]
        D.pick(cid, option="a")  # before it is a task, so the pick itself sends none
        D.register_call(cid, "task-candidate", task={"eid": "e1", "ref": "o/r#1", "quote": "x", "url": "u"})
        tasks = lambda: [m for m in self.inbox("ORCHESTRATOR") if m["text"].startswith("TASK")]  # noqa: E731
        before = len(tasks())
        lines = unlog(self.state, cid, late=True)
        entry = D._forward_one(cid, D.calls_meta()[cid], mesh.get_decision(cid), {cid: mesh.get_decision(cid)}, {})
        self.assertFalse(entry["forwarded"])
        self.assertIn("next run tries again", entry["notes"][0])
        self.assertEqual(len(tasks()), before)
        relog(self.state, lines)
        D.forward_answered()
        D.forward_answered()
        self.assertEqual(len(tasks()) - before, 1)


class AppendOpensACall(Base):
    def append(self, **row):
        return self.sh([sys.executable, TD.MESH, "decision", "append"], stdin=json.dumps(row), env=LANE)

    def test_a_plain_call_is_opened(self):
        out = self.append(**{"from": "lane-a", "question": "Ship it?", "options": ["yes", "no"], "origin": "desk"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.rows()[out.stdout.strip()]["status"], "open")

    def test_anything_else_is_refused_by_name(self):
        D.pick("Q1", option="a")
        stored = self.rows()["Q1"]
        for field in sorted(set(stored) - set(mesh.NEW_CALL_FIELDS)) + ["colour"]:
            value = stored.get(field, "red")
            with self.subTest(field):
                before = self.rows()
                out = self.append(**{"from": "lane-a", "question": "Ship it?", field: value})
                self.assertNotEqual(out.returncode, 0)
                self.assertIn("nothing was written", out.stderr)
                self.assertIn(field, out.stderr)
                self.assertEqual(self.rows(), before)


if __name__ == "__main__":
    unittest.main()
