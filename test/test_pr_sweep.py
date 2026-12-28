#!/usr/bin/env python3
"""Issue #206: WATCH sweeps the human's own PRs (review requests and authored PRs) on GitHub and Bitbucket, plus
assigned tickets, and hands the pending ones to DECIDE, which forwards them to ROUTE for `fleet pr-loop sweep`.

Stub hosts only: a fake `gh` on PATH for GitHub, an in-process HTTP server for Bitbucket Cloud. Every test uses a
temp FLEET_STATE. Every positive check has a control that must differ."""
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

ME_GH = "human-example"
# issue #354: every repo these fixtures use is on prSweep.repos (the sweep reads only listed repos)
REPOS = ["acme/widget", "ws/app", "ws/missing", "sub/svc", "grp/sub/svc", "org-example/proj-example/app",
         "org-example/proj-example/other", "proj-example/app", "proj-example/other"]
ME_BB = "{11111111-1111-1111-1111-111111111111}"
OTHER_BB = "{22222222-2222-2222-2222-222222222222}"
HEAD_GH = "a" * 40
HEAD_BB = "b" * 12

# GitHub: acme/widget#12 asks for my review; I have not reviewed it yet
GQL = {"data": {"repository": {"pullRequest": {
    "url": "https://github.com/acme/widget/pull/12", "state": "OPEN", "merged": False, "title": "Add a cache",
    "body": "", "headRefName": "feature/cache", "headRefOid": HEAD_GH, "author": {"login": "dev-example"},
    "reviewRequests": {"nodes": [{"requestedReviewer": {"login": ME_GH}}]},
    "reviews": {"nodes": []}, "reviewThreads": {"nodes": []}, "comments": {"nodes": []},
    "commits": {"nodes": [{"commit": {"oid": HEAD_GH, "statusCheckRollup": {"state": "SUCCESS"}}}]}}}}}
SEARCH = {
    "review-requested:@me": {"items": [{"repository_url": "https://api.github.com/repos/acme/widget", "number": 12}]},
    "author:@me": {"items": []},
    "reviewed-by:@me": {"items": []},
    "assignee:@me": {"items": [{"repository_url": "https://api.github.com/repos/acme/widget", "number": 40,
                                "title": "Flaky \"cache\" test", "html_url": "https://github.com/acme/widget/issues/40",
                                "updated_at": "2026-11-30T10:00:00Z"}]},
}

# Bitbucket: ws/app#7 is mine; a reviewer asked a question I have not answered
BB = {
    "/2.0/user": {"uuid": ME_BB, "account_id": "acct-me", "nickname": "human-example"},
    "/2.0/repositories/ws/app/pullrequests": {"values": [{"id": 7}], "pagelen": 50},
    "/2.0/repositories/ws/app/pullrequests/7": {
        "id": 7, "state": "OPEN", "title": "Retry the upload", "author": {"uuid": ME_BB},
        "source": {"branch": {"name": "feature/retry"}, "commit": {"hash": HEAD_BB}},
        "links": {"html": {"href": "https://bitbucket.org/ws/app/pull-requests/7"}},
        "reviewers": [{"uuid": OTHER_BB}],
        "participants": [{"user": {"uuid": OTHER_BB}, "role": "REVIEWER", "approved": False, "state": None,
                          "participated_on": "2026-11-30T09:00:00Z"}]},
    "/2.0/repositories/ws/app/pullrequests/7/comments": {"values": [
        {"id": 501, "user": {"uuid": OTHER_BB}, "created_on": "2026-11-30T09:00:00Z",
         "content": {"raw": "why retry three times?"}}]},
    "/2.0/repositories/ws/app/pullrequests/7/statuses": {"values": [{"state": "SUCCESSFUL"}]},
    "/2.0/repositories/ws/app/pullrequests/7/tasks": {"values": []},
}


# GitLab: grp/sub/svc!3 asks for my review (nested group path); a reviewer note on it is not mine to answer yet
GL_MR = "/api/v4/projects/grp%2Fsub%2Fsvc/merge_requests/3"
GL = {
    "/api/v4/user": {"id": 42, "username": "human-example"},
    "/api/v4/merge_requests?author_id": [],
    "/api/v4/merge_requests?reviewer_id": [{"iid": 3, "references": {"full": "grp/sub/svc!3"}}],
    GL_MR: {"iid": 3, "state": "opened", "title": "Bump the client", "sha": "d" * 40,
            "author": {"username": "dev-example"}, "reviewers": [{"username": "human-example"}],
            "web_url": "https://gitlab.example/grp/sub/svc/-/merge_requests/3", "source_branch": "bump",
            "detailed_merge_status": "mergeable", "head_pipeline": {"status": "success"},
            "description": "- [x] tests\n- [ ] changelog"},
    GL_MR + "/approvals": {"approved_by": []},
    GL_MR + "/discussions": [
        {"id": "d1", "individual_note": True, "notes": [{"id": 9, "system": True, "body": "requested review",
                                                         "author": {"username": "dev-example"}}]}],
}
BB.update(GL)

# Azure DevOps (issue #262): org-example/proj-example. PR 21 is mine (a reviewer asked a question, the build passed);
# PR 22 asks for my review. The creator search and the reviewer search both return 21, so discover must dedupe.
ME_ADO = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER_ADO = "bbbbbbbb-0000-4000-8000-000000000002"
ADO_TOKEN = "tok-ado-secret-example"
ADO_P = "/org-example/proj-example/_apis/git"
ADO_PR21 = ADO_P + "/repositories/app/pullRequests/21"
ADO_PR22 = ADO_P + "/repositories/app/pullRequests/22"
_ADO_REPO = {"id": "cccccccc-0000-4000-8000-000000000003", "name": "app",
             "project": {"id": "dddddddd-0000-4000-8000-000000000004", "name": "proj-example"},
             "webUrl": "https://ado.example/org-example/proj-example/_git/app"}
ADO = {
    "/org-example/_apis/connectionData": {"authenticatedUser": {"id": ME_ADO, "providerDisplayName": "Human Example",
                                                                 "properties": {"Account": {"$value": "human@example.com"}}}},
    ADO_P + "/pullrequests?creatorId": {"value": [{"pullRequestId": 21, "repository": _ADO_REPO}], "count": 1},
    ADO_P + "/pullrequests?reviewerId": {"value": [{"pullRequestId": 21, "repository": _ADO_REPO},
                                                   {"pullRequestId": 22, "repository": _ADO_REPO},
                                                   {"pullRequestId": 23, "repository": dict(_ADO_REPO, name="other")}],
                                         "count": 3},
    ADO_PR21: {"pullRequestId": 21, "status": "active", "title": "Retry the export", "isDraft": False,
               "createdBy": {"id": ME_ADO, "displayName": "Human Example"},
               "sourceRefName": "refs/heads/feature/retry", "lastMergeSourceCommit": {"commitId": "e" * 40},
               "repository": _ADO_REPO,
               "reviewers": [{"id": OTHER_ADO, "displayName": "Dev Example", "vote": -5, "isContainer": False}]},
    ADO_PR21 + "/threads": {"value": [
        {"id": 7, "status": None, "isDeleted": False, "comments": [
            {"id": 1, "parentCommentId": 0, "author": {"id": OTHER_ADO}, "commentType": "system",
             "content": "Dev Example voted -5", "publishedDate": "2026-11-30T08:00:00Z"}]},
        {"id": 8, "status": "active", "isDeleted": False, "threadContext": {"filePath": "/src/export.py"},
         "comments": [{"id": 1, "parentCommentId": 0, "author": {"id": OTHER_ADO}, "commentType": "text",
                       "content": "why retry three times?", "publishedDate": "2026-11-30T09:00:00Z"}]},
        {"id": 9, "status": "fixed", "isDeleted": False, "threadContext": None, "comments": [
            {"id": 1, "parentCommentId": 0, "author": {"id": OTHER_ADO}, "commentType": "text",
             "content": "typo in the title", "publishedDate": "2026-11-30T09:01:00Z"},
            {"id": 2, "parentCommentId": 1, "author": {"id": ME_ADO}, "commentType": "text",
             "content": "fixed", "publishedDate": "2026-11-30T09:02:00Z"}]}]},
    ADO_PR21 + "/statuses": {"value": [{"state": "succeeded", "context": {"name": "ci", "genre": "build"}}]},
    ADO_PR22: {"pullRequestId": 22, "status": "active", "title": "Bump the client", "isDraft": False,
               "createdBy": {"id": OTHER_ADO, "displayName": "Dev Example"},
               "sourceRefName": "refs/heads/bump", "lastMergeSourceCommit": {"commitId": "f" * 40},
               "repository": _ADO_REPO,
               "reviewers": [{"id": ME_ADO, "displayName": "Human Example", "vote": 0, "isContainer": False}]},
    ADO_PR22 + "/threads": {"value": []},
    ADO_PR22 + "/statuses": {"value": []},
    "/org-example/proj-example/_apis/build/builds": {"value": [{"status": "completed", "result": "failed"}]},
    # tickets: WIQL ids, then the batch for their fields (both POSTs)
    "POST /org-example/proj-example/_apis/wit/wiql": {"workItems": [{"id": 101}, {"id": 102}]},
    "POST /org-example/proj-example/_apis/wit/workitemsbatch": {"value": [
        {"id": 101, "fields": {"System.Title": "Flaky \"export\" test", "System.ChangedDate": "2026-11-30T10:00:00.12Z"}},
        {"id": 102, "fields": {"System.Title": "Docs for retry", "System.ChangedDate": "2026-11-29T10:00:00Z"}}]},
}
BB.update(ADO)


