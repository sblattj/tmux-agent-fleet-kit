"""Exercise the public CLI against an isolated roster and real tmux panes."""

import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
import time
from threading import Event, Thread
import unittest
from uuid import uuid4


FLEET = Path(__file__).resolve().parents[1] / "bin/fleet"


class LaneViewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.socket = "lane-view-" + uuid4().hex
        self.env = dict(os.environ, FLEET_STATE=str(self.root), FLEET_TMUX_SOCKET=self.socket)
        for key in ("TMUX", "TMUX_PANE", "FLEET_LIFECYCLE_LOCK", "COLUMNS"):
            self.env.pop(key, None)
        self.addCleanup(self.tmux, "kill-server", check=False)
        (self.root / "launch").mkdir()
        (self.root / "goal-wait").mkdir()

    def tmux(self, *args, check=True):
        result = subprocess.run(
            ["tmux", "-L", self.socket, "-f", "/dev/null", *args], env=self.env,
            capture_output=True, text=True, timeout=5,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def pane(self, name, output=""):
        script = self.root / "launch" / (name + ".sh")
        script.write_text(f"printf '%s' {shlex.quote(output)}\nexec sleep 90\n")
        return self.tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", name,
                         "bash " + shlex.quote(str(script)))

    def write(self, path, obj):
        (self.root / path).write_text(json.dumps(obj))

    def view(self, *args, check=True):
        return subprocess.run(
            [FLEET, "lane-view", *args], env=self.env, check=check,
            capture_output=True, text=True, timeout=5,
        )

    def test_live_wait_attention_and_full_view(self):
        worker = self.pane("worker")
        route = self.pane("ROUTE")
        standby = self.pane("standby")
        goal = self.root / "worker.json"
        (self.root / "launch" / "standby.txt").write_text("\nCheck release notes\nkeep these details out of the task")
        title = "Review " + "界" * 30 + "\nfor changes"
        hold = {"id": "R1", "status": "open", "question": "Publish go"}
        self.write("worker.json", {"goal": {"title": title}, "nextAction": "Read PR",
                                   "done": [{}], "openCalls": [hold]})
        (self.root / "goal-link").symlink_to(goal)
        self.write("goal-wait/worker.json", {"lane": "worker", "goal": str(self.root / "goal-link"),
                                            "calls": ["R1"], "goalMtime": goal.stat().st_mtime})
        unreachable = self.root / "never-read"
        os.mkfifo(unreachable)
        roster = {f"parked-{i}": {"status": "parked", "goalFile": str(unreachable), "pane": worker}
                  for i in range(600)}
        roster.update({
            "worker": {"status": "live", "pane": worker, "goalFile": str(goal), "cli": "codex"},
            "ROUTE": {"status": "live", "pane": route},
            "OUTBOX": {"status": "live", "pane": standby},
            "standby": {"status": "parked", "pane": standby, "mode": "prompt"},
            "stale": {"status": "live", "pane": worker, "goalFile": str(unreachable)},
        })
        self.write("roster.json", roster)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        raw = self.view("--json").stdout
        rows = {r["name"]: r for r in json.loads(raw)}
        self.assertEqual(set(rows), {"worker", "ROUTE", "OUTBOX", "standby"})
        self.assertEqual(rows["ROUTE"]["state"], "unknown")
        self.assertTrue(rows["ROUTE"]["live"])
        self.assertEqual(rows["worker"]["nextAction"], "Read PR")
        self.assertEqual(rows["standby"]["task"], "Check release notes")
        self.assertTrue(rows["standby"]["live"])
        self.assertEqual(rows["worker"]["state"], "waiting")
        self.assertEqual(rows["worker"]["reason"], "R1 Publish go")
        self.assertEqual(rows["worker"]["done"], 1)
        self.assertEqual(rows["worker"]["openCalls"], 1)
        self.assertIsNone(rows["worker"]["model"])
        self.assertTrue(rows["OUTBOX"]["attention"])
        self.assertFalse(rows["OUTBOX"]["live"])
        self.assertIn("belongs to another lane", rows["OUTBOX"]["reason"])
        compact = self.view("--width", "40").stdout.splitlines()
        self.assertEqual(len(compact), 4)
        self.assertTrue(all(len(line) + line.count("界") <= 40 for line in compact))
        self.assertTrue(any("worker waiting" in line and "Read PR" in line and "R1 Publish go" in line for line in compact))
        self.write("sides.jsonl", {"id": "S1", "status": "running", "parent": "worker", "cli": "codex"})
        full = self.view("--full").stdout
        self.assertIn(title.replace("\n", " "), full)
        self.assertIn("Next: Read PR", full)
        self.assertIn("  -> S1", full)
        (self.root / "sides.jsonl").unlink()
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(self.view("--json").stdout, raw)

        hold["status"] = "answered"
        self.write("worker.json", {"goal": title, "done": [{}], "openCalls": [hold]})
        (self.root / "launch" / "worker.txt").write_text(
            f"/goal Work the living goal file {goal.absolute()}. Read it before every action.\n"
        )
        (self.root / "goal-wait" / "worker.json").unlink()
        del roster["worker"]["goalFile"]
        roster["worker"]["mode"] = "goal"
        self.tmux("kill-pane", "-t", route)
        self.tmux("kill-pane", "-t", standby)
        roster["OUTBOX"]["status"] = "parked"
        self.write("roster.json", roster)
        control = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(control["worker"]["state"], "unknown")
        self.assertEqual(control["worker"]["task"], title.replace("\n", " "))
        self.assertEqual(control["worker"]["openCalls"], 0)
        self.assertTrue(control["ROUTE"]["attention"])
        self.assertEqual(control["ROUTE"]["reason"], "pane exited or missing")
        self.assertNotIn("OUTBOX", control)
        self.assertNotIn("standby", control)

    def test_acp_status_can_report_a_live_agent_failure(self):
        (self.root / "acp").mkdir()
        self.write("roster.json", {
            "OUTBOX": {"status": "live", "transport": "acp"},
            "expired": {"status": "live", "transport": "acp"},
            "ROUTE": {"status": "archived", "transport": "acp"},
        })
        with tempfile.TemporaryDirectory(dir="/tmp") as sockdir, socket.socket(socket.AF_UNIX) as server:
            address = Path(sockdir) / "status.sock"
            server.bind(str(address))
            server.listen()
            server.settimeout(5)
            (self.root / "acp" / "OUTBOX.sock").symlink_to(address)

            def reply():
                with server.accept()[0] as client, client.makefile("rb") as stream:
                    request = json.loads(stream.readline())
                    if request == {"verb": "status"}:
                        client.sendall(b'{"ok":true,"state":"failed"}\n')

            responder = Thread(target=reply, daemon=True)
            responder.start()
            rows = json.loads(self.view("--json").stdout)
            responder.join(timeout=5)
        self.assertEqual([r["name"] for r in rows], ["OUTBOX"])
        self.assertTrue(rows[0]["live"])
        self.assertTrue(rows[0]["attention"])
        self.assertEqual(rows[0]["state"], "stuck")
        self.assertEqual(rows[0]["reason"], "ACP agent failed")
        control = json.loads(self.view("--json").stdout)
        self.assertFalse(control[0]["live"])
        self.assertEqual(control[0]["reason"], "ACP host unavailable")

    def test_acp_busy_idle_starting_and_slow_host(self):
        (self.root / "acp").mkdir()
        self.write("roster.json", {"OUTBOX": {"transport": "acp"}})
        cases = (
            ({"ok": True, "turn": "busy"}, "working", True),
            ({"ok": True, "turn": "idle"}, "idle", True),
            ({"ok": True, "state": "starting"}, "starting", True),
            (None, "unknown", None),
        )
        for reply, state, live in cases:
            with self.subTest(state=state), tempfile.TemporaryDirectory(dir="/tmp") as sockdir:
                address = Path(sockdir) / "status.sock"
                link = self.root / "acp" / "OUTBOX.sock"
                link.unlink(missing_ok=True)
                link.symlink_to(address)
                with socket.socket(socket.AF_UNIX) as server:
                    server.bind(str(address))
                    server.listen()
                    server.settimeout(5)
                    release = Event()

                    def respond():
                        with server.accept()[0] as client, client.makefile("rb") as stream:
                            stream.readline()
                            if reply is None:
                                release.wait(5)
                            else:
                                client.sendall((json.dumps(reply) + "\n").encode())

                    responder = Thread(target=respond, daemon=True)
                    responder.start()
                    try:
                        row = json.loads(self.view("--json").stdout)[0]
                    finally:
                        release.set()
                        responder.join(timeout=5)
                self.assertEqual(row["state"], state)
                self.assertIs(row["live"], live)
                self.assertFalse(row["attention"])

    def test_pane_working_requires_visible_activity(self):
        working = self.pane("working", "esc to interrupt")
        quiet = self.pane("quiet")
        self.write("roster.json", {"working": {"pane": working}, "quiet": {"pane": quiet}})
        # Wait until the actual pane draws its turn indicator.
        deadline = time.monotonic() + 3
        while "esc to interrupt" not in self.tmux("capture-pane", "-p", "-t", working):
            self.assertLess(time.monotonic(), deadline, "activity marker never reached the pane")
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(rows["working"]["state"], "working")
        self.assertEqual(rows["quiet"]["state"], "unknown")

    def test_wait_observes_goal_version_and_current_pr_loop(self):
        pane = self.pane("worker")
        goal = self.root / "work.json"
        self.write("roster.json", {"worker": {"pane": pane, "goalFile": str(goal)}})
        self.write("work.json", {"goal": "Review patch"})
        self.write("pr-loops.json", {"loops": {"r": {"state": "waiting-on-them"}}})
        marker = {"lane": "worker", "goal": str(goal), "goalMtime": goal.stat().st_mtime, "prLoop": "r"}
        self.write("goal-wait/worker.json", marker)
        self.assertEqual(json.loads(self.view("--json").stdout)[0]["reason"], "PR waiting on them")
        self.write("pr-loops.json", {"loops": {"r": {"state": "merged"}}})
        self.assertNotEqual(json.loads(self.view("--json").stdout)[0]["state"], "waiting")
        self.write("pr-loops.json", {"loops": {"r": {"state": "waiting-on-us"}}})
        os.utime(goal, (marker["goalMtime"] + 3,) * 2)
        self.assertNotEqual(json.loads(self.view("--json").stdout)[0]["state"], "waiting")

    def test_unreadable_records_and_tmux_failure_keep_other_lanes(self):
        fake = self.root / "tmux"
        fake.write_text('#!/bin/sh\necho "Operation not permitted" >&2\nexit 1\n')
        fake.chmod(0o755)
        self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
        self.write("roster.json", {
            "broken": {"pane": []},
            "deep": {"pane": "%2", "goalFile": str(self.root / "deep.json")},
            "fifo": {"pane": "%3", "goalFile": str(self.root / "fifo")},
            "ROUTE": {"pane": "%4"},
        })
        os.mkfifo(self.root / "fifo")
        (self.root / "deep.json").write_text('{"goal":' + '[' * 3000 + '0' + ']' * 3000 + '}')
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(set(rows), {"broken", "deep", "fifo", "ROUTE"})
        for name in ("broken", "deep", "fifo"):
            self.assertEqual(rows[name]["reason"], "record unreadable")
        self.assertEqual(rows["ROUTE"]["state"], "unknown")
        self.assertIsNone(rows["ROUTE"]["live"])
        self.assertFalse(rows["ROUTE"]["attention"])

    def test_handoff_and_display_controls(self):
        (self.root / "acp").mkdir()
        secret = "ghp_" + "X" * 24
        self.write("roster.json", {
            "worker": {"transport": "acp", "goalFile": str(self.root / "work.json")},
            "marks": {"transport": "acp", "goal": "a" + "\u0301" * 5000},
        })
        for name in ("worker", "marks"):
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.write("work.json", {"goal": "Review " + secret, "nextAction": "Replace password=Sample1!"})
        for args in ([], ["--full"], ["--json"]):
            result = self.view(*args).stdout
            self.assertNotIn(secret, result)
            self.assertNotIn("Sample1!", result)
            self.assertIn("[redacted]", result)
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertTrue(rows["worker"]["live"])
        self.assertFalse(rows["worker"]["attention"])
        self.assertTrue(all(len(line) <= 40 for line in self.view("--width", "40").stdout.splitlines()))

    def test_empty_and_errors(self):
        self.assertEqual(self.view("--json").stdout, "[]\n")
        self.assertEqual(self.view("--width", "0", check=False).returncode, 2)
        (self.root / "roster.json").write_text("{")
        self.assertIn("FAIL cannot read roster", self.view(check=False).stderr)


if __name__ == "__main__":
    unittest.main()
