#!/usr/bin/env python3
"""The fleet UI scaffold (#124): the hub's /api/v1 router and /app/ mount, the stub tmux, and the harness itself.
Builder lanes add their own test/test_ui_<area>.py. Every check runs on the fixture state (test/ui_harness.py), never
the live fleet. Run: python3 -m unittest test.test_ui_app -v"""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ui_harness import LIB, ROOT, UiCase  # noqa: E402
from ui_shape import NULLABLE, shape_errors  # noqa: E402


class TestApi(UiCase):
    def test_health_needs_the_token_and_reports_api_1(self):
        with self.hub() as h:
            code, body, _ = h.get("/api/v1/health", token=False)
            self.assertEqual(code, 403)
            code, body, _ = h.get("/api/v1/health")
            self.assertEqual(code, 200)
            self.assertEqual((body["ok"], body["api"], body["hub"]), (True, 1, "fleet-ui"))
            self.assertIsInstance(body["features"], list)
            code, _, _ = h.get("/api/v1/health?t=" + h.token, token=False)
            self.assertEqual(code, 200)

    def test_routes_answer_json_not_html(self):
        with self.hub() as h:
            for path in ("/api/v1/lanes", "/api/v1/calls", "/api/v1/auth", "/api/v1/lanes/demo-api/transcript",
                         "/api/v1/lanes/demo-api/screen"):
                code, body, _ = h.get(path)
                self.assertIn(code, (200, 501), path)
                self.assertIsInstance(body, dict, path)
                if code == 501:
                    self.assertEqual(body["error"], "not_implemented")
            code, body, _ = h.get("/api/v1/nope")
            self.assertEqual((code, body["error"]), (404, "not_found"))
            code, body, _ = h.post("/api/v1/lanes", {})
            self.assertEqual((code, body["error"]), (405, "method_not_allowed"))

    def test_post_needs_header_token_and_same_origin(self):
        with self.hub() as h:
            code, _, _ = h.post("/api/v1/tell?t=" + h.token, {"lane": None, "text": "x"}, token=False)
            self.assertEqual(code, 403)
            code, _, _ = h.post("/api/v1/tell", {"lane": None, "text": "x"}, headers={"Origin": "http://evil.test"})
            self.assertEqual(code, 403)
            code, body, _ = h.request("POST", "/api/v1/tell", headers={"Content-Type": "application/json"})
            self.assertIn(code, (200, 400, 501))

    def test_bad_json_is_400(self):
        with self.hub() as h:
            import http.client
            c = http.client.HTTPConnection(h.host, h.port, timeout=60)
            c.request("POST", "/api/v1/tell", body=b"{nope", headers={
                "Host": "%s:%d" % (h.host, h.port), "X-Fleet-Token": h.token, "Content-Length": "5"})
            r = c.getresponse()
            self.assertEqual(r.status, 400)
            c.close()

    def test_old_tabs_still_answer(self):
        with self.hub() as h:
            code, _, _ = h.get("/route/api/state?t=" + h.token, token=False)
            self.assertEqual(code, 200)


class TestApp(UiCase):
    def setUp(self):
        UiCase.setUp(self)
        # A fake build in this test's own temp dir (FLEET_UI_DIST), so the test never needs bun and never writes the
        # checkout's shared ui/dist, which another run (or test_ui_e2e) may be reading at the same time.
        self.dist = os.path.join(self.tmp, "dist")
        os.makedirs(os.path.join(self.dist, "assets"))
        with open(os.path.join(self.dist, "index.html"), "w") as f:
            f.write('<!doctype html><html><head><title>Fleet UI</title></head><body></body></html>')
        with open(os.path.join(self.dist, "assets", "app.js"), "w") as f:
            f.write("console.log(1)")
        self.env["FLEET_UI_DIST"] = self.dist
        os.environ["FLEET_UI_DIST"] = self.dist

    def test_index_injects_token_and_assets_need_none(self):
        with self.hub() as h:
            code, _, _ = h.get("/app/", token=False)
            self.assertEqual(code, 403)
            code, page, hdr = h.get("/app/?t=" + h.token, token=False)
            self.assertEqual(code, 200)
            self.assertIn(('<meta name="fleet-token" content="%s">' % h.token).encode(), page)
            self.assertIn("script-src 'self'", hdr.get("Content-Security-Policy", ""))
            js = sorted(os.listdir(os.path.join(self.dist, "assets")))[0]
            code, _, _ = h.get("/app/assets/" + js, token=False)
            self.assertEqual(code, 200)
            for bad in ("/app/assets/../index.html", "/app/assets/%2e%2e/index.html", "/app/assets/nope.js"):
                code, _, _ = h.get(bad, token=False)
                self.assertEqual(code, 404, bad)
            code, _, _ = h.get("/app/assets/" + js, token=False, headers={"Host": "evil.test"})
            self.assertNotEqual(code, 200)


class TestEtag(unittest.TestCase):
    def test_get_sets_rev_and_etag(self):
        sys.path.insert(0, LIB)
        import fleet_ui_api as api
        api_mod = type(sys)("fleet_ui_fake")
        api_mod.STUBS = ()
        api_mod.lanes = lambda ctx: (200, {"desks": {}, "lanes": []})
        sys.modules["fleet_ui_fake"] = api_mod
        saved = api._COMPILED
        try:
            api._COMPILED = [(m, rx, f, "fleet_ui_fake" if f == "lanes" else mod, fn, a)
                             for m, rx, f, mod, fn, a in saved]
            code, body, etag = api.dispatch("GET", "/lanes", {}, {}, ctx=object())
            self.assertEqual(code, 200)
            self.assertEqual(body["rev"], etag)
            self.assertIn("lanes", api.features())
        finally:
            api._COMPILED = saved