# Issue #842: GitHub answers only the fields a query selects; the PR fake drops isDraft when the query does not ask.
GQL_PR = r'''import json, os, sys
d = json.load(open(os.path.join(os.environ["FLEET_STATE"], "gql.json")))
query = next((x for x in sys.argv[1:] if x.startswith("query=")), "")
if "isDraft" not in query:
    ((d.get("data") or {}).get("repository") or {}).get("pullRequest", {}).pop("isDraft", None)
print(json.dumps(d))
'''

# Issue #281: the sweep's one GraphQL search request per account, answered from the same search-*.json files the
# REST searches read. A PR node's updatedAt is a hash of gql.json, so any change to the PR re-reads its snapshot.
GQL_SEARCH = r'''import hashlib, json, os, re, sys
S = os.environ["FLEET_STATE"]
a = sys.argv[1:]
stamp = hashlib.sha256(open(os.path.join(S, "gql.json"), "rb").read()).hexdigest()[:12]
pr = json.load(open(os.path.join(S, "gql.json")))["data"]["repository"]["pullRequest"]
head = pr.get("headRefOid")
query = next((x for x in a if x.startswith("query=")), "")
data = {}
for i, x in enumerate(a):
    if x == "-f" and i + 1 < len(a) and re.match(r"q[a-z]=", a[i + 1]):
        k, v = a[i + 1].split("=", 1)
        role = re.search(r"(review-requested|reviewed-by|author|assignee):", v).group(1)
        items = json.load(open(os.path.join(S, "search-%s.json" % role))).get("items") or []
        nodes = []
        for it in items:
            repo = re.search(r"/repos/([^/]+/[^/]+)$", it["repository_url"]).group(1)
            n = {"number": it["number"], "repository": {"nameWithOwner": repo}}
            if role == "assignee":
                n.update(title=it.get("title"), url=it.get("html_url"), updatedAt=it.get("updated_at"))
            else:
                n.update(updatedAt=stamp, headRefOid=head)
                if "isDraft" in query:  # issue #842: only a field the search selects is answered
                    n["isDraft"] = bool(pr.get("isDraft"))
            nodes.append(n)
        data[k] = {"nodes": nodes}
print(json.dumps({"data": data}))
'''


def read(path):
    with open(path) as f:
        return f.read()


def jsonl(path):
    return [json.loads(ln) for ln in read(path).splitlines() if ln.strip()]


def write_exe(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class _BB(http.server.BaseHTTPRequestHandler):
    routes = BB
    seen = []

    posts = []
    status = None  # (code, content-type, raw) forces every answer, for the credential-leak cases

    def do_GET(self):  # noqa: N802
        u = urllib.parse.urlsplit(self.path)
        _BB.seen.append((u.path, self.headers.get("Authorization") or ""))
        q = urllib.parse.parse_qs(u.query)
        if _BB.status:
            return self._send(*_BB.status)
        if u.path == "/api/v4/merge_requests":  # GitLab's one global list: which filter is the route
            body = self.routes.get(u.path + ("?author_id" if "author_id" in q else "?reviewer_id"))
        elif u.path == ADO_P + "/pullrequests":  # ADO's one project list: creator or reviewer search
            if q.get("$skip", ["0"]) != ["0"]:
                body = {"value": [], "count": 0}
            else:
                body = self.routes.get(u.path + ("?creatorId" if "searchCriteria.creatorId" in q else
                                                 "?reviewerId" if "searchCriteria.reviewerId" in q else "?none"))
        elif u.path.startswith("/api/v4/") and q.get("page", ["1"]) != ["1"]:
            body = []  # GitLab pages: everything fits on page 1
        else:
            body = self.routes.get(u.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self._send(200, "application/json", json.dumps(body).encode())

    def do_POST(self):  # noqa: N802
        u = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(n).decode() or "null")
        _BB.seen.append((u.path, self.headers.get("Authorization") or ""))
        _BB.posts.append((u.path, urllib.parse.parse_qs(u.query), payload))
        if _BB.status:
            return self._send(*_BB.status)
        body = self.routes.get("POST " + u.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self._send(200, "application/json", json.dumps(body).encode())

    def _send(self, code, ctype, raw):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class SweepCase(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="prsweep-test-")
        self.bin = os.path.join(self.state, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(GQL, f)
        for k, v in SEARCH.items():
            with open(os.path.join(self.state, "search-%s.json" % k.split(":")[0]), "w") as f:
                json.dump(v, f)
        write_exe(os.path.join(self.bin, "gh"), "\n".join([
            "#!/usr/bin/env bash",
            'printf "%s\\n" "$*" >> "$FLEET_STATE/gh.log"',
            'a="$*"; printf "tok=%s|%s\\n" "${GH_TOKEN:-}" "${a//$\'\\n\'/ }" >> "$FLEET_STATE/gh-tok.log"',
            'case "$*" in',
            '  "auth token --user work-example"|"auth token --user %s") echo tok-from-account ;;' % ME_GH,
            '  *"api user"*) echo %s ;;' % ME_GH,
            '  *"api graphql"*"search(query"*) python3 "$FLEET_STATE/gql-search.py" "$@" ;;',
            '  *"api graphql"*) python3 "$FLEET_STATE/gql-pr.py" "$@" ;;',
            '  *"review-requested:@me"*) cat "$FLEET_STATE/search-review-requested.json" ;;',
            '  *"author:@me"*) cat "$FLEET_STATE/search-author.json" ;;',
            '  *"reviewed-by:@me"*) cat "$FLEET_STATE/search-reviewed-by.json" ;;',
            '  *"assignee:@me"*) cat "$FLEET_STATE/search-assignee.json" ;;',
            '  *) echo "unexpected gh call: $*" >&2; exit 1 ;;',
            "esac", ""]))
        with open(os.path.join(self.state, "gql-search.py"), "w") as f:
            f.write(GQL_SEARCH)
        with open(os.path.join(self.state, "gql-pr.py"), "w") as f:
            f.write(GQL_PR)
        _BB.seen = []
        _BB.posts = []
        _BB.status = None
        write_exe(os.path.join(self.bin, "ado-token"), "#!/bin/sh\necho %s\n" % ADO_TOKEN)
        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), _BB)
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1})
        self.thread.start()
        self.api = "http://127.0.0.1:%d/2.0" % self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=10)
        shutil.rmtree(self.state, ignore_errors=True)

    def env(self, **kw):
        e = dict(os.environ)
        for k in ("GH_TOKEN", "FLEET_ROLE", "FLEET_BIN", "FLEET_NAME", "FLEET_DECIDE", "FLEET_ROUTE", "FLEET_LEARN", "TMUX"):
            e.pop(k, None)
        e.update({"FLEET_STATE": self.state, "PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
                  "BB_TEST_TOKEN": "tok-example", "FLEET_PR_SWEEP_GAP_SEC": "0"})
        e.update(kw)
        return e

    def sweep_cfg(self, **kw):
        ps = {"everyMin": 15,
              "hosts": [{"kind": "github", "name": "gh"},
                        {"kind": "bitbucket", "name": "bb", "api": self.api, "repos": ["ws/app"],
                         "auth": {"type": "basic", "user": "human-example", "token": "env:BB_TEST_TOKEN"}}],
              "tickets": [{"kind": "github", "name": "gh-issues"}], "repos": list(REPOS)}
        ps.update(kw)
        return ps

    def write_watch(self, ps):
        # issue #355: these tests pin the per-PR lane path (flag off), which must stay as before; the flag-on path is
        # test/test_watch_babysits.py
        ps = dict(ps) if isinstance(ps, dict) else ps
        if isinstance(ps, dict):
            ps.setdefault("watchBabysits", False)
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]}, "prSweep": ps}, f)

    def run_watch(self, *extra):
        return subprocess.run([FLEET, "watch", "run", "--once", "--json"] + list(extra), env=self.env(),
                              capture_output=True, text=True, timeout=60)

    def inbox(self, name):
        p = os.path.join(self.state, "inbox", name + ".jsonl")
        return jsonl(p) if os.path.exists(p) else []

    def texts(self, name):
        return "\n".join(m.get("text") or "" for m in self.inbox(name))


