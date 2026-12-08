#!/usr/bin/env python3
"""Run the real fleet CLI against an isolated registry, snapshot fixtures and fake host/CLI."""

from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "bin" / "fleet"
FIRST = "example/one#1"
SECOND = "example/two#2"
THIRD = "example/one#3"
EXCLUDED = "example/outside#4"
SHA = "a" * 40

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
s = Path(os.environ["FLEET_STATE"])
args = sys.argv[1:]
if args[:2] == ["auth", "token"]:
    print("fixture-" + (args[-1] if "--user" in args else "default"))
    sys.exit(0)
assert args[:2] == ["api", "graphql"], args
token = os.environ.get("GH_TOKEN")
key = next(v[2:] for v in args if v.startswith("n="))
with (s / "api").open("a") as log:
    log.write(json.dumps([token, key]) + "\n")
cfg = json.loads((s / "api-mode").read_text())
if token in cfg.get("limited", []):
    sys.stdout.write("HTTP/2.0 429 Too Many Requests\r\nRetry-After: 90\r\n\r\n{}")
    sys.exit(1)
mode = cfg.get(key, "OPEN")
if mode == "ERROR":
    print(json.dumps({"errors": [{"message": "temporary"}]}))
    sys.exit(0)
pr = {name: {"nodes": []} for name in ("reviewRequests", "reviews", "reviewThreads", "comments", "commits")}
pr.update(state=mode, headRefOid="a" * 40, author={"login": "fixture-author"})
pr.update(cfg.get("extra", {}).get(key, {}))
print(json.dumps({"data": {"repository": {"pullRequest": pr}, "viewer": {"login": "fixture-author"}}}))
'''

FAKE_REOPEN = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
s = Path(os.environ["FLEET_STATE"])
verb, lane, flag = sys.argv[1:]
assert (verb, flag) == ("reopen", "--for-message")
assert (s / "inbox" / (lane + ".jsonl")).read_text()
roster = s / "roster.json"
data = json.loads(roster.read_text())
assert data[lane]["status"] == "parked"
data[lane]["status"] = "live"
roster.write_text(json.dumps(data))
with (s / "reopens").open("a") as log:
    log.write(lane + "\n")
'''

FAKE_CODEX = r'''#!/bin/sh
if test -f "$FLEET_STATE/reject-wakes"; then
    exit 1
fi
printf '%s\n' "$*" >> "$FLEET_STATE/transport"
'''


def snapshot(key, **fields):
    return {"pr": dict({"key": key, "state": "open", "headSha": SHA, "author": "fixture-author",
                        "build": "passing", "reviewState": "pending"}, **fields),
            "me": {"ids": ["fixture-author"]}, "threads": [], "tasks": []}


class PollerCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.env = dict(os.environ, FLEET_STATE=tmp.name, FLEET_ROLE="route", FLEET_GOAL_REARM_SPAWN="0",
                        FLEET_CODEX_BIN=str(self.state / "codex"), FLEET_BIN=str(self.state / "fleet-reopen"),
                        FLEET_PR_SWEEP_GAP_SEC="0", PATH=tmp.name + ":" + os.environ["PATH"])
        for k in ("GH_TOKEN", "GITHUB_TOKEN"):
            self.env.pop(k, None)
        self.put("watch.json", {"prSweep": {"repos": ["example/one", "example/two"], "hosts": [
            {"kind": "github", "repos": ["example/one"], "account": "first"},
            {"kind": "github", "repos": ["example/two"], "account": "second"},
        ]}})
        self.put("roster.json", {lane: {"cli": "codex", "status": "live", "session_id": lane}
                                 for lane in ("test-poll-a", "test-poll-b", "test-poll-c", "test-poll-outsider")})
        self.put("pr-loops.json", {"loops": {
            key: {"key": key, "as": "author", "lane": lane, "host": "github", "state": "waiting-on-them"}
            for key, lane in [(FIRST, "test-poll-a"), (SECOND, "test-poll-b"), (THIRD, "test-poll-c"),
                              (EXCLUDED, "test-poll-outsider")]
        }})
        for name, script in (("codex", FAKE_CODEX), ("gh", FAKE_GH), ("fleet-reopen", FAKE_REOPEN)):
            file = self.state / name
            file.write_text(script)
            file.chmod(0o700)

    def put(self, path, value):
        (self.state / path).write_text(json.dumps(value))

    def get(self, path):
        return json.loads((self.state / path).read_text())

    def lines(self, path):
        file = self.state / path
        return file.read_text().splitlines() if file.exists() else []

    def fleet(self, *args, rc=0):
        proc = subprocess.run([str(FLEET), "pr-loop", "poll", *args], env=self.env, text=True,
                              capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def once(self, *snaps, rc=0):
        self.put("fixtures", snaps)
        return self.fleet("once", "--snapshots", str(self.state / "fixtures"), rc=rc)

    def inbox(self, lane):
        return [json.loads(line) for line in self.lines("inbox/" + lane + ".jsonl")]

    def http(self):
        routes, hits = {}, []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                hits.append(path)
                response = routes.get(path, (404, {}))
                if callable(response):
                    response = response()
                code, value, *size = response
                body = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(size[0] if size else len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", routes, hits

    def tracks(self, *specs):
        self.put("pr-loops.json", {"loops": {key: dict(entry, key=key, state="waiting-on-them")
                                             for key, entry in specs}})
        cfg = self.get("watch.json")
        cfg["prSweep"]["repos"] = [key.rsplit("#", 1)[0] for key, _entry in specs]
        self.put("watch.json", cfg)

    def add_host(self, kind, **fields):
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"].append(dict(fields, kind=kind))
        self.put("watch.json", cfg)

    def gitlab(self, role="author"):
        url, routes, hits = self.http()
        key, path = "example/lab#9", "/projects/example%2Flab/merge_requests/9"
        self.add_host("gitlab", api=url, name="lab")
        self.tracks((key, {"host": "gitlab", "as": role, "lane": "test-poll-a"}))
        pr = {"state": "opened", "sha": SHA,
              "author": {"username": "fixture-author" if role == "author" else "reviewer"},
              "web_url": url + "/example/lab/-/merge_requests/9"}
        routes.update({"/user": (200, {"id": 1, "username": "fixture-author"}),
                       path: (200, pr), path + "/approvals": (200, {"approved_by": []}),
                       path + "/discussions": (200, [])})
        return key, path, url, routes, hits, pr

    def assert_seen(self, count):
        self.assertEqual(len(self.inbox("test-poll-a")), count)

    def test_gitlab_strict_reads_and_same_head_review_revision(self):
        key, path, _url, routes, _hits, pr = self.gitlab()
        pr["detailed_merge_status"] = "requested_changes"
        note = {"id": 1, "system": True, "body": "requested changes", "author": {"username": "reviewer"}}
        routes[path + "/discussions"] = (200, [{"notes": [note]}])
        self.assertEqual(self.fleet("once")["sent"], 1)
        note["id"] = 2
        self.assertEqual(self.fleet("once")["sent"], 1)
        before = self.get("pr-poller/checkpoints.json")["prs"][key]
        for subpath, response in (("/approvals", (500, {})), ("/discussions", (200, {"message": "partial"}))):
            good = routes[path + subpath]
            routes[path + subpath] = response
            self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
            self.assertEqual(self.get("pr-poller/checkpoints.json")["prs"][key], before)
            routes[path + subpath] = good
        self.assertEqual(self.fleet("once")["sent"], 0)
        routes[path + "/approvals"] = (404, {})
        self.assertEqual(self.fleet("once")["errors"], 0)
        self.assert_seen(2)

    def test_gitlab_ambiguous_server_refused_until_stored_url_disambiguates(self):
        key, path, url, _routes, hits, _pr = self.gitlab()
        other, routes, wrong_hits = self.http()
        self.add_host("gitlab", api=other, name="another")
        routes.update({"/user": (200, {"id": 2, "username": "fixture-author"}),
                       path: (200, {"state": "merged", "sha": SHA})})
        self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
        self.assertEqual(hits + wrong_hits, [])
        registry = self.get("pr-loops.json")
        registry["loops"][key]["url"] = url + "/example/lab/-/merge_requests/9"
        self.put("pr-loops.json", registry)
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(self.get("pr-loops.json")["loops"][key]["hostName"], "lab")
        self.assertEqual(wrong_hits, [])
        self.assert_seen(0)

    def test_bitbucket_after_vote_new_head_and_paged_activity(self):
        url, routes, hits = self.http()
        key, path = "example/bb#7", "/repositories/example/bb/pullrequests/7"
        self.add_host("bitbucket", api=url)
        self.tracks((key, {"host": "bitbucket", "as": "reviewer", "lane": "test-poll-a"}))
        me = {"nickname": "fixture-author", "uuid": "fixture-author"}
        pr = {"state": "OPEN", "source": {"commit": {"hash": SHA}},
              "author": {"nickname": "reviewer"}, "participants": [{"user": me, "approved": True}]}
        routes.update({"/user": (200, me), path: (200, pr),
                       path + "/activity": (200, {"values": [], "next": url + "/activity-older"}),
                       "/activity-older": (200, {"values": [{"approval": {"user": me, "date": "1"}}]}),
                       **{path + "/" + sub: (200, {"values": []}) for sub in ("comments", "tasks", "statuses")}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["source"]["commit"]["hash"] = "b" * 40
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)
        routes[path + "/comments"] = (200, {"values": "incomplete"})
        self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
        self.assertIn("/activity-older", hits)
        self.assert_seen(1)

    def test_azure_build_unknown_preserves_checkpoint_and_new_vote_wakes(self):
        url, routes, _hits = self.http()
        key, base = "example/project/repo#6", "/project/_apis/git/repositories/repo/pullRequests/6"
        builds = "/project/_apis/build/builds"
        wrong_url, _wrong_routes, wrong_hits = self.http()
        self.add_host("ado", base=wrong_url, org="example", project="elsewhere")
        self.add_host("ado", base=url, org="example", project="project")
        self.tracks((key, {"host": "ado", "as": "author", "lane": "test-poll-a"}))
        result = {"value": [{"result": "failed"}]}
        thread = {"id": 1, "comments": [], "properties": {
            "CodeReviewThreadType": {"$value": "VoteUpdate"}, "CodeReviewVotedByTfId": {"$value": "reviewer"},
            "CodeReviewVoteResult": {"$value": "-10"}}}
        routes.update({"/_apis/connectionData": (200, {"authenticatedUser": {"id": "fixture-author"}}),
                       base: (200, {"status": "active", "lastMergeSourceCommit": {"commitId": SHA},
                                    "createdBy": {"id": "fixture-author"},
                                    "reviewers": [{"id": "reviewer", "vote": -10}]}),
                       base + "/threads": (200, {"value": [thread]}),
                       base + "/statuses": (200, {"value": []}), builds: (200, result)})
        self.assertEqual(self.fleet("once")["sent"], 1)
        for path in (base + "/statuses", builds):
            known = routes[path]
            routes[path] = (503, {})
            self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
            routes[path] = known
        self.assertEqual(self.fleet("once")["sent"], 0)
        thread["id"] = 2
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assert_seen(2)
        self.assertEqual(wrong_hits, [])

        self.tracks((key, {"host": "ado", "as": "reviewer", "lane": "test-poll-b"}))
        pr = routes[base][1]
        pr["reviewers"] = [{"id": "fixture-author", "vote": 10}]
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["lastMergeSourceCommit"]["commitId"] = "b" * 40
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_github_first_comment_truncated_page_and_ready_once_per_head(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        pr = {"comments": {"totalCount": 0, "nodes": []}}
        modes = {"extra": {"1": pr}}
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 0)
        comment = {"databaseId": 10, "author": {"login": "reviewer"}, "body": "please review"}
        pr["comments"] = {"totalCount": 2, "nodes": [comment]}
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
        self.assert_seen(0)
        pr["comments"]["totalCount"] = 1
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 1)
        pr["reviews"] = {"nodes": [{"state": "APPROVED", "author": {"login": "reviewer"}}]}
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 0)
        check = {"name": "required", "__typename": "CheckRun", "isRequired": True,
                 "status": "COMPLETED", "conclusion": "SUCCESS"}
        head = {"oid": SHA, "checks": {"contexts": {"totalCount": 1, "nodes": [check]}}}
        pr["commits"] = {"nodes": [{"commit": head}]}
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 1)
        check.update(conclusion="FAILURE")
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 1)
        check.update(conclusion="SUCCESS")
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assert_seen(3)

    def test_new_head_wakes_reviewer_after_gitlab_and_github_approval(self):
        key, path, _url, routes, _hits, pr = self.gitlab(role="reviewer")
        self.tracks((key, {"host": "gitlab", "as": "reviewer", "lane": "test-poll-a"}),
                    (FIRST, {"host": "github", "as": "reviewer", "lane": "test-poll-b"}))
        routes[path + "/approvals"] = (200, {"approved_by": [{"user": {"username": "fixture-author"}}]})
        gh = {"reviews": {"nodes": [{"id": "stamp", "state": "APPROVED", "author": {"login": "first"},
                                     "commit": {"oid": SHA}}]}}
        self.put("api-mode", {"extra": {"1": gh}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["sha"] = gh["headRefOid"] = "b" * 40
        self.put("api-mode", {"extra": {"1": gh}})
        self.assertEqual(self.fleet("once")["sent"], 2)
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_rate_limit_reports_degraded_and_intent_holds_are_not_faults(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.put("api-mode", {"limited": ["fixture-first"]})
        self.assertEqual(self.fleet("once")["limited"], 1)
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")
        self.put("desks-off.json", {"TEST-POLL-A": {}})
        self.assertEqual(self.once(snapshot(FIRST, build="failing"))["waiting"], 0)
        self.assertEqual(self.fleet("status", "--json")["status"], "ok")
        self.assert_seen(1)
        self.assertEqual(self.lines("transport"), [])
        self.tracks()
        self.assertEqual(self.once(snapshot(FIRST))["waiting"], 0)
        self.assertEqual(self.get("pr-poller/checkpoints.json")["prs"][FIRST]["pending"], [])

    def test_terminal_delivery_checkpoints_the_new_owner(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        (self.state / "reject-wakes").touch()
        self.assertEqual(self.once(snapshot(FIRST, state="merged"))["waiting"], 1)
        registry = self.get("pr-loops.json")
        registry["loops"][FIRST]["lane"] = "test-poll-b"
        self.put("pr-loops.json", registry)
        (self.state / "reject-wakes").unlink()
        self.assertEqual(self.once(snapshot(FIRST))["sent"], 1)
        record = self.get("pr-poller/checkpoints.json")["prs"][FIRST]
        self.assertEqual(record["owner"], ["test-poll-b", "author"])
        self.assertEqual(len(self.inbox("test-poll-b")), 1)
        self.assertEqual(self.once(snapshot(FIRST))["sent"], 0)

    def test_incomplete_host_does_not_stop_later_prs_and_unknown_keeps_health_degraded(self):
        key, _path, _url, routes, hits, _pr = self.gitlab()
        self.tracks((key, {"host": "gitlab", "as": "author", "lane": "test-poll-b"}),
                    ("example/lab#10", {"host": "gitlab", "as": "author", "lane": "test-poll-c"}),
                    (FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        routes["/user"] = (200, {"id": 1}, 4000)
        self.put("api-mode", {"1": "MERGED"})
        report = self.fleet("once", rc=1)
        self.assertEqual((report["sent"], report["errors"]), (1, 2))
        self.assertEqual(hits.count("/user"), 1)
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")

    def test_run_progress_while_slow_host_waits_and_mid_pass_kill_is_unhealthy(self):
        key, _path, _url, routes, hits, _pr = self.gitlab()
        self.tracks((key, {"host": "gitlab", "as": "author", "lane": "test-poll-b"}),
                    (FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        slow_started, release = threading.Event(), threading.Event()

        def slow():
            slow_started.set()
            release.wait(12)
            return 503, {}

        routes["/user"] = slow
        self.put("api-mode", {"1": "MERGED"})
        proc = subprocess.Popen([str(FLEET), "pr-loop", "poll", "run", "--interval", "1"], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(slow_started.wait(6))
            deadline = time.monotonic() + 6
            while not self.lines("transport") and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assert_seen(1)
            initial = self.get("pr-poller/heartbeat.json")["progressAt"]
            deadline = time.monotonic() + 4
            while self.get("pr-poller/heartbeat.json")["progressAt"] == initial and time.monotonic() < deadline:
                time.sleep(0.05)
            health = self.fleet("status", "--json", rc=1)
            self.assertNotEqual(initial, health["progressAt"])
            self.assertIsNone(health["finishedAt"])
            self.assertEqual(hits.count("/user"), 1)
        finally:
            proc.kill()
            proc.wait(timeout=5)
            release.set()
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")

    def test_corrupt_registry_and_checkpoint_are_errors_with_independent_progress(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}),
                    (SECOND, {"host": "github", "as": "author", "lane": "test-poll-b"}))
        original = self.get("pr-loops.json")
        (self.state / "pr-loops.json").write_text('{"loops":')
        self.assertEqual(self.once(snapshot(FIRST), snapshot(SECOND), rc=1)["errors"], 1)
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")
        self.put("pr-loops.json", original)
        self.put("pr-poller/checkpoints.json", {"prs": {FIRST: {}}, "backoff": {}})
        report = self.once(snapshot(FIRST), snapshot(SECOND, build="failing"), rc=1)
        self.assertGreaterEqual(report["errors"], 1)
        self.assertEqual(len(self.inbox("test-poll-b")), 1)

    def test_own_update_is_quiet_until_new_red_check(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        snap = snapshot(FIRST, reviewState="needs-work")
        self.assertEqual(self.once(snap)["sent"], 1)
        snap["pr"]["headSha"] = "b" * 40
        snap["tasks"] = [{"text": "follow up", "open": True}]
        self.put("update", snap)
        subprocess.run([str(FLEET), "pr-loop", "update", FIRST, str(self.state / "update")],
                       env=self.env, capture_output=True, timeout=10, check=True)
        self.assertEqual(self.once(snap)["sent"], 0)
        snap["pr"]["build"] = "failing"
        self.assertEqual(self.once(snap)["sent"], 1)

    def test_actionable_change_targets_owner_and_quiet_churn_stays_quiet(self):
        one, two, three = snapshot(FIRST), snapshot(SECOND), snapshot(THIRD)
        self.assertEqual(self.once(one, two, three)["sent"], 0)
        one["pr"].update(build="failing")
        self.assertEqual(self.once(one, two, three, snapshot(EXCLUDED, build="failing"))["sent"], 1)
        self.assertEqual(len(self.inbox("test-poll-a")), 1)
        self.assertEqual(len(self.lines("transport")), 1)
        for lane in ("test-poll-b", "test-poll-c", "test-poll-outsider"):
            self.assertEqual(self.inbox(lane), [])
        two["pr"].update(updatedAt="new timestamp", reviewState="approved", build="unknown")
        self.assertEqual(self.once(one, two, three)["sent"], 0)
        one["pr"]["headSha"] = "b" * 40
        self.assertEqual(self.once(one, two, three)["sent"], 1)
        self.assertEqual(len(self.inbox("test-poll-a")), 2)
        self.assertEqual(len(self.lines("transport")), 2)

    def test_retry_uses_same_inbox_event_and_completed_pass_is_quiet(self):
        quiet = [snapshot(SECOND), snapshot(THIRD)]
        (self.state / "reject-wakes").touch()
        report = self.once(snapshot(FIRST, build="failing"), *quiet)
        self.assertEqual((report["waiting"], report["sent"]), (1, 0))
        first = self.inbox("test-poll-a")
        self.assertEqual(len(first), 1)
        self.assertEqual(self.lines("transport"), [])
        (self.state / "reject-wakes").unlink()
        self.assertEqual(self.once(snapshot(FIRST, build="failing"), *quiet)["sent"], 1)
        self.assertEqual(self.once(snapshot(FIRST, build="failing"), *quiet)["sent"], 0)
        self.assertEqual(self.inbox("test-poll-a"), first)
        self.assertEqual(len(self.lines("transport")), 1)

    def test_pending_event_follows_new_owner_without_an_extra_wake(self):
        quiet = [snapshot(SECOND), snapshot(THIRD)]
        current = snapshot(FIRST, build="failing")
        (self.state / "reject-wakes").touch()
        self.assertEqual(self.once(current, *quiet)["waiting"], 1)
        original, = self.inbox("test-poll-a")
        registry = self.get("pr-loops.json")
        registry["loops"][FIRST]["lane"] = "test-poll-b"
        self.put("pr-loops.json", registry)
        (self.state / "reject-wakes").unlink()
        self.assertEqual(self.once(current, *quiet)["sent"], 1)
        received, = self.inbox("test-poll-b")
        self.assertEqual(received["id"], original["id"])
        self.assertIn("--thread test-poll-b", self.lines("transport")[0])

    def test_external_close_discards_undelivered_work(self):
        quiet = [snapshot(SECOND), snapshot(THIRD)]
        current = snapshot(FIRST, build="failing")
        (self.state / "reject-wakes").touch()
        self.assertEqual(self.once(current, *quiet)["waiting"], 1)
        registry = self.get("pr-loops.json")
        registry["loops"][FIRST]["state"] = "done"
        self.put("pr-loops.json", registry)
        (self.state / "reject-wakes").unlink()
        self.assertEqual(self.once(current, *quiet)["sent"], 0)
        self.assertEqual(self.lines("transport"), [])
        self.assertEqual(self.get("pr-poller/checkpoints.json")["prs"][FIRST]["pending"], [])

    def test_parked_owner_is_reopened_once_other_parked_lane_stays_parked(self):
        roster = self.get("roster.json")
        roster["test-poll-a"]["status"] = roster["test-poll-b"]["status"] = "parked"
        self.put("roster.json", roster)
        one, two, three = snapshot(FIRST, build="failing"), snapshot(SECOND), snapshot(THIRD)
        self.assertEqual(self.once(one, two, three)["sent"], 1)
        self.assertEqual(self.once(one, two, three)["sent"], 0)
        self.assertEqual(self.lines("reopens"), ["test-poll-a"])
        self.assertEqual(self.get("roster.json")["test-poll-b"]["status"], "parked")
        self.assertEqual(len(self.lines("transport")), 1)

    def test_receipt_survives_restart_after_a_signal_but_before_checkpoint(self):
        quiet = [snapshot(SECOND), snapshot(THIRD)]
        current = snapshot(FIRST, build="failing")
        (self.state / "reject-wakes").touch()
        self.once(current, *quiet)
        checkpoint = self.get("pr-poller/checkpoints.json")
        event = checkpoint["prs"][FIRST]["pending"][0]
        (self.state / "reject-wakes").unlink()
        self.assertEqual(self.once(current, *quiet)["sent"], 1)
        # Restore the intent and the durable transport receipt from the boundary before checkpoint commit.
        self.put("pr-poller/checkpoints.json", checkpoint)
        receipts = self.state / "pr-poller" / "receipt"
        (receipts / event["id"]).write_text("test-poll-a")
        self.assertEqual(self.once(current, *quiet)["sent"], 1)
        self.assertEqual(len(self.inbox("test-poll-a")), 1)
        self.assertEqual(len(self.lines("transport")), 1)

    def test_terminal_intent_recovers_before_host_read_and_marks_item_done(self):
        # Replay the exact disk boundary a process exit can leave between checkpoint and registry writes.
        first = self.get("pr-loops.json")["loops"][FIRST]
        self.put("api-mode", {"1": "ERROR"})
        (self.state / "pr-poller").mkdir()
        self.put("pr-poller/checkpoints.json", {
            "backoff": {},
            "prs": {FIRST: {"owner": [first["lane"], first["as"]], "actions": {}, "pending": [
                {"terminal": "merged", "id": "pr-poll-synthetic", "head": SHA, "fingerprint": "pinned",
                 "registryVersion": ["github", None, None, None, None]}]}},
        })
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.get("pr-loops.json")["loops"][FIRST]["state"], "done")
        self.assertNotIn(["fixture-first", "1"], [json.loads(line) for line in self.lines("api")])
        self.assertIn("PR is merged.", self.inbox("test-poll-a")[0]["text"])
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_direct_host_detects_terminal_but_missing_pr_stays_tracked(self):
        self.put("api-mode", {"1": "CLOSED", "2": "ERROR", "3": "MERGED"})
        report = self.fleet("once", rc=1)
        self.assertEqual((report["terminal"], report["errors"], report["sent"]), (2, 1, 2))
        registry = self.get("pr-loops.json")["loops"]
        self.assertEqual(registry[FIRST]["state"], "done")
        self.assertEqual(registry[THIRD]["state"], "done")
        self.assertEqual(registry[SECOND]["state"], "waiting-on-them")
        self.assertIn("PR is declined.", self.inbox("test-poll-a")[0]["text"])
        self.assertIn("PR is merged.", self.inbox("test-poll-c")[0]["text"])
        self.assertEqual(self.inbox("test-poll-b"), [])
        self.put("api-mode", {})
        self.fleet("once")
        hits = [json.loads(line) for line in self.lines("api")]
        self.assertEqual(hits.count(["fixture-first", "1"]), 1)
        self.assertEqual(hits.count(["fixture-first", "3"]), 1)
        self.assertEqual(hits.count(["fixture-second", "2"]), 2)

    def test_rate_limit_survives_restart_and_other_account_keeps_polling(self):
        self.put("api-mode", {"limited": ["fixture-first"]})
        initial = self.fleet("once")
        self.assertEqual((initial["limited"], initial["checked"]), (2, 1))
        limits = self.get("pr-poller/checkpoints.json")["backoff"]
        self.assertTrue(limits)
        for record in limits.values():
            until = datetime.fromisoformat(record["until"].replace("Z", "+00:00"))
            at = datetime.fromisoformat(record["at"].replace("Z", "+00:00"))
            self.assertEqual((until - at).total_seconds(), 90)
        self.put("api-mode", {})
        self.assertEqual(self.fleet("once")["limited"], 2)
        hits = [json.loads(line) for line in self.lines("api")]
        self.assertCountEqual(hits, [["fixture-first", "1"], ["fixture-second", "2"], ["fixture-second", "2"]])
        checkpoint = self.get("pr-poller/checkpoints.json")
        for item in checkpoint["backoff"].values():
            item["until"] = "2000-01-01T00:00:00Z"
        self.put("pr-poller/checkpoints.json", checkpoint)
        self.assertEqual(self.fleet("once")["checked"], 3)

    def test_heartbeat_distinguishes_missing_fresh_and_stale(self):
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "missing")
        self.once(snapshot(FIRST), snapshot(SECOND), snapshot(THIRD))
        self.assertEqual(self.fleet("status", "--json")["status"], "ok")
        record = self.get("pr-poller/heartbeat.json")
        record["finishedAt"] = "2000-01-01T00:00:00Z"
        self.put("pr-poller/heartbeat.json", record)
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "stale")


if __name__ == "__main__":
    unittest.main(verbosity=2)
