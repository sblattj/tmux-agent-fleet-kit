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

if __package__:
    from .own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners
else:
    from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners


FLEET = Path(__file__).resolve().parents[1] / "bin/fleet"


class LaneViewTest(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "laneview.*"))  # #913
        temp = tempfile.TemporaryDirectory(prefix="laneview.")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.socket = "lane-view-" + uuid4().hex
        self.env = dict(os.environ, FLEET_STATE=str(self.root), FLEET_TMUX_SOCKET=self.socket)
        guard_own_tmux(self.socket, None, [str(self.root)])  # #913
        for key in ("TMUX", "TMUX_PANE", "FLEET_LIFECYCLE_LOCK", "COLUMNS"):
            self.env.pop(key, None)
        self.addCleanup(kill_own_tmux, self.socket)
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

    def view(self, *args, check=True, timeout=5):
        return subprocess.run(
            [FLEET, "lane-view", *args], env=self.env, check=check,
            capture_output=True, text=True, timeout=timeout,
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

    def test_a_lane_marked_stalled_is_stuck_with_the_reason(self):  # issue #975
        row = {"status": "live", "pane": self.pane("looping")}
        why = "3 compactions in a row with no progress"
        for mark, state in (({"why": why}, "stuck"), (None, "unknown")):
            self.write("roster.json", {"looping": dict(row, stalled=mark)})
            got = json.loads(self.view("--json").stdout)[0]
            self.assertEqual(got["state"], state)
            (self.assertEqual if mark else self.assertNotEqual)(got["reason"], why)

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

    def test_a_live_pane_is_live_without_a_utf8_locale(self):
        self.write("roster.json", {"ROUTE": {"status": "live", "pane": self.pane("ROUTE")}})
        for key in ("LANG", "LC_CTYPE"):
            self.env.pop(key, None)
        for self.env["LC_ALL"] in ("C", "xx_XX.missing"):
            self.assertIs(json.loads(self.view("--json").stdout)[0]["live"], True, self.env["LC_ALL"])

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

    def test_captured_turns_and_unrecognized_busy_text(self):
        # Scrubbed capture-pane screens from Claude 2.1.339 and Codex 0.174.0
        # running the same harmless prompt on isolated tmux servers.
        claude = """2 25 0

 ▐▂███▂█   Claude Code v2.1.339
▝▜██████▀  Opus 5.5
     <scratch>

  Fable 5.2 is here for your longest and toughest coding tasks. It draws down usage
  faster than Opus 5.5. Switch with /model.

❯ List 30 different names for fictional mountains, then stop.

⏺ 1. Mount Veyrath
  2. Stormcrown Peak
  3. The Hollow Spire
  4. Karag Dhun
  5. Mount Elowen
  6. Ashfang
  7. The Widow's Tooth






                                         Fast mode is now available · /fast to turn on
────────────────────────────────────────────────────────────────────────────────────────
❯ 
────────────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ bypass permissions on (shift+tab to cycle) · esc to interrupt · ← for agents
"""
        codex = """2 19 0

  >_ OpenAI Codex (v0.174.0)
     <scratch>

  To get started, describe a task or try one of these commands:

  /init - create an AGENTS.md file with instructions for Codex
  /status - show current session configuration
  /permissions - choose what Codex is allowed to do
  /model - choose what model and reasoning effort to use
  /review - review any changes and find issues


› List 30 different names for fictional mountains, then stop.


• Working (0s • esc to interrupt)


› Ask Codex to do anything

  GPT-6.2-Sol medium · Standard · Context 100% left · <scratch>
  ← for agents · ? for shortcuts
"""
        empty = "2 0 0\n› \033[2mAsk Codex to do anything\033[0m\n"
        screens = {
            "claude": ("claude", claude, "working"),
            "codex": ("codex", codex, "working"),
            "older": ("codex", "2 12 0\n" + next(line for line in codex.splitlines() if "• Working" in line) + "\n"
                      + "\n".join(f"line {i}" for i in range(11)) + "\n" + empty.split("\n", 1)[1], "working"),
            "footer": ("codex", empty + "⏵⏵ bypass permissions on · esc to interrupt\n", "unknown"),
            "quoted": ("codex", "2 2 0\n⏺ Fixed the esc to interrupt check\n\n"
                       + empty.split("\n", 1)[1], "unknown"),
            "goal": ("codex", "2 2 0\nPursuing goal\n\n" + empty.split("\n", 1)[1], "unknown"),
            "idle": ("codex", empty, "idle"),
        }
        snapshot, roster, expected = [], {}, {}
        for i, (name, (cli, screen, state)) in enumerate(screens.items(), 1):
            (self.root / str(i)).write_text(screen)
            snapshot.append(f"%{i}\t0\t1\t1\tbash {self.root}/launch/{name}.sh\n")
            roster[name] = {"pane": f"%{i}", "cli": cli}
            expected[name] = state
        (self.root / "snapshot").write_text("".join(snapshot))
        fake = self.root / "tmux"
        fake.write_text("""#!/bin/sh
case "$*" in
    *list-panes*) cat "$FLEET_STATE/snapshot";;
    *capture-pane*) for arg do :; done; cat "$FLEET_STATE/${arg#%}";;
esac
""")
        fake.chmod(0o755)
        self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
        self.write("roster.json", roster)
        self.assertEqual({row["name"]: row["state"] for row in json.loads(self.view("--json").stdout)},
                         expected)

    def test_claude_spinner_without_the_interrupt_words(self):
        # issue #990: with a status line Claude leaves "esc to interrupt" out, and the spinner row is all there is.
        box = "\n\n" + "─" * 60 + "\n❯ \n" + "─" * 60 + "\n  ~/code/kit on main\n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
        screens = {"spin": ("✻ Thinking… (12s · ↓ 1.2k tokens)", "working"), "done": ("✻ Baked for 7m 12s", "idle"),
                   "indented": ("  · read the rest…", "idle"), "quoted": ('⏺ It said "esc to interrupt".', "unknown")}
        snapshot = ""
        for i, (name, (row, _)) in enumerate(screens.items(), 1):
            (self.root / str(i)).write_text("2 3 0\n" + row + box)
            snapshot += f"%{i}\t0\t1\t1\tbash {self.root}/launch/{name}.sh\n"
        (self.root / "snapshot").write_text(snapshot)
        fake = self.root / "tmux"
        fake.write_text("""#!/bin/sh
case "$*" in
    *list-panes*) cat "$FLEET_STATE/snapshot";;
    *capture-pane*) for arg do :; done; cat "$FLEET_STATE/${arg#%}";;
esac
""")
        fake.chmod(0o755)
        self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
        self.write("roster.json", {name: {"pane": f"%{i}", "cli": "claude"} for i, name in enumerate(screens, 1)})
        self.assertEqual({r["name"]: r["state"] for r in json.loads(self.view("--json").stdout)},
                         {name: want for name, (_, want) in screens.items()})

    def test_bad_wait_and_handoff_rows_are_isolated(self):
        self.acp_roster({"ROUTE": {}, "worker": {"goalFile": str(self.root / "work.json")}, "crash": {}})
        self.write("acp/worker.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.write("acp/crash.handoff.json", {"state": "tui", "pid": 2**40})
        self.write("work.json", {"goal": "Review work"})
        self.write("goal-wait/worker.json", {
            "lane": "worker", "goal": str(self.root / "work.json"), "goalMtime": 10**400,
        })
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertEqual(set(rows), {"ROUTE", "worker"})
        self.assertEqual(rows["worker"]["reason"], "record unreadable")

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

    def test_acp_refusal_distinguishes_a_crash_from_a_jammed_host(self):
        self.acp_roster({"OUTBOX": {}, "worker": {}})
        with tempfile.TemporaryDirectory(dir="/tmp") as sockdir:
            address = Path(sockdir) / "status.sock"
            for name in ("OUTBOX", "worker"):
                (self.root / "acp" / (name + ".sock")).symlink_to(address)
                self.write(f"acp/{name}.status.json", {"hostPid": os.getpid()})
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(address))
            rows = json.loads(self.view("--json").stdout)
            self.assertEqual([row["state"] for row in rows], ["unknown", "unknown"])
            self.assertFalse(rows[0]["attention"])

            with subprocess.Popen(["sleep", "30"]) as gone:
                gone.terminate()
                gone.wait(timeout=2)
                for name in ("OUTBOX", "worker"):
                    self.write(f"acp/{name}.status.json", {"hostPid": gone.pid})
            rows = json.loads(self.view("--json").stdout)
            self.assertEqual([(row["name"], row["state"], row["attention"]) for row in rows],
                             [("OUTBOX", "stuck", True)])

    def test_refusing_acp_checks_status_and_process_identity(self):
        self.acp_roster({name: {} for name in ("OUTBOX", "ROUTE")})
        with tempfile.TemporaryDirectory(dir="/tmp") as sockdir:
            address = Path(sockdir) / "status.sock"
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(address))
            for name in ("OUTBOX", "ROUTE"):
                (self.root / "acp" / (name + ".sock")).symlink_to(address)
            rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
            self.assertTrue(all(row["attention"] for row in rows.values()))

            (self.root / "acp/OUTBOX.status.json").write_text("{")
            self.write("acp/ROUTE.status.json", {"hostPid": os.getpid(), "startedAt": time.time() - 86400})
            rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
            self.assertTrue(all(row["attention"] for row in rows.values()))

            self.write("acp/ROUTE.status.json", {
                "hostPid": os.getpid(), "startedAt": time.time(),
            })
            rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
            self.assertEqual(rows["ROUTE"]["state"], "unknown")
            self.assertFalse(rows["ROUTE"]["attention"])

            fake_ps = self.root / "ps"
            fake_ps.write_text("#!/bin/sh\nexit 1\n")
            fake_ps.chmod(0o755)
            self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
            rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
            self.assertEqual(rows["ROUTE"]["state"], "unknown")
            self.assertTrue(rows["OUTBOX"]["attention"])

    def test_reused_handoff_pid_does_not_hide_attention(self):
        self.acp_roster({"OUTBOX": {}})
        self.write("acp/OUTBOX.handoff.json", {
            "state": "tui", "pid": os.getpid(), "at": "2000-01-01T00:00:00Z",
        })
        self.assertTrue(json.loads(self.view("--json").stdout)[0]["attention"])

    def test_handoff_process_matches_across_small_clock_step(self):
        self.acp_roster({"OUTBOX": {}, "ROUTE": {}})
        self.write("acp/OUTBOX.handoff.json", {"state": "tui", "pid": os.getpid(), "at": "2000-01-01T00:00:00Z"})
        self.write("acp/ROUTE.handoff.json", {"state": "tui", "pid": os.getpid(), "at": "1999-12-31T23:59:59Z"})
        fake_ps = self.root / "ps"
        fake_ps.write_text("#!/bin/sh\nprintf '%s\\n' 'Sat Jan 1 00:00:02 2000'\n")
        fake_ps.chmod(0o755)
        self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
        rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
        self.assertTrue(rows["OUTBOX"]["live"])
        self.assertFalse(rows["OUTBOX"]["attention"])
        self.assertTrue(rows["ROUTE"]["attention"])

    def test_future_handoffs_with_live_matching_pids_stay_alive(self):
        self.acp_roster({"OUTBOX": {}, "ROUTE": {}})
        future = time.time() + 86400
        for name, state in (("OUTBOX", "tui"), ("ROUTE", "reopening")):
            self.write(f"acp/{name}.handoff.json", {
                "state": state, "pid": os.getpid(),
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            })
            os.utime(self.root / f"acp/{name}.handoff.json", (future, future))
        rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
        self.assertEqual(rows["OUTBOX"]["state"], "unknown")
        self.assertEqual(rows["ROUTE"]["state"], "starting")
        self.assertTrue(all(row["live"] and not row["attention"] for row in rows.values()))

    def test_dead_desks_keep_attention_with_unreadable_details(self):
        route = self.pane("ROUTE")
        worker = self.pane("worker")
        self.tmux("kill-pane", "-t", route)
        goal = self.root / "broken.json"
        goal.write_text("{")
        handoff = self.root / "acp/OUTBOX.handoff.json"
        self.acp_roster({"OUTBOX": {}})
        handoff.write_text("[")
        roster = json.loads((self.root / "roster.json").read_text())
        roster.update(ROUTE={"pane": route, "goalFile": str(goal)}, worker={"pane": worker})
        self.write("roster.json", roster)
        self.write("goal-wait/OUTBOX.json", {"lane": "OUTBOX", "goal": str(self.root / "deleted")})
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        for name in ("ROUTE", "OUTBOX"):
            self.assertTrue(rows[name]["attention"])
            self.assertFalse(rows[name]["live"])
            self.assertIn("record unreadable", rows[name]["reason"])
        self.assertIs(rows["worker"]["live"], True)

    def test_future_handoff_does_not_hide_attention(self):
        self.acp_roster({"ROUTE": {}, "OUTBOX": {}})
        for name in ("ROUTE", "OUTBOX"):
            self.write(f"acp/{name}.handoff.json", {"state": "starting"})
        path = self.root / "acp/OUTBOX.handoff.json"
        future = time.time() + 86400
        os.utime(path, (future, future))
        rows = {r["name"]: r for r in json.loads(self.view("--json").stdout)}
        self.assertTrue(rows["OUTBOX"]["attention"])
        self.assertEqual(rows["ROUTE"]["state"], "starting")

    def test_secret_forms_and_ordinary_text(self):
        cases = [
            ("Use DB_PASSWORD=fixturepass now", "Use DB_PASSWORD=[redacted] now"),
            ("GITHUB_TOKEN=abc654fixture", "GITHUB_TOKEN=[redacted]"),
            ("client_secret=clientfixture", "client_secret=[redacted]"),
            ('{"password": "fixture!"}', '{"password": "[redacted]"}'),
            ("Run --password shellfixture1 now", "Run --password [redacted] now"),
            ("--password shellfixture", "--password [redacted]"),
            ("https://bob:urlfixture@host/x", "https://bob:[redacted]@host/x"),
            ("redis://:urlfixture@host", "redis://:[redacted]@host"),
            ("Authorization: Bearer bearerfixture", "Authorization: Bearer [redacted]"),
            ("Authorization: Basic fixture", "Authorization: Basic [redacted]"),
            ("Bearer xy1/fixture==", "Bearer [redacted]"),
            ("glpat-fixture-token-abcde", "[redacted]"),
            ("npm_" + "g" * 24, "[redacted]"),
            ("sk_live_" + "g" * 24, "[redacted]"),
            ("AWS_SECRET_ACCESS_KEY=fixture/++&.#%", "AWS_SECRET_ACCESS_KEY=[redacted]"),
            ("SECRET_KEY=fixture", "SECRET_KEY=[redacted]"),
            ("PRIVATE_KEY=fixture", "PRIVATE_KEY=[redacted]"),
            ("PGPASSWORD=fixture", "PGPASSWORD=[redacted]"),
            ("DB_PASS=fixture", "DB_PASS=[redacted]"),
            ("DB_PASSWORD: canary99", "DB_PASSWORD: [redacted]"),
            ("password: canaryword", "password: [redacted]"),
            ('{"accessToken": "fixture"}', '{"accessToken": "[redacted]"}'),
            ('{"secretKey": "fixture"}', '{"secretKey": "[redacted]"}'),
            ("curl -u bob:pass https://host", "curl -u bob:[redacted] https://host"),
            ("The password is fixture1! today", "The password is [redacted] today"),
            ("api key fixture1& now", "api key [redacted] now"),
            ("code 123456 expires", "code [redacted] expires"),
            ("1234 PIN required", "[redacted] PIN required"),
            ("OTP: 12345678", "OTP: [redacted]"),
        ]
        assignments = [
            ("password=hunter", "password=[redacted]"),
            ("PASSWORD=hunter", "PASSWORD=[redacted]"),
            ("TOKEN=word", "TOKEN=[redacted]"),
            ("--password=word", "--password=[redacted]"),
            ("--token=word", "--token=[redacted]"),
            ("DB_PASSWORD = word", "DB_PASSWORD = [redacted]"),
            ("password={canary99}", "password=[redacted]"),
            ("DB_PASSWORD={canary99}", "DB_PASSWORD=[redacted]"),
            ('password="{canary99"', 'password="[redacted]"'),
            ('password=ab"cd99', "password=[redacted]"),
            ("password=p4ss{w}ord9", "password=[redacted]"),
            ("https://h/password=canary99", "https://h/password=[redacted]"),
            ("note:password=canary", "note:password=[redacted]"),
            ("at@password=canary", "at@password=[redacted]"),
            ("?password=canary", "?password=[redacted]"),
            ('password="canary word"', 'password="[redacted]"'),
            ("https://u:abc@def@host/x", "https://u:[redacted]@host/x"),
            ("https://u:ab?cd99@host/x", "https://u:[redacted]@host/x"),
            ("https://u:ab#cd99@host/x", "https://u:[redacted]@host/x"),
            ("https://u:ab@cd?ef#gh99@host/x", "https://u:[redacted]@host/x"),
            ("https://u:abcd@host?to=me@x.com", "https://u:[redacted]@host?to=me@x.com"),
        ]
        for task, expected in assignments:
            cases.extend(((task, expected), (task + " then run", expected + " then run")))
        cases.extend((
            ("Reset password = link flow", "Reset password = [redacted] flow"),
            ("Support next_token= paging", "Support next_token= [redacted]"),
        ))
        cases.extend((
            ("wmic /user:a /password:Hunter2!", "wmic /user:a /password:[redacted]"),
            ("net use /password:Hunter2!", "net use /password:[redacted]"),
            ("db:password: s3cret!9", "db:password: [redacted]"),
            ("user:password Hunter2!", "user:password [redacted]"),
            ("$env:API_TOKEN: abc123x9", "$env:API_TOKEN: [redacted]"),
            ("env:API_KEY: sk_x1y2z3w4", "env:API_KEY: [redacted]"),
            ("a/DB_PASSWORD: hunter2!", "a/DB_PASSWORD: [redacted]"),
            ("?token: abc123xyz9", "?token: [redacted]"),
            ('-H "Authorization:token 0123abcd4567"', '-H "Authorization:token [redacted]"'),
            ('/password "Secret123!"', '/password "[redacted]"'),
            ("Deploy with /password:Hunter2! and verify", "Deploy with /password:[redacted] and verify"),
        ))
        ordinary = [
            "Fix token: refresh on 401", "Secret: rotation docs",
            "Document API key: where it lives", "Document the --password option",
            "Add --token flag to the CLI", "Remove --api-key support",
            "Fix Bearer authentication.", "Use --password",
            "Use --password --verbose", "Document code 2026-12-07 parsing",
            "https://h:8080?to=me@x.com", "https://h:8080#to=me@x.com",
            "The password is wrong", "reset the password yesterday?",
            'a passphrase is "several plain words"', "Call 555-555-0142 on 2026-12-07 about $1234",
        ]
        cases.extend((task, task) for task in ordinary)
        for i, (task, _) in enumerate(cases):
            self.write(f"case-{i}.json", {"goal": task, "nextAction": task})
        self.acp_roster({
            f"case-{i}": {"goalFile": str(self.root / f"case-{i}.json")}
            for i in range(len(cases))
        })
        for i in range(len(cases)):
            self.write(f"acp/case-{i}.handoff.json", {"state": "tui", "pid": os.getpid()})
        rows = {row["name"]: row for row in json.loads(self.view("--json").stdout)}
        human = [self.view(*args).stdout for args in (["--full"], ["--width", "180"])]
        for i, (task, expected) in enumerate(cases):
            with self.subTest(task=task):
                self.assertEqual(rows[f"case-{i}"]["task"], expected)
                self.assertEqual(rows[f"case-{i}"]["nextAction"], expected)
                for rendered in human:
                    self.assertIn(expected, rendered)
                    if task != expected:
                        self.assertNotIn(task, rendered)

    def test_long_hyphenated_title_has_bounded_cost(self):
        roster = {f"lane-{i}": {"goal": "Review title"} for i in range(24)}
        self.acp_roster(roster)
        for name in roster:
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        start = time.monotonic()
        self.view("--json")
        control = time.monotonic() - start
        roster["lane-0"]["goal"] = "Title " + "a-" * 30000
        self.acp_roster(roster)
        start = time.monotonic()
        try:
            rows = json.loads(self.view("--json").stdout)
        except subprocess.TimeoutExpired:
            self.fail("60 KB title exceeded the five-second command bound")
        self.assertEqual(len(rows), 24)
        self.assertLess(time.monotonic() - start, control + 1)

    def test_ascii_terminal_uses_plain_arrow(self):
        self.acp_roster({"worker": {"goalFile": str(self.root / "work.json")}})
        self.write("acp/worker.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.write("work.json", {"goal": "Review", "nextAction": "publish"})
        self.env["PYTHONIOENCODING"] = "ascii"
        result = self.view(check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Review -> publish", result.stdout)

    def test_lane_names_are_preserved_in_all_views(self):
        names = ("npm_publish_fix", "sk-loading-fix", "4610-code-review")
        self.acp_roster({name: {"goal": "Review"} for name in names})
        for name in names:
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.assertEqual({row["name"] for row in json.loads(self.view("--json").stdout)}, set(names))
        for args in ([], ["--full"]):
            output = self.view(*args).stdout
            for name in names:
                self.assertIn(name, output)

    def test_ascii_full_view_replaces_unprintable_characters(self):
        self.acp_roster({"a": {"goal": "Review 界"}, "b": {"goal": "Another task"}})
        for name in ("a", "b"):
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.env["PYTHONIOENCODING"] = "ascii"
        result = self.view("--full", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Review ?", result.stdout)
        self.assertIn("Another task", result.stdout)

    def test_goal_launch_condition_reads_a_bounded_prefix(self):
        names = ("long", "control")
        self.acp_roster({name: {"mode": "goal"} for name in names})
        for name in names:
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        self.write("work.json", {"goal": "Resolved a short launch condition"})
        condition = f'Read {self.root / "work.json"}'
        (self.root / "launch/control.txt").write_text(condition)
        (self.root / "launch/long.txt").write_text("x" * (8 * 1024) + "\n" + condition)
        rows = {row["name"]: row for row in json.loads(self.view("--json", timeout=15).stdout)}
        self.assertEqual(rows["control"]["task"], "Resolved a short launch condition")
        self.assertEqual(rows["long"]["task"], "Task unavailable")

    def test_hung_snapshot_has_a_short_deadline(self):
        fake = self.root / "tmux"
        fake.write_text('#!/bin/sh\ncase "$*" in *list-panes*) exec sleep 30;; esac\n')
        fake.chmod(0o755)
        self.env["PATH"] = f'{self.root}:{self.env["PATH"]}'
        self.write("roster.json", {"ROUTE": {"pane": "%2"}})
        started = time.monotonic()
        try:
            row = json.loads(self.view("--json").stdout)[0]
        except subprocess.TimeoutExpired:
            self.fail("list-panes exceeded the five-second command bound")
        self.assertLess(time.monotonic() - started, 4.5)
        self.assertEqual(row["state"], "unknown")
        self.assertFalse(row["attention"])

    def test_prompt_fallback_is_bounded_masked_and_not_a_symlink(self):
        self.acp_roster({name: {"mode": "prompt"} for name in ("long", "split", "link")})
        for name in ("long", "split", "link"):
            self.write(f"acp/{name}.handoff.json", {"state": "tui", "pid": os.getpid()})
        outside = self.root / "outside"
        outside.write_text("Outside content")
        (self.root / "launch/link.txt").symlink_to(outside)
        (self.root / "launch/long.txt").write_text("Review " + "x" * 6000 + " tail\nAnother line")
        (self.root / "launch/split.txt").write_text("Review ghp_" + "X" * 40 + "x" * 8192)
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