class TestRepoAllowlist(SweepCase):
    """Issue #354: discover reads only PRs in prSweep.repos; no list = nothing, never everything."""

    def run_discover(self, ps):
        cfg = os.path.join(self.state, "ps.json")
        with open(cfg, "w") as f:
            json.dump(ps, f)
        return subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg], env=self.env(), capture_output=True,
                              text=True, timeout=60)

    def test_only_listed_repos_are_snapshotted_and_the_rest_suggested(self):
        r = self.run_discover(self.sweep_cfg(repos=["ws/app"]))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("PENDING ws/app#7 host=bitbucket", r.stdout)
        self.assertNotIn("acme/widget#12", r.stdout)
        self.assertIn("OFFLIST 1 PR(s)", r.stdout)
        self.assertIn("SUGGEST acme/widget", r.stdout)
        self.assertIn("OK 1 PRs, 1 pending", r.stdout)
        snap = r.stdout.split("snapshots in ")[1].split(" ")[0]
        self.assertEqual([s["pr"]["key"] for s in jsonl(snap)], ["ws/app#7"])  # filtered before the snapshot

    def test_missing_or_empty_list_is_zero_prs_and_no_error(self):
        for ps in (self.sweep_cfg(repos=[]), {k: v for k, v in self.sweep_cfg().items() if k != "repos"}):
            r = self.run_discover(ps)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertIn("NOLIST ", r.stdout)
            self.assertIn("OK 0 PRs, 0 pending", r.stdout)
            self.assertIn(" 0 errors", r.stdout)
            self.assertNotIn("PENDING ", r.stdout)
            self.assertIn("SUGGEST acme/widget", r.stdout)
            self.assertIn("SUGGEST ws/app", r.stdout)

    def test_discover_with_config_never_opens_a_call(self):
        self.run_discover(self.sweep_cfg(repos=[]))
        self.assertNotIn("Babysit PRs", self.texts("DECIDE"))

    def test_sweep_skips_off_list_prs_and_starts_nothing(self):
        r = self.run_discover(self.sweep_cfg())
        snap = r.stdout.split("snapshots in ")[1].split(" ")[0]
        self.write_watch(self.sweep_cfg(repos=["zz/unrelated"]))  # the box list moved since the snapshot
        s = subprocess.run([FLEET, "pr-loop", "sweep", snap], env=self.env(), capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(s.returncode, 0, s.stderr + s.stdout)
        self.assertIn("SKIP acme/widget#12 off-list repo=acme/widget", s.stdout)
        self.assertIn("SKIP ws/app#7 off-list repo=ws/app", s.stdout)
        self.assertNotIn("START", s.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.state, "pr-loop", "acme_widget_12")))

    def test_sweep_refuses_with_no_box_list(self):
        r = self.run_discover(self.sweep_cfg())
        snap = r.stdout.split("snapshots in ")[1].split(" ")[0]
        self.write_watch({k: v for k, v in self.sweep_cfg().items() if k != "repos"})
        s = subprocess.run([FLEET, "pr-loop", "sweep", snap], env=self.env(), capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(s.returncode, 3, s.stderr + s.stdout)
        self.assertIn("REFUSED sweep", s.stderr + s.stdout)


class TestWatchSweep(SweepCase):
    def test_watch_reports_review_request_and_authored_pr_needing_reply(self):
        """The acceptance case: one WATCH run sends DECIDE one PR-SWEEP line naming the GitHub review request
        (as=reviewer) and the Bitbucket PR I authored that waits on my reply (as=author), plus a TASK-CANDIDATE
        for the assigned ticket. Nothing goes to ROUTE straight from WATCH."""
        self.write_watch(self.sweep_cfg())
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        out = json.loads(r.stdout)
        sweep = out.get("prSweep")
        self.assertIsInstance(sweep, dict, out)
        self.assertEqual((sweep["prs"], sweep["pending"], sweep["errors"]), (2, 2, 0), sweep)
        decide = self.texts("DECIDE")
        print("\nDECIDE inbox after one WATCH run:\n" + decide)
        lines = [ln for ln in decide.splitlines() if ln.startswith("PR-SWEEP ")]
        self.assertEqual(len(lines), 1, decide)
        self.assertIn("acme/widget#12(as=reviewer,host=github)", lines[0])
        self.assertIn("ws/app#7(as=author,host=bitbucket)", lines[0])
        self.assertIn("file=%s" % sweep["file"], lines[0])
        self.assertIn('TASK-CANDIDATE ticket:acme/widget#40 acme/widget#40 "Flaky \'cache\' test" '
                      'https://github.com/acme/widget/issues/40', decide)
        self.assertEqual(self.inbox("ROUTE"), [])  # WATCH never addresses ROUTE
        # the snapshot file is what `fleet pr-loop sweep` reads: both PRs, each tagged with its host
        snaps = jsonl(sweep["file"])
        self.assertEqual(sorted((s["pr"]["key"], s["pr"]["host"]) for s in snaps),
                         [("acme/widget#12", "github"), ("ws/app#7", "bitbucket")])
        # Bitbucket got the basic auth from the env reference, and every call was a GET to the stub
        self.assertTrue(_BB.seen and all(a.startswith("Basic ") for _, a in _BB.seen), _BB.seen)
        self.assertNotIn("tok-example", decide)

    def test_second_run_is_quiet_until_something_changes(self):
        self.write_watch(self.sweep_cfg())
        self.assertEqual(self.run_watch().returncode, 0)
        n = len(self.inbox("DECIDE"))
        r = self.run_watch("--force")  # due again, nothing changed: no new line
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.inbox("DECIDE")), n, self.texts("DECIDE"))
        self.assertEqual(json.loads(r.stdout)["prSweep"]["sent"], 0)
        # control: a new head on the GitHub PR makes it news again, and only it
        g = json.loads(json.dumps(GQL))
        pr = g["data"]["repository"]["pullRequest"]
        pr["headRefOid"] = "c" * 40
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        r = self.run_watch("--force")
        new = [m["text"] for m in self.inbox("DECIDE")[n:]]
        self.assertEqual(len(new), 1, new)
        self.assertIn("acme/widget#12(as=reviewer", new[0])
        self.assertNotIn("ws/app#7", new[0])

    def test_not_due_is_skipped(self):
        self.write_watch(self.sweep_cfg())
        self.run_watch()
        log = read(os.path.join(self.state, "gh.log"))
        r = self.run_watch()  # no --force: everyMin has not passed
        self.assertEqual(json.loads(r.stdout)["prSweep"], "skipped")
        self.assertEqual(read(os.path.join(self.state, "gh.log")), log)  # no host was called

    def test_host_failure_is_one_fyi_and_the_other_host_still_reports(self):
        self.write_watch(self.sweep_cfg(hosts=[
            {"kind": "github", "name": "gh"},
            {"kind": "bitbucket", "name": "bb", "api": self.api, "repos": ["ws/missing"],
             "auth": {"type": "basic", "user": "u", "token": "env:BB_TEST_TOKEN"}}]))
        BB["/2.0/repositories/ws/missing/pullrequests/1"] = {}
        try:
            BB["/2.0/repositories/ws/missing/pullrequests"] = {"values": [{"id": 1}]}
            r = self.run_watch()
        finally:
            BB.pop("/2.0/repositories/ws/missing/pullrequests", None)
            BB.pop("/2.0/repositories/ws/missing/pullrequests/1", None)
        self.assertEqual(r.returncode, 0, r.stderr)
        decide = self.texts("DECIDE")
        self.assertIn("acme/widget#12(as=reviewer,host=github)", decide)
        # issue #281: DECIDE gets the host and the error class, never the host's own text
        self.assertRegex(decide, r"FYI WATCH: pr sweep host bb failed: [a-z0-9-]+(\n|$)")
        self.assertNotIn("ws/missing", decide)
        self.assertNotIn("tok-example", decide)

    def test_no_prsweep_block_means_no_sweep(self):
        """Control: a watch.json with sources and no prSweep never calls a PR host."""
        path = os.path.join(self.state, "events.jsonl")
        open(path, "w").close()
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]},
                       "sources": [{"name": "replay", "kind": "command", "argv": ["cat", path]}]}, f)
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("prSweep", json.loads(r.stdout))
        self.assertFalse(os.path.exists(os.path.join(self.state, "gh.log")))
        self.assertEqual(_BB.seen, [])


