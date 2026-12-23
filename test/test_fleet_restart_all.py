#!/usr/bin/env python3
"""fleet restart --all (issue #1063): its rules one by one, with the facts made up. No fleet, no tmux."""
import contextlib
import io
import json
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

    def test_work_that_only_names_a_server_is_work(self):
        for cmd in ("python3 test/test_fleet_mesh.py", "zsh -c cd /w/some-mcp && make release", "make -C /w/some-mcp",
                    "python3 /w/some-mcp/build_all.py", "node test_mcp.js", "bash /w/run-mcp"):
            self.assertEqual(len(left("  104   101 S     05:00    %s\n" % cmd)), 1, cmd)

    def test_a_server_that_began_later_is_not(self):
        for cmd in ("node /x/node_modules/typescript-language-server/lib/cli.mjs --stdio", "/go/bin/gopls serve", "uv run some-mcp",
                    "npm exec @x/mcp-server-files", "node /x/node_modules/@y/mcp/dist/index.js", "/x/bin/rust-analyzer"):
            self.assertEqual(left("  104   101 S     05:00    %s\n" % cmd), [], cmd)

    def test_a_shell_command_of_the_first_minute_is_one(self):
        self.assertEqual(len(left("  104   101 S     59:30    /bin/zsh -lc make all\n")), 1)
        self.assertEqual(left("  104   101 S     59:30    sh -c mcp-server-files /w\n"), [])
        self.assertEqual(left("  104   101 S     59:30    bash /opt/start-it.sh\n"), [])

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


def lane(**k):
    return dict({"state": "down", "cli": "claude", "session_id": "s1", "pane": "%1", "pid": 11, "acp": False, "desk": False,
                 "goalState": "none", "goalWait": False, "unread": 0, "begun": ["a", None], "stoppedAt": 1}, **k)


class Fake:
    """The mesh calls a run makes."""
    def __init__(self, roster, unread=0):
        self.roster, self.unread, self.sent = roster, unread, []

    def load_roster(self):
        return self.roster

    def unread_count(self, _):
        return self.unread

    def deliver(self, _, to, text, **__):
        self.sent.append((to, text))


