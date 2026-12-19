"""Every `fleet decisions` subcommand answers -h/--help with its usage and changes nothing, refuses an unknown flag,
and the refresh request ROUTE gets says who started it (issue #783).

Runs lib/fleet_decisions.py as a subprocess on a decoy FLEET_STATE with stub tmux/fleet binaries and a scrubbed env,
as the human (no lane name, the widest permission), so a help request that acts would show up as a changed file.
Run: python3 -m unittest test/test_decisions_help_flags.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECISIONS = os.path.join(ROOT, "lib", "fleet_decisions.py")
GOAL = os.path.join(ROOT, "bin", "fleet-goal")
STUB = "#!/bin/sh\nexit 0\n"

# Every subcommand main() dispatches, each with the argument shapes that reach an action today.
HELP_CASES = [
    ["serve"], ["tui"], ["tui", "--plain"], ["pick"], ["pick", "Q1"], ["pick", "Q1", "a"], ["retry"],
    ["retry", "Q1"], ["upkeep"], ["revise"], ["revise", "Q1", "--why", "w"], ["overtaken"], ["overtaken", "Q1"],
    ["snooze"], ["snooze", "Q1"], ["state"], ["state", "--json"], ["queue"], ["queue", "mode"], ["lessons"],
    ["lessons", "on"], ["ll"], ["lc"], ["lc", "--tui"], ["lr"], ["refresh-call"], ["refresh-call", "Q1"], ["ask"],
    ["ask", "a question"], ["find"], ["find", "text"], ["recent"], ["recent", "--json"], ["learn"], ["learn", "Q1"],
    ["intake"], ["forward"],
    ["lessons", "on"], ["ll"], ["lc"], ["lc", "--tui"], ["lr"], ["chat"], ["chat", "--follow"], ["refresh-call"], ["refresh-call", "Q1"], ["ask"],
    ["ask", "a question"], ["find"], ["find", "text"], ["learn"], ["learn", "Q1"], ["intake"], ["forward"],
    ["report"], ["report", "Q1", "ok"], ["desk"], ["desk", "add", "Q9", "lane-a", "q"], ["desk-path"], ["doctor"],
    ["doctor", "--apply"], ["refresh"], ["refresh", "--json"], ["refresh", "choose", "Q1", "B"],
    ["refresh", "confirm", "Q1"],
]

# A flag no subcommand takes: refused (nonzero exit, nothing written), never ignored or taken for an id or text.
UNKNOWN_CASES = [
    ["serve", "--bogus"], ["tui", "--bogus"], ["pick", "--bogus"], ["pick", "Q1", "--bogus"], ["retry", "--bogus"],
    ["upkeep", "--bogus"], ["revise", "--bogus"], ["revise", "Q1", "--bogus", "x"], ["overtaken", "--bogus"],
    ["snooze", "--bogus"], ["snooze", "Q1", "--bogus"], ["state", "--bogus"], ["queue", "--bogus"],
    ["lessons", "--bogus"], ["ll", "--bogus"], ["lc", "--bogus"], ["lr", "--bogus"], ["chat", "--bogus"], ["refresh-call", "--bogus"],
    ["refresh-call", "Q1", "--bogus", "x"], ["ask", "a question", "--bogus"], ["find", "--bogus"],
    ["recent", "--bogus"],
    ["learn", "--bogus"], ["intake", "--bogus"], ["forward", "--bogus"], ["report", "--bogus", "ok"],
    ["desk-path", "--bogus"], ["doctor", "--bogus"], ["refresh", "--bogus"], ["refresh", "choose", "--bogus", "B"],
    ["refresh", "confirm", "--bogus"],
]


def snapshot(root):
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root)] = f.read()
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dechelp-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        self.cfg = os.path.join(self.tmp, "cfg")
        self.home = os.path.join(self.tmp, "home")
        b = os.path.join(self.tmp, "bin")
        for d in (self.state, self.cfg, self.home, b):
            os.makedirs(d)
        for name in ("tmux", "fleet", "codex", "notify"):
            p = os.path.join(b, name)
            with open(p, "w") as f:
                f.write(STUB)
            os.chmod(p, 0o755)
        roster = {
            "help-lane": {"name": "help-lane", "cli": "claude", "mode": "goal", "pane": "%3", "role": "worker"},
            "HELP-ROUTE": {"name": "HELP-ROUTE", "cli": "claude", "mode": "prompt", "pane": "%8", "role": "route"},
            "HELP-DECIDE": {"name": "HELP-DECIDE", "cli": "claude", "mode": "desk", "pane": "%9", "role": "decide"},
        }
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.goal = os.path.join(self.state, "desk.goal.json")
        subprocess.run([GOAL, "new", self.goal, "--goal", "Run the decisions desk"], check=True,
                       capture_output=True, env=self.env())
        # one open call in the store, so an action has something to act on
        r = self.run_cli(["ask", "Retry the flaky test once, or quarantine it?", "--options", "retry,quarantine"],
                         name="help-lane", role="worker")
        self.assertIn(r.returncode, (0, 2), r.stderr)
        with open(os.path.join(self.state, "decisions.jsonl")) as f:
            self.call_id = json.loads(f.readline())["id"]

    def env(self, name=None, role=None):
        keep = ("LANG", "LC_ALL", "TERM")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env.update(HOME=self.home, PATH=os.path.join(self.tmp, "bin") + ":/usr/bin:/bin:/opt/homebrew/bin",
                   FLEET_STATE=self.state, FLEET_CONFIG_DIR=self.cfg, FLEET_DESK_GOAL=self.goal,
                   FLEET_GOAL_BIN=GOAL, FLEET_DECIDE="HELP-DECIDE", FLEET_ROUTE="HELP-ROUTE",
                   FLEET_TMUX_SOCKET="dechelp-none", FLEET_WAKE_SPAWN="0", FLEET_GOAL_REARM_SPAWN="0",
                   FLEET_BIN=os.path.join(self.tmp, "bin", "fleet"))
        if name:
            env["FLEET_NAME"] = name
        if role:
            env["FLEET_ROLE"] = role
        return env

    def run_cli(self, args, name=None, role=None):
        args = [self.call_id if a == "Q1" and hasattr(self, "call_id") else a for a in args]
        return subprocess.run(["python3", DECISIONS] + args, capture_output=True, text=True, timeout=30,
                              stdin=subprocess.DEVNULL, env=self.env(name, role))


class HelpChangesNothing(Base):
    def test_help_prints_usage_and_changes_nothing(self):
        for case in HELP_CASES:
            for flag in ("-h", "--help"):
                argv = case + [flag]
                with self.subTest(argv=" ".join(argv)):
                    before = snapshot(self.state)
                    r = self.run_cli(argv)
                    self.assertEqual(r.returncode, 0, "exit %d\n%s%s" % (r.returncode, r.stdout, r.stderr))
                    self.assertIn("fleet decisions %s" % case[0], r.stdout)
                    self.assertEqual(snapshot(self.state), before, "help changed the decoy state")

    def test_help_before_the_verb_args_too(self):
        for argv in (["refresh", "-h", "--json"], ["pick", "--help", "Q1", "a"], ["doctor", "-h", "--apply"]):
            with self.subTest(argv=" ".join(argv)):
                before = snapshot(self.state)
                r = self.run_cli(argv)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(snapshot(self.state), before)


class UnknownFlagRefused(Base):
    def test_unknown_flag_refused_and_changes_nothing(self):
        for argv in UNKNOWN_CASES:
            with self.subTest(argv=" ".join(argv)):
                before = snapshot(self.state)
                r = self.run_cli(argv)
                self.assertNotEqual(r.returncode, 0, "accepted\n%s%s" % (r.stdout, r.stderr))
                self.assertIn("--bogus", r.stderr)
                self.assertEqual(snapshot(self.state), before, "a refused flag changed the decoy state")


class RefreshSaysWhoStartedIt(Base):
    def route_inbox(self):
        p = os.path.join(self.state, "inbox", "HELP-ROUTE.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def refresh_line(self):
        rows = [m for m in self.route_inbox() if "refresh all" in (m.get("text") or "")]
        self.assertEqual(len(rows), 1, rows)
        return rows[0]["text"]

    def test_command_run_by_decide_names_the_lane(self):
        r = self.run_cli(["refresh"], name="HELP-DECIDE", role="decide")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.refresh_line()
        self.assertIn("started by: `fleet decisions refresh` run by lane HELP-DECIDE", text)
        self.assertIn("not the human", text)

    def test_command_in_the_humans_shell(self):
        r = self.run_cli(["refresh"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("started by: `fleet decisions refresh` run in the human's own shell", self.refresh_line())

    def test_ui_key_and_page_button(self):
        env = self.env()
        code = ("import sys; sys.path.insert(0, %r); import fleet_decisions as d; "
                "d.refresh_all(origin=d.origin_tui_key()); d.refresh_all(origin=d.origin_page())"
                % os.path.join(ROOT, "lib"))
        r = subprocess.run(["python3", "-c", code], capture_output=True, text=True, timeout=30, env=env,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stderr)
        texts = [m["text"] for m in self.route_inbox() if "refresh all" in (m.get("text") or "")]
        self.assertEqual(len(texts), 2, texts)
        self.assertIn("started by: the human, the r key in the decisions TUI", texts[0])
        self.assertIn("started by: the human, the Refresh button on the decisions page", texts[1])

    def test_tui_key_pressed_by_decide_names_the_lane(self):
        env = self.env("HELP-DECIDE", "decide")
        r = subprocess.run(["python3", DECISIONS, "tui", "--plain"], input="r\nq\n", capture_output=True, text=True,
                           timeout=30, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.refresh_line()
        self.assertIn("started by: the r key in the decisions TUI run by lane HELP-DECIDE, not the human", text)
        self.assertNotIn("the human, the r key", text)

    def test_through_bin_fleet(self):
        fleet = os.path.join(ROOT, "bin", "fleet")
        for argv in (["refresh", "-h"], ["refresh", "--help"], ["revise", "-h"], ["snooze", "Q1", "--help"]):
            with self.subTest(argv=" ".join(argv)):
                before = snapshot(self.state)
                args = [self.call_id if a == "Q1" else a for a in argv]
                r = subprocess.run([fleet, "decisions"] + args, capture_output=True, text=True, timeout=30,
                                   stdin=subprocess.DEVNULL, env=self.env())
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("fleet decisions %s" % argv[0], r.stdout)
                self.assertEqual(snapshot(self.state), before)

    def test_lane_cannot_refresh(self):
        before = snapshot(self.state)
        r = self.run_cli(["refresh"], name="help-lane", role="worker")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertEqual(snapshot(self.state), before)


if __name__ == "__main__":
    unittest.main()
