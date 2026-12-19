#!/usr/bin/env python3
"""test_learn_git_events.py: bare GitHub git events never become LEARN ledger rows (issue #282).

A burst of polled github events (create/delete of a branch or tag, a push with no commit message) went into the
ledger as 90 outside rows that carry no answer or decision. `fleet learn sync` now skips them at the source and
counts each skip by reason in its summary; a push that carries a real commit message is handled as before, and so
is a desk answer. `fleet learn add` skips the same bare shapes unless --teach or --manual.
Every name here is made up (the repo is public). Run: python3 -m unittest test/test_learn_git_events.py -v
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)

import fleet_learn as fl  # noqa: E402
import fleet_learn_sources as S  # noqa: E402
from watch_sources.github import GitHubSource  # noqa: E402

REPO = "acme/widgets"
SHA_BARE = "1111111111111111111111111111111111111111"
SHA_REAL = "2222222222222222222222222222222222222222"
CONTROL_MSG = "fix: cap upload retries at 3 so a dead mirror stops the batch (fixes #12)"
ANSWER = "a: keep the old export format, the CSV header row stays on every sheet"


def raw(i, type_, payload):
    return {"id": str(9000 + i), "type": type_, "repo": {"name": REPO}, "actor": {"login": "octo-dev"},
            "created_at": "2026-02-02T10:%02d:00Z" % i, "payload": payload}


RAW = [
    raw(1, "CreateEvent", {"ref": "feature/sample-one", "ref_type": "branch"}),
    raw(2, "DeleteEvent", {"ref": "feature/sample-zero", "ref_type": "branch"}),
    raw(3, "CreateEvent", {"ref": "v9.9.9", "ref_type": "tag"}),
    raw(4, "PushEvent", {"ref": "refs/heads/feature/sample-one", "head": SHA_BARE, "before": "0" * 40}),
    raw(5, "PushEvent", {"ref": "refs/heads/main", "head": SHA_REAL, "before": SHA_BARE,
                         "commits": [{"sha": SHA_REAL, "message": CONTROL_MSG}]}),
]


class FakeGithub(GitHubSource):
    """The real github adapter's map_event over a fixed batch, polled once (no HTTP)."""

    def poll(self, cursor):
        if isinstance(cursor, dict) and cursor.get("done"):
            return [], cursor, None
        return [self.map_event(e) for e in RAW], {"done": 1}, None


class GitEvents(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learngit-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "learn"))
        with open(os.path.join(self.state, "learn", "learn.json"), "w") as f:
            json.dump({"scheduler": "fixed"}, f)
        with open(os.path.join(self.state, "sources.json"), "w") as f:
            json.dump({"sources": [{"name": "gh", "kind": "github", "repos": [REPO]}]}, f)
        with open(os.path.join(self.state, "decisions-log.jsonl"), "w") as f:
            f.write(json.dumps({"id": "Q1", "at": "2026-02-02T09:00:00Z", "asker": "export-lane",
                                "verbatim": ANSWER}) + "\n")
        with open(os.path.join(self.state, "decisions-lessons.json"), "w") as f:
            json.dump({"on": True}, f)  # LEARN syncs on its own only with lessons on (#977)
        self._env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_LEARN_NOW")}
        os.environ["FLEET_STATE"] = self.state
        os.environ.pop("FLEET_ROLE", None)
        os.environ["FLEET_LEARN_NOW"] = "2026-02-03T09:00:00Z"
        S.OVERRIDES.clear()
        S.OVERRIDES["github"] = FakeGithub

    def tearDown(self):
        S.OVERRIDES.clear()
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = fl.main(argv)
        return rc, out.getvalue()

    def quotes(self):
        return sorted(r.get("quote") for r in fl.items())

    def test_mapping_still_makes_the_bare_shapes(self):
        # the gate keys on these shapes; if the adapter changes them this test says so first
        ev = [FakeGithub({"name": "gh", "repos": [REPO]}, {}, {}).map_event(e) for e in RAW]
        self.assertEqual([e.type for e in ev], ["create.branch", "delete.branch", "create.tag", "push", "push"])
        self.assertEqual(ev[3].quote, "pushed %s to feature/sample-one" % SHA_BARE[:12])
        self.assertEqual(ev[4].quote, CONTROL_MSG)

    def test_sync_adds_only_the_control_rows_and_counts_skips_by_reason(self):
        rc, text = self.run_main(["sync", "--json"])
        self.assertEqual(rc or 0, 0, text)
        res = json.loads(text)
        self.assertEqual(self.quotes(), sorted([ANSWER, CONTROL_MSG]))
        self.assertEqual(len(res["added"]), 2)
        sk = res.get("skipped") or {}
        self.assertEqual({k: len(v) for k, v in sk.items() if k.startswith("git-")},
                         {"git-create": 2, "git-delete": 1, "git-bare-push": 1})
        reasons = json.dumps([x["reason"] for k, v in sk.items() if k.startswith("git-") for x in v])
        for name in ("sample-one", "sample-zero", "v9.9.9", SHA_BARE[:12]):
            self.assertNotIn(name, reasons)  # a fixed label beside the eid, never the quote

    def test_sync_text_summary_names_each_reason(self):
        rc, text = self.run_main(["sync"])
        self.assertEqual(rc or 0, 0, text)
        self.assertIn("OK sync: added 2,", text)
        self.assertIn("skipped git events: create 2, delete 1, bare push 1", text)

    def test_second_sync_adds_nothing(self):
        self.run_main(["sync"])
        rc, text = self.run_main(["sync", "--json"])
        self.assertEqual(json.loads(text)["added"], [])
        self.assertEqual(self.quotes(), sorted([ANSWER, CONTROL_MSG]))

    def test_add_skips_bare_shapes_unless_forced(self):
        for q in ("create branch feature/sample-two", "delete tag v1.2.3", "pushed %s to main" % SHA_BARE[:12]):
            rc, text = self.run_main(["add", "--kind", "change", "--origin", "outside", "--source", "watch:x-" + q[:6],
                                      "--quote", q])
            self.assertEqual(rc or 0, 0, text)
            self.assertIn("SKIP", text)
        self.assertEqual(self.quotes(), [])
        rc, text = self.run_main(["add", "--kind", "change", "--origin", "outside", "--source", "watch:x-ok",
                                  "--quote", CONTROL_MSG])
        self.assertIn("OK added", text)
        rc, text = self.run_main(["add", "--kind", "change", "--origin", "outside", "--source", "watch:x-forced",
                                  "--quote", "create branch feature/sample-two", "--teach"])
        self.assertIn("OK added", text)
        self.assertEqual(self.quotes(), sorted([CONTROL_MSG, "create branch feature/sample-two"]))


if __name__ == "__main__":
    unittest.main()
