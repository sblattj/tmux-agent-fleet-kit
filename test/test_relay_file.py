"""Relay file transfers (issue #335): payloads over the relay's 64 KiB message cap, two fleets over the fake relay.

The fake relay refuses any body over 64 KiB with 413, like both real relays, and can lose a send on the wire.

  red  : a 1 MiB message is refused by the cap (RELAY-ACK refused, HTTP 413); this is why send-file exists
  1 MiB: a directory with nested files, 1 MiB in all, crosses in chunks under the cap; the drop dir holds the same
         bytes under the same names, index.jsonl names it, the lane gets a RELAY-FILE notice, the sender a
         RELAY-FILE-ACK delivered
  drop : one chunk lost on the wire: nothing is in the drop dir while it is missing (never a partial delivery), the
         receiver asks for it, the sender resends it, and the payload lands whole
  plus : a lost manifest, a duplicated chunk, the resend bound, files off for a peer, a lane off the allowlist, bad
         names, the size cap, and the CLI verb.

Run: python3 -m unittest test/test_relay_file.py
"""
import base64
import builtins
import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, HERE)

import fleet_accounts  # noqa: E402
import fleet_relay as relay  # noqa: E402
import fleet_seal  # noqa: E402
from fleet_relay_agent import Agent, Unreachable  # noqa: E402
import fleet_relay_file as rfile  # noqa: E402
from relay_fake import BODY_LIMIT, FakeClient  # noqa: E402
from test_relay import Fleet, RelayBase, mesh  # noqa: E402

MIB = 1024 * 1024


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


def make_tree(root, total=MIB):
    """A made-up call folder: a few text files and a nested dir, `total` bytes in all. Returns {name: bytes}."""
    sizes = [("call-0001/transcript.md", total // 2), ("call-0001/lines.jsonl", total // 4),
             ("call-0001/notes/summary.md", total // 8)]
    sizes.append(("call-0001/notes/speakers.json", total - sum(s for _, s in sizes)))
    out = {}
    for i, (name, size) in enumerate(sizes):
        data = (hashlib.sha256(name.encode()).digest() * (size // 32 + 1))[:size]
        data = bytes((b + i) % 256 for b in data)
        path = os.path.join(root, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        out[name] = data
    return out


class FileBase(RelayBase):
    def setUp(self):
        RelayBase.setUp(self)
        self.src = os.path.join(self.tmp, "src")
        os.makedirs(self.src)
        for k in ("FLEET_RELAY_FILE_NACK_S", "FLEET_RELAY_FILE_RETRY_S", "FLEET_RELAY_FILE_ROUNDS",
                  "FLEET_RELAY_FILE_MAX", "FLEET_RELAY_DROP", "FLEET_RELAY_FILE_WINDOW"):
            os.environ.pop(k, None)

    def send_file(self, paths, to="cx@bravo", frm="alice"):
        with self.at(self.a):
            return rfile.send_file(frm, to, paths)

    def drop_root(self):
        return os.path.join(self.b.state, "relay", "files")

    def dropped(self, xfer):
        root = os.path.join(self.drop_root(), "alpha", xfer)
        out = {}
        for d, _, files in os.walk(root):
            for fn in files:
                if fn == ".relay-manifest.json":
                    continue
                p = os.path.join(d, fn)
                with open(p, "rb") as f:
                    out[os.path.relpath(p, root).replace(os.sep, "/")] = f.read()
        return out

    def state(self, xfer):
        with self.at(self.a):
            return rfile.transfer_state(xfer)

    def run_rounds(self, xfer, limit=40):
        for _ in range(limit):
            self.pump(self.a)
            self.pump(self.b)
            if (self.state(xfer) or {}).get("state") in ("delivered", "failed"):
                return self.state(xfer)
        return self.state(xfer)


class SimulatedStop(BaseException):
    pass


class TestExpiredEnvelopes(FileBase):
    def old_traffic(self):
        now = int(time.time())
        old = now - 30 * 3600
        for fleet in (self.a, self.b):
            path = Path(fleet.state, "relay.json")
            config = json.loads(path.read_text())
            config["self"]["account_claims"] = True
            for peer in config["peers"].values():
                peer["allow"].append("LIVE-INTAKE")
            path.write_text(json.dumps(config))

        data = Path(self.src, "ordinary.txt")
        data.write_bytes(b"ordinary file")
        transcript = Path(self.src, rfile.LIVE_TRANSCRIPT)
        transcript.write_text(json.dumps({"version": 1, "call_id": "01234567-89ab-cdef-0123-456789abcdef",
                                          "seq": 0, "event": "start",
                                          "time": "2020-01-01T00:00:00Z"}) + "\n")
        with patch.object(time, "time", return_value=old), patch.object(time, "time_ns", return_value=old * 10**9), \
                patch.object(rfile, "inbox_enabled", return_value=True):
            self.send(self.a, "alice", "cx@bravo", "old text")
            file_xfer = self.send_file([str(data)])["xfer"]
            live_xfer = self.send_file([str(transcript)], to="LIVE-INTAKE@bravo")["xfer"]
            with self.at(self.a):
                relay._append_item({"kind": fleet_accounts.KIND, "to": "bravo", "issued_ns": old * 10**9,
                                    "id": "a" * 32, "claims": []})
            self.pump(self.a)
            # Both controls apply to an existing sender before it receives the final file receipt.
            with self.at(self.b):
                config = relay.load_config()
                rfile._queue(config, "alpha", {"kind": "file-nack", "xfer": file_xfer,
                                                "missing": [0], "got": 0})
                rfile._queue(config, "alpha", {"kind": "file-progress", "xfer": file_xfer, "got": 1})
            received = self.pump(self.b)["received"]
            results = {result["id"]: result["status"] for result in received}
            received = self.pump(self.a)["received"]
            results.update((result["id"], result["status"]) for result in received)
        fleets = {fleet.name: fleet for fleet in (self.a, self.b)}
        by_kind = {}
        for wire in self.relay.sent:
            receiver, sender = fleets[wire["to"]], fleets[wire["from"]]
            inner = fleet_seal.open_item(receiver.key, receiver.name, {sender.name: fleet_seal.b64_decode(sender.pub(), 32)}, wire, now=old)
            kind = inner["kind"]
            if inner.get("xfer") == live_xfer and kind in ("file-manifest", "file-chunk"):
                kind = "live-" + kind
            if wire["id"] in results:
                by_kind.setdefault(kind, (receiver, wire, inner, results[wire["id"]]))
        expected = {"msg": "delivered", "ack": "acked", "file-manifest": "partial", "file-chunk": "delivered",
                    "file-ack": "acked", "file-nack": "resend", "file-progress": "progress",
                    "live-file-manifest": "partial", "live-file-chunk": "partial",
                    "live-intake-capability": "acked", fleet_accounts.KIND: "stored"}
        self.assertEqual({kind: entry[3] for kind, entry in by_kind.items()}, expected)
        self.assertEqual(self.dropped(file_xfer), {data.name: data.read_bytes()})
        self.assertEqual(self.state(file_xfer)["state"], "delivered")
        self.assertEqual(self.texts(self.b, "cx").count("old text"), 1)
        return now, by_kind

    def test_skipped_control_record_does_not_repeat_a_file_request(self):
        data = Path(self.src, "retry.txt")
        data.write_bytes(b"one request")
        xfer = self.send_file([str(data)])["xfer"]
        self.pump(self.a)
        # Leave only the request in flight, with no completed file or receipt.
        self.relay.queues["bravo"].clear()
        with self.at(self.b):
            rfile._queue(relay.load_config(), "alpha",
                         {"kind": "file-nack", "xfer": xfer, "missing": [0], "got": 0})
        self.pump(self.b)
        request, = (wire for wire in self.relay.sent if wire["from"] == "bravo")
        now = time.time()
        real_append = mesh._append_line

        def blocked_ledger(path, entry):
            if Path(path).parent.name == "seen-control":
                raise PermissionError(errno.EACCES, "control ledger temporarily unwritable")
            return real_append(path, entry)

        with patch.object(mesh, "_append_line", side_effect=blocked_ledger):
            received, = self.pump(self.a)["received"]
            self.assertEqual(received["status"], "resend")
            with patch.object(time, "time", return_value=now + 60):
                self.pump(self.a)
            self.assertEqual(self.state(xfer)["rounds"], 1)
        # Its record was skipped, so a replay after the window is refused like any unknown item.
        with self.at(self.a), patch.object(time, "time", return_value=now + 30 * 3600):
            self.assertEqual(relay.receive(relay.load_config(), request)["status"], "refused")
        self.assertEqual(self.state(xfer)["rounds"], 1)

    def break_control_ledger(self):
        """A directory in the ledger's place: no user can append to it or read it, root included."""
        path = Path(self.b.state, "relay", "seen-control", "alpha.jsonl")
        path.mkdir(parents=True)
        return path

    def test_unwritable_control_ledger_does_not_stop_intake(self):
        self.break_control_ledger()
        data = Path(self.src, "large.bin")
        data.write_bytes(b"x" * (6 * rfile.CHUNK))
        with patch.object(relay, "RETRY_MAX_ITEMS", 2), patch.object(mesh, "log") as log:
            xfer = self.send_file([str(data)])["xfer"]
            self.send(self.a, "alice", "cx@bravo", "text behind the file")
            self.assertEqual(self.run_rounds(xfer)["state"], "delivered")
        self.assertEqual(self.dropped(xfer), {data.name: data.read_bytes()})
        self.assertEqual(self.texts(self.b, "cx").count("text behind the file"), 1)
        with self.at(self.b):
            self.assertEqual(relay._retry_items("alpha"), ([], set()))
        skipped = [call.args[0] for call in log.call_args_list if "control record" in call.args[0]]
        wires = {wire["id"] for wire in self.relay.sent if wire["from"] == "alpha"}
        self.assertTrue(skipped)
        self.assertEqual(len(skipped), len({wid for wid in wires for line in skipped if wid in line}))

    def test_control_held_by_an_earlier_version_is_settled_with_an_unwritable_ledger(self):
        self.break_control_ledger()
        wid = "c" * 32
        with self.at(self.b):
            path = Path(relay.relay_dir("retry", "alpha", wid + ".json"))
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"id": wid, "first": time.time(), "retry_at": 0, "receipt": False,
                                        "accepted": True, "wire": {"id": wid, "from": "alpha", "ts": 1}}))
        self.pump(self.b)
        self.assertFalse(path.exists())

    def test_expired_envelope_with_an_unreadable_control_ledger_does_not_stop_intake(self):
        now = int(time.time())
        with patch.object(time, "time", return_value=now - 30 * 3600):
            self.send(self.a, "alice", "cx@bravo", "too old")
            self.pump(self.a)
        self.break_control_ledger()
        self.send(self.a, "alice", "cx@bravo", "still current")
        self.pump(self.a)
        statuses = [result["status"] for result in self.pump(self.b)["received"]]
        self.assertEqual(statuses, ["refused", "held"])  # the current text waits for the old one's place in the order
        os.environ["FLEET_RELAY_GAP_S"] = "0"
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["still current"])

    def replay_expired(self, wire):
        """Receive `wire` again 30 hours later. Returns its status and the receipts that queued."""
        with self.at(self.b), patch.object(time, "time", return_value=time.time() + 30 * 3600):
            before = len(list(relay.read_items()))
            status = relay.receive(relay.load_config(), wire)["status"]
            return status, [item for _, item in relay.read_items()][before:]

    def test_expired_replay_of_a_text_held_for_order_is_not_refused(self):
        self.send(self.a, "alice", "cx@bravo", "first")
        self.send(self.a, "alice", "cx@bravo", "second")
        self.pump(self.a)
        texts = [entry for entry in self.relay.queues["bravo"] if len(entry[1]["id"]) == 32]
        with self.at(self.a):
            ids = [item["id"] for _, item in relay.read_items() if item.get("kind") == "msg"]
        wires = {entry[1]["id"]: entry[1] for entry in texts}
        self.relay.queues["bravo"] = [entry for entry in texts if entry[1]["id"] != ids[0]]
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), [])
        self.assertEqual(self.replay_expired(wires[ids[1]]), ("dropped", []))
        # Control: the text that never arrived is still refused.
        status, receipts = self.replay_expired(wires[ids[0]])
        self.assertEqual((status, [item["of"] for item in receipts]), ("refused", [ids[0]]))
        os.environ["FLEET_RELAY_GAP_S"] = "0"
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["second"])
        self.pump(self.a)
        about = [text for text in self.acks(self.a, "alice") if ids[1] in text]
        self.assertEqual(len(about), 1, about)
        self.assertNotIn(" refused ", about[0])

    def test_expired_replay_of_a_text_waiting_for_storage_is_not_refused(self):
        self.send(self.a, "alice", "cx@bravo", "waits for its mailbox")
        self.pump(self.a)
        with self.at(self.a):
            wid, = [item["id"] for _, item in relay.read_items() if item.get("kind") == "msg"]
        wire, = [entry[1] for entry in self.relay.queues["bravo"] if entry[1]["id"] == wid]
        real_append = mesh._append_line

        def blocked(path, line):
            if os.path.basename(path) == "cx.jsonl":
                raise PermissionError(errno.EACCES, "mailbox temporarily unwritable")
            return real_append(path, line)

        with patch.object(mesh, "_append_line", side_effect=blocked):
            self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), [])
        self.assertEqual(self.replay_expired(wire), ("dropped", []))

    def test_first_delivery_of_expired_envelopes_is_refused_and_logged(self):
        now, cases = self.old_traffic()
        for number, (kind, (receiver, wire, inner, _)) in enumerate(cases.items(), start=1):
            # Same valid payload and logical transfer, but an ID that never reached the receiver.
            with self.subTest(kind=kind), self.at(receiver), patch.object(time, "time", return_value=now), \
                    patch.object(mesh, "log") as log:
                config = relay.load_config()
                sender = self.a if receiver is self.b else self.b
                new_id = "%032x" % number
                header = {name: wire[name] for name in ("v", "from", "to", "ts")}
                unseen = fleet_seal.seal_item(sender.key, fleet_seal.b64_decode(receiver.pub(), 32),
                                              dict(header, id=new_id), inner)
                self.assertEqual(relay.receive(config, unseen)["status"], "refused")
                ack = [item for _, item in relay.read_items() if item.get("of") == new_id]
                self.assertEqual(len(ack), 1)
                self.assertEqual(ack[0]["status"], "refused")
                self.assertIn("Timestamp outside acceptance window", ack[0]["detail"])
                log.assert_called_once()
                self.assertIn("Timestamp outside acceptance window", log.call_args.args[0])

    def test_first_expired_text_reaches_sender_as_refusal(self):
        now = int(time.time())
        with patch.object(time, "time", return_value=now - 30 * 3600):
            self.send(self.a, "alice", "cx@bravo", "receiver was offline")
            self.pump(self.a)
        with patch.object(time, "time", return_value=now):
            self.pump(self.b)
            self.pump(self.a)
        self.assertEqual(self.texts(self.b, "cx"), [])
        receipts = self.acks(self.a, "alice")
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertIn(" refused ", receipt)
        self.assertIn("Timestamp outside acceptance window", receipt)

    def test_expired_replays_of_delivered_envelopes_are_quiet(self):
        now, cases = self.old_traffic()
        for kind, (receiver, wire, _, _) in cases.items():
            with self.subTest(kind=kind), self.at(receiver), patch.object(time, "time", return_value=now), \
                    patch.object(mesh, "log") as log:
                config = relay.load_config()
                items = list(relay.read_items())
                notes = self.texts(receiver, "cx") + self.texts(receiver, "alice")
                self.assertEqual(relay.receive(config, wire)["status"], "dropped")
                log.assert_not_called()
                self.assertEqual(list(relay.read_items()), items)
                self.assertEqual(self.texts(receiver, "cx") + self.texts(receiver, "alice"), notes)


