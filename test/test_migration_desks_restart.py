#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: the kept desks restart on their own sessions.

The scratch fleet is in migration_desks_base.py."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import RestartCase  # noqa: E402


class Restart(RestartCase):
    def test_from_a_plain_shell_and_a_desk_turned_off_meanwhile(self):
        before, panes = self.sessions(), self.panes_of()
        off = """
off = lambda d: lambda: __import__("subprocess").run([kit + "/bin/fleet", "desks", "off", d, "--no-compact"], check=True)
at("desks restart DECIDE", off("OUTBOX"))
at("desks restart ROUTE", off("AUTH"))"""
        self.ok(hook=off)
        self.assertEqual((self.phase(), self.sessions()), ("complete", before))
        self.assertEqual([self.live(d) for d in ("ROUTE", "DECIDE", "OUTBOX", "AUTH")], [True, True, False, False])
        self.assertTrue(all(self.panes_of()[d] != panes[d] for d in ("ROUTE", "DECIDE")))
        starts = [ln.split()[0] for ln in (self.tmp / "starts").read_text().splitlines()]
        self.assertEqual(sorted(starts[4:]), ["AUTH", "DECIDE", "INBOX", "ROUTE"])  # each once, and OUTBOX not again

    def test_open_tabs_are_not_closed(self):
        self.fake_tabs()
        before, panes = self.sessions(), self.panes_of()
        for desk in ("DECIDE", "ROUTE"):
            (self.tmp / "tabs" / desk).write_text(f"{desk} has 2 open tabs")
        self.refused("DECIDE has 2 open tabs(?s:.)*ROUTE has 2 open tabs")
        self.assertEqual(self.panes_of(), panes)
        for desk in ("DECIDE", "ROUTE"):
            (self.tmp / "tabs" / desk).unlink()
        for text, says in (("DECIDE has 1 open tab", "DECIDE has 1 open tab"), ("broken", "can't tell whether DECIDE has open")):
            self.refused("DECIDE was not restarted: .*" + says, hook=f'at("desks restart DECIDE", {self.tab("DECIDE", text)})')
            self.assertEqual(self.panes_of(), panes)
            (self.tmp / "tabs/DECIDE").unlink()
        # ROUTE's restart is queued, and the tab is there by the time it would be stopped
        code, out = self.in_route(hook=f'at("desks restart ROUTE", {self.tab("ROUTE")})')
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        inbox = self.state / "inbox/ROUTE.jsonl"
        self.until(lambda: "restart of ROUTE FAILED: ROUTE has 1 open tab" in inbox.read_text(), 60)
        self.assertEqual((self.panes_of()["ROUTE"], self.live("ROUTE"), self.sessions()), (panes["ROUTE"], True, before))
        self.assertNotEqual(self.panes_of()["DECIDE"], panes["DECIDE"])

    def test_a_codex_desk_that_is_off(self):
        """The move to 1.0 is not tested for Codex desks, so a live one refuses. One that is off is left alone."""
        def codex():
            roster = self.roster()
            roster["OUTBOX"]["cli"] = "codex"
            (self.state / "roster.json").write_text(json.dumps(roster))
        before = self.roster()["OUTBOX"]
        codex()
        self.refused("desk OUTBOX runs on codex", "dry_run")  # the control
        (self.state / "roster.json").write_text(json.dumps({**self.roster(), "OUTBOX": before}))
        self.assertEqual(self.fleet("desks", "off", "OUTBOX", "--no-compact")[0], 0)
        self.assertFalse(self.live("OUTBOX"))
        codex()
        self.ok()
        self.assertEqual((self.phase(), self.live("OUTBOX"), self.roster()["OUTBOX"].get("cli")), ("complete", False, "codex"))
        self.assertTrue(all(self.live(d) for d in ("ROUTE", "DECIDE", "AUTH")))

    def test_from_routes_own_pane(self):
        before, panes = self.sessions(), self.panes_of()
        code, out = self.in_route()
        self.assertEqual((code, self.phase()), (0, "complete"), out)
        self.back(before, panes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
