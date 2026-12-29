"""Tests for bin/fleet-auth-githost (#89), the default browser and injector step of `fleet auth restore git-host`.

The device flow runs against a fake GitHub (device code, token endpoint and GET /user on 127.0.0.1, through
FLEET_AUTH_GIT_WEB and FLEET_AUTH_GIT_API), a fake page (FakeTab: the github pages the step reads, as a state machine),
the fake gh (test/fixtures/githost/fake_gh), a fake keychain tool (fake_security) and a fake injector MCP server on
stdio (fake_injector_mcp). No real gh store or keychain is touched, and nothing signs in. One case
(FreshProfileBlockerCase, #636) starts a headless test browser on its own throwaway profile and feeds it 127.0.0.1
pages only; every other case starts no browser."""
import http.server
import io
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import shlex
import threading
import time
import types
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin", "fleet-auth-githost")
FIX = os.path.join(ROOT, "test", "fixtures", "githost")
HOST = "github.com"
USER_CODE = "WXYZ-1234"


def load_step():
    loader = importlib.machinery.SourceFileLoader("fleet_auth_githost_step", BIN)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


S = load_step()

# Nothing in this module may reach the human's screen (#317): show_number() puts the number on every attached tmux
# client and in a macOS notification, so a test run that reaches the real tmux or osascript shows a fake "pick 42"
# prompt with no sign-in behind it. Two layers:
#  - NO_SCREEN points FLEET_AUTH_TMUX and FLEET_AUTH_OSASCRIPT at no-op stubs for every test and child the module runs.
#  - The guard: tmux and osascript spies go first on PATH, so a test that drops NO_SCREEN falls through to a spy, not
#    the real binary; tearDownModule fails the module if a spy was called (test_the_guard_* proves the spy can fail).
SCREEN = tempfile.mkdtemp(prefix="ghstep-screen.")
SPY_LOG = os.path.join(SCREEN, "spy.log")
for _d in ("stub", "spy"):
    os.makedirs(os.path.join(SCREEN, _d))
    for _b in ("tmux", "osascript"):
        _p = os.path.join(SCREEN, _d, _b)
        with open(_p, "w") as _f:
            if _d == "stub":
                _f.write("#!/bin/sh\nexit 0\n")
            else:  # records the call; list-clients names one client so a fall-through reaches display-message
                _f.write('#!/bin/sh\necho "%s $*" >> %s\ncase "$*" in *list-clients*) echo spy-client;; esac\n'
                         % (_b, shlex.quote(SPY_LOG)))
        os.chmod(_p, 0o755)
NO_SCREEN = {"FLEET_AUTH_TMUX": os.path.join(SCREEN, "stub", "tmux"),
             "FLEET_AUTH_OSASCRIPT": os.path.join(SCREEN, "stub", "osascript")}
_screen_env = mock.patch.dict(os.environ, dict(NO_SCREEN, PATH=os.path.join(SCREEN, "spy") + os.pathsep
                                               + os.environ.get("PATH", "")))


def spy_calls():
    try:
        with open(SPY_LOG) as f:
            return f.read().splitlines()
    except OSError:
        return []


def setUpModule():
    _screen_env.start()


def tearDownModule():
    _screen_env.stop()
    calls = spy_calls()
    shutil.rmtree(SCREEN, ignore_errors=True)
    if calls:
        raise AssertionError("a test reached tmux or osascript outside the stubs, i.e. the human's screen (#317): %r"
                             % calls[:6])


