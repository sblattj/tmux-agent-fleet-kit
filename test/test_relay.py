"""Fleet-to-fleet messaging core (issue #93): NAME@FLEET over a fake relay, two FLEET_STATE dirs as two fleets.

Acceptance cases from the issue: 1 (parked lane reached and reopened, RELAY-ACK delivered), 2 (exactly once), 3 (send
order), 4 (refusals: unknown fleet, allowlist, bad token, tampered ciphertext), 6 (no secret on argv, env, logs,
inbox; no listening socket), 7 (bare NAME unchanged). Case 5 (agent down, then started) belongs to the relay agent.
"""
import base64
import contextlib
import errno
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, HERE)
from lane_env import run_as_person, without_note  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them

import fleet_mesh as mesh  # noqa: E402
import fleet_relay as relay  # noqa: E402
import fleet_seal  # noqa: E402
from relay_fake import FakeClient, FakeRelay  # noqa: E402

FLEET_FAKE = """#!/bin/sh
for a in "$@"; do printf '%s\\n' "$a"; done >> "$0.argv"
printf -- '--END--\\n' >> "$0.argv"
python3 - "$2" <<'PY'
import json, os, sys
p = os.path.join(os.environ["FLEET_STATE"], "roster.json")
r = json.load(open(p))
r[sys.argv[1]]["status"] = "live"
json.dump(r, open(p, "w"))
PY
"""
CODEX_FAKE = "#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done >> \"$0.argv\"\nprintf -- '--END--\\n' >> \"$0.argv\"\n"

# made-up sentinel secrets: if any of these shows up in a file, argv or env, the test fails
TOKEN_A = "tok-alpha-SENTINEL-7f3e1c"
TOKEN_B = "tok-bravo-SENTINEL-91ab0d"
KEY_A = bytes(range(1, 33))
KEY_B = bytes(range(101, 133))


def calls(path):
    try:
        with open(path + ".argv") as f:
            chunks = f.read().split("--END--\n")
    except FileNotFoundError:
        return []
    return [c.split("\n")[:-1] for c in chunks if c]


class Fleet(object):
    """One fleet: its own FLEET_STATE, fake fleet/codex bins, relay.json, key and token files (mode 0600)."""

    def __init__(self, tmp, name, key, token):
        self.name, self.key, self.token = name, key, token
        self.root = os.path.join(tmp, name)
        self.state = os.path.join(self.root, "state")
        self.bin = os.path.join(self.root, "bin")
        self.secrets = os.path.join(self.root, "secrets")
        for d in (self.state, self.bin, self.secrets):
            os.makedirs(d)
        self.fleet_bin = os.path.join(self.bin, "fleet")
        self.codex = os.path.join(self.bin, "codex")
        for p, body in ((self.fleet_bin, FLEET_FAKE), (self.codex, CODEX_FAKE)):
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        self.key_file = self._secret("key", fleet_seal.b64_encode(key))
        self.token_file = self._secret("token", token)
        self.roster = {"cx": {"name": "cx", "cli": "codex", "mode": "prompt", "pane": "%1", "session_id": "thr-1",
                              "port": None, "status": "parked"},
                       "alice": {"name": "alice", "cli": "codex", "mode": "prompt", "pane": "%2",
                                 "session_id": "thr-2", "port": None, "status": "live"},
                       "bob": {"name": "bob", "cli": "codex", "mode": "prompt", "pane": "%3",
                               "session_id": "thr-3", "port": None, "status": "live"}}
        self.write_roster()

    def _secret(self, what, value):
        p = os.path.join(self.secrets, what)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value + "\n")
        return p

    def pub(self):
        return relay.public_key(self.key)

    def configure(self, peers):
        doc = {"self": {"name": self.name, "key_file": self.key_file},
               "relay": {"kind": "fake", "endpoint": None, "token_file": self.token_file},
               "peers": peers}
        with open(os.path.join(self.state, "relay.json"), "w") as f:
            json.dump(doc, f)

    def write_roster(self):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)

    def env(self):
        return {"FLEET_STATE": self.state, "FLEET_BIN": self.fleet_bin, "FLEET_CODEX_BIN": self.codex,
                "FLEET_TMUX_SOCKET": "relaytest-%d" % os.getpid(), "FLEET_WAKE_SPAWN": "0", "FLEET_WAKE_QUIET": "0",
                "CLAUDECODE": "", "FLEET_RELAY_CONFIG": "", "XDG_CONFIG_HOME": os.path.join(self.root, "xdg"),
                "CODEX_HOME": os.path.join(self.root, "codex"), "KIRO_HOME": os.path.join(self.root, "kiro"),
                "FLEET_CLAUDE_JSON": os.path.join(self.root, "claude.json"),
                "FLEET_AGY_HOME": os.path.join(self.root, "agy")}

    def inbox(self, lane):
        return mesh._parse_lines(os.path.join(self.state, "inbox", "%s.jsonl" % lane))


class RelayBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="relaytest-")
        self._saved = dict(os.environ)
        self.a = Fleet(self.tmp, "alpha", KEY_A, TOKEN_A)
        self.b = Fleet(self.tmp, "bravo", KEY_B, TOKEN_B)
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": ["cx", "DECIDE"]}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx", "DECIDE"]}})
        self.relay = FakeRelay()
        self.relay.admit("alpha", TOKEN_A)
        self.relay.admit("bravo", TOKEN_B)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    @contextlib.contextmanager
    def at(self, fleet):
        """Run as fleet `fleet`: its FLEET_STATE, fake bins, PATH."""
        old = dict(os.environ)
        os.environ.update(fleet.env())
        os.environ.pop("FLEET_RELAY_CONFIG", None)
        os.environ["PATH"] = fleet.bin + os.pathsep + old.get("PATH", "")
        try:
            yield
        finally:
            os.environ.clear()
            os.environ.update(old)

    def send(self, fleet, frm, to, text):
        with self.at(fleet):
            return mesh.deliver(frm, to, text)

    def pump(self, fleet, token=None):
        with self.at(fleet):
            cfg = relay.load_config()
            return relay.pump_once(cfg, FakeClient(self.relay, token or relay.relay_token(cfg)))

    def round_trip(self):
        """A pushes, B pulls and acks, A pulls the ack."""
        self.pump(self.a)
        rb = self.pump(self.b)
        ra = self.pump(self.a)
        return rb, ra

    def texts(self, fleet, lane):
        return [m["text"] for m in fleet.inbox(lane)]

    def acks(self, fleet, lane):
        return [m["text"] for m in fleet.inbox(lane) if m.get("text", "").startswith("RELAY-ACK")]



class TestReceiptRecovery(RelayBase):
    def test_receipts_survive_retry_capacity_and_expiry_until_mailbox_recovers(self):
        for i in range(5):
            self.send(self.a, "alice", "DECIDE@bravo", "message %d" % i)
        self.pump(self.a)
        self.pump(self.b)
        path = os.path.join(self.a.state, "inbox", "alice.jsonl")
        append = mesh._append_line

        def blocked(candidate, line):
            if candidate == path:
                raise OSError(errno.EACCES, "fixture mailbox is temporarily unwritable")
            append(candidate, line)

        with patch.object(relay, "RETRY_MAX_ITEMS", 2), patch.object(mesh, "_append_line", blocked):
            self.pump(self.a)
        clock = time.time() + 7 * 3600
        with patch.object(time, "time", return_value=clock):
            self.pump(self.a)
            self.pump(self.a)
        receipts = self.acks(self.a, "alice")
        self.assertEqual(len(receipts), 5, receipts)
        self.assertTrue(all(" queued " in text for text in receipts), receipts)
        self.assertEqual(self.texts(self.b, "DECIDE"), ["message %d" % i for i in range(5)])

    def test_a_receipt_for_a_retired_desk_goes_to_its_successor(self):
        self.send(self.a, "WATCH", "DECIDE@bravo", "hello")
        self.pump(self.a)
        self.pump(self.b)
        path = os.path.join(self.a.state, "desks-off.json")
        with open(path, "w") as f:
            f.write("{")
        with contextlib.suppress(relay.RelayReceiveError):
            self.pump(self.a)
        self.assertEqual(self.acks(self.a, "WATCH") + self.acks(self.a, "ROUTE"), [], "held while nobody knows")
        with open(path, "w") as f:
            json.dump({"WATCH": {"retired": True}}, f)
        with patch.object(time, "time", return_value=time.time() + 3600):
            self.pump(self.a)
            self.pump(self.a)
        self.assertEqual(self.acks(self.a, "WATCH"), [])
        receipt, = self.acks(self.a, "ROUTE")
        self.assertIn("[sent to WATCH: ", receipt)

    def test_a_refused_push_from_an_old_desk_does_not_stop_the_relay(self):
        path = os.path.join(self.a.state, "desks-off.json")
        with open(path, "w") as f:
            f.write("{")
        self.send(self.a, "WATCH", "DECIDE@bravo", "too big")
        self.send(self.a, "alice", "DECIDE@bravo", "after it")
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["cx", "DECIDE"]}})
        self.send(self.b, "bob", "DECIDE@alpha", "inbound")
        self.pump(self.b)
        real, first = FakeClient.send, []

        def send(client, body):
            first.append(body["id"])
            if body["id"] == first[0]:
                raise relay.RelayHTTPError(413, "too big")
            return real(client, body)

        with patch.object(FakeClient, "send", send):
            self.pump(self.a)
            self.pump(self.a)
        self.pump(self.b)
        with patch.object(time, "time", return_value=time.time() + 3600):  # past the gap the refused message left
            self.pump(self.b)
        self.assertEqual(self.texts(self.b, "DECIDE"), ["after it"])
        self.assertEqual(len([t for t in self.texts(self.a, "DECIDE") if "inbound" in t]), 1, "receiving goes on")
        self.assertEqual(self.acks(self.a, "WATCH") + self.acks(self.a, "ROUTE"), [], "held while nobody knows")
        with open(path, "w") as f:
            json.dump({"WATCH": {"retired": True}}, f)
        self.pump(self.a)
        self.pump(self.a)
        refusal, = self.acks(self.a, "ROUTE")
        self.assertIn(" refused ", refusal)
        self.assertEqual(self.acks(self.a, "WATCH"), [])

    def test_a_message_to_an_old_desk_does_not_expire_while_the_file_is_damaged(self):
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["DECIDE", "WATCH"]}})
        path = os.path.join(self.b.state, "desks-off.json")
        with open(path, "w") as f:
            f.write("{")
        self.send(self.a, "alice", "WATCH@bravo", "for watch")
        self.send(self.a, "alice", "DECIDE@bravo", "for decide")
        self.pump(self.a)
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "DECIDE"), ["for decide"])
        clock = time.time() + 48 * 3600
        with patch.object(time, "time", return_value=clock):
            self.pump(self.b)
        with open(path, "w") as f:
            json.dump({"WATCH": {"retired": True}}, f)
        with patch.object(time, "time", return_value=clock + 3600):
            self.pump(self.b)
            self.pump(self.b)
        self.assertEqual(len([t for t in self.texts(self.b, "ROUTE") if "for watch" in t]), 1)

    def test_bad_held_record_does_not_block_subsequent_messages(self):
        with self.at(self.b):
            path = relay.relay_dir("retry", "alpha", "a" * 32 + ".json")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as out:
                out.write("[1]")
        self.send(self.a, "alice", "DECIDE@bravo", "ordinary message")
        self.pump(self.a)
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "DECIDE"), ["ordinary message"])
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(path + ".damaged"))