class TestSweepRunLine(SweepCase):
    """Issue #261: the WATCH loop (`fleet watch run`, the scheduled path, no --once) prints one `pr-sweep` line per
    prSweep pass, plus one per failing host, and never an account, owner or token. Each run is bounded by
    $FLEET_WATCH_MAX_LOOPS=1 and a polling deadline; no fixed sleep."""
    PREFIX = "fleet watch: pr-sweep "

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)

    def run_loop(self, *extra, deadline=60):
        out = os.path.join(self.state, "loop-%d.out" % len(os.listdir(self.state)))
        with open(out, "w") as f:
            p = subprocess.Popen([FLEET, "watch", "run"] + list(extra), env=self.env(FLEET_WATCH_MAX_LOOPS="1"),
                                 stdout=f, stderr=subprocess.STDOUT, text=True)
        end = time.monotonic() + deadline
        while p.poll() is None:  # poll the loop until it exits on its own, bounded
            if time.monotonic() > end:
                p.kill()
                p.wait(timeout=10)
                self.fail("fleet watch run did not stop within %ss:\n%s" % (deadline, read(out)))
            time.sleep(0.1)
        text = read(out)
        self.assertEqual(p.returncode, 0, text)
        return text

    def sweep_lines(self, text):
        return [ln for ln in text.splitlines() if ln.startswith(self.PREFIX)]

    def test_one_line_per_pass_with_the_counts(self):
        self.write_watch(self.sweep_cfg())
        text = self.run_loop()  # due: the first pass sweeps
        lines = self.sweep_lines(text)
        print("\nloop output, pass 1:\n" + text)
        self.assertEqual(len(lines), 1, text)
        st = json.loads(read(os.path.join(self.state, "watch", "pr-sweep.json")))
        self.assertRegex(lines[0], r"^fleet watch: pr-sweep \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ hosts=2 prs=2 pending=2 "
                                   r"sent=2 tickets=1 errors=0 file=\S+$")
        self.assertTrue(lines[0].endswith(" file=" + st["file"]), (lines[0], st["file"]))
        self.assertTrue(os.path.exists(st["file"]))
        # control: not due, so no pass and no line
        text = self.run_loop()
        self.assertEqual(self.sweep_lines(text), [], text)
        # due again (--force): exactly one line; nothing new to send
        text = self.run_loop("--force")
        lines = self.sweep_lines(text)
        self.assertEqual(len(lines), 1, text)
        self.assertIn(" hosts=2 prs=2 pending=2 sent=0 tickets=0 errors=0 ", lines[0])
        # the same lines land in the watch log
        log = read(os.path.join(self.state, "watch", "watch.log"))
        self.assertEqual(log.count(" pr-sweep "), 2, log)

    def test_error_prints_one_line_per_failing_host_without_owner_or_account(self):
        BB["/2.0/repositories/ws/missing/pullrequests"] = {"values": [{"id": 1}]}
        BB["/2.0/repositories/ws/missing/pullrequests/1"] = {}
        try:
            self.write_watch(self.sweep_cfg(hosts=[
                {"kind": "github", "name": "nope", "account": "missing-example"},
                {"kind": "github", "name": "gh"},
                {"kind": "bitbucket", "name": "bb", "api": self.api, "repos": ["ws/missing"],
                 "auth": {"type": "basic", "user": "human-example", "token": "env:BB_TEST_TOKEN"}}], tickets=[]))
            text = self.run_loop()
            # control: the raw error text exists (discover still prints it in the terminal), so the leak checks on
            # the run log and DECIDE below could fail
            cfg = os.path.join(self.state, "ps-control.json")
            with open(cfg, "w") as f:
                json.dump(json.load(open(os.path.join(self.state, "watch.json")))["prSweep"], f)
            raw = subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg], env=self.env(),
                                 capture_output=True, text=True, timeout=60).stdout
        finally:
            BB.pop("/2.0/repositories/ws/missing/pullrequests", None)
            BB.pop("/2.0/repositories/ws/missing/pullrequests/1", None)
        self.assertIn("ws/missing#1", raw)
        print("\nloop output, error pass:\n" + text)
        lines = self.sweep_lines(text)
        self.assertEqual(len(lines), 3, text)
        self.assertRegex(lines[0], r" hosts=3 prs=1 pending=1 sent=1 tickets=0 errors=2 file=")
        self.assertEqual(lines[1], "fleet watch: pr-sweep host nope failed: auth (1 error)")
        self.assertRegex(lines[2], r"^fleet watch: pr-sweep host bb failed: [a-z0-9-]+ \(1 error\)$")
        log = read(os.path.join(self.state, "watch", "watch.log"))
        for out in (text, log):
            out = out.replace(self.state, "STATE")  # file= holds the state dir, and its random name may end in "ws"
            for leak in ("missing-example", "human-example", "ws/", "acme", "tok-example", "tok-from-account"):
                self.assertNotIn(leak, out)
        decide = self.texts("DECIDE")
        for leak in ("missing-example", "ws/missing", "tok-example"):  # issue #281: no raw host text in DECIDE
            self.assertNotIn(leak, decide)
        self.assertIn("FYI WATCH: pr sweep host nope failed: auth", decide)

    def test_json_mode_stays_one_json_document(self):
        self.write_watch(self.sweep_cfg())
        r = self.run_watch()
        out = json.loads(r.stdout)  # no extra text line in --json mode
        self.assertEqual(out["prSweep"]["hosts"], 2)
        self.assertEqual(out["prSweep"]["failedHosts"], [])


class TestSweepReason(unittest.TestCase):
    def test_reasons_are_a_fixed_vocabulary(self):
        import fleet_watch as W
        cases = {
            "gh auth token: nothing for the configured account": "auth",
            "auth: no token": "auth",
            "GET /2.0/repositories/acme/x/pullrequests/1: HTTP 404": "http-404",
            "GET /2.0/user: URLError": "network",
            "gh api: HTTP 401: Bad credentials": "http-401",
            "Command '['gh', 'api', '--user', 'acme']' timed out after 30 seconds": "timeout",
            "no PR host kind 'svn' (github, bitbucket, gitlab)": "bad-config",
            "gh api user: no login": "no-identity",
            "acme/widget#3: something odd from acme": "error",
        }
        for msg, want in cases.items():
            self.assertEqual(W.sweep_reason(msg), want, msg)
        self.assertEqual(W.sweep_lines("skipped"), [])
        self.assertEqual(W.sweep_lines(None), [])


class TestGitlab(SweepCase):
    def gl_cfg(self):
        return self.sweep_cfg(hosts=[{"kind": "gitlab", "name": "gl", "api": self.api.replace("/2.0", "/api/v4"),
                                      "auth": {"type": "bearer", "token": "env:BB_TEST_TOKEN"}}], tickets=[])

    def test_watch_reports_a_gitlab_review_request(self):
        self.write_watch(self.gl_cfg())
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(json.loads(r.stdout)["prSweep"]["errors"], 0, r.stdout)
        self.assertIn("grp/sub/svc#3(as=reviewer,host=gitlab)", self.texts("DECIDE"))
        self.assertTrue(all(a == "Bearer tok-example" for p, a in _BB.seen if p.startswith("/api/v4/")), _BB.seen)

    def test_snapshot_gitlab_maps_the_schema(self):
        cfg = os.path.join(self.state, "ps.json")
        with open(cfg, "w") as f:
            json.dump(self.gl_cfg(), f)
        snap = lambda: subprocess.run([FLEET, "pr-loop", "snapshot", "gitlab", "grp/sub/svc#3", "--config", cfg],
                                      env=self.env(), capture_output=True, text=True, timeout=60)
        r = snap()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        s = json.loads(r.stdout)
        self.assertEqual((s["pr"]["host"], s["pr"]["build"], s["pr"]["reviewers"], s["threads"]),
                         ("gitlab", "passing", ["human-example"], []))  # the system note is not a thread
        self.assertEqual([t["open"] for t in s["tasks"]], [False, True])
        import fleet_pr_loop as P
        ev = P.evaluate(s)
        self.assertEqual((ev["as"], ev["state"]), ("reviewer", "waiting-on-us"), ev)
        first = {x["code"] for x in ev["reasons"]}
        self.assertIn("open-task", first)
        self.assertGreater(len(first), 1, ev)  # a review is owed too, not only the task
        # control: once I approved the head, only the open task is left
        BB[GL_MR + "/approvals"] = {"approved_by": [{"user": {"username": "human-example"}}]}
        try:
            s = json.loads(snap().stdout)
        finally:
            BB[GL_MR + "/approvals"] = {"approved_by": []}
        self.assertEqual(s["myStamp"], {"value": "approved", "sha": "d" * 40})
        self.assertEqual({x["code"] for x in P.evaluate(s)["reasons"]}, {"open-task"}, P.evaluate(s))


