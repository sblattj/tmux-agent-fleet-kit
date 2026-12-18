"""The Authorize step of `fleet auth claude-login` says what it saw when it can't click (#897).

Every page case runs the real default step (bin/fleet-auth-claude-cdp) through the kit, in test_auth_idp_front's
throwaway headless browser, against pages served from 127.0.0.1: no real sign-in, and never the human's browser.
Skipped when no Chromium-family browser is found (FLEET_TEST_BROWSER names one); the label cases need none."""
import glob
import http.server
import importlib.machinery
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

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
OK = '<button onclick="%s">Authorize</button>' % GO
SWAP = ("<script>document.addEventListener('visibilitychange', () => {"
        " if (document.visibilityState === 'visible') %s })</script>")
PAGES.update({
    "good": HEAD + OK + "<button>Decline</button>",
    "two": HEAD + OK + '<button onclick="%s">Allow</button>' % GO,
    "hidden-twin": HEAD + '<div style="display:none">%s</div>' % OK.replace("/callback?", "/wrong?") + OK,
    # each of these passes whoami in the background, then changes once the step brings the tab to the front
    "swap": HEAD + OK + SWAP % "document.querySelector('b').textContent = 'bob***@example.com'",
    "no-account": HEAD + OK + SWAP % "document.querySelector('b').textContent = 'someone'",
    "off-host": HEAD + OK + SWAP % "location.href = location.href.replace('127.0.0.1', 'localhost')",
    "to-sign-in": HEAD + OK + SWAP % "document.body.innerHTML = '<button>Continue with Google</button>'",
})
# The real flow's shape (look-only trace for #897): the approval page shows the account for a moment, then its own
# script goes to /login with a reauth key; that page has the three Continue buttons, and a finished sign-in goes to returnTo.
LOGIN = ("location.href='/login?from=x&reauth=1&returnTo=' + "
         "encodeURIComponent(location.pathname + location.search)")
REAUTH = HEAD.replace("ali***", "WHO***")  # no Authorize button until the fresh sign-in: the trace never saw one
SIGN_IN = ("<html><body><h1>Sign in</h1><button>Continue with Google</button><button>Continue with Apple</button>"
           "<button>Continue with email</button><script>setInterval(async () => {"
           " if (await (await fetch('/signed')).text()"
           " === 'yes') location.href = new URLSearchParams(location.search).get('returnTo') }, 200)"
           "</script></body></html>")
