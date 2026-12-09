#!/usr/bin/env python3
"""Part of #505: the move to 1.0 ends no side run and no turn that starts while it waits for a desk. Only the relay agent
stops with its desk, and runs again afterwards.

The scratch fleet is in migration_desks_base.py."""
import base64
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import RestartCase  # noqa: E402


class SideRun(RestartCase):
    desks = "route,decide,watch"
    LATE = {"FLEET_RESTART_CHECK_TABS": "1"}  # what the update passes

    def side(self, desk):
        code, out = self.fleet("side", "run", "--parent", desk, "--host", "test", "--bound", "10m", "--", "sleep", "500")
        self.assertEqual(code, 0, out)
        return out.split()[0]

    def sides(self):
        rows = [json.loads(ln) for ln in (self.state / "sides.jsonl").read_text().splitlines()]
        return {row["id"]: row["status"] for row in rows}

    def at_the_tab_check(self, code):
        """Run CODE once in the restart's tab check: after its wait for idle, before the last look and the stop."""
        (self.kit / "lib/fleet_desk_tabs.py").write_text(f"""
import os, subprocess
from pathlib import Path
def refusal(desk, pane_pid):
    once = Path({str(self.tmp / "once")!r})
    if not once.exists():
        once.write_text("")
        {code}
""")

    def restart(self, seconds, **env):
        return self.fleet("desks", "restart", "DECIDE", "--wait", "--no-proof", "--timeout", seconds, **env)

    def test_a_side_run_there_at_the_start_refuses_before_any_change(self):
        """One for a desk the update restarts and one for a desk it closes: both reasons at once, and nothing is changed."""
        kept, closed = self.side("DECIDE"), self.side("WATCH")
        files, panes, sessions = self.files(), self.panes_of(), self.sessions()
        self.refused("DECIDE has a side run that is still running(?s:.)*WATCH has a side run that is still running")
        self.assertEqual((self.files(), self.panes_of(), self.sessions()), (files, panes, sessions))
        self.assertEqual((self.sides(), [self.live(d) for d in panes]), ({kept: "running", closed: "running"}, [True] * 3))
        # the control: once both have ended, the same update goes through
        for desk in ("DECIDE", "WATCH"):
            self.assertEqual(self.fleet("side", "stop-parent", desk)[0], 0)
        self.ok()
        self.assertEqual((self.phase(), self.live("WATCH"), self.live("DECIDE")), ("complete", False, True))
        self.assertNotEqual(self.panes_of()["DECIDE"], panes["DECIDE"])

    def test_a_side_run_that_starts_right_before_the_stop(self):
        pane = self.panes_of()["DECIDE"]
        self.at_the_tab_check(f"subprocess.run([{str(self.kit / 'bin/fleet')!r}, 'side', 'run', '--parent', 'DECIDE', '--host',"
                              " 'test', '--bound', '10m', '--', 'sleep', '500'], check=True, stdout=subprocess.DEVNULL)")
        code, out = self.restart(25, **self.LATE)
        self.assertTrue((self.tmp / "once").exists(), out)
        self.assertEqual((code, self.panes_of()["DECIDE"], self.live("DECIDE"), self.sides()), (1, pane, True, {"S1": "running"}), out)
        self.assertIn("a side run is still running", out)
        # the control: a plain restart ends the side run, as before
        code, out = self.restart(60)
        self.assertEqual((code, self.sides(), self.live("DECIDE")), (0, {"S1": "killed"}, True), out)
        self.assertNotEqual(self.panes_of()["DECIDE"], pane)

    def test_a_turn_that_starts_right_before_the_stop(self):
        pane = self.panes_of()["DECIDE"]
        busy = json.dumps({"pid": 1, "sessionId": self.roster()["DECIDE"]["session_id"], "status": "busy"})
        self.at_the_tab_check(f"Path({str(self.tmp / 'claude/sessions/DECIDE.json')!r}).write_text({busy!r})")
        code, out = self.restart(25, **self.LATE)
        self.assertTrue((self.tmp / "once").exists(), out)
        self.assertEqual((code, self.panes_of()["DECIDE"], self.live("DECIDE")), (1, pane, True), out)
        self.status("DECIDE", "idle")
        code, out = self.restart(60, **self.LATE)
        self.assertEqual((code, self.live("DECIDE")), (0, True), out)
        self.assertNotEqual(self.panes_of()["DECIDE"], pane)

    def test_a_park_that_gives_up_leaves_the_side_run(self):
        (self.state / "desks-off.json").write_text(json.dumps({"WATCH": {"why": "test", "at": "2026-12-08T10:00:00Z"}}))
        side = self.side("WATCH")
        park = lambda: self.fleet("park", "WATCH", "--no-compact", "--force", FLEET_PARK_IF_IDLE="1")
        for status, says in (("busy", "busy"), ("idle", "a side run is still running")):
            self.status("WATCH", status)
            code, out = park()
            self.assertEqual((code, self.live("WATCH"), self.sides()), (75, True, {side: "running"}), out)
            self.assertIn(says, out)
        self.assertEqual(self.fleet("side", "stop-parent", "WATCH")[0], 0)
        code, out = park()
        self.assertEqual((code, self.live("WATCH")), (0, False), out)


class Relay(RestartCase):
    desks = "route,decide"

    def test_the_relay_agent_of_a_kept_desk_runs_again(self):
        for name, text in (("key", base64.b64encode(os.urandom(32)).decode()), ("token", "made-up")):
            (self.tmp / name).write_text(text + "\n")
            (self.tmp / name).chmod(0o600)
        (self.state / "relay.json").write_text(json.dumps({
            "self": {"name": "alpha", "key_file": str(self.tmp / "key")}, "peers": {},
            "relay": {"kind": "http", "endpoint": "http://127.0.0.1:9", "token_file": str(self.tmp / "token")}}))
        code, out = self.fleet("relay", "start", "--wait", "1", "--bound", "10m", "--parent", "DECIDE")
        self.assertEqual(code, 0, out)
        self.addCleanup(self.fleet, "relay", "stop")
        alive = lambda: "alive" in self.fleet("relay", "ls")[1]
        self.until(alive, 30)
        first, pane = self.get("relay/agent/side.json")["id"], self.panes_of()["DECIDE"]
        self.ok("dry_run")
        self.ok()
        self.assertNotEqual(self.panes_of()["DECIDE"], pane)
        self.until(alive, 30)
        second = self.get("relay/agent/side.json")["id"]
        rows = [json.loads(ln) for ln in (self.state / "sides.jsonl").read_text().splitlines()]
        self.assertEqual({r["id"]: (r["parent"], r["status"] == "running") for r in rows},
                         {first: ("DECIDE", False), second: ("DECIDE", True)})


if __name__ == "__main__":
    unittest.main(verbosity=2)
