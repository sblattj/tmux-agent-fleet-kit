"""Issue #650: fleet calendar add, the calendar write path for Microsoft Graph and Google Calendar.

Every test drives the real `bin/fleet` in a subprocess with a clean environment (a temp HOME, FLEET_STATE and
FLEET_CONFIG_DIR) against a stub calendar API on loopback that records each request.

  GraphTest / GoogleTest  dry run writes nothing; a write is read back; a duplicate (same title and instants) is
                          skipped with no write; another title or a cancelled copy is not a duplicate; a read-back
                          miss fails; --private maps to sensitivity or visibility; 401/403 exits 3 naming the scope
  ConfigTest              named calendars from calendars.json; a literal token is refused and never echoed; env: and
                          cmd: references reach the Authorization header; wall time in --tz; no fleet state written
Run: python3 -m unittest test/test_calendar_write.py
"""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402  binds without the getfqdn lookup (#367)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
TOKEN = "stub-token-abc123"
START, END = "2030-03-06T18:00:00Z", "2030-03-06T19:00:00Z"


class Stub:
    """A tiny calendar store behind one loopback HTTP server, speaking Graph or Google."""

    def __init__(self, provider):
        self.provider, self.events, self.requests = provider, [], []
        self.status = None          # an HTTP status to answer every request with
        self.lose_writes = False    # POST answers with an id that GET cannot find
        self.drop_private = False   # the stored copy loses its private flag
        stub = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, doc=None):
                raw = json.dumps(doc or {}).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _record(self, body=None):
                stub.requests.append({"method": self.command, "path": self.path, "body": body,
                                      "auth": self.headers.get("Authorization"),
                                      "prefer": self.headers.get("Prefer")})

            def do_GET(self):
                self._record()
                if stub.status:
                    return self._send(stub.status, {"error": "no"})
                u = urllib.parse.urlparse(self.path)
                last = urllib.parse.unquote(u.path.rsplit("/", 1)[-1])
                if last in ("calendarView", "events"):
                    key = "value" if stub.provider == "graph" else "items"
                    return self._send(200, {key: stub.events})
                for e in stub.events:
                    if e["id"] == last:
                        return self._send(200, e)
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                self._record(body)
                if stub.status:
                    return self._send(stub.status, {"error": "no"})
                ev = dict(body, id="new-%d" % len(stub.requests))
                if stub.provider == "graph":  # Graph echoes UTC times with seven fraction digits
                    for k in ("start", "end"):
                        ev[k] = {"dateTime": body[k]["dateTime"] + ".0000000", "timeZone": "UTC"}
                if stub.drop_private:
                    ev.pop("sensitivity", None)
                    ev.pop("visibility", None)
                if not stub.lose_writes:
                    stub.events.append(ev)
                return self._send(201, ev)

        self.server = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def writes(self):
        return [r for r in self.requests if r["method"] != "GET"]


