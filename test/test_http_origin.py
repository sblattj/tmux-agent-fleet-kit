"""Requests that carry a credential stay on the configured host (lib/fleet_http.py).

Two loopback servers with made-up tokens: "home" is the configured host, "away" is any other one. Every client of the
kit that sends an Authorization header with urlopen runs through its real transport.
Run: python3 -m unittest test/test_http_origin.py
"""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "lib", "watch_sources"), os.path.join(ROOT, "test")]
import loopback_httpd  # noqa: E402

TOK = "tok-example"
HDRS = {"Authorization": "Bearer " + TOK}
CODES = (301, 302, 303, 307, 308)


def followed(code, post=False):
    """Whether stock urllib follows CODE at all: 308 only since Python 3.11, a POST never on 307 or 308."""
    return hasattr(urllib.request.HTTPRedirectHandler, "http_error_%d" % code) and not (post and code in (307, 308))


def load(name, path):
    ldr = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ldr))
    ldr.exec_module(mod)
    return mod


class OriginBase(unittest.TestCase):
    def setUp(self):
        # each test starts from stock urllib and fresh modules: the client's own import must guard it
        self.addCleanup(self.restore, urllib.request._opener, self.purge())
        urllib.request.install_opener(None)
        self.home, self.away = self.serve(), self.serve()

    @staticmethod
    def purge():
        return {m: sys.modules.pop(m) for m in list(sys.modules) if m.startswith("fleet_")}

    def restore(self, opener, modules):
        self.purge()
        sys.modules.update(modules)
        urllib.request.install_opener(opener)

    def serve(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.server.seen.append((self.path, self.headers.get("Authorization")))
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = self.path.split("?")[0]
                to = self.server.to if path != "/landed" and path.endswith(self.server.only) else None
                body = json.dumps(self.server.answer(path)).encode()
                self.send_response(self.server.code if to else 200)
                if to:
                    self.send_header("Location", to)
                for k, v in self.server.extra:
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_POST = do_GET

            def log_message(self, *a):
                pass
        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        srv.code, srv.only, srv.extra, srv.answer = 302, "", [], lambda path: {"login": "someone"}
        srv.seen, srv.to, srv.url = [], None, "http://127.0.0.1:%d" % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def check(self, call, post=False):
        """CALL(home url) sends one request with a credential. Returns what it gave for the refused 302."""
        out = {}
        for code in CODES:
            self.home.code = code
            if followed(code, post):
                self.home.to = "/landed"  # control: the same host, the credential goes along
                call(self.home.url)
                self.assertEqual([p for p, _ in self.home.seen][-1], "/landed", code)
                self.assertTrue(all(a and (TOK in a or a.startswith("Basic ")) for _, a in self.home.seen),
                                self.home.seen)
            self.home.to = self.away.url + "/landed"
            try:
                out[code] = call(self.home.url)
            except Exception as e:  # each client has its own error type; what matters is below
                out[code] = e
            self.assertEqual(self.away.seen, [], code)
        return out[302]


class TestClients(OriginBase):
    def test_pr_host_client(self):
        import fleet_pr_hosts as H

        def client(url):
            c = H._Http(url, {"type": "bearer"})
            c.creds = {"token": TOK}
            return c
        for post, call in ((False, lambda u: client(u).get("/x")), (True, lambda u: client(u).post("/x", {"a": 1}))):
            got = self.check(call, post)
            self.assertIsInstance(got, H.HostError)
            self.assertIn("RedirectRefused", str(got))

    def test_watch_sources(self):
        # name -> one call of the source's default transport
        calls = {"ado": lambda m, u: m.default_transport("GET", u + "/x", HDRS, None, 5),
                 "bitbucket": lambda m, u: m.urllib_get(u + "/x", HDRS, 5),
                 "confluence": lambda m, u: m.ConfluenceSource._urlopen(u + "/x", HDRS, 5),
                 "github": lambda m, u: m.urllib_http("GET", u + "/x", HDRS, 5),
                 "gitlab": lambda m, u: m.urllib_transport("GET", u + "/x", HDRS, 5),
                 "jira": lambda m, u: m.urllib_get(u + "/x", HDRS, 5),
                 "linear": lambda m, u: m.urllib_http("POST", u + "/x", HDRS, b"{}", 5)}
        for name, call in sorted(calls.items()):
            with self.subTest(source=name):
                OriginBase.setUp(self)
                mod = load("origin_" + name, "lib/watch_sources/%s.py" % name)
                got = self.check(lambda u: call(mod, u), name == "linear")
                self.assertIsInstance(got, OSError)  # a network failure to the source

    def test_watch_sources_through_the_rate_gate(self):
        import fleet_watch_contract  # noqa: F401
        import fleet_watch_rate as R
        inner = urllib.request.urlopen
        self.addCleanup(setattr, urllib.request, "urlopen", inner)
        R.install()
        mod = load("origin_gated", "lib/watch_sources/jira.py")
        self.assertIsInstance(self.check(lambda u: mod.urllib_get(u + "/x", HDRS, 5)), OSError)

    def test_active_repos(self):
        import fleet_watch_active as A
        self.assertIsInstance(self.check(lambda u: A.urllib_http("GET", u + "/x", HDRS, None, 5)), OSError)

    def test_auth_git_host(self):
        import fleet_auth_githost as G
        os.environ.pop("FLEET_AUTH_GIT_API", None)
        self.addCleanup(os.environ.pop, "FLEET_AUTH_GIT_API", None)

        def call(url):
            G.api_base = lambda e: url
            return G._get({"host": "git.example.com", "owner": "someone"}, "/user", TOK)
        self.assertEqual(self.check(call)[:2], (0, "RedirectRefused"))

    def test_auth_git_host_helper(self):
        mod = load("origin_githost_bin", "bin/fleet-auth-githost")

        def call(url):
            mod.api_base = lambda host: url
            return mod.user_login("git.example.com", TOK)
        self.assertEqual(self.check(call), "")

    def test_auth_git_host_revoke_counts_only_the_hosts_own_answer(self):
        import fleet_auth_githost as G
        G.api_base = lambda e: self.home.url
        self.assertEqual(G._revoke({}, TOK), 200)  # control: the host answered the request itself
        for code in CODES:
            for to in (self.away.url + "/landed", "/landed"):  # followed, it would be a GET without the token
                with self.subTest(code=code, to=to[:1]):
                    self.home.code, self.home.to, self.away.seen[:] = code, to, []
                    self.assertEqual(G._revoke({}, TOK), code)
                    self.assertEqual(self.away.seen, [])

    def test_auth_git_host_form_counts_only_the_hosts_own_answer(self):
        mod = load("origin_githost_form", "bin/fleet-auth-githost")
        self.home.answer = self.away.answer = lambda path: {"access_token": "made-up"}
        self.assertEqual(mod.post_form(self.home.url + "/x", {"a": "1"}), {"access_token": "made-up"})  # control
        for code in CODES:
            for to in (self.away.url + "/landed", "/landed"):
                with self.subTest(code=code, to=to[:1]):
                    self.home.code, self.home.to, self.away.seen[:] = code, to, []
                    self.assertEqual(mod.post_form(self.home.url + "/x", {"a": "1"}), {"error": "http_%d" % code})
                    self.assertEqual(self.away.seen, [])

    def github_poll(self, api, link):
        mod = load("origin_github", "lib/watch_sources/github.py")
        self.home.seen[:], self.home.extra = [], [("Link", '<%s>; rel="next"' % link)] if link else []
        src = mod.GitHubSource({"name": "g", "api": api, "repos": ["acme/widget"], "notifications": False},
                               {"token": TOK}, {})
        try:
            return src.poll({"repos": {"acme/widget": {"ids": ["1"]}}})[1]["repos"]["acme/widget"]["ids"]
        except mod.SourceError as e:
            return str(e)

    def test_github_source_reads_the_next_page_on_the_configured_api(self):
        def answer(path):
            n = {"events": "8", "page2": "9"}.get(path.rsplit("/", 1)[-1])
            return [{"id": n, "type": "X", "created_at": "2026-01-01T00:00:0%sZ" % n}] if n else []
        self.home.answer = answer
        home, away = self.home.url, self.away.url
        for api, link, want in ((home, home + "/page2?page=2", "/page2?page=2"),  # control: the same host
                                (home, away + "/page2?page=2", "/page2?page=2"),
                                (home + "/api/v3", away + "/api/v3/page2?page=2", "/api/v3/page2?page=2"),
                                (home + "/api/v3", away + "/page2?page=2", "/api/v3/page2?page=2"),
                                (home, "@%s/page2" % away[len("http://"):], None)):
            with self.subTest(api=api[len(home):], link=link.replace(home, "home").replace(away, "away")):
                got = self.github_poll(api, link)
                self.assertEqual(self.away.seen, [])
                self.assertTrue(all(a == "Bearer " + TOK for _, a in self.home.seen), self.home.seen)
                self.assertIn("8", got)
                if want:
                    self.assertEqual(self.home.seen[1][0], want)
                    self.assertEqual(set(got), {"1", "8", "9"})  # both pages are in the cursor

    def test_github_source_reports_a_next_link_that_is_no_address(self):
        self.home.answer = lambda path: [{"id": "8", "type": "X", "created_at": "2026-01-01T00:00:00Z"}]
        self.assertIn("not a valid address", self.github_poll(self.home.url, "http://[x/page2"))
        self.assertEqual(len(self.home.seen), 1)

    def test_github_source_names_a_configured_address_with_a_user(self):
        got = self.github_poll(self.home.url.replace("http://", "http://someone@"), None)
        self.assertIn("configured api address", got)
        self.assertNotIn("someone", got)
        self.assertEqual(self.home.seen, [])

    def sub_reads(self, make, read, only, want):
        """READ gives WANT while the sub-read ending in ONLY answers; a redirect of it is an error, not an empty one."""
        import fleet_pr_hosts as H
        host = make(H)
        host.http = H._Http(self.home.url, {"type": "bearer"})
        host.http.creds = {"token": TOK}
        self.assertEqual(read(host), want)
        self.home.only, self.home.to = only, self.away.url + "/landed"
        for code in CODES:
            with self.subTest(only=only, code=code):
                self.home.code = code
                with self.assertRaises(H.HostError):
                    read(host)
                self.assertEqual(self.away.seen, [])

    def test_gitlab_approvals_redirect_is_an_error(self):
        rows = {"/approvals": {"approved_by": [{"user": {"username": "rev"}}]},
                "/merge_requests/1": {"sha": "abc", "state": "opened", "author": {"username": "au"}}}
        self.home.answer = lambda path: next((v for k, v in rows.items() if path.endswith(k)), [])
        self.sub_reads(lambda H: H.GitlabHost({"auth": {"type": "bearer"}}),
                       lambda h: h.snapshot("g/r#1", ["me"])["pr"]["reviewState"], "/approvals", "approved")

    def ado(self, rows):
        self.home.answer = lambda path: {"value": next((v for k, v in rows.items() if path.endswith(k)), [])}
        # _build reads only its http client
        return (lambda H: H.AdoHost.__new__(H.AdoHost)), (lambda h: h._build("/b", {}, "p", 1))

    def test_ado_statuses_redirect_is_an_error(self):
        make, read_build = self.ado({"/statuses": [{"state": "failed"}]})
        self.sub_reads(make, read_build, "/statuses", "failing")

    def test_ado_builds_redirect_is_unknown(self):
        import fleet_pr_hosts as H
        make, read_build = self.ado({"/builds": [{"result": "failed"}]})
        host = make(H)
        host.http = H._Http(self.home.url, {"type": "bearer"})
        host.http.creds = {"token": TOK}
        self.assertEqual(read_build(host), "failing")  # control
        self.home.only, self.home.to = "/builds", self.away.url + "/landed"
        for code in CODES:
            with self.subTest(code=code):
                self.home.code = code
                self.assertEqual(read_build(host), "unknown")
                self.assertEqual(self.away.seen, [])


class TestProbe(OriginBase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="origin-probe-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        old = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_PROBE_GIT_BASE", "FLEET_PROBE_GH_API",
                                                "GIT_CONFIG_PARAMETERS")}
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in old.items()])
        os.environ["FLEET_STATE"] = os.path.join(self.tmp, "state")
        os.environ["FLEET_PROBE_GH_API"] = self.home.url  # never the real API
        import fleet_probe
        self.P = fleet_probe

    def test_api_reads_stay_on_the_origin(self):
        self.assertEqual(self.check(lambda u: self.P._http_get(u + "/x", {}, TOK))[0], 302)
        h = self.P._NoRedirectToOtherHost()
        req = urllib.request.Request("https://api.example.com/x", headers=HDRS)
        self.assertIsNotNone(h.redirect_request(req, None, 302, "", {}, "https://api.example.com/y"))  # control
        self.assertIsNone(h.redirect_request(req, None, 302, "", {}, "http://api.example.com/y"))

    def git_server(self, repo):
        """A smart HTTP git server for REPO at any path; .to redirects the paths in .moved."""
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.server.seen.append((self.path, self.headers.get("Authorization")))
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                old = next((m for m in self.server.moved if self.path.startswith(m + "/")), None)
                if self.server.to and old:
                    self.send_response(301)
                    self.send_header("Location", self.server.to + self.path[len(old):])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                refs = self.command == "GET"
                out = subprocess.run(["git", "upload-pack", "--stateless-rpc"] + ["--advertise-refs"] * refs + [repo],
                                     input=body, stdout=subprocess.PIPE, timeout=30).stdout
                if refs:
                    out = b"001e# service=git-upload-pack\n0000" + out
                self.send_response(200)
                self.send_header("Content-Type", "application/x-git-upload-pack-%s"
                                 % ("advertisement" if refs else "result"))
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_POST = do_GET

            def log_message(self, *a):
                pass
        srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        srv.moved = ("/acme/widget.git",)
        srv.seen, srv.to, srv.url = [], None, "http://127.0.0.1:%d" % srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def clones(self):
        """Two git servers with one repo; home stands in for github.com. clone(name) gives "cloned" or the error."""
        P, repo = self.P, os.path.join(self.tmp, "src")
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "init", "-q", repo], check=True, env=env)
        subprocess.run(["git", "-C", repo, "-c", "user.name=Ann Example", "-c", "user.email=ann@example.com", "commit",
                        "-q", "--allow-empty", "-m", "first"], check=True, env=env)
        home, away = self.git_server(repo), self.git_server(repo)
        os.environ["FLEET_PROBE_GIT_BASE"] = home.url
        P.row = lambda pid: {"target": "acme/widget"}
        P.scratch = lambda pid: os.path.join(self.tmp, pid)
        real = P.git_env

        def git_env(target=None):  # the token's header is for github.com: here home stands in for it
            e = real(target)
            e = {k: v.replace("https://github.com/", home.url + "/") if k.startswith("GIT_CONFIG_KEY_") else v
                 for k, v in e.items()}
            e["GIT_ALLOW_PROTOCOL"] += ":http"  # home is a plain-http loopback; the real base is https
            return e
        P.git_env = git_env
        P.probe_token = lambda owner=None: TOK

        def clone(name):
            home.seen[:], away.seen[:], self.home.seen[:] = [], [], []
            try:
                return "cloned" if os.path.isdir(os.path.join(P.clone_dir(name), ".git")) else "no checkout"
            except RuntimeError as e:
                return str(e)
        return home, away, clone

    def test_clone_with_a_token_follows_no_redirect(self):
        home, away, clone = self.clones()
        self.assertEqual(clone("normal"), "cloned")  # control: a plain repo URL, no lookup
        self.assertTrue(home.seen and all(a and a.startswith("basic ") for _, a in home.seen), home.seen)
        self.assertEqual(self.home.seen, [])
        for name, to in (("away", away.url + "/acme/other.git"), ("renamed", home.url + "/acme/renamed.git")):
            for inherited in (None, "'http.followRedirects=true'"):  # what `git -c` hands down to a child
                with self.subTest(to=name, inherited=inherited):
                    os.environ.pop("GIT_CONFIG_PARAMETERS", None)
                    if inherited:
                        os.environ["GIT_CONFIG_PARAMETERS"] = inherited
                    home.to = to
                    got = clone(name + str(bool(inherited)))
                    self.assertEqual(away.seen, [])
                    self.assertIn("renamed or moved", got)  # the API gave no name here
        os.environ.pop("GIT_CONFIG_PARAMETERS", None)
        self.P.probe_token = lambda owner=None: None
        self.assertEqual(clone("anonymous"), "cloned")  # no token: a rename is followed

    def test_clone_with_a_token_finds_a_renamed_repo(self):
        home, away, clone = self.clones()
        home.to = away.url + "/acme/renamed.git"
        self.home.answer = lambda path: {"full_name": "acme/renamed"}
        self.assertEqual(clone("renamed"), "cloned")
        self.assertEqual(away.seen, [])
        self.assertEqual(self.home.seen, [("/repos/acme/widget", "Bearer " + TOK)])
        self.assertTrue(home.seen[-1][0].startswith("/acme/renamed.git/"), home.seen)
        # a name that is not a plain owner/repo, or the same one, is not tried
        for i, name in enumerate(("acme/widget", "acme/a/b", "../x", "acme/re named", "acme/renamed\n", "-x/y",
                                  away.url + "/acme/renamed", "", None, 7)):
            with self.subTest(name=name):
                self.home.answer = lambda path, name=name: {"full_name": name}
                self.assertIn("renamed or moved", clone("bad%d" % i))
                self.assertEqual(away.seen, [])
                self.assertTrue(all(p.startswith("/acme/widget.git/") for p, _ in home.seen), home.seen)
        # no usable answer: the same clear error
        for i, answer in enumerate(([], "text", None)):
            with self.subTest(answer=answer):
                self.home.answer = lambda path, answer=answer: answer
                self.assertIn("renamed or moved", clone("none%d" % i))
        os.environ["FLEET_PROBE_GH_API"] = "http://127.0.0.1:1"  # nothing listens there
        self.assertIn("renamed or moved", clone("down"))

    def test_a_renamed_repo_is_looked_up_once(self):
        home, away, clone = self.clones()
        home.to, home.moved = away.url + "/acme/x.git", ("/acme/widget.git", "/acme/renamed.git")
        self.home.answer = lambda path: {"full_name": "acme/renamed"}
        self.assertIn("renamed or moved", clone("twice"))
        self.assertEqual(len(self.home.seen), 1)
        self.assertEqual(away.seen, [])