class TestCase1Main(RelayBase):
    def test_parked_lane_reached_reopened_and_acked(self):
        res = self.send(self.a, "alice", "cx@bravo", "hello from alpha")
        self.assertTrue(res.startswith("relayed cx@bravo (id "), res)
        self.assertIn("ack pending", res)
        self.assertNotIn("delivered", res)
        self.assertEqual(self.b.inbox("cx"), [], "nothing reaches B before the relay moves it")
        rb, ra = self.round_trip()
        got = self.b.inbox("cx")
        self.assertEqual([m["text"] for m in got], ["hello from alpha"])
        self.assertEqual(got[0]["from"], "alice@alpha")
        self.assertEqual(calls(self.b.fleet_bin), [["reopen", "cx", "--for-message"]], "parked lane not reopened")
        self.assertEqual(calls(self.a.fleet_bin), [], "control: fleet A reopened nothing")
        acks = self.acks(self.a, "alice")
        self.assertEqual(len(acks), 1, acks)
        self.assertRegex(acks[0], r"^RELAY-ACK [0-9a-f]{32} delivered cx@bravo: ")
        self.assertEqual([r["status"] for r in rb["received"]], ["delivered"])
        self.assertEqual([r["status"] for r in ra["received"]], ["acked"])
        # the ack goes to the sender only, as a record line: no wake typed into alice's lane
        self.assertEqual(calls(self.a.codex), [])

    def test_queued_when_no_live_lane(self):
        self.send(self.a, "alice", "DECIDE@bravo", "a call")
        self.round_trip()
        self.assertEqual(self.texts(self.b, "DECIDE"), ["a call"])
        self.assertRegex(self.acks(self.a, "alice")[0], r" queued DECIDE@bravo: ")

    def test_relay_sees_ciphertext_only(self):
        # #306: a bare "cx" matched the base64 by chance in about 3% of runs. Every needle here is long and random
        # (no chance match) or holds a '"', which never occurs inside an encoded string value.
        tag = os.urandom(12).hex()
        snd, rcv, marker = "snd-" + tag, "rcv-" + tag, "plan-" + os.urandom(24).hex()
        for fleet, lane in ((self.a, snd), (self.b, rcv)):
            fleet.roster[lane] = dict(fleet.roster["alice"], name=lane)
            fleet.write_roster()
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": [rcv]}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": [rcv]}})
        text = "the secret " + marker
        self.send(self.a, snd, "%s@bravo" % rcv, text)
        keys = ("seq", "from_lane", "to_lane", "text")
        needles = (marker, "the secret", snd, rcv, tag) + tuple('"%s"' % k for k in keys)
        with self.at(self.a):
            queued = json.dumps(relay.read_items()[0][1])
        for plain in needles:
            self.assertIn(plain, queued, "control: the plaintext item holds %r" % plain)
        self.pump(self.a)
        self.assertEqual(len(self.relay.sent), 1)
        body = self.relay.sent[0]
        self.assertEqual(sorted(body), ["ct", "eph", "from", "id", "nonce", "to", "ts", "v"])
        blob = json.dumps(body)
        for plain in needles + tuple('\\"%s\\"' % k for k in keys):  # and the escaped form, as in a nested dump
            self.assertNotIn(plain, blob)
        self.assertNotIn(marker.encode(), base64.b64decode(body["ct"]))
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, rcv), [text], "control: the sealed item still reaches the lane")


