"""Issue #945: a Jira issue key (PROJ-12) can be a decision call's pinned subject.

Before #945 a subject had to be owner/repo#N (a PR, or a GitHub issue since #313), so a call about a Jira ticket had
nothing to pin and a pick could not be checked against the ticket's state. Now the key is read on the prSweep.tickets
jira entry with one GET of the issue, and compared on state alone (closed when its status category is done).

Jira is a loopback server serving made-up issue JSON; gh is the test_call_ttl stub, which logs its argv.
Run: python3 -m unittest test/test_subject_jira.py
"""
import http.server
import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TT = _load("test_call_ttl_base945", os.path.join(ROOT, "test", "test_call_ttl.py"))
mesh, stale = TT.mesh, TT.stale

KEY = "PROJ-12"
CLOUD = "/rest/api/3/issue/" + KEY
SERVER = "/rest/api/2/issue/" + KEY
QUESTION = "Post the release note on PROJ-12 (draft attached)?"


def issue(category, name, updated="2030-01-02T10:00:00.000+0000"):
    return {"id": "10001", "key": KEY, "fields": {"updated": updated,
                                                  "status": {"name": name, "statusCategory": {"key": category}}}}


class JiraBase(TT.TtlBase):
    """TtlBase gives a mkdtemp FLEET_STATE, a roster and the gh stub; this adds a Jira stub and prSweep.tickets."""

    def setUp(self):
        super().setUp()
        self.routes, self.seen, self.auths = {}, [], []
        case = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                u = urllib.parse.urlsplit(self.path)
                case.seen.append((u.path, urllib.parse.parse_qs(u.query)))
                case.auths.append(self.headers.get("Authorization"))
                body = case.routes.get(u.path)
                self.send_response(200 if body is not None else 404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body if body is not None else {"errorMessages": ["no issue"]}).encode())

            def log_message(self, *a):
                pass
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env["HOST_TEST_TOKEN"] = os.environ["HOST_TEST_TOKEN"] = "tok-example"
        self.routes[CLOUD] = issue("indeterminate", "In Progress")
        self.tickets(self.jira())

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.environ.pop("HOST_TEST_TOKEN", None)
        super().tearDown()

    def jira(self, **kw):
        return dict({"kind": "jira", "api": self.url, "deployment": "cloud",
                     "auth": {"type": "bearer", "token": "env:HOST_TEST_TOKEN"}}, **kw)

    def tickets(self, *entries):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"prSweep": {"hosts": [], "tickets": list(entries)}}, f)

    def paths(self):
        return [p for p, _ in self.seen]

    def gh_calls(self):
        try:
            with open(self.gh + ".argv") as f:
                return f.read()
        except OSError:
            return ""

    def open_jira_call(self, **subject):
        return self.open_pr_call(subject=dict({"ref": KEY}, **subject), question=QUESTION)


class TestReadJiraSubject(JiraBase):
    def test_in_progress_issue_reads_open_with_one_cloud_get(self):
        got = stale.read_subject(KEY, "jira")
        self.assertEqual(got, {"ref": KEY, "kind": "issue", "host": "jira", "headSha": "", "reviewDecision": "",
                               "state": "open", "updatedAt": "2030-01-02T10:00:00Z"})
        self.assertEqual(self.paths(), [CLOUD])
        self.assertEqual(self.seen[0][1].get("fields"), ["status,updated"])
        self.assertEqual(self.auths, ["Bearer tok-example"])
        self.assertEqual(self.gh_calls(), "")

    def test_no_host_with_one_jira_entry_uses_it(self):
        self.assertEqual(stale.read_subject(KEY)["state"], "open")
        self.assertEqual(self.paths(), [CLOUD])

    def test_server_deployment_reads_api_2(self):
        self.tickets(self.jira(name="dc", deployment="server"))
        self.routes[SERVER] = issue("done", "Closed")
        got = stale.read_subject(KEY, "dc")
        self.assertEqual((got["state"], got["host"]), ("closed", "dc"))
        self.assertEqual(self.paths(), [SERVER])

    def test_done_issue_reads_closed_and_moves_from_the_open_pin(self):
        pin = stale.read_subject(KEY, "jira")
        self.assertEqual(pin["state"], "open")
        self.assertEqual(stale.subject_moved(pin, stale.read_subject(KEY, "jira")), [])  # control: no move
        self.routes[CLOUD] = issue("done", "Done", "2030-01-03T09:30:00.250+0100")
        now = stale.read_subject(KEY, "jira")
        self.assertEqual((now["state"], now["updatedAt"]), ("closed", "2030-01-03T08:30:00.250Z"))
        self.assertEqual(stale.subject_moved(pin, now), ["state open -> closed"])
        # control: a closed pin against a closed read is no move (not a PR host's "closed" = declined)
        self.assertEqual(stale.subject_moved({"state": "closed", "headSha": "abc1234"}, now), [])

    def test_failed_read_names_jira_and_the_key_never_the_token(self):
        with self.assertRaises(RuntimeError) as cm:
            stale.read_subject("PROJ-404", "jira")
        msg = str(cm.exception)
        for w in ("Jira issue PROJ-404", "HTTP 404"):
            self.assertIn(w, msg)
        self.assertNotIn("tok-example", msg)
        self.routes[CLOUD] = {"key": KEY, "fields": {"status": {"name": "?"}}}
        with self.assertRaises(RuntimeError) as cm:
            stale.read_subject(KEY, "jira")
        self.assertIn("no status category", str(cm.exception))


