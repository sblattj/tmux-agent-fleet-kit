"""Issue #405: a pinned pull request is re-read on the host it is on (GitHub, Bitbucket, GitLab, Azure DevOps).

Before #405 read_subject always ran `gh pr view`, so a call about a Bitbucket PR could never be answered: GitHub does
not have the PR, the read fails, and an irreversible pick on an unread subject is refused.

The hosts are one loopback server; gh is a stub that logs its argv, so "gh was never called" is a file that does not
exist. Run: python3 -m unittest test/test_subject_hosts.py
"""
import datetime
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


TT = _load("test_call_ttl_base405", os.path.join(ROOT, "test", "test_call_ttl.py"))
TD, mesh, stale = TT.TD, TT.mesh, TT.stale

REF = "acme/widget#39"
H1, H2 = "c0ffee" * 2, "decade" * 2  # Bitbucket's PR resource gives a 12-char hash
BB = "/2.0/repositories/acme/widget/pullrequests/39"
GL = "/api/v4/projects/acme%2Fwidget/merge_requests/39"
GL_SUB = "/api/v4/projects/acme%2Fsub%2Fwidget/merge_requests/3"
ADO = "/acme/proj/_apis/git/repositories/widget/pullRequests/5"
ASKER = "pr-acme-widget-12"


class HostBase(TT.TtlBase):
    def setUp(self):
        super().setUp()
        self.routes, self.seen, self.code = {}, [], None
        case = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                path = urllib.parse.urlsplit(self.path).path
                case.seen.append(path)
                body = case.routes.get(path)
                self.send_response(case.code or (200 if body is not None else 404))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body or {}).encode())

            def log_message(self, *a):
                pass
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env["HOST_TEST_TOKEN"] = os.environ["HOST_TEST_TOKEN"] = "tok-example"
        self.bb()
        self.hosts(self.bitbucket())

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        os.environ.pop("HOST_TEST_TOKEN", None)
        super().tearDown()

    def auth(self, typ="bearer"):
        return {"type": typ, "token": "env:HOST_TEST_TOKEN"}

    def bitbucket(self, **kw):
        return dict({"kind": "bitbucket", "name": "bb", "api": self.url + "/2.0", "repos": ["acme/widget"],
                     "auth": self.auth()}, **kw)

    def gitlab(self, **kw):
        return dict({"kind": "gitlab", "api": self.url + "/api/v4", "auth": self.auth()}, **kw)

    def ado(self, **kw):
        return dict({"kind": "ado", "org": "acme", "project": "proj", "base": self.url + "/acme",
                     "auth": self.auth("pat")}, **kw)

    def hosts(self, *hosts):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"prSweep": {"hosts": list(hosts)}}, f)

    def loop(self, key, host):
        with open(os.path.join(self.state, "pr-loops.json"), "w") as f:
            json.dump({"version": 1, "loops": {key: {"key": key, "host": host, "lane": ASKER}}}, f)

    def bb(self, head=H1, state="OPEN"):
        self.routes[BB] = {"id": 39, "state": state, "source": {"commit": {"hash": head}},
                           "updated_on": "2030-01-02T10:00:00Z"}

    def open_call(self, hours=0.0, **subject):
        return self.open_pr_call(subject=dict({"ref": REF}, **subject), hours=hours)

    def gh_calls(self):
        try:
            with open(self.gh + ".argv") as f:
                return f.read()
        except OSError:
            return ""

    def passes(self, cid):
        res = self.answer(cid, "a")
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["status"], "answered")

    def refused(self, cid, *words):
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"], res)
        for w in words:
            self.assertIn(w, self.text(res))
        self.assertEqual(self.rows()[cid]["status"], "open")
        return self.text(res)

    def tool(self, name, args):
        os.environ["FLEET_NAME"] = ASKER
        try:
            return mesh.call_tool(name, args)
        finally:
            os.environ.pop("FLEET_NAME", None)


