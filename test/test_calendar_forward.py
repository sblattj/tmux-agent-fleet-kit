"""Issue #651: the calendar forward sender. Scrubbed CAL-EVENT records go from a work fleet to the primary fleet's INBOX.

Every sender run is the real `bin/fleet inbox calendar forward` in a subprocess, with its own temp state, config and
inbox.toml, a fixed calendar clock (FLEET_NOW) and a fake whosaid printing a made-up calendar of hostile events (emails,
phone numbers, Teams and Zoom links, meeting ids, last names, a blocklisted project word). Body, location, organizer
and join link hold SENTINEL strings that must never leave. The relay runs in process (test/relay_fake.py), so a run is
followed through to the file and the notice landing in the primary fleet's INBOX.

  OffTest       off by default: one skipped line, no source run, no state; no relay.json; this fleet being the primary
  ConfigTest    [calendar_forward] keys and values, the tomllib and subset parsers, enabled needs primary
  ScrubTest     the scrubber on hostile titles and names ("Last, First", "Dr.", an email as a name, a bare zoom link)
  AdapterTest   FLEET_CALENDAR_FORWARD=1 makes the whosaid adapter add title and display names, nothing else
  RoundTripTest the file and the CAL-EVENT notice reach INBOX@primary; records pass the check; nothing private in them
  DeltaTest     a second run sends nothing; an edit keeps its uid; cancels (source, gone, failed source, over); full resend
  ResendTest    a transfer that failed sends its records again
  HoldTest      a personal primary that takes no automatic forwarding from this company fleet (#577): one refused try,
                then the forward holds with a growing wait instead of resending every run, and goes on once turned on
  GateTest      the relay refuses a cal-events.jsonl that is off, malformed or unscrubbed, and still refuses calendar/
  ScheduleTest  `fleet schedule job calendar-forward` runs it and stays green while off
Run: python3 -m unittest test/test_calendar_forward.py
"""
import calendar
import json
import os
import re
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, LIB)
sys.path.insert(0, HERE)

import fleet_relay as relay  # noqa: E402
import fleet_relay_file as rfile  # noqa: E402
from test_relay import RelayBase  # noqa: E402

NOW = calendar.timegm((2030, 1, 10, 12, 0, 0))
WHOSAID = """#!/bin/sh
d=$(dirname "$0")
echo run >> "$d/whosaid.runs"
[ ! -e "$d/whosaid.fail" ] || { echo "cannot read SENTINEL-STDERR" >&2; exit 3; }
cat "$d/calendar.json"
"""
SECRET = {"organizer": "SENTINEL-ORGANIZER", "body": "SENTINEL-BODY call +1 555 010 9999",
          "location": "SENTINEL-ROOM", "join_url": "https://example.com/SENTINEL-LINK"}


def ev(i, start, end, subject, attendees=(), last_modified="2030-01-09T10:00:00Z", **kw):
    e = dict(SECRET, id="ev-%s" % i, source="outlook", start=start, end=end, show_as="busy", cancelled=False,
             response="accepted", kind="meeting", last_modified=last_modified, subject=subject,
             attendees=list(attendees))
    e.update(kw)
    return e


TEAMS = ev("teams", "2030-01-10T15:00:00Z", "2030-01-10T16:00:00Z",
           "Sync with Jane Doe re: launch https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc "
           "Meeting ID: 123 456 789 012 Passcode: x9Yz",
           [{"name": "Doe, Jane", "email": "jane.doe@example.com"},
            {"name": "Dr. Omar Haddad", "email": "omar@example.com"},
            {"name": "carol.white@example.com", "email": "carol.white@example.com"}])
ZOOM = ev("zoom", "2030-01-11T09:00:00Z", "2030-01-11T09:30:00Z",
          "Vendor call +1 (555) 010-4477 zoom.us/j/98765432100 pwd=abc123 dial-in 8005550100",
          [{"name": "Priya Raman (Guest)", "email": "priya@example.com"}], show_as="tentative")
FALCON = ev("falcon", "2030-01-12T14:00:00Z", "2030-01-12T15:00:00Z",
            "Project Falcon review, ask bob@example.com", [{"name": "Bob Stone"}])
DAY = ev("day", "2030-01-13", "2030-01-14", "Offsite", all_day=True, show_as="oof")
FREE = ev("free", "2030-01-14T09:00:00Z", "2030-01-14T09:30:00Z", "Focus time", show_as="free")
GONE = ev("gone", "2030-01-15T10:00:00Z", "2030-01-15T11:00:00Z", "Planning", cancelled=True)
ALL = (TEAMS, ZOOM, FALCON, DAY, FREE, GONE)
# never in a sent title or name; the first five never anywhere on the primary fleet (uids and xfer ids are hex, so
# the number-like words are checked against the text fields only)
PRIVATE = ("SENTINEL", "example.com", "Doe", "Haddad", "Raman", "@", "Stone", "White", "carol", "Falcon", "Jane",
           "Omar", "Priya", "Bob",
           "teams.microsoft", "zoom.us", "123", "x9Yz", "abc123", "555", "Passcode", "4477", "pwd", "dial")


def doc(*events, synced="2030-01-10T11:00:00Z"):
    starts = sorted(e["start"] for e in events) or [None]
    return {"events": list(events), "covers": {"first_start": starts[0], "last_start": starts[-1],
                                               "events": len(events)},
            "window": {"from": "2030-01-10T00:00:00Z", "to": "2030-01-24T00:00:00Z"}, "synced_at": synced}


