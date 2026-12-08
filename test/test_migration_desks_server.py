#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: a desk that runs on a tmux server the update can't reach.

The scratch fleet is in migration_desks_base.py."""
import json
from pathlib import Path
import sys
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import Case, OLD, end_all  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402


class OtherServer(Case):
    """The update is typed in a shell without the fleet's FLEET_TMUX_SOCKET, or one desk runs on another server."""
    modules = "fleet_migration_save fleet_migration_desks fleet_migration_desks:late_units"
    MOVE = """
import subprocess
def move(desk, pane, old, new, script):
    subprocess.run(["tmux", "-L", old, "kill-pane", "-t", pane], check=True)
    subprocess.run(["tmux", "-L", new, "new-session", "-d", "bash " + script], check=True)
"""

    def files(self):
        """What the update could change. Not the locks, and not what the running desks and the schedule write themselves."""
        names = ("roster.json", "desks-off.json", "roles.toml", "watch.json")
        found = [p for p in self.state.rglob("*") if p.is_file() and (p.name in names or {"migration-1.0", "inbox", "launch"}
                                                                      & set(p.relative_to(self.state).parts))]
        return {str(p): p.read_bytes() for p in [*found, *(self.tmp / "config").rglob("*")] if p.is_file() and p.name != "lock"}

    def other(self):
        other = "mdesks-" + uuid.uuid4().hex[:8]
        self.addCleanup(kill_own_tmux, other)
        return other

    def moves(self, desk, other):
        return f"move{(desk, self.roster()[desk]['pane'], self.sock, other, f'{self.state}/launch/{desk}.sh')!r}"

    def runs_on(self, other):
        return self.sh("tmux", "-L", other, "list-panes", "-a", "-F", "#{pane_start_command}")[1]

    def test_one_desk_on_another_server(self):
        for desk in ("WATCH", "ROUTE"):
            other = self.other()
            code, out = self.sh(sys.executable, "-c", self.MOVE + self.moves(desk, other))
            self.assertEqual(code, 0, out)
            before = self.files()
            with self.subTest(desk):
                self.refused(f"can't reach {desk}: (?s:.)*FLEET_TMUX_SOCKET")
                self.assertEqual(self.files(), before)
                self.assertIn(f"launch/{desk}.sh", self.runs_on(other))
            kill_own_tmux(other)
        self.ok()  # the control: the two desks are down

    def test_a_desk_that_moves_after_the_first_check(self):
        for desk, place in (("ROUTE", "restart DECIDE"), ("LEARN", " park WATCH")):
            other = self.other()
            with self.subTest(desk):
                hook = f"at({place!r}, lambda: {self.moves(desk, other)}, after=True)"
                self.refused(f"can't reach {desk}: ", hook=self.MOVE + hook)
                self.assertIn(f"launch/{desk}.sh", self.runs_on(other))
                self.assertNotIn(desk, self.get("desks-off.json"))
            kill_own_tmux(other)
        self.ok()

    def test_a_live_desk_never_looks_closed(self):
        other = "mdesks-" + uuid.uuid4().hex[:8]
        self.addCleanup(kill_own_tmux, other)
        before = self.files(), self.panes()
        for case in ("no server", "another server"):
            if case == "another server":
                for _ in range(8):  # its pane ids are the desks' ids too
                    code, out = self.sh("tmux", "-L", other, "new-session", "-d", "sleep 600")
                    self.assertEqual(code, 0, out)
            with self.subTest(case):
                self.refused("FLEET_TMUX_SOCKET", FLEET_TMUX_SOCKET=other)
                self.assertEqual((self.files(), self.panes()), before)
        self.ok()  # the control: the fleet's own server
        self.assertFalse(any(self.live(desk) for desk in OLD))
        self.assertTrue(self.live("ROUTE"))

    def test_a_desk_that_was_unclear_at_first(self):
        """Its script outlasted one full wait. When it is closed later in the same run, its script gets time to end again."""
        self.ok(hook="""
import time, fleet_migration_panes as panes
panes.WAITED.add((str(core.Roots().state), "WATCH"))
real, end = panes.running_scripts, []
at(" park WATCH", lambda: end.append(time.monotonic() + 1), after=True)
panes.running_scripts = lambda ctx: real(ctx) | ({"WATCH"} if end and time.monotonic() < end[0] else set())""")
        self.assertFalse(self.live("WATCH"))

    def test_a_row_with_the_pane_of_another_desk(self):
        roster = self.state / "roster.json"
        good, pane = roster.read_text(), self.roster()["WATCH"]["pane"]
        roster.write_text(json.dumps({**json.loads(good), "WATCH": {**json.loads(good)["WATCH"], "pane": self.roster()["LEARN"]["pane"]}}))
        before = self.files(), self.panes()
        self.refused("WATCH runs, but not in the pane its roster row names")
        self.assertEqual((self.files(), self.panes()), before)
        roster.write_text(good)
        self.ok()  # the control: the right pane
        self.assertNotIn(pane, self.panes())

    def test_a_row_that_says_parked(self):
        rows = self.roster()
        rows["WATCH"]["status"] = "parked"
        (self.state / "roster.json").write_text(json.dumps(rows))
        pane = rows["WATCH"]["pane"]
        self.refused("WATCH(?s:.)*FLEET_TMUX_SOCKET", FLEET_TMUX_SOCKET="mdesks-" + uuid.uuid4().hex[:8])
        self.assertIn(pane, self.panes())
        self.assertEqual(self.get("desks-off.json"), {})

    def test_a_change_of_server_half_way(self):
        other = "mdesks-" + uuid.uuid4().hex[:8]
        self.refused("stop here", hook='def stop():\n    raise core.Refusal("stop here")\nat(" park LEARN", stop)')
        self.assertFalse(self.live("WATCH"))
        self.refused("FLEET_TMUX_SOCKET", FLEET_TMUX_SOCKET=other)
        self.assertTrue(self.live("LEARN"))
        self.ok()
        self.assertFalse(self.live("LEARN"))

    def test_a_fleet_that_is_down(self):
        kill_own_tmux(self.sock)
        end_all(self.tmp)
        self.ok()
        self.assertEqual(sorted(self.get("desks-off.json")), sorted(OLD))


if __name__ == "__main__":
    unittest.main(verbosity=2)