class TestCase2ExactlyOnce(RelayBase):
    def test_damaged_receive_position_replays_without_delivery_or_refusal(self):
        for invalid in (b"{bad", b"[1]", b"7", b"999999999", b"\xff", b"\0"):
            with self.subTest(position=invalid):
                self.tearDown()
                self.setUp()
                old = time.time() - 2 * 86400
                with patch.object(time, "time", return_value=old):
                    self.send(self.a, "alice", "cx@bravo", "already arrived")
                    self.pump(self.a)
                    old_envelope = self.relay.queues["bravo"][0]
                    self.pump(self.b)
                    self.pump(self.a)
                self.relay.queues["bravo"].append(old_envelope)
                path = Path(self.b.state, "relay", "recv.cursor")
                path.write_bytes(invalid)
                self.send(self.a, "alice", "cx@bravo", "new arrival")
                self.round_trip()
                self.assertEqual(self.texts(self.b, "cx"), ["already arrived", "new arrival"])
                self.assertEqual(len(self.acks(self.a, "alice")), 2)
                self.assertTrue(all(" delivered " in ack for ack in self.acks(self.a, "alice")))
                self.assertEqual([p.read_bytes() for p in path.with_name("damaged").iterdir()], [invalid])

    def test_damaged_outbox_position_replays_with_receiver_deduplication(self):
        for invalid in (b"bad", b"-1", b"999999999", b"1", b"\xff"):
            with self.subTest(position=invalid):
                self.tearDown()
                self.setUp()
                self.send(self.a, "alice", "cx@bravo", "already arrived")
                self.round_trip()
                first = next(body for body in self.relay.sent if body["from"] == "alpha")
                self.relay.accepted.remove(first["id"])  # the relay forgot it, so the receiving fleet must dedup
                path = Path(self.a.state, "relay", "outbox.offset")
                path.write_bytes(invalid)
                self.send(self.a, "alice", "cx@bravo", "new arrival")
                rb, _ = self.round_trip()
                self.assertEqual([item["status"] for item in rb["received"]], ["dup", "delivered"])
                self.assertEqual(self.texts(self.b, "cx"), ["already arrived", "new arrival"])
                self.assertEqual(len(self.acks(self.a, "alice")), 2)
                self.assertEqual([p.read_bytes() for p in path.with_name("damaged").iterdir()], [invalid])

    def test_decisions_retry_keeps_one_remote_answer_handoff(self):
        import fleet_decisions as decisions

        with self.at(self.a):
            os.environ.update(FLEET_NAME="DECIDE", FLEET_ROLE="decide")
            mesh._with_decisions(lambda rows: rows.append(
                {"id": "Q10", "status": "open", "at": mesh.now(), "from": "cx@bravo",
                 "question": "Choose a plan", "options": ["Start", "Hold"]}))
            picked = decisions.pick("Q10", option="a")
            for _ in range(2):
                decisions.retry("Q10")
            outbox = mesh._parse_lines(relay.outbox_path())
            self.assertEqual([without_note(row["text"]) for row in outbox], ["[answer Q10] a: Start"])
            self.assertEqual(picked["status"], "queued")
            delivery = mesh.get_decision("Q10")["answerDelivery"]["lanes"]["cx@bravo"]
            self.assertTrue(delivery["handoff"])
            self.assertFalse(delivery["inbox"])
            self.assertFalse(delivery["wake"])

    def test_relay_redelivery_reaches_inbox_once(self):
        self.send(self.a, "alice", "cx@bravo", "once only")
        self.pump(self.a)
        self.relay.duplicate("bravo")
        self.relay.duplicate("bravo")
        rb = self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["once only"])
        self.assertEqual([r["status"] for r in rb["received"]], ["delivered", "dup", "dup"])
        self.pump(self.a)
        self.assertEqual(len(self.acks(self.a, "alice")), 1, "duplicate acks reach the sender once")

    def test_stable_enqueue_retries_around_process_exit(self):
        peer = "cx@bravo"
        cases = (
            ("a" * 32, "before enqueue", "r._next_seq=lambda *args: os._exit(37)"),
            ("b" * 32, "after enqueue",
             "append=r._append_item\ndef interrupted(item):\n append(item)\n os._exit(37)\n"
             "r._append_item=interrupted"),
        )
        for key, message, interrupt in cases:
            with self.subTest(message=message), self.at(self.a):
                script = ("import os, fleet_relay as r\n" + interrupt
                          + "\nr.send('alice', %r, %r, stable_id=%r)" % (peer, message, key))
                env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "lib"))
                crashed = subprocess.run([sys.executable, "-c", script], env=env, timeout=5,
                                         capture_output=True, text=True)
                self.assertEqual(crashed.returncode, 37, crashed.stderr)
                first = relay.send("alice", peer, message, stable_id=key)
                self.assertEqual(relay.send("alice", peer, message, stable_id=key), first)
                with self.assertRaisesRegex(ValueError, "different content"):
                    relay.send("alice", peer, "changed answer", stable_id=key)
                matching = [item for _, item in relay.read_items() if item["id"] == key]
                self.assertEqual([item["text"] for item in matching], [message])

        self.pump(self.a)
        self.relay.duplicate("bravo")
        received = self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["before enqueue", "after enqueue"])
        self.assertIn("dup", [item["status"] for item in received["received"]])

    def test_answer_retry_reuses_remote_handoff_after_process_exit(self):
        with self.at(self.a):
            row = mesh.append_decision({"question": "Which answer?", "laneCall": True, "from": "cx@bravo",
                                        "status": "open", "options": ["round", "line"]})
            cid = row["id"]
            mesh.mark_decision(cid, "a", answer_delivery=("alice", ""))
            script = ("import os, fleet_mesh as m, fleet_relay as r\n"
                      "send=r.send\ndef interrupted(*args, **kwargs):\n send(*args, **kwargs)\n os._exit(37)\n"
                      "r.send=interrupted\nm.retry_decision_delivery(%r)" % cid)
            env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "lib"))
            crashed = subprocess.run([sys.executable, "-c", script], env=env, timeout=5,
                                     capture_output=True, text=True)
            self.assertEqual(crashed.returncode, 37, crashed.stderr)
            self.assertFalse(mesh.get_decision(cid)["answerDelivery"]["lanes"]["cx@bravo"].get("handoff"))
            result = mesh.retry_decision_delivery(cid, retry_wakes=True)
            self.assertEqual(mesh.retry_decision_delivery(cid, retry_wakes=True), result)
            step = mesh.get_decision(cid)["answerDelivery"]["lanes"]["cx@bravo"]
            self.assertEqual((step["handoff"], step["inbox"], step["wake"]), (True, False, False))
            self.assertEqual(len(list(relay.read_items())), 1)
        self.round_trip()
        self.assertEqual(self.texts(self.b, "cx"), [f"[answer {cid}] a: round"])

    def test_sender_push_retry_reaches_inbox_once(self):
        """The agent died after the relay took the item but before saving its offset: it pushes again."""
        self.send(self.a, "alice", "cx@bravo", "retry me")
        self.pump(self.a)
        with self.at(self.a):
            os.unlink(relay.relay_dir("outbox.offset"))
        self.pump(self.a)
        self.pump(self.b)
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["retry me"])

    def test_pulled_again_after_lost_cursor(self):
        self.send(self.a, "alice", "cx@bravo", "pull twice")
        self.pump(self.a)
        with self.at(self.b):
            cfg = relay.load_config()
            wire = self.relay.recv(TOKEN_B)["messages"][0]
            body = {k: v for k, v in wire.items() if k != "cursor"}
            first = relay.receive(cfg, body)
            second = relay.receive(cfg, body)
        self.assertEqual((first["status"], second["status"]), ("delivered", "dup"))
        self.assertEqual(self.texts(self.b, "cx"), ["pull twice"])


