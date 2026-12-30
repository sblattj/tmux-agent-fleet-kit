"""When the doctor joins two records of one call, the call stays open until it is answered. A call that is already
closed stays closed.

Every test runs on the decisions fixture's
temp FLEET_STATE with stub binaries. Made-up calls only.
Run: python3 -m unittest test/test_joined_call_stays_open.py
"""
import json
import os
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # these tests answer as the human or DECIDE, so no lane may be above them

import test_decisions as TD  # noqa: E402
import fleet_decisions as decisions  # noqa: E402

mesh = TD.mesh
OLD = "Q900"
WORDS = "a"
# What the desk copy of a row does not have to show.
NOT_SHOWN = ("id", "at", "status", "answer", "answeredAt", "aliases", "laneCall", "rev")
LEFT_OPEN = "%s -> Q2 left open" % OLD


class Base(TD.Base):
    def items(self):
        goal = self.goalfile()
        return goal.get("openCalls") or goal.get("openForHuman") or []

    def pair(self, logged=True, status="answered", drop=(), after=1, **differs):
        """Q2 is open in the store. The desk holds a closed record of it under another id, answered AFTER seconds later."""
        row = mesh.get_decision("Q2")
        given = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
            max(mesh._iso_epoch(row[k]) for k in ("at", "appendedAt") if row.get(k)) + after))
        with open(self.goal) as f:
            goal = json.load(f)
        for item in goal.get("openCalls") or goal.get("openForHuman"):
            if item["id"] != "Q2":
                continue
            item.update({k: v for k, v in row.items() if v and k not in NOT_SHOWN})
            item.update(id=OLD, short="docs (mesh Q2)", status=status, answer=WORDS, answeredAt=given)
            item.update(differs)
            for key in drop:
                item.pop(key, None)
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        if logged:
            self.logged(OLD, given)

    def logged(self, did, given, words=WORDS, by=None, **more):
        with open(mesh.decisions_log_path(), "a") as f:
            f.write(json.dumps({"id": did, "at": given, "asker": "lane-a", "verbatim": words, "relayedTo": [],
                                "by": by or mesh.desk_name(), "caller": "decide", **more}) + "\n")

    def desk_file(self, change):
        with open(self.goal) as f:
            goal = json.load(f)
        change(goal.get("openCalls") or goal.get("openForHuman"))
        with open(self.goal, "w") as f:
            json.dump(goal, f)

    def given_at(self):
        return [i for i in self.items() if i.get("answeredAt") and i["id"] == OLD][0]["answeredAt"]

    def unchanged_by_more_runs(self):
        stored, told = self.stored(), self.told()
        for run in (2, 3):
            out = self.doctor()
            self.assertEqual(self.stored(), stored, (run, out))
            self.assertEqual(self.told(), told, (run, out))

    def doctor(self):
        p = self.fleet("doctor", "--apply")
        self.assertIn(p.returncode, (0, 1), p.stdout + p.stderr)
        return p.stdout

    def told(self):
        """Everything that could tell the asker or him that Q2 was answered."""
        lane = {"FLEET_NAME": "lane-a", "FLEET_ROLE": "lane"}
        check = self.sh([sys.executable, TD.MESH, "decision", "check", "Q2", WORDS], env=lane)
        found = mesh.call_tool("decision_find", {"text": mesh.get_decision("Q2")["question"]})
        return {"check": (check.returncode, check.stdout.strip()),
                "find": "answered" in str(found),
                "recent": [r["id"] for r in decisions.recent()],
                "inbox": [m["text"] for m in self.inbox("lane-a")]}

    def stored(self):
        return self.rows(), self.items()


