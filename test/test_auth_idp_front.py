"""A sign-in page that draws nothing while its tab is hidden is brought to the front, briefly (lib/fleet_cdp_front.py).

Some identity-provider login pages build their form only once document.visibilityState is "visible". The
claude-login step reads its consent page in a background tab, so such a page read as empty and the login failed. Now
it is fronted for at most 5 s, the human's front tab gets the front back, and the kit logs an idp-front row. The
git-host step needs none of it (its tabs are already visible); its cases are controls.

Every case runs against its own headless browser (own profile and debug port, --use-mock-keychain
--password-store=basic, killed in tearDownClass) and pages served from 127.0.0.1; the human's browser is never touched.
A fresh browser is used only once its built-in content blocker (if any) filters, since until then it holds requests
and then reloads the tabs that made them (#635).
A "human" tab is opened in front first; it counts how often it went hidden, so a case can tell whether the step took
the front at all (control: never) and whether it gave it back (fronted: once, and visible again after).

Skipped when no Chromium-family browser is found (FLEET_TEST_BROWSER names one). A browser that will not start fails
the class with its exit code and stderr; on Linux one whose sandbox cannot start (AppArmor's user-namespace block on
Ubuntu 24.04 and later) is relaunched once with --no-sandbox, and the log says so (#576)."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
import loopback_httpd  # noqa: E402
import test_auth_claude as TAC  # noqa: E402  (as a module: a name bound here would run its whole suite again)

ROOT = os.path.dirname(HERE)
FIX = os.path.join(ROOT, "test", "fixtures", "claude")
GITHOST = os.path.join(ROOT, "bin", "fleet-auth-githost")
BROWSERS = ("/Applications/Helium.app/Contents/MacOS/Helium", "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "chromium", "chromium-browser")

HUMAN_PAGE = b"""<!doctype html><html><body><p>the human's own tab</p><script>
window.hid = 0;
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') window.hid++; });
</script></body></html>"""
PLAIN_HOME = b"""<!doctype html><html><head><meta name="user-login" content="octo-fake"></head>
<body><p>Signed in as octo-fake</p></body></html>"""


def _load_githost():
    ld = importlib.machinery.SourceFileLoader("githost_step_front", GITHOST)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld))
    ld.exec_module(mod)
    return mod


G = _load_githost()  # its WS client only; the step itself always runs as a subprocess


SANDBOX_DIED = re.compile(r"No usable sandbox|setuid sandbox|Failed to move to new namespace|zygote_host_impl_linux"
                          r"|ZygoteHostImpl::Init")  # the frame that aborts when the sandbox cannot start


def _userns_note():
    try:
        with open("/proc/sys/kernel/apparmor_restrict_unprivileged_userns") as f:
            return "kernel.apparmor_restrict_unprivileged_userns=" + f.read().strip()
    except OSError:
        return "no apparmor_restrict_unprivileged_userns sysctl"


# One snapshot of a background page (#621: never two reads). uBlock Origin's vAPI.net installs its filtering listener
# (suspendableListener) only once its lists are loaded (webRequest.start), and that is when it reloads the tabs whose
# requests it held; its suspendDepth is no signal, since it reads 0 both before the hold and after it.
BLOCKER_STATE_JS = r"""(() => {
  // a background page first holds an initial blank document that reads complete before its own page loads
  if (location.protocol !== 'chrome-extension:' || document.readyState !== 'complete') return 'loading';
  if (!self.vAPI) return 'none';
  const n = self.vAPI.net;
  if (!n) return 'starting';  // uBO builds vAPI.net after the page's load event
  if (!('suspendableListener' in n)) return 'none';  // a uBO without the field: nothing here to wait on
  return typeof n.suspendableListener === 'function' ? 'filtering' : 'starting';
})()"""


def find_browser():
    for c in [os.environ.get("FLEET_TEST_BROWSER") or ""] + list(BROWSERS):
        p = c if os.path.isabs(c) else (shutil.which(c) if c else "")
        if p and os.path.isfile(p) and os.access(p, os.X_OK) and "Google Chrome" not in p:
            return p
    return ""


class Browser:
    """A headless test browser on its own profile and a free debug port."""

    def __init__(self, binary):
        err = self._start(binary, [])
        if err is not None and sys.platform.startswith("linux") and "[sandbox start failed]" in err:
            # Ubuntu 24.04 and later block unprivileged user namespaces through AppArmor, and a Chromium snapshot
            # build (no setuid chrome-sandbox, no AppArmor profile) then aborts at start: GitHub's ubuntu runners
            # ship one at /usr/bin/chromium. This throwaway instance only loads 127.0.0.1 fixture pages, so relaunch
            # it once without the sandbox, and say so in the log; every case still runs.
            print("idp-front: %s cannot start its sandbox here (%s); relaunched once with --no-sandbox"
                  % (binary, _userns_note()), file=sys.stderr)
            err2 = self._start(binary, ["--no-sandbox"])
            if err2 is not None:
                raise RuntimeError("the test browser opened no debug port, with or without its sandbox:\n%s\n"
                                   "--no-sandbox:\n%s" % (err, err2))
        elif err is not None:
            raise RuntimeError("the test browser opened no debug port: " + err)
        try:
            self.wait_blocker_ready()
        except Exception:
            self.close()
            raise

    def wait_blocker_ready(self, secs=30):
        """Wait until a built-in content blocker (Helium ships uBlock Origin as a component, so --disable-extensions
        keeps it) filters requests. Until then a fresh profile holds requests, and when it is ready it reloads every
        tab that made one meanwhile: an Authorize click's navigation was cancelled and its consent page reloaded
        (#635). A browser with no such background page waits for nothing."""
        pages = [t for t in G.cdp_http(self.base, "/json/list") if t.get("type") == "background_page"
                 and t.get("url", "").startswith("chrome-extension://")]
        for t in pages:
            end, state = time.time() + secs, ""
            while time.time() < end:
                ws = G.WS(t["webSocketDebuggerUrl"])
                try:
                    state = ws.call("Runtime.evaluate", {"expression": BLOCKER_STATE_JS, "returnByValue": True})[
                        "result"].get("value")
                finally:
                    ws.close()
                if state in ("filtering", "none"):
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("the test browser's content blocker %s did not start filtering within %ds (last "
                                   "state %r)" % (t["url"].split("/")[2], secs, state))

    def _start(self, binary, extra):
        """Start the browser; None once its debug port answers, else a line naming why (exit code, stderr tail)."""
        self.dir = tempfile.mkdtemp(prefix="idp-front-profile.")
        fd, log = tempfile.mkstemp(prefix="idp-front-stderr.")
        try:
            self.proc = subprocess.Popen(
                [binary, "--headless=new", "--user-data-dir=" + self.dir, "--remote-debugging-port=0",
                 "--no-first-run", "--no-default-browser-check", "--disable-sync", "--use-mock-keychain",
                 "--password-store=basic"] + extra + ["about:blank"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=fd, start_new_session=True)
        finally:
            os.close(fd)
        self.base, end = "", time.time() + 30
        while time.time() < end and self.proc.poll() is None and not self.base:
            try:
                with open(os.path.join(self.dir, "DevToolsActivePort")) as f:
                    base = "http://127.0.0.1:%s" % f.read().split()[0]
                G.cdp_http(base, "/json/version")
                self.base = base
            except (OSError, IndexError, ValueError):
                time.sleep(0.2)
        rc = self.proc.poll()
        try:
            if self.base:
                return None
            self.close()
            with open(log, errors="replace") as f:
                text = f.read()
            # A crash dump (stack trace, registers) can push the FATAL line out of any tail, so name it first and
            # tag a sandbox death from the whole text, not the tail.
            fatal = [ln.strip() for ln in text.splitlines() if "FATAL" in ln][:3]
            sandbox = " [sandbox start failed]" if SANDBOX_DIED.search(text) else ""
            return "%s %s, exit %s%s, fatal: %s, stderr tail: %s" % (
                binary, " ".join(extra) or "(sandboxed)", "still running after 30 s" if rc is None else rc, sandbox,
                " | ".join(fatal) or "(none)", text[-1500:].strip() or "(empty)")
        finally:
            os.unlink(log)

    def pages(self):
        return [t for t in G.cdp_http(self.base, "/json/list") if t.get("type") == "page"]

    def eval(self, tid, expr):
        t = next(t for t in self.pages() if t["id"] == tid)
        ws = G.WS(t["webSocketDebuggerUrl"])
        try:
            return ws.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})["result"].get("value")
        finally:
            ws.close()

    def open_front(self, url):
        b = G.WS(G.cdp_http(self.base, "/json/version")["webSocketDebuggerUrl"])
        try:
            tid = b.call("Target.createTarget", {"url": url})["targetId"]
        finally:
            b.close()
        end = time.time() + 10
        while time.time() < end:
            try:
                if self.eval(tid, "location.href === %s && document.readyState === 'complete' && typeof window.hid"
                             % json.dumps(url)) == "number":  # about:blank reads complete before the page loads
                    return tid
            except (OSError, StopIteration, KeyError):
                pass
            time.sleep(0.1)
        raise RuntimeError("the human tab did not load")

    def close_tab(self, tid):
        try:
            urllib.request.urlopen(self.base + "/json/close/" + tid, timeout=5).read()
        except OSError:
            pass

    def close(self):
        try:
            os.killpg(self.proc.pid, 15)
            self.proc.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(self.proc.pid, 9)
            except OSError:
                pass
        shutil.rmtree(self.dir, ignore_errors=True)