PAGES.update({
    "late-button": HEAD + SWAP % ("fetch('/visible');"
                                  " setTimeout(() => document.body.insertAdjacentHTML('beforeend', %s), 1500)"
                                  % json.dumps(OK)),
    "ticker": HEAD + "<p>Expires in <i>99</i> s</p>" + OK +
    "<script>setInterval(() => { document.querySelector('i').textContent -= 1 }, 300)</script>",
    "other-request": HEAD + OK + SWAP % "location.href = location.href.replace('fakestate123', 'otherstate99')",
    "aria": HEAD + OK.replace("<button", "<button aria-disabled=true"),
    "odd-value": HEAD + "<ul><li tabindex=0 value=3 style='height:9px'></li></ul><button>Carol Q. Private</button>",
})
PRIVATE = ("otherstate", "Carol", "carol", "example.org", "private-path", "https://", "FAKECODE",
           "fakestate", "482913", "PAGE-ONLY-WORDS")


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

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A new browser's first page can take seconds to draw on a busy runner. Draw one here, so that time doesn't
        # come out of the step's wait for the account in whichever case runs first.
        end = time.time() + 60
        while True:
            try:
                cls.browser.close_tab(cls.browser.open_front(cls.web + "/human"))
                return
            except (OSError, RuntimeError):
                if time.time() > end:
                    cls.tearDownClass()  # unittest skips it when setUpClass raises
                    raise

    def setUp(self):
        TAC.ClaudeLoginCase.setUp(self)
        self.addCleanup(TAC.ClaudeLoginCase.tearDown, self)
        hits = self.hits = []
        self.login_seen, self.signs_in, self.who = 0, True, "ali"
        case = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                name = self.path.partition("p=")[2].partition("&")[0]
                if path != "/signed":
                    hits.append(path)
                body = PAGES.get(name, "<html><body>Authorization code copied</body></html>")
                if path == "/signed":
                    body = "yes" if case.signed_in() else "no"
                elif path.startswith("/login"):
                    case.login_seen = case.login_seen or time.time()
                    body = case.sign_in_page(path)
                elif path == "/popup":
                    body = case.sign_in_page(path)
                elif path == "/fed":
                    case.fed.append(urllib.parse.unquote(self.path))
                elif name in ("reauth", "late-reauth", "other-login", "no-reauth-key"):
                    body = REAUTH.replace("WHO", case.who if case.signed_in() else "ali")
                    if name == "late-reauth" or case.signed_in():
                        body += OK
                    if not case.signed_in():
                        go = LOGIN if name in ("reauth", "late-reauth") else \
                            LOGIN.replace("/login", "/login/other") if name == "other-login" else \
                            LOGIN.replace("&reauth=1", "")
                        later = "<script>setTimeout(() => { %s }, 700)</script>"
                        body += (SWAP if name == "late-reauth" else later) % go
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body.encode())

        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.page_base = "http://127.0.0.1:%d" % srv.server_address[1]
        self.env.update(CDP_BASE=self.browser.base, FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1", FLEET_AUTH_CDP_WAIT="10",
                        FLEET_AUTH_CLAUDE_DRIVER=json.dumps([STEP]))

    def sign_in_page(self, path):
        return SIGN_IN

    def signed_in(self):
        """The stand-in for AUTH: the fresh sign-in is finished 3 s after the step's own wait for an account picker
        (FLEET_AUTH_CDP_WAIT, at most 15 s) from when the sign-in page was first asked for, so the step has given up on
        its own sign-in by then (#901). A fixed 7 s fell inside that wait once it went from 4 s to 10 s."""
        wait = min(float(self.env["FLEET_AUTH_CDP_WAIT"]), 15)
        return bool(self.signs_in and self.login_seen and time.time() > self.login_seen + wait + 3)

    def login(self, page, *args, **env):
        rc, out = self.run_fa("claude-login", *args, FAKE_CLAUDE_URL="%s/oauth/authorize?p=%s&state=fakestate123"
                              % (self.page_base, page), **env)
        self.assert_clean()
        return rc, out

    def refused(self, page, *args, rc=1, **env):
        """The login failed at Authorize with nothing authorized; returns the logged note, checked for leaks."""
        got, out = self.login(page, *args, **env)
        self.assertEqual(got, rc, out)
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


class GuardTest(ButtonPages, unittest.TestCase):
    """Right before the click the page must still be the one whoami read: an allowed host, the same account, and one
    single approve button. Anything else is never clicked."""

    def test_control_the_one_button_is_clicked(self):
        for page in ("good", "hidden-twin", "ticker"):
            rc, out = self.login(page)
            self.assertEqual(rc, 0, (page, out))
            self.assertEqual([h for h in self.hits if h.startswith("/oauth/code")], ["/oauth/code/callback"], page)
            del self.hits[:]

    def test_two_approve_buttons_are_never_clicked(self):
        note, _ = self.refused("two")
        self.assertIn("2 matching buttons", note)

    def test_an_account_that_changes_after_the_check_is_never_authorized(self):
        for page in ("swap", "no-account"):
            note, _ = self.refused(page)
            self.assertIn("the account on the page is no longer the one checked", note, page)

    def test_a_page_that_left_the_allowed_hosts_is_never_clicked(self):
        note, _ = self.refused("off-host")
        self.assertIn("not on an allowed host", note)

    def test_an_approval_page_for_another_request_is_never_clicked(self):
        note, _ = self.refused("other-request")
        self.assertIn("an approval page for another request (state differs)", note)

    def test_an_aria_disabled_button_is_never_clicked(self):
        note, _ = self.refused("aria")
        self.assertIn("button found but disabled", note)

    def test_a_private_label_and_a_control_with_a_number_value(self):
        note, _ = self.refused("odd-value")
        self.assertIn("'[other label]'", note)

    def test_a_sign_in_page_in_its_place_is_named(self):
        note, _ = self.refused("to-sign-in")
        self.assertIn("no matching button", note)
        self.assertIn("'Continue with Google'", note)


