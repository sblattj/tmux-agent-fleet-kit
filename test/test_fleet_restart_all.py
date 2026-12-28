#!/usr/bin/env python3
"""fleet restart --all (issue #1063): its rules one by one, with the facts made up. No fleet, no tmux."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import fleet_left_running as left_running  # noqa: E402
import fleet_restart_all as ra  # noqa: E402

PS = """  100     1 Ss    01:00:00 bash /state/launch/L.sh
  101   100 S+    59:59    /opt/bin/codex --yolo
  102   101 S     59:50    python3 /kit/lib/fleet_mesh.py serve
  103   101 S     10:00    node /opt/some-mcp/server.js
%s"""


class Mesh:
    @staticmethod
    def _tmux_argv(*a):
        return ["tmux", "-S", "/nonexistent/no-server"] + list(a)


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
        self.assertEqual([left_running._elapsed(t) for t in ("00:07", "01:02:03", "2-00:00:01")], [7, 3723, 172801])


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
    return dict({"state": "down", "cli": "claude", "session_id": "s1", "pane": "%1", "server": "7:100", "pid": 11, "acp": False, "desk": False,
                 "goalState": "none", "goalWait": False, "begun": ["a", None], "stoppedAt": 1}, **k)


class Fake:
    """The mesh calls a run makes."""
    def __init__(self, roster, unread=0):
        self.roster, self.unread, self.sent, self.ids, self.results, self.reopens, self.quiet = roster, unread, [], [], [], [], []

    def load_roster(self):
        return self.roster

    def no_type(self, _):
        return False

    def entry_typed(self, _):
        return True

    def _wake_needed(self, _):
        return self.unread, False, None

    def _inbox_path(self, n):
        return n

    def _read_lines(self, _):
        return []

    def deliver(self, _, to, text, **k):
        self.sent.append((to, text))
        self.ids.append(k.get("message_id"))
        self.reopens.append(k.get("reopen", True))
        self.quiet += [to] if k.get("record_only") else []
        return self.results.pop(0) if self.results else "delivered"


class SamePane(unittest.TestCase):
    def test_a_pane_is_the_old_one_only_on_the_same_tmux_server(self):
        """A server ends with its last pane, and the next one hands out the same numbers."""
        mesh, f = mock.Mock(), {"L": {"paneAlive": True, "pane": "%1", "cli": "claude", "session_id": "s1"}}
        mesh.load_roster.return_value, mesh.swapped_session.return_value = {"L": {}}, False
        old = "it still runs in its old process"
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FLEET_STATE": d}), \
                mock.patch.object(ra, "facts", return_value=f):
            os.makedirs(os.path.join(d, "launch"))
            open(os.path.join(d, "launch", "L.sh"), "w").close()
            for server, want in (("7:100", old), ("8:100", None), ("7:200", None)):
                with mock.patch.object(ra, "server", return_value=server):
                    self.assertEqual(ra.came_back(mesh, "L", lane()), want, server)
            with mock.patch.object(ra, "server", side_effect=OSError("no answer")), self.assertRaises(OSError):
                ra.came_back(mesh, "L", lane())  # can't tell is not "it is back"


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
        self.on(mock.patch.object(ra, "facts", side_effect=lambda names: {n: {"name": n, "paneAlive": True} for n in names}))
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

    def test_a_pane_is_known_by_its_server_too(self):
        # the row that run stopped, and what runs now: another pane, or the same number on another server, is the one it brought up
        for now, want in (({}, "pending"), ({"pane": "%99"}, "back"), ({"server": "8:200"}, "back")):
            mesh = self.fake({})
            rec = self.begin(mesh, {"id": "i", "at": "t", "started": ra.time.time(), "lanes": {"X": lane(state="back")}},
                             {"X": lane(state="pending", **now)})
            self.assertEqual(rec["lanes"]["X"]["state"], want, now)

    def test_what_a_halted_run_owes_is_done_by_the_next(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=2)
        rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all", cut=["turn"])}}
        confirm = self.on(mock.patch.object(ra, "confirm"))
        with mock.patch.object(ra.fp, "on", return_value=True):
            ra.after(mesh, rec, ["X"])
        self.assertEqual((mesh.sent, ra.summary(rec)[1]), ([], 3))
        ra.bring_up(mesh, rec, [])
        confirm.assert_called_once_with(rec, ["X"])
        self.assertEqual([t.split(".")[0] for _, t in mesh.sent],
                         ["You were restarted in place, in this same conversation"])  # that wakes it for its messages too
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
        mesh = self.fake({})
        rec = {"id": "i", "lanes": {"X": lane(state="pending")}}
        self.assertIn("it can't be checked: OSError", ra.guarded(mesh, rec, "X", mock.Mock(side_effect=OSError("no"))))
        for now, state in (("it still runs in its old process", "pending"), (None, "back"), ("it does not run", "down"), (OSError("no"), "down")):
            rec = {"id": "i", "lanes": {"X": lane()}}
            with mock.patch.object(ra, "came_back", side_effect=[now]):
                why = ra.guarded(mesh, rec, "X", mock.Mock(side_effect=OSError("no")))
            self.assertEqual((rec["lanes"]["X"]["state"], bool(why)), (state, state == "pending"), now)

    def test_a_lane_that_runs_but_is_not_as_it_was_still_gets_its_messages(self):
        for why, state, owe, told in (("it runs, but fleet reopen was not content with it (log/fleet.log)", "failed", "all", 1), ("it came back in another conversation", "failed", "wake", 1),
                                      ("it does not run", "down", None, 0)):
            mesh = self.fake({"X": {"at": "a"}}, unread=1)
            rec = {"id": "i", "lanes": {"X": lane(cut=["turn"])}}
            ra.settle(rec, "X", why)
            self.assertEqual((rec["lanes"]["X"]["state"], rec["lanes"]["X"].get("owe")), (state, owe))
            with mock.patch.object(ra, "confirm"):
                ra.after(mesh, rec, ["X"])
            self.assertEqual(len(mesh.sent), told, why)

    def test_a_lane_whose_start_is_not_confirmed_gets_nothing_typed_and_both_commands_are_named(self):
        """Its window may show a sign-in or an empty conversation, so a wake or a goal could go to the wrong place."""
        self.on(mock.patch.object(ra.fp, "_log"))
        self.on(mock.patch.object(ra, "came_back", return_value=None))
        for cli in ("claude", "codex", "opencode", "agy", "kiro"):
            for why in (None, "it runs, but fleet desks restart was not content with it (log/fleet.log)", "it came back in another conversation"):
                row = {"cli": cli, "at": "a", "session_id": "s1", "launchPending": True}
                mesh = self.fake({"X": row}, unread=1)
                rec = {"id": "i", "lanes": {"X": lane(cli=cli, cut=["turn"], goalState="active")}}
                ra.settle(rec, "X", why)
                with mock.patch.object(ra.fp, "confirm_wave") as wave:
                    ra.after(mesh, rec, ["X"])
                    ra.finish(mesh, rec, None, None)  # which looks once more
                x = rec["lanes"]["X"]
                self.assertEqual((x["state"], x["owe"], mesh.sent, wave.call_count, rec["done"]), ("failed", "held", [], 0, True), (cli, why))
                lines, rc = ra.summary(rec)
                self.assertEqual(rc, 1)
                self.assertIn("fleet stop X, then fleet reopen X", lines[1])
                self.assertEqual("its start was not confirmed" in lines[1], why is None)
                row["launchPending"] = False  # confirmed after all: now it gets what waits
                with mock.patch.object(ra.fp, "confirm_wave"):
                    ra.after(mesh, rec, ["X"])
                self.assertEqual((len(mesh.sent), "owe" in x), (1, False), (cli, why))

    def test_the_next_run_still_names_a_lane_whose_start_is_not_confirmed(self):
        row = {"cli": "kiro", "at": "a", "session_id": "s1", "launchPending": True}
        mesh = self.fake({"X": row}, unread=1)
        old = {"id": "i", "at": "t", "started": 1, "done": True,
               "lanes": {"X": lane(cli="kiro", state="failed", why="w", owe="held", begun=["a", None])}}
        self.on(mock.patch.object(ra, "survey", return_value=({}, {"X": "its launch is not finished"})))
        os.makedirs(os.path.join(self.dir, "restart"))
        ra.save(old)
        rec = ra.begin(mesh, None, None)
        self.assertEqual((rec["lanes"]["X"]["owe"], rec["untouched"], mesh.sent), ("held", {}, []))
        self.assertIn("fleet stop X, then fleet reopen X", "\n".join(ra.summary(rec)[0]))

    def asked(self, sid, pane="%1"):
        """The file that a launch of X writes before its start is checked."""
        os.makedirs(os.path.join(self.dir, "launch"), exist_ok=True)
        with open(os.path.join(self.dir, "launch", "X.launch.json"), "w") as f:
            json.dump({"sessionId": sid, "pane": pane, "at": "before the pid was known"}, f)

    def held(self, row, asked="s1", **k):
        """A run that left X unconfirmed, its goal cut and a message waiting."""
        row = dict({"cli": "claude", "at": "a", "session_id": "s1", "launchPending": True, "pane": "%1"}, **row)
        self.asked(asked)
        mesh = self.fake({"X": row, "ROUTE": {"at": "a"}}, unread=1)
        self.on(mock.patch.object(ra.fp, "_log"))
        x = lane(state="failed", why="it runs, but its start was not confirmed", owe="held", cut=["turn"], goalState="active", **k)
        return mesh, row, {"id": "i", "at": "t", "started": 1, "done": True, "lanes": {"X": x}}

    def test_a_lane_started_again_with_the_two_commands_gets_what_it_is_owed(self):
        self.on(mock.patch.object(ra, "came_back", return_value=None))
        mesh, row, rec = self.held({"resumedAt": "b", "launchPending": False})
        with mock.patch.object(ra.fp, "confirm_wave") as wave:
            ra.after(mesh, rec, ["X"])
        x = rec["lanes"]["X"]
        self.assertEqual((x["state"], "owe" in x, "why" in x, wave.call_count, len(mesh.sent)), ("back", False, False, 1, 1))
        self.assertEqual(ra.summary(rec)[1], 0)

    def test_a_lane_whose_second_start_is_not_confirmed_either_is_still_named(self):
        mesh, row, rec = self.held({"resumedAt": "b"})
        self.on(mock.patch.object(ra, "survey", return_value=({}, {"X": "its launch is not finished"})))
        os.makedirs(os.path.join(self.dir, "restart"))
        ra.save(rec)
        rec = ra.begin(mesh, None, None)
        lines, rc = ra.summary(rec)
        self.assertEqual((rc, mesh.sent), (1, []))
        self.assertIn("fleet stop X, then fleet reopen X", "\n".join(lines))

    def test_an_unconfirmed_lane_that_somebody_started_anew_is_restarted_as_it_is_now(self):
        for now, why in (({"session_id": "s2"}, "it came back in another conversation; its own is session s1"),
                         ({"cli": "codex"}, "it came back on codex, it was on claude")):
            mesh, row, rec = self.held(dict({"resumedAt": "b", "launchPending": False}, **now))
            new = lane(state="pending", **now)
            with mock.patch.object(ra, "came_back", return_value=why):
                rec = self.begin(mesh, rec, {"X": new})
            self.assertEqual((rec["lanes"]["X"], mesh.sent), (new, []))

    def test_a_lane_whose_second_start_lost_its_session_id_is_still_named(self):
        """OpenCode at a sign-in screen: bin/fleet empties the id in the row and the launch stays unconfirmed."""
        mesh, row, rec = self.held({"resumedAt": "b", "session_id": None})
        self.on(mock.patch.object(ra, "came_back", return_value="it came back in another conversation; its own is session s1"))
        self.on(mock.patch.object(ra, "survey", return_value=({}, {"X": "its launch is not finished"})))
        os.makedirs(os.path.join(self.dir, "restart"))
        ra.save(rec)
        rec = ra.begin(mesh, None, None)
        self.assertEqual((rec["lanes"]["X"]["owe"], rec["lanes"]["X"]["session_id"], mesh.sent), ("held", "s1", []))

    def test_a_start_that_begins_during_the_look_at_a_held_lane_is_left_alone(self):
        mesh, row, rec = self.held({"launchPending": False})

        def look(*_):
            row.update(resumedAt="b", launchPending=True)
        self.on(mock.patch.object(ra, "came_back", side_effect=look))
        ra.after(mesh, rec, ["X"])
        self.assertEqual((rec["lanes"]["X"]["owe"], mesh.sent), ("held", []))

    def test_an_unconfirmed_lane_that_ran_again_and_was_then_stopped_is_not_named(self):
        """Started again (in its session, or anew) and confirmed, then stopped on purpose: not running, like any other."""
        self.on(mock.patch.object(ra, "came_back", return_value="it does not run"))
        self.on(mock.patch.object(ra, "survey", side_effect=lambda *_: ({}, {"X": "not running"})))
        os.makedirs(os.path.join(self.dir, "restart"))
        for now, named in (({"resumedAt": "b"}, False), ({"at": "b", "session_id": "s2"}, False), ({}, True),
                           ({"resumedAt": "b", "session_id": None}, True)):  # its own session is only on this record
            mesh, row, rec = self.held(dict({"launchPending": False}, **now), begun=["a", None])
            ra.save(rec)
            rec = ra.begin(mesh, None, None)
            self.assertEqual(("X" in rec["lanes"], "X" in rec["untouched"]), (named, not named), now)

    def test_an_unconfirmed_lane_is_named_with_commands_that_work(self):
        for now, has, lacks in (({}, "then: fleet stop X, then fleet reopen X", "If it was stopped"),
                                ({"launchPending": False}, "If it was stopped since, fleet reopen X starts it", "fleet stop X"),
                                ({"session_id": None}, "then: fleet stop X, then fleet reopen X", "If it was stopped"),
                                ({"session_id": None, "launchPending": False}, "If it was stopped since, fleet reopen X starts it", "fleet stop X"),
                                ({"session_id": None, "at": "later", "resumedAt": "later", "asked": "s2"}, "Once it is stopped, only a new fleet launch starts it again", "fleet reopen"),
                                ({"session_id": None, "asked": "s2", "desk": True}, "Once it is stopped, fleet reopen X starts it in a new conversation", "Look at it")):
            desk = now.pop("desk", False)
            mesh, row, rec = self.held(now, asked=now.pop("asked", "s1"))
            rec["lanes"]["X"]["desk"] = desk
            line = [t for t in ra.summary(rec)[0] if t.startswith("DID NOT COME BACK X (claude, session s1)")][0]
            self.assertIn(has, line)
            self.assertNotIn(lacks, line)
            self.assertNotIn("fleet park", line)  # a park refuses a desk, and a running lane with no session id
            self.assertEqual("it runs" in line, bool(row["launchPending"]))

    def test_a_lost_session_id_is_known_only_for_a_held_lane_whose_last_launch_asked_for_it(self):
        for now, change, asked, sid in (({}, {}, "s1", "s1"), ({"launchPending": False}, {}, "s1", "s1"),
                                        ({"at": "later", "resumedAt": "later"}, {}, "s1", "s1"),  # the reopen that the summary names
                                        ({"at": "later", "resumedAt": "later"}, {}, "s2", None),  # a resume of another conversation
                                        ({"at": "later"}, {}, "", None),  # started anew, and no id yet
                                        ({}, {"owe": None, "state": "down"}, "s1", "s1"), ({}, {"owe": None, "state": "down"}, "s2", None),
                                        ({"cli": "codex"}, {}, "s1", None), ({}, {"owe": "wake"}, "s1", None), ({"session_id": "s2"}, {}, "s1", None)):
            mesh, row, rec = self.held(dict({"session_id": None}, **now), asked=asked)
            rec["lanes"]["X"].update(change)
            ra.save(rec)
            self.assertEqual((ra.main(["--held-id", "X"]), ra.say.call_args[0][0]), (0, sid or ""), (now, change, asked))
        self.held({"session_id": None})
        self.asked("s1", "%0")  # the file of the launch before the last one
        self.assertEqual((ra.main(["--held-id", "X"]), ra.say.call_args[0][0]), (0, ""))

    def test_a_start_that_lost_its_session_id_is_not_confirmed(self):
        for asked, owe, why in (("s1", "held", ra.UNSURE), ("s2", "wake", "it came back in another conversation; its own is session s1")):
            mesh, row, rec = self.held({"session_id": None}, asked=asked)
            self.on(mock.patch.object(ra, "launched", return_value=1))
            ra.settle(rec, "X", "it came back in another conversation; its own is session s1")
            self.assertEqual((rec["lanes"]["X"]["owe"], rec["lanes"]["X"]["why"]), (owe, why))

    def test_the_wait_for_somebody_elses_launch_ends(self):
        mesh, row, rec = self.held({})
        self.on(mock.patch.dict(os.environ, {"FLEET_RESTART_LOCK_WAIT": "7"}))
        clock = [0]
        self.on(mock.patch.object(ra.time, "monotonic", side_effect=lambda: clock[0]))
        self.on(mock.patch.object(ra.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s) if clock[0] < 100 else self.fail("no end")))
        self.on(mock.patch.object(ra, "hands_off", side_effect=lambda *_: contextlib.nullcontext((None, "busy"))))
        ra.proof_over(mesh, "X", rec["lanes"]["X"])
        self.assertEqual(clock[0], 7)

    def test_a_lane_between_the_two_commands_stays_named(self):
        self.on(mock.patch.object(ra, "came_back", return_value="it does not run"))
        mesh, row, rec = self.held({"launchPending": False})
        with mock.patch.object(ra, "facts", return_value={"X": {"paneAlive": False}}):
            ra.after(mesh, rec, ["X"])
        self.assertEqual((rec["lanes"]["X"]["owe"], mesh.sent), ("held", []))
        self.assertIn("If it was stopped since, fleet reopen X starts it", "\n".join(ra.summary(rec)[0]))

    def test_the_news_of_the_end_wakes_no_lane_whose_start_is_not_confirmed(self):
        mesh, row, rec = self.held({})
        rec["lanes"]["ROUTE"] = lane(state="back", desk=True)
        for me, quiet in (("X", ["X"]), (None, [])):
            mesh.sent, mesh.quiet = [], []
            ra.finish(mesh, rec, me, None)
            self.assertEqual((sorted(to for to, _ in mesh.sent), mesh.quiet), (sorted({"ROUTE", me} - {None}), quiet))

    def test_a_pause_leaves_no_wake_for_a_lane_whose_start_is_not_confirmed(self):
        mesh, row, rec = self.held({})
        with mock.patch.object(ra.fp, "on", return_value=True), mock.patch.object(ra.fp, "hold") as hold:
            ra.after(mesh, rec, ["X"])
            self.assertEqual((hold.call_count, rec["lanes"]["X"]["owe"]), (0, "held"))
            row["launchPending"] = False  # control: a confirmed one is woken by fleet resume
            with mock.patch.object(ra, "came_back", return_value=None):
                ra.after(mesh, rec, ["X"])
            self.assertEqual(hold.call_count, 1)

    def test_a_start_that_is_still_being_confirmed_is_waited_for(self):
        """launchPending is true during every good launch, and that one holds the lane's lock."""
        mesh, row, rec = self.held({})
        rec["lanes"]["X"].update(state="down")
        rec["lanes"]["X"].pop("owe")
        self.on(mock.patch.dict(os.environ, {"FLEET_RESTART_LOCK_WAIT": "5"}))
        self.on(mock.patch.object(ra.time, "sleep"))
        self.on(mock.patch.object(ra, "came_back", return_value=None))
        looks = []

        def lock(*_):
            looks.append(1)
            if len(looks) < 3:
                return contextlib.nullcontext((None, "a lifecycle command is in progress"))
            row["launchPending"] = False
            return contextlib.nullcontext((3, None))
        self.on(mock.patch.object(ra, "hands_off", side_effect=lock))
        with mock.patch.object(ra.fp, "confirm_wave"):
            ra.late(mesh, rec)
        self.assertEqual((rec["lanes"]["X"]["state"], len(looks)), ("back", 3))

    def test_the_runner_of_a_desk_wakes_nobody_whose_start_is_not_confirmed(self):
        """tell() of bin/fleet-desks-restart as it stands there, with a python3 that notes who is sent a line."""
        with open(os.path.join(HERE, "..", "bin", "fleet-desks-restart")) as f:
            tell = re.search(r"^tell\(\) \{.*?^\}\n", f.read(), re.M | re.S).group(0)
        roster = os.path.join(self.dir, "roster.json")
        for desk, rall, pending, up, want in (
                ("INBOX", "1", "INBOX", 0, "INBOX=1 ROUTE=0"), ("INBOX", "1", "", 0, "INBOX=0 ROUTE=0"), ("INBOX", "", "INBOX ROUTE", 0, "INBOX=0 ROUTE=0"),
                ("INBOX", "1", "INBOX", 1, "INBOX=0 ROUTE=0"),  # it is down: that line may bring it back
                ("INBOX", "1", "ROUTE", 0, "INBOX=0 ROUTE=1"), ("ROUTE", "1", "DECIDE", 0, "ROUTE=0 DECIDE=1")):
            with open(roster, "w") as f:
                json.dump({n: {"launchPending": n in pending.split()} for n in ("INBOX", "ROUTE", "DECIDE")}, f)
            got = subprocess.run(["bash", "-uc", 'log() { :; }; new_pane() { return %d; }; python3() { echo "$4=$FLEET_SEND_RECORD_ONLY" >&3; }\n'
                                  'desk=%s rall="%s" newp=%%2 ROOT=/r STATE="$1"\n%s\ntell "restart of $desk FAILED: x" 3>&1' % (up, desk, rall, tell),
                                  "_", self.dir],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual((got.stdout.split(), got.stderr), (want.split(), ""), (desk, rall, pending, up))

    def test_a_line_that_is_only_for_the_inbox_is_sent_so(self):
        import fleet_mesh as mesh
        for v, want in (("1", True), ("0", False)):
            with mock.patch.dict(os.environ, {"FLEET_SEND_RECORD_ONLY": v}), mock.patch.object(mesh, "deliver", return_value="") as sent, \
                    contextlib.redirect_stdout(io.StringIO()):
                mesh.main(["fleet_mesh.py", "send", "desk-restart", "ROUTE", "x"])
            self.assertEqual(sent.call_args[1]["record_only"], want)

    def test_a_reopen_keeps_the_conversation_of_a_lane_this_run_left_down_or_unconfirmed(self):
        """The question bin/fleet-lifecycle asks before it reopens a lane, put to jq as it stands there."""
        with open(os.path.join(HERE, "..", "bin", "fleet-lifecycle")) as f:
            ask = re.search(r"--slurpfile r \"\$STATE/roster.json\" \\\n\s+'([^']+)' \"\$STATE/restart/rolling.json\"", f.read()).group(1)
        rows, record = os.path.join(self.dir, "roster.json"), os.path.join(self.dir, "rolling.json")
        for x, row, keeps in ((lane(), {}, True), (lane(state="failed", owe="held"), {}, True), (lane(state="failed", owe="wake"), {}, False),
                              (lane(state="failed", owe="held"), {"resumedAt": "b"}, True),  # its second start failed too
                              (lane(state="failed", owe="held"), {"session_id": "s2"}, False), (lane(state="back"), {}, False)):
            for path, d in ((rows, {"X": dict({"at": "a", "session_id": "s1"}, **row)}), (record, {"lanes": {"X": x}})):
                with open(path, "w") as f:
                    json.dump(d, f)
            rc = subprocess.call(["jq", "-e", "--arg", "n", "X", "--slurpfile", "r", rows, ask, record], stdout=subprocess.DEVNULL)
            self.assertEqual(rc == 0, keeps, (x["state"], x.get("owe"), row))

    def test_kiro_is_found_where_the_launcher_finds_it(self):
        """lib/fleet_cli_bin.sh looks in the per-user install dirs too, when PATH has none."""
        for d in (".kiro/bin", ".local/bin"):
            home = os.path.join(self.dir, d.replace("/", "_"))
            os.makedirs(os.path.join(home, d))
            f = os.path.join(home, d, "kiro-cli")
            with open(f, "w") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(f, 0o755)
            env = {k: v for k, v in os.environ.items() if k != "FLEET_KIRO_BIN"}
            with mock.patch.dict(os.environ, dict(env, HOME=home, PATH="/usr/bin:/bin"), clear=True):
                self.assertIsNone(ra.kiro_signed_out({"cli": "kiro"}), d)

    def test_any_line_that_nobody_was_woken_for_wakes_the_lane(self):
        import fleet_mesh as mesh
        ra.save({"id": "i", "lanes": {"X": lane()}})
        box = os.path.join(self.dir, "inbox", "X.jsonl")
        os.makedirs(os.path.dirname(box))
        with open(box, "w") as f:  # two lines that came natively and one that was held: only that one needs a wake
            for i, k in enumerate(({"via": "native"}, {"via": "native"}, {})):
                f.write(json.dumps(dict(k, id=str(i), **{"from": "A", "text": "t"})) + "\n")
        told = self.on(mock.patch.object(mesh, "deliver"))
        ra.nudge(mesh, {"id": "i", "lanes": {"X": lane()}}, "X")
        self.assertEqual(told.call_count, 1)
        with open(os.path.join(self.dir, "inbox", "X.cursor"), "w") as f:
            f.write("3")
        ra.nudge(mesh, {"id": "i", "lanes": {"X": lane()}}, "X")
        self.assertEqual(told.call_count, 1)

    def test_a_wake_that_went_with_the_old_process_is_done_again(self):
        import fleet_mesh as mesh
        self.on(mock.patch.object(ra, "say"))
        self.on(mock.patch.object(ra, "confirm"))
        self.on(mock.patch.object(ra, "facts", side_effect=lambda names: {n: {"name": n, "paneAlive": True} for n in names}))
        told = self.on(mock.patch.object(mesh, "deliver", return_value="delivered"))
        os.makedirs(os.path.join(self.dir, "inbox"))
        rows = {"C": {"cli": "codex", "at": "a"}, "O": {"cli": "opencode", "at": "a"},
                "A": {"cli": "claude", "transport": "acp", "at": "a"}, "T": {"cli": "claude", "at": "a"}}
        self.on(mock.patch.object(ra, "roster_row", side_effect=rows.get))
        self.on(mock.patch.object(ra, "restarted_since", return_value=False))
        for n in rows:
            with open(os.path.join(self.dir, "inbox", n + ".jsonl"), "w") as f:
                f.write(json.dumps({"id": "1", "from": "B", "text": "t"}) + "\n")
            mesh.mark_woken(n)
        rec = {"id": "i", "lanes": {n: lane(state="back", owe="all", cli=rows[n]["cli"]) for n in rows}}
        ra.after(mesh, rec, list(rows))  # T: its pane lock was held, so a pointer typed before the stop showed as a turn
        self.assertEqual(sorted(c[0][1] for c in told.call_args_list), ["A", "C", "O"])
        self.assertFalse([n for n, x in rec["lanes"].items() if x.get("owe")])
        told.reset_mock()  # also when it came back as another: its old process is gone as well
        mesh.mark_woken("C")
        x = rec["lanes"]["C"]
        x.update(state="failed", why="it came back in another conversation", owe="wake")
        ra.after(mesh, rec, ["C"])
        self.assertEqual(told.call_count, 1)

    def test_a_message_after_the_first_wake_of_a_run_gets_its_own(self):
        """The real deliver(): it sends nothing for the id of a line that was read, or that a wake landed for."""
        import fleet_mesh as mesh
        for k in [k for k in os.environ if k.startswith(("FLEET_", "TMUX")) and k != "FLEET_STATE"]:
            os.environ.pop(k)  # put back by setUp's patch
        self.on(mock.patch.object(ra, "say"))
        self.on(mock.patch.object(ra, "confirm"))
        self.on(mock.patch.object(ra, "facts", side_effect=lambda names: {n: {"name": n, "paneAlive": True} for n in names}))
        row = {"cli": "codex", "status": "live", "session_id": "s1", "at": "a", "pane": ""}
        with open(os.path.join(self.dir, "roster.json"), "w") as f:
            json.dump({"C": row}, f)
        os.makedirs(os.path.join(self.dir, "inbox"))
        inbox = os.path.join(self.dir, "inbox", "C.jsonl")

        def message(i):
            with open(inbox, "a") as f:
                f.write(json.dumps({"id": i, "at": mesh.now(), "from": "B", "to": "C", "text": i}) + "\n")
        for read in (True, False):  # the first wake was read, or only landed
            for f in (inbox, mesh._woken_path("C"), os.path.join(self.dir, "inbox", "C.cursor")):
                if os.path.exists(f):
                    os.remove(f)
            with mock.patch.object(mesh, "_wake", return_value=("queue", True, "sent")) as wake:
                rec = {"id": "i", "lanes": {"C": lane(state="pending", cli="codex", pane="")}}
                message("m1")
                self.assertTrue(ra.nudge(mesh, rec, "C"))
                self.assertEqual(wake.call_count, 1)
                self.assertTrue(ra.nudge(mesh, rec, "C"))
                self.assertEqual(wake.call_count, 1, "control: nothing new waits")
                if read:
                    with open(os.path.join(self.dir, "inbox", "C.cursor"), "w") as f:
                        f.write(str(len(mesh._read_lines(inbox))))
                message("m2")
                self.assertTrue(ra.nudge(mesh, rec, "C"))
                self.assertEqual(wake.call_count, 2)
                message("what is %s1 about?" % ra.nudge_id(mesh, rec, "C")[:-1])  # one that names such a line is no such line
                self.assertTrue(ra.nudge(mesh, rec, "C"))
                self.assertEqual(wake.call_count, 3)
                self.assertFalse(ra.waits(mesh, "C"))

    def test_a_wake_tried_again_leaves_one_line(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        lines = ["m1"]
        mesh._read_lines = lambda _: lines
        rec = {"id": "i", "lanes": {"X": lane()}}
        ra.nudge(mesh, rec, "X")
        lines.append(json.dumps({"id": mesh.ids[0]}))
        ra.nudge(mesh, rec, "X")
        self.assertEqual(len(set(mesh.ids)), 1)

    def test_no_child_of_the_run_keeps_the_switch_of_a_detached_one(self):
        self.on(mock.patch.dict(os.environ, {"FLEET_RESTART_DETACHED": "1"}))
        self.on(mock.patch.object(ra.fp, "caller", return_value="X"))
        seen = []
        self.on(mock.patch.object(ra, "run", side_effect=lambda a, me: seen.append("FLEET_RESTART_DETACHED" in os.environ) or 0))
        self.assertEqual((ra.main(["--all"]), seen), (0, [False]))

    def test_the_caller_of_a_detached_run_hears_that_it_could_not_finish(self):
        import fleet_mesh as mesh
        self.on(mock.patch.object(ra.fp, "caller", return_value="X"))
        self.on(mock.patch.object(ra, "run", side_effect=OSError("no")))
        told = self.on(mock.patch.object(mesh, "deliver"))
        with mock.patch.dict(os.environ, {"FLEET_RESTART_DETACHED": "1"}):
            self.assertEqual(ra.main(["--all"]), 1)
        self.assertEqual([c[0][1] for c in told.call_args_list], ["X"])

    def test_that_news_wakes_no_caller_whose_start_is_not_confirmed(self):
        import fleet_mesh as mesh
        self.on(mock.patch.object(ra.fp, "caller", return_value="X"))
        self.on(mock.patch.object(ra, "run", side_effect=OSError("no")))
        told = self.on(mock.patch.object(mesh, "deliver"))
        for pending in (True, False):
            with mock.patch.dict(os.environ, {"FLEET_RESTART_DETACHED": "1"}), \
                    mock.patch.object(ra, "roster_row", return_value={"launchPending": pending}):
                ra.main(["--all"])
        self.assertEqual([c[1]["record_only"] for c in told.call_args_list], [True, False])

    def test_one_lane_that_cannot_be_read_does_not_hold_up_the_others(self):
        def look(_, rows, cut, touch):
            if "B" in rows:
                raise OSError("no")
            return {n: [] for n in rows}
        with mock.patch.object(ra, "work", side_effect=look):
            got = ra.looked(None, {"A": lane(), "B": lane()}, set())
        self.assertEqual((got["A"], got["B"][0]["kind"]), ([], "unreadable"))

    def test_the_session_of_a_lane_that_came_back_wrong_is_not_forgotten(self):
        for at, want in (("a", ("failed", "s1")), ("b", ("pending", "s2"))):
            mesh = self.fake({"X": {"at": at}})
            rec = self.begin(mesh, {"at": "t", "started": 1, "done": True, "lanes": {"X": lane(state="failed", why="it came back in another conversation")}},
                             {"X": lane(state="pending", session_id="s2")})
            self.assertEqual((rec["lanes"]["X"]["state"], rec["lanes"]["X"]["session_id"]), want)

    def test_it_is_still_named_when_its_cli_runs_a_swapped_session(self):
        mesh = self.fake({"X": {"at": "a"}})
        self.on(mock.patch.object(ra, "survey", return_value=({}, {"X": "its CLI runs another session"})))
        os.makedirs(os.path.join(self.dir, "restart"))
        ra.save({"at": "t", "started": 1, "done": True, "lanes": {"X": lane(state="failed", why="it came back in another conversation")}})
        rec = ra.begin(mesh, None, None)
        self.assertEqual((rec["lanes"]["X"]["state"], rec["untouched"], ra.summary(rec)[1]), ("failed", {}, 1))

    def test_a_pause_in_the_middle_leaves_a_marker_for_the_resume(self):
        mesh = self.fake({"X": {"at": "a"}, "Y": {"at": "a"}}, unread=1)
        rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all"), "Y": lane(state="back")}}
        self.on(mock.patch.object(ra.fp, "on", return_value=True))
        hold = self.on(mock.patch.object(ra.fp, "hold", return_value="held"))
        ra.after(mesh, rec, ["X", "Y"])
        hold.assert_called_once_with("X")
        self.assertEqual((mesh.sent, rec["lanes"]["X"]["owe"]), ([], "all"))
        self.on(mock.patch.object(ra.fp, "_log"))
        self.assertEqual((ra.finish(mesh, rec, None, None), rec["done"]), (3, False))  # so the next run goes on with it

    def test_a_lane_that_was_parked_since_is_not_woken(self):
        mesh = self.fake({"X": {"at": "a", "status": "parked"}}, unread=1)
        rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all")}}
        ra.after(mesh, rec, ["X"])
        self.assertEqual((mesh.sent, "owe" in rec["lanes"]["X"]), ([], False))

    def test_a_goal_that_ran_again_and_stopped_is_not_armed_once_more(self):
        self.fake({})
        for stopped, armed in ((90, True), (110, False)):  # before the lane was up again: the restart did that
            rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all", goalState="active", upAt=100.5)}}
            seen = []
            with mock.patch.object(ra, "facts", return_value={"X": {"name": "X", "goalState": "stopped", "goalStoppedAt": stopped}}), \
                    mock.patch.object(ra.fp, "confirm_wave", side_effect=lambda *a, **k: seen.extend(k["facts"]())):
                ra.confirm(rec, ["X"])
            self.assertEqual((seen[0]["goalState"] == "stopped", bool(rec.get("warnings"))), (armed, not armed))

    def test_a_goal_counts_as_run_again_from_the_launch_on(self):  # not from when the start was proven, up to a minute later
        os.makedirs(os.path.join(self.dir, "launch"))
        sh = os.path.join(self.dir, "launch", "X.sh")
        open(sh, "w").close()
        os.utime(sh, (500, 500))
        self.assertEqual(ra.launched("X", {"stoppedAt": 400}), 500)
        self.assertGreater(ra.launched("X", {"stoppedAt": 600}), 600)  # an old script: not of this start

    def test_a_lane_the_run_gave_up_on_gets_its_messages_again(self):
        import fleet_mesh as mesh
        rec = {"id": "i", "lanes": {"X": lane()}, "runner": {"pid": os.getpid(), "start": ra.fp.start_of(os.getpid())}}
        fake = self.fake({"X": {"at": "a"}}, unread=1)
        ra.save(rec)
        self.assertIn("is restarting X", mesh.restart_all_hold("X") or "")
        ra.settle(rec, "X", "it does not run")
        self.assertEqual((rec["lanes"]["X"]["state"], mesh.restart_all_hold("X")), ("down", None))
        fake.roster["X"] = {"at": "b"}  # somebody reopened it while the run went on
        self.on(mock.patch.object(ra, "came_back", return_value=None))
        self.on(mock.patch.object(ra.fp, "_log"))
        self.assertEqual((ra.finish(fake, rec, None, None), rec["lanes"]["X"]["state"]), (0, "back"))
        self.assertEqual(fake.sent, [("X", "Messages wait in your inbox: run peer_inbox")])

    def test_what_a_failed_lane_is_owed_is_done_before_the_next_look_at_it(self):
        mesh, seen = self.fake({"X": {"at": "a"}}, unread=1), []
        old = {"id": "i", "at": "t", "started": ra.time.time(), "done": False, "warnings": ["WARN old"],
               "lanes": {"X": lane(state="failed", why="it runs, but fleet reopen was not content with it", owe="all")}}
        self.on(mock.patch.object(ra, "confirm", side_effect=lambda rec, n: (seen.append("goal"), ra.warn(rec, "WARN new"))))
        self.on(mock.patch.object(ra, "survey", side_effect=lambda m: seen.append("look") or ({"X": lane(state="pending")}, {})))
        os.makedirs(os.path.join(self.dir, "restart"))
        ra.save(old)
        rec = ra.begin(mesh, None, None)
        self.assertEqual((seen, rec["warnings"], len(mesh.sent)), (["goal", "look"], ["WARN new"], 1))

    def test_a_lane_that_was_never_stopped_is_woken_for_what_waited(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        self.on(mock.patch.object(ra, "came_back", return_value="it still runs in its old process"))
        rec = {"id": "i", "lanes": {"X": lane()}}
        ra.bring_up(mesh, rec, [])
        self.assertEqual((rec["lanes"]["X"]["state"], len(mesh.sent), self.started), ("pending", 1, []))

    def test_a_wake_that_failed_is_tried_again_and_then_named(self):
        self.on(mock.patch.object(ra.fp, "_log"))
        self.on(mock.patch.object(ra, "confirm"))
        bad = "delivered fleet -> X (inbox written; wake via http FAILED: timed out)"
        for results, cut, rc, sent in (([bad], [], 0, 2), ([bad, bad], [], 3, 2), ([bad, bad], ["turn"], 0, 3),
                                       (["delivered (deferred (stale: old); not typed, tmux notice left)"] * 2, [], 3, 2),
                                       (["deferred (busy); no retry started, the message waits unread"] * 2, [], 3, 2)):
            mesh = self.fake({"X": {"at": "a"}}, unread=1)
            mesh.results = list(results)
            rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all", cut=cut)}}
            ra.after(mesh, rec, ["X"])
            self.assertEqual(rec["lanes"]["X"]["owe"], "wake")
            self.assertEqual((ra.finish(mesh, rec, None, None), len(mesh.sent), rec["done"]), (rc, sent, True))

    def test_a_lane_cut_twice_in_one_record_hears_it_twice(self):
        mesh = self.fake({"X": {"at": "a"}})
        for at in (5.5, 90.5):
            ra.tell_cut(mesh, {"id": "i", "lanes": {"X": lane(state="back", owe="all", cut=["turn"], stoppedAt=at)}}, "X")
        self.assertEqual(len(set(mesh.ids)), 2)

    def test_a_lane_that_was_stopped_by_hand_before_its_news_is_not_started_for_it(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        self.on(mock.patch.object(ra, "facts", return_value={"X": {"name": "X", "paneAlive": False}}))
        rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all", cut=["turn"])}}
        ra.after(mesh, rec, ["X"])
        self.assertEqual((mesh.sent, "owe" in rec["lanes"]["X"], ra.summary(rec)[1]), ([], False, 1))

    def test_a_pause_before_the_first_look_keeps_what_the_old_run_owed(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        old = {"id": "i", "at": "t", "started": 1, "done": False, "lanes": {"X": lane(state="back", owe="all", cut=["turn"])}}
        self.on(mock.patch.object(ra.fp, "_log"))
        self.on(mock.patch.object(ra.fp, "hold", return_value="held"))
        with mock.patch.object(ra.fp, "on", return_value=True):
            self.assertEqual(self.begin(mesh, old, {}), 3)
        ra.survey.assert_not_called()
        self.assertEqual((ra.read_rolling()["lanes"]["X"]["owe"], ra.read_rolling()["done"]), ("all", False))

    def test_a_lane_reopened_by_hand_still_hears_what_was_cut(self):
        for ago, wrong, sent in ((60, None, 1), (60, "it does not run", 0), (ra.GO_ON + 60, None, 0)):
            mesh = self.fake({"X": {"at": "a", "resumedAt": "b"}})
            old = {"id": "i", "at": "t", "started": 1, "done": True,
                   "lanes": {"X": lane(cut=["turn"], givenUp=True, stoppedAt=ra.time.time() - ago)}}
            with mock.patch.object(ra, "came_back", return_value=wrong):
                rec = self.begin(mesh, old, {"X": lane(state="pending", pane="%2")})
            told = [m for m in mesh.sent if "your turn was cut" in str(m)]
            self.assertEqual((len(told), rec["lanes"]["X"]["state"]), (sent, "pending"), (ago, wrong))

    def test_a_notice_is_the_doorbell_of_a_desk_that_is_never_typed_into(self):
        self.assertFalse(ra.not_woken("deferred (role decide never gets typed keys (FLEET_NO_TYPE_ROLES)); not typed, tmux notice left", lane()))
        self.assertTrue(ra.not_woken("deferred (stale: old code); not typed, tmux notice left", lane()))
        kiro = "deferred (the Kiro goal workflow w1 works this lane's goal; its next step reads the inbox); not typed, tmux notice left"
        self.assertEqual([ra.not_woken(kiro, lane(cut=c)) for c in ([], ["turn"])], [False, True])

    def test_a_goal_cleared_after_it_ran_again_is_not_armed(self):
        for reads, armed in ((["active", "none"], False), (["none"], True)):
            rec, got = {"lanes": {"X": lane(state="back", owe="all", goalState="active", upAt=5)}}, []

            def wave(*a, **k):
                for s in reads:
                    with mock.patch.object(ra, "facts", return_value={"X": {"name": "X", "paneAlive": True, "goalState": s}}):
                        got[:] = k["facts"]()
            with mock.patch.object(ra.fp, "confirm_wave", side_effect=wave):
                ra.confirm(rec, ["X"])
            self.assertEqual((got[0]["goalState"] == "none", bool(rec.get("warnings"))), (armed, not armed))

    def test_a_goal_somebody_cleared_after_their_own_reopen_is_not_armed(self):
        now = ra.time.time()
        for other, up, armed in ((True, now - 300, False), (True, now - 5, True), (False, now - 300, True)):
            rec, got = {"lanes": {"X": lane(cli="codex", state="back", owe="all", goalState="active", upAt=up, other=other)}}, []
            with mock.patch.object(ra, "facts", return_value={"X": {"name": "X", "paneAlive": True, "goalState": "none"}}), \
                    mock.patch.object(ra.fp, "confirm_wave", side_effect=lambda *a, **k: got.extend(k["facts"]())):
                ra.confirm(rec, ["X"])
            self.assertEqual((got[0]["goalState"] == "none", bool(rec.get("warnings"))), (armed, not armed), (other, up))

    def test_begin_and_late_know_that_somebody_else_started_it(self):
        now = ra.time.time()
        for call in ("begin", "late"):
            mesh, seen = self.fake({"X": {"at": "b"}}), []
            old = {"id": "i", "at": "t", "started": now, "done": True, "lanes": {"X": lane(givenUp=True, stoppedAt=now - 60)}}
            with mock.patch.object(ra, "came_back", return_value=None), \
                    mock.patch.object(ra, "after", side_effect=lambda m, rec, names: seen.append(dict(rec["lanes"]["X"]))):
                self.begin(mesh, old, {}) if call == "begin" else ra.late(mesh, old)
            self.assertEqual((seen[0]["state"], seen[0]["other"], seen[0]["owe"]), ("back", True, "all"), call)

    def test_a_lost_conversation_stays_named_when_the_lane_dies(self):
        mesh = self.fake({"X": {"at": "a"}})
        self.on(mock.patch.object(ra, "facts", return_value={"X": {"name": "X", "paneAlive": False}}))
        old = {"id": "i", "at": "t", "started": 1, "done": True, "lanes": {"X": lane(
            state="failed", owe="wake", why="it came back in another conversation; its own is session s1")}}
        self.on(mock.patch.object(ra, "survey", return_value=({}, {"X": "not running"})))
        os.makedirs(os.path.join(self.dir, "restart"), exist_ok=True)
        with open(ra.record_path(), "w") as f:
            json.dump(old, f)
        rec = ra.begin(mesh, None, "")
        self.assertIn("its own is session s1", rec["lanes"]["X"]["why"])
        self.assertEqual(ra.summary(rec)[1], 1)

    def test_a_pause_does_not_reopen_a_run_that_was_over(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        old = {"id": "i", "at": "t", "started": 1, "done": True, "lanes": {"X": lane(state="back", owe="wake")}}
        self.on(mock.patch.object(ra.fp, "_log"))
        self.on(mock.patch.object(ra.fp, "hold", return_value="held"))
        with mock.patch.object(ra.fp, "on", return_value=True):
            self.assertEqual(self.begin(mesh, old, {}), 3)
        self.assertTrue(ra.read_rolling()["done"])

    def test_a_last_look_that_breaks_still_ends_with_a_summary(self):
        mesh = self.fake({"X": {"at": "a"}})
        os.makedirs(os.path.join(self.dir, "restart"), exist_ok=True)
        self.on(mock.patch.object(ra.fp, "_log"))
        rec = {"id": "i", "at": "t", "started": 1, "done": False, "lanes": {"X": lane(state="back")}}
        with mock.patch.object(ra, "late", side_effect=SystemExit("boom")):
            self.assertEqual(ra.finish(mesh, rec, "", None), 3)
        self.assertIn("boom", rec["warnings"][0])

    def test_when_a_lane_without_a_launch_script_was_started(self):
        self.fake({"X": {"resumedAt": "2026-01-01T00:10:00Z"}})
        ten = 1767226200
        self.assertEqual(ra.launched("X", lane(stoppedAt=ten - 60)), ten)
        self.assertGreater(ra.launched("X", lane(stoppedAt=ten + 60)), ten + 60)  # that was an earlier start

    def test_a_reopen_that_failed_is_no_stop_by_hand(self):
        now = ra.time.time()
        for pending, want in ((True, (["X"], "down")), (False, ([], "skipped"))):
            self.started = []
            mesh = self.fake({"X": {"at": "b", "resumedAt": "b", "launchPending": pending, "session_id": "s1"}})
            rec = self.begin(mesh, {"id": "i", "at": "t", "started": now, "done": True, "lanes": {"X": lane(givenUp=True, stoppedAt=now)}}, {})
            with mock.patch.object(ra, "came_back", return_value="it does not run"):
                ra.bring_up(mesh, rec, [])
            self.assertEqual((self.started, rec["lanes"]["X"]["state"]), want)

    def test_a_down_lane_that_lost_its_session_id_gets_it_back_before_anything_starts_it(self):
        """Somebody reopened it, a sign-in took the id from the row, and the pane ended."""
        path = os.path.join(self.dir, "roster.json")
        self.on(mock.patch.object(ra.fp, "_log"))
        self.on(mock.patch.object(ra, "came_back", return_value="it does not run"))
        self.on(mock.patch.object(ra, "after"))

        def now(n="X"):
            with open(path) as f:
                return json.load(f)[n]
        for asked, pending, want, state in (("s1", True, "s1", "down"), ("s1", False, "s1", "skipped"), ("s2", True, None, "skipped")):
            for desk in (True, False):
                seen = []
                mesh, row, rec = self.held({"at": "b", "resumedAt": "b", "session_id": None, "launchPending": pending}, asked=asked)
                rec["lanes"]["X"] = lane(desk=desk, givenUp=True)
                with open(path, "w") as f:
                    json.dump({"X": row}, f)
                with mock.patch.object(ra, "roster_row", side_effect=now), \
                        mock.patch.object(ra, "call", side_effect=lambda *a, **k: seen.append(now()["session_id"]) or 0), \
                        mock.patch.object(ra, "start", side_effect=lambda *a: seen.append(now()["session_id"])):
                    ra.bring_up(mesh, rec, [])
                self.assertEqual((now()["session_id"], rec["lanes"]["X"]["state"], seen), (want, state, ["s1"] if state == "down" else []),
                                 (asked, pending, desk))
                if state == "skipped":
                    self.assertIn("fleet reopen X starts it" if want or desk else "only a new fleet launch starts it again", rec["lanes"]["X"]["why"])

    def test_a_down_desk_that_lost_its_session_id_during_the_wait_gets_it_back_too(self):
        mesh, row, rec = self.held({"at": "b", "resumedAt": "b"})
        rec["lanes"]["X"] = lane(desk=True, givenUp=True)
        path, seen = os.path.join(self.dir, "roster.json"), []

        def now(n="X"):
            with open(path) as f:
                return json.load(f)[n]

        def write(**change):
            with open(path, "w") as f:
                json.dump({"X": dict(row, **change)}, f)
        write()
        self.on(mock.patch.object(ra.fp, "_log"))
        self.on(mock.patch.object(ra, "came_back", return_value="it does not run"))
        self.on(mock.patch.object(ra, "after"))
        self.on(mock.patch.object(ra, "roster_row", side_effect=now))
        self.on(mock.patch.object(ra, "proof_over", side_effect=lambda *_: write(session_id=None)))
        self.on(mock.patch.object(ra, "call", side_effect=lambda *a, **k: seen.append(now()["session_id"]) or 0))
        ra.bring_up(mesh, rec, [])
        self.assertEqual(seen, ["s1"])

    def test_a_lost_session_id_is_not_given_to_a_start_that_came_in_between(self):
        import fleet_roster
        mesh, row, rec = self.held({"session_id": None})
        rec["lanes"]["X"] = lane()
        path = os.path.join(self.dir, "roster.json")
        with open(path, "w") as f:
            json.dump({"X": dict(row, pane="%2")}, f)  # the new start has written its row
        rows = [row]  # what the first look still saw
        self.on(mock.patch.object(ra, "roster_row", side_effect=lambda n: rows.pop() if rows else dict(row, pane="%2")))
        self.on(mock.patch.object(ra, "asked_for", return_value="s1"))
        ra.give_back("X", rec["lanes"]["X"])
        with open(path) as f:
            self.assertIsNone(json.load(f)["X"]["session_id"])

    def test_the_reopen_of_a_down_lane_keeps_its_session_after_one_that_failed(self):
        with open(os.path.join(HERE, "..", "bin", "fleet-lifecycle")) as f:
            query = re.search(r"'(\$r\[0\]\[\$n\] as \$e.*?)' \"\$STATE", f.read(), re.S).group(1)
        rec = os.path.join(self.dir, "rolling.json")
        with open(rec, "w") as f:
            json.dump({"lanes": {"X": lane()}}, f)
        for row, want in (({"at": "a", "resumedAt": None}, 0), ({"at": "b", "resumedAt": "b", "launchPending": True, "session_id": "s1"}, 0),
                          ({"at": "b", "resumedAt": "b", "launchPending": True, "session_id": "s2"}, 1),
                          ({"at": "b", "resumedAt": "b", "launchPending": False, "session_id": "s1"}, 1)):
            ros = os.path.join(self.dir, "ros.json")
            with open(ros, "w") as f:
                json.dump({"X": row}, f)
            got = subprocess.run(["jq", "-e", "--arg", "n", "X", "--slurpfile", "r", ros, query, rec], stdout=subprocess.DEVNULL)
            self.assertEqual(got.returncode, want, row)

    def test_the_news_of_a_run_never_starts_a_lane(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        rec = {"id": "i", "lanes": {"X": lane(state="back", owe="all", cut=["turn"])}}
        ra.tell_cut(mesh, rec, "X")
        ra.nudge(mesh, rec, "X")
        self.assertEqual(mesh.reopens, [False, False])

    def test_a_child_of_a_detached_run_is_not_detached(self):
        got = self.on(mock.patch.object(ra.subprocess, "call", return_value=0))
        ra.call(["fleet", "stop", "X"], {"FLEET_RESTART_DETACHED": "1", "A": "b"})
        env = got.call_args[1]["env"]
        self.assertEqual((env.get("A"), "FLEET_RESTART_DETACHED" in env), ("b", False))

    def test_the_end_of_a_run_starts_no_route_that_is_down(self):
        mesh = self.fake({"ROUTE": {"at": "a", "status": "parked"}})
        rec = {"id": "i", "at": "t", "started": 1, "done": False, "lanes": {}, "warnings": []}
        ra.finish(mesh, rec, None, None)
        self.assertEqual(([to for to, _ in mesh.sent], mesh.reopens), (["ROUTE"], [False]))

    def test_a_failed_start_in_another_session_is_not_this_lanes(self):
        self.fake({"X": {"at": "b", "launchPending": True, "session_id": "s2"}})
        self.assertEqual([ra.start_failed("X", lane(session_id=s)) for s in ("s1", "s2")], [False, True])

    def test_a_wake_that_failed_is_named_when_the_next_run_leaves_the_lane(self):
        mesh = self.fake({"X": {"at": "a"}}, unread=1)
        mesh.results = ["delivered (typed wake FAILED)"]
        rec = self.begin(mesh, {"id": "i", "at": "t", "started": 1, "done": True, "lanes": {"X": lane(state="back", owe="wake")}}, {})
        self.assertIn("could not be woken", rec["warnings"][0])

    def kiro(self, *rows):
        """A Kiro lane whose own session holds these rows."""
        d = os.path.join(self.dir, "kiro", "sessions", "h", "s1")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "messages.jsonl"), "w") as f:
            f.write("".join(r if isinstance(r, str) else json.dumps(r) + "\n" for r in rows))
        return {"cli": "kiro", "session_id": "s1", "kiroHome": os.path.join(self.dir, "kiro")}

    def test_any_kiro_workflow_that_may_still_run_is_work(self):
        def row(method, wid="w1", **k):
            return {"payload": {"type": "user", "source": "steer",
                                "content": json.dumps(dict(k, method="_kiro/workflow/" + method, workflowId=wid))}}
        begun, step, end, paused = row("run_start", workflowName="review"), row("node_start"), row("run_complete"), row("paused")
        said = {"payload": {"type": "user", "content": "what does _kiro/workflow/run_start mean?"}}
        for rows, busy in (((), False), ((said,), False), ((begun,), True), ((begun, step), True), ((begun, step, end), False),
                           ((begun, paused), False), ((begun, paused, row("node_paused")), False), ((begun, paused, step), True),
                           ((begun, row("run_start", "w2", workflowName="goal"), row("run_complete", "w2")), True), ((step,), True),
                           ((begun, end, row("run_start", "w2")), True), ((begun, end, '{"payload": {"content": "_kiro/workflow/run_st'), True),
                           ((begun, end, {"payload": {"source": "steer", "content": "_kiro/workflow/ {"}}), True)):
            self.assertEqual(bool(ra.kiro_works(self.kiro(*rows))), busy, rows)
        entry = self.kiro(begun, end)
        self.assertTrue(ra.kiro_works(dict(entry, session_id="other")))  # no records: it can't be told
        with mock.patch("builtins.open", side_effect=PermissionError("no")):
            self.assertTrue(ra.kiro_works(entry))

    def test_a_kiro_lane_is_left_running_while_kiro_is_signed_out(self):
        """A stand-in kiro-cli whose whoami ends as told. What it prints, which names the account, is never shown."""
        exe, mesh = os.path.join(self.dir, "kiro-cli"), mock.Mock()
        mesh.swapped_session.return_value = False
        self.on(mock.patch.object(ra.fr, "_talked", return_value=True))
        self.on(mock.patch.dict(os.environ, {"FLEET_KIRO_BIN": exe, "KIRO_API_KEY": "k"}))
        f = {"pane": "%1", "session_id": "s1"}

        def said(body, **e):
            with open(exe, "w") as fh:
                fh.write("#!/bin/sh\n%s\n" % body)
            os.chmod(exe, 0o755)
            return ra.cant(mesh, "K", dict({"cli": "kiro"}, **e), f)

        key = '[ -n "$KIRO_API_KEY" ] || exit 1'
        for body, want in (("exit 0", None), ("echo a-name; exit 1", "signed out"), ("exit 2", "can't be told"),
                           ('[ "$1 $#" = "whoami 1" ] || exit 1', None), (key, None)):
            got = said(body)
            (self.assertIsNone(got) if want is None else self.assertIn(want, got))
            self.assertNotIn("a-name", str(got))
        self.assertIn("signed out", said(key, transport="acp"))  # that one runs without the key
        with mock.patch.dict(os.environ, {"FLEET_RESTART_WHOAMI_WAIT": "0.2"}):
            self.assertIn("can't be told", said("exec sleep 30"))
        os.remove(exe)
        self.assertIn("can't be told", ra.cant(mesh, "K", {"cli": "kiro"}, f))
        self.assertIsNone(ra.cant(mesh, "C", {"cli": "claude"}, f))

    def test_an_agy_lane_is_left_running_while_its_role_guard_is_broken(self):
        """Its start would be refused. The guard is really asked; over ACP the lane starts without it."""
        mesh, f = mock.Mock(), {"pane": "%1", "session_id": "s1"}
        mesh.swapped_session.return_value = False
        self.on(mock.patch.object(ra.fr, "_talked", return_value=True))
        self.assertIsNone(ra.cant(mesh, "A", {"cli": "agy", "role": "worker"}, f))
        self.assertIn("can't be used", ra.cant(mesh, "A", {"cli": "agy", "role": "no-such-role"}, f))
        self.assertIsNone(ra.cant(mesh, "A", {"cli": "agy", "role": "no-such-role", "transport": "acp"}, f))
        self.assertIsNone(ra.cant(mesh, "A", {"cli": "agy", "role": "probe"}, f))

    def test_a_kiro_goal_in_its_child_session_is_work(self):
        mesh = self.fake({"K": {"cli": "kiro"}, "C": {}})
        mesh.restart_idle = lambda *a, **k: (True, "")
        self.on(mock.patch.object(ra, "kiro_works", create=True, return_value="has a workflow running"))
        for name, value in (("attributed", []), ("trees", {}), ("gates", set()), ("commands", [])):
            self.on(mock.patch.object(ra, name, return_value=value))
        for name in ("_pushes", "lane_items"):
            self.on(mock.patch.object(ra.fp, name, return_value=[]))
        rows = {"K": lane(cli="kiro"), "C": lane()}
        got = ra.work(mesh, rows)
        self.assertEqual(([i["kind"] for i in got["K"]], got["C"]), (["turn"], []))
        self.assertEqual(ra.work(mesh, rows, cut={"K"})["K"], [])
        rec = {"lanes": {"K": lane(cli="kiro", state="back", owe="all", goalState="active", cut=["turn"])}}
        with mock.patch.object(ra.fp, "confirm_wave"):
            ra.confirm(rec, ["K"])
        self.assertIn("its Kiro goal was cut", rec["warnings"][0])

    def test_an_inbox_that_cannot_be_read_does_not_undo_the_restart(self):
        mesh = self.fake({"X": {"at": "a"}, "Y": {"at": "a"}}, unread=1)
        mesh._wake_needed = lambda n: (1, False, None) if n == "Y" else (_ for _ in ()).throw(OSError("no"))
        rec = {"id": "i", "lanes": {n: lane(state="back", owe="wake") for n in "XY"}}
        ra.after(mesh, rec, ["X", "Y"])
        self.assertEqual(([n for n, x in rec["lanes"].items() if x.get("owe")], [t for t, _ in mesh.sent]), (["X"], ["Y"]))
        self.assertEqual((len(rec["warnings"]), ra.summary(rec)[1]), (1, 3))

    def test_a_dry_run_presses_no_key(self):
        import fleet_mesh as mesh
        ran = self.on(mock.patch.object(mesh.subprocess, "run"))
        routed = self.on(mock.patch.object(mesh, "signin_route"))
        self.on(mock.patch.object(mesh, "load_roster", return_value={"X": {"cli": "agy"}}))
        self.on(mock.patch.object(mesh, "human_active", return_value=False))
        self.on(mock.patch.object(mesh, "_read_screen", return_value=("How's the CLI experience so far?\n[0] Skip", 0, 0, False)))
        self.assertEqual(mesh.restart_idle("%1", "X", touch=False), (False, mesh.AGY_SURVEY_WHY))
        self.on(mock.patch.object(mesh, "signin_screen", return_value="a sign-in"))
        self.assertEqual(mesh.restart_idle("%1", "X", touch=False), (False, "sign-in screen (a sign-in)"))
        self.assertEqual((ran.call_count, routed.call_count), (0, 0))

    def test_codex_is_not_left_in_its_replace_menu(self):
        import fleet_codex_goal as goal
        menu = "Replace goal?\n> 1. Replace current goal  Set the new\n  2. Cancel  Keep the current\n goal\n enter select \u00b7 esc back"
        self.on(mock.patch.object(goal.mesh, "_PaneLock", return_value=contextlib.nullcontext(True)))
        self.on(mock.patch.object(goal.mesh, "human_active", return_value=False))
        for text, keys in ((menu, 1), ("> Ask Codex to do anything", 0)):
            with mock.patch.object(goal.mesh, "_pane_text", return_value=text), mock.patch.object(goal.mesh, "_run") as run, \
                    mock.patch.object(goal.mesh, "_tmux_argv", side_effect=lambda *a: list(a)), mock.patch.object(goal, "_note"):
                goal._leave_replace_menu("%1", lambda: True)
                self.assertEqual([c[0][0][-1] for c in run.call_args_list], ["Escape"] * keys)

    def test_an_acp_lane_is_looked_at_below_its_agent(self):
        os.makedirs(os.path.join(self.dir, "acp"))
        with open(os.path.join(self.dir, "acp", "X.status.json"), "w") as f:
            json.dump({"agentPid": 50}, f)
        rows = {"X": lane(acp=True, pane="")}
        for ps, want in ((" 50 1 S 10:00 node claude-acp\n 51 50 S 01:00 make all\n", 1), (" 50 1 S 10:00 node claude-acp\n 51 50 S 09:59 claude\n", 0)):
            with mock.patch.object(ra.fp, "_lines", return_value=ps):
                self.assertEqual(len(ra.commands("X", "claude", ra.trees(None, rows)["X"], True)), want)
        with mock.patch.object(ra.fp, "_lines", return_value=" 50 1 node claude-acp\n 51 50 git push origin x\n"):
            self.assertEqual([i["name"] for i in ra.fp._pushes(None, [], {50: "X", None: "Y"})], ["X"])

    def test_a_goal_that_did_not_come_back_is_not_a_good_end(self):
        rec = {"id": "i", "lanes": {"upload-x": lane(state="back", owe="all", goalState="active")}}

        def wave(names, goals, out, **_):
            out += ["WARN load still above 20, continuing after the load wait", "WARN upload-x: goal not confirmed active"]
        self.fake({})
        with mock.patch.object(ra.fp, "confirm_wave", side_effect=wave):
            ra.confirm(rec, ["upload-x"])
        rec["lanes"]["upload-x"].pop("owe")
        self.assertEqual((rec["warnings"], ra.summary(rec)[1]), (["WARN upload-x: goal not confirmed active"], 3))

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

    def test_a_desk_whose_lane_lock_is_held_is_not_stopped(self):
        """An idle compact holds it for as long as it takes, also while the desk looks idle: its stop would be refused."""
        import fleet_move as mv
        mesh, rec = self.fake({"X": {"at": "a"}}), {"lanes": {"X": dict(lane(), state="pending")}}
        self.on(mock.patch.object(ra, "survey_one", return_value=dict(lane())))
        self.on(mock.patch.object(ra, "work", return_value={"X": []}))
        for name in ("go_on", "save", "nudge", "after", "die_here", "settle"):
            self.on(mock.patch.object(ra, name))
        self.on(mock.patch.object(ra, "came_back", return_value=None))
        self.on(mock.patch.dict(os.environ, {"FLEET_PAUSE_POLL": "0"}))
        call = self.on(mock.patch.object(ra, "call", return_value=0))
        with mv.lane_lock("X"):
            ra.desk(mesh, rec, "X", time.monotonic() + 0.2, [])
            ra.left_of("X")
        call.assert_not_called()
        self.assertEqual(rec["lanes"]["X"]["state"], "skipped")
        self.assertEqual(rec["lanes"]["X"]["why"], "a lane command of X is running")
        self.assertEqual(ra.say.call_args_list[-1].args, ("a lane command of X is running",))
        rec["lanes"]["X"]["state"] = "pending"
        ra.desk(mesh, rec, "X", time.monotonic() + 5, [])  # the lock is free again
        call.assert_called_once()

    def test_a_run_is_seen_from_another_language_and_time_zone(self):
        import fleet_pause as fp
        seen = set()
        for lang, zone in (("C", "UTC"), ("de_DE.UTF-8", "Asia/Tokyo"), ("en_GB.UTF-8", "America/New_York")):
            with mock.patch.dict(os.environ, {"LC_ALL": lang, "TZ": zone}):
                seen.add(fp.start_of(os.getpid()))
        self.assertEqual(len(seen), 1, seen)
        self.assertNotEqual(seen, {""})

    def test_every_kind_of_work_that_may_be_cut_is_told(self):
        import fleet_restart as fr
        self.assertEqual({"turn", "background", "publish", "typed", "dialog", "unknown", "release-gate", "goal-rearm", "side",
                          "browser-job", "sign-in", "test-slot"} - set(fr.CUT), set())


if __name__ == "__main__":
    unittest.main()
