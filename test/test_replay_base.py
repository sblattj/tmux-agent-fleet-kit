"""Replay events that cross two parts of the fleet, with a restart on the way: each one arrives exactly once.

The parts have their own tests. ReplayPollToQueue follows a PR event through the poller, the owner lane's wake, its call
and DECIDE's quiet queue, for lanes on Claude Code, Kiro and OpenCode. ReplayCallBesideClaims sends a live call and
account claims over one relay. Both use the real fleet commands on temporary state; the panes, the OpenCode server, the
PR host and INBOX's on/off switch are stand-ins.
Run: python3 -m unittest test/test_replay_base.py
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
for folder in ("", "lib", "test"):
    sys.path.insert(0, str(ROOT / folder))


def _load(name):
    spec = importlib.util.spec_from_file_location("replay_" + name, str(ROOT / "test" / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = _load("test_pr_poller")
M = _load("test_mesh")
A = _load("test_fleet_accounts")
BoundedCase = A.BoundedCase
LANE, OTHER = "test-poll-a", "test-poll-b"


class ReplayPollToQueue(BoundedCase):
    def setUp(self):
        # The poller tests' box, used as a fixture: its own tests don't run here.
        self.box = P.PollerCLI("once")
        self.addCleanup(self.box.doCleanups)  # first, so a setup that fails halfway is cleaned up too
        self.box.setUp()
        self.state = self.box.state
        self.tmux = self.state / "tmux"
        self.tmux.write_text(M.FAKE_TMUX)
        self.tmux.chmod(0o755)
        for key in [k for k in self.box.env if k.startswith(("FLEET_", "TMUX")) and k not in (
                "FLEET_STATE", "FLEET_ROLE", "FLEET_GOAL_REARM_SPAWN", "FLEET_CODEX_BIN", "FLEET_BIN",
                "FLEET_PR_SWEEP_GAP_SEC")]:
            del self.box.env[key]
        self.box.env.update(FLEET_TMUX_SOCKET="replay-none", FLEET_WAKE_SPAWN="0")
        self.server = P.ThreadingServer(("127.0.0.1", 0), M.Recorder)
        self.server.posts = []
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def lane(self, cli, up):
        """The owner lane's roster row. A lane that isn't up yet has no pane or port to wake it through."""
        rows = self.box.get("roster.json")
        row = {"name": LANE, "cli": cli, "status": "live", "mode": "goal", "session_id": "s-owner"}
        if up:
            row.update({"port": self.server.server_port} if cli == "opencode" else {"pane": "%3"})
        rows[LANE] = row
        rows["DECIDE"] = {"name": "DECIDE", "cli": "codex", "status": "live", "mode": "desk", "session_id": "desk"}
        self.box.put("roster.json", rows)

    def wakes(self, cli):
        if cli == "opencode":
            return len(self.server.posts)
        log = Path(str(self.tmux) + ".argv")
        return sum("Enter" in call for call in M.keys(str(self.tmux))) if log.exists() else 0

    def fleet(self, *argv, name, role):
        p = subprocess.run([str(P.FLEET), "decisions", *argv], text=True, capture_output=True, timeout=30,
                           env=dict(self.box.env, FLEET_NAME=name, FLEET_ROLE=role))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def shown(self):
        return re.findall(r"^(Q\d+)(?:\s|$)", self.fleet("queue", name="DECIDE", role="decide"), re.M)

    def texts(self, lane, prefix):
        return [m["text"] for m in self.box.inbox(lane) if m["text"].startswith(prefix)]

    def read_inbox(self):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "peer_inbox", "arguments": {}}}
        p = subprocess.run([sys.executable, str(ROOT / "lib" / "fleet_mesh.py"), "serve"], text=True, timeout=30,
                           env=dict(self.box.env, FLEET_NAME=LANE, FLEET_ROLE="worker"),
                           input=json.dumps(call) + "\n", capture_output=True)
        return json.loads(p.stdout)["result"]["content"][0]["text"]

    def event_while_down(self, cli):
        """The PR's checks fail while its lane can't be woken. Returns the snapshots of that moment."""
        quiet = [P.snapshot(P.SECOND), P.snapshot(P.THIRD)]
        red = P.snapshot(P.FIRST, build="failing")
        self.lane(cli, up=False)
        self.box.once(P.snapshot(P.FIRST), *quiet)
        self.assertEqual(self.box.once(red, *quiet)["sent"], 0)
        self.assertEqual(self.wakes(cli), 0)
        return red, quiet

    def already_read(self, cli):
        red, quiet = self.event_while_down(cli)
        self.assertIn("PR-LOOP WAKE " + P.FIRST, self.read_inbox())
        self.lane(cli, up=True)
        for _ in range(2):
            self.box.once(red, *quiet)
        self.assertEqual(self.wakes(cli), 0)
        self.assertEqual(len(self.texts(LANE, "PR-LOOP WAKE " + P.FIRST)), 1)

    def replay(self, cli):
        red, quiet = self.event_while_down(cli)

        self.lane(cli, up=True)  # the lane is back; the next pass is a new process
        self.assertEqual(self.box.once(red, *quiet)["sent"], 1)
        self.assertEqual(self.box.once(red, *quiet)["sent"], 0)
        self.assertEqual(self.wakes(cli), 1)
        self.assertEqual(len(self.texts(LANE, "PR-LOOP WAKE " + P.FIRST)), 1)
        self.assertEqual(self.texts(OTHER, "PR-LOOP WAKE"), [])

        self.assertEqual(self.shown(), [])
        asked = self.fleet("ask", "Post the fix note on %s?" % P.FIRST, "--options", "post it,hold",
                           name=LANE, role="worker")
        cid = re.search(r"Q\d+", asked).group(0)
        self.assertEqual(self.shown(), [cid])
        (self.state / "decisions-queue.json").unlink()  # the desk lost what it had on screen
        self.assertEqual(self.shown(), [cid])
        self.assertEqual(self.box.once(red, *quiet)["sent"], 0)
        self.assertEqual(self.shown(), [cid])

        self.fleet("pick", cid, "b", name="DECIDE", role="decide")
        self.assertEqual(self.shown(), [])
        self.assertEqual(self.wakes(cli), 2)
        self.assertEqual(self.box.once(red, *quiet)["sent"], 0)
        self.assertEqual(self.wakes(cli), 2)
        answer, = self.texts(LANE, "[answer %s]" % cid)
        self.assertIn("hold", answer)
        self.assertNotIn("post it", answer)
        self.assertEqual(self.texts(OTHER, "[answer"), [])
        self.assertEqual(len(self.texts(LANE, "PR-LOOP WAKE " + P.FIRST)), 1)

    def test_claude_lane(self):
        self.replay("claude")

    def test_kiro_lane(self):
        self.replay("kiro")

    def test_opencode_lane(self):
        self.replay("opencode")

    def test_claude_lane_that_already_read_the_line_is_not_woken(self):
        self.already_read("claude")

    def test_kiro_lane_that_already_read_the_line_is_not_woken(self):
        self.already_read("kiro")

    def test_opencode_lane_that_already_read_the_line_is_not_woken(self):
        self.already_read("opencode")


class ReplayCallBesideClaims(BoundedCase):
    def setUp(self):
        # The account tests' box: a real relay server and one real agent process per fleet.
        self.box = A.AccountClaims("claim")
        self.addCleanup(self.box.doCleanups)  # first, so a setup that fails halfway is cleaned up too
        self.box.setUp()
        self.here, self.there = self.box.a, self.box.b
        for fleet, peer in ((self.here, self.there), (self.there, self.here)):
            self.box.configure(fleet, peer)
            path = Path(fleet.state, "relay.json")
            cfg = json.loads(path.read_text())
            cfg["peers"][peer.name]["allow"] = ["LIVE-INTAKE"]
            path.write_text(json.dumps(cfg))
            Path(fleet.state, "roster.json").write_text(json.dumps({"INBOX": {
                "name": "INBOX", "cli": "codex", "status": "live", "mode": "desk", "session_id": "inbox",
                "pane": "%5"}}))
            switch, codex, tmux = (Path(fleet.bin, name) for name in ("switch", "codex", "tmux"))
            switch.write_text('#!/bin/sh\n[ "$*" = "inbox source-enabled live" ]\n')
            codex.write_text('#!/bin/sh\necho wake >> "$0.log"\n')
            tmux.write_text(M.FAKE_TMUX)
            for stub in (switch, codex, tmux):
                stub.chmod(0o755)
            fleet.env.update(FLEET_BIN=str(switch), FLEET_CODEX_BIN=str(codex),
                             PATH=fleet.bin + os.pathsep + fleet.env["PATH"],
                             FLEET_LIVE_GLOB=str(Path(fleet.state, "no-local-call.jsonl")))
        self.source = Path(self.there.state, "sample-call.jsonl")

    def ingest(self, *lines, ended=False):
        now = time.time()
        rows = [{"meta": {"started": int(now) - 30, "updated": now, "ended": ended, "stale": False}}]
        if self.source.exists():
            rows[0]["meta"]["started"] = json.loads(self.source.read_text().splitlines()[0])["meta"]["started"]
        rows += [{"n": n, "t": n + 1, "who": "them", "name": "Speaker A", "text": t} for n, t in enumerate(lines)]
        self.source.write_text("".join(json.dumps(row) + "\n" for row in rows))
        done = self.there.fleet("watch", "live-nudge", "ingest", str(self.source), "--to", self.here.name)
        return done.stdout.strip()

    def followed(self, cid):
        """What INBOX reads of the call, after one intake pass on each side."""
        for fleet in (self.there, self.here):
            fleet.fleet("watch", "live-nudge", "intake", "--relay-only", "--once")
        if not Path(self.here.state, "live-intake", "calls", cid + ".jsonl").exists():
            return []
        out = self.here.fleet("watch", "live-nudge", "follow", cid, "--once").stdout
        return [json.loads(line)["event"] for line in out.splitlines()]

    def starts(self):
        return [m for m in self.here.inbox("INBOX") if m["text"].startswith("LIVE-CALL start")]

    def test_damaged_claims_do_not_cost_a_call_and_both_arrive_once(self):
        box = self.box
        box.settings(self.here, A.LOCAL)
        box.settings(self.there, A.OTHER)
        box.start(self.here)
        box.start(self.there)
        box.expect(self.here, A.OTHER, "owner", self.there.name)

        sent = box.cache(self.there, self.here, "outgoing.json")
        self.assertTrue(A.wait_for(lambda: "wire" not in json.loads(sent.read_text())
                                   and json.loads(sent.read_text()).get("refused") is False, 30), self.there.log())
        box.stop(self.here)
        checkpoint = box.cache(self.here, self.there, "checkpoint.json")
        kept = checkpoint.read_bytes()
        checkpoint.write_text("damaged")
        held = box.relay.held_for(self.here.name)
        box.settings(self.there, A.OTHER, A.SHARED)
        # The claim that will be refused has to be ahead of the call in the relay's queue.
        self.assertTrue(A.wait_for(lambda: box.relay.held_for(self.here.name) > held, 30), self.there.log())
        cid = self.ingest("First line")
        box.start(self.here)
        self.assertTrue(A.wait_for(lambda: self.followed(cid) == ["start", "line"], 20), self.here.log())
        self.assertEqual(self.followed(cid), ["start", "line"])  # one more pass while the call is open
        self.assertEqual(len(self.starts()), 1)
        self.assertNotEqual(box.lookup(self.here, A.SHARED)["owner"], self.there.name)

        outgoing = box.cache(self.there, self.here, "outgoing.json")

        def refusal_known():
            sender = json.loads(outgoing.read_text())
            return sender.get("refused") is True and "wire" not in sender

        self.assertTrue(A.wait_for(refusal_known, 30), self.there.log())
        box.stop(self.here)
        checkpoint.write_bytes(kept)
        box.stop(self.there)
        outgoing.write_text(json.dumps(dict(json.loads(outgoing.read_text()), retry_at=0)))  # its retry is due
        box.start(self.there)
        self.ingest("First line", "Second line", ended=True)
        box.start(self.here)
        self.assertTrue(A.wait_for(lambda: self.followed(cid) == ["start", "line", "line", "end"], 20), self.here.log())
        self.followed(cid)
        box.expect(self.here, A.SHARED, "owner", self.there.name)
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(Path(self.here.bin, "codex.log").read_text().count("wake"), 1)


if __name__ == "__main__":
    unittest.main()
