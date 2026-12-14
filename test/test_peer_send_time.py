"""Issue #776: every peer message carries the kit-stamped UTC send time, and every reader sees it.

usage: test_peer_send_time.py [unittest args]

No tmux, no network: inbox rows are written through fleet_mesh and fleet_relay in a temp FLEET_STATE.
"""
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_mesh as mesh  # noqa: E402
import fleet_relay  # noqa: E402
import fleet_burn  # noqa: E402

ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def epoch(ts):
    return datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = dict(os.environ)
        os.environ["FLEET_STATE"] = self.dir
        for k in ("FLEET_NAME", "FLEET_ROLE", "CLAUDECODE", "TMUX"):
            os.environ.pop(k, None)
        os.makedirs(os.path.join(self.dir, "inbox"), exist_ok=True)
        with open(os.path.join(self.dir, "roster.json"), "w") as f:
            json.dump({}, f)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.dir, ignore_errors=True)

    def rows(self, name):
        return mesh._parse_lines(mesh._inbox_path(name))

    def put(self, name, rec):
        mesh._append_line(mesh._inbox_path(name), json.dumps(rec))


class InboxLine(Base):
    def test_peer_inbox_shows_send_time_and_age(self):
        self.put("pstb", {"id": "x1", "at": "2026-01-01T00:00:00Z", "from": "psta", "to": "pstb", "text": "hi"})
        out = mesh.t_peer_inbox({"name": "pstb"})
        self.assertRegex(out, r"^\[sent 2026-01-01T00:00:00Z, \d+d ago\] from psta: hi$")

    def test_fresh_send_age_is_under_a_minute(self):
        mesh.deliver("psta", "pstb", "fresh")
        rec = self.rows("pstb")[-1]
        self.assertRegex(rec["at"], ISO)
        out = mesh.t_peer_inbox({"name": "pstb"})
        self.assertEqual(out, "[sent %s, <1m ago] from psta: fresh" % rec["at"])

    def test_age_buckets(self):
        now = epoch("2026-06-01T12:00:00Z")
        self.assertEqual(mesh.age_text("2026-06-01T11:59:31Z", now), "<1m")
        self.assertEqual(mesh.age_text("2026-06-01T11:53:00Z", now), "7m")
        self.assertEqual(mesh.age_text("2026-06-01T09:45:00Z", now), "2h15m")
        self.assertEqual(mesh.age_text("2026-05-29T12:00:00Z", now), "3d")
        self.assertEqual(mesh.age_text("2026-06-01T12:05:00Z", now), "<1m")  # a clock ahead never reads negative
        self.assertEqual(mesh.age_text("garbage", now), "")
        self.assertEqual(mesh.age_text(None, now), "")

    def test_row_without_time_shows_no_age(self):
        self.put("pstb", {"id": "x2", "from": "psta", "to": "pstb", "text": "old"})
        self.assertEqual(mesh.t_peer_inbox({"name": "pstb"}), "[sent ?] from psta: old")

    def test_relayed_row_shows_sender_time_not_receive_time(self):
        self.put("pstb", {"id": "x3", "at": "2026-01-02T00:00:00Z", "sentAt": "2026-01-01T23:50:00Z",
                          "from": "far@peer", "to": "pstb", "text": "r"})
        self.assertIn("[sent 2026-01-01T23:50:00Z, ", mesh.t_peer_inbox({"name": "pstb"}))

    def test_native_copy_marker_kept(self):
        self.put("pstb", {"id": "x4", "at": "2026-01-01T00:00:00Z", "from": "psta", "to": "pstb", "text": "n",
                          "via": "native"})
        self.assertRegex(mesh.t_peer_inbox({"name": "pstb"}), r"\] from psta \(native copy\): n$")