class LeftOpen(Base):
    def assert_left_open(self, **differs):
        self.pair(**differs)
        before = self.told()
        out = self.doctor()
        self.assertEqual(self.rows()["Q2"]["status"], "open", out)
        self.assertIsNone(self.rows()["Q2"].get("answer"))
        self.assertIn("Q2", [c["id"] for c in decisions.open_cards()[0]], out)
        after = self.told()
        self.assertEqual(after, dict(before, recent=[]), out)  # the desk record was listed before the join
        self.assertEqual([i["status"] for i in self.items() if i["id"] in ("Q2", OLD)], ["open"], out)
        named = [line for line in out.splitlines() if LEFT_OPEN in line]
        self.assertEqual(len(named), 1, out)
        kept = [i for i in self.items() if i["id"] == "Q2"][0]["keptAnswers"]
        self.assertEqual([k["answer"] for k in kept], [WORDS])
        self.unchanged_by_more_runs()

    def test_open_case_1(self):
        self.assert_left_open(drop=("options",))

    def test_open_case_2(self):
        self.assert_left_open(question="May I fix the typo, once mesh Q2 is settled?")

    def test_open_case_3(self):
        self.assert_left_open(logged=False)

    def test_open_case_4(self):
        self.assert_left_open(answeredAt="2000-01-01T00:00:00Z")

    def test_an_answer_from_the_second_of_its_question(self):
        """Times are whole seconds, so nothing shows which of the two came first: the call is asked again."""
        self.assert_left_open(after=0)
        for after, said in ((0, True), (1, False)):  # the read-only run says it beforehand
            with self.subTest(after):
                self.tearDown()
                self.setUp()
                self.pair(after=after)
                self.assertEqual(said, "the call is asked again" in self.fleet("doctor").stdout)

    def test_open_case_5(self):
        self.assert_left_open(logged=False, status="answered-elsewhere",
                              question="May I fix the typo, once mesh Q2 is settled?")

    def test_open_case_6(self):
        self.assert_left_open(logged=False, status="answered-elsewhere")

    def test_open_case_7(self):
        """The line under the call's own id has other words."""
        self.pair(logged=False, drop=("options",))
        self.logged("Q2", self.given_at(), words="b")
        out = self.doctor()
        self.assertEqual(self.rows()["Q2"]["status"], "open", out)
        self.unchanged_by_more_runs()

    def test_open_case_8(self):
        """The desk record is back as it was before the join, as after a write that was lost."""
        self.pair(logged=False)
        with open(self.goal) as f:
            before = f.read()
        self.doctor()
        with open(self.goal, "w") as f:
            f.write(before)
        out = self.doctor()
        self.assertEqual(self.rows()["Q2"]["status"], "open", out)
        self.assertIn("Q2", [c["id"] for c in decisions.open_cards()[0]], out)
        self.unchanged_by_more_runs()


class TwoRecords(Base):
    """A second desk item holds the old id too: neither is joined, and the doctor names them."""

    def other(self, status):
        item = {"id": OLD, "from": "lane-a", "status": status, "question": "Delete the old folder?"}
        if status != "open":
            item.update(answer="yes delete", answeredAt=mesh.now())
        self.desk_file(lambda items: items.append(item))
        return item

    def check(self, logged, row):
        for status in ("answered-elsewhere", "answered", "open"):
            with self.subTest(status):
                self.tearDown()
                self.setUp()
                self.pair(logged=logged)
                item = self.other(status)
                out = self.doctor()
                self.assertEqual(self.rows()["Q2"]["status"], row, out)
                self.assertIn("Q2", [c["id"] for c in decisions.open_cards()[0]], out)
                self.assertNotEqual(self.rows()["Q2"].get("answer"), "yes delete", out)
                self.assertIn(item, self.items(), out)
                self.unchanged_by_more_runs()

    def test_two_records_case_1(self):
        self.check(False, "open")

    def test_two_records_case_2(self):
        """Another question under the old id stays where it was, also once the call is answered."""
        self.pair(logged=False)
        item = self.other("open")
        out = self.doctor()
        self.assertIn("dupid", out)
        given = mesh.now()
        mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
            row, WORDS, {"via": "desk"}, stamp=given, recorded=True))
        self.logged("Q2", given)
        out = self.doctor()
        self.assertIn(item, self.items(), out)

    def test_two_records_case_3(self):
        """Both ask the same call: neither is joined, and the doctor names them."""
        for status in ("answered", "open", "overtaken"):
            with self.subTest(status):
                self.tearDown()
                self.setUp()
                self.pair(logged=False)
                self.desk_file(lambda items: items.append(
                    dict([i for i in items if i["id"] == OLD][0], status=status)))
                out = self.doctor()
                self.assertEqual(self.rows()["Q2"]["status"], "open", out)
                self.assertIn("Q2", [c["id"] for c in decisions.open_cards()[0]], out)
                self.assertIn("dupid", out)
                self.unchanged_by_more_runs()