class ReauthTest(ButtonPages, unittest.TestCase):
    """Claude's own sign-in page in place of the approval page: named, waited out in the same tab, and the account
    checked again before any click."""

    def test_a_fresh_sign_in_in_the_same_tab_then_goes_on(self):
        for page in ("reauth", "late-reauth"):
            self.login_seen = 0
            rc, out = self.login(page, "--reauth-wait", "20")
            self.assertEqual(rc, 0, (page, out))
            self.assertIn("REAUTH NEEDED", out)
            self.assertRegex(out, r"in tab [0-9A-F]{32}\b")
            self.assertIn("ali***@example.com", out)
            self.assertEqual(self.rows("claude-login")[-2]["result"], "reauth-needed", self.log())
            self.assertEqual(self.hits.count("/oauth/code/callback"), 1, page)
            del self.hits[:]

    def test_a_fresh_sign_in_as_someone_else_authorizes_nothing(self):
        self.who = "bob"
        for page in ("reauth", "late-reauth"):
            self.login_seen = 0
            note, _ = self.refused(page, "--reauth-wait", "20", rc=3)
            self.assertIn("signed in as bob***@example.com, expected ali***@example.com; nothing authorized", note)

    def test_a_fresh_sign_in_never_finished_ends_as_failed(self):
        self.signs_in = False
        for wait, want in (("3", "not finished within 3s"), ("0", "asks for a fresh sign-in")):
            note, _ = self.refused("reauth", "--reauth-wait", wait)
            self.assertIn(want, note)
            self.assertIn("nothing authorized", note)

    def test_only_claudes_exact_reauth_page_counts(self):
        self.signs_in = False
        for page in ("other-login", "no-reauth-key"):
            note, out = self.refused(page, "--reauth-wait", "20", rc=3)
            self.assertNotIn("REAUTH NEEDED", out, page)
            self.assertIn("'Continue with Google'", note)
            self.assertIn("nothing authorized", out)


# Claude's sign-in page as the real one behaves (#901): the button asks the browser for an identity, the browser shows
# its own account picker, and a finished sign-in goes to returnTo. `native` says whether the page's own function is intact.
FED_SIGN_IN = """<html><body><h1>Sign in</h1><button data-testid="login-with-google" onclick="go()">Continue with Google
</button><script>
const native = () => Object.getOwnPropertyDescriptor(navigator.credentials, 'get') === undefined
  && /native code/.test(String(navigator.credentials.get));
function go() {
  if (performance.now() < performance.timing.domInteractive - performance.timeOrigin + %d) return;  // not ready yet
  if (%s) {  // a Google window instead; the page moves on once someone has signed in
    window.open('/popup', 'p', 'width=300,height=300');
    setInterval(async () => { if (await (await fetch('/signed')).text() === 'yes')
      location.href = new URLSearchParams(location.search).get('returnTo') }, 200);
    return }
  navigator.credentials.get({mediation: 'optional', identity: {mode: 'active', providers:
    [{configURL: '%s/fedcm.json', clientId: 'c', nonce: '1', params: {}}]}}).then(async c => {
      await fetch('/fed?signed auto=' + c.isAutoSelected + ' native=' + native());
      location.href = new URLSearchParams(location.search).get('returnTo') },
    e => fetch('/fed?refused native=' + native())) }
</script></body></html>"""


