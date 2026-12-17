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
import threading
import time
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
                    body = SIGN_IN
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

    def signed_in(self):
        """The stand-in for AUTH: the fresh sign-in is finished 1.5 s after the sign-in page was first asked for."""
        return bool(self.signs_in and self.login_seen and time.time() > self.login_seen + 1.5)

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


class KilledTest(ButtonPages, unittest.TestCase):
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
