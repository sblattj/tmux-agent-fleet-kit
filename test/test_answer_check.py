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

    def test_a_line_from_an_older_kit(self):
        """Before delivery ids: the desk's name, the words and the time."""
        D.pick("Q1", option="a")
        line = unlog(self.state, "Q1")[0]
        relog(self.state, [{"id": "Q1", "by": mesh.desk_name(), "at": line["at"], "verbatim": line["verbatim"]}])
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