def serve():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/human":
                body = HUMAN_PAGE
            elif p == "/blank":
                body = b"<!doctype html><html><body></body></html>"
            elif p == "/gh-plain/":
                body = PLAIN_HOME
            elif p == "/container/" or (p == "/oauth/authorize" and "container=1" in self.path):
                with open(os.path.join(FIX, "consent-login-container.html"), "rb") as f:
                    body = f.read()
            elif p == "/text-only/":  # a hidden page with words but no sign-in container and no form
                body = b"<!doctype html><html><body><p>Redirecting you, one moment</p></body></html>"
            elif p == "/gh/" or (p == "/oauth/authorize" and "plain=1" not in self.path):
                with open(os.path.join(FIX, "consent-visible-only.html"), "rb") as f:
                    body = f.read()
            elif p == "/oauth/authorize":
                with open(os.path.join(FIX, "consent-match.html"), "rb") as f:
                    body = f.read()
            elif p == "/oauth/code/callback":
                body = b"<html><body>Authorization code copied</body></html>"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

    srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


class FrontBrowser:
    """One test browser and one page server for every case in a class."""
    browser = None

    @classmethod
    def setUpClass(cls):
        binary = find_browser()
        if not binary:
            raise unittest.SkipTest("no Chromium-family browser (FLEET_TEST_BROWSER)")
        cls.browser = Browser(binary)
        try:
            cls.srv, cls.web = serve()
        except Exception:
            cls.browser.close()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.browser:
            cls.browser.close()
        cls.srv.shutdown()
        cls.srv.server_close()

    def open_human(self):
        self.human = self.browser.open_front(self.web + "/human")
        self.addCleanup(self.browser.close_tab, self.human)
        self.assertEqual(self.browser.eval(self.human, "document.visibilityState"), "visible")

    def human_state(self):
        return self.browser.eval(self.human, "[document.visibilityState, window.hid]")

    def step_tabs(self):
        return [t["id"] for t in self.browser.pages() if t["url"].startswith(self.web) and t["id"] != self.human]


