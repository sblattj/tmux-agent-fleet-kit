#!/usr/bin/env python3
"""Issue #945: the prSweep Jira ticket reader at parity with the Azure DevOps one.

- Cloud reads the enhanced search (GET /rest/api/3/search/jql) and follows nextPageToken; Server / Data Center
  reads /rest/api/2/search and pages with startAt. Every page is read (up to the sweep's page bound), `updated` is
  UTC ISO, a custom-JQL row keeps its assignee (#821).
- `fleet watch check` holds a jira ticket entry to the same bar as an ado one: an https (or loopback) api and web,
  string jql, deployment cloud or server.
- The sweep fills each PR snapshot's me.tickets with the keys of Jira tickets assigned to me (the default query
  only), so a PR whose title names one reads as mine (author).

Recorded, made-up Jira REST answers on a loopback server (test/fixtures/jira-tickets/); no live Jira. Every positive
check has a control that must differ. Run: python3 -m unittest test/test_jira_tickets.py"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.parse
import http.server

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)
FIXTURES = os.path.join(ROOT, "test", "fixtures", "jira-tickets")
TOKEN = "jira-tok-example"


def _load(name):
    with open(os.path.join(FIXTURES, name)) as f:
        return json.load(f)


class _Jira(http.server.BaseHTTPRequestHandler):
    """Serves routes.json: "<path>" or "<path>?<param>=<value>" (the page marker) -> fixture file name."""
    routes = {}
    seen = []  # (path, {param: value}, Authorization)

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        _Jira.seen.append((u.path, q, self.headers.get("Authorization")))
        name = None
        for marker in ("nextPageToken", "startAt"):
            if marker in q and q[marker] not in ("", "0"):
                name = self.routes.get("%s?%s=%s" % (u.path, marker, q[marker]))
                break
        else:
            name = self.routes.get(u.path)
        if not name:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(_load(name)).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class JiraBase(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="jira-tickets-")
        _Jira.routes = _load("routes.json")
        _Jira.seen = []
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), _Jira)
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1})
        self.thread.start()
        self.api = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env = {"JIRA_TEST_TOKEN": TOKEN, "PATH": os.environ.get("PATH", "")}

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=10)
        shutil.rmtree(self.state, ignore_errors=True)

    def entry(self, **kw):
        e = {"kind": "jira", "name": "jira-example", "api": self.api, "web": "https://jira.example.invalid",
             "deployment": "cloud", "auth": {"type": "basic", "user": "human@example.invalid",
                                             "token": "env:JIRA_TEST_TOKEN"}}
        e.update(kw)
        return e

    def read(self, **kw):
        import fleet_pr_hosts as H
        return H.TICKETS["jira"](self.entry(**kw), env=self.env, state=self.state)


class TestCloudSearch(JiraBase):
    def test_cloud_reads_the_enhanced_search_and_every_page(self):
        rows = self.read()
        self.assertEqual([r["ref"] for r in rows], ["PROJ-12", "PROJ-13", "PROJ-14"],
                         "the second page (nextPageToken) is read too")
        paths = [p for p, _q, _a in _Jira.seen]
        self.assertEqual(paths, ["/rest/api/3/search/jql"] * 2, "Cloud never calls the old /rest/api/2/search")
        self.assertNotIn("nextPageToken", _Jira.seen[0][1])
        self.assertEqual(_Jira.seen[1][1].get("nextPageToken"), "page-2-example")
        self.assertIn("currentUser()", _Jira.seen[0][1]["jql"])
        self.assertEqual(rows[0]["url"], "https://jira.example.invalid/browse/PROJ-12")
        self.assertEqual(rows[0]["title"], "Retry the export job")
        self.assertTrue(all((a or "").startswith("Basic ") for _p, _q, a in _Jira.seen), _Jira.seen)

    def test_updated_is_utc_iso(self):
        rows = {r["ref"]: r for r in self.read()}
        self.assertEqual(rows["PROJ-12"]["updated"], "2026-12-10T17:30:00Z", "-0800 offset folded into UTC")
        self.assertEqual(rows["PROJ-14"]["updated"], "", "a bad time reads as empty, not raw text")

    def test_an_atlassian_site_reads_as_cloud_without_deployment(self):
        import fleet_pr_hosts as H
        self.assertEqual(H.jira_deployment({"api": "https://site-example.atlassian.net"}), "cloud")
        self.assertEqual(H.jira_deployment({"api": "https://jira.example.invalid"}), "server")
        self.assertEqual(H.jira_deployment({"api": "https://site-example.atlassian.net", "deployment": "server"}),
                         "server")

    def test_custom_jql_rows_keep_the_assignee(self):
        rows = self.read(jql="project = PROJ ORDER BY updated DESC")
        self.assertEqual(rows[0]["assignee"], "acct-other-example")
        self.assertIn("assignee", _Jira.seen[0][1]["fields"])
        plain = self.read()
        self.assertNotIn("assignee", plain[0], "control: the default (assigned to me) query carries no assignee")


class TestServerSearch(JiraBase):
    def test_server_pages_with_start_at(self):
        _Jira.routes = _load("routes-server.json")
        rows = self.read(deployment="server")
        self.assertEqual([r["ref"] for r in rows], ["OPS-1", "OPS-2", "OPS-3"], "the startAt=2 page is read too")
        self.assertEqual([p for p, _q, _a in _Jira.seen], ["/rest/api/2/search"] * 2)
        self.assertEqual([q.get("startAt") for _p, q, _a in _Jira.seen], ["0", "2"])
        self.assertEqual(rows[2]["updated"], "2026-12-11T08:00:00Z")


class TestEntryCheck(unittest.TestCase):
    def errs(self, **kw):
        import fleet_watch_contract as W
        e = {"kind": "jira", "api": "https://site-example.atlassian.net", "auth": {"type": "none"}}
        e.update(kw)
        return W.pr_sweep_errors({"tickets": [e]})

    def test_a_good_entry_passes(self):
        self.assertEqual(self.errs(), [])
        self.assertEqual(self.errs(api="http://127.0.0.1:8080", deployment="server", jql="project = OPS",
                                   web="https://jira.example.invalid"), [])

    def test_bad_entries_are_refused(self):
        for kw, word in (({"api": "http://jira.example.invalid"}, "api"), ({"api": "ftp://x.invalid"}, "api"),
                         ({"jql": 7}, "jql"), ({"web": ["x"]}, "web"), ({"web": "http://jira.example.invalid"}, "web"),
                         ({"deployment": "datacenter"}, "deployment")):
            errs = self.errs(**kw)
            self.assertTrue(any(word in e for e in errs), "%r gave %r" % (kw, errs))


class _FakeHost:
    """One PR host that finds acme/widget#7, titled with a Jira key; no network."""
    kind = "fakehost"

    def __init__(self, cfg, env=None, state=None):
        self.cfg = cfg

    def me(self):
        return {"ids": ["human-example"]}

    def discover(self, ids):
        return ["acme/widget#7", "acme/widget#8"]

    def snapshot(self, key, ids):
        n = key.rsplit("#", 1)[1]
        title = {"7": "PROJ-12: retry the export job", "8": "PROJ-99: someone else's ticket"}[n]
        return {"me": {"ids": ["human-example"]},
                "pr": {"key": key, "host": "fakehost", "title": title, "branch": "feature/x",
                       "author": "bot-example", "reviewers": [], "state": "open", "headSha": "c" * 40},
                "threads": [], "comments": [], "checks": []}


