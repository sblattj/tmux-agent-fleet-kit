#!/usr/bin/env python3
"""Lean tools, part 9 (issue #1168): ROUTE says which tools a new lane or probe needs. A launch of its own without an
answer is refused before anything is written, with the names, an example and what to give when it can't tell. Everyone
else's starts, and the kit's own, go on and are recorded as unanswered. Real commands on scratch state."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "lib")]
import fleet_launch_tools as T  # noqa: E402
import fleet_tools  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
from pr_lanes_box import Box, FLEET, ONE, TWO, snapshot  # noqa: E402
from test_tools_sets import in_a_terminal  # noqa: E402

ROUTE, HUMAN = "lane:route:ROUTE", "human"
SAYS = "has no tool answer. Say what it may need"


def tree(root):
    """Every file under root with its content, every folder and link by name."""
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(Path(root).rglob("*"))}


class As(Box):
    def as_who(self, who, argv, **env):
        """Run it as ROUTE, as the human in a terminal, or as somebody who can't be told (None)."""
        if who:
            argv = [sys.executable, str(HERE / "fleet_as.py"), who, "--"] + (in_a_terminal(argv) if who == HUMAN else argv)
        return subprocess.run(argv, env=dict(self.env, **env), cwd=str(self.work), text=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)

    def by(self, who, *args, rc=0, **env):
        p = self.as_who(who, [str(FLEET), *map(str, args)], **env)
        if rc is not None and who != HUMAN:  # the terminal's helper has no exit code
            self.assertEqual(p.returncode, rc, "%s\n%s" % (args, p.stdout))
        return p.stdout


