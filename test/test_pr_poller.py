#!/usr/bin/env python3
"""Run the real fleet CLI against an isolated registry, snapshot fixtures and fake host/CLI."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import tempfile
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
pr = {"state": mode, "headRefOid": "a" * 40, "author": {"login": "fixture-author"}}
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

    def test_actionable_change_targets_owner_and_quiet_churn_stays_quiet(self):
        one, two, three = snapshot(FIRST), snapshot(SECOND), snapshot(THIRD)
        self.assertEqual(self.once(one, two, three)["sent"], 0)
        one["pr"].update(build="failing")
        self.assertEqual(self.once(one, two, three, snapshot(EXCLUDED, build="failing"))["sent"], 1)
        self.assertEqual(len(self.inbox("test-poll-a")), 1)
        self.assertEqual(len(self.lines("transport")), 1)
        for lane in ("test-poll-b", "test-poll-c", "test-poll-outsider"):
            self.assertEqual(self.inbox(lane), [])
        two["pr"].update(updatedAt="new timestamp", reviewState="approved")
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
        self.assertEqual(hits, [["fixture-first", "1"], ["fixture-second", "2"], ["fixture-second", "2"]])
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