NO_HIDDEN = r"""
import importlib.machinery, importlib.util, sys
ld = importlib.machinery.SourceFileLoader("githost_no_hidden", sys.argv[1])
gh = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld)); ld.exec_module(gh)
call = gh.WS.call
def refuse_hidden(self, method, params=None):  # a browser that refuses hidden targets: the /json/new fallback tab
    if method == "Target.createTarget" and (params or {}).get("hidden"):
        raise OSError("hidden targets refused")
    return call(self, method, params)
gh.WS.call = refuse_hidden
gh.main(sys.argv[2:])
"""


class GithostFrontTest(FrontBrowser, unittest.TestCase):
    """bin/fleet-auth-githost whoami against a home page that draws only once visible: controls only. Its hidden target
    turns on focus emulation, which makes the page visible, and its fallback tab opens in front, so neither needs (or
    gets) a front; these pass at rc.4 too."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="idp-front-gh.")
        self.addCleanup(shutil.rmtree, self.t, True)
        self.open_human()

    def run_step(self, web, no_hidden=False):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CDP_"))}
        env.update(FLEET_STATE=os.path.join(self.t, "state"), FLEET_AUTH_GIT_WEB=web, FLEET_AUTH_GITHOST_WAIT="20",
                   CDP_BASE=self.browser.base)
        argv = ["whoami", "--owner", "octo-fake", "--cdp", self.browser.base]
        cmd = [sys.executable, "-c", NO_HIDDEN, GITHOST] + argv if no_hidden else [GITHOST] + argv
        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=90)
        self.assertNotIn("Traceback", p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1]), p.stderr

    def test_control_its_hidden_target_draws_a_visible_only_page_without_taking_the_front(self):
        # Passes at rc.4 too: the hidden target's focus emulation already makes the page visible, so nothing is
        # fronted and the human's tab never loses the front.
        r, err = self.run_step(self.web + "/gh")
        self.assertEqual(r.get("login"), "octo-fake", (r, err))
        self.assertNotIn("fronted", r)
        self.assertEqual(self.human_state(), ["visible", 0])
        self.assertEqual(self.step_tabs(), [])

    def test_control_a_page_that_draws_while_hidden_is_never_fronted(self):
        r, err = self.run_step(self.web + "/gh-plain")
        self.assertEqual(r.get("login"), "octo-fake", (r, err))
        self.assertNotIn("fronted", r)
        self.assertEqual(self.human_state(), ["visible", 0])  # the human's tab never went hidden
        self.assertEqual(self.step_tabs(), [])


class GithostFallbackTest(GithostFrontTest):
    """The fallback tab on a browser of its own: its /json/new tab takes the window's front, which would leave the
    shared browser in a state the other cases don't expect."""
    test_control_a_page_that_draws_while_hidden_is_never_fronted = None
    test_control_its_hidden_target_draws_a_visible_only_page_without_taking_the_front = None

    def test_control_its_fallback_tab_is_already_in_front(self):
        # A browser that refuses hidden targets gets a /json/new tab, which opens in front: the page draws, no front.
        r, err = self.run_step(self.web + "/gh", no_hidden=True)
        self.assertEqual(r.get("login"), "octo-fake", (r, err))
        self.assertNotIn("fronted", r)


