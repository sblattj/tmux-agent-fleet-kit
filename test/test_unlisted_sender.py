#!/usr/bin/env python3
"""MCP sender tools refuse a session that is not a fleet lane (issue #260). Stdlib only.

The stray write this guards: a headless `claude -p` started under `env -i HOME=$HOME ...` loads the fleet plugin, so
`lib/fleet_mesh.py serve` runs with no FLEET_STATE and no FLEET_NAME. state_dir() falls back to $HOME/.local/state/fleet,
the first decision_open fails with "pass `from`", and the model retries with an invented `from` that lands on the desk.

Each case drives the real entry point (`fleet_mesh.py serve` over stdio JSON-RPC) under `env -i` with HOME pointed at
its own mktemp dir, so the state_dir() fallback itself is exercised and can never resolve to a live fleet's state.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
DEC = os.path.join(ROOT, "lib", "fleet_decisions.py")
QUESTION = "Goal file Q1 is open and lists no options. Which option should the goal take?"


class UnlistedSender(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="fleet-unlisted-")
        self.state = os.path.join(self.home, ".local", "state", "fleet")  # the fallback, not FLEET_STATE
        os.makedirs(self.state)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"lane-a": {"name": "lane-a", "cli": "claude", "mode": "goal", "pane": None},
                       "DECIDE": {"name": "DECIDE", "cli": "claude", "mode": "desk", "pane": None}}, f)
        self.dpath = os.path.join(self.state, "decisions.jsonl")
        self.inbox = os.path.join(self.state, "inbox", "DECIDE.jsonl")

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def env(self, **extra):
        e = {"HOME": self.home, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
             "TMPDIR": tempfile.gettempdir(), "FLEET_TMUX_SOCKET": "unlisted-sender-test", "FLEET_WAKE_SPAWN": "0"}
        e.update(extra)
        return e

    def call(self, name, args, **env):
        """One tools/call through a fresh `fleet_mesh.py serve` under env -i; returns (isError, text)."""
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": args}}]
        p = subprocess.run([sys.executable, MESH, "serve"], input="".join(json.dumps(r) + "\n" for r in reqs),
                           capture_output=True, text=True, env=self.env(**env), timeout=60)
        res = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip()][-1]["result"]
        return res["isError"], res["content"][0]["text"]

    def lines(self, path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def test_invented_from_without_a_lane_name_is_refused(self):
        err, text = self.call("decision_open", {"question": QUESTION, "from": "goal-lane",
                                                "source": "goal-file-autonomous-run"})
        print("verdict invented from, no FLEET_NAME: isError=%s text=%r rows=%d inbox=%d"
              % (err, text, len(self.lines(self.dpath)), len(self.lines(self.inbox))))
        self.assertTrue(err, text)
        self.assertIn("not a lane on the fleet roster", text)
        self.assertEqual(self.lines(self.dpath), [])
        self.assertEqual(self.lines(self.inbox), [])

    def test_no_sender_error_does_not_invite_a_from(self):
        err, text = self.call("decision_open", {"question": QUESTION})
        print("verdict no sender at all: isError=%s text=%r" % (err, text))
        self.assertTrue(err, text)
        self.assertNotIn("pass `from`", text)
        self.assertIn("not a fleet lane", text)
        self.assertEqual(self.lines(self.dpath), [])

    def test_peer_send_and_answer_from_an_unlisted_lane_are_refused(self):
        err, text = self.call("peer_send", {"to": "DECIDE", "text": "hi", "from": "goal-lane"})
        print("verdict peer_send unlisted: isError=%s text=%r" % (err, text))
        self.assertTrue(err, text)
        self.assertEqual(self.lines(self.inbox), [])
        err, text = self.call("decision_open", {"question": QUESTION}, FLEET_NAME="ghost")
        print("verdict FLEET_NAME not on the roster: isError=%s text=%r" % (err, text))
        self.assertTrue(err, text)
        self.assertEqual(self.lines(self.dpath), [])

    def test_answer_requires_the_human_shell_or_the_decide_lane(self):
        self.call("decision_open", {"question": QUESTION}, FLEET_NAME="lane-a")
        # Q2 needs its own wording: the same question again from lane-a is refused while Q1 is open (#606)
        self.call("decision_open", {"question": QUESTION + " (Q2)"}, FLEET_NAME="lane-a")
        before = self.lines(self.dpath)
        for env in ({"FLEET_NAME": "DECIDE"}, {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"}):
            with self.subTest(env=env):
                err, text = self.call("decision_answer", {"id": "Q1", "answer": "a"}, **env)
                self.assertTrue(err, text)
                self.assertEqual(self.lines(self.dpath), before)
        err, text = self.call("decision_answer", {"id": "Q1", "answer": "a"})
        self.assertFalse(err, text)
        err, text = self.call("decision_answer", {"id": "Q2", "answer": "a"},
                              FLEET_NAME="DECIDE", FLEET_ROLE="decide")
        self.assertFalse(err, text)
        self.assertEqual([json.loads(line)["status"] for line in self.lines(self.dpath)], ["answered", "answered"])

    def test_control_a_roster_lane_still_lands(self):
        err, text = self.call("decision_open", {"question": QUESTION}, FLEET_NAME="lane-a")
        rows = [json.loads(ln) for ln in self.lines(self.dpath)]
        print("verdict control roster lane: isError=%s text=%r rows=%s" % (err, text, [r.get("from") for r in rows]))
        self.assertFalse(err, text)
        self.assertEqual([r["from"] for r in rows], ["lane-a"])
        self.assertTrue(any("lane-a" in ln for ln in self.lines(self.inbox)))
        err, text = self.call("peer_send", {"to": "DECIDE", "text": "status"}, FLEET_NAME="lane-a")
        print("verdict control roster lane peer_send: isError=%s text=%r" % (err, text))
        self.assertFalse(err, text)

    def test_control_the_humans_own_ask_still_lands(self):
        # `fleet decisions ask` from the human's shell opens in-process as "human", which no roster lists
        p = subprocess.run([sys.executable, DEC, "ask", QUESTION, "--new"], capture_output=True, text=True,
                           env=self.env(), timeout=60)
        rows = [json.loads(ln) for ln in self.lines(self.dpath)]
        print("verdict control human ask: rc=%d out=%r rows=%s" % (p.returncode, p.stdout.strip(),
                                                                [r.get("from") for r in rows]))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([r["from"] for r in rows], ["human"])


if __name__ == "__main__":
    unittest.main()
