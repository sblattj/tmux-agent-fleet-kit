#!/usr/bin/env python3
"""Issue #792: when Claude's "this session belongs to another account" dialog ends in a fresh start (fleet_account_dialog.
fresh), the new session runs under the other Claude account. Its handoff holds only the goal file and inbox pointers:
no text from the old session (assistant messages, user messages, the /goal line, files touched). A plain
`fleet handoff NAME` of a transcript with no session-owner row (park, reopen --fresh, move, cost mode) is unchanged
and still quotes the transcript (#799: only an account change switches it to pointers).
No tmux: press() and the reopen are stubbed; `fleet handoff` runs for real against a fake transcript."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

T = tempfile.TemporaryDirectory()
STATE = os.path.join(T.name, "state")
CHOME = os.path.join(T.name, "claude")
os.makedirs(os.path.join(STATE, "inbox"))
os.environ["FLEET_STATE"] = STATE
os.environ["FLEET_CLAUDE_HOME"] = CHOME
os.environ["CLAUDE_CONFIG_DIR"] = CHOME
os.environ["CODEX_HOME"] = os.path.join(T.name, "codex")
os.environ["FLEET_ROLES_FILE"] = os.path.join(T.name, "roles.toml")
os.environ["FLEET_TMUX_SOCKET"] = "acfh-none-%d" % os.getpid()
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_mesh as mesh  # noqa: E402
import fleet_account_dialog as ad  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
SAID = "SENTINEL-ASSISTANT-said-this"
ASKED = "SENTINEL-USER-asked-this"
TOUCHED = "/tmp/SENTINEL-FILE-touched.txt"


def transcript(sid, goal_file=None):
    d = os.path.join(CHOME, "projects", "-acfh")
    os.makedirs(d, exist_ok=True)
    rows = []
    if goal_file:
        rows.append({"type": "user", "message": {"role": "user", "content": (
            "Goal set: Work the living goal file %s. Read it before every action. SENTINEL-GOAL-words" % goal_file)}})
    rows += [
        {"type": "user", "message": {"role": "user", "content": ASKED}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": SAID},
            {"type": "tool_use", "name": "Write", "input": {"file_path": TOUCHED, "content": "x"}}]}},
    ]
    with open(os.path.join(d, sid + ".jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def roster(rows):
    with open(os.path.join(STATE, "roster.json"), "w") as f:
        json.dump(rows, f)


def lane(name, sid, role="worker", goal_file=None):
    e = {"cli": "claude", "session_id": sid, "role": role, "dir": T.name, "pane": "%99"}
    if goal_file:
        e["goalFile"] = goal_file
    return e


class FreshHandoff(unittest.TestCase):
    def setUp(self):
        self.goal = os.path.join(T.name, "acfh-goal.goal.json")
        with open(self.goal, "w") as f:
            json.dump({"goal": "x", "reportTo": "ROUTE"}, f)
        transcript("11111111-1111-1111-1111-111111111111", self.goal)
        transcript("22222222-2222-2222-2222-222222222222")
        self.rows = {"acfh-goal": lane("acfh-goal", "11111111-1111-1111-1111-111111111111", goal_file=self.goal),
                     "acfh-plain": lane("acfh-plain", "22222222-2222-2222-2222-222222222222")}
        roster(self.rows)
        self.ran = []
        real = ad._fleet_run

        def run(*args, **kw):
            self.ran.append(args)
            if args[0] == "handoff":
                return real(*args, **kw)
            return True, "OK"
        self.p = [mock.patch.object(ad, "_fleet_run", run), mock.patch.object(ad, "refusal", lambda sid: None),
                  mock.patch.object(ad, "press", lambda pane, sid, want: "exited"),
                  mock.patch.object(ad, "goal_condition", lambda n, e, s: ("/goal Work the living goal file %s. Read"
                                                                          % e["goalFile"]) if e.get("goalFile") else None),
                  mock.patch.object(mesh, "deliver", lambda *a, **k: None)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def handoff(self, name):
        with open(ad.handoff_path(name)) as f:
            return f.read()

    def assert_pointers_only(self, name, goal):
        res = ad.fresh(name, self.rows[name], self.rows[name]["session_id"], "%99")
        self.assertTrue(res.startswith("fresh"), res)
        h = self.handoff(name)
        self.assertTrue(h.startswith("Was: %s\n" % name), h)
        for s in (SAID, ASKED, TOUCHED, "SENTINEL"):
            self.assertNotIn(s, h, "the cross-account handoff quotes the old session")
        self.assertIn(os.path.join(STATE, "inbox", name + ".jsonl"), h)
        if goal:
            self.assertIn(goal, h)
        else:
            self.assertIn("(none)", h)
        self.assertIn(("reopen", name, "--fresh") + (("--with-goal",) if goal else ()), self.ran)

    def test_goal_lane_handoff_has_only_pointers(self):
        self.assert_pointers_only("acfh-goal", self.goal)

    def test_goalless_lane_handoff_has_only_pointers(self):
        self.assert_pointers_only("acfh-plain", None)

    def test_goal_file_from_the_transcript_when_the_roster_has_none(self):
        del self.rows["acfh-goal"]["goalFile"]
        roster(self.rows)
        self.rows["acfh-goal"]["goalFile"] = self.goal  # goal_condition (stubbed) still finds it
        ad.fresh("acfh-goal", self.rows["acfh-goal"], self.rows["acfh-goal"]["session_id"], "%99")
        h = self.handoff("acfh-goal")
        self.assertIn(self.goal, h)
        self.assertNotIn("SENTINEL", h)

    def test_plain_handoff_still_quotes_the_transcript(self):
        """Control: same-account handoffs are unchanged."""
        env = dict(os.environ)
        env.pop("FLEET_ROLE", None)
        env.pop("FLEET_NAME", None)
        p = subprocess.run([FLEET, "handoff", "acfh-plain"], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout)
        h = self.handoff("acfh-plain")
        for s in (SAID, ASKED, TOUCHED):
            self.assertIn(s, h)


class RunningCommand(unittest.TestCase):
    """Exit ends the session's background commands: one that runs holds the lane, up to the rollover's move bound."""
    SID = "33333333-3333-3333-3333-333333333333"

    def setUp(self):
        self.said, self.pressed = [], []
        transcript(self.SID)
        self.row = dict(lane("acfh-cmd", self.SID), at="2026-01-01T00:00:00Z")
        roster({"acfh-cmd": self.row})
        real = ad._fleet_run
        self.p = [mock.patch.object(ad, "_fleet_run", lambda *a, **k: real(*a, **k) if a[0] == "handoff" else (True, "OK")),
                  mock.patch.object(ad, "refusal", lambda sid: None),
                  mock.patch.object(ad, "entry_of", lambda n: (self.row, self.SID, "%99")),
                  mock.patch.object(ad, "_shows", lambda pane: True),
                  mock.patch.object(ad, "press", lambda pane, sid, want: self.pressed.append(want) or "exited"),
                  mock.patch.object(ad, "goal_condition", lambda n, e, s: None),
                  mock.patch.object(ad, "mode", lambda: "fresh"),
                  mock.patch.object(mesh, "deliver", lambda frm, to, text, **k: self.said.append(text))]
        for p in self.p:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.p])
        self.addCleanup(ad._save_try, "acfh-cmd", None)

    def record(self, *rows):
        with open(os.path.join(CHOME, "projects", "-acfh", self.SID + ".jsonl"), "a") as f:
            for typ, c in rows:
                f.write(json.dumps({"type": typ, "timestamp": "2026-01-02T00:00:00Z",
                                    "message": {"role": typ, "content": c}}) + "\n")

    def start(self, tool="Bash", words="Command running in background with ID: b1", **inp):
        self.record(("assistant", [{"type": "tool_use", "id": "t1", "name": tool, "input": inp}]),
                    ("user", [{"type": "tool_result", "tool_use_id": "t1", "content": words}]))

    def command(self):
        self.start(command="make all", description="Build it all", run_in_background=True)

    def test_a_running_command_holds_the_lane_until_it_ends(self):
        self.command()
        res = ad.handle("acfh-cmd", "fresh")
        self.assertTrue(res.startswith("busy: "), res)
        self.assertIn("Build it all", res)
        self.assertEqual(self.pressed, [])
        self.record(("user", "<task-notification><task-id>b1</task-id><status>completed</status></task-notification>"))
        res = ad.handle("acfh-cmd", "fresh")
        self.assertTrue(res.startswith("fresh"), res)
        self.assertNotIn("Build it all", self.said[0], "it ended by itself: nothing was cut")
        self.assertNotIn("acfh-cmd", ad.load_tries())

    def test_a_command_claude_moved_to_the_background_holds_the_lane_too(self):  # issue #1099
        with open(os.path.join(CHOME, "projects", "-acfh", self.SID + ".jsonl"), "a") as f:
            for r in ({"type": "assistant", "message": {"role": "assistant", "content": [
                          {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make all", "description": "Build it all"}}]}},
                      {"type": "user", "toolUseResult": {"stdout": "", "stderr": "", "backgroundTaskId": "b1"}, "message": {
                          "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                                       "content": "Command was moved to the background (ID: b1) after running for 2s."}]}}):
                f.write(json.dumps(dict(r, timestamp="2026-01-02T00:00:00Z")) + "\n")
        self.assertIn("Build it all", ad.handle("acfh-cmd", "fresh"))
        self.assertEqual(self.pressed, [])

    def test_past_the_bound_it_goes_on_and_names_the_command(self):
        self.command()
        with mock.patch.dict(os.environ, FLEET_ROLLOVER_MOVE="1000"):
            t = ad.time.time()
            self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("busy"))
            with mock.patch.object(ad.time, "time", lambda: t + 990):
                self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("busy"), "the clock starts once")
            self.assertEqual(self.pressed, [])
            with mock.patch.object(ad.time, "time", lambda: t + 1010), mock.patch.object(ad.os.path, "getmtime", lambda p: t + 1010):
                res = ad.handle("acfh-cmd", "fresh")
        self.assertTrue(res.startswith("fresh"), res)
        self.assertEqual(self.pressed, ["exit"])
        self.assertIn("Build it all", self.said[0])

    def test_a_command_with_no_description_is_never_quoted(self):
        self.start(command="deploy --token made-up-secret", run_in_background=True)
        with mock.patch.object(mesh, "log", lambda text, *a, **k: self.said.append(text)):
            res = ad.handle("acfh-cmd", "fresh")
            self.assertIn("no description, task b1", res)
            self.assertTrue(ad.handle("acfh-cmd", "fresh", explicit=True).startswith("fresh"))
        self.assertIn("no description, task b1", "\n".join(self.said))
        self.assertNotRegex(res + "\n".join(self.said), "deploy|made-up-secret")

    def test_a_blank_description_still_holds_the_lane(self):
        self.start(command="make all", description="\u200b", run_in_background=True)
        self.assertIn("no description, task b1", ad.handle("acfh-cmd", "fresh"))
        self.assertEqual(self.pressed, [])

    def test_a_failed_fresh_start_names_the_command_that_exit_ended(self):
        self.command()
        run = ad._fleet_run
        with mock.patch.object(ad, "_fleet_run", lambda *a, **k: (False, "no start") if a[0] == "reopen" else run(*a, **k)), \
                mock.patch.object(ad.time, "sleep", lambda s: None):
            res = ad.handle("acfh-cmd", "fresh", explicit=True)
        self.assertTrue(res.startswith("stopped: "), res)
        self.assertIn("Build it all", res)
        self.assertTrue(any("Build it all" in s for s in self.said), "whoever is asked to look reads it too")

    def look_without_dialog(self, *screens):
        screens = list(screens)
        with mock.patch.object(ad, "_shows", lambda pane: False), mock.patch.object(ad, "_pane_there", lambda pane: True), \
                mock.patch.object(ad, "_refused_turn", lambda sid: None), mock.patch.object(ad.time, "sleep", lambda s: None), \
                mock.patch.object(mesh, "_read_screen", lambda pane: screens.pop(0)):
            self.assertEqual(ad.handle("acfh-cmd", "fresh"), "none")
        self.assertEqual(screens, [])

    def test_a_screen_that_cannot_be_read_does_not_start_the_wait_again(self):
        self.command()
        self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("busy"))
        since = ad.load_tries()["acfh-cmd"]["commandSince"]
        self.look_without_dialog(None)
        self.look_without_dialog(("> ", 0, 0, False), None)
        for blank in "", "\n\n\n":
            self.look_without_dialog((blank, 0, 0, False))
        self.assertEqual(ad.load_tries()["acfh-cmd"]["commandSince"], since)

    def test_the_next_dialog_gives_a_command_its_own_full_wait(self):
        self.command()
        t = ad.time.time()
        self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("busy"))
        self.look_without_dialog(("> ", 0, 0, False), ("> ", 0, 0, False))
        self.assertNotIn("acfh-cmd", ad.load_tries())
        with mock.patch.object(ad.time, "time", lambda: t + 90000):
            self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("busy"))
        self.assertEqual(self.pressed, [])

    def test_a_monitor_holds_nothing(self):
        self.start("Monitor", "Monitor started (task b1", command="tail -f x", description="Watch x", persistent=True)
        self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("fresh"))

    def test_a_typed_mode_goes_on_at_once_and_names_the_command(self):
        self.command()
        self.assertTrue(ad.handle("acfh-cmd", "fresh", explicit=True).startswith("fresh"))
        self.assertIn("Build it all", self.said[0])

    def test_with_the_setting_off_nobody_would_look_again_so_it_goes_on(self):
        self.command()
        with mock.patch.object(ad, "mode", lambda: "off"):
            self.assertTrue(ad.handle("acfh-cmd", "fresh").startswith("fresh"))
        self.assertIn("Build it all", self.said[0])


if __name__ == "__main__":
    unittest.main()
