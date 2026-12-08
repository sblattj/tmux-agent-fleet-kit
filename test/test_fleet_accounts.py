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
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from test.test_relay_agent import AGENT, FLEET, Fleet, Relay, wait_for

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
        self.agents = {}
        for fleet in (self.a, self.b, self.c):
            self.relay.admit(fleet)
            self.addCleanup(self.stop, fleet)

    def configure(self, fleet, *peers, excluded=(), included=()):
        fleet.configure([(peer, []) for peer in peers])
        path = Path(fleet.state, "relay.json")
        cfg = json.loads(path.read_text())
        cfg["self"]["account_claims"] = True
        for peer in excluded:
            cfg["peers"][peer.name]["account_claims"] = False
        for peer in included:
            cfg["peers"][peer.name]["account_claims"] = True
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
        # Own the process so a detached side-run supervisor cannot write during scratch cleanup.
        self.assertNotIn(fleet, self.agents)
        agent_dir = Path(fleet.agent_dir())
        agent_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        (agent_dir / "status").unlink(missing_ok=True)
        with (agent_dir / "log").open("ab") as output:
            self.agents[fleet] = subprocess.Popen(
                [sys.executable, AGENT, "_run", "--wait", "1"], env=fleet.env,
                stdin=subprocess.DEVNULL, stdout=output, stderr=output,
            )
        self.assertTrue(wait_for(lambda: fleet.status() == "ok", 8), fleet.log())

    def stop(self, fleet):
        process = self.agents.pop(fleet, None)
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
        try:
            code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            self.fail("relay agent failed to stop:\n" + fleet.log())
        self.assertEqual(code, 0, fleet.log())

    def send_wire(self, sender, target, inner):
        with patch.dict(os.environ, {"FLEET_STATE": sender.state}):
            cfg = fleet_relay.load_config()
            item = {"id": secrets.token_hex(16), "to": target.name, **inner}
            wire = fleet_relay.seal(cfg, item)
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, sender.token)
            client.send(wire)
            return wire

    def queued_wires(self, recipient):
        path = Path(self.relay.data, "relay.sqlite3")
        with closing(sqlite3.connect(path)) as db:
            rows = db.execute("SELECT envelope FROM messages WHERE recipient = ? ORDER BY seq", (recipient.name,))
            return [json.loads(row[0]) for row in rows]

    def queued_wire(self, recipient):
        wire, = self.queued_wires(recipient)
        return wire

    def test_sealed_exchange_restart_conflicts_and_withdrawal(self):
        phone = "+12025550123"
        teams = "teams:00000000-0000-4000-8000-000000000001/00000000-0000-4000-8000-000000000002"
        self.settings(self.a, LOCAL, OTHER, phone, teams)
        self.settings(self.b, SHARED)
        self.configure(self.a, self.b, self.c, excluded=(self.b, self.c))
        for account in (" " + LOCAL.upper() + "\n", OTHER, phone, teams.upper()):
            self.expect(self.a, account, "local", "a")
        self.expect(self.a, SHARED, "unknown")
        self.configure(self.a, self.b, self.c, included=(self.b, self.c))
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
        self.stop(self.a)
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
            self.stop(fleet)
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
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, None, now + 120 * 10**9))
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.assertEqual(Path(self.a.state, "log", "fleet.log").read_text().count("outside the lease window"), 2)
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
        self.stop(self.a)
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
            now = time.time() - 8 * 3600
            with patch("fleet_accounts.time.time", return_value=now), patch(
                "fleet_accounts.time.time_ns", return_value=int(now * 10**9)
            ):
                fleet_accounts.Publisher().publish(cfg, client)
            original = self.queued_wire(self.b)
            self.settings(self.a, LOCAL)
            for hour in range(1, 9):
                probe = now + hour * 3600
                with patch("fleet_accounts.time.time", return_value=probe), patch(
                    "fleet_accounts.time.time_ns", return_value=int(probe * 10**9)
                ):
                    fleet_accounts.Publisher().publish(cfg, client)
            old, wire = self.queued_wires(self.b)
            self.assertEqual(old, original)
            self.assertNotEqual(wire["id"], original["id"])
            self.assertEqual(self.relay.held_for("c"), 0)
            self.assertLess(len(json.dumps(old)) + len(json.dumps(wire)), 50000)

        self.start(self.a)
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, LOCAL))
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.assertFalse(Path(self.a.state, "relay", "account-claims", "c").exists())
        self.assertEqual(self.relay.held_for("c"), 0)
        self.send_wire(self.b, self.a, {"kind": "ack", "of": wire["id"], "status": "refused",
                                       "detail": "refused by fleet b: malformed message"})
        outgoing = self.cache(self.a, self.b, "outgoing.json")
        self.assertTrue(wait_for(lambda: json.loads(outgoing.read_text()).get("legacy"), 8))
        self.stop(self.a)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}), patch(
            "fleet_accounts.time.time", return_value=now + 2 * 86400
        ):
            fleet_accounts.Publisher().publish(cfg, client)
        self.assertEqual(self.relay.held_for("b"), 2)

        self.start(self.b)
        self.start(self.a)
        self.expect(self.b, LOCAL, "owner", "a")
        self.expect(self.a, LOCAL, "local", "a")
        self.assertTrue(wait_for(lambda: not json.loads(outgoing.read_text()).get("wire"), 8))
        snap = self.cache(self.b, self.a, "snapshot.json")
        issued = json.loads(snap.read_text())["issued_ns"]
        self.stop(self.a)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            retry_at = json.loads(outgoing.read_text())["retry_at"]
            with patch("fleet_accounts.time.time", return_value=retry_at - 1):
                fleet_accounts.Publisher().publish(cfg, client)
            self.assertEqual(self.relay.held_for("b"), 0)
            with patch("fleet_accounts.time.time", return_value=retry_at + 1):
                fleet_accounts.Publisher().publish(cfg, client)
        self.assertTrue(wait_for(lambda: json.loads(snap.read_text())["issued_ns"] > issued, 8))
        print("PASS bounded offline probes across restarts, opt-out sends nothing, legacy backoff and renewals",
              flush=True)

    def test_quiet_peer_probes_are_bounded_over_a_week(self):
        self.configure(self.a, self.b)
        self.settings(self.a, *("example-%03d@example.invalid" % n for n in range(256)))
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            now = time.time()
            for hour in range(7 * 24):
                with patch("fleet_accounts.time.time", return_value=now + hour * 3600):
                    fleet_accounts.Publisher().publish(cfg, client)
        wires = self.queued_wires(self.b)
        self.assertEqual(len(wires), 8)
        self.assertLess(sum(len(json.dumps(wire)) for wire in wires), 200000)
        self.assertEqual(len({wire["id"] for wire in wires}), 8)

    def test_join_keeps_claim_opt_out(self):
        self.configure(self.a, self.b, self.c, excluded=(self.b,))
        self.settings(self.a, LOCAL)
        self.a.fleet("relay", "join", "--name", "a", "--endpoint", self.relay.url,
                     "--no-tools", "--peer", "b=%s:ROUTE" % self.b.pub)
        self.start(self.a)
        self.assertTrue(wait_for(lambda: self.relay.held_for("c") == 1, 8))
        self.assertEqual(self.relay.held_for("b"), 0)
        self.assertIs(json.loads(Path(self.a.state, "relay.json").read_text())["peers"]["b"]["account_claims"], False)

    def test_offline_agent_records_hand_opt_out(self):
        self.a.configure([(self.b, [])])
        self.start(self.a)
        self.relay.stop()
        path = Path(self.a.state, "relay.json")
        config = json.loads(path.read_text())
        config["peers"]["b"]["account_claims"] = False
        updated = path.with_suffix(".new")
        updated.write_text(json.dumps(config))
        updated.replace(path)
        exclusions = Path(self.a.state, "relay", "account-claims", "exclusions.json")
        self.assertTrue(wait_for(exclusions.is_file, 8), self.a.log())
        self.assertEqual(json.loads(exclusions.read_text())["names"], ["b"])

    def test_relay_inspection_records_hand_opt_out(self):
        for fleet, peer, args, stdout in ((self.a, self.b, ("check",), "relay.json OK"),
                                         (self.b, self.a, ("peer", "a"), "peer a: files=")):
            self.configure(fleet, peer, excluded=(peer,))
            path = Path(fleet.state, "relay", "account-claims", "exclusions.json")
            with self.subTest(args=args, destination="writable"):
                result = fleet.fleet("relay", *args)
                self.assertIn(stdout, result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertTrue(path.is_file())
                self.assertEqual(json.loads(path.read_text())["names"], [peer.name])
            path.unlink(missing_ok=True)
            path.mkdir(parents=True)  # An unwritable destination, including under root.
            with self.subTest(args=args, destination="unwritable"):
                result = fleet.fleet("relay", *args)
                self.assertIn(stdout, result.stdout)
                self.assertIn("cannot record account claim exclusions", result.stderr)

    def test_late_activation_gets_a_fresh_envelope(self):
        self.configure(self.a, self.b)
        self.b.configure([(self.a, [])])
        self.settings(self.a, LOCAL)
        self.start(self.b)
        self.start(self.a)
        cursor = Path(self.b.state, "relay", "recv.cursor")
        self.assertTrue(wait_for(cursor.is_file, 8), self.b.log())
        outgoing = self.cache(self.a, self.b, "outgoing.json")
        dropped = json.loads(outgoing.read_text())["wire"]["id"]
        self.settings(self.b, OTHER)
        self.expect(self.a, OTHER, "owner", "b")
        self.expect(self.b, LOCAL, "owner", "a")
        cache = self.cache(self.b, self.a, "snapshot.json")
        self.assertTrue(cache.is_file())
        now = json.loads(outgoing.read_text())
        self.assertNotEqual((now.get("wire") or {}).get("id"), dropped)

    def test_join_exclusion_survives_rename_and_removal(self):
        self.configure(self.a, self.b, excluded=(self.b,))
        self.settings(self.a, LOCAL)
        path = Path(self.a.state, "relay.json")
        join = ("relay", "join", "--name", "a", "--endpoint", self.relay.url, "--no-tools")
        renamed = self.a.fleet(*join, "--peer", "c=" + self.b.pub)
        self.assertIn("kept peer c excluded from account claims", renamed.stdout)
        doc = json.loads(path.read_text())
        self.assertIs(doc["peers"]["c"]["account_claims"], False)
        rotated = self.a.fleet(*join, "--peer", "b=" + self.c.pub, "--peer", "d=" + self.c.pub)
        self.assertIn("kept peer d excluded from account claims", rotated.stdout)
        doc["peers"] = {}
        path.write_text(json.dumps(doc))
        self.a.fleet(*join, "--peer", "b=" + self.b.pub, "--peer", "c=" + self.b.pub, "--peer", "e=" + self.c.pub)
        doc = json.loads(path.read_text())
        for peer in doc["peers"].values():
            self.assertIs(peer["account_claims"], False)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            fleet_accounts.Publisher().publish(fleet_relay.load_config(), client)
            self.assertEqual([self.relay.held_for("b"), self.relay.held_for("c")], [0, 0])
            doc["peers"]["b"]["account_claims"] = True
            path.write_text(json.dumps(doc))
            fleet_accounts.Publisher().publish(fleet_relay.load_config(), client)
        self.assertEqual([self.relay.held_for("b"), self.relay.held_for("c")], [1, 0])

    @unittest.skipIf(os.geteuid() == 0, "root can read the intentionally inaccessible directory")
    def test_unreadable_policy_leaves_ordinary_relay_running(self):
        self.a.configure([(self.b, ["ROUTE"])])
        root = Path(self.a.state, "relay", "account-claims")
        root.mkdir(parents=True)
        root.chmod(0)
        self.addCleanup(root.chmod, 0o700)
        self.send_wire(self.b, self.a, self.claim(self.b, self.a, OTHER))
        for seq in (1, 2):
            self.send_wire(self.b, self.a, {"kind": "msg", "seq": seq, "from_lane": "ROUTE",
                                           "to_lane": "ROUTE", "text": "policy test %d" % seq})
        self.start(self.a)
        self.assertTrue(wait_for(lambda: any(row.get("text") == "policy test 2"
                                            for row in self.a.inbox("ROUTE")), 8))
        self.assertTrue(wait_for(lambda: self.a.status() == "ok", 8))
        self.assertTrue(wait_for(lambda: self.relay.held_for("b") == 2, 8))
        log = Path(self.a.state, "log", "fleet.log").read_text()
        self.assertEqual(log.count("cannot read account claim policy"), 1)

    def test_clock_correction_unblocks_retry_and_replacement(self):
        self.configure(self.a, self.b)
        self.settings(self.a, LOCAL)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            sender = fleet_accounts.Publisher()
            now = time.time()
            with patch("fleet_accounts.time.time", return_value=now + 2 * 3600):
                sender.publish(cfg, client)
            outgoing = self.cache(self.a, self.b, "outgoing.json")
            skewed = json.loads(outgoing.read_text())
            with patch("fleet_accounts.time.time", return_value=now):
                sender.publish(cfg, client)
            corrected = json.loads(outgoing.read_text())
            self.assertNotEqual(corrected["wire"]["id"], skewed["wire"]["id"])
            self.assertLessEqual(corrected["retry_at"], now + 3600)
            corrected.update(retry_at=now, replace_at=now + 2 * 86400)
            outgoing.write_text(json.dumps(corrected))
            with patch("fleet_accounts.time.time", return_value=now):
                sender.publish(cfg, client)
            self.assertNotEqual(json.loads(outgoing.read_text())["wire"]["id"], corrected["wire"]["id"])

    def test_agent_reads_opt_out_before_next_send(self):
        self.a.configure([(self.b, ["ROUTE"])])
        self.settings(self.a, LOCAL)
        self.start(self.a)
        self.assertTrue(wait_for(lambda: self.relay.held_for("b") == 1, 8))
        client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.b.token)
        client.ack(client.recv("", 0)["cursor"])
        path = Path(self.a.state, "relay.json")
        doc = json.loads(path.read_text())
        doc["peers"]["b"]["account_claims"] = False
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc))
        tmp.replace(path)
        self.send_wire(self.b, self.a, self.claim(self.b, self.a, OTHER))
        self.send_wire(self.b, self.a, {"kind": "msg", "seq": 1, "from_lane": "ROUTE",
                                       "to_lane": "ROUTE", "text": "ordinary opt-out control"})
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.assertTrue(wait_for(lambda: client.recv("", 0)["messages"], 8))
        messages = client.recv("", 0)["messages"]
        self.assertEqual(len(messages), 1, "only the ordinary message receipt should be sent")
        wire = messages[0]
        with patch.dict(os.environ, {"FLEET_STATE": self.b.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            inner = fleet_seal.open_item(key, "b", fleet_relay._roster(cfg),
                                         {k: v for k, v in wire.items() if k != "cursor"})
        self.assertEqual((inner["kind"], inner["status"]), ("ack", "delivered"))
        control = self.a.inbox("ROUTE")
        self.assertTrue(any(row.get("text") == "ordinary opt-out control" for row in control))
        peer_state = Path(self.a.state, "relay", "account-claims", "b")
        self.assertFalse(list(peer_state.glob("*/snapshot.json")))

    def test_receipt_reschedules_renewal_and_stale_retry(self):
        self.configure(self.a, self.b)
        self.settings(self.a, LOCAL)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            sender = fleet_accounts.Publisher()
            sender.publish(cfg, client)
            outgoing = self.cache(self.a, self.b, "outgoing.json")
            first = json.loads(outgoing.read_text())
            now = time.time() + 480
            first.update(retry_at=now + 3600, delay=3600)
            outgoing.write_text(json.dumps(first))
            receipt = {"status": "delivered", "of": first["wire"]["id"]}
            with patch("fleet_accounts.time.time", return_value=now):
                self.assertTrue(fleet_accounts.acknowledge(cfg, "b", receipt, key))
            self.assertEqual(json.loads(outgoing.read_text())["retry_at"], now + 60)
            with patch("fleet_accounts.time.time", return_value=now + 60):
                sender.publish(cfg, client)
            second = json.loads(outgoing.read_text())
            stale = {"status": "refused", "of": second["wire"]["id"],
                     "detail": "account claim snapshot outside lease window"}
            now += 660
            second.update(retry_at=now + 3600, delay=3600)
            outgoing.write_text(json.dumps(second))
            with patch("fleet_accounts.time.time", return_value=now):
                self.assertTrue(fleet_accounts.acknowledge(cfg, "b", stale, key))
                sender.publish(cfg, client)
            third = json.loads(outgoing.read_text())
            self.assertNotEqual(third["wire"]["id"], second["wire"]["id"])

    def test_clock_correction_after_delivered_receipt_renews_promptly(self):
        self.configure(self.a, self.b)
        self.settings(self.a, LOCAL)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            sender = fleet_accounts.Publisher()
            now = time.time()
            sender.publish(cfg, client)
            first = self.queued_wire(self.b)
            receipt = {"status": "delivered", "of": first["id"]}
            with patch("fleet_accounts.time.time", return_value=now + 20 * 60):
                self.assertTrue(fleet_accounts.acknowledge(cfg, "b", receipt, key))
            with patch("fleet_accounts.time.time", return_value=now):
                sender.publish(cfg, client)
            wires = self.queued_wires(self.b)
            self.assertEqual(len(wires), 2)
            self.assertNotEqual(wires[1]["id"], first["id"])

    def test_oversized_stored_delays_do_not_stall_claims(self):
        self.settings(self.a, LOCAL)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            sender = fleet_accounts.Publisher()
            now = int(time.time())
            with patch("fleet_accounts.time.time", return_value=now):
                sender.publish(cfg, client)
                for peer, status, seconds in ((self.b, "delivered", 10**9), (self.c, "refused", 86400)):
                    first = self.queued_wire(peer)
                    receipt = {"status": status, "of": first["id"]}
                    self.assertTrue(fleet_accounts.acknowledge(cfg, peer.name, receipt, key))
                    path = self.cache(self.a, peer, "outgoing.json")
                    state = json.loads(path.read_text())
                    state.update(delay=seconds, retry_at=now + seconds)
                    path.write_text(json.dumps(state))
                sender.publish(cfg, client)

            for peer in (self.b, self.c):
                with self.subTest(peer=peer.name):
                    wires = self.queued_wires(peer)
                    self.assertEqual(len(wires), 2)
                    self.assertNotEqual(wires[0]["id"], wires[1]["id"])
                    updated = json.loads(self.cache(self.a, peer, "outgoing.json").read_text())
                    self.assertEqual(updated["retry_at"], now + 3600)
                    self.assertEqual(updated["delay"], 3600)

    def test_undersized_stored_delays_rebuild_normal_backoff(self):
        self.settings(self.a, LOCAL)
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            key = fleet_relay.relay_key(cfg)
            client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            sender = fleet_accounts.Publisher()
            now = int(time.time())
            with patch("fleet_accounts.time.time", return_value=now):
                sender.publish(cfg, client)
                self.assertTrue(fleet_accounts.acknowledge(
                    cfg, self.c.name, {"status": "refused", "of": self.queued_wire(self.c)["id"]}, key
                ))

            paths = {peer.name: self.cache(self.a, peer, "outgoing.json") for peer in (self.b, self.c)}
            original = {name: json.loads(path.read_text()) for name, path in paths.items()}
            for delay in (0, 0.001):
                with self.subTest(delay=delay):
                    for name, path in paths.items():
                        path.write_text(json.dumps(dict(original[name], delay=delay, retry_at=now)))
                    with patch("fleet_accounts.mesh.log") as log, patch.object(client, "send", wraps=client.send) as send:
                        with patch("fleet_accounts.time.time", return_value=now):
                            sender.publish(cfg, client)
                        for name, path in paths.items():
                            with self.subTest(delay=delay, peer=name):
                                state = json.loads(path.read_text())
                                self.assertEqual(state["retry_at"], now + 60)
                                self.assertEqual(state["delay"], 120)
                                log.assert_any_call(
                                    f"relay: account claims for {name}: outgoing.json is damaged; rebuilding retry state"
                                )
                        self.assertEqual(send.call_count, 2)
                        for elapsed in (1, 30, 59):
                            with patch("fleet_accounts.time.time", return_value=now + elapsed):
                                sender.publish(cfg, client)
                        self.assertEqual(send.call_count, 2)
                        with patch("fleet_accounts.time.time", return_value=now + 60):
                            sender.publish(cfg, client)
                        self.assertEqual(send.call_count, 4)
                        for path in paths.values():
                            self.assertEqual(json.loads(path.read_text())["retry_at"], now + 180)

    def test_clock_correction_after_skew_refusal_keeps_normal_backoff(self):
        self.settings(self.a, LOCAL)
        now = int(time.time())
        for minutes, peer in ((20, self.b), (50, self.c)):
            with self.subTest(minutes=minutes), patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
                self.configure(self.a, peer)
                cfg = fleet_relay.load_config()
                client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
                sender = fleet_accounts.Publisher()
                skewed = now + minutes * 60
                with patch("fleet_accounts.time.time", return_value=skewed), patch(
                    "fleet_accounts.time.time_ns", return_value=skewed * 10**9
                ):
                    sender.publish(cfg, client)
                first = self.queued_wire(peer)
                with patch.dict(os.environ, {"FLEET_STATE": peer.state}):
                    receiver = fleet_relay.load_config()
                    result = fleet_relay.receive(receiver, first)
                    self.assertEqual(result["status"], "refused")
                    self.assertIn("Timestamp outside acceptance window", result["detail"])
                    (_, receipt), = fleet_relay.read_items()
                    self.assertEqual(receipt["of"], first["id"])
                    wire = fleet_relay.seal(receiver, receipt)
                with patch("fleet_accounts.time.time", return_value=skewed):
                    self.assertEqual(fleet_relay.receive(cfg, wire)["status"], "acked")
                outgoing = self.cache(self.a, peer, "outgoing.json")
                retry = json.loads(outgoing.read_text())
                self.assertTrue(retry["refused"])
                self.assertEqual(retry["retry_at"], skewed + 120)
                with patch("fleet_accounts.time.time", return_value=retry["retry_at"] - 1):
                    sender.publish(cfg, client)
                self.assertEqual(json.loads(outgoing.read_text()), retry)
                self.assertEqual(self.queued_wires(peer), [first])

                with patch("fleet_accounts.time.time", return_value=now):
                    sender.publish(cfg, client)
                wires = self.queued_wires(peer)
                self.assertEqual(len(wires), 2, "clock correction should send a fresh claim immediately")
                renewed = wires[1]
                self.assertNotEqual(renewed["id"], first["id"])
                with patch.dict(os.environ, {"FLEET_STATE": peer.state}):
                    self.assertEqual(fleet_relay.receive(receiver, renewed)["status"], "stored")
                self.expect(peer, LOCAL, "owner", "a")

    def test_peer_state_errors_do_not_starve_other_traffic(self):
        self.settings(self.a, LOCAL)
        self.start(self.a)
        self.send_wire(self.b, self.a, self.claim(self.b, self.a, OTHER))
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.stop(self.a)
        checkpoint = self.cache(self.a, self.b, "checkpoint.json")
        checkpoint.unlink()
        checkpoint.mkdir()
        b_state = self.cache(self.a, self.b, "outgoing.json")
        b_state.write_text('{"retry_at":"invalid"}')
        c_state = self.cache(self.a, self.c, "outgoing.json")
        c_state.write_text("broken")
        cfg_path = Path(self.a.state, "relay.json")
        cfg_doc = json.loads(cfg_path.read_text())
        cfg_doc["peers"]["c"]["allow"] = ["ROUTE"]
        cfg_path.write_text(json.dumps(cfg_doc))
        self.send_wire(self.b, self.a, self.claim(self.b, self.a, OTHER))
        self.send_wire(self.c, self.a, self.claim(self.c, self.a, SHARED))
        control = "ordinary relay test control"
        self.send_wire(self.c, self.a, {"kind": "msg", "seq": 1, "from_lane": "ROUTE",
                                       "to_lane": "ROUTE", "text": control})
        self.start(self.a)
        self.assertTrue(wait_for(lambda: any(row.get("text") == control for row in self.a.inbox("ROUTE")), 8))

        self.expect(self.a, SHARED, "incomplete", missing=["b"])
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        self.assertTrue(wait_for(lambda: "wire" in json.loads(c_state.read_text()), 8))
        self.assertIn("wire", json.loads(b_state.read_text()))
        self.send_wire(self.b, self.a, self.claim(self.b, self.a, OTHER))
        self.assertTrue(wait_for(lambda: self.relay.held_for("a") == 0, 8))
        log = Path(self.a.state, "log", "fleet.log").read_text()
        self.assertEqual(log.count("checkpoint.json is unreadable; restore it from a trusted backup"), 1)
        for name in ("b", "c"):
            self.assertEqual(log.count(
                "account claims for %s: outgoing.json is damaged; rebuilding retry state" % name), 1)
        self.assertEqual(self.a.status(), "ok")

    def test_receipts_do_not_grow_permanent_outbox(self):
        self.configure(self.a, self.b)
        with patch.dict(os.environ, {"FLEET_STATE": self.b.state}):
            cfg = fleet_relay.load_config()
            claim = self.claim(self.b, self.a, SHARED)
            wires = [fleet_relay.seal(cfg, {"id": secrets.token_hex(16), "to": "a",
                                           **claim, "issued_ns": claim["issued_ns"] + n}) for n in range(32)]
        with patch.dict(os.environ, {"FLEET_STATE": self.a.state}):
            cfg = fleet_relay.load_config()
            for wire in wires:
                self.assertEqual(fleet_relay.receive(cfg, wire)["status"], "stored")
            self.assertFalse(Path(self.a.state, "relay", "outbox.jsonl").exists())
            receipt = self.cache(self.a, self.b, "receipt.json")
            self.assertEqual(json.loads(receipt.read_text())["of"], wires[-1]["id"])
            relay_client = fleet_relay_agent.HttpRelayClient(self.relay.url, self.a.token)
            fleet_accounts.Publisher().publish(cfg, relay_client)
            self.assertFalse(receipt.exists())
        self.assertEqual(self.relay.held_for("b"), 2)  # One receipt and one new empty claim.

    def test_missing_settings_requires_explicit_withdrawal(self):
        self.configure(self.a, self.b)
        self.settings(self.a, LOCAL)
        self.settings(self.b, LOCAL)
        self.start(self.a)
        self.start(self.b)
        self.expect(self.a, LOCAL, "conflict")
        path = Path(self.a.state, "accounts.json")
        path.unlink()
        self.expect(self.a, LOCAL, "unreadable", reason="account settings file is missing")
        self.settings(self.a)
        self.expect(self.a, LOCAL, "owner", "b")

    def test_standalone_local_account(self):
        self.settings(self.a, LOCAL)
        Path(self.a.state, "relay.json").unlink()
        self.expect(self.a, LOCAL, "local")
        self.expect(self.a, OTHER, "unknown")

    def test_closed_stdin_returns_unreadable(self):
        closed = subprocess.run(["sh", "-c", 'exec 0<&-; exec "$@"', "closed-stdin", FLEET, "relay",
                                 "account-owner"], env=self.a.env, capture_output=True, timeout=5)
        self.assertEqual((closed.returncode, closed.stderr), (0, b""))
        self.assertEqual(json.loads(closed.stdout), {"status": "unreadable", "owner": None})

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