class Base(RelayBase):
    def setUp(self):
        RelayBase.setUp(self)
        for k in ("FLEET_RELAY_FILE_NACK_S", "FLEET_RELAY_FILE_RETRY_S", "FLEET_RELAY_FILE_ROUNDS",
                  "FLEET_RELAY_FILE_MAX", "FLEET_RELAY_DROP", "FLEET_RELAY_FILE_WINDOW", "FLEET_INBOX_CONFIG",
                  "FLEET_CONFIG_DIR", "FLEET_NOW"):
            os.environ.pop(k, None)  # RelayBase.tearDown puts the host's environment back
        self.a.configure({"bravo": {"pub": self.b.pub(), "allow": ["INBOX", "ROUTE"]}})
        self.b.configure({"alpha": {"pub": self.a.pub(), "allow": ["INBOX", "ROUTE"]}})
        self.src = os.path.join(self.tmp, "src")
        self.cfgdir = os.path.join(self.tmp, "config")
        for d in (self.src, self.cfgdir, os.path.join(self.tmp, "home")):
            os.makedirs(d)
        with open(os.path.join(self.src, "whosaid"), "w") as f:
            f.write(WHOSAID)
        os.chmod(os.path.join(self.src, "whosaid"), 0o755)
        self.calendar(*ALL)
        self.toml('[calendar_forward]\nenabled = true\nprimary = "bravo"\nblocklist = ["Project Falcon", "Falcon"]\n')
        self.now = NOW

    def calendar(self, *events):
        with open(os.path.join(self.src, "calendar.json"), "w") as f:
            json.dump(doc(*events), f)

    def toml(self, extra, source=True):
        text = ('[sources.teams-calendar]\ncmd = ["%s", "inbox", "calendar", "whosaid"]\n' % FLEET if source else "")
        with open(os.path.join(self.cfgdir, "inbox.toml"), "w") as f:
            f.write(text + extra)

    def env(self, **kw):
        e = dict(self.a.env(), PATH=os.environ["PATH"], HOME=os.path.join(self.tmp, "home"),
                 FLEET_CONFIG_DIR=self.cfgdir, FLEET_INBOX_CONFIG=os.path.join(self.cfgdir, "inbox.toml"),
                 FLEET_NOW=str(self.now), FLEET_WHOSAID_BIN=os.path.join(self.src, "whosaid"), FLEET_ROLE="",
                 FLEET_SCHEDULE_SPAWN="0", FLEET_COST_MODE="off", LANG="en_US.UTF-8", USER="tester")
        e.pop("FLEET_BIN", None)
        e.update(kw)
        return e

    def forward(self, *args, code=0, **kw):
        r = subprocess.run([FLEET, "inbox", "calendar", "forward"] + list(args), env=self.env(**kw),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r

    def sent(self):
        """Pump both fleets until the newest transfer lands; return (records, INBOX texts on the primary)."""
        with self.at(self.a):
            names = sorted(os.listdir(rfile.sending_dir()), key=lambda n: os.path.getmtime(rfile.sending_dir(n)))
        xfer = names[-1]
        for _ in range(20):
            self.pump(self.a)
            self.pump(self.b)
            with self.at(self.a):
                if (rfile.transfer_state(xfer) or {}).get("state") == "delivered":
                    break
        self.pump(self.a)
        p = os.path.join(self.b.state, "relay", "files", "alpha", xfer, "cal-events.jsonl")
        with open(p) as f:
            recs = [json.loads(line) for line in f]
        return xfer, recs, [m["text"] for m in self.b.inbox("INBOX")]

    def state(self):
        with open(os.path.join(self.a.state, "calendar", "forward-state.json")) as f:
            return json.load(f)

    def py(self, code, **kw):
        r = subprocess.run([sys.executable, "-c", "import sys, json; sys.path.insert(0, %r)\n" % LIB + code],
                           env=self.env(**kw), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout


class OffTest(Base):
    def test_off_by_default(self):
        self.toml("")
        r = self.forward()
        self.assertEqual(r.stdout.strip(), "calendar forward: skipped: off ([calendar_forward] enabled = true in "
                                           "inbox.toml turns it on)")
        self.assertFalse(os.path.exists(os.path.join(self.src, "whosaid.runs")), "a source ran while off")
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "calendar")), "state written while off")
        self.toml('[calendar_forward]\nenabled = false\nprimary = "bravo"\n')
        self.assertIn("skipped: off", self.forward().stdout)

    def test_no_relay_and_primary_self(self):
        os.unlink(os.path.join(self.a.state, "relay.json"))
        self.assertEqual(self.forward().stdout.strip(), "calendar forward: skipped: no relay.json")
        self.a.configure({"bravo": {"pub": self.b.pub()}})
        self.toml('[calendar_forward]\nenabled = true\nprimary = "alpha"\n')
        self.assertEqual(self.forward().stdout.strip(), "calendar forward: skipped: this fleet is the primary fleet")
        self.toml('[calendar_forward]\nenabled = true\nprimary = "charlie"\n')
        r = self.forward(code=1)
        self.assertIn("primary fleet charlie is not a relay peer", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.src, "whosaid.runs")))