class TestManifestTransportRecovery(FileBase):
    def transfer(self):
        payload = Path(self.src, "short.bin")
        payload.write_bytes(b"manifest retry")
        xfer = self.send_file([str(payload)])["xfer"]
        return payload, xfer

    def assert_delivered_once(self, payload, xfer):
        self.assertEqual(self.state(xfer)["state"], "delivered")
        self.assertEqual(self.dropped(xfer), {payload.name: payload.read_bytes()})
        self.assertEqual(sum(xfer in note for note in self.texts(self.b, "cx")), 1)
        self.assertEqual(sum(xfer in note for note in self.texts(self.a, "alice")), 1)

    def test_manifest_transport_error_retries_without_waiting_for_file_timer(self):
        for error, accepted in ((relay.RelayHTTPError(503), False), (Unreachable("offline"), False),
                                (Unreachable("lost reply"), True)):
            with self.subTest(error=type(error).__name__, accepted=accepted):
                self.tearDown()
                self.setUp()
                payload, xfer = self.transfer()
                now = time.time()

                def broken_send(token, body):
                    if accepted:
                        send(token, body)
                    raise error

                send = self.relay.send
                with patch.object(time, "time", return_value=now):
                    with patch.object(self.relay, "send", side_effect=broken_send):
                        with self.assertRaises(type(error)):
                            self.pump(self.a)
                    for _ in range(3):
                        self.round_trip()
                    self.assert_delivered_once(payload, xfer)

    def test_stop_after_manifest_record_before_send_recovers_once(self):
        payload, xfer = self.transfer()
        now = time.time()
        with patch.object(time, "time", return_value=now), \
                patch.object(self.relay, "send", side_effect=SimulatedStop):
            with self.assertRaises(SimulatedStop):
                self.pump(self.a)
        self.assertEqual(self.relay.sent, [])
        self.round_trip()
        with patch.object(time, "time", return_value=now + rfile.retry_s() + 1):
            for _ in range(3):
                self.round_trip()
        self.assert_delivered_once(payload, xfer)