class TestIntakeForward(SweepCase):
    def test_decide_intake_forwards_pr_sweep_to_route_once(self):
        line = "PR-SWEEP 1 pending: ws/app#7(as=author,host=bitbucket) file=/tmp/sweep-x.jsonl"
        r = subprocess.run([FLEET, "decisions", "intake", line], env=self.env(), capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        route = self.texts("ROUTE")
        self.assertIn("fleet pr-loop sweep /tmp/sweep-x.jsonl", route)
        self.assertIn("ws/app#7(as=author,host=bitbucket)", route)
        rows = jsonl(os.path.join(self.state, "decisions-log.jsonl"))
        self.assertEqual([x["action"] for x in rows], ["pr-sweep-forward"])
        import fleet_probe_contract as PC
        self.assertEqual(PC.validate_log_row(rows[0]), [], rows[0])
        self.assertEqual(rows[0]["decidedBy"], PC.DECIDED_BY_PROBE)
        # control: the same file again is not forwarded twice
        subprocess.run([FLEET, "decisions", "intake", line], env=self.env(), capture_output=True, text=True,
                       timeout=60)
        self.assertEqual(len(self.inbox("ROUTE")), 1)


class TestDiscoverCli(SweepCase):
    def test_discover_prints_pending_and_tickets(self):
        cfg = os.path.join(self.state, "ps.json")
        with open(cfg, "w") as f:
            json.dump(self.sweep_cfg(), f)
        r = subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg], env=self.env(), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("PENDING acme/widget#12 host=github as=reviewer", r.stdout)
        self.assertIn("PENDING ws/app#7 host=bitbucket as=author", r.stdout)
        self.assertIn("TASK-CANDIDATE ticket:acme/widget#40", r.stdout)
        self.assertIn("OK 2 PRs, 2 pending, 1 tickets, 0 errors", r.stdout)

    def test_discover_snapshots_name_a_draft_only_when_the_host_says_so(self):
        """Issue #786: the sweep's own snapshots carry draft true on GitHub and Bitbucket, so `fleet pr-loop
        sweep` can honor prSweep.reviewDrafts; a ready PR has no draft key, as before (the control)."""
        cfg = os.path.join(self.state, "ps.json")
        with open(cfg, "w") as f:
            json.dump(self.sweep_cfg(), f)

        def drafts():
            out = os.path.join(self.state, "sweep.jsonl")
            r = subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg, "--out", out], env=self.env(),
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            with open(out) as f:
                snaps = [json.loads(line) for line in f if line.strip()]
            return {s["pr"]["key"]: s["pr"].get("draft") for s in snaps}

        self.assertEqual(drafts(), {"acme/widget#12": None, "ws/app#7": None})
        g = json.loads(json.dumps(GQL))
        g["data"]["repository"]["pullRequest"]["isDraft"] = True
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        BB["/2.0/repositories/ws/app/pullrequests/7"]["draft"] = True
        try:
            self.assertEqual(drafts(), {"acme/widget#12": True, "ws/app#7": True})
        finally:
            BB["/2.0/repositories/ws/app/pullrequests/7"].pop("draft")

    def test_snapshot_bitbucket_and_eval(self):
        cfg = os.path.join(self.state, "ps.json")
        with open(cfg, "w") as f:
            json.dump(self.sweep_cfg(), f)
        r = subprocess.run([FLEET, "pr-loop", "snapshot", "bitbucket", "ws/app#7", "--config", cfg],
                           env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        s = json.loads(r.stdout)
        self.assertEqual((s["pr"]["host"], s["pr"]["author"], s["pr"]["headSha"]), ("bitbucket", ME_BB, HEAD_BB))
        self.assertEqual(s["threads"][0]["comments"][0]["body"], "why retry three times?")
        import fleet_pr_loop as P
        ev = P.evaluate(s)
        self.assertEqual((ev["as"], ev["state"], ev["host"]), ("author", "waiting-on-us", "bitbucket"))
        # control: once I replied in the thread, the PR waits on them
        BB["/2.0/repositories/ws/app/pullrequests/7/comments"]["values"].append(
            {"id": 502, "user": {"uuid": ME_BB}, "created_on": "2026-11-30T10:00:00Z", "parent": {"id": 501},
             "content": {"raw": "flaky network, see the issue"}})
        try:
            r = subprocess.run([FLEET, "pr-loop", "snapshot", "bitbucket", "ws/app#7", "--config", cfg],
                               env=self.env(), capture_output=True, text=True, timeout=60)
        finally:
            BB["/2.0/repositories/ws/app/pullrequests/7/comments"]["values"].pop()
        ev = P.evaluate(json.loads(r.stdout))
        self.assertEqual(ev["state"], "waiting-on-them", ev)


    def test_snapshot_bitbucket_app_user_general_comment_is_quiet(self):
        """Issue #256: an app account's general comment is flagged bot in a general thread and waits on nobody."""
        cfg = os.path.join(self.state, "ps.json")
        with open(cfg, "w") as f:
            json.dump(self.sweep_cfg(), f)
        vals = BB["/2.0/repositories/ws/app/pullrequests/7/comments"]["values"]
        saved = list(vals)
        vals[:] = [{"id": 601, "user": {"uuid": "{app-example}", "type": "app_user"},
                    "created_on": "2026-11-30T09:00:00Z", "content": {"raw": "Deploy preview ready"}},
                   {"id": 602, "user": {"uuid": OTHER_BB, "type": "user"}, "created_on": "2026-11-30T09:01:00Z",
                    "inline": {"path": "app.py", "to": 3}, "content": {"raw": "why retry three times?"}}]
        try:
            r = subprocess.run([FLEET, "pr-loop", "snapshot", "bitbucket", "ws/app#7", "--config", cfg],
                               env=self.env(), capture_output=True, text=True, timeout=60)
        finally:
            vals[:] = saved
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        s = json.loads(r.stdout)
        th = {t["id"]: t for t in s["threads"]}
        self.assertEqual((th["601"].get("general"), th["601"]["comments"][0].get("bot")), (True, True))
        self.assertEqual((th["602"].get("general"), th["602"]["comments"][0].get("bot")), (None, None))
        import fleet_pr_loop as P
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us", ev)  # the inline review question still waits
        self.assertEqual([r["text"].split(":")[0] for r in ev["reasons"]], ["thread 602"])


class TestGithubAccount(SweepCase):
    """Issue #247: a github host or ticket entry can name the gh account it sweeps as (`account`, a login) or carry
    an `auth` token reference; every gh read for that entry then runs with that token. No account: gh's own."""

    def tok_lines(self):
        p = os.path.join(self.state, "gh-tok.log")
        return [ln.split("|", 1) for ln in read(p).splitlines()] if os.path.exists(p) else []

    def discover(self, ps, **env):
        cfg = os.path.join(self.state, "ps.json")
        ps = dict(ps, repos=ps.get("repos", list(REPOS)))  # issue #354
        with open(cfg, "w") as f:
            json.dump(ps, f)
        return subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg], env=self.env(**env),
                              capture_output=True, text=True, timeout=60)

    def test_account_entry_runs_every_gh_read_with_that_accounts_token(self):
        # `account` is a gh login (gh auth token --user LOGIN), so it is also who "me" is: no `api user` read
        r = self.discover({"hosts": [{"kind": "github", "name": "work", "account": ME_GH}],
                           "tickets": [{"kind": "github", "name": "work-issues", "account": ME_GH}]})
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("PENDING acme/widget#12 host=github as=reviewer", r.stdout)
        self.assertIn("TASK-CANDIDATE ticket:acme/widget#40", r.stdout)
        reads = [(t, c) for t, c in self.tok_lines() if not c.startswith("auth token")]
        self.assertTrue(any("api graphql" in c for _, c in reads), reads)
        # issue #281: the ticket search rides in the host's one GraphQL search request
        self.assertTrue(any("assignee:" + ME_GH in c for _, c in reads), reads)
        self.assertFalse(any("api user" in c or "search/issues" in c for _, c in reads), reads)
        self.assertEqual({t for t, _ in reads}, {"tok=tok-from-account"}, reads)

    def test_auth_reference_wins_and_no_account_means_ghs_own(self):
        r = self.discover({"hosts": [{"kind": "github", "name": "ref",
                                      "auth": {"type": "bearer", "token": "env:GH_TEST_TOKEN"}}]},
                          GH_TEST_TOKEN="tok-from-env")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual({t for t, _ in self.tok_lines()}, {"tok=tok-from-env"})
        # control: a plain github entry sets no token, so the wrapper / gh picks its own account
        os.remove(os.path.join(self.state, "gh-tok.log"))
        r = self.discover({"hosts": [{"kind": "github", "name": "plain"}]})
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual({t for t, _ in self.tok_lines()}, {"tok="})

    def test_unknown_account_is_one_host_error(self):
        r = self.discover({"hosts": [{"kind": "github", "name": "nope", "account": "missing-example"},
                                     {"kind": "github", "name": "plain"}]})
        self.assertEqual(r.returncode, 1, r.stderr + r.stdout)  # discover exits 1 on any host error
        self.assertIn("ERROR nope: gh auth token", r.stdout)
        self.assertIn("PENDING acme/widget#12", r.stdout)  # the other host still reports


