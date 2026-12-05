"""WATCH call capture (issue #114): group-only guard, stall causes from CDP port probes, `fleet watch check --live`.
Temp dirs only. The port probe is tested with an injected fake and once against a real local http.server.
Run: python3 -m unittest test.test_watch_call_capture
"""
import argparse
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402
from test_watch import StateCase, C, W, ROOT  # noqa: E402


def utt(clock, who, text):
    return "[%s] %s: %s\n" % (clock, who, text)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def fake_http(table):
    """table: port -> list of targets, or None for a port that is down."""
    def http(url, timeout):
        port = int(url.split(":")[2].split("/")[0])
        if table.get(port) is None:
            raise OSError("connection refused")
        return 200, json.dumps(table[port]).encode()
    return http


CALL_TARGET = {"type": "page", "url": "https://meet.example.com/abc-defg", "title": "Meeting", "id": "t1"}
OTHER_TARGET = {"type": "page", "url": "https://docs.example.com/page", "title": "Docs", "id": "t2"}


class CaptureCase(StateCase):
    def setUp(self):
        super().setUp()
        self.d = self.p("calls")
        os.mkdir(self.d)

    def write(self, name, text, mode="w", age=0):
        path = os.path.join(self.d, name)
        with open(path, mode) as f:
            f.write(text)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def cfg(self, **kw):
        cfg = {"name": "call", "kind": "call", "dir": self.d}
        cfg.update(kw)
        return cfg

    def src(self, **kw):
        return C.load_source("call")(self.cfg(**kw), {}, {})


class TestGroupGuard(CaptureCase):
    BODY = utt("00:01", "Alice_Example", "one") + utt("00:02", "Bob_Example", "two")

    def test_two_participants_skipped_then_allowed(self):
        path = self.write("a.md", "participants: 2\n\n" + self.BODY)
        src = self.src()
        evs, cur, _ = src.poll(None)
        self.assertEqual(evs, [])
        self.assertEqual(src.health()["group"], "skipped")
        evs, cur, _ = src.poll(cur)
        self.assertEqual(evs, [])
        open(path + ".allow", "w").close()
        evs, cur, _ = src.poll(cur)
        self.assertEqual([e.quote for e in evs], ["one", "two"])
        self.assertEqual(src.health()["group"], "allowed")
        # control: the marker does not duplicate lines on the next poll
        evs, _, _ = src.poll(cur)
        self.assertEqual(evs, [])

    def test_four_participants_read(self):
        self.write("a.md", "participants: 4\n" + self.BODY)
        src = self.src()
        evs, _, _ = src.poll(None)
        self.assertEqual([e.quote for e in evs], ["one", "two"])
        self.assertEqual(src.health()["group"], "group")

    def test_group_false_skipped_and_front_matter(self):
        self.write("a.md", "---\ngroup: false\n---\n" + self.BODY)
        src = self.src()
        evs, _, _ = src.poll(None)
        self.assertEqual(evs, [])
        self.write("b.md", "---\nparticipants: 3\ngroup: true\n---\n" + self.BODY, age=-5)
        evs, _, _ = src.poll(None)
        self.assertEqual([e.quote for e in evs], ["one", "two"])

    def test_header_after_first_utterance_is_ignored_and_unknown_is_read(self):
        # a participants line inside the body is a header only before the first utterance; it is no utterance either
        self.write("a.md", self.BODY + "participants: 2\n" + utt("00:03", "Bob_Example", "three"))
        src = self.src()
        evs, _, _ = src.poll(None)
        self.assertEqual([e.quote for e in evs], ["one", "two", "three"])
        self.assertEqual(src.health()["group"], "unknown")

    def test_group_only_false_disables_guard(self):
        self.write("a.md", "participants: 2\n" + self.BODY)
        evs, _, _ = self.src(groupOnly=False).poll(None)
        self.assertEqual(len(evs), 2)

    def test_skipped_file_never_stalls(self):
        self.write("a.md", "participants: 2\n" + self.BODY, age=500)
        src = self.src(staleSecs=60)
        _, cur, _ = src.poll(None)
        evs, cur, _ = src.poll(cur)
        self.assertEqual(evs, [])
        self.assertFalse(src.health()["stalled"])

    def test_file_mode_is_not_guarded(self):
        t = self.p("call.txt")
        with open(t, "w") as f:
            f.write("participants: 2\n" + self.BODY)
        src = C.load_source("call")({"name": "call", "kind": "call", "file": t}, {}, {})
        evs, _, _ = src.poll(None)
        self.assertEqual(len(evs), 2)


