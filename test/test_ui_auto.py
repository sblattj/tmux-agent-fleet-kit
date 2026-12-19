#!/usr/bin/env python3
"""GET/POST /api/v1/auto on the hub, and /api/auto on the standalone WATCH and LEARN pages (issue #142).
Run: python3 -m unittest test.test_ui_auto -v"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import LIB, UiCase  # noqa: E402

NOW = "2026-03-02T14:02:00Z"


class TestHubAuto(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        self.env["FLEET_AUTO_NOW"] = NOW
        os.environ["FLEET_AUTO_NOW"] = NOW

    def lessons_on(self):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)

    def test_get_with_no_auto_json_has_learn_off_until_lessons_are_on(self):
        with self.hub() as h:
            _, body, _ = h.get("/api/v1/auto")
        self.assertEqual([(d["desk"], d["on"], d["text"]) for d in body["desks"]],
                         [("watch", True, "auto: on"), ("learn", False, "auto: off (lessons are off)"), ("listen", True, "auto: on")])
        self.lessons_on()
        self.assertFalse(os.path.exists(os.path.join(self.state, "auto.json")))
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/auto")
        self.assertEqual(code, 200)
        self.assertEqual([d["desk"] for d in body["desks"]], ["watch", "learn", "listen"])
        for d in body["desks"]:
            self.assertTrue(d["on"])
            self.assertEqual(d["text"], "auto: on")
            self.assertIsNone(d["until"])

    def test_post_off_watch_for_2h_then_get_shows_off_with_until(self):
        self.lessons_on()
        with self.hub() as h:
            code, body, _ = h.post("/api/v1/auto", {"desk": "watch", "on": False, "for": "2h"})
            self.assertEqual(code, 200)
            self.assertEqual([d["desk"] for d in body["desks"]], ["watch"])
            self.assertFalse(body["desks"][0]["on"])
            code, body, _ = h.get("/api/v1/auto")
        by = {d["desk"]: d for d in body["desks"]}
        self.assertFalse(by["watch"]["on"])
        self.assertEqual(by["watch"]["until"], "2026-03-02T16:02:00Z")
        self.assertEqual(by["watch"]["by"], "ui")
        self.assertIn("auto: off (since", by["watch"]["text"])
        self.assertIn("back on at", by["watch"]["text"])
        self.assertTrue(by["learn"]["on"])
        with open(os.path.join(self.state, "decisions-log.jsonl")) as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual([r["desk"] for r in rows if r.get("kind") == "auto"], ["watch"])

    def test_post_on_all_turns_both_back_on(self):
        self.lessons_on()
        with self.hub() as h:
            h.post("/api/v1/auto", {"desk": "all", "on": False})
            code, body, _ = h.post("/api/v1/auto", {"desk": "all", "on": True})
        self.assertEqual(code, 200)
        self.assertEqual([(d["desk"], d["on"]) for d in body["desks"]], [("watch", True), ("learn", True), ("listen", True)])

    def test_post_without_a_token_is_refused_and_changes_nothing(self):
        self.lessons_on()
        with self.hub() as h:
            code, _, _ = h.post("/api/v1/auto", {"desk": "watch", "on": False}, token=False)
            self.assertEqual(code, 403)
            code, _, _ = h.post("/api/v1/auto", {"desk": "watch", "on": False},
                                headers={"Origin": "http://evil.example"})
            self.assertEqual(code, 403)
            code, body, _ = h.get("/api/v1/auto")
        self.assertTrue(all(d["on"] for d in body["desks"]))

    def test_bad_input_returns_400(self):
        with self.hub() as h:
            for bad in ({"desk": "route", "on": False}, {"on": False}, {"desk": "watch"},
                        {"desk": "watch", "on": "yes"}, {"desk": "watch", "on": False, "for": "soon"},
                        {"desk": "watch", "on": False, "for": 5}, {"desk": "watch", "on": True, "for": "2h"}):
                with self.subTest(body=bad):
                    code, body, _ = h.post("/api/v1/auto", bad)
                    self.assertEqual(code, 400)
                    self.assertIn("error", body)

    def test_health_lists_auto(self):
        import fleet_ui_api
        self.assertIn("auto", fleet_ui_api.features())


class Page(object):
    """One standalone page server (fleet_watch_serve.py or fleet_learn_serve.py) on port 0."""

    def __init__(self, env, state, script, urlfile):
        self.env, self.state, self.script, self.urlfile = env, state, script, urlfile

    def __enter__(self):
        self.err = tempfile.TemporaryFile()  # a file, not a pipe nobody reads: the server logs every request (issue #201)
        self.proc = subprocess.Popen([sys.executable, os.path.join(LIB, self.script), "--port", "0"], env=self.env,
                                     stdout=subprocess.PIPE, stderr=self.err)
        path = None
        end = time.time() + 10
        while time.time() < end:
            for cand in (os.path.join(self.state, self.urlfile), os.path.join(self.state, "learn", self.urlfile)):
                if os.path.exists(cand):
                    path = cand
            if path:
                break
            if self.proc.poll() is not None:
                self.err.seek(0)
                raise RuntimeError("server exited: %s" % self.err.read().decode())
            time.sleep(0.05)
        time.sleep(0.1)
        with open(path) as f:
            u = urllib.parse.urlsplit(f.read().strip())
        self.host, self.port = u.hostname, u.port
        self.token = urllib.parse.parse_qs(u.query)["t"][0]
        return self

    def __exit__(self, *a):
        self.proc.terminate()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc.stdout.close()
        self.err.close()

    def call(self, method, path, body=None, token=True):
        c = http.client.HTTPConnection(self.host, self.port, timeout=10)
        h = {"Host": "%s:%d" % (self.host, self.port)}
        if token:
            h["X-Fleet-Token"] = self.token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw.decode("utf-8")) if raw else None


class TestPages(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        self.env["FLEET_AUTO_NOW"] = NOW
        os.environ["FLEET_AUTO_NOW"] = NOW

    def _check(self, script, urlfile, desk, other):
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)  # else LEARN is off by default (#977)
        with Page(self.env, self.state, script, urlfile) as p:
            code, body = p.call("GET", "/api/auto")
            self.assertEqual(code, 200)
            self.assertEqual([d["desk"] for d in body["desks"]], [desk])
            self.assertTrue(body["desks"][0]["on"])
            code, _ = p.call("POST", "/api/auto", {"on": False, "for": "30m"}, token=False)
            self.assertEqual(code, 403)
            code, body = p.call("POST", "/api/auto", {"on": False, "for": "30m"})
            self.assertEqual(code, 200)
            self.assertEqual(body["desks"][0]["until"], "2026-03-02T14:32:00Z")
            code, body = p.call("POST", "/api/auto", {"on": False, "for": "soon"})
            self.assertEqual(code, 400)
            code, body = p.call("POST", "/api/auto", {"desk": other, "on": False})
            self.assertEqual(code, 400)
        import fleet_auto
        self.assertFalse(fleet_auto.state(desk)["on"])
        self.assertTrue(fleet_auto.state(other)["on"])

    def test_watch_page_serves_its_own_desk_only(self):
        self._check("fleet_watch_serve.py", "watch-ui.url", "watch", "learn")

    def test_learn_page_serves_its_own_desk_only(self):
        self._check("fleet_learn_serve.py", "learn-ui.url", "learn", "watch")


if __name__ == "__main__":
    unittest.main()