class TestOwnedByLiveLane(SweepCase):
    """Issue #277: a PR a live worker lane opened (the PR ledger's opener, `fleet who-opened`) is that lane's to land.
    discover prints OWNED instead of PENDING, WATCH's PR-SWEEP line leaves it out, and `fleet pr-loop sweep` starts no
    loop lane. A parked or departed opener gives the PR back to normal handling (the controls)."""
    URL = "https://github.com/acme/widget/pull/12"
    OWNER = "worker-example"

    def setUp(self):
        super().setUp()
        g = json.loads(json.dumps(GQL))
        pr = g["data"]["repository"]["pullRequest"]
        pr["author"] = {"login": ME_GH}  # our own PR, its build failing: pending for an author loop
        pr["reviewRequests"] = {"nodes": []}
        pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "FAILURE"
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        for name, items in (("review-requested", []), ("author", SEARCH["review-requested:@me"]["items"]),
                            ("assignee", [])):
            with open(os.path.join(self.state, "search-%s.json" % name), "w") as f:
                json.dump({"items": items}, f)
        self.projects = os.path.join(self.state, "projects")
        os.makedirs(self.projects)
        self.cfg = os.path.join(self.state, "ps.json")
        with open(self.cfg, "w") as f:
            json.dump(self.sweep_cfg(hosts=[{"kind": "github", "name": "gh"}], tickets=[]), f)
        self.write_watch(self.sweep_cfg(hosts=[{"kind": "github", "name": "gh"}], tickets=[]))  # sweep reads its list
        # the real recorder writes the ledger row, so the ledger's own key format is what the sweep must match
        r = self.fleet("pr-ledger", "record", self.URL, "--lane", self.OWNER, "--cli", "claude",
                       "--session", "11111111-2222-3333-4444-555555555555")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)

    def env(self, **kw):
        e = super().env(**kw)
        e.update({"FLEET_CLAUDE_PROJECTS": os.path.join(self.state, "projects"),
                  "FLEET_BIN": os.path.join(ROOT, "test", "fixtures", "pr-loop", "fakefleet"),
                  "FLEET_SIDE_WATCH_SPAWN": "0"})
        return e

    def fleet(self, *args):
        return subprocess.run([FLEET] + list(args), env=self.env(), capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)

    def roster(self, status=None, owner=True):
        d = {"other-example": {"name": "other-example", "cli": "claude", "role": "worker", "status": "live"}}
        if owner:
            d[self.OWNER] = {"name": self.OWNER, "cli": "claude", "role": "worker"}
            if status:
                d[self.OWNER]["status"] = status
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(d, f)

    def discover(self):
        out = os.path.join(self.state, "sweep-%d.jsonl" % len(os.listdir(self.state)))
        r = self.fleet("pr-loop", "discover", "--config", self.cfg, "--out", out)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r.stdout, out

    def launches(self):
        p = os.path.join(self.state, "fake.log")
        return [ln for ln in read(p).splitlines() if ln.startswith("launch ")] if os.path.exists(p) else []

    def test_live_owner_is_owned_and_starts_no_loop(self):
        self.roster()  # no status = live, as the launcher writes it
        out, snaps = self.discover()
        print("\ndiscover, opener live:\n" + out)
        self.assertIn("OWNED acme/widget#12 host=github as=author lane=%s" % self.OWNER, out)
        self.assertNotIn("PENDING acme/widget#12", out)
        self.assertIn("OK 1 PRs, 0 pending, 1 owned, 0 tickets, 0 errors", out)
        r = self.fleet("pr-loop", "sweep", snaps)
        print("sweep, opener live:\n" + r.stdout)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertRegex(r.stdout, r"(?m)^OWNED acme/widget#12 lane=%s as=author " % self.OWNER)
        self.assertEqual(self.launches(), [])
        self.assertNotIn("acme/widget#12", read(os.path.join(self.state, "pr-loops.json"))
                         if os.path.exists(os.path.join(self.state, "pr-loops.json")) else "")

    def _assert_normal(self, label):
        out, snaps = self.discover()
        print("\ndiscover, %s:\n%s" % (label, out))
        self.assertIn("PENDING acme/widget#12 host=github as=author", out)
        self.assertNotIn("OWNED", out)
        self.assertIn("OK 1 PRs, 1 pending, 0 tickets, 0 errors", out)
        r = self.fleet("pr-loop", "sweep", snaps)
        print("sweep, %s:\n%s" % (label, r.stdout))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertRegex(r.stdout, r"(?m)^START acme/widget#12 lane=prl-widget-12 as=author ")
        self.assertEqual(len(self.launches()), 1, self.launches())

    def test_control_parked_owner_gives_the_pr_back(self):
        self.roster("parked")
        self._assert_normal("opener parked")

    def test_control_owner_gone_from_roster_gives_the_pr_back(self):
        self.roster(owner=False)
        self._assert_normal("opener not in the roster")

    def test_watch_pr_sweep_line_counts_only_truly_pending(self):
        self.write_watch(self.sweep_cfg(hosts=[{"kind": "github", "name": "gh"}], tickets=[]))
        self.roster()
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        sweep = json.loads(r.stdout)["prSweep"]
        self.assertEqual((sweep["prs"], sweep["pending"], sweep["owned"], sweep["sent"]), (1, 0, 1, 0), sweep)
        self.assertNotIn("PR-SWEEP", self.texts("DECIDE"))
        # control: the opener parks; the next pass sends the PR to DECIDE as pending
        self.roster("parked")
        r = self.run_watch("--force")
        sweep = json.loads(r.stdout)["prSweep"]
        self.assertEqual((sweep["pending"], sweep["owned"], sweep["sent"]), (1, 0, 1), sweep)
        lines = [ln for ln in self.texts("DECIDE").splitlines() if ln.startswith("PR-SWEEP ")]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("PR-SWEEP 1 pending: acme/widget#12(as=author,host=github)"), lines)

    def test_a_loop_lane_in_the_ledger_is_not_an_owner(self):
        """The loop lane itself may show up in the ledger (it linked the PR); it still gets LIVE, never OWNED."""
        self.roster("parked")
        _out, snaps = self.discover()
        self.assertEqual(self.fleet("pr-loop", "sweep", snaps).returncode, 0)  # starts prl-widget-12 (live)
        os.remove(os.path.join(self.state, "pr-ledger.jsonl"))  # the loop lane is the PR's only (so top) ledger row
        r = self.fleet("pr-ledger", "record", self.URL, "--lane", "prl-widget-12", "--cli", "claude",
                       "--session", "99999999-2222-3333-4444-555555555555")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        r = self.fleet("pr-loop", "sweep", snaps)
        self.assertRegex(r.stdout, r"(?m)^LIVE acme/widget#12 lane=prl-widget-12 ", r.stdout)
        self.assertEqual(len(self.launches()), 1)