class Launch(As, unittest.TestCase):
    """The real launcher."""

    def setUp(self):
        super().setUp()
        no_host_tick(self.env, str(self.root))
        self.sock = "toolrefuse-%d-%s" % (os.getpid(), self.root.name[-6:])
        self.env.update(FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="toolrefuse", FLEET_NO_DESKS="1",
                        FLEET_CONFIG_DIR=str(self.root / "config"), FLEET_CLAUDE_HOME=str(self.home / "claude"),
                        FLEET_CLAUDE_JSON=str(self.home / "claude.json"), FLEET_SIDE_WATCH_SPAWN="0",
                        FLEET_CLAUDE_MANAGED_DIRS=str(self.root / "managed"), CODEX_HOME=str(self.home / "codex"),
                        FLEET_CLAUDE_BIN=str(HERE / "stubs" / "claude"), FLEET_CODEX_BIN=str(HERE / "stubs" / "codex"))
        del self.env["FLEET_BIN"]
        (self.root / "config").mkdir(exist_ok=True)
        self.put("roster.json", {})
        (self.work / "p.txt").write_text("do it\n")

    def probe(self, repo="acme/widget"):
        """A registered probe, and the line that asks ROUTE to launch it."""
        out = self.run_fleet("probe", "start", repo, "--what", "x", env=dict(self.env, FLEET_ROLE="decide")).stdout
        return out.split()[1], next(x for x in out.splitlines() if x.startswith("LAUNCH: "))

    def launch(self, who, *args, name="RFW1", rc=0, mode="prompt", arg="p.txt", dry=True, **env):
        return self.by(who, "launch", *(["--dry-run"] if dry else []), "--cli", "claude", "--dir", self.work, *args, name,
                       mode, arg, rc=rc, **env)

    def record(self, out):
        line = next((x for x in out.splitlines() if x.startswith("## tools ")), None)
        self.assertIsNotNone(line, out)
        return json.loads(line[len("## tools "):])

    def started(self, who, *args, name="RFW1"):
        """What the lane's row would say. A dry run passes and prints a record only when there is an answer, so the
        record comes from the launcher's own helper, run as the same caller."""
        out = self.launch(who, *args, name=name)
        self.assertNotIn(SAYS, out)
        self.assertNotIn("## tools ", out)
        argv = [sys.executable, T.__file__, "set", "--name", name, "--mode", "prompt",
                "--arg", "p.txt", "--cli", "claude", "--dir", str(self.work), "--deny", "[]",
                *([] if "--role" in args else ["--role", "worker"]), *args]
        p = self.as_who(who, argv)
        self.assertIn("{", p.stdout)
        return json.loads(p.stdout[p.stdout.index("{"):p.stdout.rindex("}") + 1])["record"]

    def goal(self, text):
        (self.work / "g.json").write_text(text)
        (self.work / "c.txt").write_text("/goal Work the living goal file %s; the file wins, or stop after 5 turns.\n"
                                         % (self.work / "g.json"))
        return {"mode": "goal", "arg": "c.txt"}

    def test_route_is_refused_and_nothing_is_made(self):
        for role, name in (("worker", "RFW1"), ("probe", self.probe()[0])):
            with self.subTest(role):
                before = tree(self.root)
                out = self.launch(ROUTE, "--role", role, name=name, rc=1, dry=False)
                self.assertIn(SAYS, out)
                self.assertIn(name + " not started", out)
                self.assertEqual(tree(self.root), before)
                p = subprocess.run(["tmux", "-L", self.sock, "list-sessions"], env=self.env, capture_output=True, text=True)
                self.assertNotEqual(p.returncode, 0, p.stdout)

    def test_the_text_teaches_the_answer(self):
        out = self.launch(ROUTE, rc=1)
        self.assertIn('--tools, or "tools" in its goal file', out)
        for name, _ in T.WORKER_NAMES:
            self.assertRegex(out, r"(?m)^  %s +\S" % name)
        self.assertIn("not sure? --tools all", out)
        example = next(x for x in out.splitlines() if x.startswith("  fleet launch "))
        self.assertEqual(shlex.split(example), ["fleet", "launch", "--tools", "base,agents", "RFW1", "prompt", "p.txt"])
        rec = self.record(self.launch(ROUTE, "--tools", "base,agents"))
        self.assertEqual((rec["answer"], rec["by"]), (["base", "agents", "web"], "route:ROUTE"))

    def test_the_probe_text_has_the_read_only_list(self):
        (self.root / "config" / "mcp.json").write_text(json.dumps({
            "servers": {"notes": {"command": "/bin/echo", "tools": ["read_note"]}, "loose": {"command": "/bin/echo"}},
            "roles": {"probe": ["notes", "loose"]}}))
        name, line = self.probe()
        out = self.launch(ROUTE, "--role", "probe", name=name, rc=1)
        for word in ("base", "web", "advisor", "mcp:notes", "all"):
            self.assertRegex(out, r"(?m)^  %s +\S" % word)
        for word in ("agents", "browser", "desktop", "mcp:loose", "goal file"):
            self.assertNotIn(word, out)
        self.assertIn("fleet launch --role probe --tools base %s prompt p.txt" % name, out)
        # the request shows the command, and it runs once ROUTE has filled in the names
        (self.root / "config" / "mcp.json").unlink()  # a server listed without its tools stops every probe
        cmd = shlex.split(line[len("LAUNCH: "):line.index(" (you say NAMES")])
        self.assertEqual(cmd[cmd.index("--tools") + 1], "NAMES")
        self.by(ROUTE, "launch", "--dry-run", *cmd[2:], rc=1)
        out = self.by(ROUTE, "launch", "--dry-run", *[{"NAMES": "base,web"}.get(x, x) for x in cmd[2:]])
        self.assertEqual(self.record(out)["answer"], ["base", "web"])

    def test_the_names_in_the_text_are_the_ones_that_are_taken(self):
        worker, probe = [n for n, _ in T.WORKER_NAMES], [n for n, _ in T.PROBE_NAMES]
        self.assertEqual({n for n in worker if ":" not in n}, set(fleet_tools.GROUPS) | {"base", "all"})
        self.assertEqual(set(probe), set(fleet_tools.PROBE_EXTRAS) | {"base"})
        text = " ".join(when for _, when in T.WORKER_NAMES)
        singles = [w.strip(",") for w in text.split() if w.startswith("tool:")]
        self.assertEqual(len(singles), 4)
        for n in [n for n in worker if ":" not in n and n not in ("browser", "desktop")] + singles:
            self.assertEqual(self.launch(ROUTE, "--tools", n).count("## tools "), 1, n)
        for n in ("browser", "desktop"):  # taken as names; this scratch box may have neither
            self.assertNotIn("unknown", self.launch(ROUTE, "--tools", n, rc=None))
        self.assertIn("no-such", self.launch(ROUTE, "--tools", "no-such", rc=1))

    def test_old_and_broken_goal_files_are_refused_not_a_crash(self):
        for text, want in (('{"goal":"x"}', SAYS), ('{"goal":"x","tools":null}', "tools"), ('{"goal":"x","tools":7}', "tools"),
                           ('{"goal":', ""), ("[]", "")):
            with self.subTest(text):
                out = self.launch(ROUTE, rc=1, **self.goal(text))
                self.assertIn("RFW1 not started", out)
                self.assertIn(want, out)
                self.assertNotIn("Traceback", out)
        out = self.launch(ROUTE, **self.goal('{"goal":"x","tools":["base"]}'))
        self.assertEqual(self.record(out)["answer"], ["base"])

    def test_the_human_the_kit_and_an_unknown_caller_pass_unanswered(self):
        for role, name in (("worker", "RFW1"), ("probe", self.probe()[0])):
            for who, by in ((HUMAN, "human:terminal"), (None, "other:?")):
                with self.subTest(role=role, who=who):
                    rec = self.started(who, "--role", role, name=name)
                    self.assertEqual((rec["answer"], rec["by"]), ("unanswered", by))
        self.assertEqual(self.started(ROUTE, "--tools-unanswered")["answer"], "unanswered")

    def test_a_lane_that_starts_again_passes(self):
        row = {"name": "RFW1", "role": "worker", "cli": "claude", "status": "parked", "session_id": "s-1", "laneId": "l-1"}
        for tools in ({"answer": "unanswered", "out": [], "adds": []}, None):
            with self.subTest(tools=tools):
                self.put("roster.json", {"RFW1": dict(row, **({"tools": tools} if tools else {}))})
                self.assertNotIn(SAYS, self.launch(ROUTE, mode="resume", arg="s-1", rc=None))
        self.put("roster.json", {})
        self.assertIn(SAYS, self.launch(ROUTE, mode="resume", arg="s-1", rc=1))


