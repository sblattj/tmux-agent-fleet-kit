#!/usr/bin/env python3
"""Run the real fleet CLI against an isolated registry, snapshot fixtures and fake host/CLI."""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
import json
import os
import re
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from loopback_httpd import ThreadingServer  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "bin" / "fleet"
FIRST = "example/one#1"
SECOND = "example/two#2"
THIRD = "example/one#3"
EXCLUDED = "example/outside#4"
SHA = "a" * 40

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
s = Path(os.environ["FLEET_STATE"])
args = sys.argv[1:]
if args[:2] == ["auth", "token"]:
    print("fixture-" + (args[-1] if "--user" in args else "default"))
    sys.exit(0)
assert args[:2] == ["api", "graphql"], args
cfg = json.loads((s / "api-mode").read_text())
if any("search(" in arg for arg in args if arg.startswith("query=")):
    skip = os.environ.get("GH_TOKEN") in cfg.get("hideDiscovery", [])
    rows = [{"number": int(n), "repository": {"nameWithOwner": repo},
             "headRefOid": cfg["extra"][n].get("headRefOid", "a" * 40),
             "updatedAt": cfg["extra"][n].get("updatedAt")}
            for n, repo in cfg["discover"].items() if not skip]
    print(json.dumps({"data": {"qa": {"nodes": rows}, "qr": {"nodes": rows}, "qc": {"nodes": rows}}}))
    sys.exit(0)
token = os.environ.get("GH_TOKEN")
def fields(key):
    pr = {name: {"nodes": []} for name in ("reviewRequests", "reviews", "reviewThreads", "comments", "commits")}
    pr.update(state="OPEN", headRefOid="a" * 40, author={"login": "fixture-author"})
    pr.update(cfg.get("extra", {}).get(key, {}))
    return pr
def asked_for(part, query):  # only what the query names, as GitHub does
    if isinstance(part, dict):
        return {k: asked_for(v, query) for k, v in part.items() if re.search(r"\b%s\b" % k, query)}
    return [asked_for(v, query) for v in part] if isinstance(part, list) else part
def quota():
    if "quota" in cfg:
        left, reset = cfg["quota"]
        sys.stdout.write("HTTP/2.0 200 OK\r\nX-Ratelimit-Limit: 5000\r\nX-Ratelimit-Remaining: %d\r\n"
                         "X-Ratelimit-Reset: %d\r\nX-Ratelimit-Resource: graphql\r\n\r\n" % (left, reset))
if "query=query{viewer" in " ".join(args):  # the change check: many PRs, each under its own alias
    query = next(v for v in args if v.startswith("query="))
    asked = re.findall(r"(p\d+):repository\(.*?pullRequest\(number:(\d+)\)", query)
    with (s / "checks").open("a") as log:
        log.write(json.dumps([token, [n for _alias, n in asked]]) + "\n")
    broken = cfg.get("checks")  # {"over": n, "err"}: a check of more than n PRs fails with that text
    if token in cfg.get("limited", []):
        sys.stdout.write("HTTP/2.0 429 Too Many Requests\r\nRetry-After: 90\r\n\r\n{}")
        sys.exit(1)
    if broken and len(asked) > broken["over"]:
        sys.stderr.write(broken["err"])
        sys.exit(1)
    data, errors = {"viewer": {"login": "fixture-author"}}, []
    for alias, n in asked:
        if cfg.get(n, "OPEN") not in ("OPEN", "CLOSED", "MERGED"):
            data[alias] = {"pullRequest": None}
            errors.append({"type": "NOT_FOUND", "path": [alias, "pullRequest"], "message": "no pull request"})
            continue
        node = dict(fields(n), state=cfg.get(n, "OPEN"))
        # GitHub's own updatedAt moves with nearly everything; "quiet" names PRs where a change does not move it
        full = json.dumps(node, sort_keys=True)
        node["updatedAt"] = n if n in cfg.get("quiet", []) else full
        data[alias] = {"pullRequest": asked_for(node, query)}
    if "quota" in cfg:
        quota()
    elif errors:
        sys.stdout.write("HTTP/2.0 200 OK\r\n\r\n")
    print(json.dumps({"data": data, "errors": errors} if errors else {"data": data}))
    if errors:
        sys.stderr.write("gh: no pull request")
    sys.exit(1 if errors else 0)
key = next(v[2:] for v in args if v.startswith("n="))
with (s / "api").open("a") as log:
    log.write(json.dumps([token, key]) + "\n")
cfg = json.loads((s / "api-mode").read_text())
if token in cfg.get("limited", []):
    sys.stdout.write("HTTP/2.0 429 Too Many Requests\r\nRetry-After: 90\r\n\r\n{}")
    sys.exit(1)
mode = cfg.get(key, "OPEN")
if isinstance(mode, dict):  # {"out", "err", "times"}: that answer for the first `times` reads (default: always)
    if sum(json.loads(row)[1] == key for row in (s / "api").read_text().splitlines()) <= mode.get("times", 10 ** 9):
        sys.stdout.write(mode.get("out", ""))
        sys.stderr.write(mode.get("err", ""))
        sys.exit(1)
    mode = "OPEN"
quota()
if mode == "ERROR":
    print(json.dumps({"errors": [{"message": "temporary"}]}))
    sys.exit(0)
pr = dict(fields(key), state=cfg.get("extra", {}).get(key, {}).get("state", mode))
print(json.dumps({"data": {"repository": {"pullRequest": pr}, "viewer": {"login": "fixture-author"}}}))
'''

# For scaled_once: the poller's threads run for real, but time.monotonic() and time.sleep() are a clock that stands still
# while any of them works and goes to the next wake-up once all of them wait. A gh call takes READ seconds of it, however
# long the fake gh really needs; SPANS gets [start, end] of each call.
OWN_CLOCK = r'''
import atexit, json, subprocess, threading, time
cond, now, busy, sleeping, spans = threading.Condition(), [1000.0], [0], [], []

def idle():  # with cond held: one thread stops working
    busy[0] -= 1
    if not busy[0] and sleeping:
        now[0] = max(now[0], min(sleeping))
        while sleeping and min(sleeping) <= now[0]:
            sleeping.remove(min(sleeping))
            busy[0] += 1  # counted here, before it runs again, so the clock cannot move past it
        cond.notify_all()

class Clock:
    def __getattr__(self, name):
        return getattr(time, name)
    def monotonic(self):
        return now[0]
    def sleep(self, secs):
        with cond:
            wake = now[0] + max(secs, 1e-6)
            sleeping.append(wake)
            idle()
            cond.wait_for(lambda: now[0] >= wake)

class Turn:  # the lock around the pause: whoever waits for it is not working
    held, queue = False, []
    def __enter__(self):
        with cond:
            if self.held:
                me = object()
                self.queue.append(me)
                idle()
                cond.wait_for(lambda: me not in self.queue)
            self.held = True
    def __exit__(self, *_exc):
        with cond:
            if self.queue:
                self.queue.pop(0)
                busy[0] += 1
                cond.notify_all()
            else:
                self.held = False

class Thread(threading.Thread):
    def start(self):
        with cond:
            busy[0] += 1
        super().start()
    def run(self):
        try:
            super().run()
        finally:
            with cond:
                self.over = True
                if getattr(self, "joined", False):
                    busy[0] += 1  # for the thread that waits in join()
                idle()
                cond.notify_all()
    def join(self, timeout=None):
        with cond:
            if not getattr(self, "over", False):
                self.joined = True
                idle()
                cond.wait_for(lambda: getattr(self, "over", False))

class Threads:
    def __getattr__(self, name):
        return Thread if name == "Thread" else getattr(threading, name)

class Processes:
    def __getattr__(self, name):
        return getattr(subprocess, name)
    def run(self, argv, timeout=None, **kw):
        if argv[:2] != ["gh", "api"]:
            return subprocess.run(argv, timeout=60, **kw)
        begun = clock.monotonic()
        clock.sleep(min(READ, timeout))
        with cond:
            spans.append([begun, now[0]])
        if timeout < READ:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.run(argv, timeout=60, **kw)

clock = Clock()
p.time = h.time = clock
p.threading = Threads()
h._gap_lock = Turn()
h.subprocess = Processes()

@atexit.register
def save():
    with open(SPANS, "w") as f:
        json.dump(sorted(spans), f)
'''

FAKE_REOPEN = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
s = Path(os.environ["FLEET_STATE"])
if sys.argv[1] == "launch":
    with (s / "launches").open("a") as log:
        log.write(json.dumps(sys.argv[2:]) + "\n")
    sys.exit(0)
verb, lane, flag = sys.argv[1:]
if verb == "send":
    with (s / "sweep-sends").open("a") as log:
        log.write(json.dumps([lane, flag]) + "\n")
    sys.exit(0)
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
    echo "fixture rejected wake" >&2
    exit 1
fi
if test -f "$FLEET_STATE/block-wake"; then
    touch "$FLEET_STATE/wake-entered"
    while test -f "$FLEET_STATE/block-wake"; do sleep 0.05; done
    exit 1
fi
printf '%s\n' "$*" >> "$FLEET_STATE/transport"
'''


_PARITY_CAPTURES = {}