class TestAdo(SweepCase):
    """Issue #262: an ado host kind (PRs where I am the author or a reviewer) and an ado ticket kind (work items
    assigned to me). Stub server only; the PAT comes from a cmd: reference and goes out as Basic ":" + PAT."""

    def base(self):
        return self.api.replace("/2.0", "/org-example")

    def ado_host(self, **kw):
        h = {"kind": "ado", "name": "ado", "org": "org-example", "project": "proj-example", "base": self.base(),
             "auth": {"type": "pat", "token": "cmd:%s" % os.path.join(self.bin, "ado-token")}}
        h.update(kw)
        return h

    def ado_ticket(self, **kw):
        t = {"kind": "ado", "name": "ado-items", "org": "org-example", "project": "proj-example", "base": self.base(),
             "query": "[System.WorkItemType] = 'Bug'",
             "auth": {"type": "pat", "token": "cmd:%s" % os.path.join(self.bin, "ado-token")}}
        t.update(kw)
        return t

    def ado_cfg(self, **kw):
        return self.sweep_cfg(hosts=[self.ado_host(**kw)], tickets=[self.ado_ticket()])

    def basic(self):
        import base64
        return "Basic " + base64.b64encode((":" + ADO_TOKEN).encode()).decode()

    def test_watch_check_accepts_ado_host_and_ticket(self):
        """The issue's failure case: `fleet watch check` rejected {"kind": "ado"} in prSweep.hosts."""
        self.write_watch(self.ado_cfg())
        r = subprocess.run([FLEET, "watch", "check"], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertNotIn("is not one of", r.stdout + r.stderr)

    def test_discover_dedupes_creator_and_reviewer_and_filters_repos(self):
        import fleet_pr_hosts as H
        host = H.host_for(self.ado_host(), env=self.env(), state=self.state)
        ids = host.me()
        self.assertEqual(ids[0], ME_ADO)
        keys = host.discover(ids)
        self.assertEqual(sorted(keys), ["org-example/proj-example/app#21", "org-example/proj-example/app#22",
                                        "org-example/proj-example/other#23"])
        host = H.host_for(self.ado_host(repos=["app"]), env=self.env(), state=self.state)
        self.assertEqual(sorted(host.discover(ids)), ["org-example/proj-example/app#21",
                                                      "org-example/proj-example/app#22"])  # control: repos filter
        self.assertTrue(all(a == self.basic() for p, a in _BB.seen if p.startswith("/org-example/")), _BB.seen)

    def test_snapshot_maps_threads_votes_and_build(self):
        import fleet_pr_hosts as H
        import fleet_pr_loop as P
        host = H.host_for(self.ado_host(), env=self.env(), state=self.state)
        ids = host.me()
        s = host.snapshot("org-example/proj-example/app#21", ids)
        pr = s["pr"]
        self.assertEqual((pr["host"], pr["state"], pr["author"], pr["branch"], pr["headSha"], pr["build"],
                          pr["reviewState"], pr["reviewers"]),
                         ("ado", "open", ME_ADO, "feature/retry", "e" * 40, "passing", "needs-work", [OTHER_ADO]))
        self.assertEqual(pr["url"], self.base() + "/proj-example/_git/app/pullrequest/21")  # not repository.webUrl
        self.assertEqual([(t["id"], t["resolved"]) for t in s["threads"]], [("8", False), ("9", True)])  # no system
        self.assertEqual(s["threads"][1]["comments"][1]["replyTo"], s["threads"][1]["comments"][0]["id"])
        ev = P.evaluate(s)
        self.assertEqual((ev["as"], ev["state"]), ("author", "waiting-on-us"), ev)
        # PR 22: I am a reviewer with no vote; no statuses, so the build comes from the Build API
        s = host.snapshot("org-example/proj-example/app#22", ids)
        self.assertEqual((s["pr"]["build"], s["pr"]["reviewers"], s["myStamp"]), ("failing", [ME_ADO], None))
        self.assertEqual(P.evaluate(s)["as"], "reviewer")
        # control: once I approve (vote 10), my stamp is on the head
        ADO[ADO_PR22]["reviewers"][0]["vote"] = 10
        try:
            s = host.snapshot("org-example/proj-example/app#22", ids)
        finally:
            ADO[ADO_PR22]["reviewers"][0]["vote"] = 0
        self.assertEqual(s["myStamp"], {"value": "approved", "sha": "f" * 40})
        self.assertEqual(s["pr"]["reviewState"], "approved")

    def test_tickets_wiql_then_batch(self):
        import fleet_pr_hosts as H
        rows = H.TICKETS["ado"](self.ado_ticket(), env=self.env(), state=self.state)
        self.assertEqual([r["ref"] for r in rows], ["org-example/proj-example#101", "org-example/proj-example#102"])
        self.assertEqual(rows[0]["url"], self.base() + "/proj-example/_workitems/edit/101")
        self.assertEqual(rows[0]["title"], 'Flaky "export" test')
        (wp, wq, wbody), (bp, _bq, bbody) = _BB.posts
        self.assertTrue(wp.endswith("/_apis/wit/wiql") and bp.endswith("/_apis/wit/workitemsbatch"), _BB.posts)
        self.assertIn("[System.AssignedTo] = @me", wbody["query"])
        self.assertIn("NOT IN ('Closed','Done','Removed')", wbody["query"])
        self.assertIn("([System.WorkItemType] = 'Bug')", wbody["query"])
        self.assertEqual(bbody["ids"], [101, 102])
        self.assertTrue(all(a == self.basic() for _p, a in _BB.seen), _BB.seen)

    def test_watch_run_sweeps_ado_prs_and_tickets(self):
        self.write_watch(self.ado_cfg(repos=["app"]))
        r = self.run_watch()
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(json.loads(r.stdout)["prSweep"]["errors"], 0, r.stdout)
        txt = self.texts("DECIDE")
        self.assertIn("org-example/proj-example/app#21(as=author,host=ado)", txt)
        self.assertIn("org-example/proj-example/app#22(as=reviewer,host=ado)", txt)
        self.assertIn("ticket:org-example/proj-example#101", txt)

    def test_pr_loop_snapshot_cli_and_goal_round_trip(self):
        cfg = os.path.join(self.state, "ps.json")
        other = self.ado_host(name="ado2", project="proj-other")
        with open(cfg, "w") as f:
            json.dump(self.sweep_cfg(hosts=[other, self.ado_host()], tickets=[]), f)
        r = subprocess.run([FLEET, "pr-loop", "snapshot", "ado", "org-example/proj-example/app#21", "--config", cfg],
                           env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        s = json.loads(r.stdout)  # picked the proj-example entry, not the first ado entry
        self.assertEqual((s["pr"]["host"], s["pr"]["key"]), ("ado", "org-example/proj-example/app#21"))
        import fleet_pr_loop as P
        self.assertEqual(P.lane_for("org-example/proj-example/app#21"), "prl-app-21")
        self.assertIn("ado", P.SNAPSHOT_HOSTS)
        g = json.dumps(P.goal_doc("org-example/proj-example/app#21", "author", "prl-app-21", s["pr"]["url"], host="ado"))
        self.assertIn("snapshot ado org-example/proj-example/app#21", g)

    def test_cmd_token_never_leaks_on_a_401(self):
        self.assert_no_leak((401, "application/json", b'{"message": "denied"}'), "http-401")

    def test_cmd_token_never_leaks_on_a_sign_in_page(self):
        self.assert_no_leak((203, "text/html", b"<html>sign in</html>"), "http-203")

    def assert_no_leak(self, forced, reason):
        import base64
        b64 = base64.b64encode((":" + ADO_TOKEN).encode()).decode()
        if True:
            _BB.status = forced
            self.write_watch(self.ado_cfg())
            r = self.run_watch()
            out = r.stdout + r.stderr
            ps = json.loads(r.stdout)["prSweep"]
            self.assertEqual(ps["errors"], 2, out)  # control: both the host and the ticket source failed
            self.assertEqual({x["host"]: x["reasons"] for x in ps["failedHosts"]},
                             {"ado": [reason], "ado-items": [reason]}, out)
            self.assertTrue(any(a == "Basic " + b64 for _p, a in _BB.seen), _BB.seen)  # control: the token was sent
            files = ""
            for root, _d, fs in os.walk(self.state):
                for fn in fs:
                    if fn != "ado-token":
                        try:
                            files += read(os.path.join(root, fn))
                        except (OSError, UnicodeDecodeError):
                            pass
            for secret in (ADO_TOKEN, b64):
                self.assertNotIn(secret, out, forced)
                self.assertNotIn(secret, files, forced)


class TestConfig(unittest.TestCase):
    def test_prsweep_validation(self):
        import fleet_watch_contract as C
        self.assertEqual(C.pr_sweep_errors({"hosts": [{"kind": "github"}]}), [])
        self.assertEqual(C.pr_sweep_errors({"hosts": [{"kind": "gitlab"}]}), [])
        for name, ok in (("mona-cat_octo", True), ("octo_admin", True), ("a b", False), ("a/b", False), ("-a", False),
                         ("alice\n", False)):  # #1179: a managed user's login has an underscore
            self.assertEqual(not C.pr_sweep_errors({"hosts": [{"kind": "github", "account": name}]}), ok, name)
        errs = C.pr_sweep_errors({"hosts": [{"kind": "gitea"}]})
        self.assertTrue(any("is not one of github, bitbucket, gitlab" in e for e in errs), errs)
        errs = C.pr_sweep_errors({"hosts": [{"kind": "bitbucket", "token": "x"}]})
        self.assertTrue(any("repos" in e for e in errs), errs)
        self.assertTrue(any("outside an auth block" in e for e in errs), errs)
        self.assertTrue(C.pr_sweep_errors({}))  # needs hosts or tickets
        self.assertEqual(C.pr_sweep_errors({"hosts": [{"kind": "github", "account": "work-example"}]}), [])
        for bad in ({"kind": "github", "account": "-x"}, {"kind": "github", "account": 3},
                    {"kind": "bitbucket", "repos": ["ws/app"], "account": "work-example"}):
            errs = C.pr_sweep_errors({"hosts": [bad]})
            self.assertTrue(any(".account must be a GitHub login" in e for e in errs), (bad, errs))
        self.assertEqual(C.validate_config({"prSweep": {"hosts": [{"kind": "github"}]}}), [])
        # issue #258: owners/repos map a repo owner to an entry's account
        ok = {"kind": "github", "account": "acme-two-dev", "owners": ["acme-two", "Acme.Org"], "repos": ["acme-x/app"]}
        self.assertEqual(C.pr_sweep_errors({"hosts": [ok]}), [])
        for bad in ({"kind": "github", "owners": "acme-two"}, {"kind": "github", "owners": ["a/b"]},
                    {"kind": "bitbucket", "repos": ["ws/app"], "owners": ["acme-two"]}):
            errs = C.pr_sweep_errors({"hosts": [bad]})
            self.assertTrue(any(".owners must be a list of GitHub owners" in e for e in errs), (bad, errs))
        errs = C.pr_sweep_errors({"hosts": [{"kind": "github", "repos": ["no-slash"]}]})
        self.assertTrue(any(".repos must be a list of owner/repo" in e for e in errs), errs)
        # issue #262: ado hosts and tickets need org and project; a literal token is refused
        ado = {"kind": "ado", "org": "org-example", "project": "proj-example",
               "auth": {"type": "pat", "token": "cmd:print-token --scope read"}}
        self.assertEqual(C.pr_sweep_errors({"hosts": [ado], "tickets": [dict(ado, query="[System.Tags] = 'x'")]}), [])
        self.assertEqual(C.pr_sweep_errors({"hosts": [dict(ado, repos=["app"])]}), [])
        for group in ("hosts", "tickets"):
            for drop in ("org", "project"):
                bad = {k: v for k, v in ado.items() if k != drop}
                errs = C.pr_sweep_errors({group: [bad]})
                self.assertTrue(any(".%s must be a non-empty string" % drop in e for e in errs), (group, errs))
            errs = C.pr_sweep_errors({group: [dict(ado, auth={"type": "pat", "token": "abc123"})]})
            self.assertTrue(any("literal value" in e for e in errs), errs)
            self.assertFalse(any("abc123" in e for e in errs), errs)
        errs = C.pr_sweep_errors({"hosts": [dict(ado, repos=["a/b"])]})
        self.assertTrue(any(".repos must be a list of repo names" in e for e in errs), errs)


OLD_GH = "0" * 40  # a commit before HEAD_GH


class TestSweepDraftHold(SweepCase):
    """Issue #842: with prSweep.reviewDrafts false, the sweep holds a GitHub draft the way the lane's own eval does:
    discover does not list it as pending and `fleet pr-loop sweep` prints SKIP <key> draft, so no lane starts or
    wakes until the PR is marked ready. Driven through the real discover and sweep, with a gh fake that answers
    isDraft only when the query selects it."""
    KEY, LANE = "acme/widget#12", "prl-widget-12"
    FAKE = os.path.join(ROOT, "test", "fixtures", "pr-loop", "fakefleet")

    def setUp(self):
        super().setUp()
        self.watch(False)

    def watch(self, review_drafts):
        ps = self.sweep_cfg()
        if review_drafts is not None:
            ps["reviewDrafts"] = review_drafts
        self.write_watch(ps)

    def set_pr(self, draft, reviewed=None):
        g = json.loads(json.dumps(GQL))
        pr = g["data"]["repository"]["pullRequest"]
        pr["isDraft"] = draft
        if reviewed:  # our approval on an older commit: the author pushed since
            pr["reviews"] = {"nodes": [{"state": "APPROVED", "body": "", "author": {"login": ME_GH},
                                        "commit": {"oid": reviewed}, "submittedAt": "2026-11-29T09:00:00Z",
                                        "comments": {"nodes": []}}]}
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)

    def discover(self):
        out = os.path.join(self.state, "sweep.jsonl")
        r = subprocess.run([FLEET, "pr-loop", "discover", "--config", os.path.join(self.state, "watch.json"),
                            "--out", out], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return r.stdout, out

    def sweep(self, path):
        log = os.path.join(self.state, "fake.log")
        if os.path.exists(log):
            os.remove(log)
        r = subprocess.run([FLEET, "pr-loop", "sweep", path], env=self.env(FLEET_BIN=self.FAKE),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        calls = read(log).splitlines() if os.path.exists(log) else []
        # only the GitHub draft's lane: the Bitbucket author PR in the same sweep starts its own
        return r.stdout, [c for c in calls if c.startswith(("launch ", "send ", "reopen ")) and "widget" in c]

    def park_loop(self):
        lib = os.path.join(ROOT, "lib")
        r = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_pr_loop as P; "
                            "P.put_loop({'key': sys.argv[2], 'as': 'reviewer', 'lane': sys.argv[3], "
                            "'state': 'waiting-on-them', 'next': 'x', 'actions': [], 'reasons': []})",
                            lib, self.KEY, self.LANE], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({self.LANE: {"name": self.LANE, "cli": "claude", "role": "worker", "status": "parked"}}, f)

    def test_draft_review_request_starts_no_lane_until_ready(self):
        self.set_pr(True)
        out, path = self.discover()
        self.assertRegex(out, r"(?m)^QUIET acme/widget#12 host=github as=reviewer state=waiting-on-them$")
        self.assertNotIn("PENDING acme/widget#12", out)
        out, calls = self.sweep(path)
        self.assertRegex(out, r"(?m)^SKIP acme/widget#12 draft as=reviewer ")
        self.assertNotRegex(out, r"(?m)^START acme/widget#12 ")
        self.assertEqual(calls, [])
        self.set_pr(False)  # marked ready for review: the lane starts
        out, path = self.discover()
        self.assertIn("PENDING acme/widget#12 host=github as=reviewer", out)
        out, calls = self.sweep(path)
        self.assertRegex(out, r"(?m)^START acme/widget#12 ", out)
        self.assertTrue(any(c.startswith("launch ") for c in calls), calls)

    def test_parked_loop_on_a_draft_is_not_woken_with_or_without_new_commits(self):
        self.park_loop()
        for reviewed in (None, OLD_GH):  # never reviewed (no stamp); approved, then the author pushed
            with self.subTest(reviewed=reviewed):
                self.set_pr(True, reviewed)
                out, calls = self.sweep(self.discover()[1])
                self.assertRegex(out, r"(?m)^SKIP acme/widget#12 draft as=reviewer ")
                self.assertNotRegex(out, r"(?m)^(WAKE|START) acme/widget#12 ")
                self.assertEqual(calls, [])
        self.set_pr(False, OLD_GH)  # marked ready: the parked lane wakes once
        out, calls = self.sweep(self.discover()[1])
        self.assertRegex(out, r"(?m)^WAKE acme/widget#12 ", out)
        self.assertEqual(len([c for c in calls if c.startswith("send ")]), 1, calls)

    def test_author_drafts_and_review_drafts_unset_are_unchanged(self):
        BB["/2.0/repositories/ws/app/pullrequests/7"]["draft"] = True
        try:
            self.set_pr(True)
            out, _ = self.discover()  # our own draft still waits on us as author
            self.assertIn("PENDING ws/app#7 host=bitbucket as=author", out)
            for value in (None, True):  # a fleet that reviews drafts: the draft is pending as before
                with self.subTest(reviewDrafts=value):
                    self.watch(value)
                    out, _ = self.discover()
                    self.assertIn("PENDING acme/widget#12 host=github as=reviewer", out)
        finally:
            BB["/2.0/repositories/ws/app/pullrequests/7"].pop("draft")

    def test_search_node_and_cache_fingerprint_carry_the_draft_flag(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_pr_hosts as H
        self.assertIn("isDraft", H._PR_NODE)
        node = {"updatedAt": "t", "headRefOid": HEAD_GH, "reviewThreads": {"nodes": []},
                "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
        ready = H._pr_fingerprint(dict(node, isDraft=False), [ME_GH])
        self.assertNotEqual(H._pr_fingerprint(dict(node, isDraft=True), [ME_GH]), ready)
        self.assertEqual(ready, H._pr_fingerprint(node, [ME_GH]))  # a ready PR keeps its old fingerprint


if __name__ == "__main__":
    unittest.main()