class TestStallCause(CaptureCase):
    def stalled(self, ports, table, **kw):
        self.write("a.md", "participants: 4\n" + utt("00:01", "Alice_Example", "one"), age=500)
        src = self.src(staleSecs=60, cdpPorts=ports, **kw)
        src.http = fake_http(table)
        _, cur, _ = src.poll(None)
        evs, cur, _ = src.poll(cur)
        again, _, _ = src.poll(cur)
        self.assertEqual(again, [])
        return evs

    def test_port_down(self):
        evs = self.stalled({"browser": 9222}, {9222: None})
        self.assertEqual([e.type for e in evs], ["capture_stalled"])
        self.assertEqual(evs[0].fields["cause"], "port-down")
        self.assertTrue(evs[0].fields["hint"])

    def test_call_page_open(self):
        evs = self.stalled({"browser": 9222}, {9222: [OTHER_TARGET, CALL_TARGET]})
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].fields["cause"], "target-open-not-captured")

    def test_no_call_target(self):
        evs = self.stalled({"browser": 9222}, {9222: [OTHER_TARGET, {"type": "service_worker", "url": "https://meet.example.com/sw"}]})
        self.assertEqual(evs[0].fields["cause"], "no-call-target")

    def test_one_port_up_with_call_page_beats_a_down_port(self):
        evs = self.stalled({"browser": 9222, "app": 9333}, {9222: None, 9333: [CALL_TARGET]})
        self.assertEqual(evs[0].fields["cause"], "target-open-not-captured")
        self.assertEqual(evs[0].fields["ports"], {"browser": "down", "app": "call-page"})

    def test_custom_call_url_pattern(self):
        evs = self.stalled({"browser": 9222}, {9222: [OTHER_TARGET]}, callUrlPattern="docs\\.example")
        self.assertEqual(evs[0].fields["cause"], "target-open-not-captured")

    def test_without_cdp_ports_event_is_as_before(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"), age=500)
        src = self.src(staleSecs=60)
        src.http = lambda *a: self.fail("must not probe without cdpPorts")
        _, cur, _ = src.poll(None)
        evs, _, _ = src.poll(cur)
        self.assertEqual([e.type for e in evs], ["capture_stalled"])
        self.assertEqual(evs[0].fields, {"staleSecs": 60})

    def test_real_http_server(self):
        targets = [CALL_TARGET]

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/json/list":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(targets).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = loopback_httpd.Server(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.write("a.md", "participants: 4\n" + utt("00:01", "Alice_Example", "one"), age=500)
            src = self.src(staleSecs=60, cdpPorts={"browser": srv.server_address[1]})
            _, cur, _ = src.poll(None)
            evs, _, _ = src.poll(cur)
            self.assertEqual(evs[0].fields["cause"], "target-open-not-captured")
            # control: the same source against a port nobody listens on says port-down
            os.utime(os.path.join(self.d, "a.md"), (time.time() - 400, time.time() - 400))
            src2 = self.src(staleSecs=60, cdpPorts={"browser": free_port()})
            _, cur2, _ = src2.poll(None)
            evs2, _, _ = src2.poll(cur2)
            self.assertEqual(evs2[0].fields["cause"], "port-down")
        finally:
            srv.shutdown()
            srv.server_close()


class TestConfigErrors(unittest.TestCase):
    def test_bad_capture_config_is_reported(self):
        mod = C.load_source("call")
        errs = mod.config_errors({"name": "c", "kind": "call", "dir": "/x", "cdpPorts": {"b": "nope"},
                                  "callUrlPattern": "(", "groupOnly": "yes"})
        self.assertEqual(len(errs), 3)
        self.assertEqual(mod.config_errors({"name": "c", "kind": "call", "dir": "/x", "cdpPorts": {"b": 9222},
                                            "callUrlPattern": "meet", "groupOnly": True}), [])


class TestCheckLive(CaptureCase):
    def run_check(self, live=True, cfg=None):
        self.write_cfg({"sources": [cfg]})
        args = argparse.Namespace(config=None, resolve=False, live=live)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = W.cmd_check(args)
        return rc, out.getvalue()

    def test_live_names_route_and_advancing(self):
        self.write("a.md", "participants: 4\n" + utt("00:01", "Alice_Example", "one"), age=3)
        cls = C.load_source("call")
        saved = cls.http
        cls.http = staticmethod(fake_http({9222: None, 9333: [CALL_TARGET]}))
        try:
            rc, out = self.run_check(cfg=self.cfg(cdpPorts={"browser": 9222, "app": 9333}, staleSecs=120))
        finally:
            cls.http = staticmethod(saved)
        self.assertEqual(rc, 0, out)
        self.assertIn("live call: transcript a.md advancing", out)
        self.assertIn("route browser (port 9222): down", out)
        self.assertIn("route app (port 9333): up, call page open", out)
        self.assertIn("live route: app", out)

    def test_live_not_advancing_and_no_route(self):
        self.write("a.md", "participants: 4\n" + utt("00:01", "Alice_Example", "one"), age=900)
        cls = C.load_source("call")
        saved = cls.http
        cls.http = staticmethod(fake_http({9222: [OTHER_TARGET]}))
        try:
            rc, out = self.run_check(cfg=self.cfg(cdpPorts={"browser": 9222}, staleSecs=120))
        finally:
            cls.http = staticmethod(saved)
        self.assertEqual(rc, 0, out)
        self.assertIn("NOT advancing", out)
        self.assertIn("route browser (port 9222): up, no call page", out)
        self.assertIn("live route: none", out)

    def test_without_live_flag_prints_nothing_live(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"))
        rc, out = self.run_check(live=False, cfg=self.cfg())
        self.assertEqual(rc, 0)
        self.assertNotIn("live call", out)

    def test_live_without_ports_or_files(self):
        rc, out = self.run_check(cfg=self.cfg())
        self.assertEqual(rc, 0, out)
        self.assertIn("no transcript", out)
        self.assertIn("no cdpPorts configured", out)

    def test_live_bad_config_fails_check(self):
        rc, out = self.run_check(cfg=self.cfg(cdpPorts={"b": "x"}))
        self.assertEqual(rc, 1)

    def test_cli_flag_end_to_end_with_real_server(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps([CALL_TARGET]).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = loopback_httpd.Server(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.write("a.md", "participants: 4\n" + utt("00:01", "Alice_Example", "one"), age=2)
            self.write_cfg({"sources": [self.cfg(cdpPorts={"browser": srv.server_address[1]})]})
            env = dict(os.environ, FLEET_STATE=self.state)
            r = subprocess.run([os.path.join(ROOT, "bin", "fleet-watch"), "check", "--live"], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("live route: browser", r.stdout)
            self.assertIn("advancing", r.stdout)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