class TestCase3Order(RelayBase):
    def test_send_order_kept_when_relay_reorders(self):
        ids = ["m1", "m2", "m30", "m4", "m50"]
        for i in ids:
            self.send(self.a, "alice", "cx@bravo", i)
        self.pump(self.a)
        self.relay.reorder("bravo")
        rb = self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ids)
        self.assertIn("held", [r["status"] for r in rb["received"]], "control: the relay really reordered")

    def test_gap_past_bound_delivers_the_rest(self):
        for i in range(1, 4):
            self.send(self.a, "alice", "cx@bravo", "g%d" % i)
        self.pump(self.a)
        del self.relay.queues["bravo"][0]  # seq 1 is lost for good
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), [], "later messages wait for the gap")
        os.environ["FLEET_RELAY_GAP_S"] = "0"
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["g2", "g3"])

    def test_mailbox_storage_retries_back_off_expire_and_refuse_when_full(self):
        for text in ("first held", "refused at capacity"):
            self.send(self.a, "alice", "cx@bravo", text)
        write = mesh._append_line
        attempts = []

        def fail_mailbox(path, line):
            if path.endswith("/inbox/cx.jsonl"):
                attempts.append(line)
                raise PermissionError("synthetic mailbox storage outage")
            return write(path, line)

        now = time.time()
        with patch.object(relay, "RETRY_MAX_ITEMS", 1, create=True), patch.object(relay, "RETRY_EXPIRE_S", 5, create=True):
            with patch.object(mesh, "_append_line", fail_mailbox), patch.object(time, "time", return_value=now):
                self.round_trip()
                self.pump(self.b)
                self.assertEqual(len(attempts), 1)
                self.assertEqual(len(self.acks(self.a, "alice")), 1)
                self.assertIn("retry queue is full", self.acks(self.a, "alice")[0])
            with patch.object(mesh, "_append_line", fail_mailbox), patch.object(time, "time", return_value=now + 3):
                self.pump(self.b)
                self.assertEqual(len(attempts), 2)
            with patch.object(mesh, "_append_line", fail_mailbox), patch.object(time, "time", return_value=now + 6):
                self.pump(self.b)
                self.pump(self.a)
                self.assertEqual(len(attempts), 2)
        self.assertIn("storage retry expired", self.acks(self.a, "alice")[-1])
        self.send(self.a, "alice", "cx@bravo", "after bounded expiry")
        self.round_trip()
        self.assertEqual(self.texts(self.b, "cx"), ["after bounded expiry"])

    def test_per_sender_seq_is_per_pair(self):
        self.send(self.a, "alice", "cx@bravo", "x")
        self.send(self.a, "bob", "cx@bravo", "y")
        with self.at(self.a):
            seqs = [it["seq"] for _, it in relay.read_items()]
        self.assertEqual(seqs, [1, 2])