def rj(p, default=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    """POST /login/device/code, POST /login/oauth/access_token (pending until the page approved), GET /user."""

    def log_message(self, *a):
        pass

    def _json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        srv = self.server
        n = int(self.headers.get("Content-Length") or 0)
        form = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
        if self.path == "/login/device/code":
            srv.scopes = form.get("scope")
            srv.client_id = form.get("client_id")
            return self._json(200, {"device_code": "dev-1", "user_code": USER_CODE, "interval": 1, "expires_in": 30,
                                    "verification_uri": "https://github.com/login/device"})
        if self.path == "/login/oauth/access_token":
            srv.polls += 1
            if form.get("device_code") != "dev-1":
                return self._json(200, {"error": "incorrect_device_code"})
            if not srv.approved:
                return self._json(200, {"error": "authorization_pending"})
            p = os.path.join(srv.gh_dir, "api.json")
            m = rj(p, {})
            m[srv.token] = {"login": srv.token_login}
            with open(p, "w") as f:
                json.dump(m, f)
            return self._json(200, {"access_token": srv.token, "token_type": "bearer",
                                    "scope": getattr(srv, "granted", None) or srv.scopes.replace(" ", ",")})
        self._json(404, {})

    def do_GET(self):
        tok = (self.headers.get("Authorization") or "").replace("token ", "", 1)
        m = rj(os.path.join(self.server.gh_dir, "api.json"), {})
        if self.path != "/user" or tok not in m:
            return self._json(401, {"message": "Bad credentials"})
        self._json(200, {"login": m[tok]["login"]})


class FakeTab:
    """The github pages the step reads, as a state machine. `kind` is what STATE_JS would say; clicks and typed
    characters are recorded. Transitions: device-code --continue--> authorize --authorize--> done (approves the
    device code on the fake GitHub); otp --verify--> home (signed in); nudge --ask me later--> home."""

    BUTTONS = {"device-code": ["continue"], "authorize": ["authorize github", "authorize"],
               "otp": ["verify", "use github mobile"], "webauthn": ["use github mobile"],
               "nudge": ["ask me later"], "sudo": ["confirm"], "sudo-choice": ["use github mobile"]}

    def __init__(self, gh, login="alice", device_kind="device-code"):
        self.id = "T1"
        self.gh = gh
        self.login = login
        self.signed_in = True
        self.kind = "unknown"
        self.path = "/"
        self.device_kind = device_kind
        self.typed = []
        self.clicked = []
        self.after_otp = "home"
        self._pending = None
        self.stale = []  # states shown before the real one: a new tab's about:blank, a page still up after a click
        self.picker_who = login  # the "Signed in as" row of the device account picker (device_kind select-account)
        self.after_code = "authorize"  # where Continue on the code page lands ("failure": GitHub's failure page)
        self.authorize_disabled = 0  # polls the Authorize button stays disabled (GitHub's clickjacking delay)
        self.authorize_label = "Authorize github"
        self.enable_on = None  # "hover" | "lifecycle": the Authorize button stays disabled until that rung
        self.cdp = []  # every Tab.call method, in order
        self.sudo_after_authorize = False  # Authorize lands on GitHub's "Confirm access" choice page
        self.mobile = "approve"  # what the phone does with the push: approve | deny | never
        self.mobile_polls = 2  # mobile page polls before the phone answers
        self.pushes = 0

    def goto(self, url):
        self.path = urllib.parse.urlsplit(url).path
        if self.path == "/login/device":
            self.kind = self.device_kind
        elif self.path == "/login":
            self.kind, self.signed_in = "signin", False
        elif self.path == "/sessions/two-factor/app":
            self.kind = "otp"
        elif self.path == "/sessions/two-factor/mobile":  # GitHub sends the push when the page loads
            self.kind, self.pushes = "mobile", self.pushes + 1
        else:
            self.kind = "home"

    def js(self, expr):
        tag = re.match(r"/\*fleet:([a-z-]+)\*/", expr).group(1)
        if tag == "state":
            if self.stale:
                return self.stale.pop(0)
            shown = self.signed_in and self.kind not in ("signin", "otp", "webauthn", "mobile", "email-code")
            if self.kind == "failure":
                return {"path": "/login/device/failure", "login": self.login, "kind": "unknown", "reason": "not_found",
                        "text": "Uh oh, we couldn't find anything Please make sure you entered the user code correctly."}
            return {"path": self.path, "login": self.login if shown else "",
                    "kind": "unknown" if self.kind == "home" else self.kind, "ready": True}
        if tag == "click":
            texts = json.loads(expr[expr.rindex("})(") + 3:-1])
            for t in texts:
                if t in self.BUTTONS.get(self.kind, []):
                    self._pending = t
                    return {"x": 10, "y": 10}
            return None
        if tag == "focus-code":
            return 8 if self.kind == "device-code" else 0
        if tag == "code-len":
            return len("".join(self.typed))
        if tag == "set-code":
            return True
        if tag == "pick-account":
            owner = json.loads(expr[expr.rindex("})(") + 3:-1])
            if self.kind == "select-account" and self.picker_who.lower() == owner.lower():
                return {"who": self.picker_who, "x": 20, "y": 20}
            return {"who": self.picker_who}
        if tag == "authorize":
            if self.kind != "authorize":
                return {"labels": []}
            labels = ["Cancel"]
            if self.authorize_disabled or self.enable_on:
                self.authorize_disabled = max(0, self.authorize_disabled - 1)
                return {"labels": labels + [self.authorize_label + " (disabled)"], "disabled": True, "hx": 30, "hy": 30}
            if not self.authorize_label.lower().startswith("authorize"):
                return {"labels": labels + [self.authorize_label]}
            self._pending = self.authorize_label.lower()
            return {"labels": labels + [self.authorize_label], "action": "/login/device/authorize", "x": 30, "y": 30}
        if tag == "mobile":
            if self.kind not in ("mobile-wait", "mobile"):
                return {"number": "", "failed": False}
            self.mobile_polls -= 1
            if self.mobile_polls <= 0 and self.mobile == "approve" and self.kind == "mobile":
                self.signed_in, self.kind = True, self.after_otp  # the login 2FA page: signed in
                return {"number": "42", "failed": False}
            if self.mobile_polls <= 0 and self.mobile == "approve":
                self.kind, self.gh.approved = "done", True
            denied = self.mobile_polls <= 0 and self.mobile == "deny"
            if denied:
                self.kind = "mobile-denied"  # GitHub's page after the phone said no; it still shows the number
            return {"number": "42", "failed": denied, "why": "Authentication request was denied 42" if denied else ""}
        if tag == "trace":
            text = "page " + self.kind
            if self.kind in ("mobile", "mobile-wait", "mobile-denied"):
                text += " GitHub Mobile: we sent a sign-in request, pick 42 on your phone"
            return {"url": "https://github.example" + self.path, "reason": "", "text": text,
                    "buttons": ["Continue"], "forms": ["post " + self.path]}
        if tag in ("ready", "ua"):
            return "complete" if tag == "ready" else "Chrome"
        raise AssertionError("unexpected page expression %s" % tag)

    def call(self, method, params=None):
        self.cdp.append(method)
        if method == "Input.insertText":
            self.typed.append(params["text"])
        if method == "Input.dispatchMouseEvent" and params.get("type") == "mouseMoved" and self.enable_on == "hover":
            self.enable_on = None
        if method == "Page.setWebLifecycleState" and self.enable_on == "lifecycle":
            self.enable_on = None
        return {}

    def close(self):
        pass

    def click_at(self, x, y):
        before = self.js("/*fleet:state*/")
        self.stale = [before, before]
        t, self._pending = self._pending, None
        self.clicked.append(t)
        if self.kind == "select-account":
            self.clicked[-1] = "continue as %s" % self.picker_who
            self.kind = "device-code"
        elif self.kind == "device-code" and t == "continue":
            self.kind = self.after_code
        elif self.kind == "authorize" and t.startswith("authorize") and self.sudo_after_authorize:
            self.kind = "sudo-choice"
        elif self.kind == "authorize" and t.startswith("authorize"):
            self.kind = "done"
            self.gh.approved = True
        elif self.kind == "sudo-choice" and t == "use github mobile":
            self.kind, self.pushes = "mobile-wait", self.pushes + 1
        elif self.kind in ("otp", "webauthn") and t == "use github mobile":
            self.path, self.kind, self.pushes = "/sessions/two-factor/mobile", "mobile", self.pushes + 1
        elif self.kind == "otp" and t == "verify":
            self.signed_in = True
            self.kind = self.after_otp
        elif self.kind == "nudge":
            self.kind = "home"


CODE_DOM_JS = r"""
const inputs = Array.from({length: 9}, (_, k) => ({name: 'user-code-' + k, readOnly: k === 4, disabled: false,
  offsetParent: k === 4 ? null : {}, value: k === 4 ? '-' : 'x', focus() {}, dispatchEvent() {}}));
globalThis.document = {
  querySelector: s => s.includes('"user_code"') ? null : (s === '#user-code-0' ? inputs[0] : null),
  querySelectorAll: s => s.includes('user-code-') ? inputs : []};
const r = {focus: eval(process.env.FOCUS_JS)};
for (const i of inputs) if (!i.readOnly) i.value = '';
r.set = eval(process.env.SET_JS);
r.values = inputs.map(i => i.value);
console.log(JSON.stringify(r));
"""


class CodeFieldCase(unittest.TestCase):
    """The device page splits the code into 8 one-letter inputs around a read-only, hidden one holding the dash.
    Clearing or filling that one posts the code without its dash, and GitHub answers failure?reason=not_found."""

    def test_the_dash_input_is_never_cleared_or_filled(self):
        js = shutil.which("node") or shutil.which("bun")
        if not js:
            self.skipTest("no node or bun to run the page expressions")
        env = dict(os.environ, FOCUS_JS=S.FOCUS_CODE_JS, SET_JS=S.SET_CODE_JS % json.dumps("ABCD-EFGH"))
        out = subprocess.run([js, "-e", CODE_DOM_JS], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(r["focus"], 8)
        self.assertTrue(r["set"])
        self.assertEqual(r["values"], ["A", "B", "C", "D", "-", "E", "F", "G", "H"])


AUTHORIZE_DOM_JS = r"""
const mk = (text, extra) => Object.assign({innerText: text, value: '', name: '', disabled: false, offsetParent: {},
  form: {getAttribute: () => '/login/device/authorize'}, getAttribute: () => null, scrollIntoView() {},
  getBoundingClientRect: () => ({left: 100, top: 200, width: 80, height: 30})}, extra || {});
const out = [];
for (const set of JSON.parse(process.env.SETS)) {
  const btns = set.map(([t, d]) => mk(t, {disabled: d}));
  globalThis.document = {querySelectorAll: () => btns};
  out.push(eval(process.env.AUTH_JS));
}
console.log(JSON.stringify(out));
"""


class AuthorizeButtonCase(unittest.TestCase):
    """AUTHORIZE_JS against a stub page: a disabled Authorize is not clickable yet, an enabled one is, other labels
    are reported but never clicked."""

    def test_authorize_js_waits_for_enabled_and_reports_labels(self):
        js = shutil.which("node") or shutil.which("bun")
        if not js:
            self.skipTest("no node or bun to run the page expressions")
        sets = [[["Cancel", False], ["Authorize github", True]],
                [["Cancel", False], ["Authorize github", False]],
                [["Cancel", False], ["Grant access", False]]]
        env = dict(os.environ, AUTH_JS=S.AUTHORIZE_JS, SETS=json.dumps(sets))
        out = subprocess.run([js, "-e", AUTHORIZE_DOM_JS], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        disabled, enabled, other = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(disabled, {"labels": ["Cancel", "Authorize github (disabled)"], "disabled": True,
                                    "hx": 140, "hy": 215})
        self.assertEqual((enabled["x"], enabled["y"], enabled["action"]), (140, 215, "/login/device/authorize"))
        self.assertEqual(other, {"labels": ["Cancel", "Grant access"]})


# GitHub's sudo "Confirm access" page as the trace saw it (labels and form actions only), and a passkey nudge page.
CONFIRM_DOM_JS = r"""
const page = JSON.parse(process.env.PAGE);
const el = (tag, o) => Object.assign({tagName: tag, offsetParent: {}, children: [], getAttribute: k => o[k]}, o);
const buttons = page.buttons.map(t => el('BUTTON', {innerText: t}));
const forms = page.forms.map(a => el('FORM', {action: a}));
globalThis.location = {pathname: page.path, protocol: 'https:', search: ''};
globalThis.URLSearchParams = URLSearchParams;
globalThis.document = {
  body: {innerText: page.text},
  querySelector: s => s.startsWith('meta') ? {content: 'alice'} :
    (s.startsWith('form[action^="/sessions/sudo"]') ? forms.find(f => f.action.startsWith('/sessions/sudo')) || null : null),
  querySelectorAll: s => /^button, input\[type=submit\]$/.test(s) ? buttons : [],
};
console.log(JSON.stringify(eval(process.env.STATE_JS).kind));
"""


class ConfirmAccessPageCase(unittest.TestCase):
    """STATE_JS: GitHub's sudo "Confirm access" page is sudo-choice, never the passkey nudge the kit would skip."""

    def kind(self, page):
        js = shutil.which("node") or shutil.which("bun")
        if not js:
            self.skipTest("no node or bun to run the page expressions")
        env = dict(os.environ, STATE_JS=S.STATE_JS, PAGE=json.dumps(page))
        out = subprocess.run([js, "-e", CONFIRM_DOM_JS], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_confirm_access_is_sudo_choice(self):
        self.assertEqual(self.kind({
            "path": "/login/device/authorize",
            "text": "Skip to content Confirm access Signed in as alice Use passkey Use GitHub Mobile Use your password",
            "buttons": ["Use passkey", "Use GitHub Mobile", "Use your password"],
            "forms": ["/login/device/authorize", "/sessions/sudo/mobile_poll"]}), "sudo-choice")

    def test_the_login_github_mobile_page_is_mobile_not_webauthn(self):
        # #146: before, a two-factor page that mentions a passkey read as webauthn
        self.assertEqual(self.kind({
            "path": "/sessions/two-factor/mobile",
            "text": "Skip to content Two-factor authentication GitHub Mobile We sent you a sign-in request on your "
                    "GitHub Mobile app. Enter the digits shown below 42 Having problems? Use passkey Use authenticator app",
            "buttons": ["Use passkey", "Use authenticator app"], "forms": []}), "mobile")
        self.assertEqual(self.kind({
            "path": "/sessions/two-factor",
            "text": "Skip to content Two-factor authentication We sent a sign-in request to your GitHub Mobile app. "
                    "Use your passkey instead",
            "buttons": ["Use passkey"], "forms": []}), "mobile")

    def test_the_passkey_page_stays_webauthn(self):
        self.assertEqual(self.kind({
            "path": "/sessions/two-factor/webauthn",
            "text": "Skip to content Passkey Use your passkey to confirm Use GitHub Mobile",
            "buttons": ["Use passkey", "Use GitHub Mobile"], "forms": []}), "webauthn")

    def test_a_passkey_nudge_stays_a_nudge(self):
        self.assertEqual(self.kind({
            "path": "/", "text": "Skip to content Add a passkey to your account Ask me later",
            "buttons": ["Add a passkey", "Ask me later"], "forms": []}), "nudge")


# A GitHub Mobile page for TRACE_JS: the number sits alone in a leaf element, as GitHub draws it.
TRACE_DOM_JS = r"""
const leaf = (t, kids) => ({innerText: t, offsetParent: {}, children: kids || []});
const els = [leaf('Two-factor authentication'), leaf('We sent a request to GitHub Mobile, pick the number'), leaf('42'),
  leaf('Use passkey')];
globalThis.location = {origin: 'https://github.com', pathname: '/sessions/two-factor/mobile', search: ''};
globalThis.URLSearchParams = URLSearchParams;
globalThis.document = {body: {innerText: els.map(e => e.innerText).join('\n') + '\nRetry in 142 s'},
  querySelectorAll: s => s === 'body *' ? els : [], forms: []};
console.log(JSON.stringify(eval(process.env.TRACE_JS)));
"""


class TracePageCase(unittest.TestCase):
    def test_trace_js_blanks_the_mobile_number(self):
        js = shutil.which("node") or shutil.which("bun")
        if not js:
            self.skipTest("no node or bun to run the page expressions")
        out = subprocess.run([js, "-e", TRACE_DOM_JS], capture_output=True, text=True, timeout=30,
                             env=dict(os.environ, TRACE_JS=S.TRACE_JS))
        self.assertEqual(out.returncode, 0, out.stderr)
        text = json.loads(out.stdout.strip().splitlines()[-1])["text"]
        self.assertIn("pick the number ##", text)
        self.assertNotRegex(text, r"\b42\b")
        self.assertIn("142", text)  # only the standalone number is blanked


class FakeInjector:
    """Stands in for the injector MCP client inside sign_in: login lands on the 2FA page, fill_totp fills it."""

    def __init__(self, tab, fail=None, login_lands="otp", has_totp=True):
        self.tab, self.fail, self.lands, self.calls, self.has_totp = tab, fail, login_lands, [], has_totp

    def tool(self, name, args):
        self.calls.append((name, args))
        if name == "list_credentials":  # metadata only, like the real one
            return {"credentials": [{"origin": "https://github.com", "username": "alice", "backend": "keychain",
                                     "has_totp": self.has_totp}]}
        if name == self.fail:
            return {"filled": False, "reason": "no_totp_seed"}
        if name == "login":
            self.tab.kind = self.lands
            self.tab.path = {"otp": "/sessions/two-factor/app", "webauthn": "/sessions/two-factor/webauthn",
                             "mobile": "/sessions/two-factor/mobile"}.get(self.lands, self.tab.path)
            if self.lands == "mobile":  # GitHub's default 2FA method is Mobile: the push went with the page
                self.tab.pushes += 1
        return {"filled": True}


class StepCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="ghstep.")
        self.gh = os.path.join(self.st, "gh")
        for d in ("tokens", "active"):
            os.makedirs(os.path.join(self.gh, d))
        self.cfg = os.path.join(self.st, "ghconfig")
        os.makedirs(self.cfg)
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), FakeGitHub)
        self.srv.gh_dir, self.srv.approved, self.srv.polls = self.gh, False, 0
        self.srv.token = "gho_" + "N3wT0k3nF0rT3st1ng" + "A1b2C3d4E5f6G7h8i9"
        self.srv.token_login = "alice"
        # shutdown() in tearDown waits up to one poll_interval (0.5 s by default)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "GH_", "GITHUB_"))}
        env.update(FLEET_STATE=os.environ["FLEET_STATE"],
                   FLEET_AUTH_GH=os.path.join(FIX, "fake_gh"), FAKE_GH_DIR=self.gh, GH_CONFIG_DIR=self.cfg,
                   FLEET_AUTH_GIT_API=base, FLEET_AUTH_GIT_WEB=base, FLEET_AUTH_GITHOST_WAIT="3",
                   FLEET_AUTH_SECURITY=os.path.join(FIX, "fake_security"), **NO_SCREEN)
        self.env = env
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        # FakeTab answers synchronously: poll it fast instead of at the browser's pace (the bounds stay the same)
        for name, secs in (("PAGE_POLL_SECS", 0.01), ("MOBILE_POLL_SECS", 0.01), ("FILL_SETTLE_SECS", 0),
                           ("KEY_GAP_SECS", 0)):
            q = mock.patch.object(S, name, secs)
            q.start()
            self.addCleanup(q.stop)
        self.old = self.hold("bob", "ghp_" + "0ldB0bT0k3nXXXXXXXXXXXXXXXXXXXXXXXXXXXX"[:36])
        self.set_active("bob")
        self.hosts(["bob"])

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.st, ignore_errors=True)

    def hold(self, login, tok):
        with open(os.path.join(self.gh, "tokens", "%s__%s" % (HOST, login)), "w") as f:
            f.write(tok)
        p = os.path.join(self.gh, "api.json")
        m = rj(p, {})
        m[tok] = {"login": login}
        with open(p, "w") as f:
            json.dump(m, f)
        return tok

    def set_active(self, login):
        with open(os.path.join(self.gh, "active", HOST), "w") as f:
            f.write(login)

    def hosts(self, users, active="bob"):
        with open(os.path.join(self.cfg, "hosts.yml"), "w") as f:
            f.write("%s:\n    git_protocol: https\n    users:\n%s    user: %s\n" % (
                HOST, "".join("        %s:\n" % u for u in users), active))

    def held(self, login):
        try:
            with open(os.path.join(self.gh, "tokens", "%s__%s" % (HOST, login))) as f:
                return f.read().strip()
        except OSError:
            return ""

    def calls(self):
        try:
            with open(os.path.join(self.gh, "calls.log")) as f:
                return f.read()
        except OSError:
            return ""

    def active(self):
        with open(os.path.join(self.gh, "active", HOST)) as f:
            return f.read().strip()

    # ------------------------------------------------------------ the device flow and gh's store

    def test_device_flow_for_the_active_account_uses_gh_login_with_token_on_stdin(self):
        self.set_active("alice")
        self.hold("alice", "ghp_" + "0ldAl1c3T0k3nXXXXXXXXXXXXXXXXXXXXXXXXXX"[:36])
        tab = FakeTab(self.srv)
        r = S.device_flow(tab, HOST, "alice", S.DEFAULT_SCOPES)
        self.assertEqual(r, {"ok": True, "login": "alice", "scopes": "repo,read:org,gist,workflow,read:public_key,read:gpg_key"})
        self.assertEqual("".join(tab.typed), USER_CODE.replace("-", ""), "the user code went into the page")
        self.assertEqual(tab.clicked, ["continue", "authorize github"])
        self.assertEqual(self.srv.scopes, S.DEFAULT_SCOPES)
        self.assertEqual(self.srv.client_id, S.GH_CLIENT_ID)
        self.assertEqual(self.held("alice"), self.srv.token)
        self.assertEqual(self.active(), "alice")
        self.assertIn("auth login --hostname github.com --git-protocol https --with-token", self.calls())
        self.assertNotIn("security", self.calls())
        self.assertNotIn(self.srv.token, self.calls(), "the token reached argv")

    def test_an_explicit_scopes_list_still_requests_the_key_scopes(self):
        # #145: `confirm|mint --scopes "repo delete_repo"` used to send exactly that, so `fleet auth keys` then found
        # the new token short of read:public_key and read:gpg_key. Run through main, the way git-hosts.json calls it.
        tab = FakeTab(self.srv)
        with mock.patch.object(S, "a_whoami", return_value={"login": "alice"}), \
                mock.patch.object(S, "Tab", return_value=tab), \
                mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as so, \
                self.assertRaises(SystemExit) as ex:
            S.main(["confirm", "--owner", "alice", "--scopes", "repo delete_repo"])
        self.assertEqual(ex.exception.code, 0, so.getvalue())
        self.assertEqual(self.srv.scopes, "repo delete_repo read:public_key read:gpg_key")
        self.assertEqual(json.loads(so.getvalue().splitlines()[-1])["scopes"],
                         "repo,delete_repo,read:public_key,read:gpg_key")
        self.assertEqual(self.held("alice"), self.srv.token)

    def test_key_scopes_are_added_once_and_a_wider_scope_counts(self):
        self.assertEqual(S.with_key_scopes(S.DEFAULT_SCOPES), S.DEFAULT_SCOPES)
        self.assertEqual(S.with_key_scopes("repo,read:gpg_key"), "repo read:gpg_key read:public_key")
        self.assertEqual(S.with_key_scopes("repo admin:public_key write:gpg_key"), "repo admin:public_key write:gpg_key")
        self.assertEqual(S.with_key_scopes(""), "read:public_key read:gpg_key")

    def test_device_flow_for_another_account_writes_the_keychain_on_stdin_and_never_moves_the_active_one(self):
        tab = FakeTab(self.srv)
        r = S.device_flow(tab, HOST, "alice", "repo read:org")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.active(), "bob")
        self.assertEqual(self.held("alice"), self.srv.token)
        self.assertEqual(self.held("bob"), self.old, "the active account's token was touched")
        calls = self.calls()
        self.assertIn("security -i\n", calls)
        self.assertNotIn("auth switch", calls)
        self.assertNotIn("auth login", calls)
        self.assertNotIn(self.srv.token, calls, "the token reached argv")
        with open(os.path.join(self.cfg, "hosts.yml")) as f:
            y = f.read()
        self.assertIn("        alice:\n", y)
        self.assertIn("    user: bob\n", y)
        self.assertTrue(os.path.exists(os.path.join(self.cfg, "hosts.yml.fleet-bak")))
        self.assertFalse(S.ensure_user_in_hosts(HOST, "alice"), "a second add changed hosts.yml again")

    def test_a_write_that_moved_the_active_account_says_auth_fix_not_a_switch(self):
        seen = iter(["octo-personal", "octo-work-account"])  # the active account before the write and after it
        real, S.gh_active = S.gh_active, lambda host: next(seen)
        self.addCleanup(setattr, S, "gh_active", real)
        self.srv.token = "gho_" + "n" * 36
        self.set_active("alice")
        with open(os.path.join(self.gh, "api.json"), "w") as f:
            json.dump({self.srv.token: {"login": "alice"}}, f)
        with self.assertRaises(S.StepError) as err:
            S.store_token(HOST, "alice", self.srv.token)
        short = str(err.exception)[:120]  # run_step keeps 120 characters of a step's reason
        self.assertIn("AUTH sends ROUTE an AUTH-FIX", short)
        self.assertIn("moved from octo-personal to octo-work-account", short)
        self.assertNotIn("auth switch", str(err.exception))

    def test_gh_without_status_json_still_finds_the_active_account(self):
        os.environ["FAKE_GH_NO_JSON"] = "1"
        self.assertEqual(S.gh_active(HOST), "bob")
        r = S.device_flow(FakeTab(self.srv), HOST, "alice", "repo")
        self.assertTrue(r["ok"], r)
        self.assertEqual((self.active(), self.held("alice")), ("bob", self.srv.token))
        self.assertIn("auth status --hostname github.com\n", self.calls())

    def test_status_text_parser_reads_logins_and_active_and_skips_token_lines(self):
        txt = ("github.com\n  \u2713 Logged in to github.com account alice (keyring)\n  - Active account: false\n"
               "  - Token: gho_************\n\n  X Failed to log in to github.com account bob (keyring)\n"
               "  - Active account: true\n  - Token: ghp_SHOULDNOTBEREAD\n\n"
               "  X Timeout trying to log in to github.com account carol_x (keyring)\n  - Active account: false\n")
        self.assertEqual(S.parse_status_text(txt), [
            {"host": HOST, "login": "alice", "active": False, "state": "success"},
            {"host": HOST, "login": "bob", "active": True, "state": "error"},
            {"host": HOST, "login": "carol_x", "active": False, "state": "timeout"}])

    def test_a_failed_keychain_write_fails_the_step(self):
        os.environ["FAKE_SECURITY_FAIL"] = "1"
        with self.assertRaisesRegex(S.StepError, "keychain write exited 1"):
            S.device_flow(FakeTab(self.srv), HOST, "alice", "repo")
        self.assertEqual(self.held("alice"), "")
        self.assertEqual(self.active(), "bob")

    # ------------------------------------------------------------ the first account on a machine (#1179)

    def no_account(self, hosts=None):
        """gh with no account on HOST. hosts: the text of hosts.yml, None = no such file."""
        for d in ("tokens", "active"):
            for n in os.listdir(os.path.join(self.gh, d)):
                os.remove(os.path.join(self.gh, d, n))
        p = os.path.join(self.cfg, "hosts.yml")
        if os.path.exists(p):
            os.remove(p)
        if hosts is not None:
            with open(p, "w") as f:
                f.write(hosts)
        return p

    def knows(self, login):
        """GitHub answers the new token as login, without a sign-in."""
        with open(os.path.join(self.gh, "api.json"), "w") as f:
            json.dump({self.srv.token: {"login": login}}, f)

    def stored(self):
        return sorted(os.listdir(os.path.join(self.gh, "tokens")))

    OTHER = "ghe.example.com:\n    git_protocol: https\n    users:\n        zed:\n    user: zed\n"

    def test_a_first_token_is_saved_with_gh_login_and_becomes_the_active_account(self):
        for text in (None, "", "{}\n", self.OTHER):
            for old_gh in ("", "1"):
                with self.subTest(hosts=text, old_gh=old_gh):
                    self.no_account(text)
                    self.srv.approved, os.environ["FAKE_GH_NO_JSON"] = False, old_gh
                    r = S.device_flow(FakeTab(self.srv), HOST, "alice", S.DEFAULT_SCOPES)
                    self.assertTrue(r["ok"], r)
                    self.assertEqual((self.active(), self.held("alice")), ("alice", self.srv.token))
                    self.assertNotIn(self.srv.token, self.calls(), "the token reached argv")

    def test_when_gh_cannot_say_who_is_signed_in_nothing_is_asked_or_saved(self):
        os.environ["FAKE_GH_STATUS_BROKEN"] = "1"  # bob is active, but gh can't tell
        tab = FakeTab(self.srv)
        with self.assertRaisesRegex(S.StepError, "gh could not say which accounts it has"):
            S.device_flow(tab, HOST, "alice", S.DEFAULT_SCOPES)
        self.assertEqual(tab.typed, [], "a sign-in started")
        with self.assertRaisesRegex(S.StepError, "gh could not say which accounts it has"):
            S.store_token(HOST, "alice", self.srv.token)
        self.assertNotIn("auth login", self.calls())
        self.assertEqual((self.active(), self.stored()), ("bob", ["github.com__bob"]))

    def test_accounts_with_none_of_them_active_are_left_alone(self):
        os.remove(os.path.join(self.gh, "active", HOST))
        with self.assertRaisesRegex(S.StepError, "no active account"):
            S.store_token(HOST, "alice", self.srv.token)
        self.assertNotIn("auth login", self.calls())

    def test_a_first_save_that_fails_half_way_leaves_nothing(self):
        os.environ["FAKE_GH_LOGIN_HALF"] = "1"
        for text in (None, "", self.OTHER):
            with self.subTest(hosts=text):
                p = self.no_account(text)
                self.srv.approved = False
                with self.assertRaises(S.StepError) as err:
                    S.device_flow(FakeTab(self.srv), HOST, "alice", S.DEFAULT_SCOPES)
                self.assertIn("nothing was kept", str(err.exception))
                self.assertNotIn(self.srv.token, str(err.exception) + self.calls())
                self.assertEqual(self.stored(), [], "a keychain entry was left")
                if text is None:
                    self.assertFalse(os.path.exists(p))
                else:
                    with open(p) as f:
                        self.assertEqual(f.read(), text)
                left = [n for n in os.listdir(self.cfg) if n != "hosts.yml"]
                self.assertEqual(left, [], "a copy was left beside hosts.yml")

    def old_entry(self, name):
        os.makedirs(os.path.join(self.gh, "keychain"), exist_ok=True)
        with open(os.path.join(self.gh, "keychain", name), "w") as f:
            f.write("older")
        return os.path.join(self.gh, "keychain", name)

    def test_a_keychain_entry_from_another_config_is_never_written_over(self):
        for name in (HOST + "__alice", HOST + "__", HOST + "__zed"):
            with self.subTest(entry=name):
                self.no_account("")
                p, tab = self.old_entry(name), FakeTab(self.srv)
                with self.assertRaisesRegex(S.StepError, "from another gh config or an old login; nothing was saved"):
                    S.device_flow(tab, HOST, "alice", S.DEFAULT_SCOPES)
                self.assertEqual(tab.typed, [], "a sign-in started")
                with self.assertRaisesRegex(S.StepError, "nothing was saved"):
                    S.store_token(HOST, "alice", self.srv.token)
                self.assertNotRegex(self.calls(), "auth login|delete-generic-password")
                with open(p) as f:
                    self.assertEqual(f.read(), "older")
                os.remove(p)

    def test_a_linux_keyring_entry_from_another_config_is_never_written_over(self):
        for name in (HOST + "__alice", HOST + "__"):
            with self.subTest(entry=name), mock.patch.object(S, "has_keychain", return_value=False):
                self.no_account("")
                self.knows("alice")
                p = self.old_entry(name)
                with self.assertRaisesRegex(S.StepError, "nothing was saved"):
                    S.store_token(HOST, "alice", self.srv.token)
                self.assertNotIn("auth login", self.calls())
                with open(p) as f:
                    self.assertEqual(f.read(), "older")
                os.remove(p)

    def test_a_keychain_that_does_not_answer_is_not_an_empty_one(self):
        self.no_account("")
        with mock.patch.dict(os.environ, FAKE_SECURITY_MUTE="36"), \
                self.assertRaisesRegex(S.StepError, "the keychain did not answer"):
            S.store_token(HOST, "alice", self.srv.token)
        self.assertNotIn("auth login", self.calls())

    def test_what_a_failed_first_save_leaves_is_named_first(self):
        self.no_account("")
        self.knows("alice")
        with mock.patch.dict(os.environ, FAKE_GH_LOGIN_HALF="1", FAKE_SECURITY_KEEPS="1"), \
                self.assertRaises(S.StepError) as err:
            S.store_token(HOST, "alice", self.srv.token)
        self.assertRegex(str(err.exception), "^remove by hand: keychain gh:github.com; ")
        self.assertNotIn("nothing was kept", str(err.exception))

    def test_a_linux_keyring_entry_that_stays_is_not_called_nothing(self):
        self.no_account("")
        self.knows("alice")
        with mock.patch.dict(os.environ, FAKE_GH_LOGIN_HALF="keyring"), \
                mock.patch.object(S, "has_keychain", return_value=False), self.assertRaises(S.StepError) as err:
            S.store_token(HOST, "alice", self.srv.token)
        self.assertRegex(str(err.exception), "^remove by hand: keyring gh:github.com; ")
        self.assertNotIn(self.srv.token, str(err.exception) + self.calls())

    def test_a_first_save_under_another_spelling_leaves_nothing(self):
        self.no_account("")
        tab = FakeTab(self.srv, login="Alice")
        with self.assertRaisesRegex(S.StepError, "GitHub spells this login alice, not Alice; correct the owner"):
            S.device_flow(tab, HOST, "Alice", S.DEFAULT_SCOPES)
        self.assertNotIn("auth login", self.calls())
        with self.assertRaisesRegex(S.StepError, "nothing was kept"):
            S.store_token(HOST, "Alice", self.srv.token)
        self.assertEqual(self.stored(), [])

    def test_a_host_in_capitals_is_the_host_gh_knows(self):
        self.assertFalse(S.names.no_account(S.gh_bin(), S.clean_env(), "GitHub.com"), "bob is active there")
        seen = []
        with mock.patch.object(S, "a_confirm", side_effect=lambda o: seen.append(o.host) or {"ok": True}):
            self.main_result("confirm", "--owner=alice", "--host=GHE.Example.com")
        self.assertEqual(seen, ["ghe.example.com"])
        with self.assertRaises(S.StepError):
            S.store_token("GitHub.com", "alice", self.srv.token)
        self.assertEqual(self.active(), "bob")

    def test_the_undo_keeps_what_another_process_saved_meanwhile(self):
        p = self.no_account(self.OTHER)
        mine = "%s:\n    users:\n        alice:\n    user: alice\n" % HOST
        new = "new.example.com:\n    user: eve\n"
        with open(p, "w") as f:
            f.write(self.OTHER + mine + new)
        S.undo_hosts(HOST, p, (self.OTHER.encode(), 0o600))
        with open(p) as f:
            self.assertEqual(f.read(), self.OTHER + new)
        with open(p, "w") as f:
            f.write(mine + new)
        S.undo_hosts(HOST, p, (None, 0o600))
        with open(p) as f:
            self.assertEqual(f.read(), new)
        with open(p, "w") as f:
            f.write(new + self.OTHER[:30])  # a half write cut the other host's lines
        S.undo_hosts(HOST, p, (self.OTHER.encode(), 0o600))
        with open(p) as f:
            self.assertEqual(f.read(), self.OTHER + new)
        os.remove(p)  # the whole file is gone
        S.undo_hosts(HOST, p, (self.OTHER.encode(), 0o600))
        with open(p) as f:
            self.assertEqual(f.read(), self.OTHER)

    def test_a_save_that_hangs_is_a_plain_failure(self):
        self.no_account("")
        real = subprocess.run

        def run(argv, **kw):
            if "login" in argv:
                raise subprocess.TimeoutExpired(argv, 60)
            return real(argv, **kw)
        with mock.patch.object(S.subprocess, "run", side_effect=run), \
                self.assertRaisesRegex(S.StepError, "did not finish"):
            S.store_token(HOST, "alice", self.srv.token)

    # ------------------------------------------------------------ names, hosts and scopes (#1179)

    GOOD_LOGINS = ("alice", "mona-cat_octo", "octo_admin", "a", "9lives", "legacy-", "a--b", "A" * 39)
    BAD_LOGINS = ("", "-alice", "_alice", "a b", "a/b", "../x", "a\"b", "a'b", "a\nb", "alice\n", "\nalice", "a\tb",
                  "a;b", "$(id)", "`id`", "a\\b", "a@b", "a.b", "a:b", "a%b", "\u00e4lice", "alice\x00", "A" * 40)

    def main_result(self, *argv, **env):
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdout", new_callable=io.StringIO) as so, \
                mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit):
            S.main(list(argv))
        return json.loads(so.getvalue().splitlines()[-1])

    def test_every_real_login_passes_and_every_unsafe_form_is_refused(self):
        for action in ("whoami", "confirm", "mint"):
            seen = []
            with mock.patch.object(S, "a_" + action, side_effect=lambda o: seen.append(o.owner) or {"ok": True}):
                for name in self.GOOD_LOGINS:
                    self.assertTrue(self.main_result(action, "--owner=" + name).get("ok"), (action, name))
                self.assertEqual(seen, list(self.GOOD_LOGINS))
                for name in self.BAD_LOGINS:
                    r = self.main_result(action, "--owner=" + name)
                    self.assertEqual((r["ok"], r["reason"]), (False, "--owner is not a GitHub login"), (action, name))
                    if "\x00" not in name and name:  # the way the kit hands it over
                        r = self.main_result(action, FLEET_AUTH_STEP_OWNER=name)
                        self.assertFalse(r["ok"], (action, name))
                self.assertEqual(seen, list(self.GOOD_LOGINS), "a refused name reached the step")

    def test_a_login_with_an_underscore_is_stored_for_a_non_active_account(self):
        self.srv.token_login = "mona-cat_octo"
        r = S.device_flow(FakeTab(self.srv, login="mona-cat_octo"), HOST, "mona-cat_octo", S.DEFAULT_SCOPES)
        self.assertTrue(r["ok"], r)
        self.assertEqual((self.active(), self.held("mona-cat_octo")), ("bob", self.srv.token))
        self.assertFalse(S.ensure_user_in_hosts(HOST, "mona-cat_octo"))

    def test_a_quoted_name_in_hosts_yml_is_not_added_twice(self):
        with open(os.path.join(self.cfg, "hosts.yml"), "w") as f:
            f.write('github.com:\n    users:\n        "123":\n    user: "123"\n')  # how gh writes a login of digits
        self.assertFalse(S.ensure_user_in_hosts(HOST, "123"))

    def test_an_unsafe_host_is_refused(self):
        for h in ('github.com" -a "x', "github.com\n", "a/b", "-x", "a b", "github.com;id", "a\"b", "a:b", "ghe.example.com:8443"):
            r = self.main_result("confirm", "--owner=alice", "--host=" + h)
            self.assertFalse(r["ok"], h)
            self.assertIn("--host", r["reason"], h)
        with mock.patch.object(S, "a_confirm", side_effect=lambda o: {"ok": True, "login": o.host}):
            self.assertEqual(self.main_result("confirm", "--owner=alice", "--host=ghe.example.com")["login"],
                             "ghe.example.com")

    def test_an_odd_or_empty_scopes_list_is_refused_without_repeating_it(self):
        secret = "ghp_" + "Zz9" * 12
        for s in ("", " , ", "repo;id", "repo\ngist", "--repo", "repo $(id)", "repo 'gist'", "REPO", "repo:", ":repo",
                  "a/b", "repo " + secret, "x" * 41, " ".join("s%d" % i for i in range(60))):
            with mock.patch.object(S, "a_confirm", side_effect=AssertionError("the step ran")):
                r = self.main_result("confirm", "--owner=alice", "--scopes=" + s)
            self.assertFalse(r["ok"], s)
            self.assertIn("--scopes", r["reason"], s)
            self.assertNotIn(secret, r["reason"])

    def test_the_scopes_restore_was_asked_for_win_over_the_configured_ones(self):
        got = []
        with mock.patch.object(S, "a_confirm", side_effect=lambda o: got.append(o.scopes) or {"ok": True}):
            self.main_result("confirm", "--owner=alice", "--scopes=repo", FLEET_AUTH_STEP_SCOPES="repo delete_repo")
            self.main_result("confirm", "--owner=alice", "--scopes=repo,gist")
            self.main_result("confirm", "--owner=alice")
        self.assertEqual(got, ["repo delete_repo", "repo gist", S.DEFAULT_SCOPES])

    def test_a_list_gh_would_not_save_is_refused_before_the_sign_in(self):
        for owner, hosts in (("bob", True), ("alice", False)):  # the active account; the first account
            with self.subTest(owner=owner):
                if not hosts:
                    self.no_account("")
                tab = FakeTab(self.srv, login=owner)
                with self.assertRaisesRegex(S.StepError, "gh only saves a token that has repo and read:org.*read:org"):
                    S.device_flow(tab, HOST, owner, "repo delete_repo")
                self.assertEqual(tab.typed, [])

    def test_a_token_with_other_rights_than_asked_is_named(self):
        self.srv.granted = "repo,gist,read:public_key,read:gpg_key"
        r = S.device_flow(FakeTab(self.srv), HOST, "alice", "repo delete_repo")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["warn"], "the token has other rights than asked: it lacks delete_repo; it also has gist")
        self.srv.approved, self.srv.granted = False, "repo,admin:org,read:public_key,read:gpg_key"  # normalized
        r = S.device_flow(FakeTab(self.srv), HOST, "alice", "repo public_repo admin:org read:org")
        self.assertNotIn("warn", r)

    def test_page_signed_in_as_another_account_types_no_code(self):
        tab = FakeTab(self.srv, login="mallory")
        with self.assertRaisesRegex(S.StepError, "signed in as mallory, not alice"):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertEqual(tab.typed, [])
        self.assertEqual(self.srv.polls, 0)

    def test_device_account_picker_continues_only_as_the_owner(self):
        tab = FakeTab(self.srv, device_kind="select-account")
        r = S.device_flow(tab, HOST, "alice", "repo")
        self.assertTrue(r["ok"], r)
        self.assertEqual(tab.clicked[0], "continue as alice")
        self.assertEqual(self.held("alice"), self.srv.token)

    def test_device_account_picker_on_another_account_picks_nothing(self):
        for who in ("mallory", "alice2", "alic"):
            tab = FakeTab(self.srv, device_kind="select-account")
            tab.picker_who = who
            with self.assertRaisesRegex(S.StepError, "picker is signed in as %s, not alice; not picking" % who):
                S.device_flow(tab, HOST, "alice", "repo")
            self.assertEqual((tab.clicked, tab.typed), ([], []))
        self.assertEqual(self.srv.polls, 0)
        self.assertEqual(self.held("alice"), "")

    def test_an_unknown_page_puts_its_reason_and_text_in_the_error(self):
        self.short_page_wait()
        tab = FakeTab(self.srv)
        tab.after_code = "failure"
        with self.assertRaisesRegex(S.StepError, r"page /login/device/failure\?reason=not_found, unknown\): "
                                                 r"\"Uh oh, we couldn't find anything Please make sure you entered"):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertEqual(self.held("alice"), "")

    def test_authorize_waits_for_github_to_enable_the_button(self):
        tab = FakeTab(self.srv)
        tab.authorize_disabled = 3
        r = S.device_flow(tab, HOST, "alice", "repo")
        self.assertTrue(r["ok"], r)
        self.assertEqual(tab.authorize_disabled, 0)
        self.assertEqual(self.held("alice"), self.srv.token)

    def test_authorize_escalates_wait_then_hover_then_lifecycle_and_clicks_once_enabled(self):
        self.short_page_wait()
        for rung, before in (("hover", []), ("lifecycle", ["Input.dispatchMouseEvent"])):
            tab = FakeTab(self.srv)
            tab.enable_on = rung
            r = S.device_flow(tab, HOST, "alice", "repo")
            self.assertTrue(r["ok"], r)
            moves = [m for m in tab.cdp if m in ("Input.dispatchMouseEvent", "Page.setWebLifecycleState")]
            # the hover rung moves the mouse once; the click itself is a move + press + release after the last rung
            want = (["Input.dispatchMouseEvent"] if rung == "hover" else
                    ["Input.dispatchMouseEvent", "Page.setWebLifecycleState"])
            self.assertEqual(moves[:len(want)], want, rung)
            self.assertEqual(tab.clicked[-1], "authorize github")

    def test_an_authorize_button_that_never_enables_is_never_clicked(self):
        self.short_page_wait()
        tab = FakeTab(self.srv)
        tab.enable_on = "never"
        with self.assertRaisesRegex(S.StepError, r"no enabled Authorize button .*tried wait, hover, lifecycle-active"):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertNotIn("authorize github", tab.clicked)
        self.assertEqual(self.srv.polls, 0)

    def fake_fleet(self):
        f = os.path.join(self.st, "fleet")
        with open(f, "w") as fh:
            fh.write('#!/bin/sh\necho "$@" >> "%s.log"\n' % f)
        os.chmod(f, 0o755)
        os.environ["FLEET_AUTH_FLEET"] = f
        return f + ".log"

    def test_confirm_access_without_the_mobile_flag_presses_nothing(self):
        flog = self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.sudo_after_authorize = True
        with self.assertRaisesRegex(S.StepError, r"confirm access .*nothing pressed.*FLEET_AUTH_GITHOST_MOBILE=1"):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertEqual(tab.pushes, 0)
        self.assertNotIn("use github mobile", tab.clicked)
        self.assertFalse(os.path.exists(flog))
        self.assertEqual(self.srv.polls, 0)

    def test_confirm_access_with_the_mobile_flag_sends_one_push_and_shows_the_number(self):
        flog = self.fake_fleet()
        os.environ["FLEET_AUTH_GITHOST_MOBILE"] = "1"
        tab = FakeTab(self.srv)
        tab.sudo_after_authorize = True
        r = S.device_flow(tab, HOST, "alice", "repo")
        self.assertTrue(r["ok"], r)
        self.assertEqual(tab.pushes, 1)
        with open(flog) as fh:
            self.assertEqual(fh.read().splitlines(), ["auth number 42"])  # once, though the page showed it twice

    def test_a_denied_mobile_push_fails_the_step(self):
        self.fake_fleet()
        os.environ["FLEET_AUTH_GITHOST_MOBILE"] = "1"
        tab = FakeTab(self.srv)
        tab.sudo_after_authorize, tab.mobile = True, "deny"
        with self.assertRaisesRegex(S.StepError, "denied or expired"):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertEqual(tab.pushes, 1)
        self.assertEqual(self.srv.polls, 0)

    def test_no_enabled_authorize_button_names_the_buttons_it_saw(self):
        self.short_page_wait()
        tab = FakeTab(self.srv)
        tab.authorize_label = "Grant access"
        with self.assertRaisesRegex(S.StepError, r"no enabled Authorize button .* \(buttons: Cancel, Grant access; tried "):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertEqual(self.srv.polls, 0)
        self.assertEqual(self.held("alice"), "")

    def test_trace_writes_one_line_per_page_without_the_code(self):
        out = os.path.join(tempfile.mkdtemp(), "trace.jsonl")
        os.environ["FLEET_AUTH_GITHOST_TRACE"] = out
        try:
            tab = FakeTab(self.srv, device_kind="select-account")
            self.assertTrue(S.device_flow(tab, HOST, "alice", "repo")["ok"])
        finally:
            os.environ.pop("FLEET_AUTH_GITHOST_TRACE", None)
        rows = [json.loads(l) for l in open(out)]
        self.assertEqual([r["kind"] for r in rows if not r["note"]], ["select-account", "device-code", "authorize", "done"])
        self.assertTrue(any(r["note"].startswith("clicking authorize") for r in rows))
        self.assertNotIn(USER_CODE.replace("-", ""), open(out).read().replace("-", ""))
        self.assertNotIn(self.srv.token, open(out).read())

    def test_sudo_page_fails_confirm_without_a_password_filler(self):
        tab = FakeTab(self.srv, device_kind="sudo")
        with self.assertRaisesRegex(S.StepError, "confirm the password"):
            S.device_flow(tab, HOST, "alice", "repo")
        self.assertEqual(tab.typed, [])

    def test_token_that_answers_as_someone_else_is_discarded_unstored(self):
        self.srv.token_login = "mallory"
        with self.assertRaisesRegex(S.StepError, "answers as mallory, not alice; discarded"):
            S.device_flow(FakeTab(self.srv), HOST, "alice", "repo")
        self.assertEqual(self.held("alice"), "")
        self.assertNotIn("security", self.calls())

    # ------------------------------------------------------------ the fresh-profile sign-in

    def opts(self, **kw):
        return types.SimpleNamespace(**dict(dict(host=HOST, owner="alice", name="github-alice"), **kw))

    def test_sign_in_uses_the_named_injector_entry_then_totp(self):
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab)
        S.sign_in(tab, inj, self.opts())
        self.assertEqual([c[0] for c in inj.calls], ["login", "fill_totp"])
        for _, a in inj.calls:
            self.assertEqual((a["tabId"], a["domain"], a["name"]), ("T1", HOST, "github-alice"))
        self.assertEqual(tab.clicked, ["verify"])

    def test_a_new_tabs_blank_page_is_never_read_as_signed_out(self):
        tab = FakeTab(self.srv)
        tab.goto("https://github.com/")
        tab.stale = [{"path": "blank", "login": "", "kind": "unknown", "blank": True}] * 3
        s = S.wait_until(tab, lambda s: True)
        self.assertEqual(s["login"], "alice")

    def test_whoami_never_reads_a_page_still_loading_as_signed_out(self):
        # #621: the state read caught the page loading (its user-login meta not written yet) and a second read then
        # saw readyState complete, so whoami answered "not signed in" for a signed-in browser.
        tab = FakeTab(self.srv)
        tab.goto("https://github.com/")
        tab.stale = [{"path": "/", "login": "", "kind": "unknown", "ready": False}]
        with mock.patch.object(S, "Tab", return_value=tab):
            r = S.a_whoami(types.SimpleNamespace(cdp="http://b", host=HOST))
        self.assertEqual(r, {"login": "alice"})

    def test_a_page_still_up_after_a_click_is_not_read_as_the_next_one(self):
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab)
        S.sign_in(tab, inj, self.opts())  # FakeTab shows the otp page twice more after Verify
        self.assertEqual([c[0] for c in inj.calls], ["login", "fill_totp"], "fill_totp ran twice on a stale page")

    def test_sign_in_without_a_totp_seed_fails_with_the_reason(self):
        tab = FakeTab(self.srv)
        with self.assertRaisesRegex(S.StepError, "fill_totp on github-alice: no_totp_seed .is the TOTP seed stored"):
            S.sign_in(tab, FakeInjector(tab, fail="fill_totp"), self.opts())

    # ------------------------------------------------------------ #146: GitHub Mobile at login when there is no seed

    def short_page_wait(self):
        """For a test whose path runs one page wait out against FakeTab, which never changes on its own (an
        Authorize button that never enables, a failure page, the page after a GitHub Mobile approval): 1 s, not 3 s."""
        os.environ["FLEET_AUTH_GITHOST_WAIT"] = "1"

    def mint_sign_in(self, tab, inj):
        """What a_mint does: the entry's metadata once, then the sign-in."""
        S.sign_in(tab, inj, self.opts(), has_totp=S.entry_has_totp(inj, self.opts()))

    def test_no_seed_signs_in_with_github_mobile_and_shows_the_number_once(self):
        self.short_page_wait()
        flog = self.fake_fleet()
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab, fail="fill_totp", has_totp=False)
        self.mint_sign_in(tab, inj)
        self.assertEqual([c[0] for c in inj.calls], ["list_credentials", "login"], "fill_totp ran without a seed")
        self.assertEqual(tab.pushes, 1)
        self.assertEqual(tab.clicked, ["use github mobile"])
        with open(flog) as fh:
            self.assertEqual(fh.read().splitlines(), ["auth number 42"])  # once, though the page showed it twice
        self.assertNotIn("password", json.dumps([c[1] for c in inj.calls if c[0] == "list_credentials"]))

    def test_no_seed_on_the_passkey_page_switches_to_github_mobile(self):
        self.short_page_wait()
        flog = self.fake_fleet()
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab, login_lands="webauthn", has_totp=False)
        self.mint_sign_in(tab, inj)
        self.assertEqual((tab.pushes, tab.clicked), (1, ["use github mobile"]))
        with open(flog) as fh:
            self.assertEqual(fh.read().splitlines(), ["auth number 42"])

    def test_no_seed_on_githubs_own_mobile_page_presses_nothing_and_sends_no_second_push(self):
        self.short_page_wait()
        flog = self.fake_fleet()
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab, login_lands="mobile", has_totp=False)
        self.mint_sign_in(tab, inj)
        self.assertEqual((tab.pushes, tab.clicked), (1, []))
        with open(flog) as fh:
            self.assertEqual(fh.read().splitlines(), ["auth number 42"])

    def test_no_seed_then_a_passkey_nudge_is_still_skipped(self):
        self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.after_otp = "nudge"
        self.mint_sign_in(tab, FakeInjector(tab, has_totp=False))
        self.assertEqual(tab.clicked, ["use github mobile", "ask me later"])

    def test_seed_present_keeps_login_then_fill_totp(self):
        flog = self.fake_fleet()
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab, has_totp=True)
        self.mint_sign_in(tab, inj)
        self.assertEqual([c[0] for c in inj.calls], ["list_credentials", "login", "fill_totp"])
        self.assertEqual((tab.pushes, tab.clicked), (0, ["verify"]))
        self.assertFalse(os.path.exists(flog))

    def test_seed_present_on_githubs_mobile_page_goes_to_the_code_page(self):
        tab = FakeTab(self.srv)
        inj = FakeInjector(tab, login_lands="mobile", has_totp=True)
        self.mint_sign_in(tab, inj)
        self.assertEqual([c[0] for c in inj.calls], ["list_credentials", "login", "fill_totp"])

    def test_an_injector_that_does_not_report_has_totp_keeps_the_totp_path(self):
        class Old(FakeInjector):
            def tool(self, name, args):
                return {"credentials": [{"username": "alice"}]} if name == "list_credentials" else super().tool(name, args)
        tab = FakeTab(self.srv)
        self.assertTrue(S.entry_has_totp(Old(tab), self.opts()))
        self.assertFalse(S.entry_has_totp(FakeInjector(tab, has_totp=False), self.opts()))

    def test_mobile_timeout_at_login_fails_naming_auth_fix_without_the_number(self):
        self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.mobile = "never"
        with mock.patch.object(S, "mobile_wait_secs", return_value=2):
            with self.assertRaises(S.StepError) as cm:
                self.mint_sign_in(tab, FakeInjector(tab, has_totp=False))
        msg = str(cm.exception)
        self.assertRegex(msg, r"no GitHub Mobile approval within 2s; AUTH-FIX: store a TOTP seed for injector entry "
                              r"github-alice .*FLEET_AUTH_GITHOST_MOBILE_WAIT")
        self.assertNotIn("42", msg)
        self.assertEqual(tab.pushes, 1)

    def test_mobile_denied_at_login_fails_naming_auth_fix(self):
        self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.mobile = "deny"
        with self.assertRaisesRegex(S.StepError, r"denied or expired \(page /\S* said 'Authentication request was "
                                                 r"denied ##'\); AUTH-FIX: store a TOTP seed"):
            self.mint_sign_in(tab, FakeInjector(tab, has_totp=False))
        self.assertEqual(tab.pushes, 1)

    # ------------------------------------------------------------ #250: trace the failing page; DECIDE hears in time

    def traced_mint(self, tab):
        out = os.path.join(self.st, "trace.jsonl")
        os.environ["FLEET_AUTH_GITHOST_TRACE"] = out
        err = io.StringIO()
        try:
            with mock.patch.object(sys, "stderr", err), \
                    mock.patch.object(S.time, "strftime", return_value="2026-12-01T15:31:31"), \
                    mock.patch.object(S, "mobile_wait_secs", return_value=2):
                with self.assertRaises(S.StepError) as cm:
                    self.mint_sign_in(tab, FakeInjector(tab, has_totp=False))
        finally:
            os.environ.pop("FLEET_AUTH_GITHOST_TRACE", None)
        with open(out) as fh:
            rows = [json.loads(line) for line in fh]
        return rows, str(cm.exception), err.getvalue()

    def test_a_denied_push_traces_the_page_and_the_phrase_without_the_number(self):
        self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.mobile = "deny"
        rows, msg, err = self.traced_mint(tab)
        last = rows[-1]
        self.assertEqual(last["note"], "github mobile failed: Authentication request was denied ##")
        self.assertEqual(last["kind"], "mobile-denied")
        self.assertIn("page mobile-denied", last["text"])  # the failing page's own text is in the row
        for text in (json.dumps(rows), msg, err):
            self.assertNotRegex(text, r"\b42\b")

    def test_no_approval_in_time_traces_the_last_page(self):
        self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.mobile = "never"
        rows, msg, err = self.traced_mint(tab)
        self.assertEqual(rows[-1]["note"], "github mobile no approval in time")
        self.assertEqual(rows[-1]["kind"], "mobile")
        for text in (json.dumps(rows), msg, err):
            self.assertNotRegex(text, r"\b42\b")

    def fake_fleet_env(self):
        f = os.path.join(self.st, "fleet")
        with open(f, "w") as fh:
            fh.write('#!/bin/sh\necho "grace=$FLEET_NATIVE_GRACE" >> "%s.log"\n'
                     'echo "WAKE-DECIDE before you start: SendMessage to=\\"DECIDE\\" with exactly this text, now: x" >&2\n'
                     % f)
        os.chmod(f, 0o755)
        os.environ["FLEET_AUTH_FLEET"] = f
        return f + ".log"

    def test_the_guard_catches_a_test_that_drops_the_screen_stubs(self):
        # #317: the module's guard must be able to fail. Drop the stubs as a careless test would: the step falls
        # through to whatever tmux and osascript PATH has, which here are the spies tearDownModule checks.
        # Never reach the real binaries from here, whatever loaded this test: the spies must be what PATH finds.
        for b in ("tmux", "osascript"):
            self.assertEqual(shutil.which(b), os.path.join(SCREEN, "spy", b), "module fixtures did not run")
        before = spy_calls()
        for k in NO_SCREEN:
            os.environ.pop(k, None)
        try:
            S.announce_number("7")
            calls = spy_calls()[len(before):]
            self.assertTrue(any(c.startswith("tmux display-message -c spy-client") and "pick 7" in c for c in calls),
                            calls)
            self.assertTrue(any(c.startswith("osascript ") for c in calls), calls)
        finally:  # this test's own reach is expected: put back what other tests left, for tearDownModule
            with open(SPY_LOG, "w") as f:
                f.write("".join(c + "\n" for c in before))

    def test_every_test_env_points_the_screen_at_the_stubs(self):
        for k, v in NO_SCREEN.items():
            self.assertEqual((os.environ.get(k), self.env.get(k)), (v, v))
        self.assertEqual(shutil.which("tmux"), os.path.join(SCREEN, "spy", "tmux"))
        self.assertEqual(shutil.which("osascript"), os.path.join(SCREEN, "spy", "osascript"))

    def test_the_number_heads_up_gets_a_short_native_grace(self):
        flog = self.fake_fleet_env()
        os.environ["FLEET_NATIVE_GRACE"] = "120"  # the mesh default a desk may carry; the step overrides it
        try:
            S.show_number("42")
            os.environ["FLEET_AUTH_GITHOST_NUMBER_GRACE"] = "25"
            S.show_number("42")
            os.environ["FLEET_AUTH_GITHOST_NUMBER_GRACE"] = "junk"
            S.show_number("42")
        finally:
            for k in ("FLEET_NATIVE_GRACE", "FLEET_AUTH_GITHOST_NUMBER_GRACE"):
                os.environ.pop(k, None)
        with open(flog) as fh:
            self.assertEqual(fh.read().splitlines(), ["grace=10", "grace=25", "grace=10"])
        self.assertNotIn("FLEET_NATIVE_GRACE", os.environ)  # only the child gets it

    def test_the_wake_decide_line_reaches_stderr_before_the_step_ends(self):
        # A background caller watches the step's output: the line must be written while the push is still open,
        # not buffered until the step exits. Run the real script as a child and read the line during the wait.
        self.fake_fleet_env()
        r, w = os.pipe()
        code = ("import time, importlib.machinery as M, importlib.util as U; "
                "l = M.SourceFileLoader('s', %r); m = U.module_from_spec(U.spec_from_loader('s', l)); "
                "l.exec_module(m); m.show_number('42'); time.sleep(30)") % BIN
        p = subprocess.Popen([sys.executable, "-c", code], stderr=w, stdout=subprocess.DEVNULL, env=os.environ.copy())
        os.close(w)
        try:
            buf, end = b"", time.time() + 20
            while b"WAKE-DECIDE" not in buf and time.time() < end:
                chunk = os.read(r, 4096)
                if not chunk:
                    break
                buf += chunk
            self.assertIn(b"WAKE-DECIDE", buf)
            self.assertIsNone(p.poll())  # still running: the line came out mid-step
        finally:
            p.kill()
            p.wait()
            os.close(r)

    def test_the_number_is_shown_by_the_step_itself_within_5s_with_every_pipe_buffered(self):
        # #266: the step runs in the background, stdout and stderr on pipes, its output through a block-buffering
        # filter (sed with no -l), and a `fleet auth number` that buffers until exit. The number must still reach a
        # tmux client and a notification within 5s, from the step, while the push is open.
        d = tempfile.mkdtemp(dir=self.st)
        tlog, nlog = os.path.join(d, "tmux.log"), os.path.join(d, "notify.log")
        tmux, osa, fleet = (os.path.join(d, n) for n in ("tmux", "osascript", "fleet"))
        with open(tmux, "w") as fh:
            fh.write('#!/bin/sh\ncase "$*" in *list-clients*) echo client0;; *) echo "$*" >> "%s";; esac\n' % tlog)
        with open(osa, "w") as fh:
            fh.write('#!/bin/sh\necho "$*" >> "%s"\n' % nlog)
        with open(fleet, "w") as fh:  # buffers its only line until it exits, as a Python print into a pipe does
            fh.write('#!/bin/sh\nsleep 8\necho "MATCH THIS NUMBER 42"\n')
        for f in (tmux, osa, fleet):
            os.chmod(f, 0o755)
        env = dict(os.environ, FLEET_AUTH_TMUX=tmux, FLEET_AUTH_OSASCRIPT=osa, FLEET_AUTH_FLEET=fleet)
        code = ("import time, importlib.machinery as M, importlib.util as U; "
                "l = M.SourceFileLoader('s', %r); m = U.module_from_spec(U.spec_from_loader('s', l)); "
                "l.exec_module(m); m.show_number('42')") % BIN
        p = subprocess.Popen("%s -c %s 2>&1 | sed 's/x/y/' > %s" % (
            shlex.quote(sys.executable), shlex.quote(code), shlex.quote(os.path.join(d, "out"))),
            shell=True, env=env)
        try:
            end, seen = time.time() + 5, False
            while time.time() < end and not seen:
                try:
                    seen = "42" in open(tlog).read() and "42" in open(nlog).read()
                except OSError:
                    pass
                time.sleep(0.1)
            self.assertTrue(seen, "the number was not on a tmux client and a notification within 5s")
            self.assertIsNone(p.poll())  # the step is still inside the push window
            with open(tlog) as fh:
                self.assertIn("display-message -c client0", fh.read())
        finally:
            subprocess.run(["pkill", "-f", fleet])
            p.wait(timeout=30)

    def test_the_timeout_error_names_githubs_own_60s_window(self):
        self.fake_fleet()
        tab = FakeTab(self.srv)
        tab.mobile = "never"
        with mock.patch.object(S, "mobile_wait_secs", return_value=2):
            with self.assertRaisesRegex(S.StepError, r"about 60s, whatever FLEET_AUTH_GITHOST_MOBILE_WAIT says"):
                self.mint_sign_in(tab, FakeInjector(tab, has_totp=False))

    def test_the_mobile_number_never_reaches_the_trace_or_the_log(self):
        self.short_page_wait()
        self.fake_fleet()
        out = os.path.join(self.st, "trace.jsonl")
        os.environ["FLEET_AUTH_GITHOST_TRACE"] = out
        err = io.StringIO()
        try:
            tab = FakeTab(self.srv)
            with mock.patch.object(sys, "stderr", err), \
                    mock.patch.object(S.time, "strftime", return_value="2026-12-01T15:42:42"):
                self.mint_sign_in(tab, FakeInjector(tab, has_totp=False))
        finally:
            os.environ.pop("FLEET_AUTH_GITHOST_TRACE", None)
        with open(out) as fh:
            rows = [json.loads(line) for line in fh]
        # The clock is pinned to :42 so a stray match on the row's own timestamp fails every run, not 1 in 30.
        # Check the stamp is only a stamp, then look for the number everywhere else in the row.
        for row in rows:
            self.assertRegex(row.pop("at"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        text = json.dumps(rows)
        self.assertIn("mobile", text)  # the page was traced
        self.assertNotRegex(text, r"\b42\b")
        self.assertNotRegex(err.getvalue(), r"\b42\b")

    def test_sign_in_skips_a_passkey_nudge(self):
        tab = FakeTab(self.srv)
        tab.after_otp = "nudge"
        S.sign_in(tab, FakeInjector(tab), self.opts())
        self.assertEqual(tab.clicked, ["verify", "ask me later"])

    def test_sign_in_as_the_wrong_account_fails(self):
        tab = FakeTab(self.srv, login="mallory")
        with self.assertRaisesRegex(S.StepError, "signed in as mallory, not alice"):
            S.sign_in(tab, FakeInjector(tab), self.opts())

    def test_injector_client_speaks_mcp_stdio_to_the_fresh_browser_without_gh_tokens(self):
        log = os.path.join(self.st, "inj.log")
        os.environ.update(FAKE_INJ_LOG=log, GH_TOKEN="ghp_shouldnotleak")
        inj = S.Injector([os.path.join(FIX, "fake_injector_mcp")], "http://127.0.0.1:9555")
        try:
            r = inj.tool("login", {"tabId": "T9", "domain": HOST, "name": "github-alice", "submit": True})
        finally:
            inj.close()
        self.assertEqual(r, {"filled": True})
        with open(log) as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual(rows, [{"tool": "login", "args": {"tabId": "T9", "domain": HOST, "name": "github-alice",
                                                            "submit": True},
                                 "cdp": "http://127.0.0.1:9555", "ghToken": False}])

    # ------------------------------------------------------------ the command line

    def run_bin(self, *args, **extra):
        env = dict(self.env, **extra)
        p = subprocess.run([sys.executable, BIN] + list(args), env=env, capture_output=True, text=True, timeout=60)
        last = [ln for ln in p.stdout.splitlines() if ln.strip()][-1]
        return p.returncode, json.loads(last), p.stdout + p.stderr

    def test_check_resolves_the_fresh_profile_mint_and_runs_nothing(self):
        inj = os.path.join(FIX, "fake_injector_mcp")
        rc, r, out = self.run_bin("check", "--owner", "alice", "--fresh-profile", "--name", "github-alice",
                                  "--injector-mcp", inj, FLEET_AUTH_FRESH_BROWSER=os.path.join(FIX, "fake_step"),
                                  FAKE_INJ_LOG=os.path.join(self.st, "inj.log"))
        self.assertEqual(rc, 0, out)
        self.assertTrue(r["ok"], r)
        self.assertEqual((r["injector"], r["entry"]), (inj, "github-alice"))
        self.assertFalse(os.path.exists(os.path.join(self.st, "inj.log")), "check started the injector")

    def test_check_probe_entry_reads_metadata_and_flags_a_missing_seed_or_entry(self):
        inj, log = os.path.join(FIX, "fake_injector_mcp"), os.path.join(self.st, "inj.log")
        base = ("check", "--owner", "alice", "--fresh-profile", "--injector-mcp", inj, "--probe-entry")
        kw = dict(FLEET_AUTH_FRESH_BROWSER=os.path.join(FIX, "fake_step"), FAKE_INJ_LOG=log,
                  FAKE_INJ_ENTRIES="github-alice=alice,github-bob=bob:totp,github-eve=mallory:totp")
        rc, r, out = self.run_bin(*base, "--name", "github-alice", **kw)
        self.assertEqual((rc, r["ok"], r["entryFound"], r["hasTotp"]), (0, True, True, False), out)
        self.assertIn("no TOTP seed", r["warn"])
        rc, r, out = self.run_bin(*base[:2], "bob", *base[3:], "--name", "github-bob", **kw)
        self.assertEqual((rc, r["ok"], r["hasTotp"]), (0, True, True), out)
        self.assertNotIn("warn", r)
        rc, r, out = self.run_bin(*base, "--name", "github-nope", **kw)
        self.assertEqual((rc, r["ok"], r["entryFound"]), (1, False, False), out)
        rc, r, out = self.run_bin(*base, "--name", "github-eve", **kw)
        self.assertEqual((rc, r["ok"]), (1, False), out)
        self.assertIn("signs in as mallory", r["reason"])
        calls = [json.loads(x) for x in open(log)]
        self.assertEqual({c["tool"] for c in calls}, {"list_credentials"}, "the probe called a filling tool")
        self.assertTrue(all(c["cdp"] == "http://127.0.0.1:1" for c in calls))

    def test_check_without_an_injector_command_is_not_ok(self):
        rc, r, out = self.run_bin("check", "--owner", "alice", "--fresh-profile", "--name", "github-alice",
                                  FLEET_AUTH_FRESH_BROWSER=os.path.join(FIX, "fake_step"))
        self.assertEqual(rc, 1, out)
        self.assertIn("no injector command", r["reason"])

    def test_mint_refuses_a_non_login_owner_and_a_non_fresh_profile(self):
        rc, r, _ = self.run_bin("mint", "--owner", "../x", "--fresh-profile")
        self.assertEqual((rc, r["ok"]), (1, False))
        self.assertIn("not a GitHub login", r["reason"])
        rc, r, _ = self.run_bin("mint", "--owner", "alice")
        self.assertEqual((rc, r["ok"]), (1, False))
        self.assertIn("fresh profile only", r["reason"])

    def test_whoami_without_a_cdp_browser_reports_no_login(self):
        rc, r, out = self.run_bin("whoami", "--owner", "alice", "--cdp", "http://127.0.0.1:9")
        self.assertEqual(rc, 1, out)
        self.assertFalse(r.get("login"))
        self.assertIn("reason", r)


REAL_HOST = "github.localhost"  # gh talks plain http to it, so a loopback proxy can answer for GitHub


def real_gh():
    """The gh package's own binary, never a wrapper earlier on PATH."""
    dirs = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/home/linuxbrew/.linuxbrew/bin")
    return next((p for p in (os.path.join(d, "gh") for d in dirs) if os.access(p, os.X_OK)), "")


class RealGhAPI(http.server.BaseHTTPRequestHandler):
    """What `gh auth login --with-token` and `gh auth status` ask of a host: the scopes header and the login."""
    login, scopes = "", ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.dumps({"login": self.login, "data": {"viewer": {"login": self.login}}}).encode()
        self.send_response(200)
        self.send_header("X-Oauth-Scopes", self.scopes)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


class RealGhFirstAccountCase(unittest.TestCase):
    """store_token with the real gh on a config dir of its own (#1179). gh never reaches a keychain here: on macOS it runs
    in a sandbox that may not start /usr/bin/security (the case is skipped when that can't be shown to hold), elsewhere
    with no D-Bus, so it falls back to plain text in hosts.yml. The step's own keychain tool is the fake one."""

    TOK = "gho_" + "GHJKLMNPQR" * 3 + "STVWXZ"

    def setUp(self):
        gh = real_gh()
        if not gh:
            self.skipTest("no gh installed")
        self.d = tempfile.mkdtemp(prefix="ghreal.")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.cfg = os.path.join(self.d, "cfg")
        for n in ("cfg", "fake/tokens", "fake/active"):
            os.makedirs(os.path.join(self.d, n))
        self.log = os.path.join(self.d, "argv.log")
        box = []
        if sys.platform == "darwin":
            box = ["/usr/bin/sandbox-exec", "-p",
                   '(version 1)(allow default)(deny process-exec (literal "/usr/bin/security"))']
            p = subprocess.run(box + ["/usr/bin/security", "help"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               universal_newlines=True)
            if p.returncode != 71 or "not permitted" not in p.stderr:
                self.skipTest("the sandbox does not keep gh from the keychain here")
        wrap = os.path.join(self.d, "gh")
        with open(wrap, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> %s\nexec %s "$@"\n' % (
                shlex.quote(self.log), " ".join(shlex.quote(x) for x in box + [gh])))
        os.chmod(wrap, 0o755)
        self.api = type("API", (RealGhAPI,), {"login": "mona_octo", "scopes": "repo, read:org"})
        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), self.api)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        env = dict(NO_SCREEN, PATH="/usr/bin:/bin", HOME=self.d, GH_CONFIG_DIR=self.cfg, FLEET_AUTH_GH=wrap,
                   FLEET_AUTH_SECURITY=os.path.join(FIX, "fake_security"), FAKE_GH_DIR=os.path.join(self.d, "fake"),
                   HTTP_PROXY="http://127.0.0.1:%d" % srv.server_address[1], NO_PROXY="", GH_NO_UPDATE_NOTIFIER="1",
                   DBUS_SESSION_BUS_ADDRESS="unix:path=" + os.path.join(self.d, "no-bus"))
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.hosts = os.path.join(self.cfg, "hosts.yml")

    def write_hosts(self, text):
        with open(self.hosts, "w") as f:
            f.write(text)
        os.chmod(self.hosts, 0o600)

    OTHER = ("example.com:\n    users:\n        zed:\n            oauth_token: other\n    git_protocol: https\n"
             "    oauth_token: other\n    user: zed\n")

    def test_the_first_token_is_saved_read_back_and_active(self):
        for text in (None, "", "{}\n", self.OTHER):
            with self.subTest(hosts=text):
                if os.path.exists(self.hosts):
                    os.remove(self.hosts)
                if text is not None:
                    self.write_hosts(text)
                S.store_token(REAL_HOST, "mona_octo", self.TOK)
                self.assertEqual(S.gh_token(REAL_HOST, "mona_octo"), self.TOK)
                self.assertEqual(S.gh_active(REAL_HOST), "mona_octo")
                self.assertEqual(os.stat(self.hosts).st_mode & 0o777, 0o600)
                if text == self.OTHER:
                    self.assertEqual(S.gh_token("example.com", "zed"), "other")
        with open(self.log) as f:
            self.assertNotIn(self.TOK, f.read(), "the token reached argv")

    def test_with_an_account_there_the_active_one_never_moves(self):
        S.store_token(REAL_HOST, "mona_octo", self.TOK)
        newer = self.TOK[:-1] + "G"
        S.store_token(REAL_HOST, "mona_octo", newer)  # the active account's own token is replaced
        self.assertEqual((S.gh_active(REAL_HOST), S.gh_token(REAL_HOST, "mona_octo")), ("mona_octo", newer))
        self.api.login = "octo_admin"  # another one goes through the keychain (the fake), which this gh can't read
        with self.assertRaisesRegex(S.StepError, "does not return the new token"):
            S.store_token(REAL_HOST, "octo_admin", self.TOK)
        with open(self.hosts) as f:
            self.assertIn("octo_admin:", f.read())
        self.api.login = "mona_octo"
        self.assertEqual((S.gh_active(REAL_HOST), S.gh_token(REAL_HOST, "mona_octo")), ("mona_octo", newer))
        with open(self.log) as f:
            self.assertEqual(f.read().count("auth login"), 2)

    def test_a_token_gh_refuses_leaves_the_config_as_it_was(self):
        self.api.scopes = "repo"
        for text in (None, "", self.OTHER):
            with self.subTest(hosts=text):
                if os.path.exists(self.hosts):
                    os.remove(self.hosts)
                if text is not None:
                    self.write_hosts(text)
                with self.assertRaisesRegex(S.StepError, "nothing was kept"):
                    S.store_token(REAL_HOST, "mona_octo", self.TOK)
                if text is None:
                    self.assertFalse(os.path.exists(self.hosts))
                else:
                    with open(self.hosts) as f:
                        self.assertEqual(f.read(), text)

    def test_a_save_that_ends_as_someone_else_is_taken_out_again(self):
        self.api.login = "mallory"  # gh saves the token under the login it answers as
        with self.assertRaisesRegex(S.StepError, "does not name mona_octo.*nothing was kept"):
            S.store_token(REAL_HOST, "mona_octo", self.TOK)
        self.assertFalse(os.path.exists(self.hosts))

    def test_a_config_gh_cannot_read_is_not_an_empty_one(self):
        for text in ("github.localhost:\n  - [\n", "github.localhost:\n    git_protocol: ssh\n"):
            with self.subTest(hosts=text):
                self.write_hosts(text)
                with self.assertRaisesRegex(S.StepError, "could not say which accounts|has accounts on .* but no active"):
                    S.store_token(REAL_HOST, "mona_octo", self.TOK)
                with open(self.hosts) as f:
                    self.assertEqual(f.read(), text)


