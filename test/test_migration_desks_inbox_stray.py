#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: a pane that a killed launch of INBOX left.

The scratch fleet is in migration_desks_base.py."""
import json
from pathlib import Path
import re
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_inbox_base import InboxCase  # noqa: E402


class Stray(InboxCase):
    def test_launch_killed_between_the_pane_and_its_row(self):
        self.refused("INBOX did not start", **self.killed_launch())
        first = self.inbox_panes()
        self.assertEqual((len(first), "INBOX" in self.roster(), self.told("INBOX")), (1, False, []))
        # killed again: before that pane gets a row, during the checks, right before it is closed and right after
        for hook, left, has_row in (("import fleet_roster; fleet_roster.merge = lambda *a, **k: die()", first, False),
                                    ('at("_idle INBOX", die)', first, True), ('at("stop INBOX", die)', first, True),
                                    ('at("stop INBOX", die, after=True)', [], True)):
            code, out = self.run_it(hook=hook)
            self.assertEqual((code, self.inbox_panes(), "INBOX" in self.roster()), (9, left, has_row), hook + out)
            if has_row:  # the next run's checks refuse a desk row without its CLI
                self.assertEqual(self.roster()["INBOX"].get("cli"), "claude", hook)
        self.ok()
        self.one_inbox()
        self.assertNotEqual(self.inbox_panes(), first)
        self.assertTrue(self.roster()["INBOX"]["session_id"])

    def stray(self):
        """A killed launch. Returns its pane and the session file that its CLI wrote."""
        self.refused("INBOX did not start", **self.killed_launch())
        pane, = self.inbox_panes()
        end = time.time() + 20
        while not self.inbox_starts() and time.time() < end:
            time.sleep(0.2)
        session = re.search(r"--session-id (\S+)", self.inbox_starts()[0]).group(1)
        while time.time() < end:
            for path in (self.tmp / "claude/sessions").glob("[0-9]*.json"):
                if session in path.read_text():
                    return pane, path
            time.sleep(0.2)
        self.fail("the stray wrote no session file")

    def left_alone(self, text, *mode):
        """MODE refuses with TEXT, and no INBOX pane or row changes. Returns the command it prints."""
        before = self.inbox_panes(), self.roster().get("INBOX")
        code, out = self.run_it(*mode, FLEET_MIGRATION_IDLE_WAIT="3")
        self.assertEqual((code, self.inbox_panes(), self.roster().get("INBOX")), (1, *before), out)
        self.assertRegex(out, text)
        return re.search(r"run (tmux -L \S+ kill-pane -t %\d+), then run the (update|rollback) again", out).group(1)

    def busy_stray(self, *mode):
        pane, path = self.stray()
        good = path.read_text()
        path.write_text(json.dumps({**json.loads(good), "status": "busy"}))
        self.left_alone(f"pane {pane}, .*INBOX is still busy", *mode)
        path.unlink()
        self.left_alone(f"pane {pane}, .*can't tell whether it is busy", *mode)
        path.write_text(good)
        self.finishes(*mode)

    def test_busy_stray(self):
        self.busy_stray()

    def test_busy_stray_in_the_rollback(self):
        self.busy_stray("rollback")

    def stray_with_a_tab(self, *mode):
        self.fake_tabs()
        pane, _ = self.stray()
        # only the stray's own pane has the tab
        pid = self.sh("tmux", "-L", self.sock, "display-message", "-p", "-t", pane, "#{pane_pid}")[1].strip()
        fake, tab = self.kit / "lib/fleet_desk_tabs.py", self.tmp / "tabs/INBOX"
        fake.write_text(fake.read_text().replace("    int(pane_pid)\n", f"    if pane_pid != {pid!r}: return None\n"))
        tab.write_text("INBOX has 1 open tab")
        command = self.left_alone(f"pane {pane}, .*INBOX has 1 open tab", *mode)
        self.assertEqual(self.sh("/bin/sh", "-c", command)[0], 0)
        tab.unlink()
        self.finishes(*mode)

    def test_stray_with_a_tab(self):
        self.stray_with_a_tab()

    def test_stray_with_a_tab_in_the_rollback(self):
        self.stray_with_a_tab("rollback")

    def stray_beside_a_live_one(self, *mode):
        pane, _ = self.stray()
        code, out = self.fleet("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", "inbox")
        self.assertEqual(code, 0, out)
        own = self.roster()["INBOX"]
        self.assertEqual(sorted(self.inbox_panes()), sorted([pane, own["pane"]]))
        command = self.left_alone(f"INBOX runs twice: in pane {own['pane']}, .* and in {pane},", *mode)
        self.assertTrue(command.endswith(f" {pane}"), command)
        self.assertEqual(self.sh("/bin/sh", "-c", command)[0], 0)
        self.finishes(*mode)
        if not mode:
            now = self.roster()["INBOX"]
            self.assertEqual((now["pane"], now["session_id"]), (own["pane"], own["session_id"]))

    def test_stray_beside_one_the_human_started(self):
        self.stray_beside_a_live_one()

    def test_stray_beside_one_the_human_started_in_the_rollback(self):
        self.stray_beside_a_live_one("rollback")

    def test_stray_and_inbox_turned_off_since(self):
        self.stray()
        off = {**self.get("desks-off.json"), "INBOX": {"since": "2026-12-01T00:00:00Z", "by": "human"}}
        (self.state / "desks-off.json").write_text(json.dumps(off))
        self.ok()
        self.assertEqual((self.phase(), self.inbox_panes(), "INBOX" in self.roster()), ("complete", [], False))
        self.assertEqual((self.told("INBOX"), len(self.told("DECIDE"))), ([], 1))

    def test_rollback_killed_around_the_close_of_a_stray(self):
        pane, _ = self.stray()
        for after, left in ((False, [pane]), (True, [])):
            code, out = self.run_it("rollback", hook=f'at("stop INBOX", die, after={after})')
            self.assertEqual((code, self.inbox_panes()), (9, left), out)
        self.finishes("rollback")

    def test_rollback_after_a_launch_killed_before_the_row(self):
        self.refused("INBOX did not start", **self.killed_launch())
        self.assertEqual(len(self.inbox_panes()), 1)
        self.refused("can't reach INBOX: .*set FLEET_TMUX_SOCKET", "rollback", FLEET_TMUX_SOCKET=self.sock + "-other")
        self.assertEqual(len(self.inbox_panes()), 1)
        self.ok("rollback")
        self.assertEqual((self.inbox_panes(), sorted(self.roster())), ([], ["DECIDE", "ROUTE", "WATCH"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