class TestCase4Refusals(RelayBase):
    def outbox(self, fleet):
        with self.at(fleet):
            return relay.read_items()

    def test_unknown_fleet_refused_nothing_written(self):
        with self.at(self.a):
            with self.assertRaises(ValueError) as cm:
                mesh.deliver("alice", "cx@charlie", "who?")
        self.assertIn("unknown fleet 'charlie'", str(cm.exception))
        self.assertEqual(self.outbox(self.a), [])
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "inbox", "cx.jsonl")), "no local fallback")
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "inbox")), "no inbox written at all")

    def test_unknown_fleet_via_peer_send_tool(self):
        with self.at(self.a):
            with self.assertRaises(ValueError):
                mesh.t_peer_send({"from": "alice", "to": "cx@charlie", "text": "x"})

    def test_no_relay_config_refused(self):
        os.unlink(os.path.join(self.a.state, "relay.json"))
        with self.at(self.a):
            with self.assertRaises(ValueError) as cm:
                mesh.deliver("alice", "cx@bravo", "x")
        self.assertIn("no relay config", str(cm.exception))
        self.assertEqual(self.outbox(self.a), [])

    def test_bad_addresses_refused(self):
        with self.at(self.a):
            for bad in ("a@b@bravo", "@bravo", "cx@", "c/x@bravo", "cx@Bravo"):
                with self.assertRaises(ValueError, msg=bad):
                    mesh.deliver("alice", bad, "x")
        self.assertEqual(self.outbox(self.a), [])

    def test_lane_outside_allowlist_refused_and_acked(self):
        self.send(self.a, "alice", "bob@bravo", "not allowed")
        rb, _ = self.round_trip()
        self.assertEqual(self.b.inbox("bob"), [])
        self.assertEqual([r["status"] for r in rb["received"]], ["refused"])
        acks = self.acks(self.a, "alice")
        self.assertEqual(len(acks), 1)
        self.assertRegex(acks[0], r" refused bob@bravo: bob is not on fleet bravo's allowlist")

    def test_bad_token_refused_and_acked(self):
        self.send(self.a, "alice", "cx@bravo", "bad token")
        st = self.pump(self.a, token="tok-wrong")
        self.assertEqual(st["refused"], 1)
        self.assertEqual(self.relay.sent, [])
        self.pump(self.b)
        self.assertEqual(self.b.inbox("cx"), [])
        acks = self.acks(self.a, "alice")
        self.assertEqual(len(acks), 1)
        self.assertRegex(acks[0], r" refused cx@bravo: refused before sending: the relay refused this fleet's token")
        self.assertNotIn("tok-wrong", json.dumps(self.a.inbox("alice")))

    def test_tampered_ciphertext_refused_and_acked(self):
        self.send(self.a, "alice", "cx@bravo", "tamper me")
        self.pump(self.a)
        self.relay.tamper("bravo")
        rb, _ = self.round_trip()
        self.assertEqual(self.b.inbox("cx"), [])
        self.assertEqual([r["status"] for r in rb["received"]], ["refused"])
        acks = self.acks(self.a, "alice")
        self.assertEqual(len(acks), 1)
        self.assertRegex(acks[0], r" refused cx@bravo: refused by fleet bravo: the message failed authentication")

    def test_tampered_does_not_use_up_the_seq(self):
        """A forged copy is refused but the genuine message with the same id still gets through."""
        self.send(self.a, "alice", "cx@bravo", "real one")
        self.pump(self.a)
        self.relay.duplicate("bravo")
        self.relay.tamper("bravo", 0)
        self.pump(self.b)
        self.assertEqual(self.texts(self.b, "cx"), ["real one"])

    def test_unknown_sender_fleet_dropped(self):
        """A fleet B has no key for: dropped and logged, nothing written, nothing acked (no key to seal with)."""
        c = Fleet(self.tmp, "charlie", bytes(range(50, 82)), "tok-charlie-x")
        c.configure({"bravo": {"pub": self.b.pub(), "allow": ["cx"]}})
        self.relay.admit("charlie", "tok-charlie-x")
        self.send(c, "alice", "cx@bravo", "from a stranger")
        self.pump(c)
        rb = self.pump(self.b)
        self.assertEqual([r["status"] for r in rb["received"]], ["dropped"])
        self.assertEqual(self.b.inbox("cx"), [])
        with self.at(self.b):
            self.assertEqual([it for _, it in relay.read_items()], [])

    def test_forged_ack_from_relay_is_dropped(self):
        """An ack the relay invents (wrong key) never reaches a sender's inbox."""
        self.send(self.a, "alice", "cx@bravo", "x")
        with self.at(self.a):
            cfg = relay.load_config()
            sent = relay.read_items()[0][1]
            hdr = {"v": 1, "id": "f" * 32, "from": "bravo", "to": "alpha", "ts": sent["ts"]}
            forged = fleet_seal.seal_item(bytes(range(200, 232)), self.a.pub_raw(), hdr,
                                          {"kind": "ack", "of": sent["id"], "status": "delivered", "detail": "x"})
            r = relay.receive(cfg, forged)
        self.assertEqual(r["status"], "refused")
        self.assertEqual(self.acks(self.a, "alice"), [])

    def test_key_file_mode_checked(self):
        os.chmod(self.a.key_file, 0o644)
        self.send(self.a, "alice", "cx@bravo", "x")
        with self.at(self.a):
            cfg = relay.load_config()
            with self.assertRaises(relay.RelayError) as cm:
                relay.relay_key(cfg)
        self.assertIn("chmod 600", str(cm.exception))
        self.assertNotIn(fleet_seal.b64_encode(KEY_A), str(cm.exception))