class TestRule(OriginBase):
    def setUp(self):
        super().setUp()
        import fleet_http
        self.F = fleet_http

    def test_a_request_without_a_credential_follows_as_before(self):
        self.home.to = self.away.url + "/landed"
        with urllib.request.urlopen(self.home.url + "/x", timeout=5) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.away.seen, [("/landed", None)])

    def test_other_credential_headers_stay_too(self):
        for name in ("PRIVATE-TOKEN", "Cookie"):
            for code in filter(followed, CODES):
                with self.subTest(header=name, code=code):
                    req = urllib.request.Request(self.home.url + "/x", headers={name: TOK})
                    self.home.code, self.home.to = code, "/landed"
                    with urllib.request.urlopen(req, timeout=5) as r:  # control: the same host
                        self.assertEqual(r.status, 200)
                    self.home.to = self.away.url + "/landed"
                    with self.assertRaises(self.F.RedirectRefused):
                        urllib.request.urlopen(req, timeout=5).close()
                    self.assertEqual(self.away.seen, [])

    def test_the_host_compared_is_the_host_dialed(self):
        import fleet_pr_hosts as H
        real = socket.getaddrinfo
        self.addCleanup(setattr, socket, "getaddrinfo", real)

        def resolve(host, port, *a, **k):  # made-up names: the configured one is home, any other is away
            name = host.decode() if isinstance(host, bytes) else host
            srv = self.home if name == "git.example.com" else self.away
            return real("127.0.0.1", srv.server_address[1], *a, **k)
        socket.getaddrinfo = resolve
        c = H._Http("http://git.example.com", {"type": "bearer"})
        c.creds = {"token": TOK}
        self.home.to = "http://git.example.com/landed"
        self.assertEqual(c.get("/x"), {"login": "someone"})  # control
        self.home.to = "http://[git.example.com].other.example/landed"
        with self.assertRaises(H.HostError):
            c.get("/x")
        self.assertEqual(self.away.seen, [])

    def test_same_origin(self):
        same = self.F.same_origin
        for a, b, want in (("https://a.example/x", "https://A.example:443/y", True),
                           ("http://a.example/x", "https://a.example/y", True),  # an upgrade on the same host
                           ("https://a.example/x", "http://a.example/y", False),
                           ("http://a.example:8080/x", "https://a.example/y", False),
                           ("https://a.example/x", "https://a.example:8443/y", False),
                           ("https://a.example/x", "https://b.a.example/y", False),
                           ("https://a.example/x", "https://a.example@b.example/y", False),
                           ("https://a.example/x", "https://someone@a.example/y", False),
                           ("https://[::1]:8443/x", "https://[::1]:8443/y", True),
                           ("https://[::1]/x", "https://[::1]:443/y", True),
                           ("https://[::1]/x", "https://[::1].b.example/y", False),
                           ("https://[::1]/x", "https://b.example[::1]/y", False),
                           ("https://a.example/x", "https://a.example:bad/y", False)):
            with self.subTest(a=a, b=b):
                self.assertEqual(same(a, b), want)


if __name__ == "__main__":
    unittest.main()
