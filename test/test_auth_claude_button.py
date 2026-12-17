"""The Authorize step of `fleet auth claude-login` says what it saw when it can't click (#897).

Every page case runs the real default step (bin/fleet-auth-claude-cdp) through the kit, in test_auth_idp_front's
throwaway headless browser, against pages served from 127.0.0.1: no real sign-in, and never the human's browser.
Skipped when no Chromium-family browser is found (FLEET_TEST_BROWSER names one); the label cases need none."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import sys
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import loopback_httpd  # noqa: E402
import test_auth_claude as TAC  # noqa: E402  (modules, not names: a TestCase bound here would run again)
import test_auth_idp_front as TIF  # noqa: E402

STEP = os.path.join(os.path.dirname(HERE), "bin", "fleet-auth-claude-cdp")
GO = "location.href='/oauth/code/callback?code=FAKECODE0123456789abcdefXYZ&amp;state=fakestate123'"
HEAD = ("<!doctype html><html><head><title>Authorize</title></head><body><h1>Claude Code would like to connect</h1>"
        "<p>Logged in as <b>ali***@example.com</b></p><p>PAGE-ONLY-WORDS</p>")
TRAPS = ("<button>carol.private@example.org</button><button>https://example.com/private-path?x=1</button>"
         "<button>FAKECODE0123456789abcdefXYZ#fakestate123</button><button>Use code 482913</button>")
PAGES = {
    "nomatch": HEAD + '<button onclick="%s">Connect account</button><button>Decline</button>' % GO + TRAPS,
    "disabled": HEAD + '<button disabled onclick="%s">Authorize</button><button>Decline</button>' % GO + TRAPS,
    "dead": HEAD + "<button>Authorize</button><button>Decline</button>",  # the click does nothing; no
    # code-shaped label here, since the step reads a code from the callback page's text
}
PRIVATE = ("carol", "example.org", "private-path", "https://", "FAKECODE", "fakestate", "482913", "PAGE-ONLY-WORDS")


def load_step():
    ld = importlib.machinery.SourceFileLoader("claude_step_button", STEP)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld))
    ld.exec_module(mod)
    return mod


class ButtonPages(TIF.FrontBrowser):
    """The harness: PAGES by ?p=NAME, callback hits recorded, the kit run with the real step."""
    write_cfg = TAC.ClaudeLoginCase.write_cfg
    run_fa = TAC.ClaudeLoginCase.run_fa
    log = TAC.ClaudeLoginCase.log
    rows = TAC.ClaudeLoginCase.rows
    claude_runs = TAC.ClaudeLoginCase.claude_runs
    assert_clean = TAC.ClaudeLoginCase.assert_clean

    def setUp(self):
        TAC.ClaudeLoginCase.setUp(self)
        self.addCleanup(TAC.ClaudeLoginCase.tearDown, self)
        hits = self.hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path.split("?")[0])
                name = self.path.partition("p=")[2].partition("&")[0]
                body = PAGES.get(name, "<html><body>Authorization code copied</body></html>")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body.encode())

        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.page_base = "http://127.0.0.1:%d" % srv.server_address[1]
        self.env.update(CDP_BASE=self.browser.base, FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1", FLEET_AUTH_CDP_WAIT="4",
                        FLEET_AUTH_CLAUDE_DRIVER=json.dumps([STEP]))

    def login(self, page, **env):
        rc, out = self.run_fa("claude-login", FAKE_CLAUDE_URL="%s/oauth/authorize?p=%s&state=fakestate123"
                              % (self.page_base, page), **env)
        self.assert_clean()
        return rc, out

    def refused(self, page, **env):
        """The login failed at Authorize with nothing authorized; returns the logged note, checked for leaks."""
        rc, out = self.login(page, **env)
        self.assertEqual(rc, 1, out)
        self.assertNotIn("/oauth/code/callback", self.hits)
        note = self.rows("claude-login")[-1]["note"]
        for word in PRIVATE:
            self.assertNotIn(word, out)
            self.assertNotIn(word, json.dumps(self.log()))
        return note, out


class SpeaksTest(ButtonPages, unittest.TestCase):
    def test_no_matching_button_names_the_labels(self):
        note, out = self.refused("nomatch")
        self.assertIn("no matching button", note)
        self.assertIn("page visible", note)
        self.assertIn("'Connect account', 'Decline'", note)
        self.assertNotIn("'Decline' (disabled)", out)

    def test_a_disabled_button_is_named_as_disabled(self):
        note, _ = self.refused("disabled")
        self.assertIn("button found but disabled", note)
        self.assertIn("still disabled after a mouse move", note)
        self.assertIn("'Authorize' (disabled), 'Decline'", note)

    def test_a_click_that_leads_nowhere_names_the_labels(self):
        note, _ = self.refused("dead")
        self.assertIn("no callback code", note)
        self.assertIn("'Authorize', 'Decline'", note)


class LabelTest(unittest.TestCase):
    def test_labels_lose_anything_private(self):
        label = load_step().safe_label
        self.assertEqual(label("  Authorize \n Claude Code "), "Authorize Claude Code")
        for raw in ("Use a.b@example.org", "ali***@example.com", "a•••@example.com", "https://x.example/p?code=1",
                    "example.com/path", "claude.ai", "FAKECODE0123456789abcdefXYZ#fakestate123", "Code 482913",
                    "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "Continue " + "w" * 300):
            got = label(raw)
            self.assertRegex(got, r"\[[\w ]+\]", raw)
            for piece in ("example", "FAKE", "fakestate", "4829", "aaaa", "claude", "www", "ali", "a.b"):
                self.assertNotIn(piece, got, raw)


if __name__ == "__main__":
    unittest.main()