def _pub_raw(self):
    return fleet_seal.x25519(self.key, fleet_seal.BASE_POINT)


Fleet.pub_raw = _pub_raw


class TestCase6Secrets(RelayBase):
    def walk(self):
        for top in (self.a.root, self.b.root):
            for d, _, files in os.walk(top):
                if d.endswith("secrets"):
                    continue
                for n in files:
                    p = os.path.join(d, n)
                    with open(p, "rb") as f:
                        yield p, f.read()

    def test_no_secret_in_any_state_file_log_argv_or_inbox(self):
        self.send(self.a, "alice", "cx@bravo", "m1")
        self.send(self.a, "alice", "bob@bravo", "m2")  # a refusal path too
        self.round_trip()
        self.pump(self.a, token="tok-wrong")  # and a bad-token path (logs it)
        needles = [TOKEN_A, TOKEN_B, fleet_seal.b64_encode(KEY_A), fleet_seal.b64_encode(KEY_B)]
        files = list(self.walk())
        self.assertTrue(any(p.endswith("fleet.log") for p, _ in files), "control: a log was written")
        self.assertTrue(any(p.endswith(".argv") for p, _ in files), "control: argv was recorded")
        for p, data in files:
            for n in needles:
                self.assertNotIn(n.encode(), data, "secret found in %s" % p)
        # control: the scan finds a planted secret
        with open(os.path.join(self.a.state, "planted"), "w") as f:
            f.write(TOKEN_A)
        self.assertTrue(any(TOKEN_A.encode() in d for _, d in self.walk()), "control: scan must see a plant")
        for k, v in os.environ.items():
            for n in needles:
                self.assertNotIn(n, v, "secret in env %s" % k)

    def test_no_listening_socket(self):
        real_bind, real_listen = socket.socket.bind, socket.socket.listen
        opened = []

        def bind(sock, addr):
            opened.append(("bind", addr))
            raise AssertionError("relay code bound a socket")

        def listen(sock, *a):
            opened.append(("listen",))
            raise AssertionError("relay code listened")
        socket.socket.bind, socket.socket.listen = bind, listen
        try:
            self.send(self.a, "alice", "cx@bravo", "no ports")
            self.round_trip()
            # control: the patch really catches a bind
            with self.assertRaises(AssertionError):
                socket.socket(socket.AF_INET, socket.SOCK_STREAM).bind(("127.0.0.1", 0))
        finally:
            socket.socket.bind, socket.socket.listen = real_bind, real_listen
        self.assertEqual(opened, [("bind", ("127.0.0.1", 0))])
        self.assertEqual(self.texts(self.b, "cx"), ["no ports"])

    def test_cli_needs_no_secret_on_argv(self):
        env = dict(os.environ, **self.a.env())
        p = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_relay.py"), "check"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("fleet alpha, peers bravo", p.stdout)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_relay.py"), "pub"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        self.assertEqual(p.stdout.strip(), self.a.pub())
        self.assertNotIn(fleet_seal.b64_encode(KEY_A), p.stdout + p.stderr)


class TestCase7BareName(RelayBase):
    def test_bare_name_is_local_and_ignores_relay_config(self):
        with open(os.path.join(self.a.state, "relay.json"), "w") as f:
            f.write("{ broken")
        res = self.send(self.a, "alice", "bob", "local hello")
        self.assertTrue(res.startswith("delivered alice -> bob"), res)
        self.assertEqual(self.texts(self.a, "bob"), ["local hello"])
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relay")), "bare send touched the relay dir")

    def test_bare_invalid_name_still_refused_as_before(self):
        with self.at(self.a):
            with self.assertRaises(ValueError) as cm:
                mesh.deliver("alice", "c/x", "x")
        self.assertIn("invalid lane name", str(cm.exception))

    def test_remote_sender_never_rearms_a_goal(self):
        self.assertIsNone(mesh.rearm_reason("ROUTE@alpha", "about Q12", {"calls": ["Q12"]}))
        self.assertIsNone(mesh.rearm_reason("DECIDE@alpha", "[answer Q12] a", {"calls": ["Q12"]}))
        self.assertEqual(mesh.rearm_reason("tafk-x", "about Q12", {"calls": ["Q12"]}), "names Q12",
                         "control: a local sender naming the call still re-arms")