class TestJiraHost(JiraBase):
    def test_two_entries_and_no_host_is_refused_with_a_message(self):
        self.tickets(self.jira(name="one"), self.jira(name="two"))
        for host in (None, "jira"):
            with self.assertRaises(RuntimeError) as cm:
                stale.read_subject(KEY, host)
            msg = str(cm.exception)
            self.assertIn("Jira: 2 jira entries in prSweep.tickets", msg)
            self.assertIn("subject.host", msg)
        self.assertEqual(self.seen, [])
        self.assertEqual(stale.read_subject(KEY, "two")["host"], "two")  # a named one is read
        res = mesh.call_tool("decision_open", {"from": "pr-acme-widget-12", "question": QUESTION,
                                               "options": TT.PR_OPTS, "subject": {"ref": KEY}})
        self.assertTrue(res["isError"], res)
        self.assertIn("set subject.host to the entry's name", res["content"][0]["text"])

    def test_no_entry_and_a_pr_host_are_refused(self):
        self.tickets()
        with self.assertRaises(RuntimeError) as cm:
            stale.read_subject(KEY)
        self.assertIn("no jira entry in prSweep.tickets", str(cm.exception))
        self.tickets(self.jira())
        for host, words in (("github", "pull request host"), ("nope", "not jira or the name")):
            with self.assertRaises(ValueError) as cm:
                stale.check_host(KEY, host)
            self.assertIn(words, str(cm.exception))
        self.assertEqual(self.seen, [])


class TestPinJiraSubject(JiraBase):
    def test_cleaner_accepts_a_key_and_still_refuses_other_shapes(self):
        pin = mesh._clean_subject({"ref": KEY, "host": "jira", "headSha": "abc1234", "state": "In Progress"}, None)
        self.assertEqual({k: pin.get(k) for k in ("ref", "host", "state", "headSha")},
                         {"ref": KEY, "host": "jira", "state": "open", "headSha": None})
        self.assertEqual(self.paths(), [CLOUD])  # a hand-passed head and state on a Jira key are dropped: it is read
        for bad in ("PROJ-12x", "proj-12", "PROJ12", "P-12"):
            with self.assertRaises(ValueError) as cm:
                mesh._clean_subject({"ref": bad, "host": "jira"}, None)
            self.assertIn("`subject` must be", str(cm.exception))
        self.assertEqual(self.paths(), [CLOUD])

    def test_open_call_pins_the_key_and_a_pick_after_done_is_refused(self):
        cid = self.open_jira_call(host="jira")
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["ref"], subj["host"], subj["state"]), (KEY, "jira", "open"))
        self.assertNotIn("headSha", subj)
        self.routes[CLOUD] = issue("done", "Done")
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"], res)
        self.assertIn("subject moved: state open -> closed", self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertEqual(self.gh_calls(), "")


class TestPrSubjectUntouched(JiraBase):
    def test_owner_repo_ref_is_still_read_with_gh_and_jira_is_refused_for_it(self):
        self.assertIsNone(stale.parse_ticket_ref("acme/widget#12"))
        got = stale.read_subject("acme/widget#12")
        self.assertEqual((got["kind"], got["headSha"], got["state"]), ("pr", TT.HEAD1, "open"))
        self.assertNotIn("host", got)
        self.assertIn("acme/widget", self.gh_calls())
        self.assertEqual(self.seen, [])
        with self.assertRaises(RuntimeError) as cm:
            stale.read_subject("acme/widget#12", "jira")
        self.assertIn("Jira ticket host", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
