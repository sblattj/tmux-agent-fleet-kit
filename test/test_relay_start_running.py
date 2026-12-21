#!/usr/bin/env python3
"""fleet relay start when an agent is already there (issue #1030).

The schedule's tick can start the relay agent just before a setup script runs `fleet relay start`, so an agent that is
already running and healthy is success: exit 0, and say so. Anything else there stays non-zero, with its own reason.

Real relay server and real agents, as test_relay_agent.py. Every wait is a bounded poll.

  healthy: exit 0, "already running", the same side run; two starts at once leave one agent
  held down by `fleet relay stop`: non-zero, the hold stays
  started with other self or relay settings than relay.json has now: non-zero
  dead: a side run with no agent in it, or an agent with no side run: non-zero
  status `stalled`: non-zero

Run: env -u FLEET_ROLE python3 -m unittest test/test_relay_start_running.py
"""
import fcntl
import json
import os
import signal
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_relay_agent as ra  # noqa: E402


class TestRelayStartRunning(ra.RelayAgentBase):
    AGENT_WAIT = 1

    def rows(self):
        out = self.b.fleet("side", "ls", "--json").stdout
        rows = json.loads(out)
        return [r for r in (rows.get("sides", []) if isinstance(rows, dict) else rows) if r.get("status") == "running"]

    def write(self, name, text):
        with open(os.path.join(self.b.agent_dir(), name), "w") as f:
            f.write(text)

    def refused(self, why):
        p = self.b.start()
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(why, p.stderr)
        # a failure must not carry the phrase that callers read as "nothing to do"
        self.assertNotIn("already running", p.stdout + p.stderr)

    def test_healthy_agent_already_running_is_success(self):
        self.assert_started(self.b, self.b.start())
        before = self.rows()
        p = self.b.start()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertRegex(p.stdout, r"(?m)^OK the relay agent is already running \(b S\d+ pid=\d+\)$")
        self.assertEqual(self.rows(), before)

    def test_two_starts_at_once_leave_one_agent(self):
        cmd = [ra.FLEET, "relay", "start", "--wait", "1", "--bound", "10m"]
        both = [subprocess.Popen(cmd, env=self.b.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True) for _ in range(2)]
        done = [(p.communicate(timeout=120), p.returncode) for p in both]
        self.assertEqual([rc for _, rc in done], [0, 0], done)
        self.assertEqual(sum("already running" in out for (out, _), _ in done), 1, done)
        self.assertEqual(len(self.rows()), 1, self.rows())
        self.assertTrue(ra.wait_for(lambda: self.b.status() == "ok", 30), self.b.log())

    def test_held_down_by_stop_is_a_failure_and_stays_held(self):
        self.assert_started(self.b, self.b.start())
        self.write("hold", "now\n")  # a stop that has not ended the agent
        self.refused("fleet relay stop")
        self.assertTrue(os.path.exists(os.path.join(self.b.agent_dir(), "hold")))

    def test_other_settings_than_relay_json_is_a_failure(self):
        self.assert_started(self.b, self.b.start())
        path = os.path.join(self.b.state, "relay.json")
        with open(path) as f:
            cfg = json.load(f)
        cfg["relay"]["endpoint"] = "http://127.0.0.1:9"
        with open(path, "w") as f:
            json.dump(cfg, f)
        self.refused("other self or relay settings")

    def test_a_peer_edit_is_not_other_settings(self):
        self.assert_started(self.b, self.b.start())
        self.b.configure([(self.a, ["ROUTE"])])
        self.assertEqual(self.b.start().returncode, 0)

    def test_side_run_with_no_agent_in_it_is_a_failure(self):
        os.makedirs(self.b.agent_dir(), mode=0o700)
        sid = self.b.fleet("side", "run", "--host", "relay", "--model", "b", "--bound", "1m", "--", "sleep",
                           "60").stdout.split()[0]
        row = [r for r in self.rows() if r["id"] == sid][0]
        self.write("side.json", json.dumps({"id": sid, "nonce": row.get("nonce")}))
        self.b.env["FLEET_RELAY_START_WAIT_S"] = "1"
        try:
            self.refused("no agent")
        finally:
            os.killpg(row["pid"], signal.SIGKILL)

    def test_agent_with_no_side_run_is_a_failure(self):
        os.makedirs(self.b.agent_dir(), mode=0o700)
        with open(os.path.join(self.b.agent_dir(), "lock"), "a") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            self.refused("no side run")

    def test_stalled_agent_is_a_failure(self):
        self.assert_started(self.b, self.b.start())
        self.write("status", "stalled (3: relay unreachable)\n")  # the agent writes it again only on a change
        self.refused("stalled (3: relay unreachable)")


if __name__ == "__main__":
    unittest.main()
