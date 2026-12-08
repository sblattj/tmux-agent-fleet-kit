#!/usr/bin/env python3
"""The messages about saved work: one per desk, also after a kill at any point."""

import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_migration_save import Case, SECRET, save  # noqa: E402 (it also puts lib/ on the path)
import fleet_migration_readback as readback  # noqa: E402
import fleet_update_migration as core  # noqa: E402


class ReadBack(Case):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(core, "UNIT_MODULES", ("fleet_migration_readback",))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.saved(self.item("a", "session", "task"), self.item("b", "session", "task"),
                   self.item("c", "session", "task", to="DECIDE"), self.item("d", "session", "task", to="INBOX"))

    def unit(self, mode="apply"):
        return readback.units(self.ctx(mode))[0]

    def again(self, unit):
        new = core.unit_from_row(self.ctx(), json.loads(json.dumps(core.unit_row(unit))))
        new.record, new.started = json.loads(json.dumps(unit.record)), True
        return new

    def inbox(self, desk):
        return [row for _, row, _ in save.read_rows(self.state / f"inbox/{desk}.jsonl")]

    def counts(self):
        return {desk: len(self.inbox(desk)) for desk in save.TARGETS}

    def test_one_message_each(self):
        self.put("roster.json", {"INBOX": {}})
        unit = self.unit()
        self.assertFalse(unit.done())
        with mock.patch.dict(os.environ, {"FLEET_NAME": "worker", "FLEET_ROLE": "worker"}):
            unit = self.unit()
            core.unit_call(unit, "apply")
        self.assertTrue(unit.done())
        self.assertEqual(self.counts(), {"ROUTE": 1, "DECIDE": 1, "INBOX": 1})
        row = self.inbox("ROUTE")[0]
        self.assertEqual(row["from"], readback.SENDER)
        for part in ("saved 2 items for ROUTE", str(self.state / save.SAVE), "fleet saved-work list --to ROUTE --open",
                     "not an approval"):
            self.assertIn(part, row["text"])
        self.assertNotIn(SECRET, json.dumps([self.inbox(desk) for desk in save.TARGETS]))
        self.again(unit).apply()
        self.assertEqual(self.counts(), {"ROUTE": 1, "DECIDE": 1, "INBOX": 1})

    def test_inbox_missing_or_off_goes_to_decide(self):
        left_out = 'desks = ["ROUTE", "DECIDE"]\n'
        for roster, off, roles in (({}, {}, ""), ({"INBOX": {}}, {"INBOX": {}}, ""), ({"INBOX": {}}, {}, left_out)):
            with self.subTest(roster=roster, off=off):
                (self.tmp / "config/roles.toml").write_text(roles)
                self.put("roster.json", roster)
                self.put("desks-off.json", off)
                unit = self.unit()
                unit.apply()
                self.assertEqual(self.counts(), {"ROUTE": 1, "DECIDE": 1, "INBOX": 0})
                text = self.inbox("DECIDE")[0]["text"]
                self.assertIn("saved 2 items for DECIDE", text)
                self.assertIn("--to DECIDE --open` and `fleet saved-work list --to INBOX --open", text)

    def test_inbox_left_out_but_running_gets_its_own(self):
        (self.tmp / "config/roles.toml").write_text('desks = ["ROUTE", "DECIDE"]\n')
        self.live("INBOX")
        self.assertTrue(readback.inbox_reads(self.ctx()))
        self.panes = self.panes.split("\n")[0]
        self.assertFalse(readback.inbox_reads(self.ctx()))

    def test_killed_after_a_message_went_out(self):
        unit = self.unit()
        real, sent = unit.ctx.run, []

        def killed(argv, timeout):
            real(argv, timeout)
            sent.append(argv)
            raise core.Interrupted(15)
        unit.ctx.run = killed
        with self.assertRaises(core.Interrupted):
            core.unit_call(unit, "apply")
        self.assertEqual((len(sent), sum(self.counts().values())), (1, 1))
        unit = self.again(unit)
        self.assertFalse(unit.done())
        unit.apply()
        self.assertTrue(unit.done())
        self.assertEqual(self.counts(), {"ROUTE": 1, "DECIDE": 1, "INBOX": 0})

    def test_a_second_update_after_an_undo(self):
        first = self.unit()
        first.apply()
        first.undo()
        a, b, c, d = (self.item(ident, "session", "task", to=to)
                      for ident, to in (("a", "ROUTE"), ("b", "ROUTE"), ("c", "DECIDE"), ("d", "INBOX")))
        for records in ("new", "old"):  # whether or not the engine still has the first update's record
            with self.subTest(records):
                unit = self.unit() if records == "new" else self.again(first)
                self.saved(b, a, c, d, at="2030-01-05T17:00:00Z")
                self.assertTrue(unit.done())
                unit.apply()
                self.assertEqual(self.counts(), {"ROUTE": 1, "DECIDE": 1, "INBOX": 0})
        self.saved(a, dict(b, next="other"), c, d)
        unit = self.again(first)
        self.assertFalse(unit.done())
        for _ in range(2):
            unit.apply()
            self.assertTrue(unit.done())
            self.assertEqual(self.counts(), {"ROUTE": 2, "DECIDE": 1, "INBOX": 0})

    def test_desks_with_another_name(self):
        for env, roster, names in (
                ({"FLEET_ROUTE": "BOSS", "FLEET_DECIDE": "ASK"}, {"BOSS": {}, "ASK": {}}, ("BOSS", "ASK")),
                ({}, {"BOSS": {"role": "route"}, "ASK": {"role": "decide"}}, ("BOSS", "ASK")),
                ({}, {"ORCHESTRATOR": {}, "DECISIONS": {}}, ("ORCHESTRATOR", "DECISIONS")),
                ({"FLEET_ROUTE": "ORCHESTRATOR"}, {"ROUTE": {}, "DECIDE": {}}, ("ROUTE", "DECIDE")),
                ({"FLEET_ROUTE": "BOSS"}, {}, ("BOSS", "DECIDE"))):
            with self.subTest(env=env, roster=roster), mock.patch.dict(os.environ, env):
                self.put("roster.json", roster)
                for path in (self.state / "inbox").glob("*.jsonl"):
                    path.unlink()
                unit = self.unit()
                unit.apply()
                self.assertTrue(unit.done())
                self.assertEqual(sorted(path.stem for path in (self.state / "inbox").glob("*.jsonl")), sorted(names))
                self.assertIn("--to ROUTE --open", self.inbox(names[0])[0]["text"])

    def test_control_without_the_fixed_id_repeats(self):
        import fleet_mesh as mesh
        for _ in range(2):
            mesh.deliver(readback.SENDER, "ROUTE", "text")
        self.assertEqual(len(self.inbox("ROUTE")), 2)
        for _ in range(2):
            mesh.deliver(readback.SENDER, "DECIDE", "text", message_id="one")
        self.assertEqual(len(self.inbox("DECIDE")), 1)

    def test_a_retry_wakes_only_while_the_message_is_unread(self):
        import fleet_mesh as mesh
        entry = {"cli": "claude", "pane": "%1", "status": "live"}
        self.put("roster.json", {"ROUTE": entry})
        self.rows("inbox/ROUTE.jsonl", {"id": "one", "from": readback.SENDER, "text": "t"})
        with mock.patch.object(mesh, "wake", return_value=("x", True, "")) as wake:
            readback.deliver("ROUTE", "one", "t")
            self.assertEqual(wake.call_count, 1)
            self.put("inbox/ROUTE.cursor", b"1")
            readback.deliver("ROUTE", "one", "t")
            self.assertEqual(wake.call_count, 1)

    def test_a_retry_with_damaged_lines_in_the_inbox(self):
        import fleet_mesh as mesh
        self.put("roster.json", {"ROUTE": {"cli": "claude", "pane": "%1", "status": "live"}})
        for line in (b'{"id": "\xff"}', b"[]", b"5"):
            with self.subTest(line):
                self.rows("inbox/ROUTE.jsonl", line, {"id": "one", "from": readback.SENDER, "text": "t"})
                with mock.patch.object(mesh, "wake", return_value=("x", True, "")) as wake:
                    self.assertEqual(readback.deliver("ROUTE", "one", "t"), 0)
                self.assertEqual(wake.call_count, 1)
                self.rows("inbox/ROUTE.jsonl", line)
                for _ in range(2):  # the second time is the retry
                    unit = self.unit()
                    unit.apply()
                    self.assertTrue(unit.done())
                    self.assertEqual(len(self.inbox("ROUTE")), 2)

    def test_nothing_saved_sends_nothing(self):
        (self.state / save.SAVE).unlink()
        unit = self.unit()
        unit.apply()
        self.assertTrue(unit.done())
        self.assertEqual(sum(self.counts().values()), 0)

    def test_a_failed_send_refuses(self):
        unit = self.unit()
        unit.ctx.run = lambda argv, timeout: (1, "", SECRET)
        self.refused("could not write the saved-work message to DECIDE", call=unit.apply)
        self.assertFalse(unit.done())


del Case  # imported for its helpers only

if __name__ == "__main__":
    unittest.main()