class LeftAsItWas(Base):
    def assert_row_after(self, status):
        out = self.doctor()
        self.assertEqual(self.rows()["Q2"]["status"], status, out)
        self.unchanged_by_more_runs()
        return out

    def test_report_elsewhere_with_a_logged_line(self):
        self.pair(logged=False, status="answered-elsewhere")
        self.logged("Q2", self.given_at())
        self.assert_row_after("open")

    def test_newest_line_has_other_words(self):
        self.pair(logged=False)
        self.logged("Q2", self.given_at())
        self.logged("Q2", self.given_at(), words="b")
        self.assert_row_after("open")

    def lost_write(self, **differs):
        """Join the pair, then put the desk file back as it was before the join."""
        self.pair(logged=False, **differs)
        with open(self.goal) as f:
            before = f.read()
        self.doctor()
        with open(self.goal, "w") as f:
            f.write(before)

    def test_overtaken_copy_after_a_lost_write(self):
        self.lost_write(status="overtaken", question="May I fix the typo, once mesh Q2 is settled?")
        self.assert_row_after("open")

    def test_open_copy_of_another_question_after_a_lost_write(self):
        self.lost_write(status="open", question="May I fix the typo, once mesh Q2 is settled?")
        given = mesh.now()
        mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
            row, WORDS, {"via": "desk"}, stamp=given, recorded=True))
        self.logged("Q2", given)
        out = self.assert_row_after("answered")
        self.assertEqual([i["status"] for i in self.items() if i["id"] in ("Q2", OLD)], ["open"], out)

    def test_closed_row_joined_in_this_run(self):
        given = mesh.now()
        self.pair(logged=False, status="open")
        mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
            row, WORDS, {"via": "desk"}, stamp=given, recorded=True))
        self.logged("Q2", given)
        self.assert_row_after("open")

    def test_line_under_the_old_id_only_stops_the_reopen(self):
        given = mesh.now()
        mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
            row, WORDS, {"via": "desk"}, stamp=given, recorded=True))
        mesh.update_decision("Q2", lambda row: row.update(aliases=[OLD]))
        self.logged(OLD, given)
        out = self.assert_row_after("answered")
        self.assertEqual([i["status"] for i in self.items() if i["id"] == "Q2"], ["open"], out)

    def test_taken_back_answer_does_not_count_as_logged(self):
        def answer(at):
            mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
                row, WORDS, {"via": "desk"}, stamp=at, recorded=True))

        answer("2026-12-20T10:00:00Z")
        self.logged("Q2", "2026-12-20T10:00:00Z")
        mesh.update_decision("Q2", lambda row: mesh.reopen_decision(row, "2026-12-21T10:00:00Z", by="doctor"))
        answer("2026-12-22T10:00:00Z")
        self.assert_row_after("open")


class Answered(Base):
    def assert_closed(self):
        out = self.doctor()
        row = self.rows()["Q2"]
        self.assertEqual((row["status"], row["answer"]), ("answered", WORDS), out)
        self.assertNotIn(LEFT_OPEN, out)
        import fleet_watch_repos as watch_repos
        self.assertTrue(watch_repos._authentic(row)[0], out)
        self.unchanged_by_more_runs()

    def test_answered_pair_is_closed(self):
        self.pair()
        self.assert_closed()

    def test_answer_logged_under_the_calls_own_id(self):
        self.pair(logged=False, drop=("options",))
        self.logged("Q2", self.given_at())
        self.assert_closed()

    def test_a_later_line_of_another_kind_does_not_matter(self):
        self.pair(logged=False)
        self.logged("Q2", self.given_at())
        with open(mesh.decisions_log_path(), "a") as f:
            f.write(json.dumps({"id": "Q2", "action": "noted", "verbatim": "b"}) + "\n")
        self.assert_closed()

    def test_a_pair_never_joined_is_repaired_as_before(self):
        self.pair(logged=False, status="answered-elsewhere")
        self.desk_file(lambda items: [i.update(id="Q2") for i in items if i["id"] == OLD])
        out = self.doctor()
        self.assertEqual(self.rows()["Q2"]["status"], "answered-elsewhere", out)


