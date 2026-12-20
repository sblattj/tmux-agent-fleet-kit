"""fleet relay messages (issue #954): recent relay messages in and out, newest first, text and --json.

Two FLEET_STATE dirs as two fleets over the in-process fake relay (test_relay.RelayBase). Each fleet sends the other
one message; the list is read through bin/fleet, the entry point a UI or a person runs.
"""
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, HERE)

import fleet_relay as relay  # noqa: E402
from test_relay import RelayBase  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")


class MessagesBase(RelayBase):
    def run_fleet(self, fleet, *args):
        with self.at(fleet):
            env = dict(os.environ)
        return subprocess.run([FLEET, "relay", "messages", *args], env=env, text=True, timeout=60,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def listed(self, fleet, *args):
        p = self.run_fleet(fleet, "--json", *args)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["messages"]

    def exchange(self):
        """alice@alpha -> cx@bravo (two lines), then bob@bravo -> cx@alpha, each carried and acked."""
        self.send(self.a, "alice", "cx@bravo", "hello from alpha\nsecond   line")
        self.round_trip()
        self.send(self.b, "bob", "cx@alpha", "reply from bravo")
        self.pump(self.b)
        self.pump(self.a)
        self.pump(self.b)


class TestMessages(MessagesBase):
    def test_lists_in_and_out_with_peer_lanes_status_and_one_line(self):
        self.exchange()
        rows = self.listed(self.a)
        self.assertEqual(len(rows), 2, rows)
        by_dir = {r["dir"]: r for r in rows}
        out, inc = by_dir["out"], by_dir["in"]
        self.assertEqual((out["peer"], out["from_lane"], out["to_lane"], out["status"], out["line"]),
                         ("bravo", "alice", "cx", "delivered", "hello from alpha second line"))
        self.assertEqual((inc["peer"], inc["from_lane"], inc["to_lane"], inc["status"], inc["line"]),
                         ("bravo", "bob", "cx", "delivered", "reply from bravo"))
        for r in rows:
            self.assertRegex(r["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertRegex(r["id"], r"^[0-9a-f]{32}$")
            self.assertEqual(r["relay"], "default")
        self.assertEqual([r["at"] for r in rows], sorted((r["at"] for r in rows), reverse=True), "newest first")
        # the other side sees the mirror image
        rows_b = {r["dir"]: r for r in self.listed(self.b)}
        self.assertEqual((rows_b["in"]["from_lane"], rows_b["in"]["line"]), ("alice", "hello from alpha second line"))
        self.assertEqual((rows_b["out"]["to_lane"], rows_b["out"]["peer"]), ("cx", "alpha"))

    def test_a_refused_message_lists_with_the_reason(self):
        self.send(self.a, "alice", "bob@bravo", "seeds for the shed")  # bob is not on bravo's list
        self.round_trip()
        [row] = self.listed(self.b)
        self.assertEqual((row["dir"], row["status"], row["line"]), ("in", "refused", "seeds for the shed"))
        self.assertIn("allowlist", row["detail"])
        self.assertIsNone(self.listed(self.a)[0]["detail"], "a sent one has none")

    def test_text_output_has_one_row_per_message(self):
        self.exchange()
        p = self.run_fleet(self.a)
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 2, p.stdout)
        self.assertTrue(any(" in " in l and "bravo" in l and "bob -> cx" in l and "reply from bravo" in l
                            for l in lines), lines)
        self.assertTrue(any(" out " in l and "alice -> cx" in l and "hello from alpha second line" in l
                            for l in lines), lines)

    def test_an_unacked_send_is_pending(self):
        self.send(self.a, "alice", "cx@bravo", "not carried yet")
        rows = self.listed(self.a)
        self.assertEqual([(r["dir"], r["status"], r["line"]) for r in rows], [("out", "pending", "not carried yet")])

    def test_long_text_is_clipped_to_one_line(self):
        self.send(self.a, "alice", "cx@bravo", "x" * 500)
        line = self.listed(self.a)[0]["line"]
        self.assertLessEqual(len(line), 120)
        self.assertTrue(line.endswith("..."), line)

    def test_limit_and_since_cut_the_list_and_an_older_seen_row_still_lists(self):
        self.exchange()
        # a seen row from before #954: no lanes, no line; it lists with its delivery detail
        seen = os.path.join(self.a.state, "relay", "seen", "bravo.jsonl")
        with open(seen, "a") as f:
            f.write(json.dumps({"id": "ab" * 16, "seq": 9, "status": "queued", "detail": "queued x -> cx",
                                "at": "2026-01-02T03:04:05Z"}) + "\n")
            f.write("not json\n")
        rows = self.listed(self.a)
        self.assertEqual(len(rows), 3, rows)
        old = rows[-1]
        self.assertEqual((old["dir"], old["at"], old["from_lane"], old["line"]),
                         ("in", "2026-01-02T03:04:05Z", None, "queued x -> cx"))
        self.assertEqual(len(self.listed(self.a, "--limit", "1")), 1)
        self.assertEqual(self.listed(self.a, "--limit", "1")[0]["at"], rows[0]["at"])
        self.assertEqual(len(self.listed(self.a, "--since", "1h")), 2)
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relay", "damaged")),
                         "a listing never writes to relay state")

    def test_a_bad_since_is_refused(self):
        p = self.run_fleet(self.a, "--since", "soon")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("--since", p.stderr)

    def test_no_relay_lists_nothing(self):
        os.unlink(os.path.join(self.a.state, "relay.json"))
        p = self.run_fleet(self.a)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "no relay messages")
        self.assertEqual(self.listed(self.a), [])

    def test_every_relay_is_listed_and_relay_narrows_to_one(self):
        self.exchange()
        second = os.path.join(self.a.state, "relays", "zulu")
        os.makedirs(os.path.join(second, "relay"))
        with open(os.path.join(self.a.state, "relay.json")) as f:
            doc = json.load(f)
        with open(os.path.join(second, "relay.json"), "w") as f:
            json.dump(doc, f)
        with open(os.path.join(second, "relay", "outbox.jsonl"), "w") as f:
            f.write(json.dumps({"kind": "msg", "id": "cd" * 16, "from": "alpha", "to": "bravo", "from_lane": "alice",
                                "to_lane": "DECIDE", "seq": 1, "ts": 1767323045, "sentAt": "2026-01-02T03:04:05Z",
                                "text": "via the second relay"}) + "\n")
        rows = self.listed(self.a)
        self.assertEqual(sorted(r["relay"] for r in rows), ["default", "default", "zulu"])
        self.assertEqual(rows[-1]["line"], "via the second relay")
        only = self.listed(self.a, "--relay", "zulu")
        self.assertEqual([(r["relay"], r["to_lane"]) for r in only], [("zulu", "DECIDE")])
        p = self.run_fleet(self.a)
        self.assertIn("relay=zulu", p.stdout)

    def test_seen_rows_record_lanes_and_line(self):
        self.exchange()
        with open(os.path.join(self.b.state, "relay", "seen", "alpha.jsonl")) as f:
            row = json.loads(f.readline())
        self.assertEqual((row["from_lane"], row["to_lane"], row["line"]),
                         ("alice", "cx", "hello from alpha second line"))
        self.assertEqual(relay.one_line("a\n b\t c"), "a b c")


if __name__ == "__main__":
    unittest.main()
