#!/usr/bin/env python3
"""Exercise account ownership through bin/fleet and the real local relay server."""

import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from test.test_relay_agent import FLEET, Fleet, Relay, wait_for

import fleet_accounts
import fleet_relay
import fleet_relay_agent
import fleet_seal
from bounded_case import BoundedCase


# Reserved domain and synthetic local parts.
LOCAL = "sample-local@example.invalid"
OTHER = "sample-other@example.invalid"
SHARED = "sample-shared@example.invalid"


class AccountClaims(BoundedCase):
    BOUND = 100

    def setUp(self):
        scratch_dir = tempfile.TemporaryDirectory(prefix="tafk-account-test-")
        self.addCleanup(scratch_dir.cleanup)
        scratch = scratch_dir.name
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FLEET_RELAY_CONFIG", None)
        self.relay = Relay(scratch)
        self.addCleanup(self.relay.stop)
        self.a, self.b, self.c = (Fleet(scratch, name, self.relay, {"ROUTE": "live"}) for name in ("a", "b", "c"))
        self.a.configure([(self.b, []), (self.c, [])])
        self.b.configure([(self.a, [])])
        self.c.configure([(self.a, [])])
        for fleet in (self.a, self.b, self.c):
            self.relay.admit(fleet)
            self.addCleanup(fleet.stop)

    def settings(self, fleet, *accounts, mode=0o600):
        path = Path(fleet.state, "accounts.json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"accounts": accounts}))
        tmp.chmod(mode)
        tmp.replace(path)

    def lookup(self, fleet, address):
        run = subprocess.run([FLEET, "relay", "account-owner"], env=fleet.env, input=address,
                             text=True, capture_output=True, check=True, timeout=10)
        self.assertEqual(run.stderr, "")
        if address.strip():
            self.assertNotIn(address.strip(), run.stdout)
        return json.loads(run.stdout)

    def expect(self, fleet, address, status, owner=None):
        expected = {"status": status, "owner": owner}
        self.assertTrue(wait_for(lambda: self.lookup(fleet, address) == expected, 12),
                        f"{fleet.name}: expected {expected}, got {self.lookup(fleet, address)}")

    def start(self, fleet):
        result = fleet.start()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def send_wire(self, sender, target, inner):
        with patch.dict(os.environ, {"FLEET_STATE": sender.state}):
            cfg = fleet_relay.load_config()
            item = {"id": secrets.token_hex(16), "to": target.name, **inner}
            wire = fleet_relay.seal(cfg, item)
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, sender.token)
            client.send(wire)

    def queued_wire(self, recipient):
        path = Path(self.relay.data, "relay.sqlite3")
        with sqlite3.connect(path) as db:
            # The server persists the sealed wire separately from the receiving fleet's decoded state.
            row = db.execute("SELECT envelope FROM messages WHERE recipient = ?", (recipient.name,)).fetchone()
        return json.loads(row[0])

    def test_sealed_exchange_restart_conflicts_and_withdrawal(self):
        self.settings(self.a, LOCAL, OTHER)
        self.settings(self.b, SHARED)
        self.settings(self.c, SHARED)
        self.expect(self.a, " " + LOCAL.upper() + "\n", "owner", "a")
        self.expect(self.a, OTHER, "owner", "a")
        self.expect(self.a, SHARED, "unknown")
        self.expect(self.a, "", "unreadable")
        self.expect(self.a, "unreadable input", "unreadable")
        invalid = self.a.fleet("relay", "account-owner", SHARED, check=False)
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("usage:", invalid.stderr)
        self.assertNotIn(SHARED, invalid.stdout + invalid.stderr)
        print("PASS local multiple accounts, normalized lookup, non-echoing argument rejection, unknown and unreadable controls", flush=True)

        self.start(self.b)
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 1, 10))
        wire = self.queued_wire(self.a)
        self.assertNotIn(SHARED, json.dumps(wire))
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            opened = fleet_seal.open_item(key, "a", {"b": cfg["peers"]["b"]["pub"]}, wire)
            self.assertEqual(opened["kind"], fleet_accounts.KIND)
            self.assertNotIn(SHARED, json.dumps(opened))
            self.assertEqual(len(opened["claims"]), 1)
            self.assertNotEqual(opened["claims"][0], fleet_accounts._fingerprint(
                fleet_accounts._pair_key(cfg, "c", key), SHARED))

        self.start(self.a)
        self.expect(self.a, SHARED, "owner", "b")
        self.expect(self.b, LOCAL, "owner", "a")
        self.assertFalse(self.a.inbox("ROUTE"))
        self.settings(self.a, LOCAL, OTHER, SHARED)
        self.expect(self.a, SHARED, "conflict")
        self.settings(self.a, LOCAL, OTHER)
        self.expect(self.a, SHARED, "owner", "b")
        self.assertEqual(self.a.stop().returncode, 0)
        self.expect(self.a, SHARED, "owner", "b")
        self.start(self.a)
        self.expect(self.a, SHARED, "owner", "b")
        print("PASS sealed pair-specific exchange, persistence after relay agent stop and restart", flush=True)

        self.start(self.c)
        self.expect(self.a, SHARED, "conflict")
        self.settings(self.a, LOCAL, OTHER, SHARED)
        self.expect(self.a, SHARED, "conflict")
        self.expect(self.a, LOCAL, "owner", "a")
        self.settings(self.b)
        self.settings(self.c)
        self.expect(self.a, SHARED, "owner", "a")
        self.settings(self.a, LOCAL, OTHER)
        self.expect(self.a, SHARED, "unknown")
        print("PASS peer conflict, local overlap never selects a peer, empty snapshots withdraw claims", flush=True)

        self.settings(self.a, LOCAL, mode=0o644)
        self.expect(self.a, LOCAL, "unreadable")
        self.settings(self.a, LOCAL)
        self.expect(self.a, LOCAL, "owner", "a")
        for fleet in (self.a, self.b, self.c):
            fleet.stop()
            for path in Path(fleet.state).rglob("*"):
                if path.is_file() and path.name != "accounts.json":
                    payload = path.read_bytes()
                    for address in (LOCAL, OTHER, SHARED):
                        self.assertNotIn(address.encode(), payload, f"address leaked into {path.name}")
        print("PASS private settings mode enforced and addresses absent from wire, decoded claims and relay state",
              flush=True)

    def test_replay_expiry_and_peer_configuration_changes(self):
        with patch.dict(os.environ, {"FLEET_STATE": self.b.state}):
            cfg = fleet_relay.load_config()
            pair_key = fleet_accounts._pair_key(cfg, "a", fleet_relay.relay_key(cfg))
        fingerprint = fleet_accounts._fingerprint(pair_key, SHARED)
        self.start(self.a)
        now = time.time_ns()
        claim = {"kind": fleet_accounts.KIND, "issued_ns": now, "claims": [fingerprint]}
        self.send_wire(self.b, self.a, claim)
        self.expect(self.a, SHARED, "owner", "b")

        paths = list(Path(self.a.state, "relay", "account-claims", "b").glob("*.json"))
        self.assertEqual(len(paths), 1)
        self.assertEqual(stat.S_IMODE(paths[0].stat().st_mode), 0o600)
        # Age the stored snapshot in the temporary state to test the real CLI's lease boundary
        # without waiting ten minutes. A new authenticated snapshot is the positive control.
        record = json.loads(paths[0].read_text())
        record["issued_ns"] = time.time_ns() - fleet_accounts.LEASE_NS
        paths[0].write_text(json.dumps(record))
        self.expect(self.a, SHARED, "unknown")
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 1})
        self.expect(self.a, SHARED, "owner", "b")
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 2, "claims": []})
        self.expect(self.a, SHARED, "unknown")
        self.assertEqual(self.a.stop().returncode, 0)
        self.start(self.a)
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 1})
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 12))
        self.expect(self.a, SHARED, "unknown")
        self.assertEqual(json.loads(paths[0].read_text())["issued_ns"], now + 2)
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 3})
        self.expect(self.a, SHARED, "owner", "b")
        print("PASS expired cache is ignored, replay after restart cannot undo withdrawal, newer control can",
              flush=True)

        self.a.configure([(self.c, [])])
        self.expect(self.a, SHARED, "unknown")
        self.a.configure([(self.b, []), (self.c, [])])
        self.expect(self.a, SHARED, "owner", "b")
        # Replacing the public key under the same fleet name must also invalidate the old cache.
        self.b.pub = self.c.pub
        self.a.configure([(self.b, [])])
        self.expect(self.a, SHARED, "unknown")
        print("PASS peer removal and key change invalidate cached ownership", flush=True)


if __name__ == "__main__":
    unittest.main()
