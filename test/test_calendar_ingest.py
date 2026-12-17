"""Issue #651 (ingest part): `fleet calendar ingest` writes CAL-EVENT relay files into a private Google sub-calendar
per fleet, against a stubbed Google Calendar API on loopback. All data is made up.

  ApplyTest     create (the sub-calendar, then the event with the uid as its id, private, no attendees, no updates
                sent), update, cancel, all-day date bodies, busy mapping; the store is 0600 with the latest per uid
  ReplayTest    the same file again sends no request at all; an older record is skipped; a late older upsert after a
                cancel does not bring the event back; a re-created event after a cancel goes through 409 -> PUT
  RefuseTest    a field outside the schema, a fleet that differs from the relay's, a bad uid, v 2, a cancel with
                extra fields: refused and logged (reason, line and uid only), the good lines still applied, exit 1
  OptInTest     forwarding off by default, a fleet not opted in, the primary fleet's own name and a fleet that is not the
                primary: every line refused, no request, nothing stored; a literal token
                is refused as config; inbox.toml still loads for INBOX with the table in it (tomllib and the subset)
  DryRunTest    --dry-run sends no write, creates no calendar and writes no store or state
  AuthTest      a 403 exits 3 and names the calendar.app.created scope
Run: python3 -m unittest test/test_calendar_ingest.py
"""
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402  binds without the getfqdn lookup (#367)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
SECRET_TITLE = "Zebra planning sync"
UID_A = "a" * 64
UID_B = "b" * 64
UID_C = "c" * 64


class Stub:
    """A tiny Google Calendar v3: calendars.insert, events insert/update/delete, deleted ids kept (409 on insert)."""

    def __init__(self):
        self.requests = []
        self.events = {}      # (cal, id) -> body
        self.deleted = set()  # (cal, id)
        self.force = None
        stub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, doc=None):
                raw = b"" if doc is None else json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                u = urllib.parse.urlparse(self.path)
                parts = [urllib.parse.unquote(p) for p in u.path.split("/") if p][2:]  # drop calendar/v3
                stub.requests.append({"method": self.command, "path": parts, "query": urllib.parse.parse_qs(u.query),
                                      "body": body, "auth": self.headers.get("Authorization")})
                if stub.force:
                    return self._send(stub.force, {"error": {"code": stub.force}})
                if parts == ["calendars"] and self.command == "POST":
                    return self._send(200, {"id": "cal-%d" % len(stub.requests), "summary": body.get("summary")})
                if len(parts) >= 3 and parts[0] == "calendars" and parts[2] == "events":
                    cal = parts[1]
                    if self.command == "POST" and len(parts) == 3:
                        key = (cal, body.get("id"))
                        if key in stub.events or key in stub.deleted:
                            return self._send(409, {"error": {"code": 409}})
                        stub.events[key] = body
                        return self._send(200, dict(body, status=body.get("status", "confirmed")))
                    key = (cal, parts[3]) if len(parts) == 4 else None
                    if self.command == "PUT" and key:
                        if key not in stub.events and key not in stub.deleted:
                            return self._send(404, {"error": {"code": 404}})
                        stub.deleted.discard(key)
                        stub.events[key] = dict(body, id=key[1])
                        return self._send(200, stub.events[key])
                    if self.command == "DELETE" and key:
                        if key not in stub.events:
                            return self._send(410 if key in stub.deleted else 404, {"error": {"code": 404}})
                        del stub.events[key]
                        stub.deleted.add(key)
                        self.send_response(204)
                        self.end_headers()
                        return None
                return self._send(404, {"error": {"code": 404}})

            do_GET = do_POST = do_PUT = do_DELETE = _do

        self.server = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/calendar/v3" % self.server.server_address[1]

    def writes(self):
        return [r for r in self.requests if r["method"] != "GET"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def up(uid, updated, **kw):
    r = {"v": 1, "fleet": "alpha", "uid": uid, "op": "upsert", "start": "2030-01-10T15:00:00Z",
         "end": "2030-01-10T16:00:00Z", "allDay": False, "busy": "busy", "title": SECRET_TITLE,
         "attendees": ["J.D.", "O.H."], "updated": updated}
    r.update(kw)
    return r


def cancel(uid, updated, fleet="alpha"):
    return {"v": 1, "fleet": fleet, "uid": uid, "op": "cancel", "updated": updated}


class Base(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="cal-ingest-")
        self.addCleanup(shutil.rmtree, self.t, True)
        for d in ("home", "state", "config", "drop"):
            os.makedirs(os.path.join(self.t, d))
        self.stub = Stub()
        self.addCleanup(self.stub.close)
        self.state = os.path.join(self.t, "state")
        self.drop = os.path.join(self.t, "drop")
        self.env = {"PATH": os.environ["PATH"], "HOME": os.path.join(self.t, "home"), "FLEET_STATE": self.state,
                    "FLEET_CONFIG_DIR": os.path.join(self.t, "config"), "USER": "tester", "LANG": "en_US.UTF-8",
                    "FLEET_TMUX_SOCKET": "calingest-none-%d" % os.getpid(), "FLEET_COST_MODE": "off",
                    "FLEET_ROLE": "", "FLEET_RELAY_DROP": self.drop, "FLEET_CALENDAR_GOOGLE_API": self.stub.url,
                    "CALINGEST_TOKEN": "tok-test-123"}
        self.relay_self("home")
        self.config()
        self.n = 0

    def relay_self(self, name):
        with open(os.path.join(self.state, "relay.json"), "w") as f:
            json.dump({"self": {"name": name, "key_file": os.path.join(self.t, "key")},
                       "relay": {"kind": "http"}}, f)

    def config(self, text=None):
        if text is None:
            text = ('[calendar_forward]\nenabled = true\nprimary = "home"\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\n')
        with open(os.path.join(self.t, "config", "inbox.toml"), "w") as f:
            f.write(text)

    def transfer(self, recs, frm="alpha", raw_lines=(), xfer=None):
        """Drop a delivered relay transfer and index it like fleet_relay_file does; returns the xfer id."""
        self.n += 1
        x = xfer or "x%04d" % self.n
        d = os.path.join(self.drop, frm, x)
        os.makedirs(d)
        with open(os.path.join(d, "cal-events.jsonl"), "w") as f:
            for r in recs:
                f.write(json.dumps(r) + "\n")
            for line in raw_lines:
                f.write(line + "\n")
        with open(os.path.join(self.drop, "index.jsonl"), "a") as f:
            f.write(json.dumps({"xfer": x, "from": frm, "from_lane": "INBOX", "to_lane": "INBOX",
                                "files": [{"name": "cal-events.jsonl"}], "size": 1, "sha256": "0" * 64,
                                "at": "2030-01-10T12:00:00Z", "path": d}) + "\n")
        return x

    def ingest(self, ref, *extra, via_fleet=False):
        argv = ([FLEET, "calendar", "ingest"] if via_fleet else
                [sys.executable, os.path.join(LIB, "fleet_calendar_ingest.py")]) + [ref, "--json"] + list(extra)
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        doc = json.loads(p.stdout) if p.stdout.strip().startswith("{") else None
        return p.returncode, doc, p.stderr

    def results(self, doc):
        return [r["result"] for r in doc["results"]]

    def store(self, fleet="alpha"):
        p = os.path.join(self.state, "calendar", "fleet-events", fleet + ".jsonl")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return {r["uid"]: r for r in map(json.loads, f)}

    def log_rows(self):
        p = os.path.join(self.state, "calendar", "forward", "ingest.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]

    def assert_no_secret_in_state(self):
        for base, _, files in os.walk(self.state):
            for fn in files:
                if base.endswith("fleet-events"):
                    continue  # the store keeps the scrubbed record by design (the conflict check reads it)
                with open(os.path.join(base, fn)) as f:
                    text = f.read()
                for s in (SECRET_TITLE, "Jane", "Omar", "tok-test-123"):
                    self.assertNotIn(s, text, "%s leaked into %s" % (s, fn))


class ApplyTest(Base):
    def test_create_update_cancel(self):
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["created-calendar", "created"])
        w = self.stub.writes()
        self.assertEqual([(r["method"], r["path"][-1]) for r in w], [("POST", "calendars"), ("POST", "events")])
        self.assertEqual(w[0]["body"]["summary"], "Fleet alpha")
        cal = w[1]["path"][1]
        ev = w[1]["body"]
        self.assertEqual(ev["id"], UID_A)
        self.assertEqual(ev["visibility"], "private")
        self.assertEqual(ev["attendees"], [])
        self.assertEqual(ev["reminders"], {"useDefault": False})
        self.assertEqual(ev["transparency"], "opaque")
        self.assertEqual(ev["summary"], SECRET_TITLE)
        self.assertEqual(ev["description"], "With: J.D., O.H.")
        self.assertEqual(w[1]["query"].get("sendUpdates"), ["none"])
        self.assertEqual(w[1]["auth"], "Bearer tok-test-123")
        st = os.stat(os.path.join(self.state, "calendar", "fleet-events", "alpha.jsonl"))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(self.store()[UID_A]["updated"], "2030-01-10T12:00:00Z")

        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T13:00:00Z", busy="free",
                                                       start="2030-01-10T17:00:00Z", end="2030-01-10T18:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["updated"])
        last = self.stub.writes()[-1]
        self.assertEqual((last["method"], last["path"][1], last["path"][-1]), ("PUT", cal, UID_A))
        self.assertEqual(last["body"]["transparency"], "transparent")
        self.assertEqual(last["body"]["start"], {"dateTime": "2030-01-10T17:00:00+00:00"})
        self.assertEqual(len([r for r in self.stub.writes() if r["path"] == ["calendars"]]), 1)

        code, doc, err = self.ingest(self.transfer([cancel(UID_A, "2030-01-10T14:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["deleted"])
        self.assertEqual(self.stub.writes()[-1]["method"], "DELETE")
        self.assertNotIn((cal, UID_A), self.stub.events)
        self.assertEqual(self.store()[UID_A]["op"], "cancel")
        self.assert_no_secret_in_state()

    def test_all_day_and_tentative(self):
        code, doc, err = self.ingest(self.transfer([up(UID_B, "2030-01-10T12:00:00Z", allDay=True,
                                                       start="2030-01-11", end="2030-01-13", busy="tentative")]))
        self.assertEqual(code, 0, err)
        ev = self.stub.writes()[-1]["body"]
        self.assertEqual((ev["start"], ev["end"]), ({"date": "2030-01-11"}, {"date": "2030-01-13"}))
        self.assertEqual((ev["status"], ev["transparency"]), ("tentative", "opaque"))

    def test_through_bin_fleet(self):
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]), via_fleet=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["created-calendar", "created"])

    def test_path_names_the_transfer(self):
        x = self.transfer([up(UID_A, "2030-01-10T12:00:00Z")])
        code, doc, err = self.ingest(os.path.join(self.drop, "alpha", x, "cal-events.jsonl"))
        self.assertEqual(code, 0, err)
        self.assertEqual((doc["from"], doc["xfer"]), ("alpha", x))


class NoNamesTest(Base):
    """#868: no name reaches the calendar or the store, even from a sender before #868 that sent first names."""
    def test_old_sender_first_names_become_initials(self):
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z", title="Sync Jane / Omar",
                                                       attendees=["Jane", "Omar"])]))
        self.assertEqual(code, 0, err)
        ev = self.stub.writes()[-1]["body"]
        self.assertEqual((ev["summary"], ev["description"]), ("Sync", "With: J., O."))
        stored = json.dumps(self.store())
        for name in ("Jane", "Omar"):
            self.assertNotIn(name, stored)
            self.assertNotIn(name, json.dumps(self.stub.writes()))
        self.assertEqual((self.store()[UID_A]["title"], self.store()[UID_A]["attendees"]), ("Sync", ["J.", "O."]))
        self.assert_no_secret_in_state()

    def test_primary_attendees_none_writes_no_with_line(self):
        self.config('[calendar_forward]\nenabled = true\nprimary = "home"\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\nattendees = "none"\n')
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertNotIn("description", self.stub.writes()[-1]["body"])
        self.assertEqual(self.store()[UID_A]["attendees"], [])


