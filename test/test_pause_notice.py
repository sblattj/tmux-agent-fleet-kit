#!/usr/bin/env python3
"""Restart notices use isolated fleet states and an in-memory relay."""
import os
import sys
import threading
import time
from pathlib import Path
from unittest import main, mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_relay import RelayBase, FakeClient, TOKEN_A, relay  # noqa: E402
import fleet_relay_agent as agent  # noqa: E402
import fleet_pause_notice as notices  # noqa: E402


class Notices(RelayBase):
    def setUp(self):
        super().setUp()
        self.ctx = self.at(self.a)
        self.ctx.__enter__()
        self.addCleanup(self.ctx.__exit__, None, None, None)
        self.client = FakeClient(self.relay, TOKEN_A)
        factory = mock.patch.object(agent, "HttpRelayClient", return_value=self.client)
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.directory = Path(agent.agent_dir())
        self.directory.mkdir(parents=True)
        (self.directory / "side.json").write_text("{}")

    def test_pushes_before_agent_pump_and_never_advances_its_offset(self):
        with mock.patch.dict(os.environ, FLEET_NAME="private-lane"):
            self.assertTrue(notices.notice(True, "2027-01-02T03:04:05Z")[0].startswith("OK"))
            self.assertTrue(notices.notice(False)[0].startswith("OK"))
        rows = [item for _, item in relay.read_items()]
        self.assertEqual([item["text"] for item in rows],
                         ["This fleet will be away until 2027-01-02T03:04:05Z.", "This fleet is back."])
        self.assertEqual([item["to_lane"] for item in rows], [relay.DOOR, relay.DOOR])
        self.assertEqual([item["id"] for item in rows], [wire["id"] for wire in self.relay.sent])
        self.assertFalse(Path(relay.relay_dir("outbox.offset")).exists())
        self.pump(self.a)
        self.assertEqual(len(self.relay.queues["bravo"]), 2)

    def test_down_warns_and_retry_is_ordered_without_private_text(self):
        self.relay.down = True
        self.assertIn("WARN", notices.notice(True, "private reason")[0])
        self.relay.down = False
        self.pump(self.a)
        self.assertEqual(len(self.relay.queues["bravo"]), 1)
        self.assertEqual(relay.read_items()[0][1]["text"], "This fleet will be away.")

    def test_no_agent_or_held(self):
        (self.directory / agent.HOLD).touch()
        self.assertEqual(notices.notice(True), [])
        (self.directory / agent.HOLD).unlink()
        (self.directory / "side.json").unlink()
        self.assertEqual(notices.notice(False), [])
        self.factory.assert_not_called()
        self.assertEqual(relay.read_items(), [])

    def test_stalled_config_has_a_total_deadline(self):
        release = threading.Event()
        try:
            with mock.patch.object(relay, "load_config", side_effect=lambda: release.wait(0.8)), \
                    mock.patch.object(notices, "TIMEOUT", 0.1):
                start = time.monotonic()
                self.assertIn("WARN", notices.notice(True)[0])
                self.assertLess(time.monotonic() - start, 0.6)
        finally:
            release.set()

    def test_auth_refusal_does_not_retry(self):
        (self.directory / "status").write_text("auth refused")
        self.assertIn("WARN", notices.notice(True)[0])
        self.factory.assert_not_called()
        self.assertEqual(relay.read_items(), [])

    def test_stalled_network_has_a_total_deadline(self):
        release = threading.Event()
        try:
            with mock.patch.object(self.client, "send", side_effect=lambda wire: release.wait(5)), \
                    mock.patch.object(notices, "TIMEOUT", 0.15):
                start = time.monotonic()
                self.assertIn("WARN", notices.notice(True)[0])
                self.assertLess(time.monotonic() - start, 2)
        finally:
            release.set()


if __name__ == "__main__":
    main()
