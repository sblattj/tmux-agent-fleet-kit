#!/usr/bin/env python3
"""Issue #1172: Codex and OpenCode begin the next turn of a goal by themselves, also after `fleet-goal wait`. An accepted wait
stops the goal, and whatever ends the wait starts it again. The wait, the message, the re-arm and the state each CLI keeps on
disk are the real ones; only the last step into the CLI (a typed /goal, a POST) is played, and it changes that state.

Run: python3 test/test_goal_wait_pause.py"""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_mesh as mesh  # noqa: E402
import fleet_tools_apply as ap  # noqa: E402
import test_goal_rearm as tgr  # noqa: E402

LIFE = os.path.join(tgr.ROOT, "bin", "fleet-lifecycle")
SET_GOAL = ap.codex.set_goal  # each test plays it, but for the one about it
HAS = hasattr(ap, "wait_stop")  # red runs: the kit before the change has no such step, and its lanes just go on


class Lane:
    """The rules, for one CLI. The lane is `w`."""
    CLI = None

    def setUp(self):
        super().setUp()
        self.sent, self.deaf, self.spawned, self.started, self.box, self.unsent = [], False, [], [], "", False
        self.env2 = {"CODEX_HOME": os.path.join(self.tmp, "codex"), "FLEET_TOOLS_APPLY_SPAWN": "0", "FLEET_TICK_READONLY": "",
                     "HOME": self.tmp, "FLEET_CONFIG_DIR": os.path.join(self.tmp, "config")}
        os.makedirs(self.env2["CODEX_HOME"])
        for p in (mock.patch.dict(os.environ, self.env2), mock.patch.object(ap, "BACK_WAIT", 0.3),
                  mock.patch.object(ap.codex, "_submit", self.typed), mock.patch.object(ap.oc, "_ask", self.posted),
                  mock.patch.object(ap.codex, "take_out", self.taken_out),
                  mock.patch.object(ap.codex, "own_text", lambda pane, text: "" if not self.box else text if self.box == text else None),
                  mock.patch.object(ap.codex, "set_goal", self.set_goal),
                  mock.patch.object(mesh, "_spawn_rearm", lambda to, why, *x: self.spawned.append((to, x)) or why),
                  mock.patch.object(ap, "spawn", lambda lane, verb="run", *x: self.started.append((verb, lane) + x)),
                  mock.patch.object(mesh, "wake", lambda *a, **k: ("fake", True, "")),
                  mock.patch.object(mesh, "reopen_or_heal", self.reopened)):
            p.start()
            self.addCleanup(p.stop)
        self.edit(w=self.fresh("ses_1"), kiro={"name": "kiro", "cli": "kiro", "mode": "goal", "pane": "%6", "session_id": "k"},
                  agy={"name": "agy", "cli": "agy", "mode": "goal", "pane": "%7", "session_id": "a"})
        self.goal_is("active")

    def fresh(self, sid):
        return {"name": "w", "cli": self.CLI, "mode": "goal", "pane": "%5", "session_id": sid, "dir": self.tmp, "port": 4099,
                "status": "live", "goalFile": self.goal}

    # ---- the CLI ----
    def goal_is(self, state, gid="g", sid="ses_1"):
        self.words = {"active": "active", "stopped": "paused", "met": "complete"}
        if self.CLI == "codex":
            with contextlib.closing(sqlite3.connect(os.path.join(self.env2["CODEX_HOME"], "goals_1.sqlite"))) as db, db:
                db.execute("create table if not exists thread_goals(thread_id primary key, status, objective, goal_id)")
                db.execute("delete from thread_goals where thread_id=?", (sid,))
                if state:
                    db.execute("insert into thread_goals values(?,?,?,?)", (sid, self.words[state], "x", gid))
            return
        f = ap.goal_state.state_file(self.tmp, sid)
        os.makedirs(os.path.dirname(f), exist_ok=True)
        entry = {"goalId": gid, "sessionID": sid}
        entry.update({"stopped": {"stopped": True}, "met": {"terminalState": "completed"}}.get(state, {}))
        with open(f, "w", encoding="utf-8") as fh:
            json.dump({"goals": [entry] if state else []}, fh)

    def goal_now(self):
        return ap._goal("w", self.row())[0]

    def command(self, word):
        self.sent.append(word)
        if not self.deaf:
            self.goal_is({"halt": "stopped", "resume": "active"}[word], ap._goal("w", self.row())[1], self.row()["session_id"])

    def typed(self, pane, command, wait, permitted, before_typing=None, running=False, entering=None):
        if not permitted() or self.box:
            raise RuntimeError("the Codex input box is not empty")
        if before_typing:
            before_typing()
        if self.unsent:
            self.box = command
            raise RuntimeError("Codex didn't take it")
        if entering:
            entering()
        self.command({"pause": "halt"}.get(command.split()[1], command.split()[1]))

    def taken_out(self, pane, text, permitted):
        was, self.box = self.box, "" if self.box == text else self.box
        return None if self.box else "cleared" if was else "gone"

    def posted(self, port, path, end, body=None, connected=None, **k):
        if connected:
            connected()
        self.command(body["arguments"])

    def set_goal(self, name, pane, cond, *a, before_typing=None, **k):
        if before_typing:
            before_typing()
        self.sent.append("typed the goal")
        self.goal_is("active", "new", self.row()["session_id"])

    # ---- the fleet ----
    def edit(self, **rows):
        with open(os.path.join(self.state, "roster.json"), encoding="utf-8") as f:
            r = json.load(f)
        r.update(rows)
        with open(os.path.join(self.state, "roster.json"), "w", encoding="utf-8") as f:
            json.dump(r, f)

    def row(self, name="w", **patch):
        r = mesh.load_roster()[name]
        if patch:
            r.update(patch)
            self.edit(**{name: r})
        return r

    def note(self):
        return self.row().get("toolsHalt")

    def reopened(self, frm, to, entry):
        return "reopened", self.row(status="live"), ""

    def goal_wait(self, *more, name="w", ok=True):
        p = subprocess.run([tgr.GOAL, "wait", self.goal, *more], env=dict(os.environ, FLEET_NAME=name), capture_output=True, text=True)
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p.stdout

    def stop_it(self):
        if HAS and self.note():
            ap.wait_stop("w", self.note()["id"])

    def waits(self, *more):
        self.goal_wait(*more)
        self.stop_it()
        if HAS:
            self.assertEqual((self.goal_now(), self.sent, self.note().get("stopped")), ("stopped", ["halt"], True))
        else:
            self.goal_is("stopped")  # red runs: as if the wait had stopped it
        self.sent.clear()

    def settle(self):
        """What the kit started runs now, and fleet tick looks a few times."""
        for _ in range(3):
            jobs, self.spawned[:] = list(self.spawned), []
            for to, _x in jobs:
                mesh.goal_rearm(to, recorded="--recorded" in _x, owed="--owed" in _x)
            self.tick()

    def tick(self):
        self.started.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ap.tick()
            mesh.rearm_tick_lines()
        for verb, lane, *_x in list(self.started):
            if verb == "run":
                ap.goal_back(lane)
        return out.getvalue()

    def goes_on(self):
        self.settle()
        self.assertEqual((self.goal_now(), self.sent), ("active", ["resume"]))
        self.assertIsNone(self.note())

    def stays(self, state="stopped"):
        self.settle()
        self.assertEqual((self.goal_now(), self.sent), (state, []))

    def answer(self):
        mesh.deliver("DECIDE", "w", "Q7 answered: a")

    def to_route(self):
        return [m["text"] for m in mesh.read_inbox("ROUTE", all_msgs=True)]

    # ---- the wait begins ----
    def test_an_accepted_wait_stops_the_goal_and_notes_it_first(self):
        self.goal_wait()
        self.assertEqual((self.goal_now(), self.note()["goal"], self.note()["wait"], "stopped" in self.note()),
                         ("active", "g", mesh.read_goal_wait("w")["at"], False))
        self.stop_it()
        self.assertEqual((self.goal_now(), self.sent, self.note()["stopped"]), ("stopped", ["halt"], True))
        self.sent.clear()
        for _ in range(8):  # nothing happens while it waits
            self.stays()

    def test_a_refused_wait_stops_nothing(self):
        with open(self.goal, encoding="utf-8") as f:
            d = json.load(f)
        d["openCalls"] = []
        with open(self.goal, "w", encoding="utf-8") as f:
            json.dump(d, f)
        self.goal_wait(ok=False)
        self.assertIsNone(self.note())
        self.stays("active")

    def test_a_goal_that_does_not_run_is_not_noted(self):
        for state in ("stopped", "met"):
            with self.subTest(state):
                self.goal_is(state)
                self.goal_wait()
                self.assertIsNone(self.note())

    # ---- the wait ends ----
    ENDS = {
        "an answered call": ((), lambda s: s.answer()),
        "a message from ROUTE": ((), lambda s: mesh.deliver("ROUTE", "w", "go on")),
        "a message from AUTH that names the call": ((), lambda s: mesh.deliver("AUTH", "w", "Q7 is fixed")),
        "a hold on ROUTE": (("--on", "ROUTE", "--reason", "GO"), lambda s: mesh.deliver("ROUTE", "w", "GO")),
        "a hold on somebody outside": (("--on", "outside", "--reason", "a push"), lambda s: mesh.deliver("ROUTE", "w", "it was pushed")),
        "its goal file changed": ((), lambda s: os.utime(s.goal, (time.time() + 60,) * 2)),
        "its marker is gone": ((), lambda s: os.remove(mesh.goal_wait_path("w"))),
    }

    def each_end(self, meanwhile):
        for name, (how, end) in self.ENDS.items():
            with self.subTest(name):
                self.edit(w=self.fresh("ses_1"))
                self.sent.clear()
                mesh.drop_owed("w")
                with open(self.goal, encoding="utf-8") as f:
                    d = json.load(f)
                d["openCalls"] = [q for q in d["openCalls"] if q["id"] == "Q7"]
                if how:
                    d["openCalls"] = []
                else:
                    d["openCalls"] = [{"id": "Q7", "question": "which?", "status": "open", "blocks": ["P2", "G1-land"]}]
                with open(self.goal, "w", encoding="utf-8") as f:
                    json.dump(d, f)
                self.goal_is("active")
                self.waits(*how)
                meanwhile()
                end(self)
                if self.row()["status"] != "live":  # no message came: ROUTE opens it
                    self.row(status="live")
                self.goes_on()

    def test_every_end_starts_it_with_the_lane_up(self):
        self.each_end(lambda: None)

    def test_every_end_starts_it_after_a_park(self):
        self.each_end(lambda: self.row(status="parked", parkedAt=mesh.now()))

    def test_every_end_starts_it_in_a_new_pane(self):
        self.each_end(lambda: self.row(pane="%15", port=5000))  # moved or restarted on its own session

    def test_the_wake_of_a_pr_loop(self):
        self.waits()
        m = mesh.read_goal_wait("w")
        mesh._write_json_atomic(mesh.goal_wait_path("w"), dict(m, prLoop="own/repo#7", calls=[], holds={}))
        mesh.deliver("fleet", "w", "PR-LOOP WAKE own/repo#7: new commits")
        self.goes_on()

    def test_the_lane_reads_the_message_too(self):
        self.waits()
        self.answer()
        self.goes_on()
        self.assertIn("Q7 answered: a", [m["text"] for m in mesh.read_inbox("w", all_msgs=True)])

    def test_chatter_starts_nothing(self):
        self.waits()
        mesh.deliver("other", "w", "hello")
        self.stays()

    def test_a_start_of_the_lane_that_asks_for_its_goal(self):
        self.waits()
        with contextlib.redirect_stdout(io.StringIO()):
            ap.main(["goal-back", "w"])
        self.goes_on()

    # ---- two at once ----
    def test_the_answer_comes_before_the_stop_is_sent(self):
        self.goal_wait()
        self.answer()
        self.stop_it()
        self.settle()
        self.assertEqual((self.goal_now(), self.note()), ("active", None))
        self.assertNotIn("halt", self.sent)

    def test_the_answer_comes_while_the_stop_is_sent(self):
        self.goal_wait()
        real, done = self.command, threading.Event()

        def command(word):
            if word == "halt":  # before the goal has stopped: the stop isn't over then, on OpenCode it runs in a thread
                self.answer()
                self.assertIn("another re-arm", mesh.goal_rearm("w", recorded=True))
                self.spawned.clear()
                done.set()
            real(word)
        with mock.patch.object(self, "command", command):
            self.stop_it()
            self.assertTrue(done.is_set())
            self.settle()
        self.assertEqual((self.goal_now(), self.sent, self.note()), ("active", ["halt", "resume"], None))

    def test_a_second_wait_right_after_the_first(self):
        self.waits()
        self.answer()
        self.goes_on()
        self.sent.clear()
        time.sleep(1.1)  # the marker's time has whole seconds
        self.waits()
        self.answer()
        self.goes_on()

    def test_a_second_wait_while_the_first_stop_is_sent(self):
        for end in (self.answer, lambda: os.utime(self.goal, (time.time() + 60,) * 2)):
            with self.subTest(end):
                self.goal_is("active")
                self.goal_wait()
                first, real = self.note()["id"], self.command
                time.sleep(1.1)

                def command(word):
                    if word == "halt":
                        self.goal_wait()
                    real(word)
                # a longer limit for this test: its own step takes over 0.3 s on a busy machine. It ends as soon as the goal has stopped
                with mock.patch.object(self, "command", command), mock.patch.object(ap, "BACK_WAIT", 30):
                    ap.wait_stop("w", first)
                ap.wait_stop("w", self.note()["id"])
                self.assertEqual((self.goal_now(), self.sent, self.note().get("stopped")), ("stopped", ["halt"], True))
                self.assertEqual(self.note()["wait"], mesh.read_goal_wait("w")["at"])
                self.sent.clear()
                end()
                self.goes_on()
                self.sent.clear()
                time.sleep(1.1)

    def test_a_second_wait_just_before_the_first_stop_looks(self):
        self.goal_wait()
        first, real = self.note(), ap._goal_command
        time.sleep(1.1)

        def command(*a):
            got = real(*a)
            self.goal_wait()  # after its look, and before it takes its note away
            return got
        w = mesh.read_goal_wait("w")
        os.remove(mesh.goal_wait_path("w"))  # so that the look says no
        with mock.patch.object(ap, "_goal_command", command):
            ap.wait_stop("w", first["id"])
        self.assertNotEqual(self.note()["wait"], w["at"])
        self.stop_it()
        self.assertEqual((self.goal_now(), self.note()["stopped"]), ("stopped", True))

    def test_a_stop_that_lands_late_keeps_its_note(self):
        self.goal_wait()
        self.deaf = True
        self.stop_it()
        self.assertEqual((self.goal_now(), self.note().get("sent")), ("active", True))
        self.goal_is("stopped")
        self.deaf = False
        time.sleep(1.1)
        self.goal_wait()
        self.stop_it()
        self.sent.clear()
        self.answer()
        self.goes_on()

    def test_an_add_that_comes_while_the_stop_is_sent(self):
        self.goal_wait()
        note = self.note()
        m = ap.new_mark(["browser"], ["T7"], "why", "route:x", [], None)
        self.row(toolsPending=m)
        with mock.patch.object(ap, "agreed", lambda *a, **k: None), mock.patch.object(ap, "_facts", lambda lane: {"turn": "open"}), \
                mock.patch.object(ap, "closeable", lambda *a, **k: ("it is in a turn", None)):
            self.assertFalse(ap._may_halt("w", self.row(), m))
            self.row(toolsHalt=None)
            self.assertTrue(ap._may_halt("w", self.row(), m), "control: without the note")
            self.row(toolsHalt=note)  # it came right after that look
            self.assertEqual(ap._halt("w", m)[0], "it is in a turn")
        self.assertEqual((self.sent, self.note()), ([], note))
        self.assertFalse(self.row()["toolsPending"].get("halted"))
        self.row(toolsPending=None)
        self.stop_it()
        self.sent.clear()
        self.answer()
        self.goes_on()

    def test_a_second_wait_while_it_is_stopped_keeps_it_so(self):
        self.waits()
        time.sleep(1.1)
        self.goal_wait()
        self.assertEqual((self.note()["wait"], self.note()["stopped"], self.started), (mesh.read_goal_wait("w")["at"], True, []))
        self.stays()
        self.answer()
        self.goes_on()

    def test_two_calls_and_one_is_answered(self):
        """As for every CLI, an answer to one of them brings the lane back; it does what it can and waits again."""
        with open(self.goal, encoding="utf-8") as f:
            d = json.load(f)
        d["openCalls"].append({"id": "Q8", "question": "and?", "status": "open", "blocks": ["P2"]})
        with open(self.goal, "w", encoding="utf-8") as f:
            json.dump(d, f)
        self.waits()
        self.answer()
        self.goes_on()

    # ---- a person ----
    def test_a_goal_a_person_paused_before_the_wait(self):
        self.goal_is("stopped")
        self.goal_wait()
        self.answer()
        self.stays()
        self.assertEqual(len([t for t in self.to_route() if "a person stopped its goal" in t]), 1)

    def test_a_goal_a_person_cleared_or_changed_while_it_waits(self):
        for gid, state in ((None, None), ("theirs", "stopped")):
            with self.subTest(state):
                self.edit(w=self.fresh("ses_1"))
                self.goal_is("active")
                self.sent.clear()
                self.waits()
                self.goal_is(state, gid)
                self.answer()
                self.stays("gone" if state is None else state)
                self.assertIsNone(self.note())

    def test_a_goal_a_person_cleared_before_the_wait(self):
        """The first wait, or one right after a wait in which it was cleared. By hand it can still be set again."""
        for first in (lambda: None, lambda: (self.goal_is("active"), self.waits(), time.sleep(1.1))):
            with self.subTest(first):
                first()
                self.goal_is(None)
                self.goal_wait()
                self.assertEqual(self.started, [("wait-stop", "w", self.note()["id"])] if self.started else [])
                self.started.clear()
                self.tick()
                self.answer()
                self.stays("gone")
                self.assertIsNone(self.note())
        if self.CLI == "codex":
            self.assertTrue([t for t in self.to_route() if "a person cleared its goal" in t])
            out = mesh.goal_rearm_now("w", out=io.StringIO())
            self.assertEqual((out[0], self.goal_now(), self.sent), (0, "active", ["typed the goal"]), out)

    def test_a_goal_a_person_cleared_stays_so_when_the_goal_file_changes_before_the_answer(self):
        self.waits()
        self.goal_is(None)
        time.sleep(1.1)
        with open(self.goal, encoding="utf-8") as f:
            doc = json.load(f)
        with open(self.goal, "w", encoding="utf-8") as f:
            json.dump(dict(doc, nextAction="something else"), f)
        self.settle()
        self.assertIsNone(self.note())
        self.answer()
        self.stays("gone")

    def test_a_goal_a_person_resumed_is_left_alone(self):
        self.waits()
        self.goal_is("active")
        self.stays("active")
        self.assertIsNone(self.note())

    def test_a_goal_a_person_resumed_and_then_cleared_or_changed(self):
        """The kit's note is gone by then, and the answer must not set the old goal again."""
        for what in ("cleared", "theirs, and met"):
            with self.subTest(what):
                self.edit(w=self.fresh("ses_1"))
                self.goal_is("active")
                self.sent.clear()
                self.waits()
                self.goal_is("active", *(["theirs"] if "theirs" in what else []))
                self.settle()
                self.assertIsNone(self.note())
                self.goal_is("met" if "theirs" in what else None, "theirs")
                self.answer()
                self.settle()
                self.assertEqual((self.goal_now() == "active", self.sent), (False, []))
                time.sleep(1.1)

    def test_a_goal_that_is_blocked_after_the_kit_started_it_early_is_still_started_by_the_answer(self):
        """Active after the kit's stop isn't always a person's doing: the kit's own start can land late."""
        self.waits()
        self.goal_is("active")
        self.settle()
        self.assertIsNone(self.note())
        self.assertTrue(mesh.read_goal_wait("w"), "the wait still stands")
        if self.CLI == "codex":
            with contextlib.closing(sqlite3.connect(os.path.join(self.env2["CODEX_HOME"], "goals_1.sqlite"))) as db, db:
                db.execute("update thread_goals set status='blocked'")
            self.answer()
            self.settle()
            self.assertEqual((self.goal_now(), self.sent), ("active", ["typed the goal"]))

    def test_a_goal_a_person_changes_before_the_stop_is_sent(self):
        self.goal_wait()
        self.goal_is("active", "theirs")
        self.stop_it()
        self.stays("active")

    # ---- the rest of the kit ----
    def test_a_fresh_session_is_not_that_goal(self):
        self.waits()
        self.row(session_id="ses_2")
        self.goal_is("stopped", "h", "ses_2")
        self.stays()
        self.assertIsNone(self.note())

    def brought(self, ids=()):
        """The end of an add: the lane is told that it has the tool. -> what its inbox got"""
        self.row(toolsPending=ap.new_mark(["browser"], list(ids), "why", "route:x", [], None))
        os.makedirs(os.path.dirname(mesh._inbox_path("w")), exist_ok=True)
        with open(mesh._inbox_path("w"), "a+", encoding="utf-8") as f:
            f.seek(0)
            before = len(f.readlines())
        ap._tell("w")
        self.row(toolsPending=None)
        with open(mesh._inbox_path("w"), encoding="utf-8") as f:
            return [json.loads(x)["from"] for x in f.readlines()[before:]]

    def test_a_tool_that_comes_while_it_waits_for_something_else_is_no_answer(self):
        self.waits()
        note = self.note()
        self.assertEqual(self.brought(), ["fleet"])
        self.assertEqual((self.spawned, self.note()), ([], note))
        self.stays()
        self.answer()
        self.goes_on()

    def test_the_tool_it_asked_for_ends_its_wait(self):
        self.waits()
        self.assertEqual(self.brought(["T7"]), ["ROUTE"])
        self.goes_on()

    def test_a_tool_that_comes_while_it_waits_for_route_ends_that_wait(self):
        self.waits("--on", "ROUTE", "--reason", "a browser, please")  # it may well be this one
        self.assertEqual(self.brought(), ["ROUTE"])
        self.goes_on()

    def test_an_add_that_stopped_it_starts_it(self):
        self.goal_wait()
        self.row(toolsHalt={"id": "add", "at": time.time(), "goal": "g", "stopped": True})
        self.goal_is("stopped")
        ap.wait_pause("w")
        self.assertEqual(self.note()["id"], "add")
        self.answer()
        jobs, self.spawned[:] = list(self.spawned), []
        self.assertEqual(len(jobs), 1)
        self.assertIn("the add that stopped its goal", mesh.goal_rearm("w", recorded=True))
        self.assertEqual(self.sent, [])
        self.goes_on()

    def test_fleet_pause_holds_the_start(self):
        self.waits()
        self.answer()
        with mock.patch.object(mesh, "_rearm_pause", lambda: "the fleet is paused"):
            for to, _x in list(self.spawned):
                self.assertIn("still owed", mesh.goal_rearm(to, recorded=True))
        self.assertEqual((self.goal_now(), self.sent), ("stopped", []))
        self.goes_on()

    def test_a_start_that_fails_is_told_once_and_shown_until_it_is_solved(self):
        self.waits()
        self.deaf = True
        self.answer()
        for _ in range(4):
            self.settle()
        told = [t for t in self.to_route() if "fleet goal-rearm w" in t]
        self.assertEqual((len(told), len(self.sent)), (1, ap.BACK_TRIES))
        self.assertIn("The goal of w was stopped", told[0])
        for status in ("live", "parked"):
            self.row(status=status)
            self.assertIn("TOOLS The goal of w", self.tick())
        self.row(status="live")
        self.deaf = False
        self.sent.clear()
        out = mesh.goal_rearm_now("w", out=io.StringIO())
        self.assertEqual((out[0], self.goal_now(), self.sent), (0, "active", ["resume"]), out)
        self.assertEqual((self.tick(), self.note()), ("", None))

    def test_a_start_that_fails_before_a_park_is_told_too(self):
        self.waits()
        self.deaf = True
        self.answer()
        self.settle()
        self.assertLess(self.note()["tries"], ap.BACK_TRIES)
        self.row(status="parked")
        for _ in range(3):
            out = self.tick()
        told = [t for t in self.to_route() if "The goal of w was stopped" in t]
        self.assertEqual((len(told), "reopen w starts it" in told[0], "TOOLS The goal of w" in out), (1, True, True))
        self.deaf = False
        self.sent.clear()
        self.row(status="live")
        ap.main(["goal-back", "w"])
        self.assertEqual((self.goal_now(), self.sent, self.note()), ("active", ["resume"], None))

    def test_a_lane_that_goes_down_right_before_the_first_start_is_told_too(self):
        self.waits()
        real = mesh._spend_owed

        def spend(*a):
            got = real(*a)
            self.row(status="parked")
            return got
        self.answer()
        with mock.patch.object(mesh, "_spend_owed", spend):
            mesh.goal_rearm("w", recorded=True)
        self.spawned.clear()
        self.assertEqual((self.goal_now(), self.sent, self.note()["tries"]), ("stopped", [], 0), "control: it had no try")
        out = [self.tick() for _ in range(3)][-1]
        told = [t for t in self.to_route() if "The goal of w was stopped" in t]
        self.assertEqual((len(told), "reopen w starts it" in told[0] if told else None, "TOOLS The goal of w" in out), (1, True, True))
        self.row(status="live")
        self.settle()
        self.assertEqual((self.goal_now(), self.sent, self.note()), ("active", ["resume"], None))

    def test_a_second_wait_whose_start_fails_is_told_as_well(self):
        self.waits()
        first = self.note()["id"]
        self.deaf = True
        os.remove(mesh.goal_wait_path("w"))
        for _ in range(4):
            self.settle()
        time.sleep(1.1)
        self.goal_wait()
        self.stop_it()
        self.assertEqual(self.note()["id"], first, "control: the same stop, for another wait")
        os.remove(mesh.goal_wait_path("w"))
        for _ in range(4):
            self.settle()
        self.assertEqual(len([t for t in self.to_route() if "The goal of w was stopped" in t]), 2)

    def test_a_running_goal_of_a_parked_lane_is_not_told_as_stopped(self):
        self.waits()
        self.deaf = True
        self.answer()
        self.settle()
        self.row(status="parked")
        for state in ("active", "met", None):
            self.goal_is(state)
            self.assertEqual((self.tick(), [t for t in self.to_route() if "The goal of w was stopped" in t]), ("", []), state)

    def test_a_waiting_lane_whose_pane_died_is_brought_back(self):
        plan = [LIFE, "restore", "--dry-run", "--json"]
        self.waits()
        self.row(pane="")

        def says():
            p = subprocess.run(plan, env=dict(os.environ), capture_output=True, text=True, timeout=120)
            return "stopped while it waits" in p.stdout, p.stdout + p.stderr
        self.assertTrue(says()[0], says()[1])
        note = self.note()
        self.row(toolsHalt=dict(note, sid="ses_0"))
        self.assertFalse(says()[0], "the note is of another session")
        self.row(toolsHalt=None)
        self.assertFalse(says()[0], "control: a person stopped it")

    def test_a_waiting_lane_is_not_listed_as_finished(self):
        self.waits()
        old = "2026-01-01T00:00:00Z"
        self.row(status="parked", parkedAt=old, launched=old, lastUsed=old)

        def listed():
            p = subprocess.run([LIFE, "cleanup"], env=dict(os.environ, FLEET_STALE_SECS="1"), capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            return any(ln.split()[:2] == ["STALE", "w"] for ln in p.stdout.splitlines())
        self.assertFalse(listed())
        os.remove(mesh.goal_wait_path("w"))
        self.assertTrue(listed(), "control: one that doesn't wait is")


class Codex(Lane, tgr.RearmBase):
    CLI = "codex"

    def test_text_in_the_box_stays_and_the_goal_starts_later(self):
        self.waits()
        self.box = "half a sentence"
        self.answer()
        jobs, self.spawned[:] = list(self.spawned), []
        mesh.goal_rearm("w", recorded=True)
        self.assertEqual((self.goal_now(), self.sent, self.box), ("stopped", [], "half a sentence"))
        self.box = ""
        self.goes_on()

    def left_in_the_box(self):
        """The stop was typed, but its Enter wasn't taken and it couldn't be taken back."""
        self.unsent = True
        self.goal_wait()
        self.stop_it()
        self.unsent = False
        self.assertEqual((self.goal_now(), self.box, self.note().get("unsent"), self.row()["toolsTyped"]["text"]),
                         ("active", "/goal pause", True, "/goal pause"))

    def test_an_unsent_stop_is_taken_out_while_it_waits(self):
        self.left_in_the_box()
        self.tick()
        self.assertEqual((self.box, self.goal_now(), self.note(), self.row().get("toolsTyped")), ("", "active", None, None))

    def test_a_wait_right_after_an_unsent_stop_stops_the_goal(self):
        self.left_in_the_box()
        time.sleep(1.1)
        self.goal_wait()
        self.stop_it()
        self.assertEqual((self.goal_now(), self.box, self.note().get("stopped")), ("stopped", "", True))
        self.sent.clear()
        self.answer()
        self.goes_on()

    def test_an_unsent_stop_that_a_person_sends(self):
        for first in (lambda: None, self.tick):  # the answer, or fleet tick, is there first
            with self.subTest(first):
                self.goal_is("active")
                self.left_in_the_box()
                self.box = ""
                self.goal_is("stopped")
                first()
                self.sent.clear()
                self.answer()
                self.goes_on()

    def test_an_unsent_stop_with_other_text_around_it(self):
        self.left_in_the_box()
        self.box = "/goal pause that"
        self.answer()
        for _ in range(ap.BACK_TRIES):
            self.settle()
        self.assertEqual((self.box, self.goal_now(), self.sent, self.note()), ("/goal pause that", "active", [], None))
        self.assertEqual(len([t for t in self.to_route() if "It may be stopped: /goal resume in its pane" in t and "while it waited" in t]), 1)

    def test_a_start_with_the_goal_of_a_paused_lane(self):
        """Opening or moving a lane sets its goal itself; a goal that is paused doesn't stand in the way."""
        typed = []

        def submit(pane, command, *a, **k):
            typed.append(command)
            if command == "/goal clear":
                self.goal_is(None)
            else:
                self.goal_is("active", "g" if command == "/goal resume" else "new")
        for more, want in (({}, ["/goal resume"]), ({"moving": True}, ["/goal clear", "/goal x"])):
            with self.subTest(want), mock.patch.object(ap.codex, "_submit", submit), mock.patch.object(ap.codex, "pane_session", lambda *a: "ses_1"):
                typed.clear()
                self.goal_is("stopped")
                self.assertEqual(SET_GOAL("w", "%5", "/goal x", 1, 1, lambda: True, expected_sid="ses_1", **more), "ses_1")
                self.assertEqual(typed, want)


class OpenCode(Lane, tgr.RearmBase):
    CLI = "opencode"


class Others(Lane, tgr.RearmBase):
    """Claude, Kiro and agy lanes: the wait touches nothing but its marker."""
    CLI = "codex"

    def test_no_note_and_no_process(self):
        self.row(goalFile="")
        for name in ("lane", "kiro", "agy"):
            with self.subTest(name):
                before = mesh.load_roster()
                self.goal_wait(name=name)
                self.assertEqual((mesh.load_roster(), self.sent, self.started), (before, [], []))
                self.assertTrue(mesh.read_goal_wait(name))


for _n in [n for n in dir(Lane) if n.startswith("test_")]:
    setattr(Others, _n, None)

if __name__ == "__main__":
    unittest.main()
