"""Issue #651 (the trigger): on the primary fleet, `fleet inbox poll` ingests each cal-events.jsonl transfer a peer
dropped on INBOX, then runs the conflict check (lib/fleet_calendar_trigger.py). Loopback Google stub, made-up data.

  TriggerTest   a dropped transfer is ingested by the poll (once: the next poll sends nothing); off, not the primary,
                a fleet not opted in, or a transfer to another lane: silent, no request, no state; an auth failure
                is one INBOX-ERR and the transfer is tried again; a refused line is not retried; --no-mark ingests
                nothing; --json keeps one JSON object per stdout line; a bad table is one INBOX-ERR
  EndToEndTest  records built by the sender's own record() from two fleets go through the poll's ingest into the
                store, and the overlapping pair is exactly one CAL-CONFLICT line; the next poll prints none
Run: python3 -m unittest test/test_calendar_trigger.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, HERE)
from test_calendar_ingest import Stub  # noqa: E402  the same loopback Google Calendar v3
sys.path.remove(HERE)

NOW = 1893456000  # 2030-01-01T00:00:00Z: every event below is in the future
ON = ('[calendar_forward]\nenabled = true\nprimary = "home"\ningest_fleets = ["alpha", "beta"]\n'
      'ingest_token = "env:CALTRIG_TOKEN"\nconflicts = true\n')


def up(uid, fleet="alpha", start="2030-01-10T15:00:00Z", end="2030-01-10T16:00:00Z", title="Design review",
       updated="2030-01-09T10:00:00Z"):
    return {"v": 1, "fleet": fleet, "uid": uid, "op": "upsert", "start": start, "end": end, "allDay": False,
            "busy": "busy", "title": title, "attendees": ["Jane"], "updated": updated}


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="cal-trigger-")
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("home", "state", "config", "drop"):
            os.makedirs(os.path.join(self.t, d))
        self.stub = Stub()
        self.addCleanup(self.stub.close)
        self.state = os.path.join(self.t, "state")
        self.drop = os.path.join(self.t, "drop")
        self.env = {"PATH": os.environ["PATH"], "HOME": os.path.join(self.t, "home"), "FLEET_STATE": self.state,
                    "FLEET_CONFIG_DIR": os.path.join(self.t, "config"), "USER": "tester", "LANG": "en_US.UTF-8",
                    "FLEET_TMUX_SOCKET": "caltrigger-none-%d" % os.getpid(), "FLEET_COST_MODE": "off",
                    "FLEET_ROLE": "", "FLEET_RELAY_DROP": self.drop, "FLEET_CALENDAR_GOOGLE_API": self.stub.url,
                    "CALTRIG_TOKEN": "tok-trigger-1", "FLEET_NOW": str(NOW), "TZ": "UTC",
                    "FLEET_SCHEDULE_SPAWN": "0"}
        with open(os.path.join(self.state, "relay.json"), "w") as f:
            json.dump({"self": {"name": "home", "key_file": os.path.join(self.t, "key")},
                       "relay": {"kind": "http"}}, f)
        self.config(ON)
        self.n = 0

    def config(self, text):
        with open(os.path.join(self.t, "config", "inbox.toml"), "w") as f:
            f.write(text)

    def transfer(self, recs, frm="alpha", to_lane="INBOX"):
        """Drop a delivered relay transfer and index it as fleet_relay_file does; returns its dir."""
        self.n += 1
        x = "%032x" % self.n
        d = os.path.join(self.drop, frm, x)
        os.makedirs(d)
        with open(os.path.join(d, "cal-events.jsonl"), "w") as f:
            for r in recs:
                f.write(json.dumps(r, sort_keys=True) + "\n")
        with open(os.path.join(self.drop, "index.jsonl"), "a") as f:
            f.write(json.dumps({"xfer": x, "from": frm, "from_lane": "INBOX", "to_lane": to_lane,
                                "files": [{"name": "cal-events.jsonl", "size": 1, "sha256": "0" * 64}],
                                "size": 1, "sha256": "0" * 64, "at": "2030-01-01T00:00:00Z", "path": d}) + "\n")
        return d

    def poll(self, *extra):
        p = subprocess.run([FLEET, "inbox", "poll"] + list(extra), env=self.env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def store(self, fleet="alpha"):
        try:
            with open(os.path.join(self.state, "calendar", "fleet-events", fleet + ".jsonl")) as f:
                return [json.loads(x) for x in f if x.strip()]
        except FileNotFoundError:
            return None

    def trigger_state(self):
        return os.path.join(self.state, "calendar", "forward", "trigger.json")

    def conflict_lines(self, p):
        return [x for x in p.stdout.splitlines() if x.startswith("CAL-CONFLICT")]


class TriggerTest(Base):
    def test_poll_ingests_a_dropped_transfer_once(self):
        self.transfer([up("a" * 64)])
        p = self.poll()
        self.assertEqual([r["method"] for r in self.stub.writes()], ["POST", "POST"], p.stderr)  # calendar, event
        self.assertEqual([r["uid"] for r in self.store()], ["a" * 64])
        self.assertIn("INBOX-NOTE calendar-forward ingested alpha/", p.stderr)
        self.assertIn("1 applied, 0 skipped, 0 refused", p.stderr)
        before = len(self.stub.requests)
        p = self.poll()
        self.assertEqual(len(self.stub.requests), before, "a taken transfer is not ingested again")
        self.assertNotIn("calendar-forward ingested", p.stderr)

    def test_off_not_primary_not_opted_in_or_another_lane_is_silent(self):
        cases = (("", "alpha", "INBOX"), ('[calendar_forward]\nenabled = false\n', "alpha", "INBOX"),
                 (ON.replace('primary = "home"', 'primary = "delta"'), "alpha", "INBOX"),
                 (ON.replace('primary = "home"\n', ''), "alpha", "INBOX"),
                 (ON, "gamma", "INBOX"), (ON, "alpha", "ROUTE"))
        for text, frm, lane in cases:
            self.config(text.replace("conflicts = true\n", ""))
            open(os.path.join(self.drop, "index.jsonl"), "w").close()  # one case's transfer only
            self.transfer([up("b" * 64, fleet=frm)], frm=frm, to_lane=lane)
            p = self.poll()
            self.assertNotIn("calendar-forward", p.stdout + p.stderr, (text, frm, lane))
            self.assertNotIn("CAL-CONFLICT", p.stdout)
        self.assertEqual(self.stub.requests, [])
        self.assertFalse(os.path.exists(self.trigger_state()))
        self.assertIsNone(self.store())

    def test_auth_failure_is_reported_and_tried_again(self):
        d = self.transfer([up("c" * 64)])
        self.stub.force = 403
        p = self.poll()
        self.assertIn("INBOX-ERR calendar-forward ingest alpha/", p.stdout)
        self.assertIn("calendar.app.created", p.stdout)
        self.assertNotIn("tok-trigger-1", p.stdout + p.stderr)
        self.stub.force = None
        p = self.poll()
        self.assertIn("1 applied", p.stderr)
        with open(self.trigger_state()) as f:
            self.assertIn(os.path.realpath(d), json.load(f)["done"])

    def test_a_refused_line_is_not_retried(self):
        self.transfer([up("d" * 64, fleet="beta")])  # the record says beta, the relay says alpha
        p = self.poll()
        self.assertIn("0 applied, 0 skipped, 1 refused", p.stderr)
        p = self.poll()
        self.assertNotIn("calendar-forward ingested", p.stderr)
        self.assertEqual(self.stub.writes(), [])

    def test_no_mark_ingests_nothing(self):
        self.transfer([up("e" * 64)])
        self.poll("--no-mark")
        self.assertEqual(self.stub.requests, [])
        self.assertFalse(os.path.exists(self.trigger_state()))

    def test_json_lines_stay_json(self):
        self.transfer([up("1" * 64), up("2" * 64, start="2030-01-10T15:30:00Z", end="2030-01-10T16:30:00Z",
                                         title="Dentist")])
        self.stub.force = 403
        p = self.poll("--json")
        rows = [json.loads(x) for x in p.stdout.splitlines() if x.strip()]
        self.assertTrue(any(r.get("source") == "calendar-forward" and "error" in r for r in rows), p.stdout)
        self.stub.force = None
        p = self.poll("--json")
        rows = [json.loads(x) for x in p.stdout.splitlines() if x.strip()]
        hits = [r for r in rows if r.get("source") == "calendar-conflicts"]
        self.assertEqual(len(hits), 1, p.stdout)
        self.assertTrue(hits[0]["line"].startswith("CAL-CONFLICT cc-"))
        self.assertEqual(hits[0]["conflict"]["type"], "conflict")

    def test_a_bad_table_is_one_error(self):
        self.config(ON + "bogus = 1\n")
        self.transfer([up("f" * 64)])
        p = self.poll()
        self.assertEqual([x for x in p.stdout.splitlines() if "calendar-forward" in x],
                         ["INBOX-ERR calendar-forward [calendar_forward]: unknown key(s) bogus (known: enabled, "
                          "primary, attendees, blocklist, days, full_every_hours, ingest_fleets, ingest_token, "
                          "conflicts, conflict_free, conflict_tentative)"])
        self.assertEqual(self.stub.requests, [])


class EndToEndTest(Base):
    def sender_record(self, fleet, item):
        """A CAL-EVENT record built by the sender's own code (fleet_calendar_forward.record)."""
        code = ("import sys, json; sys.path.insert(0, %r)\nimport fleet_calendar_forward as F\n"
                "item = json.loads(sys.argv[1])\n"
                "uid = F.uid_of('salt-%s', 'calendar-test', item['id'])\n"
                "print(json.dumps(F.record(item, fleet=%r, uid=uid, updated='2030-01-01T00:00:00Z')))\n"
                % (LIB, fleet, fleet))
        p = subprocess.run([sys.executable, "-c", code, json.dumps(item)], env=self.env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        rec = json.loads(p.stdout)
        self.assertIsNotNone(rec)
        return rec

    def test_two_fleets_overlap_is_one_conflict(self):
        a = self.sender_record("alpha", {"id": "evt-1", "start": "2030-01-10T15:00:00Z", "end": "2030-01-10T16:00:00Z",
                                         "status": "confirmed", "showAs": "busy", "title": "Design review",
                                         "attendees": ["Jane Doe"]})
        b = self.sender_record("beta", {"id": "evt-2", "start": "2030-01-10T15:30:00Z", "end": "2030-01-10T16:30:00Z",
                                        "status": "confirmed", "showAs": "busy", "title": "Dentist"})
        c = self.sender_record("beta", {"id": "evt-3", "start": "2030-01-11T09:00:00Z", "end": "2030-01-11T10:00:00Z",
                                        "status": "confirmed", "showAs": "busy", "title": "Gym"})
        self.transfer([a], frm="alpha")
        self.transfer([b, c], frm="beta")
        p = self.poll()
        self.assertEqual(len(self.store("alpha")), 1, p.stderr)
        self.assertEqual(len(self.store("beta")), 2, p.stderr)
        self.assertEqual(sum(1 for r in self.stub.writes() if r["path"] == ["calendars"]), 2)  # one per fleet
        lines = self.conflict_lines(p)
        self.assertEqual(len(lines), 1, p.stdout + p.stderr)
        self.assertRegex(lines[0], r'^CAL-CONFLICT cc-[0-9a-f]{12} 2030-01-10T15:00:00Z\.\.2030-01-10T16:00:00Z '
                                   r'"Design review" fleet=alpha x 2030-01-10T15:30:00Z\.\.2030-01-10T16:30:00Z '
                                   r'"Dentist" fleet=beta options=keep\|move\|decline-draft$')
        self.assertEqual(self.conflict_lines(self.poll()), [], "a pair already told is not printed again")


if __name__ == "__main__":
    unittest.main()