def parity_capture_for(label):
    """The recorded legacy capture for LABEL. The fixture is parsed once per process; callers only compare it."""
    if not _PARITY_CAPTURES:
        _PARITY_CAPTURES.update(json.loads((ROOT / "test/fixtures/pr-loop/pre-poller-parity.json").read_text()))
    return _PARITY_CAPTURES[label]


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

    def poll_command(self, *args, rc=0):
        proc = subprocess.run([str(FLEET), "pr-loop", "poll", *args], env=self.env, text=True,
                              capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return proc

    def fleet(self, *args, rc=0):
        return json.loads(self.poll_command(*args, rc=rc).stdout)

    def once(self, *snaps, rc=0):
        self.put("fixtures", snaps)
        return self.fleet("once", "--snapshots", str(self.state / "fixtures"), rc=rc)

    def inbox(self, lane):
        return [json.loads(line) for line in self.lines("inbox/" + lane + ".jsonl")]

    def http(self, queries=None, *, authorizations=None):
        routes, hits = {}, []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                hits.append(path)
                if queries is not None:
                    queries.append(self.path)
                if authorizations is not None:
                    authorizations.append(self.headers.get("Authorization"))
                response = routes.get(path, (404, {}))
                if callable(response):
                    response = response()
                if response is None:  # the server hangs up without an answer
                    self.close_connection = True
                    return
                code, value, *options = response
                size = options[0] if options else None
                headers = options[1] if len(options) > 1 else {}
                body = json.dumps(value).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(size if size is not None else len(body)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        server = ThreadingServer(("127.0.0.1", 0), Handler)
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

    def loop(self, *args, rc=0):
        proc = subprocess.run([str(FLEET), "pr-loop", *args], env=self.env, capture_output=True,
                              text=True, timeout=15)
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return proc.stdout

    def goal_pass(self, key, *, host="gitlab", host_name="lab"):
        import inspect
        import re
        import shlex
        sys.path.insert(0, str(ROOT / "lib"))
        import fleet_pr_loop
        named = {"host_name": host_name} if "host_name" in inspect.signature(fleet_pr_loop.goal_doc).parameters else {}
        goal = fleet_pr_loop.goal_doc(key, "author", "test-poll-a", host=host, **named)
        title = goal["phases"][0]["title"]
        snapshot_command = shlex.split(re.search(r"`([^`]+) > SNAP.json`", title)[1])
        snap = json.loads(self.loop(*snapshot_command[2:]))
        self.put("lane-snap", snap)
        update = re.search(r"`fleet pr-loop (update [^`]+)`", goal["phases"][1]["title"])[1]
        return snap, self.loop(*shlex.split(update.replace("SNAP.json", str(self.state / "lane-snap"))))

    def kill_before_delivery(self):
        block = self.state / "block-wake"
        block.touch()
        proc = subprocess.Popen([str(FLEET), "pr-loop", "poll", "run", "--interval", "2"],
                                env=self.env, start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 5
            while not (self.state / "wake-entered").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue((self.state / "wake-entered").exists())
            self.assertFalse(self.lines("transport"))
        finally:
            import signal
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            block.unlink()

    def wake_flow(self, reason, failure, expected):
        key, path, url, routes, _hits, pr = self.gitlab(
            role="reviewer" if reason == "new-commit-after-approval" else "author")
        wrong, wrong_routes, wrong_hits = self.http()
        self.add_host("gitlab", api=wrong, name="other")
        wrong_routes[path] = (200, {"state": "merged", "sha": SHA})
        registry = self.get("pr-loops.json")
        registry["loops"][key].update(hostName="lab", url=pr["web_url"])
        self.put("pr-loops.json", registry)
        if reason == "new-commit-after-approval":
            routes[path + "/approvals"] = (200, {"approved_by": [
                {"user": {"username": "fixture-author"}, "commit_sha": SHA}]})
        self.assertEqual(self.fleet("once")["sent"], 0)
        before, _ = self.goal_pass(key)
        if reason == "first-comment":
            routes[path + "/discussions"] = (200, [{"id": "note", "individual_note": True, "notes": [
                {"id": 1, "body": "Follow up", "author": {"username": "reviewer"}}]}])
        elif reason == "new-commit-after-approval":
            pr["sha"] = "b" * 40
        elif reason == "needs-work":
            pr["detailed_merge_status"] = "requested_changes"
        elif reason == "checks-red":
            pr["head_pipeline"] = {"status": "failed"}
        elif reason == "ready":
            pr.update(detailed_merge_status="mergeable", head_pipeline={"status": "success"})
            routes[path + "/approvals"] = (200, {"approved_by": [{"user": {"username": "reviewer"}}]})
        else:
            pr["state"] = "closed"

        if failure == "reject":
            (self.state / "reject-wakes").touch()
            self.assertGreater(self.fleet("once")["waiting"], 0)
            (self.state / "reject-wakes").unlink()
        elif failure == "kill":
            self.kill_before_delivery()

        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assertEqual(len(self.lines("transport")), 1)
        self.assertTrue(self.inbox("test-poll-a")[0]["text"].endswith(": " + reason))
        stale = self.state / "before"
        self.put("before", before)
        old = self.loop("update", key, str(stale))
        self.assertIn("state=done" if reason == "closed" else "state=waiting-on-us", old)
        self.assertIn("reason " + reason, old)
        after, updated = self.goal_pass(key)
        self.assertEqual(after.get("wakeReasons"), [reason])
        self.assertIn("reason " + reason, updated)
        self.assertIn(expected, updated)
        fresh = json.loads(self.loop("snapshot", "gitlab", key))
        self.assertEqual(fresh["wakeEvents"], [])
        self.assertEqual(wrong_hits, [])
        self.loop("snapshot", "gitlab", key, "--host-name", "other", rc=1)
        if reason != "closed":
            after["pr"]["url"] = wrong + "/example/lab/-/merge_requests/9"
            self.put("wrong-server", after)
            self.loop("update", key, str(self.state / "wrong-server"), rc=1)
        self.assertEqual(self.get("pr-loops.json")["loops"][key]["hostName"], "lab")

    def test_first_comment_round_trip(self):
        self.wake_flow("first-comment", "reject", "reply on thread")

    def test_reviewed_commit_round_trip(self):
        self.wake_flow("new-commit-after-approval", "reject", "re-review")

    def test_needs_work_round_trip(self):
        self.wake_flow("needs-work", "reject", "address the needs-work review")

    def test_checks_red_round_trip(self):
        self.wake_flow("checks-red", "reject", "fix the failing build")

    def test_ready_round_trip(self):
        self.wake_flow("ready", "reject", "prepare the merge decision")

    def test_closed_round_trip(self):
        self.wake_flow("closed", "reject", "state=done")

    def test_first_comment_survives_kill(self):
        self.wake_flow("first-comment", "kill", "reply on thread")

    def test_reviewed_commit_survives_kill(self):
        self.wake_flow("new-commit-after-approval", "kill", "re-review")

    def test_needs_work_survives_kill(self):
        self.wake_flow("needs-work", "kill", "address the needs-work review")

    def test_checks_red_survives_kill(self):
        self.wake_flow("checks-red", "kill", "fix the failing build")

    def test_ready_survives_kill(self):
        self.wake_flow("ready", "kill", "prepare the merge decision")

    def test_closed_survives_kill(self):
        self.wake_flow("closed", "kill", "state=done")

    def compatibility_host(self, kind, role, *, with_bot=False, with_url=False, authorizations=None, server=None):
        """Mutable source shared by the poller, direct snapshots, and discovery."""
        repo = "example/" + kind if kind != "ado" else "example/project/ado"
        key = repo + "#1"
        mine, other = "fixture-author", "outside"
        author = mine if role == "author" else other
        if kind == "github":
            self.put("watch.json", {"prSweep": {"repos": [repo], "hosts": [
                {"kind": "github", "account": mine, "repos": [repo]}]}})

            def publish(phase):
                checks = "FAILURE" if phase else "SUCCESS"
                pr = {"isDraft": False, "updatedAt": "2026-01-0%d" % (phase + 1),
                      "headRefOid": "b" * 40 if phase == 2 else SHA, "author": {"login": author},
                      "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks}}}]}}
                if with_bot:
                    pr["comments"] = {"nodes": [{"databaseId": 9, "body": "Build notice",
                                                  "author": {"login": "automated", "__typename": "Bot"}}]}
                if role == "reviewer":
                    pr["reviewRequests"] = {"nodes": [{"requestedReviewer": {"login": mine}}]}
                    pr["reviews"] = {"nodes": [] if phase else [
                        {"id": "approval", "author": {"login": mine}, "state": "APPROVED", "commit": {"oid": SHA}}]}
                self.put("api-mode", {"discover": {"1": repo}, "extra": {"1": pr}})

            return key, publish

        url, routes, _hits = server or self.http(authorizations=authorizations)
        config = {"kind": kind, "org": "example", "project": "project", "base": url, "repos": ["ado"]} if kind == "ado" else {
            "kind": kind, "api": url, "repos": [repo]}
        self.put("watch.json", {"prSweep": {"repos": [repo], "hosts": [config]}})
        if kind == "gitlab":
            path = "/projects/example%2Fgitlab/merge_requests/1"
            routes.update({"/user": (200, {"id": 1, "username": mine}),
                           "/merge_requests": (200, [{"references": {"full": repo + "!1"}}]),
                           path + "/discussions": (200, [{"id": "bot", "individual_note": True, "notes": [
                               {"id": 9, "body": "Build notice", "author": {"username": "project_10_bot"}}]}]
                               if with_bot else [])})

            def publish(phase):
                routes[path] = (200, {"state": "opened", "sha": "b" * 40 if phase == 2 else SHA,
                                      "author": {"username": author}, "reviewers": [{"username": mine}],
                                      "head_pipeline": {"status": "failed" if phase else "success"},
                                      "web_url": url + "/example/gitlab/-/merge_requests/1"})
                routes[path + "/approvals"] = (200, {"approved_by": (
                    [{"user": {"username": mine}}] if role == "reviewer" and not phase else [])})

        elif kind == "bitbucket":
            path = "/repositories/example/bitbucket/pullrequests/1"
            routes.update({"/user": (200, {"uuid": mine}),
                           path.rsplit("/", 1)[0]: (200, {"values": [{"id": 1}]}),
                           **{path + "/" + field: (200, {"values": []}) for field in ("comments", "tasks", "activity")}})
            if with_bot:
                routes[path + "/comments"] = (200, {"values": [
                    {"id": 9, "user": {"uuid": "automated", "type": "app_user"}, "content": {"raw": "Build notice"}}]})

            def publish(phase):
                you = {"uuid": mine}
                routes[path] = (200, {"state": "OPEN", "source": {"commit": {"hash": "b" * 40 if phase == 2 else SHA}},
                                      "author": {"uuid": author}, "reviewers": [you], "participants": (
                                          [{"user": you, "approved": True}] if role == "reviewer" and not phase else [])})
                if with_url:
                    routes[path][1]["links"] = {"html": {"href": url + "/example/bitbucket/pull-requests/1"}}
                routes[path + "/statuses"] = (200, {"values": [{"state": "FAILED" if phase else "SUCCESSFUL"}]})

        else:
            path = "/project/_apis/git/repositories/ado/pullRequests/1"
            routes.update({"/_apis/connectionData": (200, {"authenticatedUser": {"id": mine}}),
                           "/project/_apis/git/pullrequests": (200, {"value": [
                               {"pullRequestId": 1, "repository": {"name": "ado", "project": {"name": "project"}}}]}),
                           path + "/threads": (200, {"value": [{"id": 9, "comments": [
                               {"id": 1, "content": "Build notice", "author": {"id": "automated", "isBot": True}}]}]
                               if with_bot else []})})

            def publish(phase):
                routes[path] = (200, {"status": "active", "lastMergeSourceCommit": {
                    "commitId": "b" * 40 if phase == 2 else SHA},
                    "createdBy": {"id": author}, "reviewers": [{"id": mine, "vote": 0 if phase else 10}]})
                routes[path + "/statuses"] = (200, {"value": [{"state": "failed" if phase else "succeeded"}]})

        return key, publish

    def parity_capture(self, fleet, trace, *args, stdin=None):
        proc = subprocess.run([str(fleet), "pr-loop", *args], input=stdin,
                              env=self.env, capture_output=True, text=True, timeout=15)
        trace.append([proc.returncode, proc.stdout, proc.stderr])
        return proc

    def normalize_parity(self, result):
        # Preserve distinct host origins and normalize only the fixture's ephemeral paths and ports.
        ports = {}
        def fixture_port(match):
            return ports.setdefault(match[0], "http://127.0.0.1:PORT%d" % (len(ports) + 1))
        text = json.dumps(result).replace(str(self.state), "<state>")
        # The captures are older than the word that says that nobody gave a tool answer (issue #1168).
        text = text.replace(r'\"--tools-unanswered\", ', "")
        return json.loads(re.sub(r"http://127\.0\.0\.1:[0-9]+", fixture_port, text))

    def assert_legacy_parity(self, label, run):
        # These captures come from 96d86ba (the PR base before the poller). Use a real copy to verify them locally.
        expected = parity_capture_for(label)
        baseline = os.environ.get("TAFK_POLLER_PARITY_BASE")
        if baseline:
            self.assertEqual(run(Path(baseline)), expected)
        self.assertEqual(run(FLEET), expected)

    def check_commands_match_legacy(self, kind, role):
        lane = "test-poll-a"
        rows_path = self.state / "discovery.jsonl"
        goal = self.state / "fixture-goal.json"
        goal.touch()
        (self.state / "goal-wait").mkdir()

        def run(fleet, key, kind, role, publish):
            shutil.rmtree(self.state / "pr-sweep", ignore_errors=True)
            (self.state / "sweep-sends").unlink(missing_ok=True)
            self.put("pr-loops.json", {"loops": {}})
            self.put("roster.json", {lane: {"role": "worker", "status": "parked", "cli": "codex"}})
            self.put("decisions.jsonl", {"id": "Q12", "status": "open"})
            self.put("goal-wait/" + lane + ".json", {"prLoop": key, "goal": str(goal),
                                                     "goalMtime": goal.stat().st_mtime, "calls": ["Q12"]})
            trace = []

            def cli(*args, stdin=None, rc=0):
                proc = self.parity_capture(fleet, trace, *args, stdin=stdin)
                self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
                return proc.stdout

            def discover_sweep():
                cli("discover", "--config", str(self.state / "watch.json"), "--out", str(rows_path))
                rows = self.lines(rows_path.name)
                self.assertEqual([json.loads(row)["pr"]["key"] for row in rows], [key])
                trace.extend(rows)
                return cli("sweep", str(rows_path), "--cli", "codex")

            publish(0)
            unregistered = cli("snapshot", kind, key)
            cli("update", key, "-", stdin=unregistered, rc=1)
            self.assertIn("waiting-on-them", discover_sweep())
            self.assertEqual(self.get("pr-loops.json")["loops"], {})
            self.put("pr-loops.json", {"loops": {key: {"key": key, "host": kind, "as": role,
                                                       "lane": lane, "state": "waiting-on-them"}}})
            registered = cli("snapshot", kind, key)
            self.assertEqual(json.loads(registered), json.loads(unregistered))
            self.assertIn("state=waiting-on-them", cli("update", key, "-", stdin=registered))
            publish(1)
            active = cli("snapshot", kind, key)
            self.assertIn("state=waiting-on-us", cli("update", key, "-", stdin=active))
            self.assertIn("idle lane=", discover_sweep())
            self.assertIn("idle lane=", discover_sweep())
            self.assertEqual(self.lines("sweep-sends"), [])
            publish(2)
            self.assertIn("WAKE " + key, discover_sweep())
            sends = self.lines("sweep-sends")
            self.assertEqual(len(sends), 1)
            self.assertEqual(json.loads(sends[0])[0], lane)
            registry = self.get("pr-loops.json")
            self.assertIsNotNone(registry["loops"][key].pop("updated"))
            self.assertFalse((self.state / "pr-poller" / "checkpoints.json").exists())
            return self.normalize_parity({"trace": trace, "registry": registry, "sends": sends})

        with self.subTest(kind=kind, role=role):
            key, publish = self.compatibility_host(kind, role)
            self.assert_legacy_parity(kind + "-" + role,
                                      lambda fleet: run(fleet, key, kind, role, publish))

    def test_checkpoint_free_legacy_server_selection(self):
        first, second = self.http(), self.http()
        key = "example/gitlab#1"
        path = "/projects/example%2Fgitlab/merge_requests/1"
        separate_web = "http://web.example.invalid/example/gitlab/-/merge_requests/1"

        for name, (api, routes, _hits) in (("one", first), ("two", second)):
            routes.update({"/user": (200, {"id": 1, "username": "fixture-author"}),
                           path: (200, {"state": "opened", "sha": SHA, "title": name,
                                        "author": {"username": "fixture-author"},
                                        "web_url": api + "/example/gitlab/-/merge_requests/1"}),
                           path + "/approvals": (200, {"approved_by": []}),
                           path + "/discussions": (200, [])})

        def run(fleet, case):
            configs = [{"kind": "gitlab", "name": name, "api": api}
                       for name, (api, _routes, _hits) in (("one", first), ("two", second))]
            first_pr = first[1][path][1]
            first_pr["web_url"] = separate_web if case.startswith("web-") else first[0] + "/pr/1"
            hosts = configs if case.startswith("two-") else configs[:1]
            self.put("watch.json", {"prSweep": {"hosts": hosts}})
            entry = {"key": key, "lane": "test-poll-a", "as": "author",
                     "host": "bitbucket" if case == "wrong-kind" else "gitlab"}
            if case == "web-saved":
                entry["url"] = separate_web
            self.put("pr-loops.json", {"loops": {key: entry}})
            trace = []
            for step in range(2):
                flags = ("--host-name", "two") if case == "two-named" and not step else ()
                if step and case == "renamed":
                    hosts[0]["name"] = "renamed"
                    self.put("watch.json", {"prSweep": {"hosts": hosts}})
                snap = self.parity_capture(fleet, trace, "snapshot", "gitlab", key, *flags)
                self.assertEqual(snap.returncode, 0, snap.stderr)
                selected = "two" if flags else "one"
                self.assertEqual(json.loads(snap.stdout)["pr"]["title"], selected)
                updated = self.parity_capture(fleet, trace, "update", key, "-", stdin=snap.stdout)
                self.assertEqual(updated.returncode, 0, updated.stderr)
            registry = self.get("pr-loops.json")
            registry["loops"][key].pop("updated", None)
            return self.normalize_parity({"trace": trace, "registry": registry, "sends": self.lines("sweep-sends")})

        for case in ("web-first", "web-saved", "two-default", "two-named", "renamed", "wrong-kind"):
            with self.subTest(case=case):
                self.assert_legacy_parity(case, lambda fleet: run(fleet, case))

    def check_watch_start_and_sweep_match_legacy(self, *pairs):
        lane = "test-poll-a"
        repo = "example/gitlab"
        key = repo + "#1"
        path = "/projects/example%2Fgitlab/merge_requests/1"
        separate_web = "http://web.example.invalid/example/gitlab/-/merge_requests/1"
        api, routes, _ = self.http()
        other_api, other_routes, _ = self.http()
        other_routes.update({"/user": (200, {"id": 2, "username": "fixture-author"}),
                             "/merge_requests": (200, [])})
        rows = str(self.state / "discovery.jsonl")

        def run(fleet, case, role):
            for name in ("sweep-sends", "launches"):
                (self.state / name).unlink(missing_ok=True)
            shutil.rmtree(self.state / "pr-sweep", ignore_errors=True)
            launch = case == "new-separate-web"
            hosts = [{"kind": "gitlab", "api": api}]
            if case in {"renamed", "two-hosts"}:
                hosts[0]["name"] = "one"
            if case == "two-hosts":
                hosts.append({"kind": "gitlab", "api": other_api, "name": "two"})
            config = {"prSweep": {"repos": [repo], "hosts": hosts}}
            self.put("watch.json", config)
            entry = {"key": key, "lane": lane, "as": role, "state": "waiting-on-them",
                     "host": "bitbucket" if case == "wrong-kind" else "gitlab"}
            if case == "saved-url":
                entry["url"] = separate_web
            self.put("pr-loops.json", {"loops": {} if launch else {key: entry}})
            self.put("roster.json", {} if launch else {lane: {"status": "parked", "cli": "codex"}})
            routes.update({"/user": (200, {"id": 1, "username": "fixture-author"}),
                           "/merge_requests": (200, [{"references": {"full": repo + "!1"}}]),
                           path + "/approvals": (200, {"approved_by": []}),
                           path + "/discussions": (200, [])})
            trace = []
            for step, head in enumerate("abc" if not launch else "a"):
                if step and case == "renamed":
                    hosts[0]["name"] = "renamed"
                    self.put("watch.json", config)
                web = separate_web if launch or (step and case == "changed-url") else api + "/pr/1"
                pr = {"state": "opened", "sha": head * 40, "web_url": web,
                      "author": {"username": "fixture-author" if role == "author" else "outside"},
                      "reviewers": [{"username": "fixture-author"}],
                      "head_pipeline": {"status": "failed"}}
                if case == "needs-work":
                    pr.update(detailed_merge_status="requested_changes", head_pipeline={"status": "success"})
                routes[path] = (200, pr)
                discovery = self.parity_capture(fleet, trace, "discover", "--config", str(self.state / "watch.json"),
                                                "--out", rows)
                self.assertEqual(discovery.returncode, 0, discovery.stderr)
                trace.extend(self.lines("discovery.jsonl"))
                sweep = self.parity_capture(fleet, trace, "sweep", rows, "--cli", "codex")
                self.assertEqual(sweep.returncode, 0, sweep.stdout + sweep.stderr)
                self.assertIn(("START " if launch else "WAKE ") + key, sweep.stdout)
                if not launch:
                    snap = self.parity_capture(fleet, trace, "snapshot", "gitlab", key)
                    self.assertEqual(snap.returncode, 0, snap.stderr)
                    update = self.parity_capture(fleet, trace, "update", key, "-", stdin=snap.stdout)
                    self.assertEqual(update.returncode, 0, update.stderr)
            registry = self.get("pr-loops.json")
            entry = registry["loops"][key]
            entry.pop("updated", None)
            entry.pop("createdAt", None)
            sends, launches = self.lines("sweep-sends"), self.lines("launches")
            self.assertEqual((len(sends), len(launches)), (0, 1) if launch else (3, 0))
            self.assertFalse((self.state / "pr-poller" / "checkpoints.json").exists())
            goal = json.loads(Path(entry["goal"]).read_text()) if launch else {}
            return self.normalize_parity({"trace": trace, "registry": registry, "sends": sends,
                                          "launches": launches, "goal": goal.get("prLoop"),
                                          "goalPhases": goal.get("phases")})

        for case, role in pairs:
            with self.subTest(case=case, role=role):
                self.assert_legacy_parity("watch-" + case + "-" + role, lambda fleet: run(fleet, case, role))

    def test_updates_without_a_checkpoint_replace_stale_poll_observations(self):
        key, _path, _url, _routes, _hits, pr = self.gitlab()
        checkpoint = self.state / "pr-poller" / "checkpoints.json"

        def record_lane_pass():
            snap = self.loop("snapshot", "gitlab", key)
            self.put("lane-snap", json.loads(snap))
            return self.loop("update", key, str(self.state / "lane-snap"))

        for lane_saw_new_head in (False, True):
            with self.subTest(lane_saw_new_head=lane_saw_new_head):
                self.tracks((key, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}))
                checkpoint.unlink(missing_ok=True)
                pr.update(sha=SHA, head_pipeline={"status": "failed"})
                self.assertEqual(self.fleet("once")["sent"], 1)
                self.assertIn("reason checks-red", record_lane_pass())
                checkpoint.write_text("{")
                if lane_saw_new_head:
                    pr["sha"] = "b" * 40
                else:
                    pr["head_pipeline"] = {"status": "success"}
                record_lane_pass()
                entry = self.get("pr-loops.json")["loops"][key]
                checkpoint.unlink()
                pr["head_pipeline"] = {"status": "failed"}
                self.assertEqual(self.fleet("once")["sent"], 0 if lane_saw_new_head else 1)
                self.assertNotIn("seenPollFingerprint", entry)
                self.assertNotIn("seenPollObservation", entry)
                self.assertEqual(self.fleet("once")["sent"], 0)

    def test_first_azure_poll_does_not_repeat_a_comment_seen_by_legacy_update(self):
        api, routes, _ = self.http()
        key = "example/project/ado#1"
        path = "/project/_apis/git/repositories/ado/pullRequests/1"
        human = {"id": 1, "content": "Please clarify", "author": {"id": "outside"},
                 "publishedDate": "2026-01-01T00:00:00Z"}
        bot = {"id": 2, "content": "Build notice", "author": {"id": "automated", "isBot": True},
               "publishedDate": "2026-01-01T00:00:01Z"}
        self.add_host("ado", org="example", project="project", base=api, repos=["ado"])
        self.tracks((key, {"host": "ado", "as": "author", "lane": "test-poll-a"}))
        routes.update({
            "/_apis/connectionData": (200, {"authenticatedUser": {"id": "fixture-author"}}),
            path: (200, {"status": "active", "createdBy": {"id": "fixture-author"},
                         "lastMergeSourceCommit": {"commitId": SHA}, "reviewers": []}),
            path + "/statuses": (200, {"value": [{"state": "succeeded"}]}),
            path + "/threads": (200, {"value": [{"id": 1, "status": "active",
                                               "threadContext": {"filePath": "/example.py"},
                                               "comments": [human, bot]}]}),
        })
        self.put("lane-snap", json.loads(self.loop("snapshot", "ado", key)))
        self.loop("update", key, str(self.state / "lane-snap"))
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assertEqual(self.fleet("once")["sent"], 0)
        human["content"] = "Please clarify the changed behavior"
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_status_detects_deleted_and_structurally_damaged_checkpoints(self):
        active = snapshot(FIRST)
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.once(active)
        self.assertEqual(self.fleet("status", "--json")["status"], "ok")
        path = "pr-poller/checkpoints.json"
        good = self.get(path)
        for field in ("comments", "threadFacts", "deleted"):
            with self.subTest(field=field):
                self.put(path, good)
                if field == "deleted":
                    (self.state / path).unlink()
                else:
                    damaged = self.get(path)
                    damaged["prs"][FIRST][field] = None
                    self.put(path, damaged)
                status = self.fleet("status", "--json", rc=1)
                self.assertEqual(status["status"], "degraded")
                self.assertIn("checkpointError", status)
                if field != "deleted":
                    self.assertEqual(self.once(active, rc=1)["errors"], 1)
        self.once(active)
        self.assertEqual(self.fleet("status", "--json")["status"], "ok")

    def check_stopped_poller_sweeps_stay_quiet(self, kind, role):
        lane = "test-poll-a"
        goal = self.state / "fixture-goal.json"
        goal.touch()
        (self.state / "goal-wait").mkdir()
        with self.subTest(kind=kind, role=role):
            shutil.rmtree(self.state / "pr-poller", ignore_errors=True)
            shutil.rmtree(self.state / "pr-sweep", ignore_errors=True)
            (self.state / "sweep-sends").unlink(missing_ok=True)
            key, publish = self.compatibility_host(kind, role, with_bot=True)
            self.tracks((key, {"host": kind, "as": role, "lane": lane}))
            self.put("roster.json", {lane: {"role": "worker", "status": "live", "cli": "codex"}})
            publish(1)
            self.assertEqual(self.fleet("once")["checked"], 1)
            tracked = json.loads(self.loop("snapshot", kind, key))
            self.assertIn("sweepFingerprint", tracked)
            self.assertTrue(any(c["body"] == "Build notice" for th in tracked["threads"] for c in th["comments"]))
            self.put("lane-pass", tracked)
            self.assertIn("state=waiting-on-us", self.loop("update", key, str(self.state / "lane-pass")))
            self.put("roster.json", {lane: {"role": "worker", "status": "parked", "cli": "codex"}})
            self.put("decisions.jsonl", {"id": "Q12", "status": "open"})
            self.put("goal-wait/" + lane + ".json", {"prLoop": key, "goal": str(goal),
                                                     "goalMtime": goal.stat().st_mtime, "calls": ["Q12"]})
            out = str(self.state / "discovery.jsonl")
            for _ in range(2):
                self.loop("discover", "--config", str(self.state / "watch.json"), "--out", out)
                self.assertIn("idle lane=", self.loop("sweep", out, "--cli", "codex"))
            self.assertEqual(self.lines("sweep-sends"), [])

    def test_bad_checkpoint_uses_legacy_snapshot_and_update_and_degrades_status(self):
        key, publish = self.compatibility_host("gitlab", "author")
        self.tracks((key, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}))
        publish(1)
        legacy = self.loop("snapshot", "gitlab", key)
        self.put("lane-pass", json.loads(legacy))
        legacy_update = self.loop("update", key, str(self.state / "lane-pass"))
        self.assertEqual(self.fleet("once")["checked"], 1)
        path = self.state / "pr-poller/checkpoints.json"
        doc = self.get("pr-poller/checkpoints.json")
        doc["prs"][key]["delivered"] = [None]
        for damaged in ('{"prs":', json.dumps({"prs": {key: {}}, "backoff": {}}), json.dumps(doc)):
            path.write_text(damaged)
            with self.subTest(damaged=damaged, command="status"):
                health = self.fleet("status", "--json", rc=1)
                self.assertEqual(health["status"], "degraded")
                self.assertIn("checkpoints.json", health["checkpointError"])
            with self.subTest(damaged=damaged, command="lane"):
                self.assertEqual(self.loop("snapshot", "gitlab", key), legacy)
                self.assertEqual(self.loop("update", key, str(self.state / "lane-pass")), legacy_update)
                self.assertEqual(path.read_text(), damaged)

    def check_two_unnamed_hosts_keep_polling(self, kind):
        with self.subTest(kind=kind):
            shutil.rmtree(self.state / "pr-poller", ignore_errors=True)
            shutil.rmtree(self.state / "pr-sweep", ignore_errors=True)
            key, publish = self.compatibility_host(kind, "author")
            if kind == "github":
                other = {"account": "other", "repos": ["example/other"]}
            else:
                api, routes, _ = self.http()
                if kind == "ado":
                    other = {"base": api, "org": "example", "project": "other", "repos": ["other"]}
                    routes.update({"/_apis/connectionData": (200, {"authenticatedUser": {"id": "other"}}),
                                   "/other/_apis/git/pullrequests": (200, {"value": []})})
                else:
                    other = {"api": api, "repos": ["example/other"]}
                    routes.update({"/user": (200, {"id": 2, "username": "other", "uuid": "other"}),
                                   "/merge_requests": (200, []),
                                   "/repositories/example/other/pullrequests": (200, {"values": []})})
            self.add_host(kind, **other)
            self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a"}))
            publish(0)
            self.assertEqual(self.fleet("once")["checked"], 1)
            snap = json.loads(self.loop("snapshot", kind, key))
            self.put("lane-snap", snap)
            self.loop("update", key, str(self.state / "lane-snap"))
            out = str(self.state / "discovery.jsonl")
            self.loop("discover", "--out", out)
            self.assertIn("SKIP " + key, self.loop("sweep", out))
            self.assertEqual(self.fleet("once")["sent"], 0)
            for line in self.lines("discovery.jsonl"):
                self.assertNotIn("hostName", json.loads(line)["pr"])
            self.assertNotIn("hostName", self.get("pr-loops.json")["loops"][key])
            self.assertNotIn("hostName", json.loads(self.loop("snapshot", kind, key))["pr"])
            publish(1)
            self.assertEqual(self.fleet("once")["sent"], 1)
            self.assertEqual(self.fleet("once")["sent"], 0)

    def test_github_named_accounts_can_both_read_the_registered_server(self):
        key, publish = self.compatibility_host("github", "author")
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"][0].update(name="one")
        self.put("watch.json", cfg)
        self.add_host("github", name="two", account="other", repos=["example/other"])
        self.tracks((key, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        publish(0)
        self.assertEqual(self.fleet("once")["checked"], 1)
        first = self.get("pr-loops.json")["loops"][key]
        self.assertEqual(first["hostName"], "one")
        out = str(self.state / "discovery.jsonl")
        self.loop("discover", "--out", out)
        self.assertEqual({json.loads(line)["pr"]["hostName"] for line in self.lines("discovery.jsonl")},
                         {"one", "two"})
        self.loop("sweep", out)

        publish(1)
        api = self.get("api-mode")
        api["hideDiscovery"] = ["fixture-fixture-author"]
        self.put("api-mode", api)
        self.loop("discover", "--out", out)
        self.assertEqual([json.loads(line)["pr"]["hostName"] for line in self.lines("discovery.jsonl")], ["two"])
        self.assertIn("WAKE " + key, self.loop("sweep", out))
        snap = json.loads(self.loop("snapshot", "github", key, "--host-name", "two"))
        self.assertEqual(snap["pr"]["hostName"], "two")
        self.put("lane-snap", snap)
        self.loop("update", key, str(self.state / "lane-snap"))
        current = self.get("pr-loops.json")["loops"][key]
        self.assertEqual((current["hostName"], current["serverKey"]), ("one", first["serverKey"]))
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"].pop(0)
        self.put("watch.json", cfg)
        self.assertEqual(self.fleet("once")["checked"], 1)

    def test_polled_server_remains_pinned_when_checkpoint_is_damaged(self):
        key, path, api, routes, hits, pr = self.gitlab()
        other_api, other_routes, other_hits = self.http()
        other_url = pr["web_url"].replace(api, other_api)
        other_routes.update(routes)
        other_routes[path] = (200, dict(pr, web_url=other_url))
        cfg = self.get("watch.json")
        active = next(host for host in cfg["prSweep"]["hosts"] if host["kind"] == "gitlab")
        active.pop("name")
        cfg["prSweep"]["hosts"] = [{"kind": "gitlab", "api": other_api}, active]
        self.put("watch.json", cfg)
        registry = self.get("pr-loops.json")
        registry["loops"][key]["url"] = pr["web_url"]
        self.put("pr-loops.json", registry)
        self.assertEqual(self.fleet("once")["checked"], 1)
        entry = self.get("pr-loops.json")["loops"][key]
        self.assertIn("serverKey", entry)
        self.assertNotIn("bindingRevision", entry)
        checkpoint = self.state / "pr-poller/checkpoints.json"
        checkpoint.write_text("{")

        snap = json.loads(self.loop("snapshot", "gitlab", key))
        self.assertEqual(snap["pr"]["url"], pr["web_url"])
        self.assertEqual(hits.count(path), 2)
        self.assertEqual(other_hits, [])
        self.put("lane-snap", snap)
        self.loop("update", key, str(self.state / "lane-snap"))
        snap["pr"]["url"] = other_url
        self.put("lane-snap", snap)
        proc = self.parity_capture(FLEET, [], "update", key, str(self.state / "lane-snap"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("registered PR server URL cannot change", proc.stderr)
        self.assertEqual(self.get("pr-loops.json")["loops"][key]["url"], pr["web_url"])
        checkpoint.unlink()
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(other_hits, [])

    def test_ack_and_babysit_reject_wrong_server_without_aborting_other_rows(self):
        key, _path, _api, _routes, _hits, pr = self.gitlab()
        self.tracks((key, {"host": "gitlab", "as": "author", "lane": "WATCH"}),
                    (SECOND, {"host": "github", "as": "author", "lane": "WATCH"}))
        self.put("api-mode", {})
        self.fleet("once")
        snap = json.loads(self.loop("snapshot", "gitlab", key))
        snap["pr"].update(url="http://outside.example.invalid/pr/9", build="failing")
        snap["threads"] = [{"id": "one", "comments": [{"id": "reply", "author": "outside", "body": "question"}]}]
        self.put("lane-snap", snap)
        before = self.get("pr-loops.json")["loops"][key]
        for command, item in (("check-ack", "build"), ("ack", "one")):
            with self.subTest(command=command):
                proc = self.parity_capture(FLEET, [], command, key, str(self.state / "lane-snap"), item)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("registered PR server URL cannot change", proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(self.get("pr-loops.json")["loops"][key], before)

        snap.update(threads=[])
        snap["pr"]["build"] = "passing"
        self.put("lane-snap", [snap, snapshot(SECOND, title="Independent row")])
        self.env["FLEET_ROLE"] = "watch"
        proc = self.parity_capture(FLEET, [], "babysit", str(self.state / "lane-snap"))
        self.assertIn("FAIL " + key + " registered PR server URL cannot change", proc.stdout)
        self.assertIn("QUIET " + SECOND, proc.stdout)
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("Traceback", proc.stderr)
        registry = self.get("pr-loops.json")["loops"]
        self.assertEqual(registry[key], before)
        self.assertEqual(registry[key]["url"], pr["web_url"])
        self.assertEqual(registry[SECOND]["headSha"], SHA)

    def gitlab_pair(self):
        key, path, api, routes, hits, pr = self.gitlab()
        other = "example/second#9"
        other_path = "/projects/example%2Fsecond/merge_requests/9"
        other_pr = dict(pr, web_url=api + "/example/second/-/merge_requests/9")
        routes.update({other_path: (200, other_pr),
                       other_path + "/approvals": routes[path + "/approvals"],
                       other_path + "/discussions": routes[path + "/discussions"]})
        self.tracks(*[(item, {"host": "gitlab", "as": "author", "lane": "test-poll-a"})
                      for item in (key, other)])
        self.put("watch.json", {"prSweep": {"repos": ["example/lab", "example/second"],
                                          "hosts": [{"kind": "gitlab", "api": api}]}})
        return key, other, pr, other_pr, hits

    def check_damaged_attempt_history(self, field, value):
        key, other, pr, other_pr, _hits = self.gitlab_pair()
        self.assertEqual(self.fleet("once")["checked"], 2)
        self.assertEqual(self.fleet("status", "--json")["status"], "ok")
        checkpoint = "pr-poller/checkpoints.json"
        good = self.get(checkpoint)
        field = key if field == "<key>" else field
        with self.subTest(field=field, value=value):
            self.put(checkpoint, good)
            damaged = self.get(checkpoint)
            target = damaged["attempted"] if "#" in field else damaged
            target[field] = value
            self.put(checkpoint, damaged)
            health = self.fleet("status", "--json", rc=1)
            self.assertEqual(health["status"], "degraded")
            self.assertEqual(self.get(checkpoint), damaged)
            before = len(self.inbox("test-poll-a"))
            for candidate in (pr, other_pr):
                candidate["head_pipeline"] = {"status": "failed"}
            report = self.fleet("once")
            self.assertEqual((report["checked"], report["errors"], report["sent"]), (2, 0, 2))
            wakes = self.inbox("test-poll-a")[before:]
            self.assertTrue(any(other in row["text"] for row in wakes))
            self.assertTrue(health["checkpointRepairs"])
            self.assertEqual(self.fleet("status", "--json", rc=1)["checkpointRepairs"],
                             report["checkpointRepairs"])
            self.assertEqual(self.fleet("once")["sent"], 0)
            self.assertEqual(self.fleet("status", "--json")["status"], "ok")

    def test_pending_events_and_valid_prs_survive_checkpoint_damage(self):
        key, other, pr, other_pr, _hits = self.gitlab_pair()
        self.assertEqual(self.fleet("once")["checked"], 2)
        checkpoint = "pr-poller/checkpoints.json"
        roster = self.get("roster.json")
        self.put("roster.json", {})
        for candidate in (pr, other_pr):
            candidate["head_pipeline"] = {"status": "failed"}
        self.assertEqual(self.fleet("once")["waiting"], 2)
        doc = self.get(checkpoint)
        saved = (self.state / checkpoint).read_text()
        self.assertTrue(doc["prs"][other]["pending"])
        self.put("roster.json", roster)
        (self.state / checkpoint).write_text(saved[:-4])
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")
        failed = self.fleet("once", rc=1)
        self.assertEqual((failed["checked"], failed["sent"]), (0, 0))
        self.assertEqual((self.state / checkpoint).read_text(), saved[:-4])
        self.assert_seen(0)

        doc["attempted"][key] = 5
        doc["prs"][key]["redFacts"] = [1]
        self.put(checkpoint, doc)
        health = self.fleet("status", "--json", rc=1)
        self.assertIn("checkpoints.json", health["checkpointError"])
        self.assertNotIn("wakeReasons", json.loads(self.loop("snapshot", "gitlab", key)))
        report = self.fleet("once", rc=1)
        self.assertEqual((report["checked"], report["sent"]), (1, 1))
        self.assertTrue(health["checkpointRepairs"])
        self.assertIn(other, self.inbox("test-poll-a")[0]["text"])
        self.assertEqual(self.get(checkpoint)["prs"][key]["redFacts"], [1])

    def test_malformed_host_only_blocks_prs_that_may_belong_to_it(self):
        key, other, pr, other_pr, hits = self.gitlab_pair()
        cfg = self.get("watch.json")
        self.assertEqual(self.fleet("once")["checked"], 2)
        checkpoint = "pr-poller/checkpoints.json"
        good = self.get(checkpoint)

        for bad_fields in ({"api": "http://bad.invalid:bad"}, {"api": "http://[bad"},
                           {"api": 5}, {"api": 0}):
            with self.subTest(bad_fields=bad_fields):
                self.put(checkpoint, good)
                cfg["prSweep"]["hosts"] = [dict({"kind": "gitlab", "repos": ["example/unrelated"]}, **bad_fields),
                                            cfg["prSweep"]["hosts"][-1]]
                self.put("watch.json", cfg)
                for candidate in (pr, other_pr):
                    candidate["head_pipeline"] = {"status": "failed"}
                report = self.fleet("once")
                self.assertEqual((report["checked"], report["errors"], report["sent"]), (2, 0, 2))
                health = self.fleet("status", "--json", rc=1)
                self.assertEqual(health["hostConfigErrors"], ["gitlab (prSweep.hosts entry 1)"])
                snap = json.loads(self.loop("snapshot", "gitlab", key))
                self.assertEqual(snap["pr"]["url"], pr["web_url"])

        for claim, checked in ((["example/lab"], 1), (None, 0)):
            with self.subTest(claim=claim):
                old_hits = len(hits)
                self.tracks(*[(item, {"host": "gitlab", "as": "author", "lane": "test-poll-a"})
                              for item in (key, other)])
                cfg["prSweep"]["hosts"][0]["repos"] = claim
                self.put("watch.json", cfg)
                report = self.fleet("once", rc=1)
                self.assertEqual(report["checked"], checked)
                self.assertNotIn("/projects/example%2Flab/merge_requests/9", hits[old_hits:])
                if checked:
                    self.assertEqual(json.loads(self.loop("snapshot", "gitlab", other))["pr"]["url"],
                                     other_pr["web_url"])

    def check_malformed_repo_hints(self, kind):
        with self.subTest(kind=kind):
            shutil.rmtree(self.state / "pr-poller", ignore_errors=True)
            key, publish = self.compatibility_host(kind, "author", with_url=True)
            cfg = self.get("watch.json")
            host = cfg["prSweep"]["hosts"][0]
            host.pop("repos")
            self.put("watch.json", cfg)
            self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a"}))
            publish(0)
            self.assertEqual(self.fleet("once")["checked"], 1)
            saved = self.get("pr-loops.json")
            row = saved["loops"][key]
            checkpoint = "pr-poller/checkpoints.json"
            good = self.get(checkpoint)
            field = "base" if kind == "ado" else "api"
            bad = dict(host, **{field: "http://bad.invalid:bad"})
            cfg["prSweep"]["hosts"] = [bad, host]
            self.put("watch.json", cfg)
            publish(1)
            for binding in ("url", "serverKey and url", "third server"):
                with self.subTest(binding=binding):
                    self.put(checkpoint, good)
                    self.put("pr-loops.json", saved)
                    current = self.get("pr-loops.json")
                    entry = current["loops"][key]
                    if binding == "url":
                        entry.pop("serverKey")
                    elif binding == "third server":
                        entry["url"] = "http://third.example.invalid/pr/1"
                    self.put("pr-loops.json", current)
                    before = len(self.inbox("test-poll-a"))
                    if binding == "third server":
                        report = self.fleet("once", rc=1)
                        self.assertEqual((report["checked"], report["sent"]), (0, 0))
                        self.assertEqual(self.get("pr-loops.json")["loops"][key]["url"], entry["url"])
                        self.loop("snapshot", kind, key, rc=1)
                    else:
                        report = self.fleet("once")
                        self.assertEqual((report["checked"], report["sent"]), (1, 1))
                        self.assertIn(key, self.inbox("test-poll-a")[before]["text"])
                        self.assertEqual(json.loads(self.loop("snapshot", kind, key))["pr"]["url"], row["url"])
            if kind == "ado":
                self.put(checkpoint, good)
                self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a"}))
                bad["project"] = "unrelated"
                self.put("watch.json", cfg)
                self.assertEqual(self.fleet("once")["checked"], 1)

    def check_repo_hints_choose_between_entries(self, kind, named, url_only):
        with self.subTest(kind=kind, named=named, url_only=url_only):
            self.same_server_repo_hints(kind, named, url_only)

    def same_server_repo_hints(self, kind, named, url_only):
        shutil.rmtree(self.state / "pr-poller", ignore_errors=True)
        authorizations = []
        key, publish = self.compatibility_host(kind, "author", with_url=True, authorizations=authorizations)
        cfg = self.get("watch.json")
        host = cfg["prSweep"]["hosts"][0]
        other = dict(host, repos=["other" if kind == "ado" else "example/other"])
        auth_type = "pat" if kind == "ado" else "bearer"
        self.env.update(POLLER_FIXTURE_FIRST="fixture-first", POLLER_FIXTURE_SECOND="fixture-second")
        host["auth"] = {"type": auth_type, "token": "env:POLLER_FIXTURE_FIRST"}
        other["auth"] = {"type": auth_type, "token": "env:POLLER_FIXTURE_SECOND"}
        expected = ("Basic " + base64.b64encode(b":fixture-first").decode("ascii")
                    if kind == "ado" else "Bearer fixture-first")
        if named:
            host["name"], other["name"] = "first", "second"
        cfg["prSweep"]["hosts"] = [other, host]
        self.put("watch.json", cfg)
        self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a"}))
        publish(0)
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(set(authorizations), {expected})
        authorizations.clear()
        saved = self.get("pr-loops.json")["loops"][key]
        if url_only:
            self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a", "url": saved["url"]}))
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(set(authorizations), {expected})
        authorizations.clear()
        snap = json.loads(self.loop("snapshot", kind, key))
        self.assertEqual(set(authorizations), {expected})
        self.assertEqual(snap["pr"]["url"], saved["url"])
        self.assertEqual(snap["pr"].get("hostName"), "first" if named else None)

        # Clear the account name to exercise URL-only selection in both controls.
        self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a", "url": saved["url"]}))
        cfg["prSweep"]["hosts"] = [dict(other, repos=host["repos"]), host]
        self.put("watch.json", cfg)
        self.assertEqual(self.fleet("once", rc=1)["checked"], 0)
        refused = self.parity_capture(FLEET, [], "snapshot", kind, key)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("ambiguous PR server", refused.stderr)

        wrong, _routes, wrong_hits = self.http()
        address = "base" if kind == "ado" else "api"
        cfg["prSweep"]["hosts"] = [dict(other, repos=host["repos"], **{address: wrong}),
                                   dict(host, repos=other["repos"])]
        self.put("watch.json", cfg)
        publish(1)
        report = self.fleet("once")
        self.assertEqual((report["checked"], report["sent"]), (1, 1))
        self.assertEqual(json.loads(self.loop("snapshot", kind, key))["pr"]["url"], saved["url"])
        self.assertEqual(wrong_hits, [])

    def test_invalid_optional_web_keeps_api_reads_working(self):
        key, _path, _api, _routes, _hits, pr = self.gitlab()
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"] = [cfg["prSweep"]["hosts"][-1]]
        for web in (5, False, "gitlab.example.invalid", "http://bad.invalid:invalid"):
            with self.subTest(web=web):
                cfg["prSweep"]["hosts"][0]["web"] = web
                self.put("watch.json", cfg)
                result = self.fleet("once")
                self.assertEqual((result["checked"], result["errors"]), (1, 0))
                self.assertEqual(self.fleet("status", "--json", rc=1)["hostConfigErrors"],
                                 ["gitlab (prSweep.hosts entry 1)"])
                self.assertEqual(json.loads(self.loop("snapshot", "gitlab", key))["pr"]["url"], pr["web_url"])

    def test_invalid_repo_list_is_reported_as_host_configuration(self):
        key, _path, _api, _routes, hits, _pr = self.gitlab()
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"] = [cfg["prSweep"]["hosts"][-1]]
        for invalid in (5, True):
            with self.subTest(invalid=invalid):
                cfg["prSweep"]["hosts"][0]["repos"] = invalid
                self.put("watch.json", cfg)
                result = self.fleet("once", rc=1)
                self.assertEqual((result["checked"], result["errors"]), (0, 1))
                self.assertEqual(hits, [])
                self.assertEqual(self.fleet("status", "--json", rc=1)["hostConfigErrors"],
                                 ["gitlab (prSweep.hosts entry 1)"])

    def check_bad_heartbeat_diagnostic(self, field):
        self.once(snapshot(FIRST), snapshot(SECOND), snapshot(THIRD))
        path = "pr-poller/heartbeat.json"
        good = self.get(path)
        values = (None, 5, "unstructured", [{}])
        if field == "waitingOwners":
            values += ({FIRST: []},)
        for value in values:
            with self.subTest(field=field, value=value):
                self.put(path, dict(good, **{field: value}))
                status = self.fleet("status", "--json", rc=1)
                self.assertEqual(status["status"], "degraded")
                self.assertIn(field, status["heartbeatError"])
                proc = self.parity_capture(FLEET, [], "poll", "status")
                self.assertEqual(proc.returncode, 1)
                self.assertIn(field, proc.stdout)
                self.assertNotIn("Traceback", proc.stderr)

    def test_impossible_attempt_values_do_not_block_reopen_reads(self):
        key, path, _api, _routes, hits, pr = self.gitlab()
        self.assertEqual(self.fleet("once")["checked"], 1)
        pr["state"] = "closed"
        self.assertEqual(self.fleet("once")["terminal"], 1)
        checkpoint = "pr-poller/checkpoints.json"
        good = self.get(checkpoint)
        for order in (-10**9, 10**30):
            with self.subTest(order=order):
                self.put(checkpoint, good)
                damaged = self.get(checkpoint)
                damaged["attempted"][key]["at"] = "9999-12-31T23:59:59Z"
                damaged["attemptOrder"] = order
                self.put(checkpoint, damaged)
                before = hits.count(path)
                report = self.fleet("once")
                self.assertEqual(report["checked"], 1)
                self.assertEqual(hits.count(path), before + 1)
                self.assertEqual(len(report["checkpointRepairs"]), 2)
                self.assertEqual(self.get(checkpoint)["attemptOrder"], 1)
                self.assertEqual(self.fleet("once")["checked"], 0)

    def check_damaged_backoff_waits_then_expires(self, index):
        key, path, _api, routes, hits, pr = self.gitlab()
        self.tracks((key, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}),
                    (FIRST, {"host": "github", "as": "author", "lane": "test-poll-b"}))
        self.put("api-mode", {})
        self.assertEqual(self.fleet("once")["checked"], 2)
        original = routes[path]
        routes[path] = (429, {})
        self.assertEqual(self.fleet("once")["limited"], 1)
        checkpoint = "pr-poller/checkpoints.json"
        good = self.get(checkpoint)
        account, = good["backoff"]
        routes[path] = original
        pr["head_pipeline"] = {"status": "failed"}
        bads = (5, {"until": 5}, {"until": "9999-12-31T23:59:59Z"},
                dict(good["backoff"][account], streak="x"),
                dict(good["backoff"][account], until="2000-01-01T00:00:00Z", streak=10**30),
                {"until": "2000-01-01T00:00:00Z", "streak": "x"})
        bad = bads[index]
        with self.subTest(bad=bad):
            self.put(checkpoint, dict(good, backoff={account: bad}))
            before = len(hits)
            health = self.fleet("status", "--json", rc=1)
            report = self.fleet("once")
            self.assertIn("backoff", health["checkpointRepairs"][0])
            self.assertEqual((report["limited"], report["checked"], report["errors"]), (1, 1, 0))
            self.assertEqual(len(hits), before)
            repaired = self.get(checkpoint)
            deadline = datetime.fromisoformat(repaired["backoff"][account]["until"].replace("Z", "+00:00"))
            remaining = deadline - datetime.now(timezone.utc)
            self.assertGreater(remaining, timedelta(0))
            self.assertLessEqual(remaining, timedelta(hours=6))
            if isinstance(bad, dict) and bad.get("streak") == "x" and bad.get("at"):
                self.assertEqual(repaired["backoff"][account]["until"], bad["until"])
            self.assertEqual(self.fleet("once")["limited"], 1)
            self.assertEqual(len(hits), before)
            repaired["backoff"][account]["until"] = "2000-01-01T00:00:00Z"
            self.put(checkpoint, repaired)
            self.assertEqual(self.fleet("once")["checked"], 2)
            self.assertGreater(len(hits), before)
            self.assertEqual(self.get(checkpoint)["backoff"], {})

    def check_damaged_watch_backoff(self, first):
        key, pr_path, _api, routes, hits, _pr = self.gitlab()
        self.tracks((key, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}),
                    (FIRST, {"host": "github", "as": "author", "lane": "test-poll-b"}))
        self.put("api-mode", {})
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"] = [cfg["prSweep"]["hosts"][-1]]
        cfg["prSweep"]["hosts"][0]["repos"] = ["example/lab"]
        self.put("watch.json", cfg)
        original = routes[pr_path]
        routes[pr_path] = (429, {})
        self.assertEqual(self.fleet("once")["limited"], 1)
        checkpoint = "pr-poller/checkpoints.json"
        doc = self.get(checkpoint)
        account, = doc["backoff"]
        doc["backoff"].clear()
        self.put(checkpoint, doc)
        routes[pr_path] = original
        routes["/merge_requests"] = (200, [{"references": {"full": "example/lab!9"}}])
        path = "pr-sweep/backoff.json"
        (self.state / "pr-sweep").mkdir(exist_ok=True)
        discover = ("discover", "--config", str(self.state / "watch.json"), "--json")
        for bad in (5, {"until": 5}, {"until": "2000-01-01T00:00:00Z", "streak": "x"}):
            with self.subTest(first=first, bad=bad):
                self.put(path, {account: bad})
                before = len(hits)
                if first == "discover":
                    self.assertEqual(len(json.loads(self.loop(*discover))["backoff"]), 1)
                else:
                    report = self.fleet("once")
                    self.assertEqual((report["limited"], report["checked"], report["errors"]), (1, 1, 0))
                repaired = self.get(path)
                deadline = datetime.fromisoformat(repaired[account]["until"].replace("Z", "+00:00"))
                remaining = deadline - datetime.now(timezone.utc)
                self.assertGreater(remaining, timedelta(0))
                self.assertLessEqual(remaining, timedelta(hours=6))
                self.assertEqual(self.fleet("once")["limited"], 1)
                self.assertEqual(len(json.loads(self.loop(*discover))["backoff"]), 1)
                self.assertEqual(len(hits), before)
                self.assertEqual(self.get(path), repaired)
                repaired[account]["until"] = "2000-01-01T00:00:00Z"
                self.put(path, repaired)
                self.assertEqual(self.fleet("once")["checked"], 2)
                self.assertEqual(json.loads(self.loop(*discover))["backoff"], [])
                self.assertGreater(len(hits), before)
                self.assertEqual(self.get(path), {})

    def test_watch_save_keeps_backoff_repaired_during_the_sweep(self):
        _key, _pr_path, _api, routes, _hits, _pr = self.gitlab()
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"] = [cfg["prSweep"]["hosts"][-1]]
        self.put("watch.json", cfg)
        discover = ("discover", "--config", str(self.state / "watch.json"), "--json")
        path = "pr-sweep/backoff.json"
        routes["/merge_requests"] = (429, {})
        self.loop(*discover, rc=1)
        expired = self.get(path)
        account, = expired
        expired[account]["until"] = "2000-01-01T00:00:00Z"
        self.put(path, expired)

        reading = threading.Event()
        resume = threading.Event()

        def finish_discovery():
            reading.set()
            if not resume.wait(10):
                return 500, {}
            return 200, [{"references": {"full": "example/lab!9"}}]

        routes["/merge_requests"] = finish_discovery
        with ThreadPoolExecutor(max_workers=1) as executor:
            sweep = executor.submit(self.loop, *discover)
            try:
                self.assertTrue(reading.wait(5), "WATCH did not reach the host after loading the expired row")
                self.put(path, {account: 5})
                self.assertEqual(self.fleet("once")["limited"], 1)
                repaired = self.get(path)
                self.assertNotEqual(repaired, expired)
            finally:
                resume.set()
            result = json.loads(sweep.result(timeout=15))
        self.assertEqual(len(result["evals"]), 1)
        self.assertEqual(self.get(path), repaired)

    def test_unnamed_host_move_explains_how_to_rebind(self):
        key, _path, api, _routes, _hits, pr = self.gitlab()
        cfg = self.get("watch.json")
        host = {"kind": "gitlab", "api": api, "web": "http://before.example.invalid"}
        cfg["prSweep"]["hosts"] = [host]
        self.put("watch.json", cfg)
        suffix = "/example/lab/-/merge_requests/9"
        pr["web_url"] = host["web"] + suffix
        self.assertEqual(self.fleet("once")["checked"], 1)
        host["web"] = "http://after.example.invalid"
        pr["web_url"] = host["web"] + suffix
        self.put("watch.json", cfg)
        hint = "add a name to the host in the config, then rebind"
        for args in (("snapshot", "gitlab", key),
                     ("rebind", key, "gitlab", "--host-name", "gitlab", "--url", pr["web_url"])):
            proc = self.parity_capture(FLEET, [], *args)
            self.assertEqual(proc.returncode, 1)
            self.assertIn(hint, proc.stderr)
        host["name"] = "moved"
        self.put("watch.json", cfg)
        self.assertIn("OK rebound", self.loop("rebind", key, "gitlab", "--host-name", "moved",
                                               "--url", pr["web_url"]))
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(json.loads(self.loop("snapshot", "gitlab", key))["pr"]["url"], pr["web_url"])

    def test_checkpointed_github_sweep_ignores_tracked_only_facts(self):
        key, publish = self.compatibility_host("github", "author")
        self.tracks((key, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        publish(1)
        config = self.get("api-mode")
        config["extra"]["1"]["comments"] = {"nodes": [{"databaseId": 1, "body": "A question",
                                                       "author": {"login": "outside"}}]}
        self.put("api-mode", config)
        legacy = json.loads(self.loop("snapshot", "github", key))
        self.put("lane-pass", legacy)
        self.loop("update", key, str(self.state / "lane-pass"))
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertTrue(self.inbox("test-poll-a")[0]["text"].endswith(": first-comment"))
        tracked = json.loads(self.loop("snapshot", "github", key))
        self.assertIn("first-comment", tracked["wakeReasons"])
        self.put("lane-pass", tracked)
        self.loop("update", key, str(self.state / "lane-pass"))

        roster = self.get("roster.json")
        roster["test-poll-a"]["status"] = "parked"
        self.put("roster.json", roster)
        goal = self.state / "fixture-goal.json"
        goal.touch()
        (self.state / "goal-wait").mkdir()
        self.put("goal-wait/test-poll-a.json", {"prLoop": key, "goal": str(goal),
                                              "goalMtime": goal.stat().st_mtime, "calls": ["Q12"]})
        self.put("decisions.jsonl", {"id": "Q12", "status": "open"})
        out = str(self.state / "discovery.jsonl")
        self.loop("discover", "--out", out)
        self.assertIn("idle lane=", self.loop("sweep", out, "--cli", "codex"))
        self.assertEqual(self.lines("sweep-sends"), [])

    def check_unknown_vote_recheck(self, kind):
        with self.subTest(kind=kind):
            shutil.rmtree(self.state / "pr-poller", ignore_errors=True)
            key, publish = self.compatibility_host(kind, "reviewer")
            self.tracks((key, {"host": kind, "as": "reviewer", "lane": "test-poll-a"}))
            publish(0)
            self.assertEqual(self.fleet("once")["sent"], 1)
            snap = json.loads(self.loop("snapshot", kind, key))
            self.assertEqual(snap["wakeReasons"], ["new-commit-after-approval"])
            self.put("lane-pass", snap)
            self.assertIn("state=waiting-on-them", self.loop("update", key, str(self.state / "lane-pass")))
            next_snap = json.loads(self.loop("snapshot", kind, key))
            self.assertEqual(next_snap["myStamp"]["sha"], SHA)
            self.assertEqual(next_snap["wakeReasons"], [])
            self.assertEqual(self.fleet("once")["sent"], 0)

    def check_same_head_facts_wake_again(self, case):
        with self.subTest(case=case):
            if (self.state / "pr-poller").exists():
                shutil.rmtree(self.state / "pr-poller")
            role = "reviewer" if case == "review-force-push" else "author"
            self.tracks((FIRST, {"host": "github", "as": role, "lane": "test-poll-a"}))
            active, clear = snapshot(FIRST), snapshot(FIRST)
            if case.startswith("red"):
                active["pr"]["build"] = "failing"
                clear["pr"]["build"] = "pending" if case == "red-pending-red" else "passing"
            elif case == "thread-reopened":
                thread = {"id": "t", "comments": [{"id": "1", "author": "outside", "body": "Please clarify"}]}
                active["threads"], clear["threads"] = [thread], [dict(thread, resolved=True)]
            else:
                active["pr"]["headSha"] = "b" * 40
                for snap in (active, clear):
                    snap.update(lastReviewedSha=SHA, myStamp={"value": "approved", "sha": SHA})
            self.assertEqual(self.once(active)["sent"], 1)
            self.assertEqual(self.once(active)["sent"], 0)
            # Only the poller sees the green/pending rerun. The registry still has the prior red fingerprint.
            self.put("lane-pass", active if case == "red-green-red" else clear)
            self.loop("update", FIRST, str(self.state / "lane-pass"))
            self.assertEqual(self.once(clear)["sent"], 0)
            self.assertEqual(self.once(active)["sent"], 1)
            self.assertEqual(self.once(active)["sent"], 0)

    def test_bots_cannot_wake_through_comments_or_review_bodies_but_can_block(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        bot = {"login": "coverage", "__typename": "Bot"}
        bot_comment = {"databaseId": 2, "author": bot, "body": "Initial"}
        pr = {"reviewThreads": {"nodes": [{"id": "thread", "comments": {"nodes": [
            {"databaseId": 1, "author": {"login": "human"}, "body": "A question"}, bot_comment]}}]},
              "reviews": {"nodes": []}}
        config = {"extra": {"1": pr}}
        self.put("api-mode", config)
        self.assertEqual(self.fleet("once")["sent"], 1)
        bot_comment["body"] = "Edited"
        self.put("api-mode", config)
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["reviews"]["nodes"] = [{"id": "review", "state": "COMMENTED", "author": bot, "body": "Coverage summary"}]
        self.put("api-mode", config)
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["reviews"]["nodes"][0]["state"] = "CHANGES_REQUESTED"
        self.put("api-mode", config)
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertTrue(self.inbox("test-poll-a")[-1]["text"].endswith(": needs-work"))

    def check_comment_edit_survives_push(self, reject):
        with self.subTest(reject=reject):
            if (self.state / "pr-poller").exists():
                shutil.rmtree(self.state / "pr-poller")
            self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
            comment = {"databaseId": 1, "createdAt": "2026-01-01", "author": {"login": "human"},
                       "body": "A question"}
            pr = {"comments": {"nodes": [comment, {"databaseId": 2, "createdAt": "2026-01-02",
                                                    "author": {"login": "first"}, "body": "Our response"}]}}
            config = {"extra": {"1": pr}}
            self.put("api-mode", config)
            self.assertEqual(self.fleet("once")["sent"], 0)
            comment["body"] = "New detail in the question"
            self.put("api-mode", config)
            if reject:
                (self.state / "reject-wakes").touch()
            self.assertEqual(self.fleet("once")["sent"], int(not reject))
            (self.state / "reject-wakes").unlink(missing_ok=True)
            pr["headRefOid"] = "b" * 40
            self.put("api-mode", config)
            self.assertEqual(self.fleet("once")["sent"], int(reject))
            seen = json.loads(self.loop("snapshot", "github", FIRST))
            self.assertEqual(seen["wakeReasons"], ["first-comment"])
            self.put("lane-pass", seen)
            self.assertIn("read the comment and draft any reply",
                          self.loop("update", FIRST, str(self.state / "lane-pass")))
            self.assertEqual(self.fleet("once")["sent"], 0)

    def test_thread_resolved_before_delivery_is_cancelled(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        comment = {"id": "1", "author": "outside", "body": "Please clarify"}
        active = snapshot(FIRST)
        active["threads"] = [{"id": "t", "comments": [comment]}]
        (self.state / "reject-wakes").touch()
        self.assertEqual(self.once(active)["waiting"], 1)
        (self.state / "reject-wakes").unlink()
        active["threads"][0]["resolved"] = True
        self.assertEqual(self.once(active)["sent"], 0)
        self.assertEqual(self.lines("transport"), [])

    def test_azure_statuses_are_read_once_without_paging(self):
        queries = []
        url, routes, hits = self.http(queries)
        key, path = "example/project/repo#6", "/project/_apis/git/repositories/repo/pullRequests/6"
        self.add_host("ado", base=url, org="example", project="project")
        self.tracks((key, {"host": "ado", "as": "author", "lane": "test-poll-a"}))
        routes.update({"/_apis/connectionData": (200, {"authenticatedUser": {"id": "fixture-author"}}),
                       path: (200, {"status": "active", "lastMergeSourceCommit": {"commitId": SHA},
                                    "createdBy": {"id": "fixture-author"}}),
                       path + "/threads": (200, {"value": []}),
                       path + "/statuses": (200, {"value": [{"state": "succeeded", "id": i} for i in range(100)]
                                                           + [{"state": "failed", "id": 100}]})})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(hits.count(path + "/statuses"), 1)
        self.assertEqual([q for q in queries if q.startswith(path + "/statuses")],
                         [path + "/statuses?api-version=7.1"])

    def test_partial_read_health_names_pr_without_degrading_poller(self):
        key, path, _url, routes, _hits, _pr = self.gitlab()
        routes[path + "/discussions"] = (200, [{"id": str(n), "notes": []} for n in range(100)])
        report = self.fleet("once")
        self.assertEqual(report.get("partialPRs"), [key])
        self.assertIn(key + " partly read", self.loop("poll", "status"))

    def test_health_names_missing_owner_until_it_returns(self):
        key, _path, _url, _routes, _hits, pr = self.gitlab()
        pr["head_pipeline"] = {"status": "failed"}
        roster = self.get("roster.json")
        self.put("roster.json", {})
        report = self.fleet("once")
        self.assertEqual((report["sent"], report["waiting"], report.get("waitingOwners")),
                         (0, 1, {key: "test-poll-a"}))
        self.assertIn(key + " waiting for test-poll-a", self.loop("poll", "status", rc=1))
        self.put("roster.json", roster)
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertIn("PR poller: ok", self.loop("poll", "status"))

    def test_checkpointed_snapshot_honors_explicit_identity(self):
        self.tracks((FIRST, {"host": "github", "as": "reviewer", "lane": "test-poll-a"}))
        self.put("api-mode", {})
        self.fleet("once")
        snap = json.loads(self.loop("snapshot", "github", FIRST, "--me", "fixture-override"))
        self.assertEqual(snap["me"]["ids"], ["fixture-override"])

    def test_registered_snapshot_works_without_watch_config(self):
        self.tracks((FIRST, {"host": "github", "as": "reviewer", "lane": "test-poll-a"}))
        cfg = self.get("watch.json")
        cfg["prSweep"]["hosts"][0]["name"] = "public"
        self.put("watch.json", cfg)
        self.put("api-mode", {})
        self.fleet("once")
        (self.state / "watch.json").unlink()
        for _ in range(2):
            snap = json.loads(self.loop("snapshot", "github", FIRST, "--host-name", "public",
                                        "--me", "fixture-override"))
            self.assertEqual(snap["me"]["ids"], ["fixture-override"])
            if (self.state / "pr-poller").exists():
                shutil.rmtree(self.state / "pr-poller")

    def test_checkpoint_free_close_is_reopened_by_the_first_poll(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.put("api-mode", {"1": "CLOSED"})
        closed = json.loads(self.loop("snapshot", "github", FIRST))
        self.put("lane-pass", closed)
        self.assertIn("state=done", self.loop("update", FIRST, str(self.state / "lane-pass")))
        self.assertFalse((self.state / "pr-poller").exists())
        self.put("api-mode", {"extra": {"1": {"commits": {
            "nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}}})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertNotEqual(self.get("pr-loops.json")["loops"][FIRST]["state"], "done")
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_lane_close_reopen_recovers_if_killed_before_registry_write(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.put("api-mode", {})
        self.fleet("once")
        self.put("api-mode", {"1": "CLOSED"})
        closed = json.loads(self.loop("snapshot", "github", FIRST))
        self.put("lane-pass", closed)
        self.assertIn("state=done", self.loop("update", FIRST, str(self.state / "lane-pass")))
        registry = self.get("pr-loops.json")["loops"][FIRST]
        self.assertTrue(registry.get("closedAt"))
        self.exercise_reopen_crash(registry)

    def test_reopen_checkpoint_gap_with_host_observed_close(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.put("api-mode", {"1": "CLOSED"})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.exercise_reopen_crash(self.get("pr-loops.json")["loops"][FIRST])

    def exercise_reopen_crash(self, registry):
        config = {"extra": {"1": {"commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}}}
        self.put("api-mode", config)
        # Make the closed-PR check due. Kill the real poller immediately before its atomic registry replace.
        doc = self.get("pr-poller/checkpoints.json")
        doc["attempted"][FIRST]["at"] = "2000-01-01T00:00:00Z"
        self.put("pr-poller/checkpoints.json", doc)
        (self.state / "sitecustomize.py").write_text(
            """import json, os, signal
replace = os.replace
def kill_before_registry(src, dst, *args, **kwargs):
    if str(dst).endswith('/pr-loops.json'):
        with open(dst) as f:
            prior = json.load(f)['loops']['example/one#1']['state']
        with open(src) as f:
            next_state = json.load(f)['loops']['example/one#1']['state']
        if prior == 'done' and next_state != 'done':
            os.kill(os.getpid(), signal.SIGKILL)
    return replace(src, dst, *args, **kwargs)
os.replace = kill_before_registry
""")
        proc = subprocess.run([str(FLEET), "pr-loop", "poll", "once"],
                              env=dict(self.env, PYTHONPATH=str(self.state)), capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, -9, proc.stdout + proc.stderr)
        self.assertEqual(self.get("pr-loops.json")["loops"][FIRST], registry)
        checkpoint = self.get("pr-poller/checkpoints.json")["prs"][FIRST]
        self.assertEqual([event["reason"] for event in checkpoint["pending"]], ["checks-red"])
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertNotEqual(self.get("pr-loops.json")["loops"][FIRST]["state"], "done")
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_future_heartbeat_and_active_healthy_pass(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.put("api-mode", {})
        self.fleet("once")
        healthy = self.get("pr-poller/heartbeat.json")
        future = dict(healthy, finishedAt="2999-01-01T00:00:00Z")
        self.put("pr-poller/heartbeat.json", future)
        self.assertEqual(self.fleet("status", "--max-age", "60", "--json", rc=1)["status"], "degraded")

        import fcntl
        with (self.state / "pr-poller" / "poll.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            active = dict(healthy, finishedAt=None, lastFinished=healthy)
            self.put("pr-poller/heartbeat.json", active)
            self.assertEqual(self.fleet("status", "--json")["status"], "ok")
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")

    def test_unknown_merge_readiness_retry_roster_and_owner_change(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        pr = {"mergeStateStatus": "UNKNOWN", "reviewDecision": "APPROVED",
              "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        snap = json.loads(self.loop("snapshot", "github", FIRST))
        self.put("normal-pass", snap)
        self.loop("update", FIRST, str(self.state / "normal-pass"))
        pr["mergeStateStatus"] = "CLEAN"
        self.put("api-mode", {"extra": {"1": pr}})
        roster = self.get("roster.json")
        (self.state / "roster.json").write_text("{")
        self.assertGreater(self.fleet("once", rc=1)["errors"], 0)
        self.put("roster.json", {k: v for k, v in roster.items() if k != "test-poll-a"})
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.put("roster.json", roster)
        self.assertEqual(self.fleet("once")["sent"], 1)
        registry = self.get("pr-loops.json")
        registry["loops"][FIRST]["lane"] = "test-poll-b"
        self.put("pr-loops.json", registry)
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assertTrue(self.inbox("test-poll-b")[0]["text"].endswith(": ready"))

    def test_reopened_pr_is_read_after_the_low_rate_interval(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.put("api-mode", {"1": "CLOSED"})
        self.assertEqual(self.fleet("once")["sent"], 1)
        pr = {"commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "FAILURE"}}}]}}
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["checked"], 0)
        doc = self.get("pr-poller/checkpoints.json")
        doc.setdefault("attempted", {})[FIRST] = {"at": "2000-01-01T00:00:00Z", "order": 1}
        self.put("pr-poller/checkpoints.json", doc)
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertNotEqual(self.get("pr-loops.json")["loops"][FIRST]["state"], "done")
        self.assertTrue(self.inbox("test-poll-a")[-1]["text"].endswith(": checks-red"))

    def test_review_bodies_edits_and_no_repeat_when_reviewer_or_page_changes(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        rows = [{"id": "note", "state": "COMMENTED", "body": "Please review this",
                 "author": {"login": "commenter"}},
                {"id": "first", "state": "CHANGES_REQUESTED", "author": {"login": "r1"}},
                {"id": "second", "state": "CHANGES_REQUESTED", "author": {"login": "r2"}}]
        pr = {"reviews": {"nodes": []}}
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["reviews"]["nodes"] = rows
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertTrue(self.inbox("test-poll-a")[0]["text"].endswith(": first-comment, needs-work"))
        snap = json.loads(self.loop("snapshot", "github", FIRST))
        self.put("comment-pass", snap)
        self.loop("update", FIRST, str(self.state / "comment-pass"))
        rows[1]["state"] = "APPROVED"
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["reviews"]["nodes"] = rows[1:]
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["reviews"]["nodes"] = rows
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        rows[0]["body"] = "Please review the changed behavior"
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertTrue(self.inbox("test-poll-a")[-1]["text"].endswith(": first-comment"))

    def test_comment_edit_wakes_after_lane_already_replied(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        comments = [{"databaseId": 1, "body": "External comment", "author": {"login": "reviewer"},
                     "createdAt": "2026-01-01"}, {"databaseId": 2, "body": "Our answer",
                                                  "author": {"login": "first"}, "createdAt": "2026-01-02"}]
        pr = {"comments": {"nodes": comments}}
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        comments[0]["body"] = "External comment with a new question"
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 1)
        snap = json.loads(self.loop("snapshot", "github", FIRST))
        self.assertEqual(snap["wakeReasons"], ["first-comment"])
        self.put("edit-snapshot", snap)
        result = self.loop("update", FIRST, str(self.state / "edit-snapshot"))
        self.assertIn("read the comment and draft any reply", result)
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_rebind_is_the_only_way_to_change_registered_server(self):
        key, path, url, routes, hits, pr = self.gitlab()
        other, other_routes, other_hits = self.http()
        self.add_host("gitlab", api=other, name="other")
        registry = self.get("pr-loops.json")
        registry["loops"][key].update(hostName="lab", url=pr["web_url"])
        self.put("pr-loops.json", registry)
        self.assertEqual(self.fleet("once")["checked"], 1)
        other_url = pr["web_url"].replace(url, other)
        other_routes.update({"/user": routes["/user"], path + "/approvals": routes[path + "/approvals"],
                             path + "/discussions": routes[path + "/discussions"],
                             path: (200, dict(pr, web_url=other_url))})
        self.loop("snapshot", "gitlab", key, "--host-name", "other", rc=1)
        self.assertEqual(other_hits, [])
        self.loop("rebind", key, "gitlab", "--host-name", "other", "--url", other_url)
        # A rebind selects the new server even before the first observation for its revision.
        self.assertEqual(json.loads(self.loop("snapshot", "gitlab", key))["pr"]["url"], other_url)
        self.assertEqual(json.loads(self.loop("snapshot", "gitlab", key, "--host-name", "other"))["pr"]["url"], other_url)
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(json.loads(self.loop("snapshot", "gitlab", key))["pr"]["url"], other_url)
        self.assertIn(path, other_hits)
        self.assertEqual(hits.count(path), 1)

    def test_rebind_stays_pinned_during_checkpoint_damage(self):
        key, path, url, routes, hits, pr = self.gitlab()
        other, other_routes, _ = self.http()
        self.add_host("gitlab", api=other, name="other")
        other_url = pr["web_url"].replace(url, other)
        other_routes.update(routes)
        other_routes[path] = (200, dict(pr, web_url=other_url))
        self.loop("rebind", key, "gitlab", "--host-name", "other", "--url", other_url)
        self.assertEqual(self.fleet("once")["checked"], 1)
        checkpoint = self.state / "pr-poller" / "checkpoints.json"
        checkpoint.write_text("{")
        snap = json.loads(self.loop("snapshot", "gitlab", key))
        self.assertEqual(snap["pr"]["url"], other_url)
        self.assertNotIn("wakeReasons", snap)
        self.put("lane-snap", snap)
        self.loop("update", key, str(self.state / "lane-snap"))
        self.assertEqual(self.get("pr-loops.json")["loops"][key]["url"], other_url)
        self.assertEqual(hits, [])

    def test_same_host_queue_gives_late_prs_a_turn(self):
        key, path, url, routes, hits, pr = self.gitlab()
        keys = ["example/lab#10", "example/lab#11", key]
        self.tracks(*[(item, {"host": "gitlab", "hostName": "lab", "url": pr["web_url"],
                              "as": "author", "lane": "test-poll-a"}) for item in keys])
        for item in keys:
            ref = path.rsplit("/", 1)[0] + "/" + item.rsplit("#", 1)[1]
            if item == keys[-1]:
                routes[ref] = (200, {"state": "merged", "sha": SHA})
                continue

            def slow_open():
                time.sleep(0.7)
                return 200, pr
            routes.update({ref: slow_open, ref + "/approvals": (200, {"approved_by": []}),
                           ref + "/discussions": (200, [])})

        # Run the actual poll entry point with the deadline shortened for this fixture.
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import fleet_pr_poller as p; "
                "p.HOST_BUDGET = 1.1; p.PASS_BUDGET = 2; import fleet_pr_loop as l; l.main(['poll', 'once'])")
        for _ in keys:
            proc = subprocess.run(["python3", "-c", code, str(ROOT / "lib")], env=self.env,
                                  capture_output=True, text=True, timeout=8)
            self.assertTrue(proc.stdout, proc.stderr)
        self.assertTrue(all(path.rsplit("/", 1)[0] + "/" + item.rsplit("#", 1)[1] in hits for item in keys))
        self.assertEqual(self.get("pr-loops.json")["loops"][keys[-1]]["state"], "done")

    def test_poller_rest_redirects_follow_same_origin_and_refuse_another(self):
        # GitHub uses gh, so these are the three hosts using the shared urllib transport.
        for kind in ("gitlab", "bitbucket", "ado"):
            with self.subTest(kind=kind):
                authorizations = []
                server = self.http(authorizations=authorizations)
                _url, routes, hits = server
                away, _unused, away_hits = self.http()
                key, publish = self.compatibility_host(kind, "author", with_url=True, server=server)
                cfg = self.get("watch.json")
                self.env["REDIRECT_FIXTURE_TOKEN"] = "fixture-redirect"
                cfg["prSweep"]["hosts"][0]["auth"] = {"token": "env:REDIRECT_FIXTURE_TOKEN"}
                self.put("watch.json", cfg)
                self.tracks((key, {"host": kind, "as": "author", "lane": "test-poll-a"}))
                publish(0)
                path = next(path for path in routes if path.endswith("/1"))
                routes["/redirected"] = routes[path]
                routes[path] = (307, {}, None, {"Location": "/redirected"})
                proc = self.poll_command("once")
                report = json.loads(proc.stdout)
                self.assertEqual((report["checked"], report["errors"], report["sent"]), (1, 0, 0), proc.stderr)
                self.assertEqual(hits.count("/redirected"), 1)
                self.assertTrue(authorizations[hits.index("/redirected")])
                routes[path] = (302, {}, None, {"Location": away + "/redirected"})
                report = self.fleet("once", rc=1)
                self.assertEqual((report["checked"], report["errors"], report["sent"]), (0, 1, 0))
                self.assertFalse(away_hits)
                self.assertEqual(hits.count("/redirected"), 1)

    def test_azure_build_behind_same_origin_redirect_wakes_once(self):
        server = self.http()
        _url, routes, hits = server
        key, publish = self.compatibility_host("ado", "author", with_url=True, server=server)
        self.tracks((key, {"host": "ado", "as": "author", "lane": "test-poll-a"}))
        publish(0)
        statuses = next(path for path in routes if path.endswith("/statuses"))
        routes[statuses] = (200, {"value": []})
        builds = "/project/_apis/build/builds"
        routes[builds] = (200, {"value": [{"result": "succeeded"}]})
        self.assertEqual(self.fleet("once")["sent"], 0)
        routes[builds] = (302, {}, None, {"Location": "/failed-build"})
        routes["/failed-build"] = (200, {"value": [{"result": "failed"}]})
        proc = self.poll_command("once")
        self.assertEqual(json.loads(proc.stdout)["sent"], 1, proc.stderr)
        self.assertTrue(self.inbox("test-poll-a")[0]["text"].endswith(": checks-red"))
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assertEqual(hits.count("/failed-build"), 2)
        self.assert_seen(1)

    def test_slow_redirect_chain_uses_remaining_poll_deadline_at_each_hop(self):
        url, routes, hits = self.http()

        def slow_redirect(target, delay):
            def response():
                time.sleep(delay)
                return (302, {}, None, {"Location": target})
            return response

        routes["/first"] = slow_redirect("/second", 0.25)
        routes["/second"] = slow_redirect("/third", 0.25)
        routes["/third"] = slow_redirect("/finished", 0.65)
        routes["/finished"] = (200, {})
        # Call the poller's HTTP read in isolation so pass teardown cannot mask a worker still following redirects.
        code = """
import sys
import time
sys.path.insert(0, sys.argv[1])
import fleet_pr_hosts as hosts
start = time.monotonic()
hosts._request_deadline.at = start + 0.85
try:
    hosts._Http(sys.argv[2], {}).get('/first')
except hosts.HostError as exc:
    print(exc)
    print(time.monotonic() - start)
else:
    raise AssertionError("redirect chain completed after its deadline")
"""
        proc = subprocess.run([sys.executable, "-c", code, str(ROOT / "lib"), url], env=self.env,
                              capture_output=True, text=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertRegex(proc.stdout, r"GET /first: (?:TimeoutError|timeout)\n")
        self.assertLess(float(proc.stdout.splitlines()[-1]), 1.1)
        self.assertEqual(hits, ["/first", "/second", "/third"])

    def test_failed_wake_prints_reason_and_keeps_it_until_delivered(self):
        key, _path, _url, _routes, _hits, pr = self.gitlab()
        pr["head_pipeline"] = {"status": "failed"}
        reject = self.state / "reject-wakes"
        reject.touch()
        proc = self.poll_command("once")
        self.assertEqual(json.loads(proc.stdout)["waiting"], 1, proc.stderr)
        reason = "codex queue: exit 1: fixture rejected wake"
        self.assertIn(reason, proc.stderr)
        record = self.get("pr-poller/checkpoints.json")["prs"][key]
        self.assertEqual(record["pending"][0]["deliveryError"], reason)
        reject.unlink()
        self.assertEqual(self.fleet("once")["sent"], 1)
        record = self.get("pr-poller/checkpoints.json")["prs"][key]
        self.assertEqual(record["pending"], [])
        self.assertNotIn("deliveryError", record["delivered"][0])
        self.assertEqual(len(self.lines("transport")), 1)
        self.assert_seen(1)

    def test_repeated_gitlab_page_retains_known_red_check(self):
        key, path, _url, routes, hits, pr = self.gitlab()
        pr["head_pipeline"] = {"status": "failed"}
        repeated = [{"id": str(n), "notes": []} for n in range(100)]
        routes[path + "/discussions"] = (200, repeated)
        proc = self.poll_command("once")
        report = json.loads(proc.stdout)
        self.assertEqual((report["partial"], report["sent"]), (1, 1), proc.stderr)
        self.assertEqual(hits.count(path + "/discussions"), 2)
        self.assertTrue(self.inbox("test-poll-a")[0]["text"].endswith(": checks-red"))
        self.assertEqual(self.fleet("once")["sent"], 0)
        snap = json.loads(self.loop("snapshot", "gitlab", key))
        self.assertTrue(snap["partialRead"])

    def test_azure_threads_without_paging_retains_known_red_check(self):
        url, routes, hits = self.http()
        key, path = "example/project/repo#6", "/project/_apis/git/repositories/repo/pullRequests/6"
        self.add_host("ado", base=url, org="example", project="project")
        self.tracks((key, {"host": "ado", "as": "author", "lane": "test-poll-a"}))
        routes.update({"/_apis/connectionData": (200, {"authenticatedUser": {"id": "fixture-author"}}),
                       path: (200, {"status": "active", "lastMergeSourceCommit": {"commitId": SHA},
                                    "createdBy": {"id": "fixture-author"}}),
                       path + "/threads": (200, {"value": [{"id": n, "comments": []} for n in range(100)]}),
                       path + "/statuses": (200, {"value": []}),
                       "/project/_apis/build/builds": (200, {"value": [{"result": "failed"}]})})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(hits.count(path + "/threads"), 1)
        self.assertTrue(self.inbox("test-poll-a")[0]["text"].endswith(": checks-red"))

    def test_pending_ready_is_cancelled_by_definitive_new_facts(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        pr = {"mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
              "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]}}
        self.put("api-mode", {"extra": {"1": pr}})
        (self.state / "reject-wakes").touch()
        self.assertEqual(self.fleet("once")["waiting"], 1)
        (self.state / "reject-wakes").unlink()
        pr["mergeStateStatus"] = "UNKNOWN"
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assertEqual(len(self.get("pr-poller/checkpoints.json")["prs"][FIRST]["pending"]), 1)
        pr["mergeStateStatus"] = "DIRTY"
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.assertEqual(self.get("pr-poller/checkpoints.json")["prs"][FIRST]["pending"], [])
        pr["mergeStateStatus"] = "CLEAN"
        self.put("api-mode", {"extra": {"1": pr}})
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)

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
        self.assertEqual(self.fleet("once")["sent"], 1)
        pr["source"]["commit"]["hash"] = "b" * 40
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)
        routes[path + "/comments"] = (200, {"values": "incomplete"})
        self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
        self.assertIn("/activity-older", hits)
        self.assert_seen(2)

    # issue #786: prSweep.reviewDrafts false keeps a reviewer loop asleep while its PR is a draft
    def review_drafts(self, value):
        cfg = self.get("watch.json")
        if value is None:
            cfg["prSweep"].pop("reviewDrafts", None)
        else:
            cfg["prSweep"]["reviewDrafts"] = value
        self.put("watch.json", cfg)

    def draft_pr(self, draft=True, head=SHA, state="OPEN"):
        self.put("api-mode", {"1": state, "extra": {"1": {
            "isDraft": draft, "headRefOid": head, "author": {"login": "dev-example"}}}})

    def lane_pass(self):
        snap = json.loads(self.loop("snapshot", "github", FIRST))
        self.put("lane-pass", snap)
        self.loop("update", FIRST, str(self.state / "lane-pass"))

    def reasons(self):
        return [m["text"].rsplit(": ", 1)[1] for m in self.inbox("test-poll-a")]

    def test_draft_head_move_wakes_a_reviewer_when_review_drafts_is_unset_or_true(self):
        for value in (None, True):
            with self.subTest(reviewDrafts=value):
                for name in ("pr-poller", "inbox"):
                    shutil.rmtree(self.state / name, ignore_errors=True)
                self.tracks((FIRST, {"host": "github", "as": "reviewer", "lane": "test-poll-a"}))
                self.review_drafts(value)
                self.draft_pr()
                self.assertEqual(self.fleet("once")["sent"], 1)
                self.lane_pass()
                self.draft_pr(head="b" * 40)
                self.assertEqual(self.fleet("once")["sent"], 1)
                self.assertEqual(self.reasons(), ["needs-work", "needs-work"])

    def test_review_drafts_false_records_a_draft_head_without_a_wake_and_wakes_once_on_ready(self):
        for legacy in (False, True):
            with self.subTest(legacy_lane=legacy):
                for name in ("pr-poller", "inbox"):
                    shutil.rmtree(self.state / name, ignore_errors=True)
                self.tracks((FIRST, {"host": "github", "as": "reviewer", "lane": "test-poll-a"}))
                self.review_drafts(False)
                self.draft_pr()
                self.assertEqual(self.fleet("once")["sent"], 0)
                self.lane_pass()
                if legacy:  # a lane whose last pass predates the poller's own fingerprint
                    registry = self.get("pr-loops.json")
                    for field in ("seenPollFingerprint", "seenPollObservation"):
                        registry["loops"][FIRST].pop(field, None)
                    self.put("pr-loops.json", registry)
                for head in ("b" * 40, "c" * 40):
                    self.draft_pr(head=head)
                    self.assertEqual(self.fleet("once")["sent"], 0)
                    self.assertEqual(self.get("pr-poller/checkpoints.json")["prs"][FIRST]["head"], head)
                self.draft_pr(draft=False, head="c" * 40)
                self.assertEqual(self.fleet("once")["sent"], 1)
                self.assertEqual(self.fleet("once")["sent"], 0)
                self.assertEqual(self.reasons(), ["needs-work"])

    def test_review_drafts_false_still_wakes_on_merge_close_and_a_reply_on_our_thread(self):
        self.tracks((FIRST, {"host": "github", "as": "reviewer", "lane": "test-poll-a"}))
        self.review_drafts(False)
        ours = {"id": "t1", "resolved": False, "comments": [
            {"id": "1", "author": "fixture-author", "body": "why this?", "at": "2026-12-01T00:00:00Z"}]}
        base = dict(draft=True, author="dev-example", reviewState="pending")
        self.assertEqual(self.once(dict(snapshot(FIRST, **base), threads=[ours]))["sent"], 0)
        reply = dict(ours, comments=ours["comments"] + [
            {"id": "2", "author": "dev-example", "body": "see the ticket", "at": "2026-12-01T01:00:00Z"}])
        moved = dict(base, headSha="b" * 40)
        self.assertEqual(self.once(dict(snapshot(FIRST, **moved), threads=[reply]))["sent"], 1)
        self.assertEqual(self.reasons(), ["first-comment"])
        self.assertEqual(self.once(dict(snapshot(FIRST, **dict(moved, state="merged")), threads=[reply]))["sent"], 1)
        self.assertEqual(self.reasons(), ["first-comment", "closed"])

    def test_review_drafts_false_leaves_author_loops_alone(self):
        def run(value):
            for name in ("pr-poller", "inbox"):
                shutil.rmtree(self.state / name, ignore_errors=True)
            self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
            self.review_drafts(value)
            sent = []
            for head, build in (("a" * 40, "passing"), ("b" * 40, "failing"), ("c" * 40, "failing")):
                sent.append(self.once(snapshot(FIRST, draft=True, headSha=head, build=build))["sent"])
            return sent, self.reasons()
        default = run(None)
        self.assertEqual(default[1], ["checks-red", "checks-red"])
        self.assertEqual(run(False), default)

    def test_review_drafts_false_on_bitbucket(self):
        url, routes, _hits = self.http()
        key, path = "example/bb#7", "/repositories/example/bb/pullrequests/7"
        self.add_host("bitbucket", api=url)
        self.tracks((key, {"host": "bitbucket", "as": "reviewer", "lane": "test-poll-a"}))
        self.review_drafts(False)
        me = {"nickname": "fixture-author", "uuid": "fixture-author"}
        pr = {"state": "OPEN", "draft": True, "source": {"commit": {"hash": SHA}},
              "author": {"nickname": "reviewer"}, "participants": []}
        routes.update({"/user": (200, me), path: (200, pr), path + "/activity": (200, {"values": []}),
                       **{path + "/" + sub: (200, {"values": []}) for sub in ("comments", "tasks", "statuses")}})
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["source"]["commit"]["hash"] = "b" * 40
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["draft"] = False
        self.assertEqual(self.fleet("once")["sent"], 1)
        self.assertEqual(self.fleet("once")["sent"], 0)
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
        pr["reviewers"] = [{"id": "fixture-author", "vote": 10, "commitId": SHA}]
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
        self.assertEqual(self.fleet("once")["partial"], 1)
        self.assert_seen(1)
        pr["comments"]["totalCount"] = 1
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 0)
        pr["reviews"] = {"nodes": [{"state": "APPROVED", "author": {"login": "reviewer"}}]}
        self.put("api-mode", modes)
        self.assertEqual(self.fleet("once")["sent"], 0)
        check = {"name": "required", "__typename": "CheckRun", "isRequired": True,
                 "status": "COMPLETED", "conclusion": "SUCCESS"}
        head = {"oid": SHA, "checks": {"contexts": {"totalCount": 1, "nodes": [check]}}}
        pr["commits"] = {"nodes": [{"commit": head}]}
        pr["mergeStateStatus"] = "CLEAN"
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
        self.assertEqual(self.fleet("once")["sent"], 1)
        pr["sha"] = gh["headRefOid"] = "b" * 40
        self.put("api-mode", {"extra": {"1": gh}})
        self.assertEqual(self.fleet("once")["sent"], 2)
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_a_new_head_and_a_merge_are_spooled_for_the_outbox_refresh(self):
        # issue #557: the OUTBOX refresh engine reads outbox/refresh-events.jsonl on its next pass
        spool = self.state / "outbox" / "refresh-events.jsonl"
        events = lambda: [(e["event"], e["ref"]) for e in map(json.loads, spool.read_text().splitlines())] \
            if spool.exists() else []
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.once(snapshot(FIRST))
        self.once(snapshot(FIRST, headSha="b" * 40))
        self.assertFalse(spool.exists())  # control: no outbox on this box, nothing written
        (self.state / "outbox").mkdir()
        self.once(snapshot(FIRST, headSha="b" * 40))
        self.assertEqual(events(), [])  # the same head: no event
        self.once(snapshot(FIRST, headSha="c" * 40))
        self.assertEqual(events(), [("pr-push", FIRST)])
        self.once(snapshot(FIRST, headSha="c" * 40, state="merged"))
        self.once(snapshot(FIRST, headSha="c" * 40, state="merged"))
        self.assertEqual(events(), [("pr-push", FIRST), ("pr-merge", FIRST)])  # the merge is spooled once

    def test_a_poll_killed_before_its_save_still_spooled_the_new_head(self):
        # issue #557: the event goes out before the save, so a poll stopped between them repeats it, never loses it
        spool = self.state / "outbox" / "refresh-events.jsonl"
        (self.state / "outbox").mkdir()
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))
        self.once(snapshot(FIRST))
        self.put("fixtures", [snapshot(FIRST, headSha="d" * 40)])
        (self.state / "sitecustomize.py").write_text(
            """import os, signal
replace = os.replace
def kill_before_checkpoint(src, dst, *args, **kwargs):
    if str(dst).endswith('/checkpoints.json') and 'd' * 40 in open(src).read():
        os.kill(os.getpid(), signal.SIGKILL)
    return replace(src, dst, *args, **kwargs)
os.replace = kill_before_checkpoint
""")
        proc = subprocess.run([str(FLEET), "pr-loop", "poll", "once", "--snapshots", str(self.state / "fixtures")],
                              env=dict(self.env, PYTHONPATH=str(self.state)), capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, -9, proc.stdout + proc.stderr)  # control: killed at the save
        self.assertNotIn("d" * 40, (self.state / "pr-poller" / "checkpoints.json").read_text())
        lines = spool.read_text().splitlines() if spool.exists() else []
        self.assertEqual([(e["event"], e["ref"]) for e in map(json.loads, lines)], [("pr-push", FIRST)])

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
        self.assertEqual(hits.count("/user"), 2, "one read, and one more because the answer broke off")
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
        # The killed pass never finishes: "degraded" at once, "stale" once it is older than max_age (3 s at
        # --interval 1), which a slow runner reaches during the waits above (#544). Both are unhealthy.
        self.assertIn(self.fleet("status", "--json", rc=1)["status"], ("degraded", "stale"))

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
        self.assertIn(": closed", self.inbox("test-poll-a")[0]["text"])
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_direct_host_detects_terminal_but_missing_pr_stays_tracked(self):
        self.put("api-mode", {"1": "CLOSED", "2": "ERROR", "3": "MERGED"})
        report = self.fleet("once", rc=1)
        self.assertEqual((report["terminal"], report["errors"], report["sent"]), (2, 1, 2))
        registry = self.get("pr-loops.json")["loops"]
        self.assertEqual(registry[FIRST]["state"], "done")
        self.assertEqual(registry[THIRD]["state"], "done")
        self.assertEqual(registry[SECOND]["state"], "waiting-on-them")
        self.assertIn(": closed", self.inbox("test-poll-a")[0]["text"])
        self.assertIn(": closed", self.inbox("test-poll-c")[0]["text"])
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
        # The limited account was asked once, by its change check. The other one was asked in both passes, and its PR read once.
        asked = [json.loads(line)[0] for line in self.lines("checks")]
        self.assertEqual(sorted(asked), ["fixture-first", "fixture-second", "fixture-second"])
        self.assertEqual([json.loads(line) for line in self.lines("api")], [["fixture-second", "2"]])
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

    # Q1489: a failed read says why, a dropped one is read again, and only what stays broken is told

    EOF = {"err": 'Post "https://api.github.com/graphql": EOF\n'}

    def one_host(self, *numbers):
        """Tracked PRs of one GitHub account, and desks whose messages stay in their inbox files."""
        keys = ["example/one#%d" % n for n in numbers]
        self.tracks(*[(key, {"host": "github", "as": "author", "lane": "test-poll-a"}) for key in keys])
        self.put("roster.json", dict(self.get("roster.json"), ROUTE={"cli": "codex", "status": "parked"},
                                     DECIDE={"cli": "codex", "status": "parked"}))
        self.put("desks-off.json", {desk: {"since": 1, "by": "test"} for desk in ("ROUTE", "DECIDE")})
        return keys

    def reads_of(self, number):
        return sum(json.loads(row)[1] == str(number) for row in self.lines("api"))

    def told(self, desk="ROUTE"):
        return [m["text"] for m in self.inbox(desk) if m["from"] == "pr-poller"]

    def scaled_once(self, code):
        """The real `poll once` in its own process, after CODE changed the time limits (p: poller, h: hosts)."""
        proc = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1])\n"
                               "import fleet_pr_poller as p, fleet_pr_hosts as h, fleet_pr_loop as l\n" + code
                               + "\nsys.exit(l.main(['poll', 'once']))", str(ROOT / "lib")],
                              env=self.env, capture_output=True, text=True, timeout=90)
        self.assertTrue(proc.stdout, proc.stderr)
        return proc, json.loads(proc.stdout)

    def test_a_failed_read_says_why_without_private_text(self):
        first, _second, third, fourth = self.one_host(1, 2, 3, 4)
        private = "ghp_fixtureSECRET https://private.example/team/app /home/someone/.config"
        self.put("api-mode", {"1": {"out": "HTTP/2.0 502 Bad Gateway\r\n\r\n" + private, "err": "gh: " + private},
                              "3": self.EOF,
                              "4": {"err": "To get started with GitHub CLI, please run:  gh auth login\n" + private}})
        proc = subprocess.run([str(FLEET), "pr-loop", "poll", "once"], env=self.env, text=True, capture_output=True,
                              timeout=30)
        for key, why in ((first, "HTTP 502"), (third, "connection dropped"), (fourth, "not signed in")):
            with self.subTest(why):
                line = next(row for row in proc.stderr.splitlines() if key in row)
                self.assertIn(why, line)
                self.assertIn(why, self.get("pr-poller/heartbeat.json")["failedPRs"][key])
        said = proc.stderr + proc.stdout + (self.state / "pr-poller/heartbeat.json").read_text()
        for word in ("ghp_", "private.example", "/home/"):
            self.assertNotIn(word, said)
        shown = subprocess.run([str(FLEET), "pr-loop", "poll", "status"], env=self.env, text=True, capture_output=True,
                               timeout=30).stdout
        self.assertIn("%s not read: HTTP 502" % first, shown)

    def test_a_rest_read_that_fails_says_the_status_and_no_path(self):
        key, path, _url, routes, _hits, _pr = self.gitlab()
        routes[path] = (503, {})
        proc = self.poll_command("once", rc=1)
        self.assertIn("%s failed (HTTP 503)" % key, proc.stderr)
        self.assertNotIn("/projects/", proc.stderr)

    def test_a_dropped_github_read_is_tried_once_more(self):
        self.one_host(1, 2)
        self.put("api-mode", {"1": dict(self.EOF, times=1)})
        report = self.fleet("once")
        self.assertEqual((report["checked"], report["errors"], self.reads_of(1), self.reads_of(2)), (2, 0, 2, 1))

    def test_a_read_that_drops_twice_is_left_and_a_refusal_is_not_repeated(self):
        for name, mode, reads in (("dropped", self.EOF, 2),
                                  ("refused", {"out": "HTTP/2.0 401 Unauthorized\r\n\r\n{}", "err": "gh: EOF"}, 1),
                                  ("signed out", {"err": "please run: gh auth login\n"}, 1),
                                  ("missing", {"out": "HTTP/2.0 200 OK\r\n\r\n{}", "err": "gh: Could not resolve"}, 1),
                                  ("limited", {"out": "HTTP/2.0 429 Too Many\r\nRetry-After: 90\r\n\r\n{}",
                                               "err": "gh: connection reset"}, 1)):
            with self.subTest(name):
                self.one_host(1, 2)
                for old in ("api", "pr-poller/checkpoints.json"):
                    (self.state / old).unlink(missing_ok=True)
                self.put("api-mode", {"1": mode})
                self.poll_command("once")
                self.assertEqual(self.reads_of(1), reads)

    def test_a_dropped_rest_read_is_tried_once_more(self):
        _key, path, _url, routes, hits, pr = self.gitlab()
        answers = [None, (200, pr)]
        routes[path] = lambda: answers.pop(0)
        self.assertEqual(self.fleet("once")["checked"], 1)
        self.assertEqual(hits.count(path), 2)
        routes[path] = lambda: None
        self.assertEqual(self.fleet("once", rc=1)["errors"], 1)
        self.assertEqual(hits.count(path), 4)
        routes[path] = (401, {})
        self.fleet("once", rc=1)
        self.assertEqual(hits.count(path), 5)

    def test_another_pr_failing_each_run_raises_no_alarm(self):
        self.one_host(1, 2, 3)
        for number in ("1", "2", "3", "1", "2", "3"):
            self.put("api-mode", {number: "ERROR"})
            report = self.fleet("once")
            self.assertEqual((report["checked"], report["errors"]), (2, 1))
        self.assertEqual(self.told() + self.told("DECIDE"), [])

    def test_the_same_pr_failing_three_runs_is_told_once_with_its_reason(self):
        first, second, _third = self.one_host(1, 2, 3)
        bad = {"out": "HTTP/2.0 502 Bad Gateway\r\n\r\n{}"}

        def runs(*modes):
            for mode in modes:
                self.put("api-mode", mode)
                self.fleet("once")
        runs({"1": bad}, {"1": bad, "2": bad})
        self.assertEqual(self.told(), [])
        runs({"1": bad})
        for desk in ("ROUTE", "DECIDE"):
            self.assertEqual(len(self.told(desk)), 1)
            self.assertIn(first, self.told(desk)[0])
            self.assertIn("HTTP 502", self.told(desk)[0])
            self.assertNotIn(second, self.told(desk)[0])
        runs({"1": bad}, {"1": bad})
        self.assertEqual(len(self.told()), 1, "told once for one streak")
        runs({}, {"1": bad}, {"1": bad})
        self.assertEqual(len(self.told()), 1, "a good read starts the count again")
        runs({"1": bad})
        self.assertEqual(len(self.told()), 2)

    def test_a_host_that_is_down_fails_the_run_and_counts_no_pr(self):
        self.one_host(1, 2)
        for _ in range(4):
            self.put("api-mode", {"1": "ERROR", "2": "ERROR"})
            self.assertEqual(self.fleet("once", rc=1)["errors"], 2)
        self.assertEqual(self.told(), [], "the schedule tells about failed runs")
        for _ in range(2):
            self.put("api-mode", {"1": "ERROR"})
            self.fleet("once")
        self.assertEqual(self.told(), [], "the runs the host was down are not this PR's")

    def test_an_alarm_that_could_not_be_sent_is_sent_by_the_next_run(self):
        first = self.one_host(1, 2)[0]
        self.put("api-mode", {"1": "ERROR"})
        for _ in range(2):
            self.fleet("once")
        (self.state / "inbox" / "DECIDE.jsonl").mkdir(parents=True)
        self.fleet("once", rc=1)
        (self.state / "inbox" / "DECIDE.jsonl").rmdir()
        self.fleet("once")
        self.assertEqual((len(self.told()), len(self.told("DECIDE"))), (1, 1))
        self.assertIn(first, self.told("DECIDE")[0])

    def test_damaged_failure_counts_are_reset_and_said(self):
        self.one_host(1, 2)
        self.put("api-mode", {})
        self.fleet("once")
        good = self.get("pr-poller/checkpoints.json")
        for damage in (5, {"example/one#1": 5}, {"example/one#1": {"runs": "x"}}, {"example/one#1": {"runs": -1}}):
            with self.subTest(damage=damage):
                self.put("pr-poller/checkpoints.json", dict(good, unread=damage))
                self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")
                report = self.fleet("once")
                self.assertTrue(any("unread" in note for note in report["checkpointRepairs"]))
                self.assertEqual(report["checked"], 2)

    def test_prs_the_time_limit_leaves_over_are_no_failure(self):
        key, path, _url, routes, _hits, pr = self.gitlab()
        keys = ["example/lab#%d" % n for n in range(20, 40)]
        self.tracks(*[(item, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}) for item in keys])

        def slow_open():
            time.sleep(0.4)
            return 200, pr
        for item in keys:
            ref = path.rsplit("/", 1)[0] + "/" + item.rsplit("#", 1)[1]
            routes.update({ref: slow_open, ref + "/approvals": (200, {"approved_by": []}), ref + "/discussions": (200, [])})
        proc, report = self.scaled_once("p.HOST_BUDGET = 1.5; p.PASS_BUDGET = 3")
        self.assertGreater(report["checked"], 0)
        self.assertGreater(report["late"], 0)
        self.assertEqual((proc.returncode, report["errors"]), (0, 0), proc.stderr)
        self.assertEqual(report["checked"] + report["late"], len(keys))
        self.assertEqual(self.fleet("status", "--json", rc=1)["status"], "degraded")

    def test_120_prs_of_one_host_are_read_in_one_run(self):
        """The shipped limits and pauses, on a clock that moves only while every reader waits (OWN_CLOCK), so a slow
        machine changes nothing. A read of 1.1 s is held up by the pause between two starts, one of 3 s by READERS."""
        for secs, at_once in ((1.1, 2), (3.0, 4)):
            with self.subTest(read=secs):
                keys = self.one_host(*range(1, 121))
                self.put("api-mode", {})
                shutil.rmtree(self.state / "pr-poller", ignore_errors=True)  # nothing read before, so all are read in full
                self.env.pop("FLEET_PR_SWEEP_GAP_SEC", None)
                spans_file = self.state / "spans"
                proc, report = self.scaled_once("READ, SPANS = %r, %r\n%s" % (secs, str(spans_file), OWN_CLOCK))
                spans = json.loads(spans_file.read_text())
                most = max(sum(a <= at < b for a, b in spans) for at, _end in spans)
                print("%d PRs at %.1f s a read: %d read, %d requests, at most %d at once, %.0f s of the poller's own time" % (
                    len(keys), secs, report["checked"], len(spans), most, max(b for _a, b in spans) - spans[0][0]), file=sys.stderr)
                self.assertEqual((proc.returncode, report["checked"], report["late"], report["errors"], len(spans)),
                                 (0, 120, 0, 0, 126), proc.stderr[-600:])
                self.assertEqual(most, at_once)

    def points(self):
        """What the logged requests cost on GitHub: 2 points for a full read, 1 for a change check of up to 20 PRs."""
        checks = [json.loads(row)[1] for row in self.lines("checks")] if (self.state / "checks").exists() else []
        self.assertTrue(all(len(numbers) <= 20 for numbers in checks))
        return 2 * len(self.lines("api")) + len(checks)

    def age_saved(self, minutes):
        for path in (self.state / "pr-poller" / "reads").iterdir():
            row = json.loads(path.read_text())
            at = datetime.fromisoformat(row["at"].replace("Z", "+00:00"))
            path.write_text(json.dumps(dict(row, at=(at - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ"))))

    def test_120_quiet_prs_use_a_quarter_of_the_hourly_points_at_most(self):
        self.one_host(*range(1, 121))
        self.put("api-mode", {})
        self.assertEqual(self.fleet("once")["checked"], 120)
        first = self.points()
        self.assertEqual(self.fleet("once")["checked"], 120)
        quiet = self.points() - first
        self.age_saved(31)
        self.assertEqual(self.fleet("once")["checked"], 120)
        full = self.points() - first - quiet
        hour = 18 * quiet + 2 * full  # a run every 3 minutes, and all PRs in full every 30
        print("120 PRs: %d points in a quiet run, %d in a full one, %d an hour (before: %d)" % (
            quiet, full, hour, 20 * 120 * 2), file=sys.stderr)
        self.assertLessEqual(hour, 1250)

    def test_only_a_pr_that_changed_is_read_in_full(self):
        self.one_host(1, 2, 3)
        self.put("api-mode", {})
        self.fleet("once")
        self.put("api-mode", {"extra": {"2": {"headRefOid": "b" * 40}}})
        self.assertEqual(self.fleet("once")["checked"], 3)
        self.assertEqual([self.reads_of(n) for n in (1, 2, 3)], [1, 2, 1])
        self.assertEqual(self.get("pr-poller/checkpoints.json")["prs"]["example/one#2"]["head"], "b" * 40)

    def test_a_merge_state_github_is_working_out_is_no_change(self):
        self.one_host(1)
        reads = []
        for merge in ("UNKNOWN", "UNKNOWN", "CLEAN", "UNKNOWN", "CLEAN", "BLOCKED"):
            self.put("api-mode", {"extra": {"1": {"mergeStateStatus": merge}}, "quiet": ["1"]})
            self.assertEqual(self.fleet("once")["checked"], 1)
            reads.append(self.reads_of(1))
        self.assertEqual(reads, [1, 1, 2, 2, 2, 3])

    def test_the_change_check_sees_checks_threads_and_a_new_config(self):
        self.one_host(1)

        def checks(conclusion, total=1):
            return {"commits": {"nodes": [{"commit": {"oid": "a" * 40, "checks": {"contexts": {"totalCount": total, "nodes": [
                {"__typename": "CheckRun", "name": "unit", "status": "COMPLETED", "conclusion": conclusion}]}}}}]}}

        def thread(resolved):
            return {"reviewThreads": {"totalCount": 1, "nodes": [{"id": "T", "isResolved": resolved, "comments": {"nodes": []}}]}}
        review = {"id": "R", "state": "COMMENTED", "updatedAt": "2026-01-01T00:00:00Z", "author": {"login": "reviewer"}}
        reads = 0
        for extra, more in (({}, 1), ({"reviewDecision": "APPROVED"}, 1), ({"reviews": {"nodes": [review]}}, 1),
                            ({"reviews": {"nodes": [dict(review, state="APPROVED")]}}, 1),
                            ({"comments": {"nodes": [{"id": "C", "updatedAt": "2026-01-01T00:00:00Z"}]}}, 1),
                            ({"comments": {"nodes": [{"id": "C", "updatedAt": "2026-01-02T00:00:00Z"}]}}, 1),
                            (checks("SUCCESS"), 1), (checks("SUCCESS"), 0), (checks("FAILURE"), 1), (thread(False), 1),
                            (thread(False), 0), (thread(True), 1), (checks("SUCCESS", 101), 1), (checks("SUCCESS", 101), 1)):
            with self.subTest(extra=extra):  # updatedAt stays the same throughout
                self.put("api-mode", {"quiet": ["1"], "extra": {"1": extra}})
                self.assertEqual(self.fleet("once")["checked"], 1)
                reads += more
                self.assertEqual(self.reads_of(1), reads)
        self.put("api-mode", {"quiet": ["1"]})
        self.fleet("once")
        config = self.get("watch.json")
        config["prSweep"]["hosts"][0]["me"] = "fixture-other"
        self.put("watch.json", config)
        self.fleet("once")
        self.assertEqual(self.reads_of(1), reads + 2)

    def test_an_edit_the_lane_handled_wakes_it_no_more(self):
        self.tracks((FIRST, {"host": "github", "as": "author", "lane": "test-poll-a"}))

        def comment(body):
            row = {"databaseId": 1, "body": body, "author": {"login": "reviewer"}, "createdAt": "2026-01-01"}
            self.put("api-mode", {"quiet": ["1"], "extra": {"1": {"reviewThreads": {"nodes": [
                {"id": "T", "isResolved": False, "comments": {"nodes": [row]}}]}}}})

        def lane_handles_it():
            self.put("lane.json", json.loads(self.loop("snapshot", "github", FIRST)))
            self.loop("update", FIRST, str(self.state / "lane.json"))
        comment("one")
        self.assertEqual(self.fleet("once")["sent"], 1)
        lane_handles_it()
        comment("edited")
        lane_handles_it()
        self.assertEqual(self.fleet("once")["sent"], 0)
        self.age_saved(31)
        self.assertEqual(self.fleet("once")["sent"], 0)

    def test_a_token_command_that_hangs_fails_the_run_and_says_so(self):
        self.one_host(1, 2)
        self.put("api-mode", {})
        gh = self.state / "gh"
        gh.write_text(gh.read_text().replace('if args[:2] == ["auth", "token"]:',
                                             'if args[:2] == ["auth", "token"]:\n    import time; time.sleep(8)'))
        for account in (True, False):
            for code, why in (("h.TOKEN_TIMEOUT = 0.3", "gh gave no answer in time"),
                              ("p.HOST_BUDGET = 1; p.PASS_BUDGET = 3", "")):
                with self.subTest(account=account, code=code):
                    host = {"kind": "github", "repos": ["example/one"], **({"account": "first"} if account else {})}
                    self.put("watch.json", {"prSweep": {"repos": ["example/one"], "hosts": [host]}})
                    proc, report = self.scaled_once(code)
                    self.assertEqual((proc.returncode, report["checked"], report["errors"]), (1, 0, 2), proc.stderr)
                    self.assertIn(why, proc.stderr)

    def test_slow_prs_at_the_end_are_first_in_the_next_run(self):
        _key, path, _url, routes, _hits, pr = self.gitlab()
        keys = ["example/lab#%d" % n for n in range(100, 116)]
        self.tracks(*[(item, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}) for item in keys])

        def slow():
            time.sleep(0.4)
            return 200, pr
        for item in keys:
            ref = path.rsplit("/", 1)[0] + "/" + item.rsplit("#", 1)[1]
            routes.update({ref: slow, ref + "/approvals": (200, {"approved_by": []}), ref + "/discussions": (200, [])})
        for _run in range(2):
            proc, report = self.scaled_once("p.HOST_BUDGET = 1.5; p.PASS_BUDGET = 2")
            self.assertGreater(report["late"], 0)
            late = set(keys) - set(self.get("pr-poller/checkpoints.json")["prs"])
        self.assertEqual(late, set(), proc.stderr)

    def test_a_rate_limit_hides_no_host_that_fails(self):
        _key, path, _url, routes, _hits, _pr = self.gitlab()
        self.tracks(*[("example/lab#%d" % n, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}) for n in (10, 11, 12)])
        base = path.rsplit("/", 1)[0] + "/"

        def limited():
            time.sleep(0.3)
            return 429, {}, None, {"Retry-After": "1"}
        routes.update({base + "10": (503, {}), base + "11": (503, {}), base + "12": limited})
        proc = self.poll_command("once", rc=1)
        self.assertEqual({k: json.loads(proc.stdout)[k] for k in ("checked", "limited", "errors")},
                         {"checked": 0, "limited": 1, "errors": 2})
        self.put("pr-poller/checkpoints.json", dict(self.get("pr-poller/checkpoints.json"), backoff={}))
        routes.update({base + "10": (404, {}), base + "11": limited})  # a PR that is gone says nothing about the host
        report = self.fleet("once")
        self.assertEqual({k: report[k] for k in ("checked", "errors")}, {"checked": 0, "errors": 1})
        self.assertEqual(list(self.get("pr-poller/checkpoints.json")["unread"]), ["example/lab#10"])

    def test_a_change_the_check_cannot_see_is_read_within_30_minutes(self):
        self.one_host(1)
        self.put("api-mode", {"quiet": ["1"]})
        self.fleet("once")
        for minutes, reads in ((25, 1), (6, 2)):
            self.age_saved(minutes)
            self.fleet("once")
            self.assertEqual(self.reads_of(1), reads)

    def test_a_damaged_saved_read_is_read_again(self):
        self.one_host(1)
        self.put("api-mode", {})
        self.fleet("once")
        path, = (self.state / "pr-poller" / "reads").iterdir()
        for text in ("{", "[]", json.dumps(dict(json.loads(path.read_text()), snap=[])),
                     json.dumps(dict(json.loads(path.read_text()), at=5))):
            with self.subTest(text=text[:20]):
                before = self.reads_of(1)
                path.write_text(text)
                self.assertEqual(self.fleet("once")["checked"], 1)
                self.assertEqual(self.reads_of(1), before + 1)

    def test_a_token_from_the_environment_gets_the_change_check_too(self):
        self.one_host(1, 2)
        self.put("watch.json", {"prSweep": {"repos": ["example/one"], "hosts": [{"kind": "github", "repos": ["example/one"]}]}})
        self.put("api-mode", {})
        for name in ("GH_TOKEN", "GITHUB_TOKEN"):
            with self.subTest(name=name):
                env = {k: v for k, v in self.env.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
                proc = subprocess.run([str(FLEET), "pr-loop", "poll", "once"], text=True, timeout=60,
                                      env=dict(env, **{name: "fixture-env"}), capture_output=True)
                self.assertEqual((proc.returncode, json.loads(proc.stdout)["checked"]), (0, 2), proc.stderr)
                self.assertNotIn("no change check", proc.stderr)
        self.assertEqual([self.reads_of(n) for n in (1, 2)], [1, 1])

    def test_a_change_check_that_breaks_leaves_the_full_reads(self):
        self.one_host(1, 2)
        self.put("api-mode", {})
        proc, report = self.scaled_once("def broken(*_a):\n    raise TypeError\n"
                                        "h.TrackedSnapshots.find_unchanged = broken")
        self.assertEqual((proc.returncode, report["checked"], report["late"]), (0, 2, 0), proc.stderr)
        self.assertIn("no change check (TypeError)", proc.stderr)

    def test_the_saved_read_of_an_untracked_pr_is_removed(self):
        self.one_host(1, 2)
        self.put("api-mode", {})
        self.fleet("once")
        reads = self.state / "pr-poller" / "reads"
        self.assertEqual({path.stat().st_mode & 0o777 for path in reads.iterdir()}, {0o600})
        self.one_host(1)
        self.fleet("once")
        self.assertEqual(len(list(reads.iterdir())), 1)

    def test_one_missing_pr_of_a_batch_fails_alone(self):
        keys = self.one_host(*range(1, 11))
        self.put("api-mode", {})
        self.fleet("once")
        gone = {"out": "HTTP/2.0 200 OK\r\n\r\n{}", "err": "gh: Could not resolve to a PullRequest with the number of 4."}
        self.put("api-mode", {"4": gone})
        proc = self.poll_command("once")
        report = json.loads(proc.stdout)
        self.assertEqual((proc.returncode, report["checked"], report["errors"]), (0, 9, 1), proc.stderr)
        self.assertEqual(list(report["failedPRs"]), [keys[3]])
        self.assertIn("no such pull request", report["failedPRs"][keys[3]])
        self.assertEqual([self.reads_of(n) for n in (1, 4, 10)], [1, 2, 1])

    def test_a_failed_batch_is_asked_in_smaller_ones_before_the_host_counts_as_down(self):
        self.one_host(*range(1, 21))
        self.put("api-mode", {})
        self.fleet("once")
        for over, reads in ((5, 1), (0, 2)):  # only big batches fail; every batch fails, so each PR is read by itself
            with self.subTest(over=over):
                self.put("api-mode", {"checks": {"over": over, "err": "gh: something went wrong"}})
                proc = self.poll_command("once")
                report = json.loads(proc.stdout)
                self.assertEqual((proc.returncode, report["checked"], report["errors"]), (0, 20, 0), proc.stderr)
                self.assertEqual([self.reads_of(n) for n in (1, 20)], [reads, reads])
        self.assertEqual(self.get("pr-poller/checkpoints.json")["unread"], {})

    def test_a_low_hourly_quota_stops_the_reads_and_says_so(self):
        self.one_host(*range(1, 31))
        later = int(time.time()) + 1800
        self.put("api-mode", {"quota": [400, later]})
        proc = self.poll_command("once")
        report = json.loads(proc.stdout)
        self.assertFalse((self.state / "api").exists() and self.lines("api"))
        self.assertEqual((proc.returncode, report["limited"], report["errors"], report["late"]), (0, 30, 0, 0))
        self.assertEqual(self.get("pr-poller/checkpoints.json")["unread"], {})
        said, = [row for row in proc.stderr.splitlines() if "hourly quota is low" in row]
        self.assertIn("400 of 5000 points left, 30 PR(s) not read", said)
        self.assertIn(time.strftime("%H:%MZ", time.gmtime(later)), said)
        for quota in ([4000, later], [400, int(time.time()) - 5]):
            with self.subTest(quota=quota):
                self.put("api-mode", {"quota": quota})
                self.assertEqual(self.fleet("once")["checked"], 30)

    def test_a_low_quota_still_serves_quiet_prs_and_starts_with_the_skipped_ones_next(self):
        self.one_host(*range(1, 31))
        self.put("api-mode", {})
        self.fleet("once")
        later = int(time.time()) + 1800
        changed = {str(n): {"headRefOid": "b" * 40} for n in range(1, 31)}
        order = sorted(range(1, 31), key=lambda n: self.get("pr-poller/checkpoints.json")["attempted"]["example/one#%d" % n]["order"])
        first = str(order[0])
        self.put("api-mode", {"quota": [400, later], "extra": {first: changed[first]}})
        report = self.fleet("once")
        self.assertEqual((report["checked"], report["limited"], report["errors"]), (19, 11, 0))
        (self.state / "checks").unlink()
        self.put("api-mode", {})
        self.assertEqual(self.fleet("once")["checked"], 30)
        asked = json.loads(self.lines("checks")[0])[1][:11]
        self.assertEqual(sorted(asked), sorted([first] + [str(n) for n in order[20:]]))

    def test_route_hears_of_a_low_quota_once_until_it_resets(self):
        self.one_host(1, 2)
        later = int(time.time()) + 1800
        for reset in (later, later - 200, later + 200):  # GitHub's answers differ by minutes
            self.put("api-mode", {"quota": [400, reset]})
            self.assertEqual(self.fleet("once")["limited"], 2)
        told, = self.told()
        self.assertIn("PR-QUOTA", told)
        self.assertIn("2 PR(s) not read", told)
        doc = self.get("pr-poller/checkpoints.json")
        doc["quotaTold"] = {account: int(time.time()) - 400 for account in doc["quotaTold"]}
        self.put("pr-poller/checkpoints.json", doc)
        self.fleet("once")
        self.assertEqual(len(self.told()), 2)

    def test_readers_of_one_host_ask_who_we_are_once(self):
        _key, path, _url, routes, hits, pr = self.gitlab()
        keys = ["example/lab#%d" % n for n in range(20, 32)]
        self.tracks(*[(item, {"host": "gitlab", "as": "author", "lane": "test-poll-a"}) for item in keys])

        def slow_user():
            time.sleep(0.3)
            return 200, {"id": 1, "username": "fixture-author"}
        routes["/user"] = slow_user
        for item in keys:
            ref = path.rsplit("/", 1)[0] + "/" + item.rsplit("#", 1)[1]
            routes.update({ref: (200, pr), ref + "/approvals": (200, {"approved_by": []}), ref + "/discussions": (200, [])})
        self.assertEqual(self.fleet("once")["checked"], len(keys))
        self.assertEqual(hits.count("/user"), 1)


def _spread(prefix, helper, cases):
    """Add one test method per case. Each method binds its own args (a factory call, so no late-bound loop variable)."""
    def make(args):
        def test(self):
            getattr(self, helper)(*args)
        return test

    for suffix, args in cases:
        name = "test_%s__%s" % (prefix, suffix)
        if hasattr(PollerCLI, name):
            raise RuntimeError("duplicate generated test " + name)
        method = make(args)
        method.__name__ = method.__qualname__ = name
        setattr(PollerCLI, name, method)


_KINDS4 = ("github", "gitlab", "bitbucket", "ado")
_spread("checkpoint_free_commands_match_legacy_on_all_hosts","check_commands_match_legacy",
        [("%s_%s" % (kind, role), (kind, role)) for kind in _KINDS4 for role in ("author", "reviewer")])
# new-separate-web runs author then reviewer on one state: the reviewer launch reuses the goal file the author launch
# wrote (the recorded capture has the author goal for both), so that pair stays in one method.
_spread("checkpoint_free_watch_start_and_sweep_match_legacy_server_behavior", "check_watch_start_and_sweep_match_legacy",
        [(name.replace("-", "_"), ((name, "author"),)) for name in ("renamed", "saved-url", "changed-url", "wrong-kind",
                                                                    "plain", "two-hosts", "needs-work")]
        + [("new_separate_web", (("new-separate-web", "author"), ("new-separate-web", "reviewer")))])
_spread("repo_hints_choose_between_entries_on_the_saved_server", "check_repo_hints_choose_between_entries",
        [("%s_%s_%s" % (kind, "named" if named else "unnamed", "url_only" if url_only else "full"),
          (kind, named, url_only))
         for kind in ("gitlab", "bitbucket", "ado") for named in (False, True) for url_only in (False, True)])
_spread("damaged_attempt_history_recovers_without_losing_wakes", "check_damaged_attempt_history",
        [("attemptOrder_none", ("attemptOrder", None)), ("attemptOrder_empty_list", ("attemptOrder", [])),
         ("attemptOrder_dict", ("attemptOrder", {"a": 5})), ("attempted_none", ("attempted", None)),
         ("attempted_int", ("attempted", 5)), ("attempted_list", ("attempted", [])),
         ("pr_int", ("<key>", 5)), ("pr_none", ("<key>", None)), ("pr_order_str", ("<key>", {"order": "x"})),
         ("pr_order_float", ("<key>", {"order": 1.0})), ("pr_at_int", ("<key>", {"at": 5})),
         ("gone_pr_int", ("gone/repo#1", 5))])
_spread("checkpointed_stopped_poller_sweeps_stay_quiet_with_bot_comments", "check_stopped_poller_sweeps_stay_quiet",
        [("%s_%s" % (kind, role), (kind, role)) for kind in _KINDS4 for role in ("author", "reviewer")])
_spread("two_unnamed_hosts_keep_polling_after_watch_sweep", "check_two_unnamed_hosts_keep_polling",
        [(kind, (kind,)) for kind in ("github", "gitlab", "ado", "bitbucket")])
_spread("damaged_watch_backoff_shared_by_poll_and_discover", "check_damaged_watch_backoff",
        [("first_" + first, (first,)) for first in ("poll", "discover")])
_spread("status_reports_bad_heartbeat_diagnostic_types_without_traceback", "check_bad_heartbeat_diagnostic",
        [(field, (field,)) for field in ("checkpointRepairs", "hostConfigErrors", "partialPRs", "waitingOwners", "failedPRs")])
_spread("damaged_backoff_waits_then_expires_without_blocking_other_hosts", "check_damaged_backoff_waits_then_expires",
        [(label, (index,)) for index, label in enumerate((
            "backoff_int", "until_int", "until_far_future", "streak_str", "expired_huge_streak",
            "expired_streak_str"))])
_spread("same_head_facts_wake_again_only_after_a_confirmed_clear", "check_same_head_facts_wake_again",
        [(case.replace("-", "_"), (case,)) for case in ("red-pending-red", "thread-reopened", "review-force-push",
                                                        "red-green-red")])
_spread("unknown_vote_recheck_is_settled_for_this_head", "check_unknown_vote_recheck",
        [(kind, (kind,)) for kind in ("gitlab", "bitbucket", "ado")])
_spread("comment_edit_survives_push_with_or_without_delivery", "check_comment_edit_survives_push",
        [("rejected", (True,)), ("delivered", (False,))])
_spread("malformed_repo_hints_cannot_override_a_saved_server", "check_malformed_repo_hints",
        [(kind, (kind,)) for kind in ("gitlab", "bitbucket", "ado")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