FRONT_DRIVER = r"""
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import fleet_browse, fleet_cdp_front as F
base, url, hold = sys.argv[2], sys.argv[3], sys.argv[4] == "hold"
lock = fleet_browse.Lock("fg", 60)
if hold:
    assert lock.try_take()
import importlib.machinery, importlib.util
ld = importlib.machinery.SourceFileLoader("gh", sys.argv[5])
gh = importlib.util.module_from_spec(importlib.util.spec_from_loader("gh", ld)); ld.exec_module(gh)
bw = gh.WS(gh.cdp_http(base, "/json/version")["webSocketDebuggerUrl"])
tid = bw.call("Target.createTarget", {"url": url, "background": True})["targetId"]
ws = None
end = time.time() + 10
while ws is None and time.time() < end:
    t = [x for x in gh.cdp_http(base, "/json/list") if x["id"] == tid]
    ws = gh.WS(t[0]["webSocketDebuggerUrl"]) if t else time.sleep(0.1)
js = lambda e: ws.call("Runtime.evaluate", {"expression": e, "returnByValue": True})["result"].get("value")
fr, got, t0 = F.Fronter(base), False, time.time()
bound = float(sys.argv[6]) if len(sys.argv) > 6 else 15
while time.time() - t0 < bound and not fr.records:
    got = fr.check(tid, js)
    time.sleep(0.1)
bw.call("Target.closeTarget", {"targetId": tid})
print(json.dumps({"got": got, "records": fr.records, "held": not lock.try_take() if hold else None}))
"""


