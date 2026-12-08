#!/usr/bin/env python3
"""Part of #505: messages to a desk that 1.0 retired go to its successor and never reopen it.
Controls: the same names in a fleet where the desk is live, or only off, still go to the desk itself. Temp state only."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_desks_off as desks_off  # noqa: E402
import fleet_desks_retired as retired  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

DESKS = ("ROUTE", "DECIDE", "INBOX", "WATCH", "LEARN", "LISTEN", "BROWSE")


class Retired(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX"))}
        env["FLEET_STATE"] = self.state
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        # status parked, so nothing here looks for a pane
        self.put("roster.json", {d: {"cli": "claude", "status": "parked", "session_id": "s-" + d} for d in DESKS})

    def put(self, name, value):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump(value, f)

    def retire(self, *desks, **other):
        off = {d: {"since": "2026-01-01T00:00:00Z", "by": "fleet update", "why": None, "retired": True, "prior": None}
               for d in desks}
        off.update(other)
        self.put("desks-off.json", off)

    def rows(self, name):
        return mesh._parse_lines(mesh._inbox_path(name))

    def test_names(self):
        old = ("WATCH", "LEARN", "LISTEN", "BROWSE")
        self.assertEqual([mesh.live_name(d) for d in old], list(old), "control: live desks keep their names")
        plain = {"since": "2026-01-01T00:00:00Z", "by": "human", "why": None}
        self.put("desks-off.json", {d: plain for d in old})
        self.assertEqual([mesh.live_name(d) for d in old], list(old), "control: off is not retired")
        self.retire(*old)
        self.assertEqual([mesh.live_name(d) for d in old], ["ROUTE", "DECIDE", "INBOX", "ROUTE"])
        self.retire(*old, INBOX=plain)
        self.assertEqual(mesh.live_name("LISTEN"), "DECIDE", "INBOX is off")
        self.put("desks-off.json", {"ROUTE": dict(plain, retired=True)})
        self.assertEqual(mesh.live_name("ROUTE"), "ROUTE", "a kept desk is never retired")

    def test_deliver_reaches_the_successor_and_never_reopens(self):
        with mock.patch.object(mesh, "reopen_or_heal", return_value=(None, None, "stub")) as reopen:
            mesh.deliver("w1", "WATCH", "before")
            self.assertEqual(reopen.call_args[0][1], "WATCH", "control: a parked desk is reopened today")
            reopen.reset_mock()
            self.retire("WATCH")
            out = mesh.deliver("w1", "WATCH", "after")
            self.assertEqual(reopen.call_args[0][1], "ROUTE")
        self.assertIn("w1 -> ROUTE", out)
        self.assertIn("WATCH was retired by the move to 1.0; messages to it go to ROUTE", out)
        self.assertEqual([r["text"] for r in self.rows("WATCH")], ["before"])
        self.assertEqual([r["text"] for r in self.rows("ROUTE")],
                         ["after\n[sent to WATCH: WATCH was retired by the move to 1.0; messages to it go to ROUTE]"])

    def test_native_send_to_browse_is_typed_and_names_the_command(self):
        live = {"cli": "claude", "status": "live", "pane": "%1"}
        self.put("roster.json", {"w1": live, "ROUTE": live, "BROWSE": dict(live, status="parked")})
        self.retire("BROWSE")
        os.environ.update(CLAUDECODE="1", FLEET_NAME="w1")
        with mock.patch.object(mesh, "wake", return_value=("typed", True, "")) as wake, \
                mock.patch.object(mesh, "stopped", return_value=False), \
                mock.patch.object(mesh, "spawn_waker"), mock.patch.object(mesh, "spawn_unread_watch"), \
                mock.patch.object(mesh, "_MCP_CALL", [True]):
            self.assertIn("call SendMessage", mesh.deliver("w1", "ROUTE", "direct"), "control: a plain send is native")
            wake.assert_not_called()
            out = mesh.deliver("w1", "BROWSE", "open a page")
            wake.assert_called_once()
            self.assertEqual(mesh._MCP_CALL, [True])
        for text in (out, self.rows("ROUTE")[-1]["text"]):
            self.assertIn("BROWSE was retired", text)
            self.assertIn("fleet browser-job request", text)
        self.assertNotIn("call SendMessage", out)
        self.assertNotIn("native", self.rows("ROUTE")[-1])

    def test_desks_on_and_off_say_retired(self):
        self.retire("WATCH")
        with mock.patch.object(desks_off, "_fleet", side_effect=AssertionError("ran a fleet command")):
            rc, lines = desks_off.on("WATCH")
            self.assertEqual(rc, 1)
            self.assertIn("retired by the move to 1.0; messages to it go to ROUTE", lines[0])
            self.assertEqual(desks_off.off("WATCH")[0], 0)
        self.assertTrue(desks_off.read()["WATCH"]["retired"])


if __name__ == "__main__":
    unittest.main()