class FakeWS:
    """A CDP socket: records every call; `answers` maps a method to a result, or to an exception to raise."""

    def __init__(self, url, log, answers):
        self.url, self.log, self.answers = url, log, answers

    def call(self, method, params=None):
        self.log.append((self.url, method, params))
        a = self.answers.get(method, {})
        if isinstance(a, BaseException):
            raise a
        return a

    def close(self):
        self.log.append((self.url, "close", None))


class TabCase(unittest.TestCase):
    """Tab (#116): a hidden target over the browser socket (a background tab from /json/new is one Vivaldi
    hibernates, and it never answers), a viewport on it (clicks land nowhere at 0x0), /json/new only as the fallback."""

    def setUp(self):
        self.log, self.http, self.answers = [], [], {"Target.createTarget": {"targetId": "H1"}}

        def cdp_http(base, path, method="GET"):
            self.http.append((method, path))
            if path == "/json/version":
                return {"webSocketDebuggerUrl": "ws://b/browser"}
            if path.startswith("/json/new"):
                return {"id": "N1"}
            if path == "/json/list":
                return [{"id": i, "webSocketDebuggerUrl": "ws://b/page/" + i} for i in ("H1", "N1")]
            return None

        p1 = mock.patch.object(S, "cdp_http", cdp_http)
        p2 = mock.patch.object(S, "WS", lambda url: FakeWS(url, self.log, self.answers))
        p1.start(), p2.start()
        self.addCleanup(p1.stop), self.addCleanup(p2.stop)

    def calls(self, url):
        return [(m, p) for u, m, p in self.log if u == url]

    def test_hidden_target_with_viewport_closed_over_the_browser_socket(self):
        tab = S.Tab("http://b", "https://github.com/")
        self.assertEqual(tab.id, "H1")
        made = self.calls("ws://b/browser")[0]
        self.assertEqual(made, ("Target.createTarget", {"url": "https://github.com/", "background": True,
                                                        "hidden": True}))
        self.assertFalse([p for m, p in self.http if p.startswith("/json/new")])
        self.assertEqual([c[0] for c in self.calls("ws://b/page/H1")[:2]],
                         ["Emulation.setDeviceMetricsOverride", "Emulation.setFocusEmulationEnabled"])
        self.assertEqual(self.calls("ws://b/page/H1")[1][1], {"enabled": True})
        tab.close()
        self.assertIn(("Target.closeTarget", {"targetId": "H1"}), self.calls("ws://b/browser"))
        self.assertEqual(self.calls("ws://b/browser")[-1][0], "close")
        self.assertFalse([p for m, p in self.http if p.startswith("/json/close")])

    def test_falls_back_to_json_new_when_hidden_targets_are_refused(self):
        self.answers["Target.createTarget"] = OSError("Target.createTarget: hidden not supported")
        tab = S.Tab("http://b", "about:blank")
        self.assertEqual(tab.id, "N1")
        self.assertNotIn("Emulation.setDeviceMetricsOverride", [m for m, _ in self.calls("ws://b/page/N1")])
        tab.close()
        self.assertIn(("GET", "/json/close/N1"), self.http)

    def test_a_page_that_does_not_answer_is_not_resent(self):
        tab = S.Tab("http://b", "https://github.com/")
        self.answers["Runtime.evaluate"] = S.socket.timeout("timed out")
        with self.assertRaises(OSError):
            tab.js("/*fleet:ready*/1")
        self.assertEqual([m for m, _ in self.calls("ws://b/page/H1")].count("Runtime.evaluate"), 1)
        self.assertEqual(self.http.count(("GET", "/json/list")), 1)  # no reconnect
        tab.close()


