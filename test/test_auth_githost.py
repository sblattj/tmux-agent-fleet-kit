"""Tests for the git-host token flow (#77, lib/fleet_auth_githost.py via bin/fleet-auth): restore steps 1 to 4, the
renew watch, the doctor, the auth log rows, and that no token is ever printed, logged or stored by the kit.

Every run uses a temp FLEET_STATE, a private tmux socket, a fake gh (test/fixtures/githost/fake_gh), a fake GitHub API
on 127.0.0.1 (FLEET_AUTH_GIT_API) and fake browser / injector steps (fake_step). Tokens are sentinels shaped like PATs.
The calling lane's FLEET_* and GH_* vars are dropped, and FLEET_ROLE is set per call, so the live fleet and the real gh
store are never touched."""
import datetime
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "test"), os.path.join(ROOT, "lib")]
import loopback_httpd  # noqa: E402

FA = os.path.join(ROOT, "bin", "fleet-auth")
FIX = os.path.join(ROOT, "test", "fixtures", "githost")
STEP = os.path.join(FIX, "fake_step")
HOST = "github.com"


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


def rj(p, default=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def wj(p, v):
    with open(p, "w") as f:
        json.dump(v, f)


def utc_in(days):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days)).strftime(
        "%Y-%m-%d %H:%M:%S UTC")


def token_windows(t, n=5):
    """Every n-char run of token t, so a partial mask (prefix + all but the last few, or any middle slice) is caught.
    Skips runs that are only lowercase letters or one repeated char: the sentinels embed the owner's login and pad
    with x, and those runs occur legitimately in output."""
    out = set()
    for i in range(len(t) - n + 1):
        w = t[i:i + n]
        if w.isalpha() and w.islower() or len(set(w)) == 1:
            continue
        out.add(w)
    return out


class TokenWindowCase(unittest.TestCase):
    def test_old_shell_mask_is_caught_and_a_4_char_prefix_is_not(self):
        t = "ghp_aliceQ7r8S9t0U1v2W3x4Y5z6A7b8C9d0xxx"
        old = t[:-6] + "******"  # the mask that leaked 34 of 40 chars (#77)
        self.assertTrue(any(w in old for w in token_windows(t)))
        self.assertTrue(any(w in "...%s..." % t[17:23] for w in token_windows(t)))
        self.assertFalse(any(w in "token ghp_****** (40 chars) for alice" for w in token_windows(t)))


class FakeAPI(http.server.BaseHTTPRequestHandler):
    """GET /user: the token in api.json answers with its login (and the expiry header when set); any other token
    is a 401; a file named `down` makes every call a 503."""
    gh_dir = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        d = self.server.gh_dir
        if os.path.exists(os.path.join(d, "down")):
            self.send_response(503)
            self.end_headers()
            return
        auth = self.headers.get("Authorization") or ""
        tok = auth.split(" ", 1)[1] if " " in auth else ""
        m = rj(os.path.join(d, "api.json"), {})
        path, _, query = self.path.partition("?")
        routes = rj(os.path.join(d, "routes.json"), {})
        fail = rj(os.path.join(d, "fail_paths.json"), {}).get(path)  # {path: code}: that list answers code
        if fail:
            self.send_response(fail)
            self.end_headers()
            return
        scopes = (m.get(tok) or {}).get("scopes")  # None: a token that names no scopes and may read every list
        need = {"/user/keys": "public_key", "/user/gpg_keys": "gpg_key"}.get(path)
        if tok in m and scopes is not None and need and not any(x.endswith(":" + need) for x in scopes):
            self.send_response(404)  # as GitHub answers a list the token's scopes don't cover
            self.send_header("X-OAuth-Scopes", ", ".join(scopes))
            self.send_header("X-Accepted-OAuth-Scopes", "admin:%s, read:%s, write:%s" % (need, need, need))
            self.end_headers()
            self.wfile.write(b'{"message":"Not Found"}')
            return
        if tok in m and m[tok]["login"] and path in routes:  # list endpoints for the key checks; one page
            body = routes[path] if "page=1" in query or "page=" not in query else (
                {"total_count": 0, "secrets": []} if isinstance(routes[path], dict) else [])
            self.send_response(200)
            if scopes is not None:
                self.send_header("X-OAuth-Scopes", ", ".join(scopes))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())
            return
        if path != "/user" or tok not in m:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"message":"Bad credentials"}')
            return
        body = json.dumps({"login": m[tok]["login"]}).encode()
        self.send_response(200)
        if m[tok].get("scopes") is not None:
            self.send_header("X-OAuth-Scopes", ", ".join(m[tok]["scopes"]))
        if m[tok].get("expires"):
            self.send_header("github-authentication-token-expiration", m[tok]["expires"])
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


    def do_POST(self):
        """POST /credentials/revoke, as GitHub does it: a PAT dies alone; a gho_/ghu_ token takes its WHOLE grant with
        it (every token sharing its grant, and the SSH and deploy keys made through it). A file revoke_status overrides
        the answer (nothing revoked). Each call is appended to steps.log as `revoke <pat|grant|unknown>`."""
        d = self.server.gh_dir
        n = int(self.headers.get("Content-Length") or 0)
        try:
            creds = json.loads(self.rfile.read(n).decode() or "{}").get("credentials") or []
        except ValueError:
            creds = []
        if self.path != "/credentials/revoke":
            self.send_response(404)
            self.end_headers()
            return
        forced = os.path.join(d, "revoke_status")
        m = rj(os.path.join(d, "api.json"), {})
        for tok in creds:
            kind = "grant" if tok.startswith(("gho_", "ghu_")) else "pat" if tok.startswith("ghp_") else "unknown"
            with open(os.path.join(d, "steps.log"), "a") as f:
                f.write("revoke %s\n" % kind)
            if os.path.exists(forced):
                continue
            grant = (m.get(tok) or {}).get("grant")
            for t in list(m):
                if t == tok or (kind == "grant" and grant and m[t].get("grant") == grant):
                    m.pop(t)
            if kind == "grant":
                r = rj(os.path.join(d, "routes.json"), {})
                for k in list(r):
                    if k == "/user/keys" or (k.startswith("/repos/") and k.endswith("/keys")):
                        r[k] = []
                wj(os.path.join(d, "routes.json"), r)
        wj(os.path.join(d, "api.json"), m)
        code = int(rj(forced, 202))
        self.send_response(code)
        self.end_headers()


class GitHostCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="ghtest.")
        self.gh = os.path.join(self.st, "gh")
        for d in ("tokens", "active"):
            os.makedirs(os.path.join(self.gh, d))
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), FakeAPI)
        self.srv.gh_dir = self.gh
        # shutdown() in tearDown waits up to one poll_interval (0.5 s by default)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "GH_", "GITHUB_")) and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(FLEET_STATE=os.path.join(self.st, "state"), FLEET_TMUX_SOCKET="ghtest-%d" % os.getpid(),
                        FLEET_AUTH_GH=os.path.join(FIX, "fake_gh"), FAKE_GH_DIR=self.gh,
                        FLEET_AUTH_GIT_API="http://127.0.0.1:%d" % self.srv.server_address[1],
                        FLEET_AUTH_SSO_CACHE=os.path.join(self.st, "no-aws-sso"))  # never the host's (#385)
        self.tokens = []
        self.outs = []
        self.active("bob")
        self.token("bob")  # the active account, as on a real Mac

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.st, ignore_errors=True)

    # ------------------------------------------------------------ fixtures

    def active(self, login):
        with open(os.path.join(self.gh, "active", HOST), "w") as f:
            f.write(login)

    def token(self, owner, alive=True, login=None, expires=None, prefix="ghp_", grant=None, scopes=None):
        tok = "%s%s%s" % (prefix, owner, "Q7r8S9t0U1v2W3x4Y5z6A7b8C9d0")[:40]
        tok = (tok + "x" * 40)[:40]
        self.tokens.append(tok)
        with open(os.path.join(self.gh, "tokens", "%s__%s" % (HOST, owner)), "w") as f:
            f.write(tok)
        p = os.path.join(self.gh, "api.json")
        m = rj(p, {})
        if alive:
            m[tok] = {"login": login or owner, "expires": expires, "grant": grant, "scopes": scopes}
        else:
            m.pop(tok, None)
        wj(p, m)
        return tok

    def routes(self, deploy_title="HOMEBREW_DEPLOY_KEY 2026-11-29", secret="HOMEBREW_DEPLOY_KEY"):
        """alice owns repo alice/tool holding Actions secret <secret>, one SSH key, one GPG key, one deploy key."""
        r = {"/user/keys": [{"id": 11, "title": "laptop", "key": "ssh-ed25519 AAAAPUBLICONLY"}],
             "/user/gpg_keys": [{"id": 22, "key_id": "ABCDEF0123456789"}],
             "/user/repos": [{"full_name": "alice/tool"}, {"full_name": "alice/site"}],
             "/repos/alice/tool/actions/secrets": {"total_count": 2, "secrets": [{"name": secret}, {"name": "OTHER"}]},
             "/repos/alice/site/actions/secrets": {"total_count": 0, "secrets": []},
             "/repos/alice/tool/keys": [{"id": 33, "title": deploy_title, "key": "ssh-ed25519 AAAAPUBLICONLY2"}]
             if deploy_title else []}
        wj(os.path.join(self.gh, "routes.json"), r)

    def config(self, *entries):
        os.makedirs(os.path.join(self.st, "state", "auth"), exist_ok=True)
        with open(os.path.join(self.st, "state", "auth", "git-hosts.json"), "w") as f:
            json.dump(list(entries), f)

    def entry(self, owner="alice", browser=False, injector=True, **kw):
        e = {"host": HOST, "owner": owner}
        if browser:
            e["browser"] = [STEP, "browser", "{action}", "{host}", "{owner}"]
        if injector:
            e["injector"] = [STEP, "injector", "{action}", "{host}", "{owner}"]
        if kw.pop("injector_missing", False):
            e["injector"] = ["/nonexistent/fleet-step", "{action}"]
        e.update(kw)
        return e

    def run_fa(self, *args, role="auth", name="AUTH", **extra):
        env = dict(self.env, FLEET_ROLE=role, FLEET_NAME=name)
        env.update(extra)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=60)
        out = p.stdout + p.stderr
        self.outs.append(out)
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    def log(self):
        return read_jsonl(os.path.join(self.st, "state", "auth", "auth-log.jsonl"))

    def rows(self, event):
        return [r for r in self.log() if r.get("event") == event]

    def steps(self):
        p = os.path.join(self.gh, "steps.log")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return f.read().splitlines()

    def gh_calls(self):
        with open(os.path.join(self.gh, "calls.log")) as f:
            return f.read().splitlines()

    def decisions(self):
        return read_jsonl(os.path.join(self.st, "state", "decisions.jsonl"))

    def assert_no_token_anywhere(self):
        """No sentinel or minted token in any output, nor in any file the kit wrote (the fake gh store and the fake
        API map are the sinks and are skipped)."""
        p = os.path.join(self.gh, "minted.log")
        toks = list(self.tokens)
        if os.path.exists(p):
            with open(p) as f:
                toks += f.read().split()
        self.assertTrue(toks)
        blobs = list(self.outs)
        for dp, _, fs in os.walk(os.path.join(self.st, "state")):
            for fn in fs:
                with open(os.path.join(dp, fn), errors="replace") as f:
                    blobs.append(f.read())
        # the kit's and this run's own paths can hold hex (a commit sha in a gate run dir) that a random hex token
        # shares 5 chars with by chance; a leak is a token's chars outside those paths (#832)
        blobs = [b.replace(ROOT, "<kit>").replace(self.st, "<st>") for b in blobs]
        for t in toks:
            for b in blobs:
                self.assertNotIn(t, b)
                for w in token_windows(t):  # a mask may show the 4-char type prefix, nothing more
                    self.assertNotIn(w, b, "output or state holds 5+ chars of a token (a leaky mask?)")

    # ------------------------------------------------------------ restore

    def test_dead_token_restored_by_injector_with_no_human_step(self):
        self.token("alice", alive=False)  # killed: the API answers 401
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--host", HOST, "--owner", "alice")
        self.assertEqual(rc, 0, out)
        self.assertIn("restored via injector", out)
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"OK\s+alice on github.com")
        self.assertEqual(self.steps(), ["injector mint github.com alice"])
        ev = [r["event"] for r in self.log()]
        self.assertIn("started", ev)
        self.assertEqual([r["result"] for r in self.rows("ended")], ["ok"])
        r = self.rows("token-restore")[-1]
        self.assertEqual((r["host"], r["owner"], r["step"], r["result"]), (HOST, "alice", "injector", "ok"))
        self.assertTrue(r["expires"].endswith("Z"))
        self.assertEqual(self.rows("token-check")[0]["result"], "dead")
        self.assertEqual(self.decisions(), [])  # no DECIDE call: no human step
        self.assert_no_token_anywhere()

    def test_cached_token_alive_is_step_one_with_no_sign_in(self):
        self.token("alice")
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice")
        self.assertEqual(rc, 0, out)
        self.assertIn("via cached", out)
        self.assertEqual(self.steps(), [])
        self.assertEqual(self.rows("started"), [])
        self.assertFalse(os.path.exists(os.path.join(self.st, "state", "inbox", "DECIDE.jsonl")))
        self.assertEqual(self.rows("token-restore")[-1]["step"], "cached")
        self.assert_no_token_anywhere()

    def test_browser_signed_in_as_other_account_never_confirms(self):
        self.token("alice", alive=False)
        self.config(self.entry(browser=True))
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_BROWSER_LOGIN="bob")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.steps(), ["browser whoami github.com alice", "injector mint github.com alice"])
        sk = self.rows("token-restore")[0]
        self.assertEqual((sk["step"], sk["result"]), ("browser", "skipped"))
        self.assertIn("signed in as bob", sk["note"])
        self.assertEqual([r["flow"] for r in self.rows("started")], ["password"])  # no browser sign-in began
        self.assert_no_token_anywhere()

    def test_browser_signed_in_as_owner_restores_in_session(self):
        self.token("alice", alive=False)
        self.config(self.entry(browser=True))
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_BROWSER_LOGIN="alice")
        self.assertEqual(rc, 0, out)
        self.assertIn("via browser", out)
        self.assertEqual(self.steps(), ["browser whoami github.com alice", "browser confirm github.com alice"])
        self.assertEqual([r["flow"] for r in self.rows("started")], ["session"])

    def test_unknown_probe_mints_nothing(self):
        self.token("alice")
        open(os.path.join(self.gh, "down"), "w").close()  # 503: a blip, not a dead token
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice")
        self.assertEqual(rc, 2, out)
        self.assertIn("nothing minted", out)
        self.assertEqual(self.steps(), [])
        self.assertEqual(self.rows("started"), [])
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 0, out)  # unknown is flagged, not dead
        self.assertIn("UNKNOWN", out)

    def test_all_steps_fail_opens_one_decide_call(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        for _ in range(2):
            rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_STEP_MODE="fail")
            self.assertEqual(rc, 1, out)
            self.assertIn("DECIDE call Q", out)
        ds = self.decisions()
        self.assertEqual(len(ds), 1, ds)
        self.assertIn("alice on github.com", ds[0]["question"])
        self.assertEqual([r["result"] for r in self.rows("ended")], ["failed", "failed"])
        self.assertEqual([r["step"] for r in self.rows("token-restore")], ["injector", "decide"] * 2)
        self.assert_no_token_anywhere()

    def test_step_that_moves_the_active_account_fails_and_kit_never_switches(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_STEP_MODE="switch")
        self.assertEqual(rc, 1, out)
        r = [x for x in self.rows("token-restore") if x["step"] == "injector"][0]
        self.assertEqual(r["result"], "failed")
        self.assertIn("moved the active gh account", r["note"])
        self.assertIn("AUTH sends ROUTE an AUTH-FIX", r["note"])
        self.assertNotIn("auth switch", r["note"])  # AUTH never runs it, so the error never asks for it (Q1499)
        self.assertNotIn("auth switch", out)
        self.assertFalse(any(c.startswith("auth switch") for c in self.gh_calls()))
        self.assertFalse(any("--show-token" in c for c in self.gh_calls()))

    def test_gh_without_status_json_still_sees_the_active_account_move(self):
        """gh 2.72 has no `auth status --json`: the kit reads the plain text, so the guard is not blind there."""
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_STEP_MODE="switch", FAKE_GH_NO_JSON="1")
        self.assertEqual(rc, 1, out)
        r = [x for x in self.rows("token-restore") if x["step"] == "injector"][0]
        self.assertIn("moved the active gh account on github.com from bob to alice", r["note"])
        self.assertTrue(any(c == "auth status" for c in self.gh_calls()), "the plain-text fallback never ran")
        self.assert_no_token_anywhere()

    def test_dry_run_on_gh_without_status_json_lists_the_account(self):
        self.token("alice")
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", "--dry-run", FAKE_GH_NO_JSON="1")
        self.assertIn("alice is in gh's account list", out)
        rc, out = self.run_fa("restore", "git-host", "--owner", "carol", "--dry-run", FAKE_GH_NO_JSON="1")
        self.assertIn("carol is not in gh's account list", out)

    def test_step_that_prints_the_token_is_discarded(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_STEP_MODE="leak")
        self.assertEqual(rc, 1, out)
        r = [x for x in self.rows("token-restore") if x["step"] == "injector"][0]
        self.assertIn("looked like a secret", r["note"])
        self.assert_no_token_anywhere()

    def test_step_that_prints_a_gh_oauth_shaped_token_is_discarded(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_STEP_MODE="leak", FAKE_LEAK_PREFIX="gho_")
        self.assertEqual(rc, 1, out)
        r = [x for x in self.rows("token-restore") if x["step"] == "injector"][0]
        self.assertIn("looked like a secret", r["note"])
        self.assert_no_token_anywhere()

    def test_step_that_says_ok_but_wrote_nothing_fails_the_probe(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", FAKE_STEP_MODE="noverify")
        self.assertEqual(rc, 1, out)
        r = [x for x in self.rows("token-restore") if x["step"] == "injector"][0]
        self.assertIn("GET /user is dead", r["note"])

    def test_only_auth_or_the_human_restores(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", role="worker", name="W1")
        self.assertEqual(rc, 1, out)
        self.assertIn("only AUTH runs sign-ins", out)
        self.assertEqual(self.steps(), [])
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", role="", name="")
        self.assertEqual(rc, 0, out)

    def test_dry_run_resolves_every_step_and_runs_none_from_any_role(self):
        self.token("alice", alive=False)
        self.config(self.entry(browser=True, injector=True))
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", "--dry-run", role="worker", name="W1")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK alice on github.com: every step resolved", out)
        for step in ("cached", "browser", "injector", "decide"):
            self.assertRegex(out, r"(?m)^%s\s+resolved " % step)
        self.assertIn("mint: %s injector mint github.com alice" % STEP, out)
        self.assertIn("confirm: %s browser confirm github.com alice" % STEP, out)
        self.assertEqual(self.steps(), [], "a dry run ran a step")
        self.assertEqual(self.log(), [], "a dry run wrote an auth-log row")
        self.assertEqual(self.decisions(), [])
        self.assertFalse([c for c in self.gh_calls() if c.startswith("auth token")], "a dry run read a token")
        self.assert_no_token_anywhere()

    def test_dry_run_of_an_unconfigured_owner_says_so_and_fails(self):
        self.config(self.entry())
        rc, out = self.run_fa("restore", "git-host", "--owner", "carol", "--dry-run", role="worker", name="W1")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"(?m)^browser\s+not configured ")
        self.assertRegex(out, r"(?m)^injector\s+not configured ")
        self.assertIn("FAIL carol on github.com: not every step resolved", out)
        self.assertEqual(self.log(), [])

    def test_dry_run_flags_a_step_whose_command_is_missing(self):
        self.config(self.entry(browser=True, injector=False, injector_missing=True))
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice", "--dry-run")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"(?m)^injector\s+missing\s+/nonexistent/fleet-step not found")
        self.assertRegex(out, r"(?m)^browser\s+resolved ")

    # ------------------------------------------------------------ renew watch

    def test_token_near_expiry_renewed_by_watch_before_it_fails(self):
        self.token("alice", expires=utc_in(1))  # works today, lapses tomorrow
        self.token("carol", expires=utc_in(20))  # far from its window
        self.config(self.entry(renewDays=3), self.entry("carol"))
        before = rj(os.path.join(self.gh, "api.json"))
        rc, out = self.run_fa("renew")
        self.assertEqual(rc, 0, out)
        self.assertIn("github.com/alice", out)
        self.assertIn("renewed via injector", out)
        self.assertEqual(self.steps(), ["injector mint github.com alice"])  # carol untouched
        r = self.rows("token-renew")[-1]
        self.assertEqual((r["owner"], r["step"], r["result"]), ("alice", "injector", "ok"))
        st = rj(os.path.join(self.st, "state", "auth", "git-hosts-state.json"))
        # the fake mints 30 days; the old token lapsed in 1. Compare with a date, not "this month, day 99", which
        # fails whenever the renewal lands in the same calendar month (#109)
        self.assertGreater(st["%s/alice" % HOST]["expires"],
                           (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=20))
                           .strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(len(rj(os.path.join(self.gh, "api.json"))), len(before) + 1)
        self.assert_no_token_anywhere()

    def test_renew_that_does_not_move_the_expiry_fails(self):
        self.token("alice", expires=utc_in(1))
        self.config(self.entry())
        rc, out = self.run_fa("renew", FAKE_MINT_DAYS="0.5")
        self.assertEqual(rc, 1, out)
        r = [x for x in self.rows("token-renew") if x["step"] == "injector"][0]
        self.assertIn("expiry did not move", r["note"])

    def test_renew_as_watch_asks_auth_once(self):
        self.token("alice", expires=utc_in(1))
        self.config(self.entry())
        for _ in range(2):
            rc, out = self.run_fa("renew", role="watch", name="WATCH")
            self.assertEqual(rc, 0, out)
        asks = self.rows("requested")
        self.assertEqual(len(asks), 1, asks)
        self.assertIn("git-host token for alice on github.com", asks[0]["what"])
        self.assertIn("ask already open", out)
        self.assertEqual(self.steps(), [])
        self.assertEqual(self.rows("started"), [])

    def test_renew_events_are_watch_event_lines(self):
        self.token("alice", expires=utc_in(1))
        self.token("carol")
        self.config(self.entry(), self.entry("carol"))
        rc, out = self.run_fa("renew", "--events", role="watch", name="WATCH")
        self.assertEqual(rc, 0, out)
        lines = [json.loads(x) for x in out.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1, out)
        self.assertEqual((lines[0]["type"], lines[0]["ref"]), ("auth.token-expiring", "github.com/alice"))
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_watch_contract as C
        ev = dict(lines[0], eid="x", source="auth-tokens", sourceKind="command")
        self.assertEqual(C.validate_event(ev), [])
        self.assertEqual(self.steps(), [])

    def test_no_expiry_is_never_due(self):
        self.token("alice")
        self.config(self.entry())
        rc, out = self.run_fa("renew")
        self.assertEqual(rc, 0, out)
        self.assertIn("expires never: ok", out)
        self.assertEqual(self.steps(), [])

    # ------------------------------------------------------------ doctor

    def test_doctor_flags_dead_and_wrong_account(self):
        self.token("alice", alive=False)
        self.token("dave", login="bob")  # dave's stored token answers as another account
        self.token("carol", expires=utc_in(2))
        self.token("erin", expires=utc_in(40))
        self.config(self.entry(), self.entry("dave"), self.entry("carol"), self.entry("erin"))
        rc, out = self.run_fa("doctor", role="watch", name="WATCH")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"DEAD\s+alice on github.com")
        self.assertRegex(out, r"WRONG-ACCOUNT\s+dave on github.com\s+answers as bob")
        self.assertRegex(out, r"SOON\s+carol on github.com\s+expires \S+ \([12]\.\dd\)")
        self.assertRegex(out, r"OK\s+erin on github.com\s+expires")
        res = {r["owner"]: r["result"] for r in self.rows("token-check")}
        self.assertEqual(res, {"alice": "dead", "dave": "wrong-account", "carol": "alive", "erin": "alive"})
        rc, js = self.run_fa("doctor", "--json")
        self.assertEqual(json.loads(js)["rc"], 1)
        self.assert_no_token_anywhere()

    def test_doctor_healthy_exits_zero_and_missing_exits_one(self):
        self.token("alice")
        self.config(self.entry())
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 0, out)
        self.config(self.entry(), self.entry("frank"))  # gh holds no token for frank
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"MISSING\s+frank on github.com")

    def test_doctor_without_config_uses_gh_accounts_and_flags_failed_login(self):
        self.token("alice")
        self.token("bob", alive=False)
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 1, out)
        self.assertIn("from gh auth status", out)
        self.assertRegex(out, r"OK\s+alice")
        self.assertRegex(out, r"DEAD\s+bob")
        # configured list without bob, but gh itself fails to log bob in: still flagged
        wj(os.path.join(self.gh, "status.json"), {"%s__bob" % HOST: "error"})
        self.config(self.entry())
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 1, out)
        self.assertIn("bob on github.com: gh auth status says error", out)

    # ------------------------------------------------------------ keys a grant revoke takes with it

    def test_doctor_flags_deploy_key_secret_with_no_deploy_key(self):
        self.token("alice")
        self.routes(deploy_title="")  # the deploy key died with a revoked grant; the secret is still there
        self.config(self.entry())
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"NO-DEPLOY-KEY\s+alice/tool: Actions secret HOMEBREW_DEPLOY_KEY has no deploy key")
        self.assertNotIn("OTHER", out)
        self.assertNotIn("alice/site", out)
        r = self.rows("token-keys")[-1]
        self.assertEqual((r["step"], r["result"]), ("doctor", "no-deploy-key"))
        rc, out = self.run_fa("doctor", "--no-keys")
        self.assertEqual(rc, 0, out)

    def test_doctor_matching_deploy_key_is_ok(self):
        self.token("alice")
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 0, out)
        self.assertIn("ok  alice/tool: secret HOMEBREW_DEPLOY_KEY -> deploy key 33", out)
        r = rj(os.path.join(self.gh, "routes.json"))  # the key on another repo the secret pushes to (a tap)
        r["/repos/alice/tool/keys"] = []
        r["/repos/alice/site/keys"] = [{"id": 44, "title": "homebrew deploy key"}]
        wj(os.path.join(self.gh, "routes.json"), r)
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 0, out)
        self.assertIn("-> deploy key alice/site#44", out)
        self.routes(deploy_title="some other key")  # a key that is not the secret's
        rc, out = self.run_fa("doctor")
        self.assertEqual(rc, 1, out)
        self.assertIn("(keys: 33 some other key)", out)

    def test_keys_lists_what_a_grant_revoke_deletes_without_key_material(self):
        self.token("alice")
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice", role="worker", name="W1")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"ssh\s+11\s+laptop")
        self.assertRegex(out, r"gpg\s+22\s+ABCDEF0123456789")
        self.assertRegex(out, r"deploy\s+alice/tool#33\s+HOMEBREW_DEPLOY_KEY 2026-11-29\s+\(secret HOMEBREW_DEPLOY_KEY\)")
        self.assertNotIn("AAAA", out)
        self.token("alice", alive=False)
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice")
        self.assertEqual(rc, 1, out)

    def test_keys_on_an_alive_token_missing_the_key_scopes_names_the_scope_not_a_dead_token(self):
        self.token("alice", scopes=["repo", "read:org", "gist"])  # GET /user 200, GET /user/keys 404
        self.routes()
        r = rj(os.path.join(self.gh, "routes.json"), {})
        for k in [k for k in r if k.startswith("/repos/")]:
            r.pop(k)  # no repo holds a *DEPLOY_KEY* secret, as in the field report
        wj(os.path.join(self.gh, "routes.json"), r)
        self.config(self.entry())
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice")
        self.assertEqual(rc, 1, out)
        self.assertNotIn("does not answer", out)
        self.assertIn("alive but lacks the read:public_key and read:gpg_key scopes", out)
        # alice is not the active gh account (bob is): gh auth refresh would act on bob, so the fix is alice's own step
        self.assertIn("fleet-auth-githost confirm|mint --host %s --owner alice --scopes 'repo read:org gist "
                      "read:public_key read:gpg_key'" % HOST, out)  # what it has, plus what it lacks
        self.assertIn("never runs gh auth switch", out)
        self.assertNotIn("gh auth refresh -h", out)
        self.assertIn("it has: repo, read:org, gist", out)
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice", "--json")
        self.assertEqual(rc, 1, out)
        err = json.loads(out)["error"]
        self.assertEqual(err["result"], "missing-scope")
        self.assertEqual(err["missingScopes"], ["read:public_key", "read:gpg_key"])
        self.assertEqual(err["httpCodes"], {"gpg": 404, "ssh": 404})
        self.assertEqual(self.steps(), [])  # nothing restored, rotated or revoked
        self.assertEqual(self.decisions(), [])
        self.assert_no_token_anywhere()

    def test_keys_with_only_the_gpg_scope_lists_gpg_and_warns_about_ssh(self):
        self.token("alice", scopes=["repo", "read:gpg_key"])
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"gpg\s+22\s+ABCDEF0123456789")
        self.assertIn("WARN alice on %s: ssh keys not listed: the token is alive but lacks the read:public_key scope"
                      % HOST, out)
        self.assertIn("--scopes 'repo read:gpg_key read:public_key'", out)

    def test_keys_scope_fix_for_the_active_account_is_gh_auth_refresh(self):
        self.active("alice")
        self.token("alice", scopes=["repo", "read:org", "gist"])
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice")
        self.assertEqual(rc, 0, out)  # the deploy key list still answers
        self.assertIn("WARN alice on %s: ssh and gpg keys not listed" % HOST, out)
        self.assertIn("gh auth refresh -h %s -s read:public_key,read:gpg_key (AUTH runs it; alice is the active gh "
                      "account" % HOST, out)

    def test_keys_list_that_fails_with_the_scopes_granted_is_unknown_not_a_scope(self):
        self.token("alice", scopes=["repo", "read:public_key", "read:gpg_key"])
        self.routes()
        r = rj(os.path.join(self.gh, "routes.json"), {})
        for k in [k for k in r if k.startswith("/repos/")]:
            r.pop(k)
        wj(os.path.join(self.gh, "routes.json"), r)
        wj(os.path.join(self.gh, "fail_paths.json"), {"/user/keys": 502, "/user/gpg_keys": 502})
        self.config(self.entry())
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice")
        self.assertEqual(rc, 1, out)
        self.assertIn("has the key scopes, but a key list did not answer (gpg HTTP 502, ssh HTTP 502)", out)
        self.assertNotIn("lacks", out)
        self.assertNotIn("does not answer, keys", out)

    def test_keys_on_a_dead_token_still_says_it_does_not_answer(self):
        self.token("alice", alive=False)  # every call a 401
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("keys", "git-host", "--owner", "alice")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL alice on %s: the token does not answer, keys can't be listed" % HOST, out)
        self.assertNotIn("scope", out)

    def test_a_key_kind_the_new_token_cannot_list_is_never_counted_as_lost(self):
        self.token("alice", expires=utc_in(1))
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("renew", FAKE_MINT_SCOPES="repo, read:gpg_key")  # the new token can't list ssh keys
        self.assertEqual(rc, 0, out)
        self.assertEqual([r["result"] for r in self.rows("token-keys")], ["listed"])  # no "lost" row
        self.assertEqual(self.decisions(), [])
        st = rj(os.path.join(self.st, "state", "auth", "git-hosts-state.json"), {})
        self.assertIn("ssh:11", json.dumps(st))  # the unreadable kind keeps its baseline
        self.assertIn("gpg:22", json.dumps(st))

    def test_renew_lists_keys_first_and_flags_keys_the_new_grant_dropped(self):
        self.token("alice", expires=utc_in(1))
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("renew", FAKE_STEP_REVOKE="1")  # the mint revoked the old grant: keys went with it
        self.assertEqual(rc, 0, out)
        ks = self.rows("token-keys")
        self.assertEqual([(r["step"], r["result"]) for r in ks], [("before", "listed"), ("injector", "lost")])
        self.assertIn("also deletes the keys made through it", ks[0]["note"])
        self.assertIn("deploy [alice/tool#33 HOMEBREW_DEPLOY_KEY 2026-11-29]", ks[0]["note"])
        self.assertIn("deploy:alice/tool:33", ks[1]["note"])
        self.assertIn("ssh:11", ks[1]["note"])
        before_ix = [r["id"] for r in self.log()].index(ks[0]["id"])
        started_ix = [r["event"] for r in self.log()].index("started")
        self.assertLess(before_ix, started_ix)  # listed before the sign-in began
        ds = self.decisions()
        self.assertEqual(len(ds), 1, ds)
        self.assertIn("are gone after the token renew", ds[0]["question"])
        self.assertNotIn("AAAA", json.dumps(self.log()))
        self.assert_no_token_anywhere()

    def test_restore_of_dead_token_compares_to_the_last_listing(self):
        self.token("alice")
        self.routes()
        self.config(self.entry())
        self.assertEqual(self.run_fa("doctor")[0], 0)  # the listing that becomes the baseline
        self.token("alice", alive=False)  # grant revoked elsewhere; its keys died with it
        self.routes(deploy_title="")
        rc, out = self.run_fa("restore", "git-host", "--owner", "alice")
        self.assertEqual(rc, 0, out)
        self.assertIn("WARN keys gone since the last listing: deploy:alice/tool:33", out)
        self.assertEqual(len(self.decisions()), 1)

    def test_renew_with_keys_unchanged_opens_nothing(self):
        self.token("alice", expires=utc_in(1))
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("renew")
        self.assertEqual(rc, 0, out)
        self.assertEqual([r["result"] for r in self.rows("token-keys")], ["listed"])
        self.assertEqual(self.decisions(), [])

    # ------------------------------------------------------------ rotate (revoke first, mint after)

    def api_has(self, tok):
        return tok in rj(os.path.join(self.gh, "api.json"), {})

    def test_rotate_oauth_token_never_revokes_it_as_one_token(self):
        old = self.token("alice", prefix="gho_", grant="g1")
        other_mac = self.token("zed", prefix="gho_", grant="g1", login="alice")  # the same grant on a second machine
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("rotate", "git-host", "--owner", "alice")
        self.assertEqual(rc, 3, out)
        self.assertIn("can't be revoked alone (the whole grant goes)", out)
        self.assertIn("nothing revoked or minted", out)
        self.assertEqual(self.steps(), [])  # no credentials/revoke call, no mint
        self.assertTrue(self.api_has(old) and self.api_has(other_mac))
        ds = self.decisions()
        self.assertEqual(len(ds), 1, ds)
        self.assertIn("revokes its WHOLE grant", ds[0]["question"])
        self.assertIn("gh auth refresh --hostname github.com", ds[0]["question"])
        self.assertIn("deploy:alice/tool:33", ds[0]["question"])
        self.assertEqual([r["result"] for r in self.rows("token-rotate")], ["refused"])
        self.assertEqual(self.run_fa("rotate", "git-host", "--owner", "alice")[0], 3)
        self.assertEqual(len(self.decisions()), 1)  # deduped while open
        self.assert_no_token_anywhere()

    def test_rotate_pat_revokes_the_old_token_first_then_mints(self):
        old = self.token("alice")
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("rotate", "git-host", "--owner", "alice")
        self.assertEqual(rc, 0, out)
        self.assertIn("rotated: old token revoked first, new one via injector", out)
        self.assertEqual(self.steps(), ["revoke pat", "injector mint github.com alice"])
        self.assertFalse(self.api_has(old))
        self.assertRegex(self.run_fa("doctor", "--no-keys")[1], r"OK\s+alice on github.com")
        self.assertEqual([(r["step"], r["result"]) for r in self.rows("token-rotate")],
                         [("revoke", "ok"), ("injector", "ok")])
        self.assertEqual(self.decisions(), [])  # a PAT revoke leaves the keys alone
        self.assert_no_token_anywhere()

    def test_rotate_whole_grant_mints_after_the_revoke_and_flags_the_lost_keys(self):
        old = self.token("alice", prefix="gho_", grant="g1")
        other_mac = self.token("zed", prefix="gho_", grant="g1", login="alice")
        self.routes()
        self.config(self.entry())
        rc, out = self.run_fa("rotate", "git-host", "--owner", "alice", "--whole-grant", FAKE_MINT_GRANT="g1")
        self.assertEqual(rc, 0, out)
        # the revoke comes first, so the grant revoke cannot take the new token with it
        self.assertEqual(self.steps(), ["revoke grant", "injector mint github.com alice"])
        self.assertFalse(self.api_has(old) or self.api_has(other_mac))
        self.assertRegex(self.run_fa("doctor", "--no-keys")[1], r"OK\s+alice on github.com")
        self.assertIn("WARN keys gone since the last listing: deploy:alice/tool:33", out)
        self.assertIn("ssh:11", out)
        ds = self.decisions()
        self.assertEqual(len(ds), 1, ds)
        self.assertIn("in the GitHub web session, not through gh", ds[0]["question"])
        self.assert_no_token_anywhere()

    def test_rotate_whose_revoke_fails_mints_nothing(self):
        old = self.token("alice")
        self.config(self.entry())
        with open(os.path.join(self.gh, "revoke_status"), "w") as f:
            f.write("422")
        rc, out = self.run_fa("rotate", "git-host", "--owner", "alice")
        self.assertEqual(rc, 1, out)
        self.assertIn("credentials/revoke answered HTTP 422; nothing minted", out)
        self.assertEqual(self.steps(), ["revoke pat"])
        self.assertTrue(self.api_has(old))
        self.assert_no_token_anywhere()

    def test_rotate_where_the_old_token_survives_the_revoke_mints_nothing(self):
        self.token("alice")
        self.config(self.entry())
        with open(os.path.join(self.gh, "revoke_status"), "w") as f:
            f.write("202")  # GitHub says accepted but the token keeps answering
        rc, out = self.run_fa("rotate", "git-host", "--owner", "alice", FLEET_AUTH_REVOKE_WAIT="2")
        self.assertEqual(rc, 1, out)
        self.assertIn("still answers after the revoke; nothing minted", out)
        self.assertEqual(self.steps(), ["revoke pat"])

    def test_only_auth_or_the_human_rotates(self):
        old = self.token("alice")
        self.config(self.entry())
        rc, out = self.run_fa("rotate", "git-host", "--owner", "alice", role="worker", name="W1")
        self.assertEqual(rc, 1, out)
        self.assertIn("only AUTH runs sign-ins", out)
        self.assertEqual(self.steps(), [])
        self.assertTrue(self.api_has(old))

    def test_expiry_header_formats(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import importlib.util
        spec = importlib.util.spec_from_file_location("fa_mod", os.path.join(ROOT, "lib", "fleet_auth.py"))
        fa = importlib.util.module_from_spec(spec)
        sys.modules["fa_mod"] = fa
        spec.loader.exec_module(fa)
        fa.githost.bind(fa)
        p = fa.githost.parse_expiry
        self.assertEqual(p("2026-12-29 12:00:00 UTC"), "2026-12-29T12:00:00Z")
        self.assertEqual(p("2026-12-29 04:00:00 -0800"), "2026-12-29T12:00:00Z")
        self.assertEqual(p("2026-12-29T12:00:00Z"), "2026-12-29T12:00:00Z")
        self.assertEqual(p(""), "")
        self.assertEqual(p("soon"), "")

    # ------------------------------------------------------------ chosen scopes, and the first account (#1179)

    ASK = "repo,read:org,delete_repo"
    FULL = "repo read:org delete_repo read:public_key read:gpg_key"  # the kit always adds the two key scopes

    def scopes_log(self):
        with open(os.path.join(self.gh, "scopes.log")) as f:
            return f.read().splitlines()

    def restore(self, *args, **kw):
        return self.run_fa("restore", "git-host", "--owner", kw.pop("owner", "alice"), *args, **kw)

    def test_scopes_reach_the_confirm_and_mint_steps_and_the_log(self):
        self.token("alice", alive=False)
        self.config(self.entry(browser=True))
        rc, out = self.restore("--scopes", self.ASK, FAKE_BROWSER_LOGIN="alice", FAKE_MINT_SCOPES="asked")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.scopes_log(), ["whoami -", "confirm " + self.FULL])
        self.assertIn("scopes asked for: " + self.FULL, out)
        self.assertNotIn("WARN", out)
        r = self.rows("token-restore")[-1]
        self.assertEqual((r["scopes_asked"], r["scopes_granted"]), (self.FULL.split(), self.FULL.split()))
        listed = ",".join(self.FULL.split())
        self.assertIn("scopes_asked=%s scopes_granted=%s" % (listed, listed), self.run_fa("log")[1])
        self.token("alice", alive=False)
        rc, out = self.restore("--scopes=" + self.ASK, FAKE_BROWSER_LOGIN="bob", FAKE_MINT_SCOPES="asked")
        self.assertEqual((rc, self.scopes_log()[-1]), (0, "mint " + self.FULL), out)
        self.assert_no_token_anywhere()

    def test_without_the_option_nothing_is_handed_over_or_said(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.restore(FLEET_AUTH_STEP_SCOPES="admin:org", FAKE_MINT_SCOPES="gist")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.scopes_log(), ["mint -"], "a leftover value in the environment reached the step")
        self.assertRegex(out, r"^OK alice on github.com restored via injector: alive as alice, expires \S+\n")
        self.assertNotRegex(out, "WARN|scopes")
        self.assertFalse([k for r in self.log() for k in r if k.startswith("scopes_")])

    def test_an_odd_or_empty_list_is_refused_and_starts_nothing(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        pasted = "ghp_" + "Zz9" * 12
        for s in ("", ",", "repo;id", "repo\ngist", "-x", "$(id)", "REPO", "a/b", "repo " + pasted):
            for extra in ((), ("--dry-run",)):
                rc, out = self.restore("--scopes=" + s, *extra)
                self.assertNotEqual(rc, 0, (s, out))
                self.assertIn("--scopes", out)
                self.assertNotIn(pasted, out)
        self.assertEqual((self.steps(), self.log()), ([], []))

    def test_a_list_gh_would_not_save_is_refused_before_a_sign_in(self):
        self.config(self.entry(owner="bob"), self.entry())
        self.token("bob", alive=False)
        rc, out = self.restore("--scopes", "repo", owner="bob")
        self.assertNotEqual(rc, 0)
        self.assertRegex(out, "gh only saves a token that has repo and read:org.*add read:org")
        self.assertEqual((self.steps(), self.rows("started"), self.decisions()), ([], [], []))
        rc, out = self.restore("--scopes", "repo", FAKE_MINT_SCOPES="asked")  # not the active account: gh checks nothing
        self.assertEqual(rc, 0, out)

    def test_a_live_token_is_kept_only_when_it_has_the_rights(self):
        self.config(self.entry())
        self.token("alice", scopes=["repo", "admin:org", "admin:public_key", "admin:gpg_key", "gist"])
        rc, out = self.restore("--scopes", "repo read:org")
        self.assertEqual(rc, 0, out)
        self.assertIn("via cached", out)
        self.assertIn("WARN the token has other rights than asked: it also has admin:gpg_key admin:org admin:public_key gist",
                      out)
        self.assertEqual(self.steps(), [])
        rc, out = self.restore("--scopes", self.ASK, FAKE_MINT_SCOPES="asked")
        self.assertEqual(rc, 0, out)
        self.assertIn("via injector", out)
        self.assertEqual(self.steps(), ["injector mint github.com alice"])

    def test_a_live_token_that_lacks_a_right_and_no_step_is_not_ok(self):
        self.config(self.entry(injector=False))
        self.token("alice", scopes=["repo"])
        rc, out = self.restore("--scopes", self.ASK)
        self.assertEqual(rc, 1, out)
        self.assertIn("lacks", out)
        q = self.decisions()[-1]["question"]
        self.assertIn("delete_repo", q)

    def test_other_rights_than_asked_are_said_and_logged(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.restore("--scopes", self.ASK, FAKE_MINT_SCOPES="repo,gist,read:org,read:public_key,read:gpg_key")
        self.assertEqual(rc, 0, out)
        say = "the token has other rights than asked: it lacks delete_repo; it also has gist"
        self.assertIn("WARN " + say, out)
        self.assertIn(say, self.rows("token-restore")[-1]["note"])
        self.token("alice", alive=False)
        rc, out = self.restore("--scopes", self.ASK)  # a token that names no scopes
        self.assertEqual(rc, 0, out)
        self.assertIn("WARN the token names no rights", out)

    def test_a_long_list_still_finds_its_open_call(self):
        self.config(self.entry(injector=False))
        self.token("alice", alive=False)
        ask = "repo,read:org," + ",".join("scope_number_%d_long" % i for i in range(20))
        for _ in range(2):
            rc, out = self.restore("--scopes", ask)
            self.assertEqual((rc, len(self.decisions())), (1, 1), out)
        self.assertNotIn("nothing was written", out)
        self.assertEqual(len(self.rows("token-restore")), 2)

    def test_what_a_host_calls_a_scope_never_reaches_the_screen_or_the_log_unchecked(self):
        import fleet_githost_names as N
        pasted = "gho_" + "Zz9" * 12
        self.assertEqual(N.granted_scopes("repo, read:org, \x1b]0;x\x07, \x1b[2J, %s, a\nb, REPO" % pasted),
                         ["repo", "read:org"])
        self.assertEqual(N.missing(["read:enterprise", "read:discussion"], ["admin:enterprise", "write:discussion"]), [])

    def test_dry_run_names_the_scopes_from_any_role(self):
        self.config(self.entry(browser=True))
        rc, out = self.restore("--dry-run", "--scopes", self.ASK, role="worker", name="W1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("asks for: " + self.FULL), 2, out)
        self.assertEqual((self.steps(), self.log()), ([], []))

    def no_account(self):
        for d in ("tokens", "active"):
            for n in os.listdir(os.path.join(self.gh, d)):
                os.remove(os.path.join(self.gh, d, n))

    def test_the_first_account_on_a_machine_is_restored_and_active(self):
        for old_gh in ("", "1"):
            with self.subTest(old_gh=old_gh):
                self.no_account()
                self.config(self.entry(owner="mona_octo"))
                rc, out = self.restore(owner="mona_octo", FAKE_STEP_MODE="first", FAKE_GH_NO_JSON=old_gh)
                self.assertEqual(rc, 0, out)
                self.assertIn("restored via injector: alive as mona_octo", out)
                with open(os.path.join(self.gh, "active", HOST)) as f:
                    self.assertEqual(f.read(), "mona_octo")
        self.assertFalse([c for c in self.gh_calls() if "switch" in c])

    def test_a_step_that_moves_a_real_active_account_still_fails(self):
        self.token("alice", alive=False)
        self.config(self.entry())
        rc, out = self.restore(FAKE_STEP_MODE="switch")
        self.assertEqual(rc, 1, out)
        self.assertIn("moved the active gh account on github.com from bob to alice", out)

    def test_no_answer_from_gh_is_never_read_as_no_account(self):
        self.no_account()
        self.config(self.entry())
        with open(os.path.join(self.gh, "status_broken"), "w") as f:
            f.write("until a step ran")  # gh can't say before the step, and can after it
        rc, out = self.restore(FAKE_STEP_MODE="first")
        self.assertEqual(rc, 1, out)
        self.assertIn("moved the active gh account", out)


if __name__ == "__main__":
    unittest.main()