class PrLanes(As, unittest.TestCase):
    """PR lanes, with a stand-in for the launcher that keeps the options it got."""

    def snap(self, *keys, **pr):
        self.put("snap.json", [snapshot(k, build="failing", **pr) for k in keys] if len(keys) > 1
                 else snapshot(keys[0], build="failing", **pr))
        return self.state / "snap.json"

    def pr(self, who, *args, key=ONE, rc=0):
        return self.by(who, "pr-loop", "start", key, self.snap(key), "--as", "author", "--cli", "claude", *args, rc=rc)

    def again(self, out, verb):
        """The whole command the text gives, as words after `fleet`."""
        lines = [x for x in out.splitlines() if x.startswith("  fleet pr-loop %s " % verb)]
        self.assertEqual(len(lines), 1, out)
        return shlex.split(lines[0])[1:]

    def options(self, n=-1):
        return self.launches()[n]["args"]

    def fresh(self):
        self.put("roster.json", {"WATCH": self.get("roster.json")["WATCH"]})
        self.put("pr-loops.json", {"loops": {}})
        shutil.rmtree(self.state / "pr-loops", ignore_errors=True)

    def lose(self, key=ONE):
        """The PR's lane is gone from the roster, as after a cleanup."""
        roster = self.get("roster.json")
        del roster[self.owner(key)]
        self.put("roster.json", roster)

    def test_a_start_is_refused_with_the_command_to_run_again(self):
        for on in (False, True):
            with self.subTest(lanes=on):
                self.fresh()
                if on:
                    self.on(author="dedicated")
                loops, n = self.get("pr-loops.json")["loops"], len(self.launches())
                goals = sorted(p.name for p in self.state.rglob("*.goal.json"))
                out = self.pr(ROUTE, "--dir", self.work, "--no-proof", rc=1)
                self.assertIn("it has no tool answer (--tools)", out)
                self.assertIn("not sure? --tools all", out)
                self.assertEqual((self.get("pr-loops.json")["loops"], len(self.launches())), (loops, n))
                self.assertEqual(sorted(p.name for p in self.state.rglob("*.goal.json")), goals)
                self.assertIn("no tool answer", self.pr(ROUTE, "--dry-run", rc=1))
                self.by(ROUTE, *self.again(out, "start"))
                args = self.options()
                self.assertEqual(args[args.index("--tools") + 1], "base,agents")
                self.assertIn("--no-proof", args)
                self.assertEqual(args[args.index("--dir") + 1], str(self.work))
                self.assertEqual(self.row()["tools"], ["base", "agents"])

    def test_the_human_and_an_unknown_caller_start_one_unanswered(self):
        self.pr(None)
        self.assertIn("--tools-unanswered", self.options())
        self.pr(HUMAN, key=TWO)
        self.assertEqual(len(self.launches()), 2)
        self.assertIn("--tools-unanswered", self.options())

    def test_an_answer_kept_for_the_pr_is_enough(self):
        self.pr(ROUTE, "--tools", "base,web")
        self.lose()
        self.pr(ROUTE)
        args = self.options()
        self.assertEqual((len(self.launches()), args[args.index("--tools") + 1]), (2, "base,web"))

    def test_a_sweep_names_the_command_and_it_starts_only_what_is_missing(self):
        for on in (False, True):
            with self.subTest(lanes=on):
                self.fresh()
                if on:
                    self.on(author="dedicated")
                self.pr(ROUTE, "--tools", "base")
                n, first = len(self.launches()), self.row()
                out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE, TWO), "--cli", "claude", rc=1)
                fails = [x for x in out.splitlines() if x.startswith("FAIL ")]
                self.assertEqual(len(fails), 1, out)
                self.assertTrue(fails[0].startswith("FAIL %s " % TWO), out)
                self.assertNotIn(TWO, self.get("pr-loops.json")["loops"])
                self.assertEqual(len(self.launches()), n)
                out = self.by(ROUTE, *self.again(out, "sweep"))
                self.assertEqual(len(self.launches()), n + 1, out)
                self.assertEqual(self.options()[-3], self.owner(TWO))
                self.assertEqual((self.owner(), self.row()["tools"]), (first["lane"], ["base"]))
                self.assertEqual(self.row(TWO)["tools"], ["base", "agents"])

    def test_a_lane_of_an_earlier_round_is_no_answer(self):
        for pr, lane in (("waiting", "done"), ("done", "parked"), ("done", "done")):
            for verb in ("start", "sweep"):
                with self.subTest(pr=pr, lane=lane, verb=verb):
                    self.fresh()
                    self.pr(None)
                    self.edit_lane(self.owner(), status=lane)
                    self.edit_row(state=pr)
                    n = len(self.launches())
                    if verb == "start":
                        out = self.pr(ROUTE, rc=1)
                    else:
                        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE, TWO), "--cli", "claude", rc=1)
                    self.assertIn("it has no tool answer (--tools)", out)
                    self.assertEqual(len(self.launches()), n)

    def on_codex(self, lanes):
        self.fresh()
        if lanes:
            self.on(author="dedicated")
        self.by(None, "pr-loop", "start", ONE, self.snap(ONE), "--as", "author", "--cli", "codex", "--tools", "base")

    def test_a_sweep_without_a_cli_leaves_the_one_the_pr_has(self):
        for on in (False, True):
            for state in ("waiting", "done"):
                with self.subTest(lanes=on, state=state):
                    self.on_codex(on)
                    self.lose()
                    self.edit_row(state=state)
                    n = len(self.launches())
                    self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", "base")
                    args = self.options()
                    self.assertEqual(len(self.launches()), n + 1)
                    self.assertEqual((self.row()["cli"], args[args.index("--cli") + 1]), ("codex", "codex"))

    def test_a_row_without_a_cli_gets_the_one_its_lane_runs_on(self):
        self.on_codex(True)
        self.lose()
        doc = self.get("pr-loops.json")
        del doc["loops"][ONE]["cli"]
        self.put("pr-loops.json", doc)
        self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE))
        self.assertEqual(self.row()["cli"], "codex")  # what the stand-in runs

    def test_names_that_a_kept_lane_cannot_have_do_not_stop_its_wake(self):
        for on in (False, True):
            for status in ("live", "parked", "done")[:2 + on]:  # PR lanes off, a lane that is done is launched again
                with self.subTest(lanes=on, status=status):
                    self.on_codex(on)
                    self.edit_lane(self.owner(), status=status)
                    self.edit_row(state="idle")
                    n = len(self.launches())
                    out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", "base,tool:Workflow", rc=None)
                    self.assertIn("so --tools is not used", out)
                    self.assertNotIn("can't give a lane", out)
                    self.assertEqual((len(self.launches()), self.row()["tools"]), (n, ["base"]))
        self.lose()
        self.assertIn("codex can't give a lane tool:Workflow",
                      self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", "base,tool:Workflow", rc=1))

    def test_names_that_nobody_has_never_reach_a_launch_or_the_row(self):
        self.on_codex(False)
        self.edit_lane(self.owner(), status="done")
        n = len(self.launches())
        out = self.by(ROUTE, "pr-loop", "start", ONE, "--as", "author", "--tools", "base,nonsense", rc=1)
        self.assertIn("nonsense", out)
        self.assertEqual((len(self.launches()), self.row()["tools"]), (n, ["base"]))
        self.on_codex(True)  # WATCH has the PR, and the lane it goes back to is there
        for names, note in (("base,tool:Workflow", "so --tools is not used"), ("base,web", "so --cli, --tools are not used")):
            with self.subTest(names=names):
                self.edit_row(lane="WATCH")
                n = len(self.launches())
                args = ["--cli", "claude"] if names == "base,web" else []
                out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", names, *args)
                self.assertIn(note, out)
                self.assertNotEqual(self.owner(), "WATCH")
                self.assertEqual((len(self.launches()), self.row()["tools"], self.row()["cli"]), (n, ["base"], "codex"))

    def test_an_answer_is_not_lost_on_a_lane_that_runs_without_one(self):
        self.fresh()
        self.on(author="dedicated")
        self.by(None, "pr-loop", "start", ONE, self.snap(ONE), "--as", "author", "--cli", "codex")
        self.edit_row(lane="WATCH")
        self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", "base")
        self.lose()
        self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE))
        self.assertIn("base", self.options())

    def test_a_lane_without_a_row_is_no_reason_to_drop_names(self):
        self.on_codex(False)
        doc = self.get("pr-loops.json")
        del doc["loops"][ONE]
        self.put("pr-loops.json", doc)
        n = len(self.launches())
        out = self.by(None, "pr-loop", "start", ONE, self.snap(ONE), "--as", "author", "--tools", "base,nonsense", rc=1)
        self.assertIn("unknown name 'nonsense'", out)
        self.assertEqual((len(self.launches()), ONE in self.get("pr-loops.json")["loops"]), (n, False))

    def test_names_that_the_goal_lane_can_have_are_silent(self):
        self.on_codex(True)
        goal = self.state / "mine.goal.json"
        goal.write_text(json.dumps({"goal": "land " + ONE}))
        lanes = self.get("roster.json")
        lanes["MINE"] = {"name": "MINE", "cli": "claude", "role": "worker", "status": "live", "session_id": "s",
                         "goalFile": str(goal)}
        self.put("roster.json", lanes)
        self.edit_row(lane="MINE")
        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", "base,tool:Workflow")
        self.assertIn("OWNED", out)
        self.assertNotIn("not used", out)

    def test_the_same_names_in_another_form_are_not_called_unused(self):
        self.on_codex(True)
        self.edit_lane(self.owner(), tools={"answer": ["base", "agents", "web"]})
        self.edit_row(state="done")
        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--tools", "agents,base")
        self.assertNotIn("not used", out)

    def test_a_damaged_lane_or_row_does_not_spread(self):
        self.on_codex(True)
        self.edit_lane(self.owner(), cli=7, dir=7, tools="x")
        self.edit_row(state="done")
        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE, TWO), "--tools", "base", "--dir", self.work, rc=1)
        self.assertIn("could not wake", out)  # nobody can wake that lane, and the next PR is still looked at
        self.assertEqual(self.row()["cli"], "codex")
        self.assertIn(TWO, self.get("pr-loops.json")["loops"])
        self.lose()
        self.edit_row(cli="kiro")  # no PR's lane runs on that
        self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE))
        self.assertNotIn("kiro", self.launches()[-1])
        self.assertIn(self.row()["cli"], ("claude", "codex"))
        self.on_codex(True)
        goal = self.state / "mine.goal.json"
        goal.write_text(json.dumps({"goal": "land " + ONE}))
        lanes = self.get("roster.json")
        lanes["MINE"] = {"name": "MINE", "cli": "codex", "role": "worker", "status": "live", "session_id": "s",
                         "goalFile": str(goal)}
        self.put("roster.json", lanes)
        self.edit_row(handoff="broken")
        self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE, TWO), "--tools", "base", rc=1)
        self.assertIn(TWO, self.get("pr-loops.json")["loops"])

    def test_a_pr_that_opens_again_with_its_lane_there_keeps_what_the_lane_has(self):
        self.on_codex(True)
        self.edit_row(state="done")
        n = len(self.launches())
        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--cli", "claude", "--tools", "base,web")
        self.assertIn("so --cli, --tools are not used", out)
        self.assertEqual((len(self.launches()), self.row()["cli"], self.row()["tools"]), (n, "codex", ["base"]))

    def test_the_command_after_a_sweep_from_stdin_and_the_one_for_one_pr(self):
        text = self.snap(ONE, TWO).read_text()
        argv = [sys.executable, str(HERE / "fleet_as.py"), ROUTE, "--", "/bin/sh", "-c",
                shlex.join([str(FLEET), "pr-loop", "sweep", "--cli", "codex", "--dir", str(self.work), "--no-proof"])
                + " < " + shlex.quote(str(self.state / "snap.json"))]
        self.assertTrue(text)
        out = subprocess.run(argv, env=self.env, cwd=str(self.work), text=True, capture_output=True, timeout=120).stdout
        want = ["-", "--cli", "codex", "--dir", str(self.work), "--no-proof", "--tools"]
        self.assertEqual(self.again(out, "sweep"), ["pr-loop", "sweep"] + want + ["base,agents"])
        self.assertIn("pipe the same ones in again", out)
        self.assertIn("fleet pr-loop start KEY %s NAMES" % shlex.join(want), out)
        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE), "--ticket-re=-x", rc=1)
        self.assertIn("--ticket-re=-x", self.again(out, "sweep"))
        self.by(ROUTE, *self.again(out, "sweep"))
        self.fresh()
        cfg = self.state / "mine.json"
        cfg.write_text((self.state / "watch.json").read_text())
        out = self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE, TWO), "--config", cfg, rc=1)
        self.assertIn(str(cfg), self.again(out, "sweep"))
        self.assertNotIn("pr-loop start KEY", out)  # start takes no --config

    def test_a_shared_lane_starts_unanswered(self):
        self.on()
        self.by(ROUTE, "pr-loop", "sweep", self.snap(ONE, TWO), "--cli", "claude")
        self.assertEqual(self.launched(), ["prs-authored"])
        self.assertIn("--tools-unanswered", self.options())
        self.assertEqual((self.owner(), self.owner(TWO)), ("prs-authored", "prs-authored"))

    def test_a_sync_and_an_unfinished_move_go_on_unanswered(self):
        for verb in ("sync", "start"):
            with self.subTest(verb):
                self.fresh()
                self.on(author="dedicated")
                self.pr(None)
                self.lose()
                (self.state / "launch-fail").write_text("FAIL no such model")
                self.pr(None, rc=None)
                self.assertEqual(self.row()["handoff"]["step"], "moved")
                (self.state / "launch-fail").unlink()
                n = len(self.launches())
                if verb == "sync":
                    self.by(ROUTE, "pr-lanes", "sync")
                else:
                    self.pr(ROUTE)
                self.assertEqual(len(self.launches()), n + 1)
                self.assertIn("--tools-unanswered", self.options())
                self.assertNotIn("handoff", self.row())

    def records(self):
        """The stand-in launcher writes no tools record, the real one does."""
        launcher = self.bin / "launcher"
        launcher.write_text(launcher.read_text().replace(
            'if "--dir" in args:', 'row["tools"] = {"answer": "unanswered"}\n    if "--dir" in args:', 1))

    def test_adopt_says_the_lane_is_unanswered(self):
        self.pr(None)
        self.lose()
        self.on(author="dedicated")
        self.records()
        out = self.by(ROUTE, "pr-lanes", "adopt", "--apply")
        self.assertIn("--tools-unanswered", self.options())
        self.assertIn("note: %s has no tool answer" % self.owner(), out)

    def test_off_says_it_too_and_nobody_says_it_of_a_lane_that_ran(self):
        self.on()
        self.start()
        self.failing()
        (self.state / "launch-fail").write_text("FAIL no such model")
        self.dedicate(rc=75)
        (self.state / "launch-fail").unlink()
        self.records()
        out = self.by(ROUTE, "pr-lanes", "off", rc=None)
        self.assertIn("note: %s has no tool answer" % self.owner(), out)
        self.fresh()
        self.on(author="dedicated")
        self.start()
        self.lose()
        (self.state / "launch-fail").write_text("FAIL no such model")
        self.pr(None, rc=None)
        (self.state / "launch-fail").unlink()
        lane = self.row()["handoff"]["to"]
        roster = self.get("roster.json")
        roster[lane] = {"name": lane, "cli": "codex", "role": "worker", "status": "live", "session_id": "s",
                        "goalFile": self.row()["goal"], "tools": {"answer": "unanswered"}}
        self.put("roster.json", roster)
        n = len(self.launches())
        out = self.by(ROUTE, "pr-lanes", "adopt", "--apply")
        self.assertEqual((len(self.launches()), self.owner()), (n, lane))
        self.assertNotIn("has no tool answer", out)

    def test_dedicate_goes_on_and_says_the_lane_is_unanswered(self):
        self.on()
        self.start()
        self.failing()
        self.records()
        out = self.by(ROUTE, "pr-lanes", "dedicate", ONE, "--why", "the build needs a code fix")
        self.assertIn("--tools-unanswered", self.options())
        self.assertIn("note: %s has no tool answer" % self.owner(), out)
        self.assertIn("tools=all(unanswered)", out)


if __name__ == "__main__":
    unittest.main()