class ConfigTest(Base):
    def check(self, extra, subset=False):
        self.toml(extra, source=False)
        kw = {"FLEET_INBOX_TOML_SUBSET": "1"} if subset else {}
        return subprocess.run([sys.executable, "-c", "import sys, json; sys.path.insert(0, %r)\nimport fleet_inbox as I\n"
                               "try:\n    print(json.dumps(I.forward_config(I.config_path()), sort_keys=True))\n"
                               "except I.ConfigError as e:\n    print('ERR', e)\n"
                               "I.load_config(I.config_path())\n" % LIB],
                              env=self.env(**kw), capture_output=True, text=True, timeout=60)

    def test_defaults_and_keys_both_parsers(self):
        for subset in (False, True):
            r = self.check("", subset)
            got = json.loads(r.stdout)
            self.assertEqual((got["enabled"], got["primary"], got["days"], got["full_every_hours"],
                              got["ingest_fleets"], got["conflicts"], got["conflict_tentative"], got["attendees"]),
                             (False, None, 14, 24, [], False, True, "initials"))
            self.assertEqual(json.loads(self.check('[calendar_forward]\nattendees = "none"\n', subset).stdout)
                             ["attendees"], "none", subset)
            r = self.check('[calendar_forward]\nenabled = true\nprimary = "bravo"\nblocklist = ["Acme", ]\n'
                           'days = 30\nfull_every_hours = 6\ningest_fleets = ["alpha"]\ningest_token = "env:CAL_TOKEN"\n'
                           'conflicts = true\nconflict_free = false\nconflict_tentative = false\n', subset)
            self.assertEqual(r.returncode, 0, r.stderr)
            got = json.loads(r.stdout)
            self.assertEqual((got["primary"], got["blocklist"], got["days"], got["ingest_fleets"]),
                             ("bravo", ["Acme"], 30, ["alpha"]), subset)

    def test_bad_values(self):
        for extra, why in (('[calendar_forward]\nenabled = true\n', "needs primary"),
                           ('[calendar_forward]\nhome = "bravo"\n', "unknown key(s) home"),
                           ('[calendar_forward]\nprimary = "Bravo Fleet"\n', "primary must be a fleet name"),
                           ('[calendar_forward]\ndays = 0\n', "days must be a whole number"),
                           ('[calendar_forward]\nenabled = "yes"\n', "enabled must be true or false"),
                           ('[calendar_forward]\nblocklist = "Acme"\n', "blocklist must be a list"),
                           ('[calendar_forward]\nattendees = "names"\n', 'attendees must be "initials" or "none"'),
                           ('[calendar_forward]\nattendees = "first"\n', 'attendees must be "initials" or "none"'),
                           ('[calendar_forward]\nattendees = true\n', 'attendees must be "initials" or "none"')):
            r = self.check(extra)
            self.assertIn(why, r.stdout, extra)
        self.toml('[calendar_forward]\nenabled = true\n')
        self.assertIn("needs primary", self.forward(code=2).stderr)


class ScrubTest(Base):
    def scrub(self, code):
        return json.loads(self.py("import fleet_calendar_forward as F\nprint(json.dumps(%s))" % code))

    def test_names(self):
        got = self.scrub("[F.initials(n) for n in ['Doe, Jane', 'Dr. Omar Haddad', 'carol@example.com', "
                         "'Priya Raman (Guest)', 'Mx. Lee', '  ', '12345', \"O'Neil Smith\", 'Anne-Marie Lopez', "
                         "'Mary Ann Kowalski', 'zoe quinn', '\u00c9lodie Faure']]")
        self.assertEqual(got, ["J.D.", "O.H.", None, "P.R.", "L.", None, None, "O.S.", "A.L.", "M.K.", "Z.Q.",
                               "\u00c9.F."])
        got = self.scrub("[F.initials('Acme Room', ['acme']), F.scrub_attendees(['Doe, Jane', 'Jim Dale', 'x@y.io']), "
                         "F.scrub_attendees(['Doe, Jane'], mode='none'), [F.is_initials(n) for n in "
                         "['J.D.', 'L.', 'Jane', 'j.d.', 'J.D.K.', 'JD', '']]]")
        self.assertEqual(got, [None, ["J.D."], [], [True, True, False, False, False, False, False]])
        got = self.scrub("[F.scrub_title(t, n, []) for t, n in [('Plan Jane Q.Public', ['Jane Q.Public']), "
                         "('Doe2 sync', ['Jane Doe2']), ('Abcdefghijklmnopqrstuvwxyzabcdefg demo', "
                         "['Jo Abcdefghijklmnopqrstuvwxyzabcdefg'])]] + [F.initials('\u00dfara Doe')]")
        self.assertEqual(got, ["Plan Q.", "sync", "demo", None])

    def test_titles(self):
        got = self.scrub("[F.scrub_title(t, n, b) for t, n, b in ["
                         "('1:1 Jane Doe', ['Jane Doe'], []),"
                         "('Sync Jane / Omar', ['Doe, Jane', 'Dr. Omar Haddad'], []),"
                         "('Standup https://example.com/x?y=1', [], []),"
                         "('Call 555-010-4477 now', [], []),"
                         "('Join www.example.com/j/1 Meeting ID: 9988 7766', [], []),"
                         "('Acme kickoff', [], ['acme']),"
                         "('mail me at a@b.example.com', [], []),"
                         "('', [], []), (None, [], []), ('Q3 review (draft)', [], []),"
                         "('Pin the release, tel 5550100', [], []), ('Room 4 pwd=abc', [], [])]]")
        self.assertEqual(got, ["1:1", "Sync", "Standup", "Call now", "Join", "kickoff", "mail me at", "busy", "busy",
                               "Q3 review (draft)", "Pin the release", "Room 4"])

    def test_fail_closed(self):
        got = self.scrub("[F.leftover('x 1234567'), F.leftover('a://b'), F.leftover('fine title'), "
                         "F.check_record({'v': 1, 'fleet': 'alpha', 'uid': '0' * 64, 'op': 'upsert', "
                         "'start': '2030-01-10T15:00:00Z', 'end': '2030-01-10T16:00:00Z', 'allDay': False, "
                         "'busy': 'busy', 'title': 'ping x@example.com', 'attendees': [], "
                         "'updated': '2030-01-10T12:00:00Z'})]")
        self.assertEqual(got, [True, True, False, "title is not scrubbed"])