class ReplayTest(Base):
    def test_duplicate_replay_is_a_no_op(self):
        x = self.transfer([up(UID_A, "2030-01-10T12:00:00Z"), cancel(UID_B, "2030-01-10T12:00:00Z")])
        self.assertEqual(self.ingest(x)[0], 0)
        before = len(self.stub.requests)
        store = self.store()
        code, doc, err = self.ingest(x)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["skipped", "skipped"])
        self.assertEqual(len(self.stub.requests), before, "a replay sent a request")
        self.assertEqual(self.store(), store)

    def test_older_record_is_skipped(self):
        self.ingest(self.transfer([up(UID_A, "2030-01-10T13:00:00Z")]))
        before = len(self.stub.requests)
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z", title="Older")]))
        self.assertEqual((code, self.results(doc)), (0, ["skipped"]))
        self.assertEqual(len(self.stub.requests), before)
        self.assertEqual(self.store()[UID_A]["title"], SECRET_TITLE)

    def test_late_older_upsert_after_cancel_stays_cancelled(self):
        self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.ingest(self.transfer([cancel(UID_A, "2030-01-10T14:00:00Z")]))
        before = len(self.stub.requests)
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T13:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (0, ["skipped"]))
        self.assertEqual(len(self.stub.requests), before)
        self.assertEqual(self.store()[UID_A]["op"], "cancel")

    def test_newer_upsert_after_cancel_restores_through_409(self):
        self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.ingest(self.transfer([cancel(UID_A, "2030-01-10T13:00:00Z")]))
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T14:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["updated"])
        self.assertEqual([r["method"] for r in self.stub.writes()[-2:]], ["POST", "PUT"])
        self.assertEqual(len(self.stub.events), 1)