class Base(unittest.TestCase):
    provider = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="calwrite-")
        for d in ("home", "state", "config"):
            os.makedirs(os.path.join(self.tmp, d))
        self.stub = Stub(self.provider or "graph")

    def tearDown(self):
        self.stub.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **kw):
        e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.path.join(self.tmp, "home"),
             "FLEET_STATE": os.path.join(self.tmp, "state"), "FLEET_CONFIG_DIR": os.path.join(self.tmp, "config"),
             "TMUX_TMPDIR": self.tmp, "FLEET_CALENDAR_GRAPH_API": self.stub.url,
             "FLEET_CALENDAR_GOOGLE_API": self.stub.url, "CAL_TOKEN": TOKEN}
        e.update(kw)
        return e

    def run_fleet(self, *args, env=None):
        p = subprocess.run([FLEET, "calendar"] + list(args), env=env or self.env(), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def add(self, *extra, title="Block", private=True):
        args = ["add", "--provider", self.provider, "--calendar-id", "cal-1", "--token", "env:CAL_TOKEN",
                "--start", START, "--end", END, "--title", title, "--json"]
        return self.run_fleet(*(args + (["--private"] if private else []) + list(extra)))

    def existing(self, title="Block", cancelled=False):
        if self.provider == "graph":
            return {"id": "old-1", "subject": title, "isCancelled": cancelled,
                    "start": {"dateTime": "2030-03-06T18:00:00.0000000", "timeZone": "UTC"},
                    "end": {"dateTime": "2030-03-06T19:00:00.0000000", "timeZone": "UTC"}}
        return {"id": "old-1", "summary": title, "status": "cancelled" if cancelled else "confirmed",
                "start": {"dateTime": "2030-03-06T10:00:00-08:00"}, "end": {"dateTime": "2030-03-06T11:00:00-08:00"}}


class ProviderCases:
    PRIVATE_KEY = None

    def test_dry_run_writes_nothing(self):
        rc, out, err = self.add("--dry-run")
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["result"], "dry-run")
        self.assertEqual(self.stub.writes(), [])
        self.assertEqual(doc["body"][self.PRIVATE_KEY[0]], self.PRIVATE_KEY[1])
        self.assertTrue(any(r["method"] == "GET" for r in self.stub.requests), "dry run still lists the window")

    def test_add_writes_once_and_reads_back(self):
        self.added_write()

    def added_write(self):
        """Add once, check the write and the read-back, and give the one write request."""
        rc, out, err = self.add()
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual((doc["result"], doc["readBack"]), ("added", True))
        w = self.stub.writes()
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0]["auth"], "Bearer " + TOKEN)
        self.assertTrue(any(r["method"] == "GET" and r["path"].endswith(doc["id"]) for r in self.stub.requests))
        return w[0]

    def test_private_flag_maps(self):
        body = self.added_write()["body"]
        self.assertEqual(body[self.PRIVATE_KEY[0]], self.PRIVATE_KEY[1])

    def test_not_private_sets_no_private_field(self):
        rc, out, err = self.add(private=False)
        self.assertEqual(rc, 0, err)
        self.assertNotIn(self.PRIVATE_KEY[0], self.stub.writes()[0]["body"])

    def test_duplicate_is_skipped_with_no_write(self):
        self.stub.events.append(self.existing())
        rc, out, err = self.add()
        self.assertEqual(rc, 0, err)
        doc = json.loads(out)
        self.assertEqual((doc["result"], doc["id"]), ("skipped", "old-1"))
        self.assertEqual(self.stub.writes(), [])

    def test_duplicate_text_says_skipped(self):
        self.stub.events.append(self.existing())
        rc, out, err = self.run_fleet("add", "--provider", self.provider, "--calendar-id", "cal-1", "--token",
                                      "env:CAL_TOKEN", "--start", START, "--end", END, "--title", "Block")
        self.assertEqual(rc, 0, err)
        self.assertIn("skipped", out)

    def test_another_title_is_not_a_duplicate(self):
        self.stub.events.append(self.existing(title="Other"))
        rc, out, err = self.add()
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["result"], "added")
        self.assertEqual(len(self.stub.writes()), 1)

    def test_a_cancelled_copy_is_not_a_duplicate(self):
        self.stub.events.append(self.existing(cancelled=True))
        rc, out, err = self.add()
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["result"], "added")

    def test_unreadable_times_in_the_window_fail_closed(self):
        ev = self.existing(title="Block")
        ev["start"] = {"dateTime": "not a time", "timeZone": "UTC"}
        self.stub.events.append(ev)
        rc, out, err = self.add()
        self.assertEqual(rc, 1, out + err)
        doc = json.loads(out)
        self.assertEqual((doc["result"], doc["window"]["unreadable"]), ("failed", 1))
        self.assertEqual(self.stub.writes(), [])

    def test_dry_run_counts_the_window(self):
        self.stub.events.append(self.existing(title="Other"))
        rc, out, err = self.add("--dry-run")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["window"], {"events": 1, "notCancelled": 1, "unreadable": 0})

    def test_read_back_miss_fails(self):
        self.stub.lose_writes = True
        rc, out, err = self.add()
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(json.loads(out)["result"], "failed")

    def test_read_back_without_private_fails(self):
        self.stub.drop_private = True
        rc, out, err = self.add()
        self.assertEqual(rc, 1, out + err)

    def test_refused_token_exits_3_and_names_the_scope(self):
        for code in (401, 403):
            self.stub.status, self.stub.requests = code, []
            rc, out, err = self.add()
            self.assertEqual(rc, 3, out + err)
            doc = json.loads(out)
            self.assertEqual(doc["scope"], self.SCOPE)
            self.assertIn(self.SCOPE, doc["authAsk"])
            self.assertEqual(self.stub.writes(), [])


class GraphTest(ProviderCases, Base):
    provider = "graph"
    PRIVATE_KEY = ("sensitivity", "private")
    SCOPE = "Calendars.ReadWrite"

    def test_graph_body_is_busy_utc_and_has_no_attendees(self):
        w = self.added_write()
        self.assertEqual(w["body"]["showAs"], "busy")
        self.assertEqual(w["body"]["attendees"], [])
        self.assertEqual(w["body"]["start"], {"dateTime": "2030-03-06T18:00:00", "timeZone": "UTC"})
        self.assertTrue(w["path"].startswith("/me/calendars/cal-1/events"))
        view = next(r for r in self.stub.requests if "calendarView" in r["path"])
        self.assertEqual(view["prefer"], 'outlook.timezone="UTC"')

    def test_default_calendar_path(self):
        rc, out, err = self.run_fleet("add", "--provider", "graph", "--calendar-id", "default", "--token",
                                      "env:CAL_TOKEN", "--start", START, "--end", END, "--title", "Block")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.stub.writes()[0]["path"].startswith("/me/calendar/events"))