class Pointer(Base):
    def test_pointer_names_the_rows_send_time(self):
        self.put("pstb", {"id": "p1", "at": "2026-01-01T00:00:05Z", "from": "psta", "to": "pstb", "text": "a"})
        self.put("pstb", {"id": "p2", "at": "2026-01-01T00:00:09Z", "from": "other", "to": "pstb", "text": "b"})
        note = mesh.wake_note("psta", "pstb", {"mesh": True})
        self.assertTrue(note.startswith("[fleet] message from psta: run peer_inbox to read it (sent "
                                        "2026-01-01T00:00:05Z)"), note)

    def test_pointer_without_a_row_has_no_time(self):
        self.assertTrue(mesh.wake_note("psta", "pstb", {"mesh": True}).startswith(
            "[fleet] message from psta: run peer_inbox to read it"))
        self.assertNotIn("(sent", mesh.wake_note("psta", "pstb", {"mesh": True}))

    def test_pointer_regex_takes_old_and_new_and_never_glues(self):
        self.put("pstb", {"id": "p1", "at": "2026-01-01T00:00:05Z", "from": "psta", "to": "pstb", "text": "a"})
        new, old = mesh.wake_note("psta", "pstb", {"mesh": True}), "[fleet] message from psta: run peer_inbox to read it"
        for one in (new, old, new + " (no peer_inbox tool? read /x/inbox/pstb.jsonl)"):
            self.assertTrue(mesh._POINTER.match(mesh._squash(one)), one)
        self.assertFalse(mesh._POINTER.match(mesh._squash(new + new)))
        self.assertTrue(mesh._POINTERS.match(mesh._squash(new + old + new)))

    def test_burn_still_reads_the_sender(self):
        self.put("pstb", {"id": "p1", "at": "2026-01-01T00:00:05Z", "from": "psta", "to": "pstb", "text": "a"})
        c = mesh.wake_note("psta", "pstb", {"mesh": True})
        self.assertEqual(c[len(fleet_burn.POINTER):].split(":", 1)[0], "psta")


class OpenCodeAndNative(Base):
    def test_opencode_first_part_unchanged_hint_has_time(self):
        parts = mesh.opencode_parts("psta", "pstb", "hello", {"cli": "opencode", "mesh": True}, "2026-01-01T00:00:05Z")
        self.assertEqual(parts[0]["text"], "[fleet message from psta] hello")  # what opencode_confirm looks for
        self.assertIn("(sent 2026-01-01T00:00:05Z)", parts[1]["text"])

    def test_native_reply_carries_the_rows_time(self):
        for typed in (True, False):
            out = mesh.native_reply("psta", "pstb", "2026-01-01T00:00:05Z", typed)
            self.assertIn("starting with `[sent 2026-01-01T00:00:05Z] `", out)
            self.assertIn("Now call SendMessage", out)


class Relay(Base):
    def cfg(self):
        return {"self": {"name": "home"}, "peers": {"peer": {"allow": ["pstb"]}}}

    def test_send_stamps_sent_at_in_the_sealed_body(self):
        cfg = {"self": {"name": "home"}, "peers": {"peer": {"allow": []}}}
        orig = fleet_relay.load_config
        fleet_relay.load_config = lambda path=None: cfg
        try:
            fleet_relay.send("psta", "pstb@peer", "over")
        finally:
            fleet_relay.load_config = orig
        item = [it for _, it in fleet_relay.read_items() if it.get("kind") == "msg"][-1]
        self.assertRegex(item["sentAt"], ISO)
        self.assertNotIn("sentAt", fleet_relay.HEADER)  # so it rides in the sealed inner body

    def deliver(self, inner_extra):
        inner = {"kind": "msg", "seq": 1, "from_lane": "psta", "to_lane": "pstb", "text": "far"}
        inner.update(inner_extra)
        fleet_relay._process(self.cfg(), "peer", "m%d" % len(self.rows("pstb")), inner)
        return self.rows("pstb")[-1]

    def test_receiver_keeps_the_senders_time(self):
        rec = self.deliver({"sentAt": "2026-01-01T00:00:05Z"})
        self.assertEqual(rec["sentAt"], "2026-01-01T00:00:05Z")
        self.assertRegex(rec["at"], ISO)

    def test_old_sender_without_sent_at_falls_back(self):
        rec = self.deliver({})
        self.assertNotIn("sentAt", rec)

    def test_bad_or_future_sent_at(self):
        self.assertNotIn("sentAt", self.deliver({"sentAt": "yesterday; rm"}))
        self.assertNotIn("sentAt", self.deliver({"sentAt": 12345}))
        rec = self.deliver({"sentAt": "2999-01-01T00:00:00Z"})
        self.assertLessEqual(epoch(rec["sentAt"]), epoch(rec["at"]))  # clamped to the receive time


if __name__ == "__main__":
    unittest.main()
