"""Issue #920 items 8 and 9: peer_inbox shows a natively delivered message once, and a delivered relay receipt never wakes.

Pure Python: no tmux, its own FLEET_STATE. FLEET_TEST_ROOT points the loader at another checkout (for a red run).
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.environ.get("FLEET_TEST_ROOT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import fleet_mesh as mesh  # noqa: E402
import fleet_relay as relay  # noqa: E402
import fleet_relay_file as relay_file  # noqa: E402

LONG = "DIET-LONG-BODY " + "x" * 200 + " DIET-TAIL-MARK"
STUB = "already reached you as a native message"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dietmesh-")
        self._env = dict(os.environ)
        os.environ["FLEET_STATE"] = os.path.join(self.tmp, "state")
        os.environ["FLEET_NAME"] = "DIETA"
        os.environ.pop("FLEET_RELAY_CONFIG", None)
        os.makedirs(os.path.join(os.environ["FLEET_STATE"], "inbox"))
        roster = {n: {"name": n, "cli": "claude", "mode": "prompt", "pane": "%%%d" % i, "status": "live"}
                  for i, n in enumerate(("DIETA", "DIETB"), 1)}
        with open(os.path.join(os.environ["FLEET_STATE"], "roster.json"), "w") as f:
            json.dump(roster, f)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def inbox(self, lane):
        return os.path.join(os.environ["FLEET_STATE"], "inbox", "%s.jsonl" % lane)

    def pending_row(self, text=LONG, n=1):
        ts = mesh.now()
        rec = {"id": "%s-DIETB-%d" % (ts, n), "at": ts, "from": "DIETA", "to": "DIETB", "text": text,
               "native": "pending"}
        with open(self.inbox("DIETB"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def hook(self, msg, response=True, to="DIETB"):
        payload = {"hook_event_name": "PostToolUse", "tool_name": "SendMessage",
                   "tool_input": {"to": to, "message": msg, "summary": "s"}}
        if response:
            payload["tool_response"] = {"success": True}
        return payload


class TestInboxShowsNativeOnce(Base):
    def test_linked_row_with_same_text_is_a_stub(self):
        rec = self.pending_row()
        self.assertTrue(mesh.mirror(self.hook("[sent %s] %s" % (rec["at"], LONG))).startswith("linked"))
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn(STUB, out)
        self.assertNotIn("DIET-TAIL-MARK", out)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("from DIETA:", out)

    def test_all_true_prints_the_linked_row_in_full(self):
        rec = self.pending_row()
        mesh.mirror(self.hook("[sent %s] %s" % (rec["at"], LONG)))
        out = mesh.t_peer_inbox({"name": "DIETB", "all": True})
        self.assertIn("DIET-TAIL-MARK", out)
        self.assertNotIn(STUB, out)

    def test_stub_clips_the_first_line_to_80(self):
        rec = self.pending_row("a" * 120 + "\nsecond line")
        mesh.mirror(self.hook("[sent %s] %s" % (rec["at"], rec["text"])))
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn(": " + "a" * 80 + " ... (" + STUB, out)
        self.assertNotIn("second line", out)

    def test_link_whose_sendmessage_text_differs_is_shown_in_full(self):
        self.pending_row()
        self.assertTrue(mesh.mirror(self.hook("a different note entirely")).startswith("linked"))
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn("DIET-TAIL-MARK", out)
        self.assertNotIn(STUB, out)

    def test_link_without_a_tool_response_is_shown_in_full(self):
        rec = self.pending_row()
        mesh.mirror(self.hook("[sent %s] %s" % (rec["at"], LONG), response=False))
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn("DIET-TAIL-MARK", out)
        self.assertNotIn(STUB, out)

    def test_native_copy_with_success_is_a_stub(self):
        self.assertTrue(mesh.mirror(self.hook(LONG)).startswith("mirrored"))
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn(STUB, out)
        self.assertNotIn("DIET-TAIL-MARK", out)
        full = mesh.t_peer_inbox({"name": "DIETB", "all": True})
        self.assertIn("DIET-TAIL-MARK", full)

    def test_native_copy_without_a_tool_response_is_shown_in_full(self):
        mesh.mirror(self.hook(LONG, response=False))
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn("DIET-TAIL-MARK", out)
        self.assertNotIn(STUB, out)

    def test_ordinary_unread_row_is_shown_in_full(self):
        mesh.deliver("DIETA", "DIETB", LONG, record_only=True)
        out = mesh.t_peer_inbox({"name": "DIETB"})
        self.assertIn("DIET-TAIL-MARK", out)
        self.assertNotIn(STUB, out)

    def test_inbox_file_and_cursor_are_unchanged_by_the_stub(self):
        rec = self.pending_row()
        mesh.mirror(self.hook("[sent %s] %s" % (rec["at"], LONG)))
        with open(self.inbox("DIETB")) as f:
            before = f.read()
        mesh.t_peer_inbox({"name": "DIETB"})
        with open(self.inbox("DIETB")) as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(mesh.read_cursor("DIETB"), 1)


class TestDeliveredReceiptIsQuiet(Base):
    def drive_ack(self, status):
        sent = {"id": "m-1", "kind": "msg", "to": "peerb", "from_lane": "DIETA", "to_lane": "DIETB"}
        with patch.object(relay, "read_items", return_value=[(0, sent)]), \
                patch.object(relay, "resolve_peer", return_value="peerb"), \
                patch.object(relay, "sender_ref", return_value="peerb"):
            return relay._on_ack({}, "peerb", {"of": "m-1", "status": status, "detail": "d"})

    def rows(self, lane="DIETA"):
        return mesh._parse_lines(self.inbox(lane))

    def test_delivered_ack_is_in_the_inbox_and_never_wakes(self):
        self.assertEqual(self.drive_ack("delivered"), ("acked", "delivered"))
        rows = self.rows()
        self.assertEqual([r["id"] for r in rows], ["relay-ack-m-1-delivered"])
        self.assertIn("RELAY-ACK m-1 delivered", mesh.t_peer_inbox({"name": "DIETA", "all": True}))
        self.assertEqual(mesh._rewake_lines("DIETA")[0], 0)

    def test_delivered_ack_shows_in_peer_inbox(self):
        self.drive_ack("delivered")
        self.assertIn("RELAY-ACK m-1 delivered", mesh.t_peer_inbox({"name": "DIETA"}))

    def test_refused_ack_still_wakes(self):
        self.assertEqual(self.drive_ack("refused"), ("acked", "refused"))
        self.assertNotIn("quiet", self.rows()[0])
        self.assertEqual(mesh._rewake_lines("DIETA")[0], 1)

    def test_queued_ack_still_wakes(self):
        self.drive_ack("queued")
        self.assertEqual(mesh._rewake_lines("DIETA")[0], 1)

    def file_receipt(self, status):
        meta = {"xfer": "x1", "state": status, "to_lane": "DIETB", "to": "peerb", "from_lane": "DIETA",
                "detail": "d", "receipt_pending": True}
        with patch.object(relay, "sender_ref", return_value="peerb"):
            relay_file._write_sender_receipt(meta)
        return mesh._parse_lines(self.inbox("DIETA"))

    def test_delivered_file_receipt_never_wakes(self):
        rows = self.file_receipt("delivered")
        self.assertEqual(rows[0]["id"], "relay-file-ack-x1-delivered")
        self.assertIn("RELAY-FILE-ACK x1 delivered", mesh.t_peer_inbox({"name": "DIETA", "all": True}))
        self.assertEqual(mesh._rewake_lines("DIETA")[0], 0)

    def test_failed_file_receipt_still_wakes(self):
        rows = self.file_receipt("failed")
        self.assertNotIn("quiet", rows[0])
        self.assertEqual(mesh._rewake_lines("DIETA")[0], 1)

    def test_receipt_row_is_quiet_only_when_delivered(self):
        self.assertEqual(relay.receipt_row("i", "DIETA", "t", "delivered").get("quiet"), "receipt")
        for st in ("queued", "refused", "failed"):
            self.assertNotIn("quiet", relay.receipt_row("i", "DIETA", "t", st))


if __name__ == "__main__":
    unittest.main()