class TestPickOnBitbucket(HostBase):
    """The issue's acceptance: a plain owner/repo#N subject, as calls already open have."""

    def test_unchanged_goes_through_and_gh_is_never_called(self):
        cid = self.open_call(headSha=H1, state="open")
        self.assertNotIn("host", self.rows()[cid]["subject"])
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")
        self.assertEqual(self.seen, [BB])  # one read: no comments, statuses or user lookup

    def test_full_sha_pin_matches_the_short_hash(self):
        self.passes(self.open_call(headSha=H1 + "0" * 28, state="OPEN"))

    def test_new_head_is_refused_as_moved(self):
        cid = self.open_call(headSha=H1, state="open")
        self.bb(head=H2)
        self.refused(cid, "subject moved: head %s -> %s" % (H1[:7], H2[:7]))

    def test_new_state_is_refused_as_moved(self):
        for raw, shown in (("MERGED", "merged"), ("DECLINED", "declined"), ("SUPERSEDED", "declined")):
            self.bb()
            cid = self.open_call(headSha=H1, state="open")
            self.bb(state=raw)
            self.refused(cid, "subject moved: state open -> %s" % shown)
        self.assertEqual(self.gh_calls(), "")

    def test_unreadable_host_is_refused_naming_bitbucket(self):
        cid = self.open_call(headSha=H1, state="open")
        self.code = 401
        text = self.refused(cid, "could not be re-read", "Bitbucket", "HTTP 401")
        self.assertNotIn("gh pr view", text)
        self.assertNotIn("GitHub", text)
        self.assertNotIn("tok-example", text)
        self.assertEqual(self.gh_calls(), "")

    def test_rate_limit_and_missing_credential_are_refusals_too(self):
        cid = self.open_call(headSha=H1, state="open")
        self.code = 429
        self.refused(cid, "Bitbucket", "rate limit")
        self.code = None
        os.environ.pop("HOST_TEST_TOKEN")
        self.refused(cid, "Bitbucket", "HOST_TEST_TOKEN")

    def test_an_answer_without_a_state_or_head_is_not_a_pass(self):
        cid = self.open_call(headSha=H1)
        for body in ({}, {"state": "OPEN"}, {"source": {"commit": {"hash": H1}}}):
            self.routes[BB] = body
            self.refused(cid, "could not be re-read", "Bitbucket")

    def test_hand_pinned_review_is_not_compared(self):
        self.passes(self.open_call(headSha=H1, state="open", reviewDecision="REVIEW_REQUIRED"))


class TestOtherReaders(HostBase):
    def test_open_without_a_head_pins_from_bitbucket(self):
        cid = self.open_call()
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["headSha"], subj["state"], subj["host"]), (H1, "open", "bitbucket"))
        self.assertEqual(self.gh_calls(), "")

    def test_open_that_cannot_be_read_names_the_host(self):
        self.code = 403
        res = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS, "subject": {"ref": REF}})
        self.assertTrue(res["isError"], res)
        self.assertIn("Bitbucket", self.text(res))
        self.assertNotIn("gh pr view", self.text(res))

    def test_refresh_repins(self):
        cid = self.open_call(hours=5, headSha=H1, state="open")
        self.bb(head=H2)
        res = self.tool("decision_refresh", {"id": cid})
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], H2)
        self.passes(cid)

    def test_revise_repins(self):
        cid = self.open_call(headSha=H1, state="open")
        self.bb(head=H2)
        res = self.tool("decision_revise", {"id": cid, "question": TT.PRQ + " Two findings now.", "why": "new commit"})
        self.assertFalse(res["isError"], res)
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], H2)
        self.assertEqual(self.gh_calls(), "")

    def test_desk_check_and_fleet_decisions_pick(self):
        cid = self.open_call(headSha=H1, state="open")
        self.run_ok([TD.DESK, "take", cid, ASKER])
        check = [TD.DESK, "check", cid, "a"]
        if hasattr(mesh, "decision_version"):
            check.extend(("--version", mesh.decision_version(mesh.get_decision(cid))))
        self.assertIn("re-checked: unchanged", self.run_ok(check).stdout)
        self.bb(head=H2)
        p = self.sh(check)
        self.assertEqual(p.returncode, 4, p.stdout + p.stderr)
        self.bb()

        def pick_from_card():
            state = json.loads(self.fleet("state", "--json").stdout)
            card = next(card for card in state["open"] if card["id"] == cid)
            version = card.get("pickVersion")
            binding = ["--version", version] if version else []
            return self.fleet("pick", cid, *binding, "a")

        p = pick_from_card()
        self.assertNotEqual(p.returncode, 0)
        self.assertRegex(p.stderr + p.stdout, r"tracked facts changed|has changed facts")
        refreshed = self.tool("decision_refresh", {"id": cid})
        self.assertFalse(refreshed["isError"], refreshed)
        p = pick_from_card()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.gh_calls(), "")

    def test_watch_recheck_refreshes_an_unchanged_one(self):
        W = _load("fleet_watch_t405", os.path.join(ROOT, "lib", "fleet_watch.py"))
        cid = self.open_call(hours=5, headSha=H1, state="open")
        W.Engine(self.state, {})._stale([], datetime.datetime.now(datetime.timezone.utc), {})
        self.assertEqual(self.rows()[cid].get("refreshedBy"), "WATCH")
        self.assertEqual(self.gh_calls(), "")


