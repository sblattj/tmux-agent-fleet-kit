#!/usr/bin/env python3
"""Part of #505: a desks-off.json that can't be read loses no message. What can't be delivered stays owed and arrives once
after the repair. Temp state only, no tmux server, a stub fleet. Starting desks: test_desks_off_damaged.sh."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "lib")]
import test_desks_retired as base  # noqa: E402  (as a module, so its tests don't run here again)
import fleet_mesh as mesh  # noqa: E402
import fleet_night as night  # noqa: E402
import fleet_schedule as schedule  # noqa: E402
import fleet_side as side  # noqa: E402
import fleet_side_watch as side_watch  # noqa: E402
import fleet_tick_hooks as tick_hooks  # noqa: E402

KINDS = {"empty": "", "cut": '{"WATCH": {"reti', "list": "[]", "null": "null", "mode000": "{}", "dir": None}
if os.getuid() == 0:
    del KINDS["mode000"]  # root reads it


class Damaged(base.Box):
    KIT = os.path.dirname(HERE)
    run_kit = base.StoredAnswers.run_kit
    fleet = base.StoredAnswers.fleet

    def setUp(self):
        super().setUp()
        stub = os.path.join(self.state, "stub-fleet")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s/stub.log"\nexit 1\n' % self.state)
        os.chmod(stub, 0o755)
        os.environ.update(FLEET_BIN=stub, FLEET_NO_DESKS="1", HOME=self.state, FLEET_WAKE_SPAWN="0",
                          FLEET_SIDE_WATCH_SPAWN="0", FLEET_TMUX_SOCKET="damaged-none-%d" % os.getpid())
        self.file = os.path.join(self.state, "desks-off.json")

    def break_file(self, kind="cut"):
        self.clear()
        if kind == "dir":
            os.mkdir(self.file)
            return
        with open(self.file, "w") as f:
            f.write(KINDS[kind])
        if kind == "mode000":
            os.chmod(self.file, 0)

    def clear(self):
        if os.path.isdir(self.file):
            os.rmdir(self.file)
        elif os.path.exists(self.file):
            os.unlink(self.file)

    def repair(self, *retired, **off):
        self.clear()
        self.retire(*retired, **off)

    def tick(self, times=2):
        out = []
        for _ in range(times):
            tick_hooks.run(lambda: [], out.append)
        return [line for line in out if "owed" in line]

    def count(self, lane, text):
        return len([r for r in self.rows(lane) if text in r["text"]])

    def reopened(self):
        try:
            with open(os.path.join(self.state, "stub.log")) as f:
                return [line for line in f if line.startswith("reopen")]
        except FileNotFoundError:
            return []

    # ---- AUTH answers
    def auth(self, *args, **kw):
        return self.fleet("auth", *args, **dict({"name": "AUTH", "role": "auth"}, **kw))

    def test_auth_resolve_arrives_once_for_each_kind_of_damage(self):
        for n, kind in enumerate(KINDS, 1):
            with self.subTest(kind):
                self.clear()
                self.auth("ask", "--what", "demo login %d" % n, name="WATCH", role="watch")
                self.break_file(kind)
                ask = "A%d" % n
                self.auth("resolve", ask, "--note", "fixed")
                self.tick()
                want = "AUTH %s resolved" % ask
                self.assertEqual((self.count("WATCH", want), self.count("ROUTE", want)), (0, 0), "nobody knows yet")
                self.repair("WATCH")
                self.assertEqual(self.tick(), [])
                self.assertEqual((self.count("WATCH", want), self.count("ROUTE", want)), (0, 1))

    def test_auth_end_and_wrong_account_arrive_once(self):
        self.auth("begin", "--what", "demo login", "--for", "LEARN")
        self.break_file()
        self.auth("end", "A1", "--result", "ok")
        self.auth("wrong-account", "A1", "--note", "demo account")
        self.repair()  # readable again and LEARN is not retired: it gets them itself
        self.tick()
        self.assertEqual([self.count("LEARN", t) for t in ("AUTH A1 ok", "AUTH A1 wrong-account")], [1, 1])
        self.assertEqual(self.count("DECIDE", "AUTH A1 wrong-account: demo login landed"), 0)

    def test_control_a_readable_file_owes_nothing(self):
        self.repair("WATCH")
        self.auth("ask", "--what", "demo login", name="w1", role="worker")
        self.auth("resolve", "A1", "--note", "fixed")
        self.assertEqual(self.count("w1", "AUTH A1 resolved"), 1)
        self.assertFalse(os.path.exists(os.path.join(self.state, "owed")))

    # ---- side runs
    def test_the_end_of_a_side_run_arrives_once(self):
        row = side.start(parent="WATCH", host="codex", log=os.path.join(self.state, "x.log"), pid=os.getpid())
        ident = row["id"]
        side.update(ident, lambda r: dict(r, status="done", endedAt=side._now()))
        self.break_file()
        side_watch.notify(ident)
        self.assertIsNone(side_watch.notify(ident), "a second watcher sends nothing")
        self.tick()
        self.assertEqual(self.rows("WATCH") + self.rows("ROUTE"), [])
        self.repair("WATCH")
        self.tick()
        self.assertEqual(len([r for r in self.rows("ROUTE") if r["from"] == "side:%s" % ident]), 1)

    # ---- calls
    def test_the_lines_about_a_changed_call_arrive_once(self):
        self.fleet("decisions", "ask", "Which colour for the demo?", "--options", "red,blue", name="WATCH", role="watch")
        self.break_file()
        row, = mesh.decisions()
        mesh.ask_refresh(row, "demo reason")
        with mock.patch.dict(os.environ, FLEET_NAME="DECIDE", FLEET_ROLE="decide"), \
                mock.patch.object(mesh, "acting_name", mesh.desk_name):  # as in a process DECIDE started
            mesh.t_decision_refresh({"id": row["id"], "note": "demo note"})
            base.decisions.revise(row["id"], question="Which colour for the new demo?", why="demo", by="DECIDE")
        self.repair("WATCH")
        self.tick()
        got = [self.count("ROUTE", "[%s %s" % (w, row["id"])) for w in ("refresh", "refreshed", "revised")]
        self.assertEqual(got, [1, 1, 1])

    # ---- the store itself
    def owe(self):
        import fleet_owed
        self.break_file()
        fleet_owed.send(mesh.deliver, "AUTH", "WATCH", "owed text")
        return fleet_owed

    def test_a_crash_between_the_delivery_and_the_cleanup_leaves_one_copy(self):
        owed = self.owe()
        self.repair("WATCH")
        with mock.patch.object(owed.os, "unlink", side_effect=OSError(5, "stub")):
            self.assertEqual(len(owed.flush()), 1)
        owed.flush()
        self.assertEqual(self.count("ROUTE", "owed text"), 1)
        self.assertEqual(owed.flush(), [])

    def test_a_bad_record_does_not_hold_up_the_others(self):
        owed = self.owe()
        with open(os.path.join(owed.owed_dir(), "owed-0.json"), "w") as f:
            f.write("{")
        self.repair("WATCH")
        self.assertEqual(len(self.tick(1)), 1, "one WARN names it")
        self.assertEqual(self.count("ROUTE", "owed text"), 1)

    # ---- a desk that is down and may be off
    def test_a_message_never_reopens_a_desk_that_may_be_off(self):
        self.break_file()
        for text in ("one", "two"):
            self.assertIn("may be off", mesh.deliver("w1", "INBOX", text))
        self.tick()
        self.assertEqual(self.reopened(), [])
        self.assertEqual([r["text"] for r in self.rows("INBOX")], ["one", "two"])
        self.repair()
        self.tick()
        self.assertEqual(self.count("INBOX", "2 message(s) waited"), 1, "one pointer after the repair")
        self.assertTrue(self.reopened())

    def test_a_desk_that_was_off_gets_no_pointer(self):
        self.break_file()
        mesh.deliver("w1", "INBOX", "one")
        self.repair(INBOX={"by": "human"})
        self.tick()
        self.assertEqual([r["text"] for r in self.rows("INBOX")], ["one"])
        self.assertEqual(self.reopened(), [])

    def test_control_route_is_still_reopened(self):
        self.break_file()
        self.assertNotIn("may be off", mesh.deliver("w1", "ROUTE", "one"))
        self.assertTrue(self.reopened())

    # ---- timers and night mode
    def test_the_schedule_names_the_damage(self):
        with mock.patch.object(schedule, "version", return_value=1):
            self.break_file()
            self.assertIn("can't be read", schedule.blocked())
            self.repair()
            self.assertIn("has not retired", schedule.blocked(), "control")

    def test_night_off_keeps_its_list_of_desks(self):
        before = {"on": True, "desks": ["INBOX"], "lanes": []}
        self.put("night.json", before)
        self.break_file()
        rc, lines = night.cmd_off()
        self.assertEqual(rc, 1)
        self.assertIn("night mode stays on", lines[0])
        with open(os.path.join(self.state, "night.json")) as f:
            self.assertEqual(json.load(f), before)

    def test_off_list_json_refuses(self):
        self.break_file()
        out = subprocess.run([os.path.join(self.KIT, "bin", "fleet"), "desks", "off-list", "--json"], text=True,
                             capture_output=True, timeout=60)
        self.assertEqual((out.returncode, out.stdout), (1, ""))
        self.assertIn("can't be read", out.stderr)


if __name__ == "__main__":
    unittest.main()