class FedPages(ButtonPages):
    """ButtonPages plus a fake identity provider on localhost, with the browser's real account picker between them."""

    def setUp(self):
        super().setUp()
        self.accounts, self.picked, self.fed, self.popup = [], [], [], "false"
        self.asked, self.slow, self.stays, self.idp_error = threading.Event(), 0, True, False
        self.signed_out, self.late = False, 0  # at the identity provider; ms the button is drawn but dead
        case = self

        class Idp(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, body, ctype="application/json"):
                self.send_response(401 if case.signed_out and self.path == "/accounts" else 200)
                for k, v in (("Content-Type", ctype), ("Set-Login", "logged-%s" % ("out" if case.signed_out else "in")),
                             ("Access-Control-Allow-Origin", self.headers.get("Origin") or "*"),
                             ("Access-Control-Allow-Credentials", "true")):
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body.encode())

            def do_POST(self):
                q = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
                case.picked.append(q["account_id"][0])
                case.who = q["account_id"][0][:3]
                self.answer('{"error": {"code": "access_denied"}}' if case.idp_error else '{"token": "t"}')

            def do_GET(self):
                if self.path == "/accounts":
                    case.asked.set()
                    time.sleep(case.slow)
                self.answer(json.dumps({
                    "/.well-known/web-identity": {"provider_urls": [case.idp + "/fedcm.json"]},
                    "/fedcm.json": {"accounts_endpoint": "/accounts", "client_metadata_endpoint": "/meta",
                                    "id_assertion_endpoint": "/assert", "login_url": "/login"},
                    "/accounts": {"accounts": case.accounts}}.get(self.path.split("?")[0], {})),
                    "text/html" if self.path == "/login" else "application/json")

        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), Idp)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.idp = "http://localhost:%d" % srv.server_address[1]
        self.env["FLEET_AUTH_CLAUDE_HOSTS"] = "127.0.0.1,localhost"
        self.addCleanup(self.browser.close_tab, self.open_idp())

    def open_idp(self):
        """Sign in at the identity provider: the browser asks it for accounts only after its Set-Login header."""
        step = load_step()
        step.CDP = self.browser.base
        tab = step.new_tab(self.idp + "/login")
        end = time.time() + 10
        while time.time() < end:
            try:
                ws = step.connect(tab)
                try:
                    if ws.js("typeof IdentityCredential") == "undefined":
                        self.skipTest("this browser has no FedCM")
                    return tab
                finally:
                    ws.s.close()
            except OSError:
                time.sleep(0.1)
        self.fail("the identity provider's page did not load")

    def signed_in(self):
        if self.popup == "true" and self.signs_in:  # by hand, after the step gave up
            return ButtonPages.signed_in(self)
        return bool(self.picked) and self.stays

    def sign_in_page(self, path):
        if path == "/popup":
            return "<html><body>a window</body></html>"
        return FED_SIGN_IN % (self.late, self.popup, self.idp)

    def offer(self, *emails, known=()):
        self.accounts = [dict({"id": e, "email": e, "name": "N", "given_name": "N"},
                              **({"approved_clients": ["c"]} if e in known else {})) for e in emails]

    def fed_seen(self, word):
        end = time.time() + 5
        while time.time() < end and not any(word in f for f in self.fed):
            time.sleep(0.05)
        self.assertTrue(any(word in f for f in self.fed), self.fed)
        self.assertTrue(all("native=true" in f for f in self.fed), self.fed)