class AdapterTest(Base):
    def adapter(self, **kw):
        r = subprocess.run([FLEET, "inbox", "calendar", "whosaid"], env=self.env(**kw), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return {o["id"].split("@")[0]: o for o in map(json.loads, r.stdout.splitlines()) if "coverage" not in o}

    def test_forward_mode_adds_title_and_names_only(self):
        plain = self.adapter()
        self.assertFalse(any("title" in o or "attendees" in o for o in plain.values()), plain)
        self.assertNotIn("Jane", json.dumps(plain))
        fwd = self.adapter(FLEET_CALENDAR_FORWARD="1")
        self.assertEqual(fwd["ev-teams"]["attendees"], ["Doe, Jane", "Dr. Omar Haddad"])
        self.assertTrue(fwd["ev-teams"]["title"].startswith("Sync with Jane Doe"))
        self.assertEqual({k: {f: v for f, v in o.items() if f not in ("title", "attendees")} for k, o in fwd.items()},
                         plain)
        self.assertNotIn("SENTINEL", json.dumps(fwd))
        self.assertNotIn("@", json.dumps([o.get("attendees") for o in fwd.values()]))


class RoundTripTest(Base):
    def test_file_and_notice_reach_primary_inbox(self):
        r = self.forward()
        self.assertRegex(r.stdout.strip(), r"^calendar forward: 6 record\(s\) \(5 upsert, 1 cancel\), 1 source\(s\), "
                                           r"0 failed to INBOX@bravo \(xfer [0-9a-f]{32}\)$")
        xfer, recs, texts = self.sent()
        self.assertEqual(len(recs), 6)
        notice = [t for t in texts if t.startswith("CAL-EVENT ")]
        self.assertEqual(notice, ["CAL-EVENT %s cal-events.jsonl from alpha: 6 records (5 upsert, 1 cancel)" % xfer])
        self.assertTrue(any(t.startswith("RELAY-FILE %s from INBOX@alpha" % xfer) for t in texts), texts)
        with self.at(self.a):
            import fleet_calendar_forward as F
            for rec in recs:
                self.assertIsNone(F.check_record(rec), rec)
        ups = {r["title"]: r for r in recs if r["op"] == "upsert"}
        self.assertEqual(sorted(ups), sorted(["Sync with re: launch", "Vendor call", "review, ask", "Offsite",
                                              "Focus time"]))
        self.assertEqual(ups["Sync with re: launch"]["attendees"], ["J.D.", "O.H."])
        self.assertEqual(ups["Vendor call"]["attendees"], ["P.R."])
        self.assertEqual(ups["Vendor call"]["busy"], "tentative")
        self.assertEqual(ups["Focus time"]["busy"], "free")
        self.assertEqual((ups["Offsite"]["allDay"], ups["Offsite"]["start"], ups["Offsite"]["end"],
                          ups["Offsite"]["busy"]), (True, "2030-01-13", "2030-01-14", "busy"))
        self.assertEqual(ups["Sync with re: launch"]["start"], "2030-01-10T15:00:00Z")
        self.assertTrue(all(r["fleet"] == "alpha" and re.fullmatch(r"[0-9a-f]{64}", r["uid"]) for r in recs))
        fields = json.dumps([(x.get("title"), x.get("attendees")) for x in recs])
        blob = json.dumps(recs) + "\n".join(texts) + r.stdout + r.stderr
        for word in PRIVATE:
            self.assertNotIn(word, fields, word)
        for word in PRIVATE[:5]:
            self.assertNotIn(word, blob, word)
        for root, _, files in os.walk(self.b.state):
            for fn in files:
                with open(os.path.join(root, fn), "rb") as f:
                    self.assertNotIn(b"SENTINEL", f.read().replace(b"tok-alpha-SENTINEL", b"").replace(
                        b"tok-bravo-SENTINEL", b""), fn)
        st = self.state()
        self.assertEqual(oct(os.stat(os.path.join(self.a.state, "calendar", "forward-state.json")).st_mode & 0o777),
                         "0o600")
        self.assertNotIn("ev-", json.dumps(st))  # hashes and times only, no source id or title
        self.assertNotIn("Jane", json.dumps(st))
        self.assertEqual(os.listdir(os.path.join(self.a.state, "cal-forward-out")), [])

    def test_dry_run_sends_nothing(self):
        r = self.forward("--dry-run")
        self.assertIn("calendar forward: dry run: 6 record(s) (5 upsert, 1 cancel), 1 source(s), 0 failed; "
                      "nothing sent", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "relay", "sending")))
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "calendar", "forward-state.json")))


