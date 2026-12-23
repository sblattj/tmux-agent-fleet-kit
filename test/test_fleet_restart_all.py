#!/usr/bin/env python3
"""fleet restart --all (issue #1063): what counts as a command that a CLI other than Claude left running. No fleet, no tmux."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_restart_all as ra  # noqa: E402

PS = """  100     1 Ss    01:00:00 bash /state/launch/L.sh
  101   100 S+    59:59    /opt/bin/codex --yolo
  102   101 S     59:50    python3 /kit/lib/fleet_mesh.py serve
  103   101 S     10:00    node /opt/some-mcp/server.js
%s"""


class Mesh:
    @staticmethod
    def _tmux_argv(*a):
        return ["tmux"] + list(a)


def left(extra, cli="codex", ps=PS):
    """The background items of one lane whose pane runs the tree above plus these ps lines."""
    with mock.patch.object(ra.fp, "_lines", side_effect=lambda argv, **k: "%7 100\n%8 1\n" if argv[0] == "tmux" else ps % extra):
        tree = ra.trees(Mesh, {"L": {"pane": "%7"}})["L"]
    return [i["what"] for i in ra.commands("L", cli, tree)]


class Commands(unittest.TestCase):
    def test_the_cli_and_its_servers_are_not_commands(self):
        self.assertEqual(left(""), [])

    def test_a_program_that_began_later_is_one(self):
        self.assertEqual(left("  104   101 S     05:00    /bin/zsh -c make all\n"), ["L has a command running (zsh)"])

    def test_one_further_down_is_one_too(self):
        self.assertEqual(left("  104   103 S     05:00    sleep 400\n"), ["L has a command running (sleep)"])

    def test_what_began_with_the_lane_is_not(self):
        self.assertEqual(left("  104   101 S     59:30    some-helper\n"), [])

    def test_a_dead_child_nobody_reaped_runs_nothing(self):
        self.assertEqual(left("  104   101 Z+    05:00    (bash)\n"), [])

    def test_a_program_of_another_lane_is_not_ours(self):
        self.assertEqual(left("  104     1 S     05:00    sleep 400\n"), [])

    def test_claude_says_it_itself(self):
        self.assertEqual(left("  104   101 S     05:00    sleep 400\n", cli="claude"), [])

    def test_elapsed(self):
        self.assertEqual([ra._elapsed(t) for t in ("00:07", "01:02:03", "2-00:00:01")], [7, 3723, 172801])


class Unreadable(unittest.TestCase):
    def test_a_source_that_cannot_be_read_holds_every_lane(self):
        names = ("scan_outbox", "scan_auth", "scan_test_slot", "scan_sides", "scan_browser")
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FLEET_STATE": d}):
            patches = [mock.patch.object(ra.fp, n, return_value=[]) for n in names[1:]]
            patches.append(mock.patch.object(ra.fp, "scan_outbox", side_effect=ValueError("bad json")))
            for p in patches:
                p.start()
                self.addCleanup(p.stop)
            got = ra.attributed()
        self.assertEqual([(i["kind"], i["lane"]) for i in got], [("unreadable", None)])


if __name__ == "__main__":
    unittest.main()