class Run(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.on(mock.patch.dict(os.environ, {"FLEET_STATE": d.name, "FLEET_PAUSE_GAP": "0", "FLEET_RESTART_LOCK_WAIT": "0"}))
        self.started = []

    def on(self, patch):
        got = patch.start()
        self.addCleanup(patch.stop)
        return got

    def fake(self, roster, **k):
        mesh = Fake(roster, **k)
        self.on(mock.patch.object(ra, "roster_row", side_effect=lambda n: mesh.roster.get(n) or {}))
        self.on(mock.patch.object(ra, "start", side_effect=lambda m, rec, n, np, fd: self.started.append(n)))
        self.on(mock.patch.object(ra, "say"))
        return mesh

    def begin(self, mesh, old, targets):
        self.on(mock.patch.object(ra, "survey", return_value=(targets, {})))
        os.makedirs(os.path.join(self.dir, "restart"), exist_ok=True)
        with open(ra.record_path(), "w") as f:
            json.dump(old, f)
        return ra.begin(mesh, None, "")

    def test_a_lane_that_was_reopened_and_stopped_by_hand_stays_down(self):
        for resumed, want in ((None, ["X"]), ("b", [])):
            self.started = []
            mesh = self.fake({"X": {"at": "a", "resumedAt": resumed}})
            rec = self.begin(mesh, {"at": "t", "started": 1, "done": True, "lanes": {"X": lane()}}, {})
            with mock.patch.object(ra, "came_back", return_value="it does not run"):
                ra.bring_up(mesh, rec, [])
            self.assertEqual(self.started, want)
        self.assertEqual(rec["lanes"]["X"]["state"], "skipped")
        self.assertIn("somebody stopped it", rec["lanes"]["X"]["why"])

    def test_a_lane_started_anew_since_is_restarted_as_it_is_now(self):
        mesh = self.fake({"X": {"at": "b"}})
        rec = self.begin(mesh, {"at": "t", "started": 1, "done": True, "lanes": {"X": lane()}},
                         {"X": lane(state="pending", session_id="s2", begun=["b", None])})
        self.assertEqual((rec["lanes"]["X"]["state"], rec["lanes"]["X"]["session_id"]), ("pending", "s2"))

    def test_an_acp_lane_that_is_back_is_known_by_its_pid(self):
        mesh = self.fake({})
        for pid, want in ((12, "back"), (11, "pending")):
            rec = self.begin(mesh, {"id": "i", "at": "t", "started": ra.time.time(), "lanes": {"X": lane(state="back", acp=True, pane="")}},
                             {"X": lane(state="pending", acp=True, pane="", pid=pid)})
            self.assertEqual(rec["lanes"]["X"]["state"], want)

    def test_what_a_halted_run_owes_is_done_by_the_next(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=2)
        rec = {"id": "i", "lanes": {"X": lane(state="back", owe=True, cut=["turn"])}}
        confirm = self.on(mock.patch.object(ra, "confirm"))
        with mock.patch.object(ra.fp, "on", return_value=True):
            ra.after(mesh, rec, ["X"])
        self.assertEqual((mesh.sent, ra.summary(rec)[1]), ([], 3))
        ra.bring_up(mesh, rec, [])
        confirm.assert_called_once_with(rec, ["X"])
        self.assertEqual([t.split(".")[0] for _, t in mesh.sent],
                         ["You were restarted in place, in this same conversation", "2 message(s) wait in your inbox: run peer_inbox"])
        self.assertEqual(ra.summary(rec)[1], 0)

    def test_a_halt_inside_a_batch_still_finishes_the_lanes_that_are_back(self):
        mesh = self.fake({"A": {}, "B": {}})
        rec = {"id": "i", "lanes": {n: lane(state="pending") for n in "AB"}}
        did = self.on(mock.patch.object(ra, "after"))
        for name, value in (("work", {"A": [], "B": []}), ("go_on", None)):
            self.on(mock.patch.object(ra, name, return_value=value))
        self.on(mock.patch.object(ra.fp, "wait_load"))
        self.on(mock.patch.object(ra, "restart_worker", side_effect=[None, ra.Halt("x")]))
        with self.assertRaises(ra.Halt):
            ra.workers(mesh, rec, ["A", "B"], 0, 4, set(), [])
        did.assert_called_once_with(mesh, rec, ["A", "B"])

    def worker(self, looks):
        """restart_worker with these results of its looks at X: (why, the state at each look, was it stopped)."""
        mesh, states = self.fake({"X": {"at": "a"}}), []
        rec = {"id": "i", "lanes": {"X": lane(state="pending")}}

        def look(*_):
            states.append(rec["lanes"]["X"]["state"])
            return {"X": looks.pop(0)}
        self.on(mock.patch.object(ra, "hands_off", side_effect=lambda *_: contextlib.nullcontext((3, None))))
        self.on(mock.patch.object(ra, "survey_one", side_effect=lambda *_: lane(state="pending")))
        self.on(mock.patch.object(ra, "work", side_effect=look))
        self.on(mock.patch.object(ra, "facts", return_value={}))
        call = self.on(mock.patch.object(ra, "call", return_value=0))
        return ra.restart_worker(mesh, rec, "X", set(), []), states, call.called, rec["lanes"]["X"]["state"]

    def test_the_last_look_comes_after_messages_are_held(self):
        self.assertEqual(self.worker([[], []]), (None, ["pending", "down"], True, "down"))

    def test_a_turn_that_began_before_that_is_not_cut(self):
        self.assertEqual(self.worker([[], [{"what": "X is in the middle of a turn"}]]),
                         ("X is in the middle of a turn", ["pending", "down"], False, "pending"))

    def test_a_lane_that_cannot_be_checked_does_not_end_the_run(self):
        self.fake({})
        rec = {"lanes": {"X": lane(state="pending")}}
        self.assertIn("it can't be checked: OSError", ra.guarded(rec, "X", mock.Mock(side_effect=OSError("no"))))
        self.assertIsNone(ra.guarded({"lanes": {"X": lane()}}, "X", mock.Mock(side_effect=OSError("no"))))

    def test_a_message_waits_only_while_a_live_run_has_the_lane_down(self):
        import fleet_mesh as mesh
        me = {"pid": os.getpid(), "start": ra.fp.start_of(os.getpid())}
        for state, runner, held in (("down", me, True), ("back", me, False), ("pending", me, False), ("down", None, False),
                                    ("down", {"pid": os.getpid(), "start": "another"}, False)):
            ra.save({"id": "i", "lanes": {"X": lane(state=state)}, "runner": runner})
            self.assertEqual(bool(mesh.pause_hold("X")), held, (state, runner))
            self.assertEqual(mesh.wake("A", "X", "hi", {"cli": "codex", "transport": "acp"})[0] == "fleet pause", held)
        ra.save({"id": "i", "lanes": {"X": lane()}, "runner": me})
        with mock.patch.dict(os.environ, {"FLEET_RESTART_RUNNER": "7"}):
            self.assertIsNone(mesh.pause_hold("X"))

    def test_a_shortened_flag_is_refused(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            ra.main(["--al"])

    def test_every_kind_of_work_that_may_be_cut_is_told(self):
        import fleet_restart as fr
        self.assertEqual({"turn", "background", "publish", "typed", "dialog", "unknown", "release-gate", "goal-rearm", "side",
                          "browser-job", "sign-in", "test-slot"} - set(fr.CUT), set())


if __name__ == "__main__":
    unittest.main()