class TestUnbuiltModule(unittest.TestCase):
    """refs #989: a route may land before its module. It answers 501 and is not a feature; other import errors show."""

    def setUp(self):
        sys.path.insert(0, LIB)
        import fleet_ui_api
        self.api = fleet_ui_api
        saved = fleet_ui_api._COMPILED
        self.addCleanup(setattr, fleet_ui_api, "_COMPILED", saved)
        fleet_ui_api._COMPILED = [(m, rx, f, "fleet_ui_not_there" if f == "burn" else mod, fn, a)
                                  for m, rx, f, mod, fn, a in saved]

    def test_a_route_without_its_module_is_501_and_no_feature(self):
        code, body, etag = self.api.dispatch("GET", "/burn", {}, {}, ctx=object())
        self.assertEqual((code, body["error"], etag), (501, "not_implemented", None))
        self.assertNotIn("burn", self.api.features())
        self.assertIn("lanes", self.api.features())  # control

    def test_answer_version_is_a_feature_once_answer_takes_one(self):
        mod = type(sys)("fleet_ui_fake_answer")
        sys.modules["fleet_ui_fake_answer"] = mod
        self.addCleanup(sys.modules.pop, "fleet_ui_fake_answer", None)
        self.api._COMPILED = [(m, rx, f, "fleet_ui_fake_answer" if f == "answer" else mo, fn, a)
                              for m, rx, f, mo, fn, a in self.api._COMPILED]
        mod.answer = lambda ctx, cid, letter, text: None
        self.assertNotIn("answer-version", self.api.features())
        mod.answer = lambda ctx, cid, letter, text, version=None: None
        self.assertIn("answer-version", self.api.features())

    def test_a_module_that_cannot_import_something_else_still_raises(self):
        saved = self.api._mod
        self.addCleanup(setattr, self.api, "_mod", saved)

        def broken(name):
            raise ModuleNotFoundError("No module named 'other'", name="other")
        self.api._mod = broken
        with self.assertRaises(ModuleNotFoundError):
            self.api.dispatch("GET", "/burn", {}, {}, ctx=object())


class TestStubTmux(UiCase):
    def run_tmux(self, *argv):
        return subprocess.run(["tmux"] + list(argv), env=self.env, capture_output=True, text=True)

    def test_type_paste_enter_and_missing_pane(self):
        self.assertEqual(self.run_tmux("send-keys", "-t", "%2", "-l", "hello").returncode, 0)
        self.assertTrue(self.panes()["%2"]["lines"][-1].endswith("hello"))
        self.run_tmux("send-keys", "-t", "%2", "Enter")
        self.assertIn("> hello", self.panes()["%2"]["lines"])
        self.run_tmux("set-buffer", "-b", "b1", "--", "pasted")
        self.run_tmux("paste-buffer", "-p", "-d", "-b", "b1", "-t", "%2")
        self.assertTrue(self.panes()["%2"]["lines"][-1].endswith("pasted"))
        self.assertEqual(self.run_tmux("capture-pane", "-p", "-t", "%99").returncode, 1)
        out = self.run_tmux("display-message", "-p", "-t", "%2", "#{cursor_x}\t#{cursor_y}\t#{pane_in_mode}").stdout
        self.assertEqual(len(out.strip().split("\t")), 3)
        self.assertTrue(any(c[0] == "send-keys" for c in self.tmux_calls()))

    def test_mesh_reads_the_stub(self):
        import fleet_mesh as mesh
        busy, why = mesh.pane_busy("%2")
        self.assertFalse(busy, why)
        busy, why = mesh.pane_busy("%8")
        self.assertTrue(busy, why)


class TestFixtures(unittest.TestCase):
    def test_contract_examples_are_valid_json_and_self_consistent(self):
        d = os.path.join(ROOT, "test", "fixtures", "ui", "api")
        if not os.path.isdir(d):
            self.skipTest("no contract examples yet")
        import json
        for n in os.listdir(d):
            with open(os.path.join(d, n), encoding="utf-8") as f:
                ex = json.load(f)
            self.assertEqual(shape_errors(ex, ex, NULLABLE.get(n[:-5], ())), [], n)


class TestCli(UiCase):
    def test_bare_fleet_ui_refuses_lane_roles_and_opens_for_the_human(self):
        env = dict(self.env, FLEET_ROLE="worker")
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "ui"], env=env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(p.returncode, 4, p.stderr)
        # `open` starts the hub on the configured port (default 7343, shared with the human's hub and every other
        # run of this test): give this run its own free one, the way test_app.py does.
        import json
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with open(os.path.join(self.state, "app.json"), "w") as f:
            json.dump({"ports": {"ui": port}}, f)
        p = subprocess.run([sys.executable, os.path.join(LIB, "fleet_ui.py"), "open", "--browser"], env=self.env,
                           capture_output=True, text=True, timeout=120)
        try:
            log = os.path.join(self.state, "ui-serve.log")  # the hub's own error, before tearDown deletes it
            hub_log = open(log, encoding="utf-8", errors="replace").read()[-2000:] if os.path.exists(log) else ""
            self.assertEqual(p.returncode, 0, p.stderr + hub_log)
            self.assertIn("OK fleet ui", p.stdout)
        finally:
            import signal
            urlfile = os.path.join(self.state, "ui.url")
            if os.path.exists(urlfile):
                import urllib.parse
                with open(urlfile) as f:
                    port = urllib.parse.urlsplit(f.read().strip()).port
                out = subprocess.run(["lsof", "-ti", "tcp:%d" % port, "-sTCP:LISTEN"], capture_output=True,
                                     text=True).stdout.split()
                for pid in out:
                    os.kill(int(pid), signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
