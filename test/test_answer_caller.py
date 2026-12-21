#!/usr/bin/env python3
"""Issue #1034: recording a decision answer checks who really started the command, not only its settings.

Every case runs the real entry point under real parent processes (test/fleet_as.py) on a temp FLEET_STATE, and each
refusal sits beside a case that must pass. A refused answer leaves the call open and the log empty.
ANSWER_CALLER_ROOT: run against another tree, for a red run.
Run: python3 -m unittest test/test_answer_caller.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.environ.get("ANSWER_CALLER_ROOT") or os.path.dirname(HERE))
LIB = os.path.join(ROOT, "lib")
DESK = os.path.join(ROOT, "skills", "running-the-decisions-desk", "desk.sh")
MESH = [sys.executable, os.path.join(LIB, "fleet_mesh.py"), "decision"]
PICK = [sys.executable, os.path.join(LIB, "fleet_decisions.py"), "pick", "Q1", "a"]
sys.path.insert(0, HERE)
from lane_env import without_lane  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="anscaller.")
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.state = os.path.join(self.t, "state")
        os.makedirs(self.state)
        self.sock = "anscaller-%d-%s" % (os.getpid(), os.path.basename(self.t)[-6:])
        self.env = {k: v for k, v in without_lane(os.environ).items() if not k.startswith("FLEET_")}
        no_host_tick(self.env, self.t)
        self.env.update(FLEET_STATE=self.state, FLEET_DESK_GOAL=os.path.join(self.state, "desk.goal.json"),
                        FLEET_CONFIG_DIR=os.path.join(self.t, "config"), FLEET_TMUX_SOCKET=self.sock,
                        FLEET_TMUX_SESSION="anscaller", FLEET_ROLES_FILE=os.path.join(self.t, "none.toml"),
                        FLEET_SCHEDULE_SPAWN="0", FLEET_SIDE_WATCH_SPAWN="0", FLEET_LOGIN_ENV="off",
                        FLEET_UI_PAGES="off", HOME=self.t, PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "new", self.env["FLEET_DESK_GOAL"],
                        "--goal", "Run the decisions desk"], env=self.env, check=True, capture_output=True, timeout=60)
        self.py("import fleet_mesh as m; m.t_decision_open({'from': 'asker', 'question': 'Which colour?', "
                "'options': ['red', 'blue']})")

    def py(self, code):
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, %r)\n%s" % (LIB, code)],
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def as_(self, mode, argv, **env):
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_as.py"), mode, "--"] + argv,
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=90)
        return r.returncode, r.stdout + r.stderr

    def rows(self, name):
        try:
            with open(os.path.join(self.state, name)) as f:
                return [json.loads(ln) for ln in f if ln.strip()]
        except FileNotFoundError:
            return []

    def call(self):
        return [r for r in self.rows("decisions.jsonl") if r["id"] == "Q1"][-1]

    def log(self):
        return [r for r in self.rows("decisions-log.jsonl") if r.get("id") == "Q1"]

    def refused(self, res, why):
        rc, out = res
        self.assertNotEqual(rc, 0, out)
        self.assertRegex(out, why)
        self.assertEqual(self.call()["status"], "open", out)
        self.assertEqual(self.log(), [])

    def recorded(self, res, label):
        rc, out = res
        self.assertEqual(rc, 0, out)
        row = self.call()
        self.assertEqual((row["status"], row["answer"]), ("answered", "a: red"), out)
        self.assertEqual(row.get("answerCaller"), label)
        self.assertEqual([r.get("caller") for r in self.log()], [label])


DECIDE = {"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide"}


class UnderALane(Base):
    def test_a_worker_lane_is_refused_whatever_its_settings_say(self):
        for env in ({}, DECIDE):
            with self.subTest(env=env):
                self.refused(self.as_("lane:worker:W1", PICK, **env), "under lane W1")

    def test_a_roster_pid_alone_is_enough(self):
        self.refused(self.as_("roster:worker:W2", PICK), "under lane W2")

    def test_an_ancestor_launched_with_another_role_is_enough(self):
        self.refused(self.as_("env:worker", PICK), "launched as role worker")

    def test_every_entry_point_refuses_a_lane(self):
        mcp = [sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n"
               "print(m.t_decision_answer({'id': 'Q1', 'answer': 'a', 'rev': 1}))" % LIB]
        rec = json.dumps({"id": "Q1", "verbatim": "a: red", "relayedTo": []})
        queue = [sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport fleet_decide_queue as q\n"
                 "q.answer('a', None, targets=[('Q1', 'a')])" % LIB]
        for name, argv in (("mcp", mcp), ("mark", MESH + ["mark", "Q1", "a: red"]), ("queue", queue),
                           ("desk.sh", ["bash", DESK, "answer", "Q1", "a: red", "asker"]),
                           ("log", ["bash", "-c", 'printf "%s" "$1" | "${@:2}"', "_", rec] + MESH + ["append-log"])):
            with self.subTest(name):
                self.refused(self.as_("lane:worker:W1", argv, **DECIDE), "under lane W1")

    def test_the_human_passes(self):
        self.recorded(self.as_("human", PICK), "no-terminal")

    def test_decide_passes(self):
        self.recorded(self.as_("lane:decide:DECIDE", PICK, **DECIDE), "decide")

    def test_decide_the_roster_lost_still_passes_and_is_labelled(self):
        self.recorded(self.as_("env:decide", PICK, **DECIDE), "decide-unverified")

    def test_decides_mcp_tool_and_desk_script_keep_the_label(self):
        code = ("import sys; sys.path.insert(0, %r)\nimport fleet_mesh as m\n"
                "print(m.t_decision_answer({'id': 'Q1', 'answer': 'a: red', 'rev': 1}))" % LIB)
        self.recorded(self.as_("lane:decide:DECIDE", [sys.executable, "-c", code], **DECIDE), "decide")

    def test_an_addendum_keeps_the_callers_label(self):
        self.recorded(self.as_("human", PICK), "no-terminal")
        argv = ["bash", DESK, "amend", "Q1", "the dark one", "asker"]
        rc, out = self.as_("lane:worker:W1", argv, **DECIDE)
        self.assertNotEqual(rc, 0, out)
        self.assertEqual(len(self.log()), 1, out)
        rc, out = self.as_("lane:decide:DECIDE", argv, **DECIDE)
        self.assertEqual(rc, 0, out)
        self.assertEqual([r.get("caller") for r in self.log()], ["no-terminal", "decide"])


class Unattended(Base):
    def script(self, name):
        d = os.path.join(self.t, "a kit dir")  # a space in the path must not hide it
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, name)

    def test_a_schedule_job_is_refused(self):
        for verb in ("job", "run"):
            with self.subTest(verb):
                argv = [sys.executable, self.script("fleet_schedule.py")]
                self.refused(self.as_("human", self.under(argv, verb)), "under the fleet's schedule")

    def under(self, argv, verb):
        """A stand-in for that program: it runs the answer as its child."""
        with open(argv[-1], "w") as f:
            f.write("import subprocess, sys\nsys.exit(subprocess.run(%r).returncode)\n" % (PICK,))
        return argv + [verb]

    def test_a_tick_hook_is_refused(self):
        self.refused(self.as_("human", self.under([sys.executable, self.script("fleet-lifecycle")], "tick")),
                     "under `fleet tick`")

    def test_the_same_parent_under_another_name_passes(self):
        self.recorded(self.as_("human", self.under([sys.executable, self.script("other.py")], "job")), "no-terminal")

    def test_an_unreadable_ancestry_is_refused_with_a_clear_message(self):
        code = ("import sys; sys.path.insert(0, %r)\nimport fleet_caller, fleet_decisions as d\n"
                "fleet_caller.PS = '/nonexistent/ps'\nd.pick('Q1', option='a')" % LIB)
        self.refused(self.as_("human", [sys.executable, "-c", code]), "can't be read .*Try again, or answer in DECIDE")

    def test_a_stub_ps_first_on_path_changes_nothing(self):
        stub = os.path.join(self.t, "stub")
        os.makedirs(stub)
        with open(os.path.join(stub, "ps"), "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(stub, "ps"), 0o755)
        self.refused(self.as_("lane:worker:W1", PICK, PATH=stub + os.pathsep + self.env["PATH"]), "under lane W1")


class Page(Base):
    def serve(self, mode, argv):
        out = open(os.path.join(self.t, "serve.out"), "w+")
        self.addCleanup(out.close)
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "fleet_as.py"), mode, "--", "bash", "-c",
                              'echo $$ > "$0"; exec "$@"', os.path.join(self.t, "pid")] + argv,
                             env=self.env, stdout=out, stderr=out)
        self.addCleanup(p.wait, 30)
        self.addCleanup(self.stop)
        return p, out

    def stop(self):
        try:
            with open(os.path.join(self.t, "pid")) as f:
                os.kill(int(f.read()), 15)
        except (OSError, ValueError):
            pass

    def pages(self):
        return (("hub", "fleet_ui.py", "ui.url", ["--port", "0"]),
                ("decisions page", "fleet_decisions.py", "decisions-ui.url", ["--port", "0"]))

    def test_a_lane_cannot_start_a_page(self):
        for name, script, _, args in self.pages():
            with self.subTest(name):
                p, out = self.serve("lane:worker:W1", [sys.executable, os.path.join(LIB, script), "serve"] + args)
                try:
                    p.wait(30)
                except subprocess.TimeoutExpired:
                    self.stop()
                    p.wait(30)
                    self.fail("the page started under a worker lane")
                out.seek(0)
                self.assertRegex(out.read(), "under lane W1")

    def answer_on(self, script, url_file, args, path):
        p, out = self.serve("human", [sys.executable, os.path.join(LIB, script), "serve"] + args)
        until, url = time.monotonic() + 30, None
        while time.monotonic() < until and p.poll() is None and not url:
            for name in (url_file, "ui.url", "decisions-ui.url"):
                try:
                    with open(os.path.join(self.state, name)) as f:
                        url = re.search(r"http://\S+", f.read())
                except OSError:
                    continue
                if url:
                    break
            time.sleep(0.05)
        out.seek(0)
        self.assertTrue(url, "no page address: " + out.read())
        base, token = re.match(r"(http://[^/]+)/\?t=([^&#\s]+)", url.group(0)).groups()
        req = urllib.request.Request(base + path, json.dumps({"id": "Q1", "option": "a", "rev": 1}).encode(),
                                     {"Content-Type": "application/json", "X-Fleet-Token": token})
        with urllib.request.urlopen(req, timeout=60) as r:
            return (0 if r.status == 200 else r.status), r.read().decode()

    def test_an_answer_on_the_decisions_page_passes(self):
        self.recorded(self.answer_on("fleet_decisions.py", "decisions-ui.url", ["--port", "0"], "/api/pick"), "page")

    def test_an_answer_on_the_fleet_ui_hub_passes(self):
        self.recorded(self.answer_on("fleet_ui.py", "ui.url", ["--port", "0"], "/decide/api/pick"), "page")


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class Panes(Base):
    """Panes of the fleet's tmux server. Its settings are those of a lane, as when a lane started it."""

    def tmux(self, *args, **kw):
        return subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null"] + list(args), capture_output=True, text=True,
                              timeout=30, **kw)

    def setUp(self):
        super().setUp()
        self.env["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="anscaller.", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.env["TMUX_TMPDIR"], ignore_errors=True)
        r = self.tmux("new-session", "-d", "-s", "anscaller", "-x", "80", "-y", "24", "sleep 300",
                      env=dict(self.env, FLEET_ROLE="worker", FLEET_NAME="W9"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self.stop_tmux)
        pid = self.tmux("list-panes", "-t", "anscaller", "-F", "#{pane_pid} #{pane_id}", env=self.env).stdout.split()
        self.lane(pid[0], pid[1])

    def stop_tmux(self):
        with mock.patch.dict(os.environ, TMUX_TMPDIR=self.env["TMUX_TMPDIR"]):
            kill_own_tmux(self.sock)

    def lane(self, pid, pane):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"W9": {"name": "W9", "role": "worker", "pid": int(pid), "cli": "test", "pane": pane,
                              "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}}, f)

    def in_pane(self, argv, blank=True):
        done, out = os.path.join(self.t, "rc"), os.path.join(self.t, "pane.out")
        env = [x for k in ("FLEET_NAME", "FLEET_ROLE", "FLEET_SIDE") for x in ("-e", k + "=")] if blank else []
        r = self.tmux("new-window", "-d", "-t", "anscaller", *env, "bash", "-c",
                      '"${@:3}" > "$1" 2>&1; echo $? > "$2.tmp"; mv "$2.tmp" "$2"', "_", out, done, *argv, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        until = time.monotonic() + 60
        while not os.path.exists(done):
            self.assertLess(time.monotonic(), until, "the pane's command never ended")
            time.sleep(0.05)
        with open(done) as f, open(out) as o:
            return int(f.read()), o.read()

    def test_a_pane_that_is_no_lane_passes(self):
        self.recorded(self.in_pane(PICK), "fleet-pane")

    def test_the_info_pane_passes(self):
        path = os.path.join(self.t, "fleet_burn_pane.py")
        with open(path, "w") as f:
            f.write("import subprocess, sys\nsys.exit(subprocess.run(%r).returncode)\n" % (PICK,))
        self.recorded(self.in_pane([sys.executable, path]), "info-pane")

    def test_a_pane_command_launched_as_a_lane_is_refused(self):
        self.refused(self.in_pane(["env", "FLEET_ROLE=worker", "bash", "-c", 'env -u FLEET_ROLE "$@"; exit $?', "_"]
                                  + PICK), "launched as role worker")


if __name__ == "__main__":
    unittest.main()