def mac_app(name, root="/Applications"):
    """A stubbed app binary path; joined so no live-browser path literal sits in a test (test_isolation_guard)."""
    return os.path.join(root, name + ".app", "Contents", "MacOS", name)


HELIUM, VIVALDI, CHROMIUM, CHROME = (mac_app(n) for n in ("Helium", "Vivaldi", "Chromium", "Google Chrome"))
OPT_VIVALDI = mac_app("Vivaldi", "/opt/browsers")
LOWER_CHROME = CHROME.lower()  # the default macOS disk is case-insensitive: this path opens the same app
ON_PATH = {"chromium": "/usr/bin/chromium", "google-chrome": "/usr/bin/google-chrome",
           "google-chrome-stable": "/usr/bin/google-chrome-stable", "vivaldi": "/usr/bin/vivaldi"}


class FindBrowserCase(unittest.TestCase):
    """find_browser (#815): --browser, then FLEET_AUTH_FRESH_BROWSER, then the app CDP_BROWSER_APP names (an app name
    or a full path), then Helium and Vivaldi, then Chromium, and never Google Chrome. Every path is stubbed: no
    browser is looked up on the real disk or started."""

    def pick(self, present, explicit="", **env):
        """find_browser with only `present` (paths, and PATH names from ON_PATH) installed and only `env` set."""
        present = set(present)
        isfile = lambda p: p in present or p in {ON_PATH.get(n) for n in present}  # noqa: E731
        which = lambda c, *a, **k: ON_PATH[c] if c in present and c in ON_PATH else None  # noqa: E731
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(S.os.path, "isfile", side_effect=isfile), \
                mock.patch.object(S.os, "access", side_effect=lambda p, m: isfile(p)), \
                mock.patch.object(S.shutil, "which", side_effect=which):
            return S.find_browser(explicit)

    EVERY = (HELIUM, CHROME, CHROMIUM, VIVALDI, "chromium", "google-chrome")

    def test_cdp_browser_app_vivaldi_wins_over_helium_with_every_browser_present(self):
        self.assertEqual(self.pick(self.EVERY, CDP_BROWSER_APP="Vivaldi"), VIVALDI)

    def test_cdp_browser_app_as_a_full_path_resolves(self):
        self.assertEqual(self.pick(self.EVERY + (OPT_VIVALDI,), CDP_BROWSER_APP=OPT_VIVALDI), OPT_VIVALDI)

    def test_cdp_browser_app_as_an_app_bundle_path_resolves_to_its_binary(self):
        self.assertEqual(self.pick(self.EVERY + (OPT_VIVALDI,), CDP_BROWSER_APP="/opt/browsers/Vivaldi.app"),
                         OPT_VIVALDI)

    def test_cdp_browser_app_as_a_name_on_path_resolves(self):
        self.assertEqual(self.pick(("chromium", "vivaldi"), CDP_BROWSER_APP="vivaldi"), "/usr/bin/vivaldi")

    def test_fresh_browser_env_wins_over_cdp_browser_app(self):
        self.assertEqual(self.pick(self.EVERY, CDP_BROWSER_APP="Vivaldi", FLEET_AUTH_FRESH_BROWSER=CHROMIUM),
                         CHROMIUM)

    def test_browser_flag_wins_over_both(self):
        self.assertEqual(self.pick(self.EVERY, HELIUM, CDP_BROWSER_APP="Vivaldi",
                                   FLEET_AUTH_FRESH_BROWSER=CHROMIUM), HELIUM)

    def test_a_missing_cdp_browser_app_falls_through_to_the_list(self):
        self.assertEqual(self.pick(self.EVERY, CDP_BROWSER_APP="Brave Browser"), HELIUM)

    def test_default_order_is_helium_then_vivaldi_then_chromium(self):
        self.assertEqual(self.pick(self.EVERY), HELIUM)
        self.assertEqual(self.pick((CHROME, CHROMIUM, VIVALDI, "chromium")), VIVALDI)
        self.assertEqual(self.pick((CHROME, CHROMIUM, "chromium", "google-chrome")), CHROMIUM)
        self.assertEqual(self.pick(("google-chrome", "chromium")), "/usr/bin/chromium")

    def test_google_chrome_is_never_chosen_from_any_source(self):
        chrome_only = (CHROME, "google-chrome", "google-chrome-stable")
        self.assertEqual(self.pick(chrome_only), "")
        self.assertEqual(self.pick(chrome_only, CDP_BROWSER_APP="Google Chrome"), "")
        self.assertEqual(self.pick(chrome_only, FLEET_AUTH_FRESH_BROWSER=CHROME), "")
        self.assertEqual(self.pick(chrome_only, CHROME), "")
        self.assertEqual(self.pick(chrome_only, "google-chrome-stable"), "")
        # any case, as macOS's case-insensitive disk opens it, and a symlink to Chrome under another name
        self.assertEqual(self.pick((LOWER_CHROME,), CDP_BROWSER_APP=LOWER_CHROME), "")
        self.assertEqual(self.pick(("/usr/local/bin/browser",), "/usr/local/bin/browser"), "/usr/local/bin/browser")
        with mock.patch.object(S.os.path, "realpath", side_effect=lambda p: "/opt/google/chrome/chrome"):
            self.assertEqual(self.pick(("/usr/local/bin/browser",), "/usr/local/bin/browser"), "")
        # a Chrome named anywhere is passed over for the next browser, not used
        self.assertEqual(self.pick(chrome_only + (VIVALDI,), CHROME, CDP_BROWSER_APP="Google Chrome"), VIVALDI)

    def test_a_chrome_only_box_gets_an_error_naming_the_settings(self):
        o = S.argparse.Namespace(fresh_profile=True, name="github-alice", browser="", headed=False,
                                 injector_mcp="inj", owner="alice", host="github.com", probe_entry=False)
        with mock.patch.object(S, "find_browser", return_value=""), \
                mock.patch.object(S, "injector_argv", return_value=["inj"]), \
                mock.patch.object(S, "gh_bin", return_value=sys.executable):
            with self.assertRaises(S.StepError) as cm:
                S.a_mint(o)
            res = S.a_check(o)
        for msg in (str(cm.exception), res["reason"]):
            for setting in ("--browser", "FLEET_AUTH_FRESH_BROWSER", "CDP_BROWSER_APP", "Google Chrome"):
                self.assertIn(setting, msg)
        self.assertFalse(res["ok"])

    def test_help_names_the_order(self):
        doc = " ".join(S.__doc__.split())
        self.assertIn("CDP_BROWSER_APP", doc)
        self.assertIn("never Google Chrome", doc)