class TestSweepOwnership(JiraBase):
    def setUp(self):
        super().setUp()
        import fleet_pr_hosts as H
        self.H = H
        self.old_env = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.state
        H.HOSTS["fakehost"] = _FakeHost
        self.addCleanup(H.HOSTS.pop, "fakehost", None)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("FLEET_STATE", None)
        else:
            os.environ["FLEET_STATE"] = self.old_env
        super().tearDown()

    def roles(self, tickets):
        cfg = {"hosts": [{"kind": "fakehost", "name": "fake"}], "tickets": tickets, "repos": ["acme/widget"]}
        out = self.H.sweep(cfg, env=self.env, state=self.state)
        self.assertEqual(out["errors"], [], out["errors"])
        self.assertEqual([e["key"] for e in out["evals"]], ["acme/widget#7", "acme/widget#8"])
        return {e["key"]: e["as"] for e in out["evals"]}, out

    def test_a_pr_naming_my_jira_ticket_reads_as_mine(self):
        roles, out = self.roles([self.entry()])
        self.assertIn("PROJ-12", out["snaps"][0]["me"]["tickets"])
        self.assertEqual(roles["acme/widget#7"], "author", roles)
        self.assertNotEqual(roles["acme/widget#8"], "author", "control: PROJ-99 is not assigned to me")

    def test_no_jira_entry_leaves_ownership_alone(self):
        roles, _out = self.roles([])
        self.assertNotEqual(roles["acme/widget#7"], "author", "control: without the ticket read the PR is not mine")

    def test_custom_jql_rows_never_make_a_pr_mine(self):
        roles, out = self.roles([self.entry(jql="project = PROJ ORDER BY updated DESC")])
        self.assertNotEqual(roles["acme/widget#7"], "author", "a custom query's ticket may be anyone's (#821)")
        self.assertFalse((out["snaps"][0].get("me") or {}).get("tickets"))


if __name__ == "__main__":
    unittest.main()