class GoogleTest(ProviderCases, Base):
    provider = "google"
    PRIVATE_KEY = ("visibility", "private")
    SCOPE = "https://www.googleapis.com/auth/calendar.events"

    def test_google_sends_no_updates_and_is_opaque(self):
        w = self.added_write()
        self.assertIn("sendUpdates=none", w["path"])
        self.assertEqual(w["body"]["transparency"], "opaque")
        self.assertNotIn("attendees", w["body"])
        view = next(r for r in self.stub.requests if r["method"] == "GET" and "timeMin=" in r["path"])
        self.assertIn("singleEvents=true", view["path"])


class ConfigTest(Base):
    provider = "graph"

    def write_config(self, cals):
        with open(os.path.join(self.tmp, "config", "calendars.json"), "w") as f:
            json.dump({"calendars": cals}, f)

    def test_named_calendar_and_list(self):
        self.write_config({"work": {"provider": "graph", "id": "cal-9", "token": "env:CAL_TOKEN"}})
        rc, out, err = self.run_fleet("add", "--calendar", "work", "--start", START, "--end", END, "--title", "B")
        self.assertEqual(rc, 0, err)
        self.assertIn("added", out)
        self.assertTrue(self.stub.writes()[0]["path"].startswith("/me/calendars/cal-9/events"))
        rc, out, err = self.run_fleet("list", "--json")
        self.assertEqual(json.loads(out), [{"name": "work", "provider": "graph", "id": "cal-9"}])
        self.assertNotIn("CAL_TOKEN", out)

    def test_literal_token_is_refused_and_not_echoed(self):
        self.write_config({"work": {"provider": "graph", "id": "cal-9", "token": "literal-secret-value"}})
        rc, out, err = self.run_fleet("add", "--calendar", "work", "--start", START, "--end", END, "--title", "B")
        self.assertEqual(rc, 2)
        self.assertNotIn("literal-secret-value", out + err)
        self.assertIn("credential reference", err)
        self.assertEqual(self.stub.requests, [])

    def test_cmd_reference_reaches_the_header(self):
        rc, out, err = self.run_fleet("add", "--provider", "google", "--calendar-id", "primary", "--token",
                                      "cmd:printf cmd-token-1", "--start", START, "--end", END, "--title", "B")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.stub.writes()[0]["auth"], "Bearer cmd-token-1")

    def test_unset_env_token_exits_3_without_a_request(self):
        rc, out, err = self.run_fleet("add", "--provider", "graph", "--calendar-id", "c", "--token", "env:NOPE",
                                      "--start", START, "--end", END, "--title", "B")
        self.assertEqual(rc, 3, out + err)
        self.assertIn("Calendars.ReadWrite", out)
        self.assertEqual(self.stub.requests, [])

    def test_wall_time_in_tz(self):
        rc, out, err = self.run_fleet("add", "--provider", "graph", "--calendar-id", "c", "--token", "env:CAL_TOKEN",
                                      "--start", "2030-03-06T10:00", "--end", "2030-03-06T11:00",
                                      "--tz", "America/Los_Angeles", "--title", "B", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual((json.loads(out)["start"], json.loads(out)["end"]), (START, END))

    def test_wall_time_without_tz_is_usage(self):
        rc, out, err = self.run_fleet("add", "--provider", "graph", "--calendar-id", "c", "--token", "env:CAL_TOKEN",
                                      "--start", "2030-03-06T10:00", "--end", "2030-03-06T11:00", "--title", "B")
        self.assertEqual(rc, 2)
        self.assertIn("--tz", err)
        self.assertEqual(self.stub.requests, [])

    def test_no_fleet_state_written(self):
        rc, out, err = self.add()
        self.assertEqual(rc, 0, err)
        self.assertEqual(os.listdir(os.path.join(self.tmp, "state")), [])

    def test_off_loopback_http_endpoint_is_refused(self):
        rc, out, err = self.run_fleet("add", "--provider", "graph", "--calendar-id", "c", "--token", "env:CAL_TOKEN",
                                      "--start", START, "--end", END, "--title", "B",
                                      env=self.env(FLEET_CALENDAR_GRAPH_API="http://example.com"))
        self.assertEqual(rc, 2)
        self.assertIn("FLEET_CALENDAR_GRAPH_API must be https", err)
        self.assertEqual(self.stub.requests, [])


if __name__ == "__main__":
    unittest.main()