class TestWhichHost(HostBase):
    def test_pr_loop_registry_names_the_host(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        self.loop(REF, "bitbucket")
        self.passes(self.open_call(headSha=H1, state="open"))
        self.assertEqual(self.gh_calls(), "")

    def test_host_on_the_subject_wins_and_survives_a_refresh(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        cid = self.open_call(headSha=H1, state="open", host="bitbucket")
        self.assertFalse(self.tool("decision_refresh", {"id": cid})["isError"])
        self.assertFalse(self.tool("decision_refresh", {"id": cid, "subject": {"ref": REF, "headSha": H1}})["isError"])
        self.assertEqual(self.rows()[cid]["subject"]["host"], "bitbucket")
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")

    def test_explicit_github_wins_over_the_config(self):
        self.passes(self.open_call(host="github"))
        self.assertIn("view", self.gh_calls())
        self.assertEqual(self.seen, [])

    def test_unknown_host_is_refused_at_open(self):
        res = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS,
                                          "subject": {"ref": REF, "headSha": H1, "host": "svn"}})
        self.assertTrue(res["isError"], res)
        self.assertIn("svn", self.text(res))

    def test_registered_host_with_no_entry_says_what_is_missing(self):
        self.hosts({"kind": "github"})
        self.loop(REF, "bitbucket")
        text = self.refused(self.open_call(headSha=H1, state="open"), "Bitbucket", "prSweep.hosts")
        self.assertNotIn("gh pr view", text)
        self.assertEqual(self.gh_calls(), "")

    def test_loop_on_a_host_the_kit_cannot_read_is_not_github(self):
        self.loop(REF, "gitea")
        self.refused(self.open_call(headSha=H1, state="open"), "gitea", "without a subject")
        self.assertEqual((self.gh_calls(), self.seen), ("", []))

    def test_loop_goal_tells_the_lane_its_host(self):
        prl = _load("fleet_pr_loop_t405", os.path.join(ROOT, "lib", "fleet_pr_loop.py"))
        p4 = {h: json.dumps(prl.goal_doc(REF, "reviewer", ASKER, host=h)["phases"][3]) for h in ("github", "bitbucket")}
        self.assertIn('host: \\"bitbucket\\"}`', p4["bitbucket"])
        self.assertNotIn("host: ", p4["github"])

    def test_repo_listed_on_two_hosts_is_not_guessed(self):
        self.hosts({"kind": "github", "repos": ["acme/widget"]}, self.bitbucket())
        self.refused(self.open_call(headSha=H1, state="open"), "subject.host", "GitHub", "Bitbucket")
        self.assertEqual((self.gh_calls(), self.seen), ("", []))

    def test_unlisted_repo_is_read_on_github_and_a_failure_says_what_to_do(self):
        self.hosts(self.bitbucket(repos=["acme/other"]))
        cid = self.open_call()
        open(self.gh + ".fail", "w").close()
        self.refused(cid, "gh pr view", "subject.host")
        os.unlink(self.gh + ".fail")
        self.passes(cid)
        self.assertEqual(self.seen, [])

    def test_accepted_list_entry_and_github_owners_before_it(self):
        os.makedirs(os.path.join(self.state, "watch"), exist_ok=True)
        with open(os.path.join(self.state, "watch", "accepted-repos.json"), "w") as f:
            json.dump({"default": "human-example", "accounts": {"human-example": ["acme/widget"]}}, f)
        self.hosts(self.bitbucket(repos="accepted"), self.bitbucket(name="bb2", repos=["acme/other"]))
        cid = self.open_call()
        self.assertEqual(self.rows()[cid]["subject"]["host"], "bitbucket")
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")
        self.seen[:] = []
        self.hosts({"kind": "github", "owners": ["acme"]}, self.bitbucket(repos="accepted"))
        self.passes(self.open_call())
        self.assertEqual(self.seen, [])

    def test_shared_accepted_list_does_not_take_a_github_pr(self):
        os.makedirs(os.path.join(self.state, "watch"), exist_ok=True)
        with open(os.path.join(self.state, "watch", "accepted-repos.json"), "w") as f:
            json.dump({"default": "human-example", "accounts": {"human-example": ["acme/widget"],
                                                                "bb-example": ["acme/widget"]}}, f)
        self.hosts({"kind": "github"}, self.bitbucket(repos="accepted"))
        self.passes(self.open_call())
        self.assertEqual(self.seen, [])
        self.hosts({"kind": "github"}, self.bitbucket(repos="accepted", account="bb-example"))
        self.passes(self.open_call())
        self.assertEqual(set(self.seen), {BB})

    def test_three_parts_that_fit_ado_and_gitlab_are_not_guessed(self):
        self.hosts(self.gitlab(), self.ado())
        cid = self.open_pr_call(subject={"ref": "acme/sub/widget#3", "headSha": TT.HEAD1, "state": "open"})
        self.refused(cid, "subject.host", "GitLab", "Azure DevOps")
        self.assertEqual((self.gh_calls(), self.seen), ("", []))

    def test_entry_name_picks_one_of_two(self):
        self.hosts(self.bitbucket(name="one", repos=["acme/a"], api=self.url + "/wrong"),
                   self.bitbucket(name="two", repos=["acme/b"]))
        cid = self.open_call(headSha=H1, state="open", host="two")
        self.assertFalse(self.tool("decision_refresh", {"id": cid})["isError"])
        self.assertEqual(self.rows()[cid]["subject"]["host"], "two")
        self.passes(cid)
        res = self.tool("decision_open", {"question": TT.PRQ, "options": TT.PR_OPTS,
                                          "subject": {"ref": REF, "headSha": H1, "host": "bitbucket"}})
        self.assertTrue(res["isError"], res)
        self.assertIn("entry's name", self.text(res))

    def test_named_github_entry_still_compares_the_review(self):
        self.hosts({"kind": "github", "name": "work"})
        now = stale.read_subject("acme/widget#12", "work")
        self.assertEqual(now["host"], "github")
        self.assertTrue(stale.subject_moved({"reviewDecision": "SOMETHING_ELSE"}, now))

    def test_gitlab(self):
        self.hosts(self.gitlab())
        self.routes[GL] = {"state": "opened", "sha": TT.HEAD1}
        cid = self.open_call(headSha=TT.HEAD1, state="opened", host="gitlab")
        self.passes(cid)
        self.routes[GL_SUB] = {"state": "opened", "sha": TT.HEAD1}
        cid = self.open_pr_call(subject={"ref": "acme/sub/widget#3"})  # a subgroup path is never GitHub
        self.routes[GL_SUB] = {"state": "closed", "sha": TT.HEAD1}
        self.refused(cid, "subject moved: state open -> declined")
        self.assertEqual(self.gh_calls(), "")

    def test_azure_devops(self):
        self.hosts(self.gitlab(), self.ado())
        self.routes[ADO] = {"status": "active", "lastMergeSourceCommit": {"commitId": TT.HEAD1}}
        cid = self.open_pr_call(subject={"ref": "acme/proj/widget#5", "headSha": TT.HEAD1, "state": "active"})
        self.routes[ADO]["lastMergeSourceCommit"] = {"commitId": TT.HEAD2}
        self.refused(cid, "subject moved: head abc1234 -> def5678")
        self.code = 401
        self.refused(cid, "Azure DevOps", "HTTP 401")
        self.code = None
        self.routes[ADO]["lastMergeSourceCommit"] = {"commitId": TT.HEAD1}
        self.refused(cid, "tracked facts changed")
        refreshed = self.tool("decision_refresh", {"id": cid})
        self.assertFalse(refreshed["isError"], refreshed)
        self.passes(cid)
        self.assertEqual(self.gh_calls(), "")


if __name__ == "__main__":
    unittest.main()
