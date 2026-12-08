#!/usr/bin/env python3
"""Exercise account ownership through bin/fleet and the real local relay server."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import pty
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
        self.configure(self.a, self.b, self.c)
        self.configure(self.b, self.a)
        self.configure(self.c, self.a)
        for fleet in (self.a, self.b, self.c):
            self.relay.admit(fleet)
            self.addCleanup(fleet.stop)

    def configure(self, fleet, *peers, excluded=()):
        fleet.configure([(peer, []) for peer in peers])
        path = Path(fleet.state, "relay.json")
        cfg = json.loads(path.read_text())
        cfg["self"]["account_claims"] = True
        for peer in excluded:
            cfg["peers"][peer.name]["account_claims"] = False
        path.write_text(json.dumps(cfg))

    def cache(self, fleet, peer, filename):
        return next(Path(fleet.state, "relay", "account-claims", peer.name).glob("*/" + filename))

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

    def expect(self, fleet, address, status, owner=None, **extra):
        expected = {"status": status, "owner": owner, **extra}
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
            return wire

    def queued_wire(self, recipient):
        path = Path(self.relay.data, "relay.sqlite3")
        with closing(sqlite3.connect(path)) as db:
            # The server persists the sealed wire separately from the receiving fleet's decoded state.
            row = db.execute("SELECT envelope FROM messages WHERE recipient = ?", (recipient.name,)).fetchone()
        return json.loads(row[0])

    def test_sealed_exchange_restart_conflicts_and_withdrawal(self):
        phone = "+12025550123"
        teams = "teams:00000000-0000-4000-8000-000000000001/00000000-0000-4000-8000-000000000002"
        self.settings(self.a, LOCAL, OTHER, phone, teams)
        self.settings(self.b, SHARED)
        self.configure(self.a, self.b, self.c, excluded=(self.b, self.c))
        for account in (" " + LOCAL.upper() + "\n", OTHER, phone, teams.upper()):
            self.expect(self.a, account, "local", "a")
        self.expect(self.a, SHARED, "unknown")
        self.configure(self.a, self.b, self.c)
        self.expect(self.a, SHARED, "incomplete", missing=["b", "c"])
        self.expect(self.a, LOCAL, "local", "a")
        for invalid in ("sample-locаl@example.invalid", LOCAL + "\u200b", teams.split("/", 1)[1]):
            self.expect(self.a, invalid, "unreadable")
        self.expect(self.a, "", "unreadable")
        master, slave = pty.openpty()
        try:
            unattended = subprocess.run([FLEET, "relay", "account-owner"], env=self.a.env, stdin=slave,
                                        capture_output=True, check=True, timeout=5)
            self.assertEqual(json.loads(unattended.stdout), {"status": "unreadable", "owner": None})
        finally:
            os.close(master)
            os.close(slave)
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
        self.expect(self.a, SHARED, "incomplete", missing=["c"])
        self.expect(self.b, LOCAL, "owner", "a")
        self.settings(self.a, LOCAL, OTHER, SHARED)
        self.expect(self.a, SHARED, "conflict")
        self.settings(self.a, LOCAL, OTHER)
        self.expect(self.a, SHARED, "incomplete", missing=["c"])
        self.start(self.c)  # Explicitly enabled fleet with no accounts.json sends an empty snapshot.
        self.expect(self.a, SHARED, "owner", "b")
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

        self.settings(self.c, SHARED)
        self.expect(self.a, SHARED, "conflict")
        self.settings(self.a, LOCAL, OTHER, SHARED)
        self.expect(self.a, SHARED, "conflict")
        self.expect(self.a, LOCAL, "local", "a")
        self.settings(self.b)
        self.settings(self.c)
        self.expect(self.a, SHARED, "local", "a")
        self.settings(self.a, LOCAL, OTHER)
        self.expect(self.a, SHARED, "unknown")
        print("PASS peer conflict, local overlap never selects a peer, empty snapshots withdraw claims", flush=True)

        self.settings(self.a, LOCAL, mode=0o644)
        self.expect(self.a, LOCAL, "unreadable", reason="account settings must be a private 0600 regular file")
        path = Path(self.a.state, "accounts.json")
        path.write_text('{"accounts":[\n' + json.dumps(LOCAL))
        path.chmod(0o600)
        self.expect(self.a, LOCAL, "unreadable", reason="invalid account settings JSON at line 2")
        self.settings(self.a, LOCAL, {"untrusted": LOCAL})
        self.expect(self.a, LOCAL, "unreadable", reason="invalid account settings entry 2")
        self.settings(self.a, LOCAL)
        self.expect(self.a, LOCAL, "local", "a")
        for fleet in (self.a, self.b, self.c):
            fleet.stop()
            for path in Path(fleet.state).rglob("*"):
                if path.is_file() and path.name != "accounts.json":
                    payload = path.read_bytes()
                    for address in (LOCAL, OTHER, SHARED):
                        self.assertNotIn(address.encode(), payload, f"address leaked into {path.name}")
        print("PASS private settings mode enforced and addresses absent from wire, decoded claims and relay state",
              flush=True)

    def claim(self, sender, target, account, issued=None):
        with patch.dict(os.environ, {"FLEET_STATE": sender.state}):
            cfg = fleet_relay.load_config()
            pair_key = fleet_accounts._pair_key(cfg, target.name, fleet_relay.relay_key(cfg))
            claims = [fleet_accounts._fingerprint(pair_key, account)] if account else []
        return {"kind": fleet_accounts.KIND, "issued_ns": issued or time.time_ns(), "claims": claims}

    def test_skew_expiry_cache_damage_and_peer_configuration(self):
        self.start(self.a)
        claim = self.claim(self.b, self.a, SHARED)
        now = claim["issued_ns"]
        self.send_wire(self.b, self.a, claim)
        self.expect(self.a, SHARED, "incomplete", missing=["c"])
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, SHARED, now + 120 * 10**9))
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, SHARED, now - 601 * 10**9))
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.expect(self.a, SHARED, "incomplete", missing=["c"])
        self.assertEqual(Path(self.a.state, "log", "fleet.log").read_text().count("outside the lease window"), 1)
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, SHARED))
        self.expect(self.a, SHARED, "conflict")
        c_cache = self.cache(self.a, self.c, "snapshot.json")
        c_checkpoint = self.cache(self.a, self.c, "checkpoint.json")
        expired = json.loads(c_cache.read_text())
        expired["issued_ns"] = time.time_ns() - fleet_accounts.LEASE_NS
        self.assertEqual(stat.S_IMODE(c_cache.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(c_cache.parents[2].stat().st_mode), 0o700)
        for path, record in ((c_cache, expired), (c_checkpoint, {
            "issued_ns": expired["issued_ns"], "digest": fleet_accounts._digest(expired),
        })):
            path.write_text(json.dumps(record))
        self.expect(self.a, SHARED, "incomplete", missing=["c"])
        self.settings(self.a, LOCAL)
        self.expect(self.a, LOCAL, "local", "a")
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, None))
        self.expect(self.a, SHARED, "owner", "b")
        self.assertEqual(self.a.stop().returncode, 0)
        b_cache = self.cache(self.a, self.b, "snapshot.json")
        b_cache.write_text("damaged")
        self.expect(self.a, SHARED, "incomplete", missing=["b"])
        self.start(self.a)
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now - 1})
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.expect(self.a, SHARED, "incomplete", missing=["b"])
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 1})
        self.expect(self.a, SHARED, "owner", "b")
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 2, "claims": []})
        self.expect(self.a, SHARED, "unknown")
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 1})
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.expect(self.a, SHARED, "unknown")
        self.assertEqual(json.loads(b_cache.read_text())["issued_ns"], now + 2)
        self.send_wire(self.b, self.a, {**claim, "issued_ns": now + 3})
        self.expect(self.a, SHARED, "owner", "b")
        print("PASS missing, expired and skewed peers cannot erase a conflict; damaged cache heals without replay",
              flush=True)

        self.configure(self.a, self.c)
        self.expect(self.a, SHARED, "unknown")
        self.configure(self.a, self.b, self.c)
        self.expect(self.a, SHARED, "owner", "b")
        self.b.pub = self.c.pub
        self.configure(self.a, self.b, self.c)
        self.expect(self.a, SHARED, "incomplete", missing=["b"])
        print("PASS peer removal and key change invalidate cached ownership", flush=True)

    def test_offline_backlog_legacy_refusal_and_renewal(self):
        self.configure(self.a, self.b, self.c, excluded=(self.c,))
        self.settings(self.a, *("example-%03d@example.invalid" % n for n in range(256)))
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            now = time.time()
            fleet_accounts.Publisher().publish(cfg, client)
            wire = self.queued_wire(self.b)
            self.settings(self.a, LOCAL)
            for hour in range(1, 9):
                with patch("fleet_accounts.time.time", return_value=now + hour * 3600):
                    fleet_accounts.Publisher().publish(cfg, client)
            self.assertEqual(self.relay.held_for("b"), 1)
            self.assertEqual(self.relay.held_for("c"), 0)
            self.assertEqual(self.queued_wire(self.b), wire)
            self.assertLess(len(json.dumps(wire)), 25000)

        self.start(self.a)
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, LOCAL))
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.assertFalse(Path(self.a.state, "relay", "account-claims", "c").exists())
        self.assertEqual(self.relay.held_for("c"), 0)
        self.send_wire(self.b, self.a, {"kind": "ack", "of": wire["id"], "status": "refused",
                                       "detail": "refused by fleet b: malformed message"})
        outgoing = self.cache(self.a, self.b, "outgoing.json")
        self.assertTrue(wait_for(lambda: json.loads(outgoing.read_text()).get("legacy"), 8))
        self.a.stop()
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}), patch(
            "fleet_accounts.time.time", return_value=now + 2 * 86400
        ):
            fleet_accounts.Publisher().publish(cfg, client)
        self.assertEqual(self.relay.held_for("b"), 1)

        self.start(self.b)
        self.start(self.a)
        self.expect(self.b, LOCAL, "owner", "a")
        self.expect(self.a, LOCAL, "local", "a")
        self.assertTrue(wait_for(lambda: not json.loads(outgoing.read_text()).get("wire"), 8))
        snap = self.cache(self.b, self.a, "snapshot.json")
        issued = json.loads(snap.read_text())["issued_ns"]
        self.a.stop()
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            retry_at = json.loads(outgoing.read_text())["retry_at"]
            with patch("fleet_accounts.time.time", return_value=retry_at - 1):
                fleet_accounts.Publisher().publish(cfg, client)
            self.assertEqual(self.relay.held_for("b"), 0)
            with patch("fleet_accounts.time.time", return_value=retry_at + 1):
                fleet_accounts.Publisher().publish(cfg, client)
        self.assertTrue(wait_for(lambda: json.loads(snap.read_text())["issued_ns"] > issued, 8))
        print("PASS one offline envelope across restarts, opt-out sends nothing, legacy backoff and renewals",
              flush=True)

    def test_forged_and_concurrent_claims(self):
        self.configure(self.a, self.b)
        claim = self.claim(self.b, self.a, SHARED)
        with patch.dict(os.environ, {"FLEET_STATE": self.b.state}):
            cfg = fleet_relay.load_config()
            item = {"id": secrets.token_hex(16), "to": "a", **claim}
            wire = fleet_relay.seal(cfg, item)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            self.assertEqual(fleet_relay.receive(cfg, {**wire, "from": "c"}, key)["status"], "dropped")
            self.assertEqual(fleet_relay.receive(cfg, {**wire, "ct": wire["ct"][::-1]}, key)["status"], "refused")
            self.assertEqual(fleet_accounts.lookup(SHARED)["status"], "incomplete")
            self.assertEqual(fleet_relay.receive(cfg, wire, key)["status"], "stored")
            self.assertEqual(fleet_accounts.lookup(SHARED)["owner"], "b")
            snapshots = [{**claim, "issued_ns": claim["issued_ns"] + i, "claims": []}
                         for i in range(20, 0, -1)]
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda snapshot: fleet_accounts.accept(cfg, "b", snapshot, key), snapshots))
            saved = json.loads(self.cache(self.a, self.b, "snapshot.json").read_text())
            self.assertEqual(saved["issued_ns"], claim["issued_ns"] + 20)
            self.assertEqual(fleet_accounts.lookup(SHARED)["status"], "unknown")
            Path(self.a.state, "accounts.json").mkdir()
            for _ in range(8):
                with patch("fleet_accounts.os.close", wraps=os.close) as close:
                    with self.assertRaises(fleet_accounts.SettingsError):
                        fleet_accounts._read_local()
                    close.assert_called_once()
        print("PASS authentication, newest concurrent snapshot, and directory rejection closes its descriptor",
              flush=True)


if __name__ == "__main__":
    unittest.main()