class DeltaTest(Base):
    def uids(self, recs):
        return {r["title"] if r["op"] == "upsert" else "cancel": r["uid"] for r in recs}

    def test_changes_only_stable_uid_and_cancels(self):
        self.forward()
        _, first, _ = self.sent()
        before = self.uids(first)
        r = self.forward()
        self.assertIn("0 record(s) (0 upsert, 0 cancel), 1 source(s), 0 failed; nothing changed", r.stdout)
        # an edit: new title and stamp, same event id: one upsert, same uid
        moved = dict(ZOOM, subject="Vendor call moved", start="2030-01-11T10:00:00Z", end="2030-01-11T10:30:00Z",
                     last_modified="2030-01-10T11:30:00Z")
        self.calendar(TEAMS, moved, FALCON, DAY, FREE, GONE)
        self.now += 300
        self.forward()
        _, recs, _ = self.sent()
        self.assertEqual([(r["op"], r["title"], r["start"]) for r in recs],
                         [("upsert", "Vendor call moved", "2030-01-11T10:00:00Z")])
        self.assertEqual(recs[0]["uid"], before["Vendor call"])
        # the source fails, then FALCON is gone: no cancel while the source fails, one once it reads again
        open(os.path.join(self.src, "whosaid.fail"), "w").close()
        self.calendar(TEAMS, moved, DAY, FREE, GONE)
        r = self.forward(code=1)
        self.assertIn("0 record(s) (0 upsert, 0 cancel), 1 source(s), 1 failed", r.stdout)
        self.assertNotIn("SENTINEL", r.stdout + r.stderr)
        os.unlink(os.path.join(self.src, "whosaid.fail"))
        self.forward()
        _, recs, _ = self.sent()
        self.assertEqual([(r["op"], r["uid"]) for r in recs], [("cancel", before["review, ask"])])
        self.assertEqual(sorted(recs[0]), ["fleet", "op", "uid", "updated", "v"])
        # the earliest event goes too: it is still ahead, so it is cancelled, not taken as aged out
        self.calendar(moved, DAY, FREE, GONE)
        self.forward()
        _, recs, _ = self.sent()
        self.assertEqual([(r["op"], r["uid"]) for r in recs], [("cancel", before["Sync with re: launch"])])
        # days pass, FREE is over and drops out of the cache: forgotten, no cancel (this run is also the daily full
        # resend, so the two live events go again)
        self.now = calendar.timegm((2030, 1, 14, 12, 0, 0))
        self.calendar(moved, DAY, GONE)
        r = self.forward()
        self.assertIn("2 record(s) (2 upsert, 0 cancel)", r.stdout)
        self.assertNotIn(before["Focus time"], json.dumps(self.state()))

    def test_full_resend(self):
        self.toml('[calendar_forward]\nenabled = true\nprimary = "bravo"\nfull_every_hours = 1\n'
                  'blocklist = ["Falcon"]\n')
        self.forward()
        self.sent()
        self.now += 1800
        self.assertIn("nothing changed", self.forward().stdout)
        self.now += 1800
        r = self.forward()
        self.assertIn("5 record(s) (5 upsert, 0 cancel)", r.stdout)  # a cancel already sent is not repeated


class ResendTest(Base):
    def test_failed_transfer_is_sent_again(self):
        self.forward()
        with self.at(self.a):
            xfer = os.listdir(rfile.sending_dir())[0]
            p = os.path.join(rfile.sending_dir(xfer), "meta.json")
        with open(p) as f:
            meta = json.load(f)
        meta["state"] = "failed"
        with open(p, "w") as f:
            json.dump(meta, f)
        self.now += 60
        r = self.forward()
        self.assertIn("6 record(s) (5 upsert, 1 cancel)", r.stdout)  # all of it, the cancel too
        self.assertEqual(self.state().get("lastRunError", {}).get("error"), "transfer failed")
        self.assertNotIn(xfer, self.state()["pending"])