class JoinedBefore(Base):
    """An older kit joined the two records and stopped there: the call is open, its desk copy closed."""

    def joined(self, **differs):
        self.pair(**differs)
        mesh.update_decision("Q2", lambda row: row.update(aliases=[OLD]))
        self.desk_file(lambda items: [i.update(id="Q2", aliases=[OLD]) for i in items if i["id"] == OLD])

    def assert_open(self, named):
        for run in (1, 2, 3):
            out = self.doctor()
            self.assertEqual(self.rows()["Q2"]["status"], "open", (run, out))
            self.assertIn("Q2", [c["id"] for c in decisions.open_cards()[0]], out)
            self.assertEqual([i["status"] for i in self.items() if i["id"] == "Q2"], ["open"], out)
            if run == 1:
                self.assertIn(named, out)

    def test_joined_before_case_1(self):
        self.joined(logged=False)
        self.assert_open(LEFT_OPEN)

    def test_joined_before_case_2(self):
        self.joined()  # logged under the old id, and no run here joined the two
        self.assert_open(LEFT_OPEN)

    def test_joined_before_case_3(self):
        self.joined(logged=False, status="answered-elsewhere")
        self.assert_open(LEFT_OPEN)

    def test_joined_before_with_answer(self):
        self.joined(logged=False)
        self.logged("Q2", [i for i in self.items() if i["id"] == "Q2"][0]["answeredAt"])
        out = self.doctor()
        self.assertEqual(self.rows()["Q2"]["status"], "answered", out)


class Overtaken(Base):
    """A desk copy closed as overtaken closes the call only when it asks what the call asks."""

    def run_pair(self, **differs):
        self.pair(logged=False, status="overtaken", **differs)
        self.desk_file(lambda items: [i.pop("answer", None) for i in items if i["id"] == OLD])
        return self.doctor()

    def test_overtaken_same_question(self):
        out = self.run_pair()
        self.assertEqual(self.rows()["Q2"]["status"], "overtaken", out)

    def test_overtaken_other_question(self):
        out = self.run_pair(question="May I fix the typo, once mesh Q2 is settled?")
        self.assertEqual(self.rows()["Q2"]["status"], "open", out)
        self.assertEqual([i["status"] for i in self.items() if i["id"] == "Q2"], ["open"], out)
        self.assertIn(LEFT_OPEN, out)
        self.unchanged_by_more_runs()


class OldPair(Base):
    """Pairs that an older kit closed, with no logged answer."""

    def closed_row(self, **fields):
        mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
            row, WORDS, {"via": "doctor", "givenAt": mesh.now()}, recorded=True))
        mesh.update_decision("Q2", lambda row: row.update(fields))

    def assert_stays_closed(self):
        row = self.rows()["Q2"]
        for run in (1, 2):
            out = self.doctor()
            now = self.rows()["Q2"]
            self.assertEqual((now["status"], now["answer"], now["answeredAt"]),
                             ("answered", WORDS, row["answeredAt"]), (run, out))
            self.assertNotIn("Q2", [c["id"] for c in decisions.open_cards()[0]], out)
            self.assertNotIn("open", [i["status"] for i in self.items() if i["id"] in ("Q2", OLD)], out)
            self.assertNotIn("reopened", out)
            self.assertNotIn(LEFT_OPEN, out)
            self.assertEqual(self.inbox("lane-a"), [], out)

    def test_joined_pair_stays_closed(self):
        self.pair(logged=False)
        self.closed_row(aliases=[OLD])
        with open(self.goal) as f:
            goal = json.load(f)
        for item in goal.get("openCalls") or goal.get("openForHuman"):
            if item["id"] == OLD:
                item.update(id="Q2", aliases=[OLD])
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        self.assert_stays_closed()

    def test_pair_never_joined_stays_closed(self):
        self.pair(logged=False)
        self.closed_row()
        self.assert_stays_closed()


