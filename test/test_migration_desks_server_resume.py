#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: a resumed update or a rollback from another tmux server, and a fleet with only
workers.

The scratch fleet is in migration_desks_base.py."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import Case, end_all  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402


class OtherServerLater(Case):
    modules = "fleet_migration_save fleet_migration_desks fleet_migration_desks:late_units"

    def test_a_lane_without_a_pane_is_no_proof(self):
        """The desks are down, and a worker runs on the fleet's server. An ACP worker runs too, which no tmux server shows."""
        kill_own_tmux(self.sock)
        end_all(self.tmp)
        script = self.state / "launch/w1.sh"
        script.write_text(f"export FLEET_NAME=w1 FLEET_STATE={self.state}\nsleep 600\n")
        code, out = self.sh("tmux", "-L", self.sock, "new-session", "-d", "-P", "-F", "#{pane_id}", f"bash {script}")
        self.assertEqual(code, 0, out)
        rows = {**self.roster(), "w1": {"pane": out.strip(), "role": "worker"}, "a1": {"transport": "acp", "role": "worker"}}
        (self.state / "roster.json").write_text(json.dumps(rows))
        acp = "import fleet_migration_panes as panes\npanes.acp_runs = lambda name: True"
        before = self.files()
        self.refused("can't tell whether the fleet is up(?s:.)*FLEET_TMUX_SOCKET", hook=acp, FLEET_TMUX_SOCKET=self.other())
        self.assertEqual(self.files(), before)
        kill_own_tmux(self.sock)
        end_all(self.tmp)
        self.ok(hook=acp)  # only the ACP worker runs: the fleet is up, so INBOX starts
        self.assertTrue(self.live("INBOX"))

    def test_the_preview_of_a_resumed_update_is_quick(self):
        """`fleet update` gives it 20 seconds. The desks share one wait."""
        self.assertEqual(self.run_it(hook='at("desks restart DECIDE", die, after=True)')[0], 9)
        before = self.files()
        code, out = self.run_it("dry_run", FLEET_TMUX_SOCKET=self.other(), hook="""
import atexit, time
real, waits = time.sleep, []
time.sleep = lambda secs: (waits.append(secs), real(secs))
atexit.register(lambda: print("WAITED", sum(waits)))""")
        self.assertEqual((code, self.files()), (1, before), out)
        self.assertRegex(out, "REFUSED (?s:.)*FLEET_TMUX_SOCKET")
        self.assertLessEqual(float(out.split("WAITED ")[1]), 10, out)

    def test_a_rollback_from_another_server(self):
        self.assertEqual(self.run_it(hook='at("desks restart DECIDE", die, after=True)')[0], 9)
        before = self.files(), self.panes()
        self.refused("can't reach (?s:.)*FLEET_TMUX_SOCKET(?s:.)*then run the rollback again", "rollback",
                     FLEET_TMUX_SOCKET=self.other())
        self.assertEqual((self.files(), self.panes(), self.phase()), (*before, "applying"))
        self.ok("rollback")
        self.assertEqual(self.phase(), "rolled-back")


if __name__ == "__main__":
    unittest.main(verbosity=2)
