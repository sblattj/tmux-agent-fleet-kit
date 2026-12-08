#!/usr/bin/env python3
"""Calls that stay open while their PR moves to another lane (issue #496), with the real commands."""
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_pr_lanes_grant as grant  # noqa: E402
from pr_lanes_box import AUTHORED, Box, GOAL, ONE, ROOT, TWO  # noqa: E402

DESK = ROOT / "skills" / "running-the-decisions-desk" / "desk.sh"
ACTS = ("Post the reply", "Wait")


class AnswersAcrossLanes(Box, unittest.TestCase):
    rpc = grant.GrantAcrossLanes.rpc
    reader = grant.GrantAcrossLanes.reader
    pick = grant.GrantAcrossLanes.pick

    def setUp(self):
        super().setUp()
        self.env.update(FLEET_TMUX_SOCKET="pr-answers-none", FLEET_WAKE_SPAWN="0", FLEET_NO_DESKS="1",
                        FLEET_GOAL_BIN=str(GOAL))
        self.reader()
        self.on()
        self.start(ONE)
        self.start(TWO)
        self.failing()
        roster = self.get("roster.json")
        for name, role in (("DECIDE", "decide"), ("helper", "worker")):
            roster[name] = {"name": name, "role": role, "status": "live", "cli": "claude", "pane": ""}
        self.put("roster.json", roster)

    def ask(self, lane, key=ONE):
        out = self.rpc("decision_open", lane, question="Post the drafted reply on %s?" % key, options=list(ACTS),
                       subject={"ref": key, "headSha": grant.HEAD, "host": "github"})
        return re.search(r"\bQ\d+", out).group(0)

    def call(self, cid):
        return next(r for r in map(json.loads, self.lines("decisions.jsonl")) if r["id"] == cid)

    def heard(self, cid, *lanes, tag="answer"):
        return [sum(m["text"].startswith("[%s %s" % (tag, cid)) for m in self.inbox(lane)) for lane in lanes]

    def move(self):
        self.dedicate()
        own = self.owner()
        self.assertNotEqual(own, AUTHORED)
        return own

    def desk_env(self):
        return dict(self.env, FLEET_NAME="DECIDE", FLEET_ROLE="decide")

    def desk(self, *commands):
        goal = self.state / "desk.goal.json"
        env = dict(self.desk_env(), FLEET_DESK_GOAL=str(goal))
        if not goal.exists():
            subprocess.run([str(GOAL), "new", str(goal), "--goal", "Run the desk"], env=env, check=True,
                           capture_output=True, timeout=30)
        for args in commands:
            p = subprocess.run(["bash", str(DESK), *args], env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_the_answer_reaches_the_new_owner_and_not_the_lane_that_asked(self):
        moved, kept = self.ask(AUTHORED), self.ask(AUTHORED, TWO)
        own = self.move()
        for cid in (moved, kept):
            self.pick(cid, "a")
        self.assertEqual(self.heard(moved, own, AUTHORED), [1, 0])
        self.assertEqual(self.heard(kept, own, AUTHORED), [0, 1], "a PR that did not move")
        self.assertEqual(self.call(moved)["from"], AUTHORED, "the record of who asked stays")
        self.assertEqual(list(self.call(moved)["answerDelivery"]["lanes"]), [own])

    def test_turning_the_feature_off_does_not_lose_the_new_owner(self):
        cid = self.ask(AUTHORED)
        own = self.move()
        (self.state / "watch.json").write_text(json.dumps({"prSweep": {"repos": ["example/one", "example/two"]}}))
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [1, 0])

    def test_there_and_back(self):
        cid = self.ask(AUTHORED)
        own = self.move()
        self.update(own)
        self.lanes("return", ONE, lane=own)
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [0, 1])

    def test_another_asker_still_gets_its_answer(self):
        cid = self.ask(AUTHORED)
        self.assertEqual(self.ask("helper"), cid)
        own = self.move()
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, "helper", AUTHORED), [1, 1, 0])

    def test_a_new_owner_that_asked_too_gets_one_answer(self):
        cid = self.ask(AUTHORED)
        own = self.move()
        self.assertEqual(self.ask(own), cid)
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [1, 0])

    def test_a_move_after_the_answer_is_saved_shows_it_to_the_new_owner(self):
        """The saved receipt keeps its lane. The new owner finds the answer in its brief."""
        cid = self.ask(AUTHORED)
        subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_mesh as m; "
                        "m.mark_decision(sys.argv[2], 'a', answer_delivery=('DECIDE', ''))", str(ROOT / "lib"), cid],
                       env=self.desk_env(), check=True, timeout=30)
        self.assertEqual(self.heard(cid, AUTHORED), [0])
        own = self.move()
        self.run_fleet("decisions", "retry", cid, env=self.desk_env())
        self.assertEqual(self.heard(cid, own, AUTHORED), [0, 1])
        self.assertIn("call %s answered" % cid, self.lanes("brief", ONE, lane=own).stdout)

    def test_only_the_new_owner_refreshes_and_revises(self):
        cid = self.ask(AUTHORED)
        self.rpc("decision_refresh", AUTHORED, id=cid, note="before the move")
        own = self.move()
        before = self.heard(cid, "DECIDE", tag="refreshed")[0]
        change = dict(id=cid, question="Post the shorter reply on %s?" % ONE, why="the thread moved on")
        self.assertIn(own, self.rpc("decision_refresh", AUTHORED, error=True, id=cid, note="late"))
        self.assertIn(own, self.rpc("decision_revise", AUTHORED, error=True, **change))
        self.assertNotIn("rev", self.call(cid))
        self.rpc("decision_refresh", own, id=cid, note="checked again")
        self.assertEqual(self.heard(cid, "DECIDE", tag="refreshed"), [before + 1])
        self.assertEqual(self.call(cid)["refreshedBy"], own)
        self.rpc("decision_revise", own, **change)
        self.assertEqual((self.call(cid)["question"], self.call(cid)["from"]), (change["question"], AUTHORED))
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [1, 0])

    def test_a_refused_answer_asks_the_new_owner_to_check_the_call(self):
        cid = self.ask(AUTHORED)
        own = self.move()
        self.reader("c" * 40)
        counts = [len(self.inbox(lane)) for lane in (own, AUTHORED)]
        row = self.call(cid)
        p = self.run_fleet("decisions", "pick", cid, "--version", grant.grants.mesh.decision_version(row), "a",
                           env=self.desk_env(), rc=None)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.call(cid)["status"], "open")
        self.assertEqual([len(self.inbox(lane)) for lane in (own, AUTHORED)], [counts[0] + 1, counts[1]])
        self.assertIn(cid, self.inbox(own)[-1]["text"])

    def move_during_the_read(self):
        """The PR moves while a lane reads the subject. Returns the new owner."""
        before = (self.state / "pr-loops.json").read_text()
        own = self.move()
        (self.state / "moved.json").write_text((self.state / "pr-loops.json").read_text())
        (self.state / "pr-loops.json").write_text(before)
        reader = self.bin / "gh-reader"
        reader.write_text(reader.read_text().replace("#!/bin/sh\n", '#!/bin/sh\ncp "%s" "%s"\n' % (
            self.state / "moved.json", self.state / "pr-loops.json")))
        return own

    def test_a_lane_that_loses_the_pr_during_its_check_does_not_refresh_the_call(self):
        cid = self.ask(AUTHORED)
        own = self.move_during_the_read()
        self.assertIn("moved to " + own, self.rpc("decision_refresh", AUTHORED, error=True, id=cid, note="late"))
        self.assertNotIn("refreshedAt", self.call(cid))

    def test_a_lane_that_loses_the_pr_during_its_revise_does_not_change_the_call(self):
        cid = self.ask(AUTHORED)
        own = self.move_during_the_read()
        before = self.call(cid)
        self.assertIn("%s is %s's call" % (cid, own), self.rpc(
            "decision_revise", AUTHORED, error=True, id=cid, question="Post the shorter reply on %s?" % ONE, why="late"))
        self.assertEqual(self.owner(), own, "it moved during the read")
        self.assertEqual(self.call(cid), before)

    def revise(self, cid, *args, **kw):
        return self.run_fleet("decisions", "revise", cid, "--question", "Post the shorter reply on %s?" % ONE,
                              "--why", "the thread moved on", *args, **kw)

    def test_a_past_owner_cannot_revise_a_joined_call_from_its_shell(self):
        cid = self.ask("helper")
        self.assertEqual(self.ask(AUTHORED), cid)
        own = self.move()
        before = self.lines("decisions.jsonl")
        for lane in (AUTHORED, "stranger"):
            p = self.revise(cid, env=dict(self.env, FLEET_NAME=lane, FLEET_ROLE="worker"), rc=None)
            self.assertNotEqual(p.returncode, 0, p.stdout)
            self.assertIn("%s is helper, %s's call" % (cid, own), p.stdout + p.stderr)
        for name in ("helper", own, "DECIDE"):
            p = self.revise(cid, "--by", name, env=dict(self.env, FLEET_NAME=AUTHORED, FLEET_ROLE="worker"), rc=None)
            self.assertNotEqual(p.returncode, 0, p.stdout)
            self.assertIn("can't revise as " + name, p.stdout + p.stderr)
        self.assertEqual(self.lines("decisions.jsonl"), before)
        self.revise(cid, env=dict(self.env, FLEET_NAME=own, FLEET_ROLE="worker"))
        self.assertEqual(self.call(cid)["from"], AUTHORED, "control: the owner")

    def test_the_operator_revising_for_a_past_owner_changes_only_that_lanes_part(self):
        cid = self.ask("helper")
        self.assertEqual(self.ask(AUTHORED), cid)
        own = self.move()
        shell = {k: v for k, v in self.env.items() if k not in ("FLEET_NAME", "FLEET_ROLE")}
        self.revise(cid, "--by", AUTHORED, env=shell)
        other = next(r for r in map(json.loads, self.lines("decisions.jsonl")) if r.get("splitFrom") == cid)
        self.assertEqual((self.call(cid)["from"], other["from"]), (AUTHORED, "helper"))
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, "helper", AUTHORED), [1, 0, 0])

    def test_the_desk_still_revises_a_call(self):
        cid = self.ask(AUTHORED)
        own = self.move()
        self.revise(cid, env=self.desk_env())
        self.assertEqual(self.call(cid)["rev"], 2)
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [1, 0])

    def test_a_call_listed_on_another_pr_follows_the_pr_it_is_about(self):
        cid, moved = self.ask(AUTHORED, TWO), self.ask(AUTHORED)
        self.update(AUTHORED, ONE, build="failing", call=[cid])
        self.update(AUTHORED, TWO, call=[moved])
        own = self.move()
        self.assertIn(cid, self.row(ONE)["calls"])
        self.rpc("decision_refresh", AUTHORED, id=cid, note="still mine")
        self.pick(cid, "a")
        self.pick(moved, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [0, 1])
        self.assertEqual(self.heard(moved, own, AUTHORED), [1, 0], "control: about the PR that moved")
        shown = [[c["id"] for c in json.loads(self.lanes("status", key, "--json").stdout)["prs"][0]["calls"]]
                 for key in (ONE, TWO)]
        self.assertEqual(shown, [[moved], [cid]], "each owner has the call it got the answer to")

    def test_a_call_whose_subject_is_no_pr_goes_by_the_prs_that_list_it(self):
        ids = []
        for q in ("Which colour for the demo?", "How long should the pilot run?", "Who writes the release notes?"):
            out = self.rpc("decision_open", AUTHORED, question=q, options=["one", "two"])
            ids.append(re.search(r"\bQ\d+", out).group(0))
        both, one, issue = ids
        rows = [json.loads(x) for x in self.lines("decisions.jsonl")]
        for r in rows:
            if r["id"] == issue:
                r["subject"] = {"ref": "example/one#900", "state": "open", "host": "github"}  # an issue has no head
        (self.state / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.update(AUTHORED, ONE, build="failing", call=ids)
        self.update(AUTHORED, TWO, call=[both])
        own = self.move()
        for cid in ids:
            self.pick(cid, "a")
        self.assertEqual(self.heard(both, own, AUTHORED), [0, 1], "the asker still owns the other PR")
        self.assertEqual(self.heard(one, own, AUTHORED), [1, 0])
        self.assertEqual(self.heard(issue, own, AUTHORED), [1, 0])

    def test_a_row_that_is_set_aside_is_logged(self):
        cid, other = self.ask(AUTHORED), self.ask(AUTHORED, TWO)
        own = self.move()
        self.edit_row(ONE, branch=7)
        note = "the row of %s is set aside (branch is not text)" % ONE
        for call, logged in ((other, False), (cid, True)):
            p = self.run_fleet("decisions", "pick", call, "--version", grant.grants.mesh.decision_version(self.call(call)),
                               "a", env=self.desk_env())
            self.assertEqual("decision %s: %s" % (call, note) in p.stderr, logged, p.stderr)
        self.assertEqual(self.heard(cid, own, AUTHORED), [0, 1], "the lane that asked")

    def test_the_desks_notices_about_a_call_go_to_the_new_owner(self):
        cid, gone = self.ask(AUTHORED), self.ask(AUTHORED, TWO)
        own = self.move()
        doc = self.get("pr-loops.json")
        doc["loops"][TWO].update(lane=own, pastLanes={AUTHORED: "2099-01-01T00:00:00Z"})
        self.put("pr-loops.json", doc)
        stale = grant.grants.mesh._stale()
        row = dict(self.call(cid), recheckAfter="2030-01-01T00:00:00Z")
        rows = [row if r["id"] == cid else r for r in map(json.loads, self.lines("decisions.jsonl"))]
        (self.state / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.put("decisions-refresh.json", {"rows": [{"id": cid, "state": "pending", "choice": "B", "b": {
            "kind": "stale", "text": "[DECIDE] %s claim c1 changed" % cid}}]})
        for args in (("intake", "RECHECK %s from %s: recheckAfter %s passed" % (cid, AUTHORED, stale.due_iso(row))),
                     ("refresh", "confirm", cid), ("overtaken", gone, "--reason", "the PR was merged")):
            with self.subTest(args[0]):
                counts = [len(self.inbox(lane)) for lane in (own, AUTHORED)]
                self.run_fleet("decisions", *args, env=self.desk_env())
                self.assertEqual([len(self.inbox(lane)) for lane in (own, AUTHORED)], [counts[0] + 1, counts[1]])

    def test_an_addendum_is_recorded_for_the_new_owner(self):
        cid = self.ask(AUTHORED)
        self.pick(cid, "a")
        own = self.move()
        self.desk(("take", cid), ("amend", cid, "after the build is green"))
        line = [r for r in map(json.loads, self.lines("decisions-log.jsonl")) if r.get("amend")][-1]
        self.assertEqual((line["id"], line["relayedTo"]), (cid, [own]))

    def test_the_new_owner_revises_its_part_of_a_joined_call(self):
        cid = self.ask("helper")
        self.assertEqual(self.ask(AUTHORED), cid)
        own = self.move()
        self.rpc("decision_revise", own, id=cid, question="Post the shorter reply on %s?" % ONE, why="the thread moved on")
        mine = self.call(cid)
        other = next(r for r in map(json.loads, self.lines("decisions.jsonl")) if r.get("splitFrom") == cid)
        self.assertEqual((mine["from"], other["from"], other["askers"]), (AUTHORED, "helper", ["helper"]))
        self.assertIn("drafted", other["question"])
        self.pick(cid, "a")
        self.pick(other["id"], "b")
        self.assertEqual(self.heard(cid, own, "helper", AUTHORED), [1, 0, 0])
        self.assertEqual(self.heard(other["id"], own, "helper", AUTHORED), [0, 1, 0])

    def test_an_answer_the_desk_relays_by_hand(self):
        """Told to the old owner, it still reaches the new one. Told to the new one, it isn't sent again."""
        cid, again = self.ask(AUTHORED), self.ask(AUTHORED, TWO)
        own = self.move()
        doc = self.get("pr-loops.json")
        doc["loops"][TWO].update(lane=own, pastLanes={AUTHORED: "2099-01-01T00:00:00Z"})
        self.put("pr-loops.json", doc)
        for call, told in ((cid, AUTHORED), (again, own)):
            with self.subTest(told=told):
                self.run_fleet("send", told, "[answer %s] a: %s" % (call, ACTS[0]), env=self.desk_env())
                self.desk(("take", call), ("answer", call, "a", "--version",
                                           grant.grants.mesh.decision_version(self.call(call)), told))
                self.assertEqual(self.heard(call, own), [1])
                self.assertEqual(list(self.call(call)["answerDelivery"]["lanes"]), [own])

    def test_a_registry_that_cannot_be_read_loses_no_answer(self):
        cid, other = self.ask(AUTHORED), self.ask("helper", TWO)
        own = self.move()
        good = (self.state / "pr-loops.json").read_text()
        (self.state / "pr-loops.json").write_text("{")
        self.pick(cid, "a")
        self.pick(other, "a")
        self.assertEqual(self.heard(cid, own, AUTHORED), [0, 1], "the lane that asked")
        self.assertEqual(self.heard(other, "helper"), [1])
        (self.state / "pr-loops.json").write_text(good)
        self.assertIn("call %s answered" % cid, self.lanes("brief", ONE, lane=own).stdout)
        self.lanes("check", ONE, lane=AUTHORED, rc=3)

    def test_a_box_without_pr_loops_answers_the_asker(self):
        cid = self.ask("helper")
        (self.state / "pr-loops.json").unlink()
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, "helper"), [1])


class NeverOn(Box, unittest.TestCase):
    """Loops run, but PR lanes were never turned on."""
    rpc = grant.GrantAcrossLanes.rpc
    reader = grant.GrantAcrossLanes.reader
    pick = grant.GrantAcrossLanes.pick
    ask, call, heard = (getattr(AnswersAcrossLanes, n) for n in ("ask", "call", "heard"))

    def test_the_loop_lane_that_asked_gets_the_answer(self):
        self.env.update(FLEET_TMUX_SOCKET="pr-answers-none", FLEET_WAKE_SPAWN="0")
        self.reader()
        self.start(ONE)
        lane = self.owner()
        self.assertNotEqual(lane, AUTHORED)
        cid = self.ask(lane)
        self.rpc("decision_refresh", lane, id=cid, note="still holds")
        self.pick(cid, "a")
        self.assertEqual(self.heard(cid, lane), [1])
        self.assertNotIn("pastLanes", self.row())


if __name__ == "__main__":
    unittest.main()