class DeskStillOpen(Base):
    """The store row is answered and the desk copy under the same id still says open."""

    def answered_row(self, by):
        given = mesh.now()
        mesh.update_decision("Q2", lambda row: mesh.set_decision_answer(
            row, WORDS, {"via": "desk"}, stamp=given, recorded=True))
        if by:
            self.logged("Q2", given, by=by)
        return given

    def states(self):
        return self.rows()["Q2"]["status"], [i["status"] for i in self.items() if i["id"] == "Q2"]

    def assert_two_runs(self, row, desk, named):
        for run in (1, 2, 3):
            out = self.doctor()
            self.assertEqual(self.states(), (row, [desk]), (run, out))
            self.assertEqual(self.inbox("lane-a"), [], out)
            if run == 1:
                self.assertIn(named, out)

    def test_desk_case_1(self):
        self.answered_row(mesh.desk_name())
        self.assert_two_runs("answered", "answered", "stale Q2 closed on the desk")

    def assert_closes(self):
        for run in (1, 2):
            out = self.doctor()
            self.assertEqual(self.states(), ("answered", ["answered"]), (run, out))
        self.assertNotIn("stale Q2", out)

    def assert_added_words_close_it(self):
        self.assertIn("add words to that answer to close it", self.doctor())
        mesh.amend_decision("Q2", "and today")
        self.assert_closes()

    def assert_reopens_and_his_answer_closes_it(self):
        self.assert_two_runs("open", "open", "stale Q2 reopened")
        self.assertNotIn("stale Q2", self.doctor())
        self.assertEqual([e["answer"] for e in mesh.get_decision("Q2")["earlierAnswers"]], [WORDS])
        p = self.fleet("pick", "Q2", "b")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_closes()

    def test_desk_case_2(self):
        self.answered_row("lane-a")
        self.assert_reopens_and_his_answer_closes_it()

    def test_desk_case_3(self):
        self.answered_row(None)
        self.assert_two_runs("open", "open", "stale Q2 reopened")

    def test_desk_case_4(self):
        """The newest logged line has other words than the row."""
        given = self.answered_row(mesh.desk_name())
        self.logged("Q2", given, words="b")
        self.assert_two_runs("answered", "open", "stale Q2 left as it is")
        self.assert_added_words_close_it()

    def test_desk_case_5(self):
        """The logged line is under an id that only the desk item lists."""
        given = self.answered_row(None)
        self.logged("Q901", given)
        self.desk_file(lambda items: [i.update(aliases=["Q901"]) for i in items if i["id"] == "Q2"])
        self.assert_two_runs("answered", "open", "stale Q2 left as it is")
        self.assert_added_words_close_it()

    def test_desk_case_6(self):
        given = self.answered_row(None)
        self.logged("Q2", given, by=mesh.ELSEWHERE, kind=mesh.ELSEWHERE)
        self.assert_reopens_and_his_answer_closes_it()

    def test_desk_case_7(self):
        given = self.answered_row(None)
        self.logged("Q2", given, kind="made-up")
        self.assert_reopens_and_his_answer_closes_it()

    def test_desk_case_8(self):
        given = self.answered_row(None)
        mesh.update_decision("Q2", lambda row: row.update(status=mesh.ELSEWHERE))
        self.logged("Q2", given, by=mesh.ELSEWHERE, kind=mesh.ELSEWHERE)
        self.assert_reopens_and_his_answer_closes_it()

    def test_desk_case_9(self):
        """The line that decides is the newest one under the row's own id, not the newest of all."""
        given = self.answered_row("lane-a")
        self.logged("Q901", given)
        self.desk_file(lambda items: [i.update(aliases=["Q901"]) for i in items if i["id"] == "Q2"])
        self.assert_reopens_and_his_answer_closes_it()

    def test_desk_case_10(self):
        """The same words, with a label the row does not hold."""
        given = self.answered_row(None)
        self.logged("Q2", given, by=mesh.HUMAN, caller="info-pane")
        self.assert_reopens_and_his_answer_closes_it()


if __name__ == "__main__":
    unittest.main()