class TestSeal(unittest.TestCase):
    def test_rfc7748_section_6_1(self):
        a = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
        b = bytes.fromhex("5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb")
        shared = bytes.fromhex("4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742")
        self.assertEqual(fleet_seal.x25519(a, fleet_seal.x25519(b, fleet_seal.BASE_POINT)), shared)
        self.assertEqual(fleet_seal.x25519(b, fleet_seal.x25519(a, fleet_seal.BASE_POINT)), shared)

    def test_rfc8439_section_2_8_2(self):
        key = bytes(range(0x80, 0xa0))
        nonce = bytes.fromhex("070000004041424344454647")
        aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
        pt = b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, " \
             b"sunscreen would be it."
        ct = fleet_seal.seal(key, nonce, pt, aad)
        self.assertEqual(ct[-16:].hex(), "1ae10b594f09e26a7e902ecbd0600691")
        self.assertEqual(ct[:16].hex(), "d31a8d34648e60db7b86afbc53ef7ec2")
        self.assertEqual(fleet_seal.open_(key, nonce, ct, aad), pt)

    def test_rfc8439_section_2_3_2(self):
        block = fleet_seal.chacha_block(bytes(range(32)), 1, bytes.fromhex("000000090000004a00000000"))
        self.assertEqual(block.hex(), "10f1e7e4d13b5915500fdd1fa32071c4c7d1f4c733c068030422aa9ac3d46c4e"
                                      "d2826446079faa0914c2d705d98b02a2b5129cd1de164eb9cbd083e8a2503c4e")

    def test_blocks_side_by_side_match_blocks_one_at_a_time(self):
        """chacha_stream runs many blocks as lanes of one integer: each lane, and each batch of CHACHA_LANES, must
        come out as if computed alone, up to the last 32-bit counter."""
        key, nonce = bytes(range(7, 39)), bytes(range(12))

        def reference_block(counter):  # RFC 8439 2.3 one block at a time on a state list, apart from chacha_stream
            state = list(struct.unpack("<16I", b"expand 32-byte k" + key + struct.pack("<I", counter) + nonce))
            x = list(state)
            for _ in range(10):
                for a, b, c, d in ((0, 4, 8, 12), (1, 5, 9, 13), (2, 6, 10, 14), (3, 7, 11, 15),
                                   (0, 5, 10, 15), (1, 6, 11, 12), (2, 7, 8, 13), (3, 4, 9, 14)):
                    fleet_seal.quarter_round(x, a, b, c, d)
            return struct.pack("<16I", *((w + s) & fleet_seal.WORD_MASK for w, s in zip(x, state)))

        for counter in (0, 1, 2**32 - 9):
            alone = b"".join(reference_block(counter + j) for j in range(9))
            self.assertEqual(b"".join(fleet_seal.chacha_block(key, counter + j, nonce) for j in range(9)), alone)
            self.assertEqual(fleet_seal.chacha_stream(key, nonce, counter, 9), alone, counter)
            with patch.object(fleet_seal, "CHACHA_LANES", 4):
                self.assertEqual(fleet_seal.chacha_stream(key, nonce, counter, 9), alone, counter)
        with self.assertRaises(struct.error):
            fleet_seal.chacha_stream(key, nonce, 2**32 - 1, 2)  # the block counter never wraps
        self.assertEqual(fleet_seal.chacha_stream(key, nonce, 0, 0), b"")
        data = bytes(range(256)) * 2 + b"\xff" * 63
        with patch.object(fleet_seal, "CHACHA_LANES", 3):
            small = fleet_seal.seal(key, nonce, data, b"aad")
        self.assertEqual(fleet_seal.seal(key, nonce, data, b"aad"), small)
        self.assertEqual(fleet_seal.open_(key, nonce, small, b"aad"), data)

    def test_every_header_field_is_authenticated(self):
        a, b = KEY_A, KEY_B
        pub_a = fleet_seal.x25519(a, fleet_seal.BASE_POINT)
        pub_b = fleet_seal.x25519(b, fleet_seal.BASE_POINT)
        import time
        hdr = {"v": 1, "id": "a" * 32, "from": "alpha", "to": "bravo", "ts": int(time.time())}
        w = fleet_seal.seal_item(a, pub_b, hdr, {"kind": "msg", "text": "x"})
        roster = {"alpha": pub_a, "zulu": pub_a}
        self.assertEqual(fleet_seal.open_item(b, "bravo", roster, w)["text"], "x")
        for field, val in (("id", "b" * 32), ("ts", hdr["ts"] - 1), ("from", "zulu")):
            bad = dict(w, **{field: val})
            with self.assertRaises(ValueError, msg=field):
                fleet_seal.open_item(b, "bravo", roster, bad)
        with self.assertRaises(ValueError):
            fleet_seal.open_item(b, "alpha", {"alpha": pub_a}, dict(w, to="alpha"))


if __name__ == "__main__":
    unittest.main()
