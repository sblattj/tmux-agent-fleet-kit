#!/usr/bin/env python3
"""Relay storage cost and quota errors (issue #919).

The Cloudflare relay's Durable Object pruned expired rows on every send with a DELETE on an unindexed column, so each
send read every row in `messages` and `seen`; a burst of sends read rows quadratically until Cloudflare's free-tier
rows-read cap refused every statement. The refusal was thrown from the object's constructor (its schema statement),
outside any handler, so every route, health included, answered Cloudflare's bare 500, and the client logged only
`HTTP 500`.

Worker cases run deploy/relay/cloudflare/relay/src/index.js in Bun against bun:sqlite (test/relay_cf_storage_harness.mjs):
no account, no `wrangler dev`, never the live relay. Client cases run lib/fleet_relay_agent.py and lib/fleet_relay.py
against a loopback server and the in-process fake relay.

Run: python3 -m unittest test/test_relay_cf_storage.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import http.server
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, HERE)

import fleet_relay as relay  # noqa: E402
import fleet_relay_agent as agent  # noqa: E402
from bounded_case import BoundedCase  # noqa: E402
from loopback_httpd import ThreadingServer  # noqa: E402
from relay_fake import FakeClient  # noqa: E402
from test_relay import RelayBase  # noqa: E402

WORKER = os.path.join(ROOT, "deploy", "relay", "cloudflare", "relay", "src", "index.js")
HARNESS = os.path.join(HERE, "relay_cf_storage_harness.mjs")
BUN = shutil.which("bun")
QUOTA_TEXT = "Exceeded allowed rows read in Durable Objects free tier"


def harness(case):
    p = subprocess.run([BUN, HARNESS, WORKER, case], capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise AssertionError("harness %s exit %d: %s" % (case, p.returncode, p.stderr[-2000:]))
    return json.loads(p.stdout.strip().splitlines()[-1])


@unittest.skipUnless(BUN, "bun not installed")
class WorkerStorage(BoundedCase):
    def test_send_recv_ack_never_scan_a_whole_table(self):
        # 3000 live rows in seen and in messages: a full scan of either counts 3000.
        out = harness("rows")
        self.assertGreaterEqual(out["control"], out["tableRows"], "control: an unindexed query must count a table")
        for step in ("send", "send2", "dup", "recv", "ack"):
            self.assertEqual(out[step]["status"], 200, step)
            self.assertLess(out[step]["scanned"], 50, "%s scanned %d rows in full (tables hold %d)"
                            % (step, out[step]["scanned"], out["tableRows"]))

    def test_expired_rows_still_go_and_an_expired_id_is_new_again(self):
        out = harness("expiry")
        self.assertEqual(out["send"]["status"], 200)
        self.assertNotIn("dup", out["send"]["body"], "an id past the TTL is not a duplicate")
        self.assertEqual(out["recvIds"], ["0" * 31 + "7"], "the expired message is not delivered, the new one is")
        self.assertEqual(out["expiredSeen"], 0)
        self.assertEqual(out["expiredMessages"], 0)

    def assert_quota_answer(self, r, what):
        self.assertNotIn("threw", r, "%s: the quota error escaped the Worker (Cloudflare answers a bare 500)" % what)
        self.assertEqual(r["status"], 503, what)
        self.assertIs(r["body"]["ok"], False, what)
        self.assertIs(r["body"].get("quota"), True, what)
        self.assertIn("relay storage quota exceeded", r["body"]["error"], what)
        self.assertIn(QUOTA_TEXT, r["body"]["error"], what)
        self.assertTrue(r["retryAfter"] and 0 < int(r["retryAfter"]) <= 86400, what)

    def test_quota_from_the_first_statement_is_a_clear_503_on_every_route(self):
        out = harness("quotaFirst")
        for route in ("health", "recv", "send"):
            self.assert_quota_answer(out[route], route)

    def test_quota_inside_a_handler_is_a_clear_503(self):
        self.assert_quota_answer(harness("quotaHandler")["recv"], "recv")

    def test_full_storage_is_a_clear_503_without_a_reset_hint(self):
        r = harness("quotaFull")["send"]
        self.assertEqual(r["status"], 503)
        self.assertIs(r["body"].get("quota"), True)
        self.assertEqual(r["body"]["error"], "relay storage quota exceeded: database or disk is full: SQLITE_FULL")
        self.assertIsNone(r["retryAfter"], "full storage does not reset at midnight")

    def test_other_errors_stay_an_opaque_500(self):
        r = harness("otherError")["recv"]
        self.assertEqual(r["status"], 500)
        self.assertEqual(r["body"], {"ok": False, "error": "internal error"})


REASON = "relay storage quota exceeded: %s; free-tier limits reset at 00:00 UTC" % QUOTA_TEXT


class _Refuse(http.server.BaseHTTPRequestHandler):
    status = 503
    body = json.dumps({"ok": False, "error": REASON, "quota": True}).encode()
    ctype = "application/json"

    def do_GET(self):
        self.send_response(self.status)
        self.send_header("Content-Type", self.ctype)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    do_POST = do_GET

    def log_message(self, *a):
        pass


class ClientReason(BoundedCase):
    def serve(self, **attrs):
        handler = type("H", (_Refuse,), attrs)
        srv = ThreadingServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return agent.HttpRelayClient("http://127.0.0.1:%d" % srv.server_address[1], "tok-z", timeout=5)

    def test_the_relay_error_text_rides_on_the_http_error(self):
        with self.assertRaises(relay.RelayHTTPError) as cm:
            self.serve().recv("", 0)
        self.assertEqual(cm.exception.status, 503)
        self.assertEqual(cm.exception.detail, REASON)
        self.assertNotIn("tok-z", str(cm.exception))

    def test_a_body_that_is_not_the_relay_json_gives_the_status_alone(self):
        for body, ctype in ((b"error code: 1101", "text/plain"), (b"<html>\x00</html>", "text/html"),
                            (json.dumps({"error": 7}).encode(), "application/json"), (b"", "text/plain")):
            with self.assertRaises(relay.RelayHTTPError) as cm:
                self.serve(body=body, ctype=ctype).recv("", 0)
            self.assertEqual((cm.exception.status, cm.exception.detail), (503, ""), body)

    def test_the_reason_is_one_bounded_printable_line(self):
        r = agent.relay_error_reason(json.dumps({"error": "a\nb\x1b[31m" + "x" * 900}).encode())
        self.assertTrue(r.startswith("a b [31m"), r)
        self.assertLessEqual(len(r), agent.REASON_MAX)

    def test_the_agent_status_names_the_reason(self):
        d = tempfile.mkdtemp(prefix="relaycfq-")
        self.addCleanup(shutil.rmtree, d, True)
        a = agent.Agent.__new__(agent.Agent)
        a.d, a.status, a.fails, a.wait = d, None, 0, 0

        def pump(_wait):
            raise relay.RelayHTTPError(503, REASON)

        def sleep(_s):
            raise agent.Stop(0)

        a.pump, a.sleep, a.say = pump, sleep, lambda _m: None
        with self.assertRaises(agent.Stop):
            a.run()
        with open(os.path.join(d, "status")) as f:
            self.assertEqual(f.read().strip(), "stalled (1: relay HTTP 503: %s)" % REASON)


class PumpLogsReason(RelayBase):
    def test_a_refused_recv_logs_the_relay_reason(self):
        lines = []

        def recv(_client, _after, _wait):
            raise relay.RelayHTTPError(503, REASON)

        with patch.object(FakeClient, "recv", recv), patch.object(relay, "log", lines.append):
            stats = self.pump(self.a)
        self.assertEqual(stats["recv_error"], 503)
        self.assertEqual(stats["recv_error_detail"], REASON)
        self.assertIn("relay: recv refused by the relay: HTTP 503: %s" % REASON, lines)

    def test_a_refusal_with_no_reason_logs_as_before(self):
        lines = []

        def recv(_client, _after, _wait):
            raise relay.RelayHTTPError(500)

        with patch.object(FakeClient, "recv", recv), patch.object(relay, "log", lines.append):
            stats = self.pump(self.a)
        self.assertNotIn("recv_error_detail", stats)
        self.assertIn("relay: recv refused by the relay: HTTP 500", lines)


if __name__ == "__main__":
    unittest.main()
