"""Exercise the public CLI against an isolated roster and real tmux panes."""

import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import tempfile
from threading import Thread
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

    def pane(self, name):
        script = self.root / "launch" / (name + ".sh")
        script.write_text("exec sleep 90\n")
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
        title = "Review " + "界" * 30 + "\nfor changes"
        hold = {"id": "R1", "status": "open", "question": "Publish go"}
        self.write("worker.json", {"goal": {"title": title}, "done": [{}], "openCalls": [hold]})
        self.write("goal-wait/worker.json", {"lane": "worker", "goal": str(goal.absolute()), "calls": ["R1"]})
        unreachable = self.root / "never-read"
        os.mkfifo(unreachable)
        roster = {f"parked-{i}": {"status": "parked", "goalFile": str(unreachable), "pane": worker}
                  for i in range(600)}
        roster.update({
            "worker": {"status": "live", "pane": worker, "goalFile": str(goal), "cli": "codex"},
            "ROUTE": {"status": "live", "pane": route},
            "OUTBOX": {"status": "live", "pane": standby},
            "standby": {"status": "live", "pane": standby},
            "stale": {"status": "live", "pane": worker, "goalFile": str(unreachable)},
        })
        self.write("roster.json", roster)
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        raw = self.view("--json").stdout
        rows = {r["name"]: r for r in json.loads(raw)}
        self.assertEqual(set(rows), {"worker", "ROUTE", "OUTBOX", "standby"})
        self.assertEqual(rows["ROUTE"]["state"], "working")
        self.assertEqual(rows["standby"]["task"], "Task unavailable")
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
        self.assertTrue(any("worker waiting" in line and "R1 Publish go" in line for line in compact))
        self.assertIn(title.replace("\n", " "), self.view("--full").stdout)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(self.view("--json").stdout, raw)

        hold["status"] = "answered"
        self.write("worker.json", {"goal": title, "done": [{}], "openCalls": [hold]})
        self.tmux("kill-pane", "-t", route)
        roster["OUTBOX"]["status"] = "parked"
        self.write("roster.json", roster)
        control = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(control["worker"]["state"], "working")
        self.assertEqual(control["worker"]["openCalls"], 0)
        self.assertTrue(control["ROUTE"]["attention"])
        self.assertEqual(control["ROUTE"]["reason"], "pane exited or missing")
        self.assertNotIn("OUTBOX", control)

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

    def test_empty_and_errors(self):
        self.assertEqual(self.view("--json").stdout, "[]\n")
        self.assertEqual(self.view("--width", "0", check=False).returncode, 2)
        (self.root / "roster.json").write_text("{")
        self.assertIn("FAIL cannot read roster", self.view(check=False).stderr)


if __name__ == "__main__":
    unittest.main()