class FronterTest(FrontBrowser, unittest.TestCase):
    """fleet_cdp_front on its own, in a plain background tab: the cap, the foreground lock, the front given back."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="idp-front-unit.")
        self.addCleanup(shutil.rmtree, self.t, True)
        self.open_human()

    def front(self, path, hold=False, secs="1", bound="15"):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CDP_"))}
        env.update(FLEET_STATE=os.path.join(self.t, "state"), FLEET_AUTH_FRONT_SECS=secs)
        p = subprocess.run([sys.executable, "-c", FRONT_DRIVER, os.path.join(ROOT, "lib"), self.browser.base,
                            self.web + path, "hold" if hold else "", GITHOST, bound], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1]), p.stderr

    def test_a_visible_only_page_is_fronted_and_the_human_tab_gets_the_front_back(self):
        r, err = self.front("/gh/")
        self.assertTrue(r["got"], (r, err))
        self.assertEqual([(f["idp"], f["result"], f["restored"]) for f in r["records"]],
                         [(self.web, "rendered", True)])
        self.assertEqual(self.human_state(), ["visible", 1])

    def test_a_page_with_text_and_an_empty_sign_in_container_is_fronted(self):
        r, err = self.front("/container/")  # at #576: never a candidate, the header and footer are text
        self.assertTrue(r["got"], (r, err))
        self.assertEqual([(f["idp"], f["result"], f["restored"]) for f in r["records"]],
                         [(self.web, "rendered", True)])
        self.assertEqual(self.human_state(), ["visible", 1])

    def test_control_a_hidden_page_with_text_and_no_sign_in_container_is_never_fronted(self):
        r, err = self.front("/text-only/", bound="4")
        self.assertEqual((r["got"], r["records"]), (False, []), err)
        self.assertEqual(self.human_state(), ["visible", 0])

    def test_a_page_that_never_draws_is_given_up_on_at_the_cap(self):
        r, err = self.front("/blank", secs="1")
        self.assertFalse(r["got"])
        f = r["records"][0]
        self.assertEqual((f["result"], f["restored"]), ("still-empty", True), (r, err))
        self.assertLess(f["secs"], 3.5)  # the cap (1 s here) plus the give-back, not the step's 15 s wait
        self.assertEqual(self.human_state(), ["visible", 1])

    def test_another_foreground_job_means_no_front_at_all(self):
        r, err = self.front("/gh/", hold=True, secs="1")
        self.assertFalse(r["got"])
        self.assertEqual(r["records"][0]["result"], "busy", (r, err))
        self.assertTrue(r["held"])  # the other job's lock was left alone
        self.assertEqual(self.human_state(), ["visible", 0])


class ClaudeFrontTest(FrontBrowser, unittest.TestCase):
    """`fleet auth claude-login` with the real default step (bin/fleet-auth-claude-cdp), through the kit. The temp
    HOME, state, fake claude and helpers are test_auth_claude's, borrowed (not inherited: its cases are not rerun)."""
    write_cfg = TAC.ClaudeLoginCase.write_cfg
    run_fa = TAC.ClaudeLoginCase.run_fa
    log = TAC.ClaudeLoginCase.log
    rows = TAC.ClaudeLoginCase.rows
    claude_runs = TAC.ClaudeLoginCase.claude_runs
    assert_clean = TAC.ClaudeLoginCase.assert_clean

    def setUp(self):
        TAC.ClaudeLoginCase.setUp(self)
        self.addCleanup(TAC.ClaudeLoginCase.tearDown, self)
        self.env.update(CDP_BASE=self.browser.base, FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1", FLEET_AUTH_CDP_WAIT="20",
                        FLEET_AUTH_CLAUDE_DRIVER=json.dumps([os.path.join(ROOT, "bin", "fleet-auth-claude-cdp")]))
        self.open_human()

    def test_a_consent_page_that_draws_only_when_visible_is_fronted_and_logged(self):
        rc, out = self.run_fa("claude-login",
                              FAKE_CLAUDE_URL=self.web + "/oauth/authorize?code=true&state=fakestate123")
        self.assertEqual(rc, 0, out)  # at rc.4: 3, "no readable 'Logged in as'"
        rows = self.rows("idp-front")
        self.assertEqual(len(rows), 1, self.log())
        self.assertEqual((rows[0]["idp"], rows[0]["result"], rows[0]["restored"], rows[0]["step"]),
                         (self.web, "rendered", True, "whoami"), rows[0])
        self.assertEqual(rows[0]["sign_in"], self.rows("started")[0]["id"])
        self.assertEqual(self.human_state(), ["visible", 2])  # whoami's front, then authorize's own (see control)
        self.assert_clean()

    def test_a_sign_in_page_with_text_and_an_empty_container_is_fronted_and_logged(self):
        rc, out = self.run_fa("claude-login",
                              FAKE_CLAUDE_URL=self.web + "/oauth/authorize?container=1&code=true&state=fakestate123")
        self.assertEqual(rc, 0, out)  # at #576 alone: 3, whoami asked only when the body had no text at all
        rows = self.rows("idp-front")
        self.assertEqual([(r["idp"], r["result"], r["restored"], r["step"]) for r in rows],
                         [(self.web, "rendered", True, "whoami")], self.log())
        self.assertEqual(self.human_state(), ["visible", 2])
        self.assert_clean()

    def test_control_a_consent_page_that_draws_while_hidden_logs_no_front(self):
        rc, out = self.run_fa("claude-login",
                              FAKE_CLAUDE_URL=self.web + "/oauth/authorize?plain=1&code=true&state=fakestate123")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.rows("idp-front"), [])
        self.assertEqual(self.human_state(), ["visible", 1])  # only authorize's own Page.bringToFront
        self.assert_clean()


