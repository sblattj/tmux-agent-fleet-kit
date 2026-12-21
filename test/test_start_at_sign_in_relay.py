#!/usr/bin/env python3
"""Issue #1028: `fleet start --at-sign-in` and the relay agent, on a loopback relay server. An agent that died with the
restart comes back; one a person stopped stays stopped; the command stays while the agent runs (that keeps WSL 2 up)."""
import os
import signal
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_relay_agent as ra  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
from test_relay_tick_restart import _kill  # noqa: E402


class TestRelayAtSignIn(ra.RelayAgentBase):
    def setUp(self):
        super().setUp()
        no_host_tick(self.b.env, self.root)
        self.b.env.update(FLEET_SIGN_IN_POLL="0.2", FLEET_SIGN_IN_RETRY="0.2", FLEET_SIGN_IN_NET_URL="file:///dev/null",
                          FLEET_CLAUDE_BIN="/usr/bin/false")

    def alive(self):
        return " alive " in self.b.fleet("relay", "ls").stdout

    def begin(self):
        env = {k: v for k, v in self.b.env.items() if k not in ("FLEET_NAME", "FLEET_ROLE")}  # Windows starts it, no lane
        p = subprocess.Popen([ra.FLEET, "start", "--at-sign-in"], env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None and os.killpg(p.pid, signal.SIGKILL), p.wait()))
        return p

    def test_a_dead_agent_comes_back_and_the_command_stays_with_it(self):
        self.assert_started(self.b, self.b.start())
        _kill(self.b)
        self.assertFalse(self.alive())
        p = self.begin()
        self.assertTrue(ra.wait_for(self.alive, 40), self.b.log())
        self.assertIsNone(p.poll())
        self.assertIn("OK stopped", self.b.stop().stdout)
        self.assertTrue(ra.wait_for(lambda: p.poll() is not None, 40), "still there with no relay and no desk")
        self.assertEqual(p.returncode, 0)

    def test_an_agent_a_person_stopped_stays_stopped(self):
        self.assert_started(self.b, self.b.start())
        self.assertIn("OK stopped", self.b.stop().stdout)
        p = self.begin()
        self.assertTrue(ra.wait_for(lambda: p.poll() is not None, 40), "it did not end")
        self.assertEqual(p.returncode, 0)
        self.assertFalse(self.alive())


if __name__ == "__main__":
    unittest.main()