class TestOrdinaryStorageRecovery(FileBase):
    def setUp(self):
        super().setUp()
        self.clock = time.time()
        self.c = Fleet(self.tmp, "charlie", bytes(range(65, 97)), "test-charlie-token")
        self.relay.admit(self.c.name, self.c.token)
        self.c.configure({"bravo": {"pub": self.b.pub(), "allow": ["bob"]}})
        self.b.configure({fleet.name: {"pub": fleet.pub(), "allow": ["cx", "bob"]}
                          for fleet in (self.a, self.c)})

    def round(self, *fleets):
        with patch.object(time, "time", return_value=self.clock):
            for fleet in fleets:
                self.pump(fleet)

    def send_fixture(self):
        expected = make_tree(self.src, 68000)
        xfer = self.send_file([os.path.join(self.src, "call-0001")])["xfer"]
        self.send(self.a, "alice", "bob@bravo", "alpha text")
        self.send(self.c, "alice", "bob@bravo", "charlie text")
        self.round(self.a, self.c)
        return xfer, expected

    def settle_and_check(self, xfer, expected):
        for _ in range(9):
            self.clock += 60
            self.round(self.a, self.c, self.b)
        self.round(self.a, self.c)
        self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
        self.assertEqual(self.dropped(xfer), expected)
        notes = [text for text in self.texts(self.b, "cx") if text.startswith("RELAY-FILE ")]
        self.assertEqual(len(notes), 1, notes)
        for fleet in (self.a, self.c):
            self.assertEqual(len(self.acks(fleet, "alice")), 1)
            self.assertIn("delivered", self.acks(fleet, "alice")[0])
        acks = [text for text in self.texts(self.a, "alice") if text.startswith("RELAY-FILE-ACK")]
        self.assertEqual(len(acks), 1, acks)
        self.assertIn("%s delivered" % xfer, acks[0])

    def test_advertisement_storage_error_cannot_block_ordinary_traffic(self):
        self.b.configure({fleet.name: {"pub": fleet.pub(), "allow": ["cx", "bob", "LIVE-INTAKE"]}
                          for fleet in (self.a, self.c)})
        write_json = rfile._write_json

        def blocked(path, obj):
            if "/live-advertised/" in path:
                raise OSError(errno.EACCES, "fixture advertisement state is unwritable")
            write_json(path, obj)

        for fleet in (self.a, self.c):
            self.send(fleet, "alice", "bob@bravo", "%s text" % fleet.name)
        self.round(self.a, self.c)
        with patch.object(rfile, "_write_json", blocked):
            for _ in range(3):
                self.round(self.b)
        self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
        with self.at(self.b):
            count = lambda: sum(item["kind"] == "live-intake-capability" for _, item in relay.read_items())
            self.assertEqual(count(), 0)
        self.round(self.b)
        with self.at(self.b):
            self.assertEqual(count(), 2)

    def test_huge_sequence_does_not_block_other_peers_or_files(self):
        with self.at(self.a):
            cfg = relay.load_config()
            body = relay.seal(cfg, {"kind": "msg", "id": "1" * 32, "to": "bravo",
                                    "to_lane": "bob", "from_lane": "alice",
                                    "text": "invalid sequence", "seq": 10 ** 240})
            FakeClient(self.relay, self.a.token).send(body)
        xfer, expected = self.send_fixture()
        received = self.pump(self.b)["received"]
        self.assertEqual([row["status"] for row in received if row["id"] == body["id"]], ["refused"])
        self.settle_and_check(xfer, expected)

    def test_local_capability_state_fault_policy(self):
        for store in ("live-capabilities", "live-advertised"):
            for fault in (b"[1]", b"\xff", "read", "write"):
                with self.subTest(store=store, fault=fault):
                    self.tearDown()
                    self.setUp()
                    self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx", "bob", "LIVE-INTAKE"]},
                                      "charlie": {"pub": self.c.pub(), "allow": ["bob"]}})
                    path = Path(self.b.state, "relay", store, "alpha")
                    path.parent.mkdir(parents=True)
                    if store == "live-capabilities":
                        with self.at(self.a):
                            rfile._queue(relay.load_config(), "bravo", {"kind": "live-intake-capability",
                                         "version": 1, "permitted": True, "generation": "1" * 32})
                    if isinstance(fault, bytes):
                        path.write_bytes(fault)
                    hits = []
                    original_open, original_write = builtins.open, rfile._write_json

                    def read_state(name, mode="r", *args, **kwargs):
                        if fault == "read" and not isinstance(name, int) and Path(name) == path and "r" in mode:
                            hits.append(name)
                            raise PermissionError(errno.EACCES, "fixture read error")
                        return original_open(name, mode, *args, **kwargs)

                    def write_state(name, value):
                        if fault == "write" and Path(name) == path:
                            hits.append(name)
                            raise PermissionError(errno.EACCES, "fixture write error")
                        return original_write(name, value)

                    xfer, expected = self.send_fixture()
                    with patch.object(builtins, "open", read_state), patch.object(rfile, "_write_json", write_state):
                        self.round(self.b, self.a, self.c)
                    if isinstance(fault, bytes):
                        self.assertIn(fault, [p.read_bytes() for p in Path(self.b.state, "relay/damaged").iterdir()])
                    else:
                        self.assertTrue(hits)
                        self.assertFalse(path.exists())
                    self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
                    self.settle_and_check(xfer, expected)
                    self.assertIsInstance(json.loads(path.read_bytes()), dict)

    def test_file_receipt_survives_blocked_notices_at_both_ends(self):
        xfer, expected = self.send_fixture()
        receive = Path(self.b.state, "inbox", "cx.jsonl")
        send = Path(self.a.state, "inbox", "alice.jsonl")
        append = mesh._append_line

        def blocked(path, line):
            if Path(path) in (receive, send):
                raise OSError(errno.EACCES, "fixture mailbox is temporarily unwritable")
            append(path, line)

        with patch.object(mesh, "_append_line", blocked):
            self.round(self.b, self.a)
            self.assertEqual(self.state(xfer)["state"], "delivered")
            self.clock += 7 * 3600
            self.round(self.a, self.b)
            self.assertEqual(self.state(xfer)["state"], "delivered")
        self.settle_and_check(xfer, expected)

    def test_ordinary_storage_faults_recover_after_repair(self):
        for fault in ("stage-full", "drop", "mailbox", "seen", "cursor", "notice", "notice-path", "done"):
            with self.subTest(fault=fault):
                self.tearDown()
                self.setUp()
                xfer, expected = self.send_fixture()
                original_open, append, atomic = os.open, mesh._append_line, mesh._atomic_write
                hit = []

                def opened(path, flags, *args, **kwargs):
                    path = os.fspath(path)
                    if fault == "stage-full" and "/.staging/" in path and path.endswith("/transcript.md"):
                        hit.append(path)
                        raise OSError(errno.ENOSPC, "fixture disk full")
                    return original_open(path, flags, *args, **kwargs)

                def append_line(path, line):
                    suffix = {"seen": "/seen/alpha.jsonl", "mailbox": "/inbox/bob.jsonl",
                              "notice": "/inbox/cx.jsonl", "notice-path": "/inbox/cx.jsonl",
                              "done": "/incoming/alpha/done.jsonl"}.get(fault)
                    if suffix and path.endswith(suffix):
                        hit.append(path)
                        code = errno.ENAMETOOLONG if fault == "notice-path" else errno.EACCES
                        raise OSError(code, os.strerror(code))
                    return append(path, line)

                def atomic_write(path, line):
                    if fault == "cursor" and path.endswith("/recv.cursor"):
                        hit.append(path)
                        raise OSError(errno.EACCES, "fixture unwritable")
                    return atomic(path, line)

                drop = Path(self.drop_root())
                if fault == "drop":
                    drop.mkdir(parents=True)
                    drop.chmod(0o500)
                try:
                    with patch.object(os, "open", opened), patch.object(mesh, "_append_line", append_line), \
                         patch.object(mesh, "_atomic_write", atomic_write):
                        try:
                            self.round(self.b)
                        except (OSError, getattr(relay, "RelayReceiveError", OSError)):
                            pass
                finally:
                    if fault == "drop":
                        drop.chmod(0o700)
                if fault != "drop":
                    self.assertTrue(hit, fault)
                if fault == "stage-full":
                    self.assertFalse((drop / ".staging" / "alpha" / xfer).exists())
                    self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
                self.settle_and_check(xfer, expected)

    def test_torn_ledger_rows_do_not_require_repair(self):
        cases = (
            ("relay/seen/alpha.jsonl", "bravo",
             {"id": "prior", "seq": 0, "status": "delivered", "detail": ""}),
            ("relay/incoming/alpha/done.jsonl", "bravo",
             {"xfer": "prior", "status": "delivered", "detail": ""}),
            ("relay/acked.jsonl", "alpha", {"key": "prior delivered"}),
        )
        torn = b'{"interrupted":'
        for relative, fleet, prior in cases:
            for middle in (False, True):
                with self.subTest(ledger=relative, middle=middle):
                    self.tearDown()
                    self.setUp()
                    state = self.a.state if fleet == "alpha" else self.b.state
                    path = Path(state, relative)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    good = json.dumps(prior).encode() + b"\n"
                    path.write_bytes(torn + b"\n" + good if middle else good + torn)
                    xfer, expected = self.send_fixture()
                    try:
                        self.settle_and_check(xfer, expected)
                    except relay.RelayReceiveError as exc:
                        self.fail("a torn row stopped the relay: %s" % exc)
                    rows = path.read_bytes().splitlines()
                    self.assertIn(torn, rows)
                    self.assertIn(good.rstrip(), rows)
                    copies = list(Path(state, "relay", "damaged").glob("*"))
                    self.assertEqual([copy.read_bytes() for copy in copies], [torn])
                    log = Path(state, "log", "fleet.log").read_text()
                    self.assertEqual(log.count("preserved damaged relay state"), 1)

    def test_bad_utf8_in_inbox_does_not_hide_later_texts(self):
        path = Path(self.b.state, "inbox", "bob.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff")
        xfer, expected = self.send_fixture()
        for _ in range(3):
            self.round(self.b, self.a, self.c)
        with self.at(self.b):
            messages = mesh.read_inbox("bob", all_msgs=True)
        self.assertEqual(sorted(row["text"] for row in messages if row.get("id")),
                         ["alpha text", "charlie text"])
        self.assertEqual(self.dropped(xfer), expected)
        copies = list(Path(self.b.state, "relay", "damaged").glob("*"))
        self.assertEqual([copy.read_bytes() for copy in copies], [b"\xff"])

    def test_damaged_held_sequence_does_not_stop_later_items(self):
        self.send(self.a, "alice", "bob@bravo", "alpha text")
        self.send(self.c, "alice", "bob@bravo", "charlie text")
        held = Path(self.b.state, "relay", "held", "alpha", "2.json")
        held.parent.mkdir(parents=True)
        held.write_bytes(b'{"inner":')
        self.round(self.a, self.c, self.b)
        self.round(self.a, self.c)
        self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
        self.assertFalse(held.exists())
        copies = list(Path(self.b.state, "relay", "damaged").glob("*"))
        self.assertEqual([copy.read_bytes() for copy in copies], [b'{"inner":'])

    def test_damaged_manifest_state_is_rebuilt(self):
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "1"
        os.environ["FLEET_RELAY_FILE_RETRY_S"] = "10000"
        # The first text, manifest, and first two chunks go through. Keeping the
        # sender's quiet timer beyond the test proves the receiver asks again.
        self.relay.drop = {5}
        xfer, expected = self.send_fixture()
        self.round(self.b)
        partial = Path(self.b.state, "relay/incoming/alpha", xfer)
        meta = partial / "meta.json"
        self.assertTrue(meta.stat().st_size)
        torn = b'{"manifest":'
        meta.write_bytes(torn)
        self.settle_and_check(xfer, expected)
        with self.at(self.b):
            self.assertTrue(any(row.get("kind") == "file-nack" and row.get("manifest") is True
                                and row.get("xfer") == xfer for _, row in relay.read_items()))
        copies = list(Path(self.b.state, "relay", "damaged").glob("*"))
        self.assertEqual([copy.read_bytes() for copy in copies], [torn])

    def test_nested_authenticated_item_is_refused_without_blocking_peers(self):
        with self.at(self.a):
            cfg = relay.load_config()
            dumps = json.dumps

            def encode_nested(value, *args, **kwargs):
                return dumps(value, *args, **kwargs).replace('"nested-test"', "[" * 4096 + "]" * 4096)

            with patch.object(relay.fleet_seal.json, "dumps", encode_nested):
                body = relay.seal(cfg, {"kind": "msg", "id": "0" * 32, "to": "bravo", "text": "nested-test"})
            self.relay.send(self.a.token, body)
        xfer, expected = self.send_fixture()
        try:
            self.settle_and_check(xfer, expected)
        except relay.RelayReceiveError as exc:
            self.fail("the authenticated bad item stopped the batch: %s" % exc)
        with self.at(self.b):
            self.assertEqual([row["status"] for _, row in relay.read_items()
                              if row.get("of") == "0" * 32], ["refused"])

    def test_sender_storage_error_retries_without_terminal_failure(self):
        for location in ("payload", "meta.json"):
            with self.subTest(location=location):
                self.tearDown()
                self.setUp()
                expected = make_tree(self.src, 68000)
                xfer = self.send_file([os.path.join(self.src, "call-0001")])["xfer"]
                self.send(self.a, "alice", "bob@bravo", "alpha text")
                self.send(self.c, "alice", "bob@bravo", "charlie text")
                target = Path(self.a.state, "relay", "sending", xfer, location)
                open_file, write = builtins.open, rfile._write_json
                hits = []

                def open_payload(path, *args, **kwargs):
                    if location == "payload" and Path(path) == target:
                        hits.append(path)
                        raise OSError(errno.EIO, "payload temporarily unreadable")
                    return open_file(path, *args, **kwargs)

                def write_progress(path, value):
                    if location == "meta.json" and Path(path) == target:
                        hits.append(path)
                        raise OSError(errno.EIO, "metadata temporarily unwritable")
                    return write(path, value)

                client = FakeClient(self.relay, self.a.token)
                with patch.object(builtins, "open", open_payload), patch.object(rfile, "_write_json", write_progress), \
                        patch.object(client, "recv", wraps=client.recv) as recv, self.at(self.a):
                    relay.pump_once(relay.load_config(), client, wait=25)
                    recv.assert_called_once_with("", 25)
                self.round(self.c, self.b)
                self.assertEqual(hits, [str(target)])
                self.assertIn(self.state(xfer)["state"], ("sending", "sent"))
                self.settle_and_check(xfer, expected)

    def test_sender_unwritable_transfer_waits_across_agent_rounds(self):
        os.environ["FLEET_RELAY_FILE_RETRY_S"] = "10"
        expected = make_tree(self.src, 68000)
        source = os.path.join(self.src, "call-0001")
        xfer = self.send_file([source])["xfer"]
        other = self.send_file([source])["xfer"]
        self.send(self.a, "alice", "bob@bravo", "alpha text")
        self.send(self.c, "alice", "bob@bravo", "charlie text")
        client = FakeClient(self.relay, self.a.token)
        with self.at(self.a):
            agent = Agent(self.a.state, relay.load_config(), client)
        target = Path(self.a.state, "relay", "sending", xfer, "meta.json")
        write = rfile._write_json
        attempts = []

        def deny(path, value):
            if Path(path) == target:
                attempts.append(self.clock)
                raise OSError(errno.EACCES, "transfer state temporarily unwritable")
            return write(path, value)

        recv = client.recv

        def long_poll(after, wait):
            self.clock += 1
            return recv(after, 0)

        def pump(*fleets, poll=False):
            with patch.object(time, "time", side_effect=lambda: self.clock), \
                    patch.object(time, "monotonic", side_effect=lambda: self.clock), self.at(self.a):
                if poll:
                    with patch.object(client, "recv", side_effect=long_poll):
                        agent.pump(25)
                else:
                    agent.pump(25)
                for fleet in fleets:
                    self.pump(fleet)

        def sizes():
            return [sum(p.stat().st_size for p in Path(fleet.state, "relay").rglob("*") if p.is_file())
                    for fleet in (self.a, self.b)]

        with patch.object(rfile, "_write_json", deny):
            pump(self.c, self.b)
            pump(self.c, self.b)
            self.assertEqual(self.state(other)["state"], "delivered")
            self.assertEqual(len(self.acks(self.a, "alice")), 1)
            self.assertEqual(len(self.acks(self.c, "alice")), 1)
            self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
            before, sends = sizes(), self.relay.sends
            for _ in range(40):
                pump(self.b, poll=True)
            self.assertEqual(sizes(), before)
            self.assertEqual(self.relay.sends, sends)
            self.assertEqual(len(attempts), 5)
            self.assertTrue(all(b - a >= rfile.retry_s() for a, b in zip(attempts, attempts[1:])))
            log = Path(self.a.state, "log", "fleet.log").read_text()
            self.assertEqual(log.count("file transfer %s will retry local storage" % xfer), 1)
            self.assertEqual(self.dropped(xfer), {})

        self.clock += 10
        for _ in range(3):
            pump(self.b)
        self.assertEqual(self.dropped(xfer), expected)
        self.assertEqual(sum(xfer in row for row in self.texts(self.b, "cx")), 1)
        receipts = [row for row in self.texts(self.a, "alice") if xfer in row]
        self.assertEqual(len(receipts), 1)
        self.assertIn(" delivered ", receipts[0])

    def test_outbox_torn_tail_preserves_later_messages(self):
        target = Path(self.a.state, "relay", "outbox.jsonl")
        target.parent.mkdir(parents=True, exist_ok=True)
        torn = b'{"interrupted":'
        bad_shape = b'{"kind":"msg","to":"bravo"}'
        target.write_bytes(bad_shape + b"\n" + torn)
        with self.at(self.a):
            self.assertEqual(relay.read_items(), [])
        xfer, expected = self.send_fixture()
        self.settle_and_check(xfer, expected)
        self.assertIn(torn, target.read_bytes().splitlines())
        log = Path(self.a.state, "log", "fleet.log").read_text()
        self.assertEqual(log.count("outbox.jsonl at byte "), 2)
        self.assertIn("outbox.jsonl at byte 0", log)

    def test_refused_transfer_queues_one_receipt_with_blocked_cleanup(self):
        make_tree(self.src, 68000)
        xfer = self.send_file([os.path.join(self.src, "call-0001")], to="blocked@bravo")["xfer"]
        partial = Path(self.b.state, "relay/incoming/alpha", xfer)
        partial.mkdir(parents=True)
        remove = rfile.shutil.rmtree

        def blocked_remove(path, *args, **kwargs):
            if Path(path) != partial:
                return remove(path, *args, **kwargs)

        with patch.object(rfile.shutil, "rmtree", blocked_remove):
            for _ in range(4):
                self.clock += 10
                self.round(self.a, self.b)
        with self.at(self.b):
            receipts = [row["status"] for _, row in relay.read_items()
                        if row.get("kind") == "file-ack" and row.get("xfer") == xfer]
        self.assertEqual(receipts, ["refused"])
        self.assertIn("not on", self.state(xfer)["detail"])

    def test_a_peers_refusal_text_is_one_plain_line_in_the_log(self):
        make_tree(self.src, 68000)
        xfer = self.send_file([os.path.join(self.src, "call-0001")], to="blocked@bravo")["xfer"]
        real = rfile._ack_file

        def rude(cfg, fleet, x, status, detail, **more):
            return real(cfg, fleet, x, status, "marker\x1b]0;title\x07\nrelay: a made-up line", **more)

        with patch.object(rfile, "_ack_file", rude):
            for _ in range(4):
                self.clock += 10
                self.round(self.a, self.b)
        self.assertEqual(self.state(xfer)["state"], "failed")
        log = Path(self.a.state, "log", "fleet.log").read_text()
        line, = [row for row in log.splitlines() if "marker" in row]
        self.assertIn("a made-up line", line)
        self.assertTrue(line.isprintable(), line)

    def test_local_state_fault_matrix(self):
        faults = {"bad byte": b"\xff\n", "odd row": b"[1]\n",
                  "EMFILE": errno.EMFILE, "EACCES": errno.EACCES}
        targets = {
            "receiving inbox": (self.b.name, "inbox/bob.jsonl"),
            "sending inbox": (self.a.name, "inbox/alice.jsonl"),
            "receipt ledger": (self.a.name, "relay/acked.jsonl"),
            "completion ledger": (self.b.name, "relay/incoming/alpha/done.jsonl"),
            "seen ledger": (self.b.name, "relay/seen/alpha.jsonl"),
        }
        for label, (fleet, relative) in targets.items():
            for fault, payload in faults.items():
                with self.subTest(state=label, fault=fault):
                    self.tearDown()
                    self.setUp()
                    state = self.a.state if fleet == self.a.name else self.b.state
                    target = Path(state, relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch()
                    xfer, expected = self.send_fixture()
                    # Start with a valid file so open/read errors are real failures,
                    # rather than another spelling of a missing optional ledger.
                    calls = []

                    def open_state(path, mode="r", *args, **kwargs):
                        if not isinstance(path, int) and Path(path) == target and "r" in mode:
                            calls.append(path)
                            raise OSError(payload, os.strerror(payload))
                        return original_open(path, mode, *args, **kwargs)

                    original_open = builtins.open
                    if isinstance(payload, bytes):
                        target.write_bytes(payload)
                    try:
                        with patch.object(builtins, "open", open_state if isinstance(payload, int) else original_open):
                            for _ in range(10):
                                for peer in (self.b, self.a, self.c):
                                    try:
                                        self.round(peer)
                                    except (OSError, getattr(relay, "RelayReceiveError", OSError),
                                            AttributeError, ValueError):
                                        # The base can stop the entire round. Compare durable
                                        # outcomes after repair, using the same schedule.
                                        pass
                                self.clock += 30
                    finally:
                        if isinstance(payload, bytes):
                            target.write_bytes(target.read_bytes().replace(payload, b"", 1))
                    if isinstance(payload, int):
                        # The base does not read the sender's inbox to deduplicate.
                        self.assertTrue(calls or label == "sending inbox")
                    self.settle_and_check(xfer, expected)

    def test_retry_record_faults_preserve_receipts_and_texts(self):
        for receipt in (False, True):
            for fault in (errno.EMFILE, errno.EACCES, b"\xff", b"[1]"):
                with self.subTest(receipt=receipt, fault=fault):
                    self.tearDown()
                    self.setUp()
                    self.send(self.a, "alice", "bob@bravo", "first alpha")
                    source = self.a if receipt else self.b
                    mailbox = Path(source.state, "inbox", "alice.jsonl" if receipt else "bob.jsonl")
                    append = mesh._append_line

                    def unwritable(path, line):
                        if Path(path) == mailbox:
                            raise OSError(errno.EACCES, "mailbox closed")
                        return append(path, line)

                    self.round(self.a)
                    if receipt:
                        self.round(self.b)
                    with patch.object(mesh, "_append_line", unwritable):
                        try:
                            self.round(source)
                        except OSError:
                            pass
                    content_fault = isinstance(fault, bytes)
                    if not content_fault:
                        self.send(self.a, "alice", "bob@bravo", "second alpha")
                    self.send(self.c, "alice", "bob@bravo", "charlie")
                    self.round(self.a, self.c) if not receipt else self.round(self.c)
                    records = list(Path(source.state, "relay/retry").glob("*/*.json"))
                    target = records[0] if records else None
                    original_open = builtins.open
                    hits = []
                    saved = None
                    if target and content_fault:
                        saved = target.read_bytes()
                        target.write_bytes(fault)

                    def open_state(path, mode="r", *args, **kwargs):
                        if target and not content_fault and not isinstance(path, int) and Path(path) == target \
                                and "r" in mode:
                            hits.append(path)
                            raise OSError(fault, os.strerror(fault))
                        return original_open(path, mode, *args, **kwargs)

                    with patch.object(builtins, "open", open_state):
                        for _ in range(10):
                            self.clock += 30
                            self.round(self.a, self.c, self.b)
                    if target:
                        if content_fault:
                            self.assertTrue(target.with_suffix(".json.damaged").exists())
                            self.assertFalse(target.exists())
                            target.write_bytes(saved)
                        else:
                            self.assertTrue(hits)
                            self.assertTrue(target.exists())
                        self.assertIn("charlie", self.texts(self.b, "bob"))
                    if content_fault:
                        self.send(self.a, "alice", "bob@bravo", "second alpha")
                    for _ in range(10):
                        self.clock += 60
                        self.round(self.a, self.c, self.b)
                    self.assertEqual([t for t in self.texts(self.b, "bob") if t != "charlie"],
                                     ["first alpha", "second alpha"])
                    self.assertEqual(self.texts(self.b, "bob").count("charlie"), 1)
                    self.assertEqual(len(self.acks(self.a, "alice")), 2)
                    self.assertEqual(len(self.acks(self.c, "alice")), 1)

    def test_read_only_sequence_directory_does_not_stop_next_peer_or_file(self):
        xfer, expected = self.send_fixture()
        atomic = mesh._atomic_write

        def cannot_advance(path, content):
            if Path(path).parent.name == "next":
                raise OSError(errno.EACCES, "sequence directory is read-only")
            return atomic(path, content)

        with patch.object(mesh, "_atomic_write", cannot_advance):
            for _ in range(10):
                self.clock += 10
                try:
                    self.round(self.b, self.a, self.c)
                except (OSError, getattr(relay, "RelayReceiveError", OSError)):
                    pass
            self.assertEqual(sorted(self.texts(self.b, "bob")), ["alpha text", "charlie text"])
            self.assertEqual(self.dropped(xfer), expected)
        self.settle_and_check(xfer, expected)

    def test_finished_transfer_queues_one_receipt_with_blocked_cleanup(self):
        xfer, expected = self.send_fixture()
        partial = Path(self.b.state, "relay/incoming/alpha", xfer)
        write = rfile._write_json
        remove = rfile.shutil.rmtree

        def blocked_write(path, value):
            if Path(path).parent == partial and value.get("receipt_queued"):
                raise OSError(errno.EACCES, "completion metadata is read-only")
            return write(path, value)

        def blocked_remove(path, *args, **kwargs):
            if Path(path) != partial:
                return remove(path, *args, **kwargs)

        with patch.object(rfile, "_write_json", blocked_write), patch.object(rfile.shutil, "rmtree", blocked_remove):
            for _ in range(10):
                self.clock += 10
                self.round(self.b, self.a, self.c)
        with self.at(self.b):
            receipts = [item for _, item in relay.read_items() if
                        item.get("kind") == "file-ack" and item.get("xfer") == xfer]
        self.assertEqual(len(receipts), 1)
        self.settle_and_check(xfer, expected)

    def test_file_drop_recovers_from_stop_around_each_completion_write(self):
        points = ("move", "index", "notice", "done", "receipt", "cleanup")
        for point in points:
            for after in (False, True):
                with self.subTest(point=point, after=after):
                    self.tearDown()
                    self.setUp()
                    xfer, expected = self.send_fixture()
                    hit = []

                    def interrupt(function, checkpoint, matches):
                        def run(*args, **kwargs):
                            if point != checkpoint or hit or not matches(*args):
                                return function(*args, **kwargs)
                            hit.append(point)
                            if after:
                                function(*args, **kwargs)
                            raise SimulatedStop()
                        return run

                    append = mesh._append_line
                    for checkpoint, suffix in (("index", "/files/index.jsonl"), ("notice", "/inbox/cx.jsonl"),
                                               ("done", "/incoming/alpha/done.jsonl")):
                        append = interrupt(append, checkpoint, lambda path, _, s=suffix: path.endswith(s))
                    cleanup = interrupt(rfile.shutil.rmtree, "cleanup",
                                        lambda path: os.fspath(path).endswith("/incoming/alpha/" + xfer))
                    move = interrupt(os.rename, "move", lambda _src, dest: dest.endswith("/files/alpha/" + xfer))
                    receipt = interrupt(rfile._ack_file, "receipt", lambda *_: True)
                    with patch.object(mesh, "_append_line", append), patch.object(rfile.shutil, "rmtree", cleanup), \
                         patch.object(os, "rename", move), patch.object(rfile, "_ack_file", receipt):
                        with self.assertRaises(SimulatedStop):
                            self.round(self.b)
                    self.assertEqual(hit, [point])
                    self.settle_and_check(xfer, expected)


class TestRed(FileBase):
    def test_1mib_message_is_refused_by_the_cap(self):
        res = self.send(self.a, "alice", "cx@bravo", "x" * MIB)
        self.assertTrue(res.startswith("relayed"), res)
        self.pump(self.a)
        acks = self.acks(self.a, "alice")
        self.assertEqual(len(acks), 1, acks)
        self.assertIn("refused", acks[0])
        self.assertIn("HTTP 413", acks[0])
        self.assertEqual(self.texts(self.b, "cx"), [])


class TestOneMiB(FileBase):
    def test_1mib_directory_crosses_whole_under_the_cap(self):
        want = make_tree(self.src)
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        self.assertGreaterEqual(meta["manifest"]["size"], MIB)
        self.assertEqual(meta["manifest"]["chunks"], MIB // rfile.CHUNK)
        st = self.run_rounds(meta["xfer"])
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(self.dropped(meta["xfer"]), want)
        self.assertLessEqual(self.relay.largest, BODY_LIMIT)
        self.assertGreater(self.relay.largest, BODY_LIMIT // 2)
        with open(os.path.join(self.drop_root(), "index.jsonl")) as f:
            idx = [json.loads(ln) for ln in f]
        self.assertEqual([r["xfer"] for r in idx], [meta["xfer"]])
        self.assertEqual(idx[0]["from"], "alpha")
        self.assertEqual(idx[0]["from_lane"], "alice")
        notes = [t for t in self.texts(self.b, "cx") if t.startswith("RELAY-FILE ")]
        self.assertEqual(len(notes), 1, notes)
        self.assertIn(os.path.join(self.drop_root(), "alpha", meta["xfer"]), notes[0])
        self.pump(self.a)
        acks = [t for t in self.texts(self.a, "alice") if t.startswith("RELAY-FILE-ACK")]
        self.assertEqual(len(acks), 1, acks)
        self.assertIn("%s delivered cx@bravo" % meta["xfer"], acks[0])
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relay", "sending", meta["xfer"], "payload")))
        self.assertEqual(os.listdir(os.path.join(self.b.state, "relay", "incoming", "alpha")), ["done.jsonl"])

    def test_received_tree_is_private_under_standard_umask(self):
        expected = make_tree(self.src, 640)
        original = os.umask(0o022)
        try:
            transfer = self.send_file([os.path.join(self.src, "call-0001")])
            xfer = transfer["xfer"]
            self.assertEqual(self.run_rounds(xfer)["state"], "delivered")
        finally:
            os.umask(original)
        self.assertEqual(self.dropped(xfer), expected)
        fleet_drop = os.path.join(self.drop_root(), "alpha")
        self.assertEqual(stat.S_IMODE(os.stat(fleet_drop).st_mode), 0o700)
        for directory, _, names in os.walk(os.path.join(fleet_drop, xfer)):
            self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700, directory)
            for name in names:
                path = os.path.join(directory, name)
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)

    def test_relay_sees_ciphertext_only(self):
        want = make_tree(self.src, total=100000)
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        self.run_rounds(meta["xfer"])
        blob = json.dumps(self.relay.sent)
        for name, data in want.items():
            self.assertNotIn(name, blob)
            self.assertNotIn(data[:24].hex(), blob)
        self.assertNotIn("file-chunk", blob)

    def test_several_files_and_an_empty_file(self):
        p1, p2 = os.path.join(self.src, "a.md"), os.path.join(self.src, "empty.txt")
        write(p1, "hello\n")
        write(p2, "")
        meta = self.send_file([p1, p2])
        self.assertEqual(self.run_rounds(meta["xfer"])["state"], "delivered")
        self.assertEqual(self.dropped(meta["xfer"]), {"a.md": b"hello\n", "empty.txt": b""})


class TestRetiredSender(FileBase):
    def test_the_receipt_goes_to_the_successor_once_the_record_can_be_read(self):
        make_tree(self.src, 2000)
        xfer = self.send_file([os.path.join(self.src, "call-0001")], frm="WATCH")["xfer"]
        path = os.path.join(self.a.state, "desks-off.json")
        with open(path, "w") as f:
            f.write("{")
        self.assertEqual(self.run_rounds(xfer)["state"], "delivered")
        self.assertEqual(self.texts(self.a, "WATCH") + self.texts(self.a, "ROUTE"), [], "held while nobody knows")
        with open(path, "w") as f:
            json.dump({"WATCH": {"retired": True}}, f)
        with patch.object(time, "time", return_value=time.time() + 600):
            self.pump(self.a)
            self.pump(self.a)
        self.assertEqual(self.texts(self.a, "WATCH"), [])
        receipt, = self.texts(self.a, "ROUTE")
        self.assertTrue(receipt.startswith("RELAY-FILE-ACK %s delivered" % xfer), receipt)


class TestDroppedChunk(FileBase):
    def test_lost_chunk_is_asked_for_resent_and_never_partial(self):
        want = make_tree(self.src)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "3600"
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        x = meta["xfer"]
        self.relay.drop = {7}  # send 1 is the manifest, so this loses chunk index 5
        for _ in range(4):
            self.pump(self.a)
            self.pump(self.b)
        self.assertEqual(len(self.relay.dropped), 1)
        self.assertEqual(self.state(x)["state"], "sent")
        self.assertFalse(os.path.exists(os.path.join(self.drop_root(), "alpha", x)))
        self.assertEqual(self.texts(self.b, "cx"), [])
        have = os.listdir(os.path.join(self.b.state, "relay", "incoming", "alpha", x, "c"))
        self.assertEqual(len(have), meta["manifest"]["chunks"] - 1)
        self.assertNotIn("5", have)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        st = self.run_rounds(x)
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(st["rounds"], 1)
        self.assertEqual(self.dropped(x), want)
        notes = [t for t in self.texts(self.b, "cx") if t.startswith("RELAY-FILE ")]
        self.assertEqual(len(notes), 1)

    def test_lost_manifest_is_asked_for_and_resent(self):
        want = make_tree(self.src, total=200000)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        self.relay.drop = {1}
        st = self.run_rounds(meta["xfer"])
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(self.dropped(meta["xfer"]), want)

    def test_quiet_receiver_gets_the_manifest_again(self):
        """Lost chunk and lost nack: the sender's retry timer re-sends the manifest, the receiver nacks again."""
        want = make_tree(self.src, total=200000)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "3600"
        os.environ["FLEET_RELAY_FILE_RETRY_S"] = "0"
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        self.relay.drop = {3}
        st = self.run_rounds(meta["xfer"])
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(self.dropped(meta["xfer"]), want)

    def test_duplicated_chunk_lands_once(self):
        want = make_tree(self.src, total=100000)
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        self.pump(self.a)
        self.relay.duplicate("bravo", 1)
        self.relay.duplicate("bravo", 0)
        st = self.run_rounds(meta["xfer"])
        self.assertEqual(st["state"], "delivered")
        self.assertEqual(self.dropped(meta["xfer"]), want)
        self.assertEqual(len([t for t in self.texts(self.b, "cx") if t.startswith("RELAY-FILE ")]), 1)

    def test_resend_bound_ends_in_failed(self):
        make_tree(self.src, total=100000)
        os.environ["FLEET_RELAY_FILE_RETRY_S"] = "0"
        os.environ["FLEET_RELAY_FILE_ROUNDS"] = "2"
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        self.relay.down = False
        self.relay.drop = set(range(1, 1000))  # the far side never hears anything
        st = self.run_rounds(meta["xfer"])
        self.assertEqual(st["state"], "failed", st)
        self.assertIn("after 2 resend rounds", st["detail"])
        acks = [t for t in self.texts(self.a, "alice") if t.startswith("RELAY-FILE-ACK")]
        self.assertEqual(len(acks), 1)
        self.assertIn("failed", acks[0])
        self.assertFalse(os.path.exists(os.path.join(self.drop_root(), "alpha", meta["xfer"])))


class TestStreaming(FileBase):
    """Memory stays flat whatever the size: the sender copies into its spool and reads chunks a block at a time, and
    the receiver streams chunks into the staged files while it hashes (the whole transfer is never in memory)."""

    SIZE = 16 * MIB

    def big(self):
        p = os.path.join(self.src, "big.bin")
        block = hashlib.sha256(b"seed").digest() * (MIB // 32)
        with open(p, "wb") as f:
            for _ in range(self.SIZE // MIB):
                f.write(block)
        return p

    def peak(self, fn):
        tracemalloc.start()
        try:
            out = fn()
            return out, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def test_sender_spools_without_holding_the_file(self):
        p = self.big()
        meta, peak = self.peak(lambda: self.send_file([p]))
        self.assertEqual(meta["manifest"]["size"], self.SIZE)
        self.assertLess(peak, 4 * MIB, "send_file peaked at %d bytes for a %d byte file" % (peak, self.SIZE))

    def test_receiver_completes_without_holding_the_transfer(self):
        p = self.big()
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "3600"
        meta = self.send_file([p])
        x, n = meta["xfer"], meta["manifest"]["chunks"]
        self.relay.drop = {n + 1}  # the last chunk is lost, so every other one is stored first
        for _ in range(n // rfile.PUSH_PER_ROUND + 2):
            self.pump(self.a)
            self.pump(self.b)
        self.assertEqual(len(os.listdir(os.path.join(self.b.state, "relay", "incoming", "alpha", x, "c"))), n - 1)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        self.pump(self.b)  # the nack
        self.pump(self.a)  # the resend
        _, peak = self.peak(lambda: self.pump(self.b))  # the last chunk lands and the transfer completes
        self.assertTrue(os.path.isdir(os.path.join(self.drop_root(), "alpha", x)))
        self.assertEqual(os.path.getsize(os.path.join(self.drop_root(), "alpha", x, "big.bin")), self.SIZE)
        self.assertLess(peak, 4 * MIB, "completion peaked at %d bytes for a %d byte transfer" % (peak, self.SIZE))

    def test_corrupt_stored_chunk_is_refused_and_staging_cleaned(self):
        make_tree(self.src)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "3600"
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        x = meta["xfer"]
        self.relay.drop = {7}
        for _ in range(4):
            self.pump(self.a)
            self.pump(self.b)
        c3 = os.path.join(self.b.state, "relay", "incoming", "alpha", x, "c", "3")
        with open(c3, "r+b") as f:  # same length, different bytes: only the hashes can catch it
            data = f.read()
            f.seek(0)
            f.write(bytes(b ^ 0xFF for b in data))
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        st = self.run_rounds(x)
        self.assertEqual(st["state"], "failed", st)
        self.assertIn("hash", st["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.drop_root(), "alpha", x)))
        self.assertFalse(os.path.exists(os.path.join(self.drop_root(), ".staging", "alpha", x)))
        self.assertEqual([t for t in self.texts(self.b, "cx") if t.startswith("RELAY-FILE ")], [])


class TestWindow(FileBase):
    """Q491a: the sender keeps at most FLEET_RELAY_FILE_WINDOW chunks past the receiver's last report, so the relay
    never holds much of a big transfer, and a lost report only slows it down (never a resend round)."""

    def four_mib(self):
        p = os.path.join(self.src, "four.bin")
        with open(p, "wb") as f:
            f.write(hashlib.sha256(b"w").digest() * (4 * MIB // 32))
        return p

    def queued(self, fleet="bravo"):
        return len(self.relay.queues.get(fleet, []))

    def test_relay_never_holds_more_than_the_window(self):
        os.environ["FLEET_RELAY_FILE_WINDOW"] = "32"
        self.addCleanup(os.environ.pop, "FLEET_RELAY_FILE_WINDOW", None)
        meta = self.send_file([self.four_mib()])
        x = meta["xfer"]
        self.assertEqual(meta["manifest"]["chunks"], 128)
        self.assertEqual(meta["manifest"]["report"], 16)
        most = 0
        for _ in range(60):
            self.pump(self.a)
            most = max(most, self.queued())
            self.pump(self.b)
            if (self.state(x) or {}).get("state") in ("delivered", "failed"):
                break
        st = self.state(x)
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(st["rounds"], 0)
        self.assertLessEqual(most, 32 + 1, "relay held %d items for bravo" % most)  # + the manifest

    def test_without_a_small_window_one_round_pushes_more(self):  # control: the bound above is the window's doing
        meta = self.send_file([self.four_mib()])
        self.pump(self.a)
        self.assertGreater(self.queued(), 33)
        self.assertEqual(self.run_rounds(meta["xfer"])["state"], "delivered")

    def test_lost_progress_is_reported_again_and_never_a_round(self):
        os.environ["FLEET_RELAY_FILE_WINDOW"] = "32"
        self.addCleanup(os.environ.pop, "FLEET_RELAY_FILE_WINDOW", None)
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "3600"
        meta = self.send_file([self.four_mib()])
        x = meta["xfer"]
        self.pump(self.a)  # manifest + 32 chunks: the window is full
        self.pump(self.b)  # stores them, reports progress twice (every 16)
        self.relay.queues["alpha"] = []  # both reports lost on the way
        self.pump(self.a)
        self.assertEqual(self.queued(), 0, "the sender pushed past its window with no report")
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        st = self.run_rounds(x)
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(st["rounds"], 0)

    def test_lost_last_chunk_is_asked_for_before_the_sender_retry(self):
        os.environ["FLEET_RELAY_FILE_RETRY_S"] = "3600"  # only the receiver can save it
        self.addCleanup(os.environ.pop, "FLEET_RELAY_FILE_RETRY_S", None)
        meta = self.send_file([self.four_mib()])
        self.relay.drop = {129}  # send 1 is the manifest, 2..129 the chunks: lose chunk 127, the last
        self.pump(self.a)
        self.pump(self.b)
        self.assertEqual(self.dropped(meta["xfer"]), {})
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        st = self.run_rounds(meta["xfer"], limit=6)
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(st["rounds"], 1)

    def test_progress_resets_the_round_count(self):
        meta = self.send_file([self.four_mib()])
        x = meta["xfer"]
        with self.at(self.a):
            path = rfile.sending_dir(x, "meta.json")
        with open(path) as f:
            m = json.load(f)
        m["rounds"] = rfile.max_rounds()
        with open(path, "w") as f:
            json.dump(m, f)
        self.relay.drop = {40}
        self.pump(self.a)
        self.pump(self.b)  # 127 chunks held: progress reports move got forward and clear the old rounds
        os.environ["FLEET_RELAY_FILE_NACK_S"] = "0"
        st = self.run_rounds(x, limit=6)
        self.assertEqual(st["state"], "delivered", st)

    def test_default_cap_is_4_gib(self):
        os.environ.pop("FLEET_RELAY_FILE_MAX", None)
        self.assertEqual(rfile.max_bytes(), 4 * 1024 * MIB)
        self.assertEqual(rfile.window(), 1024)


class TestRefusals(FileBase):
    def small(self):
        p = os.path.join(self.src, "a.md")
        write(p, "hi\n")
        return p

    def assert_refused(self, meta, text):
        st = self.run_rounds(meta["xfer"])
        self.assertEqual(st["state"], "failed", st)
        self.assertIn(text, st["detail"])
        self.assertFalse(os.path.exists(os.path.join(self.drop_root(), "alpha", meta["xfer"])))
        self.assertEqual(self.texts(self.b, "cx"), [])

    def test_bare_fleet_goes_to_the_door(self):  # #340: no lane named means that fleet's ROUTE
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx", relay.DOOR]}})
        meta = self.send_file([self.small()], to="bravo")
        self.assertEqual((meta["to_lane"], meta["to"]), (relay.DOOR, "bravo"))
        self.assertEqual(self.run_rounds(meta["xfer"])["state"], "delivered")
        self.assertTrue(any(t.startswith("RELAY-FILE ") for t in self.texts(self.b, relay.DOOR)))

    def test_bad_bare_target_is_refused(self):
        with self.assertRaises(ValueError):
            self.send_file([self.small()], to="no such fleet")

    def test_lane_off_the_allowlist(self):
        meta = self.send_file([self.small()], to="bob@bravo")
        self.assert_refused(meta, "not on fleet bravo's allowlist")

    def test_files_off_for_the_peer(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"], "files": False}})
        meta = self.send_file([self.small()])
        self.assert_refused(meta, "does not take files from fleet alpha")

    def test_over_the_receivers_size_cap(self):
        make_tree(self.src, total=100000)
        meta = self.send_file([os.path.join(self.src, "call-0001")])
        os.environ["FLEET_RELAY_FILE_MAX"] = "1000"
        self.assert_refused(meta, "over this fleet's cap")

    def test_unknown_fleet_refused_before_queueing(self):
        with self.assertRaises(ValueError):
            self.send_file([self.small()], to="cx@charlie")
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relay", "sending")))

    def test_bad_names(self):
        for bad in ("../x", "/etc/x", "a/../b", ".hidden", "a//b", "a/.git/x", "", "a\nb"):
            with self.assertRaises(ValueError, msg=bad):
                rfile.check_name(bad)
        for good in ("a.md", "call-0001/notes/summary.md", "with space.txt"):
            self.assertEqual(rfile.check_name(good), good)

    def test_forged_manifest_with_traversal_refused(self):
        with self.at(self.b):
            cfg = relay.load_config()
            m = {"files": [{"name": "../escape", "size": 1, "sha256": "0" * 64}], "size": 1, "sha256": "0" * 64,
                 "chunk": rfile.CHUNK, "chunks": 1}
            st, detail = rfile.on_item(cfg, "alpha", "f" * 32, {"kind": "file-manifest", "xfer": "a" * 32,
                                                               "from_lane": "alice", "to_lane": "cx",
                                                               "manifest": m})
        self.assertEqual(st, "refused")
        self.assertIn("bad file name", detail)
        self.assertFalse(os.path.exists(os.path.join(self.b.state, "relay", "escape")))

    def test_symlink_refused_by_the_sender(self):
        p = self.small()
        link = os.path.join(self.src, "link.md")
        os.symlink(p, link)
        with self.assertRaises(ValueError):
            self.send_file([link])

    def test_old_kit_peer_refusal_fails_the_transfer(self):
        """A peer on an older kit answers a file item with a plain refused ack: the transfer fails, visibly."""
        meta = self.send_file([self.small()])
        self.pump(self.a)
        with self.at(self.b):
            cfg = relay.load_config()
            wid = self.relay.queues["bravo"][0][1]["id"]
            relay._ack(cfg, "alpha", wid, "refused", "refused by fleet bravo: malformed message")
        self.relay.queues["bravo"] = []
        self.pump(self.b)
        self.pump(self.a)
        st = self.state(meta["xfer"])
        self.assertEqual(st["state"], "failed", st)
        self.assertIn("malformed message", st["detail"])


class TestAgentConfigReload(FileBase):
    """#589: a running agent rereads relay.json when it changes; a hand edit needs no restart."""

    def small(self, name="a.md"):
        p = os.path.join(self.src, name)
        write(p, "hi\n")
        return p

    def agent_b(self):
        d = os.path.join(self.b.state, "agentd")
        os.makedirs(d, exist_ok=True)
        with self.at(self.b):
            return Agent(d, relay.load_config(), FakeClient(self.relay, self.b.token))

    def rounds(self, agent, xfer, limit=40):
        for _ in range(limit):
            self.pump(self.a)
            with self.at(self.b):
                agent.pump(0)
            if (self.state(xfer) or {}).get("state") in ("delivered", "failed"):
                break
        return self.state(xfer)

    def hand_edit(self, files):
        path = os.path.join(self.b.state, "relay.json")
        with open(path) as f:
            doc = json.load(f)
        doc["peers"]["alpha"]["files"] = files
        with open(path, "w") as f:  # in place, as an editor would; not the kit's atomic writer
            json.dump(doc, f, indent=1)

    def test_hand_edit_turning_files_on_is_honored_without_a_restart(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"], "files": False}})
        agent = self.agent_b()
        st = self.rounds(agent, self.send_file([self.small()])["xfer"])
        self.assertEqual(st["state"], "failed", st)
        self.assertIn("fleet relay peer alpha --files on", st["detail"])
        self.hand_edit(True)
        st = self.rounds(agent, self.send_file([self.small("b.md")])["xfer"])
        self.assertEqual(st["state"], "delivered", st)

    def test_edit_landing_during_the_long_poll_is_used_for_what_that_poll_brings(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"], "files": False}})
        agent = self.agent_b()
        client = agent.client.client
        recv = client.recv

        def poll_then_edit(after, wait):
            self.hand_edit(True)  # the human saves relay.json while the agent waits on the relay
            with self.at(self.a):
                self.send_file([self.small()])
            self.pump(self.a)
            return recv(after, 0)

        with patch.object(client, "recv", side_effect=poll_then_edit), self.at(self.b):
            agent.pump(0)
        xfer = [x for x in os.listdir(os.path.join(self.a.state, "relay", "sending"))][0]
        st = self.rounds(agent, xfer)
        self.assertEqual(st["state"], "delivered", st)

    def test_peer_added_by_hand_is_heard_without_a_restart(self):
        self.b.configure({})
        agent = self.agent_b()  # started knowing no peer; a message from alpha now would be dropped
        with self.at(self.b):
            agent.pump(0)
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"]}})
        self.send(self.a, "alice", "cx@bravo", "after")
        for _ in range(3):
            self.pump(self.a)
            with self.at(self.b):
                agent.pump(0)
        self.assertIn("after", self.texts(self.b, "cx"))

    def test_bad_lane_name_in_a_hand_edit_keeps_the_last_good_config(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"], "files": True}})
        agent = self.agent_b()
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["c x!"], "files": True}})  # load_config: ValueError
        said = []
        with patch.object(agent, "say", side_effect=said.append):
            st = self.rounds(agent, self.send_file([self.small()])["xfer"])
        self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(len([m for m in said if "keeping the last good" in m]), 1, said)

    def test_broken_edit_keeps_the_last_good_config_and_says_so(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"], "files": True}})
        agent = self.agent_b()
        path = os.path.join(self.b.state, "relay.json")
        with open(path, "w") as f:
            f.write("{ not json")
        said = []
        with patch.object(agent, "say", side_effect=said.append):
            st = self.rounds(agent, self.send_file([self.small()])["xfer"])
            self.assertEqual(st["state"], "delivered", st)
        self.assertEqual(len([m for m in said if "keeping the last good" in m]), 1, said)
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx"], "files": False}})
        with patch.object(agent, "say", side_effect=said.append):
            st = self.rounds(agent, self.send_file([self.small("b.md")])["xfer"])
        self.assertEqual(st["state"], "failed", st)
        self.assertTrue(any("relay.json reloaded" in m for m in said), said)


class TestCli(FileBase):
    def run_cli(self, *args, fleet=None):
        env = dict(os.environ, **(fleet or self.a).env())
        env.pop("FLEET_RELAY_CONFIG", None)
        env.pop("FLEET_NAME", None)
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "relay", "send-file"] + list(args), env=env,
                              capture_output=True, text=True, timeout=60)

    def test_queue_then_wait_runs_out_with_exit_3(self):
        p = os.path.join(self.src, "a.md")
        write(p, "hi\n")
        r = self.run_cli("cx@bravo", p, "--from", "alice", "--wait", "0.5")
        self.assertEqual(r.returncode, 3, r.stderr + r.stdout)
        self.assertRegex(r.stdout, r"QUEUED [0-9a-f]{32} to cx@bravo: 1 files, 3 bytes, 1 chunks")
        self.assertIn("WAITING", r.stdout)

    def test_no_sender_is_usage(self):
        r = self.run_cli("cx@bravo", "/nonexistent")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--from LANE", r.stderr)

    def test_missing_path_fails(self):
        r = self.run_cli("cx@bravo", os.path.join(self.src, "nope"), "--from", "alice")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAIL send-file", r.stderr)


class TestFleetTypeCrossing(FileBase):
    """#577: a message from a company or unset peer into a personal fleet carries a [company fleet] tag; relay send
    and send-file from a company fleet to a personal peer just send, with no WARN (Q1101 a dropped it: every normal
    report from a company box to a personal one would print it)."""

    def types(self, a_self=None, a_peer=None, b_self=None, b_peer=None):
        for fleet, other, me, peer in ((self.a, self.b, a_self, a_peer), (self.b, self.a, b_self, b_peer)):
            entry = {"pub": other.pub(), "allow": ["cx", "DECIDE"]}
            if peer:
                entry["type"] = peer
            fleet.configure({other.name: entry})
            if me:
                path = os.path.join(fleet.state, "relay.json")
                with open(path) as f:
                    doc = json.load(f)
                doc["self"]["type"] = me
                with open(path, "w") as f:
                    json.dump(doc, f)

    def fleet_cli(self, *args):
        env = dict(os.environ, **self.a.env())
        env.pop("FLEET_RELAY_CONFIG", None)
        env.pop("FLEET_NAME", None)
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "relay"] + list(args), env=env,
                              capture_output=True, text=True, timeout=60)

    def inbound(self, text, **types):
        self.types(**types)
        self.send(self.a, "alice", "cx@bravo", text)
        self.round_trip()
        return self.texts(self.b, "cx")

    def test_company_peer_into_personal_fleet_is_tagged(self):
        self.assertEqual(self.inbound("plan", b_self="personal", b_peer="company"), ["[company fleet] plan"])

    def test_unset_peer_into_personal_fleet_is_tagged(self):
        self.assertEqual(self.inbound("plan", b_self="personal"), ["[company fleet] plan"])

    def test_personal_peer_into_personal_fleet_is_not_tagged(self):
        self.assertEqual(self.inbound("plan", b_self="personal", b_peer="personal"), ["plan"])

    def test_company_or_unset_receiver_is_not_tagged(self):
        self.assertEqual(self.inbound("plan", b_peer="company"), ["plan"])

    def test_company_receiver_is_not_tagged(self):
        self.assertEqual(self.inbound("plan", b_self="company", b_peer="company"), ["plan"])

    def test_relay_send_company_to_personal_sends_with_no_warn(self):
        self.types(a_self="company", a_peer="personal")
        r = self.fleet_cli("send", "cx@bravo", "hello", "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)
        self.assertRegex(r.stdout, r"relayed cx@bravo \(id [0-9a-f]{32}, seq 1\)")
        self.round_trip()
        self.assertEqual(self.texts(self.b, "cx"), ["hello"])

    def test_relay_send_unset_self_to_personal_no_warn(self):
        self.types(a_peer="personal")
        r = self.fleet_cli("send", "bravo", "hello", "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)

    def test_relay_send_no_warn_otherwise(self):
        for a_self, a_peer in ((None, None), ("company", "company"), ("personal", "personal"), ("personal", None)):
            self.types(a_self=a_self, a_peer=a_peer)
            r = self.fleet_cli("send", "cx@bravo", "hello", "--from", "alice")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertNotIn("WARN", r.stderr, (a_self, a_peer))

    def test_send_file_company_to_personal_queues_with_no_warn(self):
        self.types(a_self="company", a_peer="personal")
        p = os.path.join(self.src, "a.md")
        write(p, "hi\n")
        r = self.fleet_cli("send-file", "cx@bravo", p, "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)
        self.assertRegex(r.stdout, r"QUEUED [0-9a-f]{32} to cx@bravo: 1 files, 3 bytes, 1 chunks")

    def test_file_notice_into_personal_fleet_is_tagged(self):
        for b_self, want in (("personal", "[company fleet] RELAY-FILE "), (None, "RELAY-FILE ")):
            self.types(b_self=b_self)
            p = os.path.join(self.src, "a.md")
            write(p, "hi\n")
            meta = self.send_file([p])
            self.assertEqual(self.run_rounds(meta["xfer"])["state"], "delivered")
            notes = [t for t in self.texts(self.b, "cx") if meta["xfer"] in t]
            self.assertEqual(len(notes), 1, notes)
            self.assertTrue(notes[0].startswith(want), (b_self, notes[0]))

    def test_send_file_unset_self_to_personal_no_warn(self):
        self.types(a_peer="personal")
        p = os.path.join(self.src, "a.md")
        write(p, "hi\n")
        r = self.fleet_cli("send-file", "bravo", p, "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)
        self.assertRegex(r.stdout, r"QUEUED [0-9a-f]{32} to ROUTE@bravo: ")

    def test_send_file_no_warn_to_company_peer(self):
        self.types(a_self="company", a_peer="company")
        p = os.path.join(self.src, "a.md")
        write(p, "hi\n")
        r = self.fleet_cli("send-file", "cx@bravo", p, "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)


class TestAutoForwardGateBase(FileBase):
    """What the two auto-forward test classes share."""

    GATE = "takes no automatic forwarding"
    LANES = ["cx", "INBOX", rfile.LIVE_INTAKE, rfile.INBOX_INTAKE]

    def types(self, a_self=None, a_peer=None, b_self=None, b_peer=None, auto=None):
        for fleet, other, me, peer, on in ((self.a, self.b, a_self, a_peer, None), (self.b, self.a, b_self, b_peer, auto)):
            entry = {"pub": other.pub(), "allow": list(self.LANES)}
            if peer:
                entry["type"] = peer
            if on is not None:
                entry["auto_forward"] = on
            fleet.configure({other.name: entry})
            if me:
                path = os.path.join(fleet.state, "relay.json")
                with open(path) as f:
                    doc = json.load(f)
                doc["self"]["type"] = me
                with open(path, "w") as f:
                    json.dump(doc, f)

    def fleet_cli(self, fleet, *args):
        env = dict(os.environ, **fleet.env())
        env.pop("FLEET_RELAY_CONFIG", None)
        env.pop("FLEET_NAME", None)
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "relay"] + list(args), env=env,
                              capture_output=True, text=True, timeout=60)

    def manifest(self, lane, name):
        """What fleet bravo answers to an auto-forward manifest from alpha: (status, detail)."""
        m = {"files": [{"name": name, "size": 10, "sha256": "0" * 64}], "size": 10, "sha256": "0" * 64,
             "chunk": rfile.CHUNK, "chunks": 1}
        with self.at(self.b):
            cfg = relay.load_config()
            return rfile.on_item(cfg, "alpha", os.urandom(16).hex(), {
                "kind": "file-manifest", "xfer": os.urandom(16).hex(), "from_lane": "alice", "to_lane": lane,
                "manifest": m})


class TestAutoForwardGate(TestAutoForwardGateBase):
    """#577 (Q1101 a): a personal fleet takes no automatic forwarding (live call transcripts, routed mail and chat,
    the calendar forward) from a company or unset peer unless its own relay.json turns it on for that peer
    (peers.FLEET.auto_forward, default off). Ordinary messages still pass, tagged, with no WARN on the sender."""

    AUTO = ((rfile.LIVE_INTAKE, rfile.LIVE_TRANSCRIPT), (rfile.INBOX_WIRE, rfile.INBOX_ITEM),
            ("INBOX", "cal-events.jsonl"))

    def cal_notice(self):
        self.send(self.a, "INBOX", "INBOX@bravo", "CAL-EVENT %s cal-events.jsonl from alpha: 1 records (1 upsert, "
                  "0 cancel)" % ("c" * 32))
        self.round_trip()
        return self.texts(self.b, "INBOX")

    def test_company_auto_forward_to_personal_is_refused_by_default(self):
        for b_peer in ("company", None):
            self.types(b_self="personal", b_peer=b_peer)
            for lane, name in self.AUTO:
                st, detail = self.manifest(lane, name)
                self.assertEqual(st, "refused", (b_peer, lane, detail))
                self.assertIn(self.GATE, detail, (b_peer, lane))
                self.assertIn("fleet relay peer alpha --auto-forward on", detail)
        self.assertEqual(self.cal_notice(), [])

    def test_company_auto_forward_to_personal_passes_when_turned_on(self):
        self.types(b_self="personal", b_peer="company", auto=True)
        for lane, name in self.AUTO:
            st, detail = self.manifest(lane, name)
            self.assertNotIn(self.GATE, detail, (lane, st, detail))
        st, detail = self.manifest("INBOX", "cal-events.jsonl")
        self.assertNotEqual(st, "refused", detail)
        self.assertEqual(self.cal_notice(), ["[company fleet] CAL-EVENT %s cal-events.jsonl from alpha: 1 records "
                                             "(1 upsert, 0 cancel)" % ("c" * 32)])

    def test_turned_off_by_hand_is_refused_again(self):
        self.types(b_self="personal", b_peer="company", auto=False)
        st, detail = self.manifest(rfile.LIVE_INTAKE, rfile.LIVE_TRANSCRIPT)
        self.assertIn(self.GATE, detail)

    def test_personal_to_company_auto_forward_passes(self):
        for b_self, b_peer in (("company", "personal"), (None, "personal"), (None, None), ("personal", "personal")):
            self.types(a_self="personal", b_self=b_self, b_peer=b_peer)
            for lane, name in self.AUTO:
                st, detail = self.manifest(lane, name)
                self.assertNotIn(self.GATE, detail, (b_self, b_peer, lane))

    def test_ordinary_company_report_passes_tagged_and_sender_prints_no_warn(self):
        self.types(a_self="company", a_peer="personal", b_self="personal", b_peer="company")
        r = self.fleet_cli(self.a, "send", "cx@bravo", "kit bug: relay check fails on a fresh box", "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)
        self.round_trip()
        self.assertEqual(self.texts(self.b, "cx"), ["[company fleet] kit bug: relay check fails on a fresh box"])
        p = os.path.join(self.src, "repro.md")
        write(p, "steps\n")
        r = self.fleet_cli(self.a, "send-file", "cx@bravo", p, "--from", "alice")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("WARN", r.stderr)

    def test_live_intake_is_not_advertised_to_a_gated_company_peer(self):
        self.types(b_self="personal", b_peer="company")
        with self.at(self.b):
            cfg = relay.load_config()
            self.assertFalse(rfile.live_permitted(cfg, "alpha"))
        self.types(b_self="personal", b_peer="company", auto=True)
        with self.at(self.b):
            self.assertTrue(rfile.live_permitted(relay.load_config(), "alpha"))

    def test_peer_cli_turns_it_on_and_off(self):
        self.types(b_self="personal", b_peer="company")
        r = self.fleet_cli(self.b, "peer", "alpha")
        self.assertIn("auto_forward=off", r.stdout, r.stderr)
        r = self.fleet_cli(self.b, "peer", "alpha", "--auto-forward", "on")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("auto_forward=on", r.stdout)
        st, detail = self.manifest(rfile.LIVE_INTAKE, rfile.LIVE_TRANSCRIPT)
        self.assertNotIn(self.GATE, detail)
        r = self.fleet_cli(self.b, "peer", "alpha", "--auto-forward", "off")
        self.assertIn("auto_forward=off", r.stdout)

    def test_type_change_reaches_a_running_agent_without_a_restart(self):
        self.types(b_peer="company")
        d = os.path.join(self.b.state, "agentd")
        os.makedirs(d, exist_ok=True)
        with self.at(self.b):
            agent = Agent(d, relay.load_config(), FakeClient(self.relay, self.b.token))
        r = self.fleet_cli(self.b, "type", "personal")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("fleet relay stop", r.stdout)
        with self.at(self.b):
            self.assertEqual(agent.reload_config()["self"]["type"], "personal")


class TestCalendarOnlyForward(TestAutoForwardGateBase):
    """#993: `--auto-forward calendar` (relay.json peers.FLEET.auto_forward_only = "calendar") takes the calendar forward
    from a company peer and nothing else a box sends by itself. What passes is judged on this side from the bytes: one
    file named cal-events.jsonl to INBOX, every line a CAL-EVENT record, and the notice in its exact form. INBOX stays
    off the allow list here. Every refusal below sits next to a clean forward that must pass under the same config."""

    ONLY = {"auto_forward_only": "calendar"}
    REC = {"v": 1, "fleet": "alpha", "uid": "a" * 64, "op": "upsert", "start": "2030-01-10T15:00:00Z",
           "end": "2030-01-10T16:00:00Z", "allDay": False, "busy": "busy", "title": "Design review",
           "attendees": ["J.D."], "updated": "2030-01-10T12:00:00Z"}
    CANCEL = {"v": 1, "fleet": "alpha", "uid": "b" * 64, "op": "cancel", "updated": "2030-01-10T12:00:00Z"}

    def setUp(self):
        super().setUp()
        self.only(**self.ONLY)

    def only(self, allow=("cx", rfile.LIVE_INTAKE, rfile.INBOX_INTAKE), self_type="personal", peer_type="company", **peer):
        """Fleet bravo's relay.json: its type, and alpha's entry with exactly these settings."""
        self.b.configure({"alpha": dict({"pub": self.a.pub(), "allow": list(allow), "type": peer_type}, **peer)})
        path = os.path.join(self.b.state, "relay.json")
        with open(path) as f:
            doc = json.load(f)
        doc["self"]["type"] = self_type
        with open(path, "w") as f:
            json.dump(doc, f)

    @staticmethod
    def lines(*recs):
        return b"".join(json.dumps(r, sort_keys=True).encode() + b"\n" for r in recs)

    def push(self, files, lane="INBOX"):
        """Hand bravo a whole transfer straight from the wire (the sender's own checks never run): (xfer, status, detail)."""
        data, x = b"".join(files.values()), os.urandom(16).hex()
        m = {"files": [{"name": n, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for n, b in files.items()],
             "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "chunk": rfile.CHUNK,
             "chunks": max(1, -(-len(data) // rfile.CHUNK))}
        with self.at(self.b):
            cfg = relay.load_config()
            st = rfile.on_item(cfg, "alpha", os.urandom(16).hex(), {
                "kind": "file-manifest", "xfer": x, "from_lane": "INBOX", "to_lane": lane, "manifest": m})
            for i in range(m["chunks"]):
                if st[0] != "partial":
                    break
                st = rfile.on_item(cfg, "alpha", os.urandom(16).hex(), {
                    "kind": "file-chunk", "xfer": x, "i": i, "n": m["chunks"],
                    "data": base64.b64encode(data[i * rfile.CHUNK:(i + 1) * rfile.CHUNK]).decode()})
        return (x,) + tuple(st)

    def trace(self, x):
        """Where transfer x left anything a lane could see: its drop, the drop index, any inbox."""
        out = []
        for d, _, names in os.walk(self.b.state):
            for n in names:
                rel = os.path.relpath(os.path.join(d, n), self.b.state)
                if rel.startswith(os.path.join("relay", "files", "alpha", x)) or ".staging" in rel:
                    out.append(rel)
                elif rel.startswith("inbox" + os.sep) or rel == os.path.join("relay", "files", "index.jsonl"):
                    with open(os.path.join(d, n)) as f:
                        out += [rel] * (x in f.read())
        return out

    def passes(self, *recs):
        x, st, detail = self.push({"cal-events.jsonl": self.lines(*(recs or (self.REC,)))})
        self.assertEqual(st, "delivered", detail)
        self.assertEqual(self.dropped(x), {"cal-events.jsonl": self.lines(*(recs or (self.REC,)))})
        notes = [t for t in self.texts(self.b, "INBOX") if x in t]
        self.assertEqual(len(notes), 1, notes)
        self.assertTrue(notes[0].startswith("[company fleet] RELAY-FILE " + x), notes)
        return x

    def refused(self, files, why=None, lane="INBOX"):
        x, st, detail = self.push(files, lane)
        self.assertEqual(st, "refused", (list(files), lane, detail))
        self.assertIn(why or self.GATE, detail)
        self.assertEqual(self.trace(x), [], "a refused transfer left something behind")
        return detail

    def say(self, text, lane="INBOX", frm="INBOX"):
        """One relay message from alpha to bravo; True when it landed in that lane's inbox."""
        before = len(self.texts(self.b, lane))
        self.send(self.a, frm, lane + "@bravo", text)
        self.round_trip()
        return len(self.texts(self.b, lane)) > before

    def notice(self, x="c" * 32, n=1, u=1, c=0, fleet="alpha", name="cal-events.jsonl", tail=""):
        return "CAL-EVENT %s %s from %s: %d records (%d upsert, %d cancel)%s" % (x, name, fleet, n, u, c, tail)

    # -- what passes

    def test_the_calendar_forward_lands_with_inbox_off_the_allow_list(self):
        self.passes(self.REC, self.CANCEL)
        self.assertTrue(self.say(self.notice()))
        self.assertEqual(self.texts(self.b, "INBOX")[-1], "[company fleet] " + self.notice())

    def test_without_the_switch_it_is_refused(self):
        self.passes()
        good = {"cal-events.jsonl": self.lines(self.REC)}
        for setting in ({}, {"auto_forward": False}):
            for allow in (("cx",), ("cx", "INBOX")):
                self.only(allow=allow, **setting)
                detail = self.refused(good)
                self.assertIn("fleet relay peer alpha --auto-forward on", detail)
                self.assertIn("--auto-forward calendar", detail)
                self.assertFalse(self.say(self.notice()), (setting, allow))

    def test_the_whole_refusal_fits_the_ack_with_the_longest_names(self):
        for extra in ({}, self.ONLY):
            cfg = {"self": {"name": "p" * 32, "type": "personal"},
                   "peers": {"c" * 32: dict({"type": "company", "auto_forward": False}, **extra)}}
            detail = relay.auto_forward_refusal(cfg, "c" * 32)
            self.assertLessEqual(len(detail), relay.DETAIL_CAP)
            self.assertIn("--auto-forward calendar" if not extra else "--auto-forward on", detail)

    # -- what stays refused, one kind at a time

    def test_other_content_under_the_calendar_name_is_refused(self):
        self.passes()
        rec = self.REC
        for what, body in (
                ("a chat log", b"alice: did you see the numbers\nbob: not yet\n"),
                ("a JSON chat item", self.lines({"from": "alice", "text": "did you see the numbers"})),
                ("a live transcript", self.lines({"version": 1, "call_id": "x", "seq": 0, "event": "start"})),
                ("an extra field", self.lines(dict(rec, body="private notes"))),
                ("one bad line after good ones", self.lines(rec, self.CANCEL) + b"notes\n"),
                ("a cancel with a title", self.lines(dict(self.CANCEL, title="private notes"))),
                ("another fleet's record", self.lines(dict(rec, fleet="charlie"))),
                ("a repeated key hiding a value", self.lines(rec).replace(b'"title": ', b'"title": "private notes", "title": ')),
                ("attendees that are not text", self.lines(dict(rec, attendees=[["J.D."]]))),
                ("a blank line", self.lines(rec) + b"\n"),
                ("nothing", b""),
                ("bytes that are not UTF-8", self.lines(rec) + b"\xff\xfe\n"),
                ("a line over the limit", self.lines(rec)[:-1] + b" " * 9000 + b"\n"),
                ("deep nesting", b"[" * 5000 + b"\n"),
                ("a number too long to read", b'{"v": ' + b"9" * 5000 + b"}\n")):
            with self.subTest(what):
                detail = self.refused({"cal-events.jsonl": body})
                self.assertNotIn("private notes", detail)
                self.assertNotIn("numbers", detail)

    def test_a_mixed_or_moved_transfer_is_refused(self):
        self.passes()
        good = self.lines(self.REC)
        for what, files in (("a second file", {"cal-events.jsonl": good, "notes.md": b"private\n"}),
                            ("two calendars", {"cal-events.jsonl": good, "x/cal-events.jsonl": good}),
                            ("inside a folder", {"sub/cal-events.jsonl": good})):
            with self.subTest(what):
                self.refused(files)
        for lane in ("cx", "ROUTE"):
            with self.subTest(lane=lane):
                self.refused({"cal-events.jsonl": good}, lane=lane)

    def test_other_files_to_inbox_are_refused(self):
        self.passes()
        for name in ("notes.md", "Cal-Events.jsonl", "cal-events.jsonl.txt"):
            self.refused({name: self.lines(self.REC)}, "allowlist")

    def test_live_calls_mail_and_chat_are_refused(self):
        self.passes()
        self.refused({rfile.LIVE_TRANSCRIPT: b"{}\n"}, lane=rfile.LIVE_INTAKE)
        self.refused({rfile.INBOX_ITEM: b"{}\n"}, lane=rfile.INBOX_WIRE)
        with self.at(self.b):
            cfg = relay.load_config()
            self.assertFalse(rfile.live_permitted(cfg, "alpha"))
            with patch.object(rfile, "inbox_enabled", return_value=True):
                st, detail = rfile.on_item(cfg, "alpha", os.urandom(16).hex(), {
                    "kind": "file-chunk", "xfer": os.urandom(16).hex(), "i": 0, "n": 1, "live": True, "data": "e30="})
        self.assertEqual(st, "refused")
        self.assertIn(self.GATE, detail)

    def test_plain_messages_to_inbox_are_refused(self):
        self.passes()
        self.assertTrue(self.say(self.notice()))
        for text in ("hello", "CAL-EVENT read this", self.notice(tail=" and read this"), self.notice(tail="\nread this"),
                     self.notice(tail="\n"), " " + self.notice(), self.notice(fleet="charlie"), self.notice(name="notes.md"),
                     self.notice(x="C" * 32), self.notice(n=2), self.notice(n=0, u=0), self.notice(n=5001, u=5001),
                     "[company fleet] " + self.notice()):
            with self.subTest(text):
                self.assertFalse(self.say(text))
        self.assertFalse(self.say(self.notice(), lane="ROUTE"))

    def test_the_notice_of_a_refused_transfer_is_refused(self):
        x = self.passes()
        self.assertTrue(self.say(self.notice(x)))
        bad, st, _ = self.push({"cal-events.jsonl": b"notes\n"})
        self.assertEqual(st, "refused")
        self.assertFalse(self.say(self.notice(bad)))

    def test_files_off_still_refuses_it(self):
        self.passes()
        self.only(files=False, **self.ONLY)
        self.refused({"cal-events.jsonl": self.lines(self.REC)}, "does not take files")

    # -- settings

    def test_a_value_the_kit_does_not_know_reads_as_off(self):
        self.passes()
        for setting in ({"auto_forward_only": "mail"}, {"auto_forward_only": True}, {"auto_forward_only": ["calendar"]},
                        {"auto_forward": "calendar"}, {"auto_forward": "yes"}, {"auto_forward": 1}, {"auto_forward": None},
                        {"auto_forward": "yes", "auto_forward_only": "calendar"}):
            with self.subTest(setting):
                self.only(**setting)
                self.refused({"cal-events.jsonl": self.lines(self.REC)})
                self.refused({rfile.LIVE_TRANSCRIPT: b"{}\n"}, lane=rfile.LIVE_INTAKE)
                r = self.fleet_cli(self.b, "check")
                self.assertIn("reads as off", r.stdout + r.stderr)
                r = self.fleet_cli(self.b, "peer", "alpha")
                self.assertIn("auto_forward=off", r.stdout, r.stderr)

    def test_on_and_off_keep_their_meaning_and_win_over_the_calendar_key(self):
        self.passes()
        self.only(auto_forward=False, **self.ONLY)  # an older kit's `off`, written after `calendar`
        self.refused({"cal-events.jsonl": self.lines(self.REC)})
        for extra in ({}, self.ONLY):
            self.only(allow=("cx", "INBOX", rfile.LIVE_INTAKE), auto_forward=True, **extra)
            x, st, detail = self.push({"cal-events.jsonl": b"not checked here, as before\n"})
            self.assertEqual(st, "delivered", detail)
            st, detail = self.manifest(rfile.LIVE_INTAKE, rfile.LIVE_TRANSCRIPT)
            self.assertNotIn(self.GATE, detail)
            self.only(auto_forward=True, **extra)  # INBOX off the list: `on` never opened it, and still does not
            self.refused({"cal-events.jsonl": self.lines(self.REC)}, "allowlist")

    def test_a_transfer_begun_under_the_switch_is_still_checked_after_it_is_turned_on(self):
        self.passes()
        body, x = b"notes\n", os.urandom(16).hex()
        sha = hashlib.sha256(body).hexdigest()
        m = {"files": [{"name": "cal-events.jsonl", "size": len(body), "sha256": sha}], "size": len(body), "sha256": sha,
             "chunk": rfile.CHUNK, "chunks": 1}
        with self.at(self.b):
            st, _ = rfile.on_item(relay.load_config(), "alpha", "1" * 32, {
                "kind": "file-manifest", "xfer": x, "from_lane": "INBOX", "to_lane": "INBOX", "manifest": m})
            self.assertEqual(st, "partial")
        self.only(auto_forward=True)
        with self.at(self.b):
            st, detail = rfile.on_item(relay.load_config(), "alpha", "2" * 32, {
                "kind": "file-chunk", "xfer": x, "i": 0, "n": 1, "data": base64.b64encode(body).decode()})
        self.assertEqual(st, "refused", detail)
        self.assertEqual(self.trace(x), [])

    def test_peer_command_sets_shows_and_clears_it(self):
        self.only()

        def entry():
            with open(os.path.join(self.b.state, "relay.json")) as f:
                return {k: v for k, v in json.load(f)["peers"]["alpha"].items() if k.startswith("auto_forward")}
        r = self.fleet_cli(self.b, "peer", "alpha", "--auto-forward", "calendar")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("auto_forward=calendar", r.stdout)
        self.assertEqual(entry(), self.ONLY)  # no auto_forward key: a kit before this one reads that as off
        self.passes()
        for arg, want in (("on", {"auto_forward": True}), ("off", {"auto_forward": False})):
            r = self.fleet_cli(self.b, "peer", "alpha", "--auto-forward", "calendar")
            r = self.fleet_cli(self.b, "peer", "alpha", "--auto-forward", arg)
            self.assertIn("auto_forward=" + arg, r.stdout, r.stderr)
            self.assertEqual(entry(), want)
        self.only(self_type="company")
        r = self.fleet_cli(self.b, "peer", "alpha", "--auto-forward", "calendar")
        self.assertIn("limits nothing", r.stdout, r.stderr)  # the gate is for a personal fleet's company peers


if __name__ == "__main__":
    unittest.main()
