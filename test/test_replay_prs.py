"""Replay a PR's life under a standing grant, from the poller's wake to the write at the host.

The poller, the quiet queue and the grant have their own tests. These follow one PR through all three: a new commit
while the grant call waits and while the grant is active, and a close and reopen that no grant command saw happen.
The host is a stub. Run: python3 -m unittest test/test_replay_prs.py
"""
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("replay_calls", str(ROOT / "test" / "test_replay_calls.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)
PR, HEAD, NEXT = C.PR, C.HEAD, C.NEXT
THIRD = "c" * 40


class ReplayPR(C.Box):
    def setUp(self):
        super().setUp()
        repo = PR.split("#")[0]
        self.put("watch.json", {"prSweep": {"repos": [repo], "hosts": [{"kind": "github", "repos": [repo]}]}})
        self.put("pr-loops.json", {"loops": {PR: {
            "key": PR, "as": "reviewer", "lane": "lane-a", "host": "github", "state": "waiting-on-them"}}})
        self.reviews = self.box.pr_path + "/reviews"

    def put(self, name, value):
        (self.state / name).write_text(json.dumps(value))

    def poll(self, head, approved, state="open"):
        """Two passes, each a new process, over what the host says now. Returns the wakes lane-a got from them."""
        before = len(self.wakes())
        self.head(head, state.upper())
        self.put("snapshots", [{
            "pr": {"key": PR, "state": state, "headSha": head, "author": "author", "build": "passing",
                   "reviewState": "pending"},
            "me": {"ids": ["reviewer"]}, "myStamp": {"state": "approved", "sha": approved},
            "threads": [], "tasks": []}])
        for _ in range(2):
            self.fleet("pr-loop", "poll", "once", "--snapshots", str(self.state / "snapshots"), name="", role="route")
        return [text.rsplit(": ", 1)[1] for text in self.wakes()[before:]]

    def wakes(self, lane="lane-a"):
        path = self.state / "inbox" / (lane + ".jsonl")
        lines = path.read_text().splitlines() if path.exists() else []
        return [m["text"] for m in map(json.loads, lines) if m["text"].startswith("PR-LOOP WAKE " + PR)]

    def approve(self, head, error=None):
        self.box.responses["POST " + self.reviews] = {"id": 43, "commit_id": head}
        return self.box.cli("run", PR, "approve", "--head", head, error=error)

    def approved(self):
        self.assertEqual({(m, path) for m, path, _ in self.box.mutations()} - {("POST", self.reviews)}, set())
        return [body["commit_id"] for _, _, body in self.box.mutations()]

    def granted(self, head):
        cid = self.ask("lane-a", head=head)
        self.answer("a", self.draw(), cid)
        self.box.cli("grant", PR, "--call", cid)
        return cid

    def test_each_new_commit_wakes_once_and_only_the_head_the_lane_saw_is_approved(self):
        self.assertEqual(self.poll(HEAD, approved=HEAD), [])
        self.assertEqual(self.poll(NEXT, approved=HEAD), ["new-commit-after-approval"])
        old = self.ask("lane-a", head=NEXT)
        screen = self.draw()
        self.assertEqual(self.poll(THIRD, approved=HEAD), ["new-commit-after-approval"])  # while the call waits
        self.type("a", screen, code=None)
        self.assertEqual((self.row(old)["status"], self.answers("lane-a")), ("open", []))
        self.box.cli("grant", PR, "--call", old, error="no answered standing grant")
        self.granted(THIRD)
        self.approve(NEXT, error="differs from the head")
        self.assertEqual(self.approved(), [])
        self.approve(THIRD)

        last = "d" * 40
        self.assertEqual(self.poll(last, approved=THIRD), ["new-commit-after-approval"])  # while the grant is active
        self.approve(THIRD)  # the same request again: already done, so nothing more is posted
        self.assertEqual(self.approved(), [THIRD])
        self.approve(last)
        self.assertEqual(self.approved(), [THIRD, last])
        self.assertEqual(self.wakes("lane-b"), [])

    def test_a_close_and_reopen_ends_the_grant_though_no_grant_command_saw_it(self):
        self.poll(HEAD, approved=HEAD)
        old = self.granted(HEAD)
        self.approve(HEAD)
        self.assertEqual(self.poll(HEAD, approved=HEAD, state="closed"), ["closed"])
        self.box.responses["GET " + self.box.events_path] = [[
            {"event": "closed", "created_at": "2099-01-01T00:00:00Z"},
            {"event": "reopened", "created_at": "2099-01-01T00:01:00Z"}]]
        self.assertNotIn("closed", self.poll(NEXT, approved=HEAD))
        self.approve(NEXT, error="closed after the grant answer")
        self.approve(NEXT, error="no active PR grant")
        self.fleet("pr-grant", "grant", PR, "--call", old, code=1)
        self.assertEqual(self.approved(), [HEAD])


if __name__ == "__main__":
    unittest.main()