class KeptErrorTest(Base):
    """#1036: the forward keeps a source's last failure, with its time, after later clean runs."""

    def set_fail(self, on=True):
        p = os.path.join(self.src, "whosaid.fail")
        if on:
            open(p, "w").close()
        else:
            os.unlink(p)

    def test_kept_after_a_clean_run_shown_with_its_age_and_replaced_by_a_newer_one(self):
        self.set_fail()
        self.forward(code=1)
        self.set_fail(False)
        self.now += 300
        self.forward()
        first = {"error": "exit 1", "at": "2030-01-10T12:00:00Z"}
        self.assertEqual(self.state().get("lastErrors"), {"teams-calendar": first})
        self.assertEqual(self.state()["last"]["failed"], 0)
        self.now = NOW + 7200
        before = self.state()
        out = self.forward("status").stdout
        line = "calendar source teams-calendar: last failed 2h ago (2030-01-10T12:00:00Z): exit 1"
        self.assertIn(line, out)
        r = subprocess.run([FLEET, "schedule", "status"], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertIn(line, r.stdout, r.stdout + r.stderr)
        self.assertEqual(self.state(), before)
        self.set_fail()
        self.forward("--dry-run")
        self.assertEqual(self.state(), before)
        self.forward(code=1)
        self.assertEqual(self.state()["lastErrors"]["teams-calendar"]["at"], "2030-01-10T14:00:00Z")

    def test_kept_when_the_send_fails_and_while_the_source_is_off(self):
        self.toml('[sources.broken]\ncmd = ["false"]\nkind = "calendar"\n'
                  '[calendar_forward]\nenabled = true\nprimary = "bravo"\n')
        r = self.forward(code=1, FLEET_RELAY_FILE_MAX="10")  # the good source's file is too big to send
        self.assertIn("not sent", r.stderr)
        self.assertEqual(sorted(self.state().get("lastErrors", {})), ["broken"])
        self.toml('[calendar_forward]\nenabled = true\nprimary = "bravo"\n')
        self.now += 300
        self.forward()
        self.assertEqual(sorted(self.state().get("lastErrors", {})), ["broken"])


class KeptTimeoutTest(Base):
    """The forward keeps and shows a time-out's own text, not only a kind (#1036)."""

    def test_a_timeout_is_shown(self):
        self.toml('[sources.slow]\ncmd = ["sleep", "30"]\nkind = "calendar"\ntimeout = 1\n'
                  '[calendar_forward]\nenabled = true\nprimary = "bravo"\n')
        self.forward()
        self.now += 300
        self.assertIn("calendar source slow: last failed 5m ago (2030-01-10T12:00:00Z): timed out after 1s",
                      self.forward("status").stdout)


class KeptRunErrorTest(Base):
    """#1036: the forward's own failure, and a job stopped at the schedule's time limit, stay after clean runs."""

    def kept(self):
        return self.state().get("lastRunError", {}).get("error")

    def cli(self, *args, **kw):
        r = subprocess.run([FLEET] + list(args), env=self.env(**kw), capture_output=True, text=True, timeout=90)
        return r.stdout

    def test_a_failed_send_stays_is_shown_and_no_peer_gets_it(self):
        self.forward(code=1, FLEET_RELAY_FILE_MAX="10")
        self.now += 300
        self.forward()
        self.assertEqual(self.state().get("lastRunError"), {"error": "send failed", "at": "2030-01-10T12:00:00Z"})
        self.now = NOW + 7200
        line = "calendar forward: last failed 2h ago (2030-01-10T12:00:00Z): send failed"
        self.assertIn(line, self.forward("status").stdout)
        self.assertIn(line, self.cli("schedule", "status"))
        got = json.loads(self.cli("schedule", "status", "--json"))["jobs"]["calendar-forward"]
        self.assertEqual(got["lastRunError"]["error"], "send failed")
        out = self.py("import fleet_calendar as C\nprint(bool(C.refuses_text(%r)), bool(C.refuses_text(%r)))"
                      % (line, json.dumps({"lastRunError": got["lastRunError"]})))
        self.assertEqual(out.split(), ["True", "True"])

    def test_failures_before_the_sources_keep_what_was_there(self):
        fail = os.path.join(self.src, "whosaid.fail")
        open(fail, "w").close()
        self.forward(code=1)
        os.unlink(fail)
        sources = self.state()["lastErrors"]
        good = '[calendar_forward]\nenabled = true\nprimary = "bravo"\n'
        relay_json = os.path.join(self.a.state, "relay.json")
        with open(relay_json) as f:
            relay_text = f.read()

        def check(what, code=1):
            before = self.state().get("lastRunError")
            self.now += 60
            self.forward("--dry-run", code=code)
            self.assertEqual(self.state().get("lastRunError"), before, what)
            self.forward(code=code)
            self.assertEqual((self.kept(), self.state()["lastErrors"]), (what, sources))

        self.toml(good.replace('"bravo"', '"zulu"'))
        check("primary is not a relay peer")
        self.toml(good.replace('"bravo"', '"bravo:nowhere"'))
        check("no such relay")
        self.toml("[calendar_forward\n")
        check("inbox config unreadable", code=2)
        self.toml(good)
        with open(relay_json, "w") as f:
            f.write("{bad")
        check("relay config unreadable")
        with open(relay_json, "w") as f:
            f.write(relay_text)
        self.py("import fleet_calendar_forward as F\n"
                "def boom(*a): raise OSError('SENTINEL-PATH')\n"
                "F.read_sources = boom\nassert F.run() == 1")
        self.assertEqual(self.kept(), "sources unreadable")
        self.py("import fleet_calendar_forward as F\n"
                "def boom(*a, **k): raise KeyError('SENTINEL-KEY')\n"
                "F.plan = boom\n"
                "try: F.run()\nexcept KeyError: pass\nelse: raise SystemExit('swallowed')")
        self.assertEqual(self.kept(), "crashed (KeyError)")
        self.assertNotIn("SENTINEL", json.dumps(self.state()))

    def test_a_broken_config_on_a_fleet_that_never_forwarded_writes_nothing(self):
        self.toml("[calendar_forward\n")
        self.forward(code=2)
        self.assertFalse(os.path.exists(os.path.join(self.a.state, "calendar", "forward-state.json")))

    def test_an_unreadable_state_file_is_left_alone(self):
        self.forward()
        path = os.path.join(self.a.state, "calendar", "forward-state.json")
        with open(path, "w") as f:
            f.write("{bad")
        self.toml('[calendar_forward]\nenabled = true\nprimary = "zulu"\n')
        self.forward(code=1)
        with open(path) as f:
            self.assertEqual(f.read(), "{bad")

    def test_a_job_stopped_at_the_time_limit_stays_after_a_clean_one(self):
        stub = os.path.join(self.src, "stub-fleet")
        for body in ("exec sleep 30", "exit 0"):
            with open(stub, "w") as f:
                f.write("#!/bin/sh\n%s\n" % body)
            os.chmod(stub, 0o755)
            for job in ("calendar", "calendar-forward"):
                self.cli("schedule", "job", job, FLEET_BIN=stub, FLEET_SCHEDULE_SCALE="0.002")
        out = self.cli("schedule", "status")
        tail = r": last failed \d+[smhd] ago \(\S+\): stopped at the time limit of 1 s"
        self.assertRegex(out, "calendar read job" + tail)
        self.assertRegex(out, "calendar forward" + tail)
        self.assertRegex(self.forward("status").stdout, "calendar forward" + tail)
        jobs = json.loads(self.cli("schedule", "status", "--json"))["jobs"]
        self.assertEqual([jobs[j]["result"] for j in ("calendar", "calendar-forward")], ["ok", "ok"])
        line = [x.strip() for x in out.splitlines() if "calendar read job" in x][0]
        self.assertEqual(self.py("import fleet_calendar as C\nprint(bool(C.refuses_text(%r)))" % line).strip(), "True")


class HoldTest(Base):
    """#577, Q1101 a: the primary is a personal fleet and this (unset, so company) fleet is not turned on there."""
    GATE = "takes no automatic forwarding"

    def setUp(self):
        Base.setUp(self)
        path = os.path.join(self.b.state, "relay.json")
        with open(path) as f:
            doc = json.load(f)
        doc["self"]["type"] = "personal"
        with open(path, "w") as f:
            json.dump(doc, f)

    def settle(self):
        """Pump both fleets until the newest transfer is delivered or failed; return its meta."""
        with self.at(self.a):
            names = sorted(os.listdir(rfile.sending_dir()), key=lambda n: os.path.getmtime(rfile.sending_dir(n)))
        for _ in range(20):
            self.pump(self.a)
            self.pump(self.b)
            with self.at(self.a):
                meta = rfile.transfer_state(names[-1]) or {}
            if meta.get("state") in ("delivered", "failed"):
                return meta
        self.set_fail("transfer %s never settled" % names[-1])

    def transfers(self):
        with self.at(self.a):
            return len(os.listdir(rfile.sending_dir()))

    def auto_forward(self, on):
        path = os.path.join(self.b.state, "relay.json")
        with open(path) as f:
            doc = json.load(f)
        doc["peers"]["alpha"]["auto_forward"] = on
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_refused_forward_holds_and_goes_on_once_turned_on(self):
        self.forward()
        meta = self.settle()
        self.assertEqual(meta["state"], "failed")
        self.assertIn(self.GATE, meta["detail"])
        self.assertEqual([t for t in (m["text"] for m in self.b.inbox("INBOX")) if t.startswith("CAL-EVENT ")], [])
        self.now += 300  # the next timer run: held, nothing sent, the reason shown
        r = self.forward()
        self.assertIn("calendar forward: held until ", r.stdout)
        self.assertIn(self.GATE, r.stdout)
        self.assertEqual(self.transfers(), 1)
        self.assertIn("held until", self.forward("status").stdout)
        self.now += 3600  # past the wait: one more try, refused again, held longer
        self.forward()
        self.assertEqual(self.settle()["state"], "failed")
        self.assertEqual(self.transfers(), 2)
        self.now += 300
        self.assertIn("held until", self.forward().stdout)
        self.assertEqual(self.transfers(), 2)
        self.assertEqual(self.state()["held"]["tries"], 2)  # the second refusal, settled by this run
        self.auto_forward(True)  # the personal box's human turns it on; the hold runs out and the records go
        self.now += 7200
        r = self.forward()
        self.assertIn("6 record(s) (5 upsert, 1 cancel)", r.stdout)
        self.assertEqual(self.settle()["state"], "delivered")
        self.now += 300
        r = self.forward()
        self.assertNotIn("held", r.stdout)
        self.assertNotIn("held", self.state())

    def bravo_peer(self, **keys):
        """Set (or, with None, drop) keys of alpha's entry in the primary's relay.json."""
        path = os.path.join(self.b.state, "relay.json")
        with open(path) as f:
            doc = json.load(f)
        entry = dict(doc["peers"]["alpha"], **keys)
        doc["peers"]["alpha"] = {k: v for k, v in entry.items() if v is not None}
        with open(path, "w") as f:
            json.dump(doc, f)

    def test_status_says_the_primary_refuses_and_stops_once_it_takes_the_calendar(self):
        """#993: the real sender against a primary that turns on the calendar forward alone, INBOX off its allow list."""
        self.bravo_peer(allow=["ROUTE"])
        self.forward()
        self.assertEqual(self.settle()["state"], "failed")
        before = self.state()
        out = self.forward("status").stdout  # at once: no second run needed, and status writes nothing
        self.assertIn("calendar forward: REFUSED by primary bravo: personal fleet bravo " + self.GATE, out)
        self.assertIn("fleet relay peer alpha --auto-forward on, or only its calendar with: --auto-forward calendar", out)
        self.assertEqual(self.state(), before)
        self.now += 300
        self.assertIn("held until", self.forward().stdout)
        out = self.forward("status").stdout
        self.assertIn("calendar forward: REFUSED by primary bravo: ", out)
        self.assertIn("held until", out)
        self.bravo_peer(auto_forward_only="calendar")
        self.now += 7200
        self.assertIn("6 record(s)", self.forward().stdout)
        self.assertEqual(self.settle()["state"], "delivered")
        texts = [m["text"] for m in self.b.inbox("INBOX")]
        self.assertEqual(len([t for t in texts if t.startswith("[company fleet] CAL-EVENT ")]), 1, texts)
        self.assertNotIn("REFUSED", self.forward("status").stdout)
        self.now += 300
        self.forward()
        self.assertNotIn("REFUSED", self.forward("status").stdout)
        self.assertEqual([k for k in self.state() if k in ("held", "refused")], [])

    def test_status_names_a_refusal_that_does_not_hold(self):
        self.auto_forward(True)
        self.bravo_peer(allow=["ROUTE"])  # `on` leaves the allow list in charge
        self.forward()
        self.assertEqual(self.settle()["state"], "failed")
        for _ in range(2):
            out = self.forward("status").stdout
            self.assertIn("REFUSED by primary bravo: INBOX is not on fleet bravo's allowlist", out)
            self.assertNotIn("held until", out)
            self.now += 300
            self.forward()  # settles the refusal, tries again

    def test_another_failure_does_not_hold(self):
        self.auto_forward(True)
        self.forward()
        with self.at(self.a):
            xfer = os.listdir(rfile.sending_dir())[0]
            p = os.path.join(rfile.sending_dir(xfer), "meta.json")
        with open(p) as f:
            meta = json.load(f)
        meta.update(state="failed", detail="no answer from the peer")
        with open(p, "w") as f:
            json.dump(meta, f)
        self.now += 60
        r = self.forward()
        self.assertIn("6 record(s) (5 upsert, 1 cancel)", r.stdout)
        self.assertNotIn("held", self.state())


class GateTest(Base):
    def collect(self, text, name="cal-events.jsonl", **kw):
        d = os.path.join(self.tmp, "out")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        with open(p, "w") as f:
            f.write(text)
        return self.py("import fleet_relay_file as F\ntry:\n    F.collect([%r]); print('sent')\n"
                       "except ValueError as e:\n    print('refused', e)\n" % p, **kw).strip()

    GOOD = {"v": 1, "fleet": "alpha", "uid": "a" * 64, "op": "upsert", "start": "2030-01-10T15:00:00Z",
            "end": "2030-01-10T16:00:00Z", "allDay": False, "busy": "busy", "title": "Design review",
            "attendees": ["J.D."], "updated": "2030-01-10T12:00:00Z"}

    def test_events_file_gate(self):
        good = json.dumps(self.GOOD) + "\n"
        self.assertEqual(self.collect(good), "sent")
        for bad, why in ((dict(self.GOOD, title="call jane@example.com"), "title is not scrubbed"),
                         (dict(self.GOOD, title="Falcon sync"), "title is not scrubbed"),
                         (dict(self.GOOD, attendees=["Jane Doe"]), "attendees must be initials"),
                         (dict(self.GOOD, attendees=["Jane"]), "attendees must be initials"),
                         (dict(self.GOOD, body="x"), "keys must be exactly"),
                         (dict(self.GOOD, start="2030-01-10 15:00"), "start or end malformed")):
            self.assertIn(why, self.collect(json.dumps(bad) + "\n"), bad)
        self.assertIn("is not JSON", self.collect("not json\n"))
        self.toml('[calendar_forward]\nenabled = true\nprimary = "bravo"\nattendees = "none"\n')
        self.assertIn('attendees must be [] while attendees = "none"', self.collect(good))
        self.assertEqual(self.collect(json.dumps(dict(self.GOOD, attendees=[])) + "\n"), "sent")
        self.toml('[calendar_forward]\nenabled = false\nprimary = "bravo"\n')
        self.assertIn("calendar forward is off", self.collect(good))
        self.assertEqual(self.collect(good, name="other.jsonl"), "sent")  # only that file name is the forward's

    def test_calendar_dir_still_refused(self):
        self.forward()
        out = self.py("import fleet_relay_file as F\nfor p in %r:\n    try:\n        F.collect([p]); print('sent')\n"
                      "    except ValueError as e:\n        print('refused', e)\n"
                      % ([os.path.join(self.a.state, "calendar", n) for n in ("forward-state.json", "forward-salt")],))
        self.assertEqual([x.split()[0] for x in out.splitlines()], ["refused", "refused"], out)
        self.assertIn("calendar data never leaves this fleet", out)
        with self.at(self.a):
            import fleet_calendar as C
            self.assertIsNone(C.refuses_text("CAL-EVENT %s cal-events.jsonl from alpha: 6 records (5 upsert, 1 cancel)"
                                             % ("0" * 32)))


class InitialsTest(Base):
    """#868: a forwarded record carries no attendee first or full name, in attendees or in the title."""
    NAMES = ("Jane", "Omar", "Priya", "Bob", "Doe", "Haddad", "Raman", "Stone", "carol")

    def names_in(self, recs):
        fields = json.dumps([(x.get("title"), x.get("attendees")) for x in recs])
        return [n for n in self.NAMES if re.search(r"(?<![A-Za-z])%s(?![A-Za-z])" % n, fields)]

    def test_initials_by_default(self):
        self.forward()
        _, recs, _ = self.sent()
        self.assertEqual(self.names_in(recs), [], recs)
        ups = {r["title"]: r for r in recs if r["op"] == "upsert"}
        self.assertEqual(ups["Sync with re: launch"]["attendees"], ["J.D.", "O.H."])
        self.assertEqual(ups["Vendor call"]["attendees"], ["P.R."])
        self.assertEqual(ups["review, ask"]["attendees"], ["B.S."])

    def test_changed_scrub_resends_live_events(self):
        """A change in what the scrub sends changes a record's content, so the next run sends every live event whose
        attendees changed again: how events a sender before #868 sent with first names get their initials."""
        self.forward()
        self.sent()
        self.assertIn("0 record(s)", self.forward().stdout)
        self.toml('[calendar_forward]\nenabled = true\nprimary = "bravo"\nattendees = "none"\n'
                  'blocklist = ["Project Falcon", "Falcon"]\n')
        self.assertIn("3 record(s) (3 upsert, 0 cancel)", self.forward().stdout)  # the three with attendees

    def test_none_sends_no_attendees(self):
        self.toml('[calendar_forward]\nenabled = true\nprimary = "bravo"\nattendees = "none"\n'
                  'blocklist = ["Project Falcon", "Falcon"]\n')
        self.forward()
        _, recs, _ = self.sent()
        self.assertEqual(self.names_in(recs), [], recs)
        self.assertEqual([r["attendees"] for r in recs if r["op"] == "upsert"], [[]] * 5)
        self.assertNotIn(".", "".join(r["title"] for r in recs if r["op"] == "upsert"))


class ScheduleTest(Base):
    def test_job_runs_and_is_green_while_off(self):
        self.toml("")
        r = subprocess.run([FLEET, "schedule", "job", "calendar-forward"], env=self.env(FLEET_BIN=FLEET),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(self.a.state, "schedule", "calendar-forward.json")) as f:
            got = json.load(f)
        self.assertEqual(got.get("result"), "ok", got)
        with open(os.path.join(self.a.state, "schedule", "calendar-forward.out")) as f:
            self.assertIn("calendar forward: skipped: off", f.read())


if __name__ == "__main__":
    unittest.main()