class RefuseTest(Base):
    def test_bad_records_refused_and_logged(self):
        bad = [
            dict(up(UID_B, "2030-01-10T12:00:00Z"), location="Room 4"),
            up(UID_C, "2030-01-10T12:00:00Z", fleet="beta"),
            up("NOT-HEX", "2030-01-10T12:00:00Z"),
            up(UID_C, "2030-01-10T12:00:00Z", v=2),
            dict(cancel(UID_C, "2030-01-10T12:00:00Z"), title="x"),
            up(UID_C, "2030-01-10T12:00:00Z", attendees=["Jane Doe"]),
            up(UID_C, "2030-01-10T12:00:00Z", start="2030-01-10T15:00:00"),
            up(UID_C, "2030-01-10T12:00:00Z", title="x" * 121),
        ]
        x = self.transfer([up(UID_A, "2030-01-10T12:00:00Z")] + bad, raw_lines=["{not json"])
        code, doc, err = self.ingest(x)
        self.assertEqual(code, 1, err)
        res = self.results(doc)
        self.assertEqual(res[:2], ["created-calendar", "created"])
        self.assertEqual(res[2:], ["refused"] * (len(bad) + 1))
        reasons = [r["reason"] for r in doc["results"][2:]]
        self.assertIn("location", reasons[0])
        self.assertIn("sending fleet", reasons[1])
        self.assertEqual(list(self.store()), [UID_A])
        rows = [r for r in self.log_rows() if r["result"] == "refused"]
        self.assertEqual(len(rows), len(bad) + 1)
        self.assertEqual({r["xfer"] for r in rows}, {x})
        self.assertEqual(sorted(r["line"] for r in rows), list(range(2, len(bad) + 3)))
        self.assert_no_secret_in_state()
        log = open(os.path.join(self.state, "calendar", "forward", "ingest.jsonl")).read()
        self.assertNotIn("Room 4", log)