class FreshBrowserTest(unittest.TestCase):
    """A test browser is handed over only once its built-in content blocker filters (#635): at 6c552bdb the real step
    run at once on a fresh browser lost its Authorize click in 8 of 30 runs (the blocker held the callback request,
    cancelled it and reloaded the consent tab), the ClaudeFrontTest control's flake."""

    def test_the_step_on_a_just_started_browser_gets_its_callback_code(self):
        binary = find_browser()
        if not binary:
            self.skipTest("no Chromium-family browser (FLEET_TEST_BROWSER)")
        browser = Browser(binary)
        self.addCleanup(browser.close)
        for t in G.cdp_http(browser.base, "/json/list"):
            if t.get("type") == "background_page" and t.get("url", "").startswith("chrome-extension://"):
                ws = G.WS(t["webSocketDebuggerUrl"])
                try:
                    state = ws.call("Runtime.evaluate", {"expression": BLOCKER_STATE_JS, "returnByValue": True})[
                        "result"].get("value")
                finally:
                    ws.close()
                self.assertIn(state, ("filtering", "none"), t["url"])
        srv, web = serve()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        d = tempfile.mkdtemp(prefix="idp-front-fresh.")
        self.addCleanup(shutil.rmtree, d, True)
        code = os.path.join(d, "code")
        open(code, "w").close()
        env = dict(os.environ, CDP_BASE=browser.base, FLEET_AUTH_CDP_WAIT="20", FLEET_AUTH_STEP_DIR=d,
                   FLEET_AUTH_CODE_FILE=code, FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1",
                   FLEET_AUTH_CLAUDE_ACCOUNT="ali@example.com",
                   FLEET_AUTH_CLAUDE_URL=web + "/oauth/authorize?plain=1&code=true&state=fakestate123")
        step = os.path.join(ROOT, "bin", "fleet-auth-claude-cdp")
        for action in ("whoami", "authorize"):
            r = subprocess.run([sys.executable, step, action], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, (action, r.stdout, r.stderr))
        with open(code) as f:
            self.assertEqual(f.read(), "FAKECODE0123456789abcdefXYZ#fakestate123")


class CleanRecordsTest(unittest.TestCase):
    """The kit side: a step's `fronted` records are rebuilt for the log, origin only, junk dropped, never a crash."""

    def test_records_are_cut_to_the_origin_and_junk_is_dropped(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_cdp_front as F
        got = F.clean_records({"fronted": [
            {"idp": "https://idp.example.test:8443/app/sso/saml?SAMLRequest=abc#x", "result": "rendered",
             "secs": 1.25, "restored": True, "why": "x"},
            {"idp": "https://idp.example.test/", "result": "anything", "secs": 1},
            {"idp": "https://h:x/", "result": "busy", "secs": "nan?"},
            {"idp": "https://h:99999999/", "result": "failed", "secs": 99, "restored": "yes"},
            "not a record"]})
        self.assertEqual(got, [
            {"idp": "https://idp.example.test:8443", "result": "rendered", "secs": 1.25, "restored": True},
            {"idp": "?", "result": "busy", "secs": 0.0, "restored": False},
            {"idp": "?", "result": "failed", "secs": 60.0, "restored": False}])
        self.assertEqual(F.clean_records({"fronted": "x"}), [])
        self.assertEqual(F.clean_records(None), [])


if __name__ == "__main__":
    unittest.main()
