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
        wide = self.view("--width", "80").stdout
        self.assertRegex(wide, r"worker waiting +Review .*Read PR.*R1 Publish go")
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

    def acp_roster(self, rows):
        (self.root / "acp").mkdir(exist_ok=True)
        self.write("roster.json", {
            name: {"transport": "acp", **row} for name, row in rows.items()
        })

    def test_busy_indicator_precedes_empty_prompt(self):
        fake = self.root / "tmux"
        fake.write_text("""#!/bin/sh
case "$*" in
*"list-panes"*)
    printf '%%1\t0\t1\t1\tbash %s/launch/active.sh\n' "$FLEET_STATE"
    printf '%%2\t0\t1\t1\tbash %s/launch/idle.sh\n' "$FLEET_STATE"
    printf '%%3\t0\t1\t1\tbash %s/launch/other.sh\n' "$FLEET_STATE"
    printf '%%4\t0\t1\t1\tbash %s/launch/draft.sh\n' "$FLEET_STATE"
    ;;
*%1*) printf '2 2 0\n  Working (esc to interrupt)\n\n› \033[2mAsk Codex to do anything\033[0m\n' ;;
*%2*|*%3*) printf '2 0 0\n› \033[2mAsk Codex to do anything\033[0m\n' ;;
*%4*) printf '12 2 0\nUser quoted "esc to interrupt"\n\n› Write this\n' ;;
esac
""")
        fake.chmod(0o755)
        self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
        self.write("roster.json", {
            name: {"pane": f"%{i}", "cli": cli}
            for i, (name, cli) in enumerate(
                [("active", "codex"), ("idle", "codex"), ("other", "kiro"), ("draft", "claude")], 1
            )
        })
        rows = {r["name"]: r["state"] for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(rows, {"active": "working", "idle": "idle", "other": "unknown", "draft": "unknown"})

    def test_bad_wait_and_handoff_rows_are_isolated(self):
        self.acp_roster({"ROUTE": {}, "worker": {"goalFile": str(self.root / "work.json")}, "crash": {}})
        self.write("acp/worker.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.write("acp/crash.handoff.json", {"state": "tui", "pid": 2**40})
        self.write("work.json", {"goal": "Review work"})
        self.write("goal-wait/worker.json", {
            "lane": "worker", "goal": str(self.root / "work.json"), "goalMtime": 10**400,
        })
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(set(rows), {"ROUTE", "worker", "crash"})
        for name in ("worker", "crash"):
            self.assertEqual(rows[name]["reason"], "record unreadable")

    def test_bad_side_rows_preserve_other_runs_and_never_read_a_fifo(self):
        self.acp_roster({"worker": {}})
        self.write("acp/worker.handoff.json", {"state": "tui", "pid": os.getpid()})
        fifo = self.root / "side-result"
        os.mkfifo(fifo)
        valid = {"id": "S2", "parent": "worker", "host": "codex"}
        self.write("result.json", {"tokens": {"in": 20, "out": 22}})
        side_rows = [
            [], "bad", dict(valid, parent=[]), dict(valid, id="S1", startedAt=10**400),
            dict(valid, id="S3", tokensIn=10**400, tokensOut=0),
            dict(valid, result=str(fifo)), dict(valid, id="S4", result=str(self.root / "result.json")),
        ]
        (self.root / "sides.jsonl").write_text("\n".join(map(json.dumps, side_rows)) + "\n")
        full = self.view("--full").stdout
        self.assertIn("-> S2 codex ?m ? tok", full)
        self.assertIn("-> S4 codex ?m 42 tok", full)
        self.assertNotIn("-> S1", full)
        self.assertNotIn("-> S3", full)

    def test_handoff_transitions_do_not_mark_desks_stuck(self):
        self.acp_roster({"ROUTE": {}, "OUTBOX": {}, "idle": {}})
        self.write("acp/ROUTE.handoff.json", {"state": "starting", "pid": None})
        self.write("acp/OUTBOX.handoff.json", {"state": "reopening", "pid": os.getpid()})
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(set(rows), {"ROUTE", "OUTBOX"})
        for row in rows.values():
            self.assertEqual(row["state"], "starting")
            self.assertFalse(row["attention"])
        self.write("acp/OUTBOX.handoff.json", {"state": "failed", "pid": os.getpid()})
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertTrue(rows["OUTBOX"]["attention"])

    def test_acp_probe_has_a_total_deadline(self):
        self.acp_roster({"OUTBOX": {}})
        with tempfile.TemporaryDirectory(dir="/tmp") as sockdir:
            address = Path(sockdir) / "status.sock"
            (self.root / "acp" / "OUTBOX.sock").symlink_to(address)
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(address))
                server.listen()
                server.settimeout(5)
                done = Event()

                def drip():
                    with server.accept()[0] as client:
                        client.recv(1024)
                        while not done.wait(0.04):
                            try:
                                client.sendall(b" ")
                            except OSError:
                                break

                responder = Thread(target=drip, daemon=True)
                responder.start()
                try:
                    start = time.monotonic()
                    row = json.loads(self.view("--json").stdout)[0]
                    self.assertLess(time.monotonic() - start, 2)
                finally:
                    done.set()
                    responder.join(timeout=5)
                self.assertEqual(row["state"], "unknown")
                self.assertFalse(row["attention"])

    def test_acp_refusal_is_inconclusive_while_socket_still_exists(self):
        self.acp_roster({"OUTBOX": {}})
        with tempfile.TemporaryDirectory(dir="/tmp") as sockdir:
            address = Path(sockdir) / "status.sock"
            (self.root / "acp" / "OUTBOX.sock").symlink_to(address)
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(address))
            # An extant, refusing socket is also what a full listen queue can show.
            row = json.loads(self.view("--json").stdout)[0]
            self.assertEqual(row["state"], "unknown")
            self.assertFalse(row["attention"])
            address.unlink()
            self.assertTrue(json.loads(self.view("--json").stdout)[0]["attention"])

    def test_secret_forms_and_ordinary_text(self):
        secrets = [
            ("DB_PASSWORD=fixturepass", "fixturepass"), ("GITHUB_TOKEN=abc654fixture", "abc654fixture"),
            ("client_secret=clientfixture", "clientfixture"), ('{"password": "json fixture!"}', "json fixture!"),
            ("--password shellfixture", "shellfixture"), ("https://bob:urlfixture@host/x", "urlfixture"),
            ("Authorization: Bearer bearerfixture", "bearerfixture"),
            ("glpat-fixture-token-abcde", "glpat-fixture-token-abcde"),
        ]
        ordinary = ["Fix token: refresh on 401", "Secret: rotation docs",
                    "Reset password = link flow", "Document API key: where it lives"]
        tasks = [task for task, _ in secrets] + ordinary
        self.acp_roster({f"lane-{i}": {"goal": task} for i, task in enumerate(tasks)})
        for i in range(len(tasks)):
            self.write(f"acp/lane-{i}.handoff.json", {"state": "tui", "pid": os.getpid()})
        for args in ([], ["--full"], ["--json"]):
            result = self.view(*args).stdout
            for _, secret in secrets:
                self.assertNotIn(secret, result)
            for task in ordinary:
                self.assertIn(task, result)

    def test_prompt_fallback_is_bounded_masked_and_not_a_symlink(self):
        self.acp_roster({name: {"mode": "prompt"} for name in ("long", "split", "link")})
        for name in ("long", "split", "link"):
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        outside = self.root / "outside"
        outside.write_text("Outside content")
        (self.root / "launch/link.txt").symlink_to(outside)
        (self.root / "launch/long.txt").write_text("Review " + "x" * 6000 + " tail\nAnother line")
        (self.root / "launch/split.txt").write_text("x" * 8179 + " ghp_" + "X" * 40)
        for args in (["--full"], ["--json"]):
            output = self.view(*args).stdout
            self.assertIn("Review", output)
            self.assertNotIn(" tail", output)
            self.assertNotIn("Another line", output)
            self.assertNotIn("Outside content", output)
            self.assertNotIn("ghp_XXXXXXXX", output)
            self.assertIn("[redacted]", output)
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertLessEqual(len(rows["long"]["task"]), 160)
        self.assertEqual(rows["link"]["task"], "Task unavailable")

    def test_empty_and_errors(self):
        self.assertEqual(self.view("--json").stdout, "[]\n")
        self.assertEqual(self.view("--width", "0", check=False).returncode, 2)
        (self.root / "roster.json").write_text("{")
        self.assertIn("FAIL cannot read roster", self.view(check=False).stderr)


if __name__ == "__main__":
    unittest.main()