# What an extension sees of a request from 127.0.0.1, recorded inside its own background page: path, tabId, type.
RECORDER_JS = r"""(() => {
  self.__fleetSeen = [];
  chrome.webRequest.onBeforeRequest.addListener(d => {
    if (d.url.startsWith('http://127.0.0.1:')) self.__fleetSeen.push([new URL(d.url).pathname, d.tabId, d.type]);
  }, {urls: ['<all_urls>']});
  return 'on';
})()"""


class FreshProfileBlockerCase(unittest.TestCase):
    """The one case here that starts a real browser (#636): a headless FreshBrowser on its own throwaway profile, fed
    pages from 127.0.0.1 only. Helium ships uBlock Origin as a component; in a fresh profile it holds every request
    whose tabId is a real tab while its lists load, then reloads those tabs, which lost #635's Authorize click. mint
    drives its fresh profile right after start, and is safe because its Tab is a hidden target: an extension sees its
    requests with tabId -1, which uBO never holds or reloads. A visible /json/new tab is the control: the recorder
    must see it with a real tab id, or the check could not fail."""

    def test_the_built_in_blocker_sees_the_steps_tab_as_no_tab(self):
        binary = S.find_browser(os.environ.get("FLEET_TEST_BROWSER") or "")
        if not binary:
            self.skipTest("no Chromium-family browser (FLEET_TEST_BROWSER)")
        try:
            br = S.FreshBrowser(binary)
        except S.StepError as ex:  # e.g. a Linux Chromium that cannot start its sandbox; the step has no relaunch
            self.skipTest("the test browser did not start: %s" % ex)
        self.addCleanup(br.close)
        bg, end = None, time.time() + 10
        while not bg and time.time() < end:
            bg = next((t for t in S.cdp_http(br.base, "/json/list") if t.get("type") == "background_page"
                       and t.get("url", "").startswith("chrome-extension://")), None)
            if not bg:
                time.sleep(0.1)
        if not bg:
            self.skipTest("%s starts no extension background page: no built-in blocker" % os.path.basename(binary))

        class Page(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = b"1;" if self.path.endswith(".js") else b"<html><head><script src=/s.js></script></head></html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), Page)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        web = "http://127.0.0.1:%d" % srv.server_address[1]
        ws = S.WS(bg["webSocketDebuggerUrl"])
        self.addCleanup(ws.close)

        def ev(expr):
            return ws.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})["result"].get("value")
        if ev(RECORDER_JS) != "on":
            self.skipTest("%s's extension page has no webRequest: no blocker to check" % os.path.basename(binary))
        tab = S.Tab(br.base, "about:blank")  # what a_mint makes, then sign_in's first navigation
        self.addCleanup(tab.close)
        tab.goto(web + "/login")
        S.cdp_http(br.base, "/json/new?" + web + "/control", "PUT")
        want = {"/login", "/control"}
        end, seen = time.time() + 20, []
        while time.time() < end:
            seen = ev("self.__fleetSeen") or []
            if want <= {p for p, _, kind in seen if kind == "main_frame"}:
                break
            time.sleep(0.1)
        frames = {p: tab_id for p, tab_id, kind in seen if kind == "main_frame"}
        self.assertTrue(want <= set(frames), seen)
        self.assertGreaterEqual(frames["/control"], 0, seen)  # the control: a real tab has a real id
        self.assertEqual(frames["/login"], -1, seen)  # the step's tab is no tab, so the blocker leaves it alone


if __name__ == "__main__":
    unittest.main()