class OptInTest(Base):
    def test_off_by_default(self):
        self.config("")
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertIn("off", doc["results"][0]["reason"])
        self.assertEqual(self.stub.requests, [])
        self.assertIsNone(self.store())

    def test_enabled_false(self):
        self.config('[calendar_forward]\nenabled = false\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\n')
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertEqual(self.stub.requests, [])

    def test_fleet_not_opted_in(self):
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z", fleet="beta")], frm="beta"))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertIn("not opted in", doc["results"][0]["reason"])
        self.assertEqual(self.stub.requests, [])
        self.assertIsNone(self.store("beta"))

    def test_primary_fleet_own_events_refused(self):
        self.relay_self("alpha")
        self.config('[calendar_forward]\nenabled = true\nprimary = "alpha"\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\n')
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertIn("primary fleet's own", doc["results"][0]["reason"])
        self.assertEqual(self.stub.requests, [])
        self.assertIsNone(self.store())

    def test_one_way_only_on_the_primary(self):
        self.relay_self("gamma")
        self.config('[calendar_forward]\nenabled = true\nprimary = "delta"\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\n')
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertIn("not the primary", doc["results"][0]["reason"])
        self.assertEqual(self.stub.requests, [])
        self.config('[calendar_forward]\nenabled = true\nprimary = "gamma"\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\n')
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["created-calendar", "created"])

    def test_fails_closed_without_primary_or_relay_name(self):
        self.config('[calendar_forward]\nenabled = true\ningest_fleets = ["alpha"]\n'
                    'ingest_token = "env:CALINGEST_TOKEN"\n')
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertIn("primary is not set", doc["results"][0]["reason"])
        self.config()
        os.unlink(os.path.join(self.state, "relay.json"))
        code, doc, _ = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual((code, self.results(doc)), (1, ["refused"]))
        self.assertIn("no relay name", doc["results"][0]["reason"])
        self.assertEqual(self.stub.requests, [])
        self.assertIsNone(self.store())

    def test_one_table_holds_every_part_s_keys(self):
        """ingest reads the shared [calendar_forward] table through the one validator: the sender's and the conflict
        check's keys beside its own are fine, and a bad value of theirs is a config error (exit 2) here too."""
        full = ('[calendar_forward]\nenabled = true\nprimary = "home"\nblocklist = ["Falcon"]\ndays = 14\nfull_every_hours = 24\n'
              'ingest_fleets = ["alpha"]\ningest_token = "env:CALINGEST_TOKEN"\n'
              'conflicts = true\nconflict_free = false\nconflict_tentative = true\n')
        self.config(full)
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["created-calendar", "created"])
        for bad, why in (("conflict_free = false", 'conflict_free = "no"'), ("days = 14", "days = 999"),
                         ("full_every_hours = 24", "bogus = 1")):
            self.config(full.replace(bad, why))
            code, _, err = self.ingest(self.transfer([up(UID_B, "2030-01-10T12:00:00Z")]))
            self.assertEqual(code, 2, err)
            self.assertIn("[calendar_forward]", err)

    def test_literal_token_refused(self):
        self.config('[calendar_forward]\nenabled = true\ningest_fleets = ["alpha"]\ningest_token = "ya29.literal"\n')
        code, _, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 2)
        self.assertIn("credential reference", err)
        self.assertNotIn("ya29.literal", err)
        self.assertEqual(self.stub.requests, [])

    def test_inbox_config_still_loads_with_the_table(self):
        sys.path.insert(0, LIB)
        try:
            import fleet_inbox
        finally:
            sys.path.remove(LIB)
        path = os.path.join(self.t, "config", "inbox.toml")
        for subset in ("0", "1"):
            old = os.environ.get("FLEET_INBOX_TOML_SUBSET")
            os.environ["FLEET_INBOX_TOML_SUBSET"] = subset
            try:
                srcs, switches = fleet_inbox.load_config(path)
            finally:
                if old is None:
                    os.environ.pop("FLEET_INBOX_TOML_SUBSET")
                else:
                    os.environ["FLEET_INBOX_TOML_SUBSET"] = old
            self.assertEqual(srcs, {})
            self.assertFalse(switches["live"])

    def test_subset_parser_reads_the_table(self):
        env = dict(self.env, FLEET_INBOX_TOML_SUBSET="1")
        p = subprocess.run([sys.executable, os.path.join(LIB, "fleet_calendar_ingest.py"),
                            self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]), "--json"],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["results"][-1]["result"], "created")

    def test_same_xfer_from_two_fleets_needs_the_dir(self):
        self.transfer([up(UID_A, "2030-01-10T12:00:00Z")], xfer="xsame")
        self.transfer([up(UID_A, "2030-01-10T12:00:00Z", fleet="beta")], frm="beta", xfer="xsame")
        code, _, err = self.ingest("xsame")
        self.assertEqual(code, 2)
        self.assertIn("more than one fleet", err)
        self.assertEqual(self.stub.requests, [])
        code, doc, err = self.ingest(os.path.join(self.drop, "alpha", "xsame"))
        self.assertEqual(code, 0, err)
        self.assertEqual(doc["from"], "alpha")

    def test_unknown_transfer(self):
        self.transfer([up(UID_A, "2030-01-10T12:00:00Z")])
        code, _, err = self.ingest("x9999")
        self.assertEqual(code, 2)
        self.assertIn("not a transfer", err)


class DryRunTest(Base):
    def test_dry_run_writes_nothing(self):
        code, doc, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z"),
                                                    cancel(UID_B, "2030-01-10T12:00:00Z")]), "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.results(doc), ["would-create-calendar", "would-create", "would-delete"])
        self.assertEqual(self.stub.requests, [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "calendar")))


class AuthTest(Base):
    def test_403_names_the_scope(self):
        self.stub.force = 403
        code, _, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 3)
        self.assertIn("https://www.googleapis.com/auth/calendar.app.created", err)
        self.assertIn("fleet auth ask", err)
        self.assertNotIn("tok-test-123", err)

    def test_token_that_does_not_resolve(self):
        del self.env["CALINGEST_TOKEN"]
        code, _, err = self.ingest(self.transfer([up(UID_A, "2030-01-10T12:00:00Z")]))
        self.assertEqual(code, 3)
        self.assertEqual(self.stub.requests, [])


if __name__ == "__main__":
    unittest.main()