class FreshSignInTest(FedPages, unittest.TestCase):
    """#901: the step does the fresh sign-in itself, and picks only the one entry with the whole expected address."""

    def test_the_one_exact_account_is_picked_and_the_login_goes_on(self):
        self.offer("alicia@example.com", "Alice@Example.com", "bob@example.com")
        rc, out = self.login("reauth", "--reauth-wait", "20")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("REAUTH NEEDED", out)
        self.assertEqual(self.picked, ["Alice@Example.com"])
        self.fed_seen("signed")
        self.assertIn("signed-in", [r.get("result") for r in self.rows("claude-login")])
        self.assertEqual(self.hits.count("/oauth/code/callback"), 1)

    def test_a_button_drawn_before_its_script_is_ready_is_pressed_later(self):
        self.late = 1000
        self.offer("alice@example.com")
        rc, out = self.login("reauth", "--reauth-wait", "20")
        self.assertEqual((rc, self.picked), (0, ["alice@example.com"]), out)

    def test_a_tab_on_another_page_gets_no_commands_and_the_browser_lives(self):
        self.signed_out = True
        step, said = load_step(), []
        step.CDP, step.WAIT = self.browser.base, 5

        def out(d):
            said.append(d)
            raise SystemExit
        step.out = out
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1,localhost", FLEET_AUTH_STEP_DIR=d,
                FLEET_AUTH_CLAUDE_EMAIL="alice@example.com"):
            tab = step.new_tab(self.page_base + "/login?reauth=1&returnTo=/")
            self.addCleanup(self.browser.close_tab, tab)
            with open(os.path.join(d, "tab"), "w") as f:
                f.write(tab)
            ws = step.connect(tab)
            ws.call("Page.bringToFront")
            ws.call("FedCm.enable", {"disableRejectionDelay": True})
            self.assertTrue(step.press_google(ws, tab))  # Google's own window is open now
            ws.pump(2)
            ws.js("history.pushState({}, '', '/login/verify')")  # the same page under another address
            ws.s.close()
            ws = step.connect(tab)
            self.addCleanup(ws.s.close)  # the step leaves its socket to the end of its process
            step.connect = lambda t: ws
            self.assertRaises(SystemExit, step.signin)
        self.assertIn("not Claude's sign-in page", said[0]["reason"])
        self.browser_lives()

    def test_no_exact_match_or_two_picks_nothing_and_ends_the_login(self):
        for emails, want in ((("bob@example.com",), "0 of the 1"),
                             (("alicia@example.com", "alice@example.co", "xalice@example.com"), "0 of the 3"),
                             (("alice@example.com", "ALICE@example.com"), "2 of the 2")):
            del self.fed[:]
            self.offer(*emails)
            note, out = self.refused("reauth", "--reauth-wait", "20")
            self.assertIn(want, note)
            self.assertIn("match ali***@example.com; nothing picked; nothing authorized", note)
            self.assertNotIn("REAUTH NEEDED", out)
            for e in emails:
                self.assertNotIn(e, out + json.dumps(self.log()))
            self.assertEqual(self.picked, [])
            self.fed_seen("refused")  # the picker is closed, and the page was told

    def test_no_picker_goes_back_to_signing_in_by_hand(self):
        self.popup, self.signs_in = "true", False
        self.offer("alice@example.com")
        note, out = self.refused("reauth", "--reauth-wait", "2")
        self.assertIn("REAUTH NEEDED", out)
        self.assertIn("no account picker within %ss of Continue with Google; 1 new browser window(s)"
                      % self.env["FLEET_AUTH_CDP_WAIT"], out)
        self.assertIn("not finished within 2s", note)
        self.assertEqual([t["url"] for t in self.browser.pages() if self.page_base in t.get("url", "")], [])


    def test_a_window_the_press_opened_goes_after_a_login_that_worked_too(self):
        self.popup = "true"
        rc, out = self.login("reauth", "--reauth-wait", "20")
        self.assertEqual(rc, 0, out)
        self.assertIn("REAUTH NEEDED", out)
        self.assertEqual([t["url"] for t in self.browser.pages() if self.page_base in t.get("url", "")], [])

    def test_an_approval_page_that_leaves_again_asks_for_a_hand(self):
        self.stays = False
        self.offer("alice@example.com")
        _, out = self.refused("reauth", "--reauth-wait", "2")
        self.assertEqual(self.picked, ["alice@example.com"])
        self.assertIn("REAUTH NEEDED", out)
        self.assertIn("picked the account, but Claude asked for a sign-in again", out)
        self.assertNotIn("signed-in", [r.get("result") for r in self.rows("claude-login")])

    def test_an_error_from_the_provider_is_closed_and_asks_for_a_hand(self):
        self.idp_error = True
        self.stays = False
        self.offer("alice@example.com")
        _, out = self.refused("reauth", "--reauth-wait", "2")
        self.assertIn("picked the account, then the browser showed Error", out)
        self.assertIn("REAUTH NEEDED", out)
        self.fed_seen("refused")

    def browser_lives(self):
        time.sleep(1)  # a crash takes a moment to show
        self.assertTrue(self.browser.pages())

    def test_google_signed_out_asks_for_a_hand_and_the_browser_lives(self):
        self.signed_out = True
        _, out = self.refused("reauth", "--reauth-wait", "2")
        self.assertIn("REAUTH NEEDED", out)
        self.assertIn("1 new browser window(s)", out)
        self.browser_lives()

    def test_what_is_pending_in_the_page_is_cleared_before_a_new_press(self):
        step = load_step()
        step.CDP, step.WAIT = self.browser.base, 5
        with mock.patch.dict(os.environ, FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1,localhost"):
            for self.signed_out in (False, True):  # the picker, then Google's own window
                self.offer("alice@example.com")
                tab = step.new_tab(self.page_base + "/login?reauth=1&returnTo=/")
                self.addCleanup(self.browser.close_tab, tab)
                ws = step.connect(tab)
                ws.call("Page.bringToFront")
                ws.call("FedCm.enable", {"disableRejectionDelay": True})
                self.assertTrue(step.press_google(ws, tab))
                ws.pump(2)
                self.assertEqual([m["method"] for m in ws.fedcm], [] if self.signed_out else ["FedCm.dialogShown"])
                ws.s.close()
                self.signed_out = False
                self.addCleanup(self.browser.close_tab, self.open_idp())
                ws = step.connect(tab)
                self.assertTrue(step.start_over(ws))
                ws.call("FedCm.enable", {"disableRejectionDelay": True})
                self.browser_lives()
                self.assertTrue(step.press_google(ws, tab))
                self.assertEqual(step.wait_picker(ws, tab)["dialogType"], "AccountChooser")
                step.dismiss(ws)
                ws.s.close()


class ReturningAccountTest(FedPages, unittest.TestCase):
    """Its own browser profile. Vivaldi signs a returning account in with no picker at all, unless the step rules that
    out."""

    def test_a_returning_account_still_gets_the_picker(self):
        self.offer("alice@example.com", known=("alice@example.com",))
        for _ in range(2):
            del self.picked[:], self.fed[:]
            self.login_seen = 0
            rc, out = self.login("reauth", "--reauth-wait", "20")
            self.assertEqual(rc, 0, out)
            self.fed_seen("auto=false")
            self.assertEqual(self.picked, ["alice@example.com"])


class KilledStepTest(unittest.TestCase):
    def test_a_killed_signin_is_cleared_before_anyone_is_told_to_sign_in(self):
        kit, did = load_step().fleet_auth_claude, []
        slow = [sys.executable, "-c", "import time; time.sleep(30)"]
        killed = kit._step(slow, "signin", {}, secs=0.2)
        self.assertTrue(killed["timed_out"])
        for answer, want in ((killed, ["signin", "reset", "told", "reauth"]),
                             ({"ok": False, "reason": "no picker"}, ["signin", "told", "reauth"])):
            del did[:]

            def step(argv, action, env, secs=0, stop=None):
                did.append(action)
                return dict(answer) if action == "signin" else {"ok": True}
            desk = mock.Mock(slot_secs=lambda: 1800, _age=lambda at: 0)
            with mock.patch.multiple(kit, _step=step, A=desk, _log=mock.Mock()), \
                    mock.patch("builtins.print", lambda *a, **k: did.append("told")):
                kit._fresh_sign_in([], {"tab": "A" * 32}, {}, 60, "alice@example.com", "A1", lambda: "")
            self.assertEqual(did, want)


class RaceTest(unittest.TestCase):
    """signin() against a scripted browser: what it does between reading the picker and picking."""
    LOGIN = {"at": "https://claude.ai/login", "reauth": True, "returnTo": True, "odd": [], "text": "", "n": 1,
             "x": 5, "y": 5, "disabled": False, "covered": False}

    def run_signin(self, page_after=None, dialog_after=None):
        step, calls = load_step(), []
        step.WAIT, step.SETTLED = 3, 0
        shown = {"method": "FedCm.dialogShown", "params": {"dialogId": "d1", "dialogType": "AccountChooser", "accounts": [
            {"email": "alice@example.com", "idpConfigUrl": PickTest.G}]}}

        class Ws:
            s = mock.Mock()
            fedcm = []
            before = set()

            def call(self, method, params=None):
                calls.append((method, (params or {}).get("dialogId")))

            def post(self, method, params):
                calls.append((params["type"], None))
                self.fedcm.append(shown)

            def pump(self, secs):
                if secs == 0 and dialog_after:
                    self.fedcm.append(dialog_after)

            def js(self, expr, wait=False):
                if expr == "performance.timeOrigin":
                    return len([c for c in calls if c[0] == "Page.reload"]) + 1
                calls.append(("no-silent" if expr == step.NO_SILENT else "js", None))
                return True
        ws = Ws()

        def read_page(_, google=False):
            calls.append(("read", None))
            if any(c[0] == "FedCm.selectAccount" for c in calls):
                return dict(self.LOGIN, at="https://claude.ai/oauth/authorize")
            return page_after if page_after and ws.fedcm else self.LOGIN
        step.connect, step.read_page, step.move = lambda t: ws, read_page, lambda *a: None
        step.targets = lambda: calls.append(("targets", None)) or {}
        step.seen, said = lambda w: "", []

        def out(d):
            said.append(d)
            raise SystemExit
        step.out = out
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(
                os.environ, FLEET_AUTH_STEP_DIR=d, FLEET_AUTH_CLAUDE_EMAIL="alice@example.com"):
            with open(os.path.join(d, "tab"), "w") as f:
                f.write("T")
            self.assertRaises(SystemExit, step.signin)
        return said[0], calls

    def test_control_picks_after_ruling_out_a_silent_sign_in(self):
        said, calls = self.run_signin()
        self.assertEqual(said, {"ok": True, "picked": True})
        names = [c[0] for c in calls]
        self.assertLess(names.index("Page.reload"), names.index("FedCm.enable"))
        self.assertLess(names.index("FedCm.enable"), names.index("mousePressed"))
        self.assertEqual(names[names.index("mousePressed") - 1], "read")  # nothing between the last look and the press
        self.assertLess(names.index("no-silent"), names.index("mousePressed"))
        self.assertNotIn("FedCm.dismissDialog", names)
        self.assertEqual(names[-1], "FedCm.disable")

    def test_a_page_or_picker_that_changed_is_dismissed_and_never_picked(self):
        other = {"method": "FedCm.dialogShown", "params": {"dialogId": "d2", "dialogType": "AccountChooser",
                                                           "accounts": []}}
        for kw, want, gone in (({"page_after": dict(self.LOGIN, at="https://claude.ai/new")}, "page changed", "d1"),
                               ({"dialog_after": other}, "picker changed", "d2")):
            said, calls = self.run_signin(**kw)
            self.assertFalse(said["ok"])
            self.assertIn(want, said["reason"])
            self.assertNotIn("FedCm.selectAccount", [c[0] for c in calls])
            self.assertIn(("FedCm.dismissDialog", gone), calls)


class PickTest(unittest.TestCase):
    """Which entry of the browser's picker may be picked, with no browser."""
    G = "https://accounts.google.com/gsi/fedcm.json"

    def test_only_one_google_entry_with_the_whole_address(self):
        pick = load_step().pick

        def ask(*emails, kind="AccountChooser", idp=self.G):
            return pick({"dialogType": kind, "accounts": [{"email": e, "idpConfigUrl": idp} for e in emails]},
                        "alice@example.com")
        self.assertEqual(ask("bob@example.com", "ALICE@example.com"), (1, ""))
        for got in (ask(), ask("ali***@example.com"), ask("alice@example.com", "alice@example.com"),
                    ask("alice@example.com", kind="AutoReauthn"), ask("alice@example.com", kind="ConfirmIdpLogin"),
                    ask("alice@example.com", kind="secret words"), ask("alice@example.com", idp=""),
                    ask("alice@example.com", idp="https://accounts.google.com.example.com/x"),
                    ask("alice@example.com", idp="https://x@accounts.google.com/x"),
                    ask("alice@example.com", idp="http://accounts.google.com/x"),
                    ask("alice@example.com", idp="https://claude.ai/x")):
            self.assertIsNone(got[0])
            self.assertTrue(got[1])
            self.assertNotIn("alice@", got[1])
            self.assertNotIn("secret", got[1])

    def test_a_whole_address_on_the_page_must_be_the_whole_expected_one(self):
        same = load_step().same_account
        for text, ok in (("Signed in as alice@example.com", True), ("Signed in as ali***@example.com", True),
                         ("Signed in as ALICE@example.com.", True), ("Signed in as ali...@example.com", True),
                         ("Signed in as d'alice@example.com", False), ("Signed in as 'alice@example.com'", True),
                         ("Signed in as alicia@example.com", False),
                         ("Signed in as alice@example.com Signed in as alicia@example.com", False)):
            self.assertEqual(same(text, "ali@example.com", "alice@example.com"), ok, text)


class RuleTest(unittest.TestCase):
    """The page rules on the real hosts, with no browser."""

    def test_the_reauth_page_is_claude_ai_login_over_https_with_both_keys(self):
        is_reauth = load_step().is_reauth
        self.assertTrue(is_reauth({"at": "https://claude.ai/login", "reauth": True, "returnTo": True}))
        for at, r, t in (("https://claude.ai/login", False, True), ("https://claude.ai/login", True, False),
                         ("https://claude.ai/login/x", True, True), ("http://claude.ai/login", True, True),
                         ("https://claude.com/login", True, True), ("https://a.claude.ai/login", True, True),
                         ("https://claude.ai.example.com/login", True, True),
                          ("https://x@example.com/login", True, True)):
            self.assertFalse(is_reauth({"at": at, "reauth": r, "returnTo": t}), at)

    def test_the_consent_page_is_an_allowed_host_and_the_authorize_path(self):
        ok = load_step().is_consent
        for at in ("https://claude.ai/oauth/authorize", "https://claude.com/cai/oauth/authorize",
                   "https://platform.claude.com/oauth/authorize"):
            self.assertTrue(ok({"at": at}), at)
        for at in ("https://claude.ai/new", "http://claude.ai/oauth/authorize", "https://example.com/oauth/authorize",
                   "https://claude.ai/login", "null/oauth/authorize", ""):
            self.assertFalse(ok({"at": at}), at)

    def test_every_account_line_on_the_page_must_be_the_expected_one(self):
        same = load_step().same_account
        self.assertTrue(same("Signed in as ali***@example.com", "ali@example.com"))
        for text in ("", "Signed in as a***@example.com", "Signed in as bob***@example.com",
                     "Signed in as ali***@example.com. Signed in as bob***@example.com",
                     "Signed in as ali***@example.org"):
            self.assertFalse(same(text, "ali@example.com"), text)
        self.assertFalse(same("Signed in as ali***@example.com", ""))


class KillCase:
    """Signals only the child it started, through its Popen. A login killed half way clicks nothing afterwards
    and leaves no code behind."""

    def killed(self, page, sig, ready):
        self.signs_in = False
        env = dict(self.env, FLEET_ROLE="auth", FLEET_NAME="AUTH",
                   FAKE_CLAUDE_URL="%s/oauth/authorize?p=%s&state=fakestate123" % (self.page_base, page))
        p = subprocess.Popen([TAC.FA, "claude-login", "--reauth-wait", "30"], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)  # through the Popen only: it never signals a child it has already reaped
        ready(p)
        p.send_signal(sig)
        p.wait(30)
        end = time.time() + 15  # the tab goes when the last of the login is gone
        while time.time() < end and any(self.page_base in t.get("url", "") for t in self.browser.pages()):
            time.sleep(0.1)
        self.assertEqual([t["url"] for t in self.browser.pages() if self.page_base in t.get("url", "")], [])
        time.sleep(2.5)  # "late-button" has drawn its button by now; nothing may be left to click it
        self.assertNotIn("/oauth/code/callback", self.hits)
        self.assertEqual(glob.glob(os.path.join(self.tmp, "fleet-claude-login.*", "code"))
                         if sig != signal.SIGKILL else [], [])

    def waiting(self, p):
        for ln in p.stdout:
            if "REAUTH NEEDED" in ln:
                return
        self.fail("no REAUTH NEEDED")

    def in_authorize(self, p):
        end = time.time() + 30
        while "/visible" not in self.hits and time.time() < end:
            time.sleep(0.05)
        self.assertIn("/visible", self.hits)


class KilledTest(KillCase, ButtonPages, unittest.TestCase):
    def test_sigterm_cleans_up_and_ends_the_sign_in(self):
        for page, ready in (("reauth", self.waiting), ("late-button", self.in_authorize)):
            del self.hits[:]
            self.killed(page, signal.SIGTERM, ready)
            self.assertIn("stopped by SIGTERM", self.rows("ended")[-1]["note"])
            self.assertFalse(os.path.exists(os.path.join(self.t, "state", "auth", "slot.json")))
            self.assert_clean()

    def test_sigkill_leaves_no_step_that_clicks(self):
        self.killed("late-button", signal.SIGKILL, self.in_authorize)
        for d in glob.glob(os.path.join(self.tmp, "fleet-claude-login.*")):
            self.assertEqual(os.path.getsize(os.path.join(d, "code")), 0)


class KilledWhileSigningInTest(KillCase, FedPages, unittest.TestCase):
    def test_a_login_killed_before_the_picker_opens_picks_nothing(self):
        self.offer("alice@example.com")
        self.slow = 2
        for sig in (signal.SIGTERM, signal.SIGKILL):
            self.asked.clear()
            self.killed("reauth", sig, lambda p: self.assertTrue(self.asked.wait(30)))
            time.sleep(1)  # past the picker's opening and any pick
            self.assertEqual(self.picked, [], sig)


class LabelTest(unittest.TestCase):
    def test_only_plain_sign_in_words_are_quoted(self):
        label = load_step().safe_label
        for raw, want in (("  Authorize \n Claude Code ", "Authorize Claude Code"), ("", "[no label]"),
                          ("Continue with Google", "Continue with Google"), ("Decline", "Decline")):
            self.assertEqual(label(raw), want)
        for raw in ("Use a.b@example.org", "ali***@example.com", "https://x.example/p?code=1", "claude.ai",
                    "FAKECODE0123456789abcdefXYZ#fakestate123", "Code 482913", "WDJB-MJHT", "482 913", "A1B2C3",
                    "Carol Q. Private", "Continue my private chat", "Continue as Carol", "allow " * 9):
            self.assertEqual(label(raw), "[other label]", raw)


if __name__ == "__main__":
    unittest.main()
