"""Issue #313: a decision call whose subject is an ISSUE (owner/repo#N, N not a PR) is checked with `gh issue view`.

Before #313 read_subject ran only `gh pr view`, so every path that re-reads a subject failed on an issue ref with
"GraphQL: Could not resolve to a PullRequest with the number of N": WATCH's RECHECK said "subject check failed",
decision_open with a bare issue ref was refused, decision_refresh failed unless headSha was passed by hand, and an
irreversible pick was refused as unreadable.

The stub gh answers like the real one (messages copied from gh 2.x against GitHub): `pr view` on an issue number
fails, `issue view` on a missing number fails, so a ref that is neither still fails loudly.
Run: python3 -m unittest test/test_subject_issue.py
"""
import datetime
import importlib.util
import json
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TT = _load("test_call_ttl_base313", os.path.join(ROOT, "test", "test_call_ttl.py"))
mesh, stale = TT.mesh, TT.stale

ISSUE = "acme/widget#40"
PR = "acme/widget#12"
MISSING = "acme/widget#99999"
# a stub gh like the real one: $0.json is {"prs": {N: {...}}, "issues": {N: {...}}}; argv logged to $0.argv
GH = r'''#!/usr/bin/env python3
import json, sys
with open(sys.argv[0] + ".argv", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
with open(sys.argv[0] + ".json") as f:
    db = json.load(f)
kind, n = sys.argv[1], sys.argv[3]
if kind == "pr":
    if n not in db["prs"]:
        sys.exit("GraphQL: Could not resolve to a PullRequest with the number of %s. (repository.pullRequest)" % n)
    print(json.dumps(db["prs"][n]))
elif kind == "issue":
    row = db["issues"].get(n) or db["prs"].get(n)
    if row is None:
        sys.exit("GraphQL: Could not resolve to an issue or pull request with the number of %s. (repository.issue)" % n)
    print(json.dumps({"state": row["state"], "updatedAt": row["updatedAt"]}))
else:
    sys.exit("stub gh: unexpected %r" % sys.argv[1:])
'''
OPTS = [{"letter": "a", "text": "post the fix comment on the issue", "rec": True},
        {"letter": "b", "text": "hold: do not post"}]


class IssueBase(TT.TtlBase):
    def setUp(self):
        super().setUp()
        with open(self.gh, "w") as f:
            f.write(GH)
        self.db = {"prs": {"12": {"headRefOid": TT.HEAD1, "state": "OPEN", "reviewDecision": "REVIEW_REQUIRED",
                                  "updatedAt": "2030-01-02T10:00:00Z"}},
                   "issues": {"40": {"state": "OPEN", "updatedAt": "2030-01-02T09:00:00Z"}}}
        self.save()

    def save(self):
        with open(self.gh + ".json", "w") as f:
            json.dump(self.db, f)

    def issue_state(self, state):
        self.db["issues"]["40"]["state"] = state
        self.save()

    def open_issue_call(self, hours=0.0, **subject):
        return self.open_pr_call(subject=dict({"ref": ISSUE}, **subject), hours=hours, options=OPTS,
                                 question="Post the fix comment on %s?" % ISSUE)

    def open_hand_pinned(self, hours=0.0):
        """A call opened before #313: the only way to pin an issue was a hand-passed head (and state)."""
        cid = self.open_issue_call(hours=hours, headSha="abc1234", state="open")
        self.assertEqual(self.rows()[cid]["subject"]["headSha"], "abc1234")
        return cid


class TestReadSubject(IssueBase):
    def test_issue_subject_reads_state_with_no_head(self):
        got = stale.read_subject(ISSUE)
        self.assertEqual(got, {"ref": ISSUE, "kind": "issue", "headSha": "", "state": "open", "reviewDecision": "",
                               "updatedAt": "2030-01-02T09:00:00Z"})

    def test_pr_subject_still_reads_head_and_review(self):
        got = stale.read_subject(PR)
        self.assertEqual((got["headSha"], got["state"], got["reviewDecision"]), (TT.HEAD1, "open", "REVIEW_REQUIRED"))
        with open(self.gh + ".argv") as f:
            self.assertNotIn("issue view", f.read())  # a PR is read once, with no issue fallback

    def test_missing_ref_fails_loudly(self):
        with self.assertRaises(RuntimeError) as e:
            stale.read_subject(MISSING)
        self.assertIn("Could not resolve to an issue or pull request with the number of 99999", str(e.exception))

    def test_other_pr_failures_do_not_fall_back(self):
        with open(self.gh + ".json", "w") as f:  # a gh failure that is not "no such PullRequest": the stub crashes
            f.write("{}")
        with self.assertRaises(RuntimeError):
            stale.read_subject(PR)
        with open(self.gh + ".argv") as f:
            self.assertNotIn("issue view", f.read())


class TestIssueSubjectPaths(IssueBase):
    def test_open_with_a_bare_issue_ref_pins_state(self):
        cid = self.open_issue_call()
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["ref"], subj["state"]), (ISSUE, "open"))
        self.assertNotIn("headSha", subj)
        self.assertEqual(mesh.subject_text(subj), "%s (open)" % ISSUE)

    def test_pick_on_an_unchanged_issue_goes_through(self):
        cid = self.open_issue_call()
        res = self.answer(cid, "a")
        self.assertFalse(res["isError"], res)

    def test_pick_on_a_closed_issue_is_refused(self):
        cid = self.open_issue_call()
        self.issue_state("CLOSED")
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"], res)
        self.assertIn("subject moved: state open -> closed", self.text(res))

    def test_refresh_repins_an_issue_without_a_head(self):
        cid = self.open_issue_call(hours=5)
        self.issue_state("CLOSED")
        os.environ["FLEET_NAME"] = "pr-acme-widget-12"
        try:
            res = mesh.call_tool("decision_refresh", {"id": cid, "note": "still wanted after the close"})
        finally:
            os.environ.pop("FLEET_NAME", None)
        self.assertFalse(res["isError"], res)
        subj = self.rows()[cid]["subject"]
        self.assertEqual((subj["ref"], subj["state"]), (ISSUE, "closed"))
        self.assertNotIn("headSha", subj)

    def test_hand_pinned_issue_pick_goes_through(self):
        cid = self.open_hand_pinned()
        res = self.answer(cid, "a")
        self.assertFalse(res["isError"], res)

    def test_hand_pinned_closed_issue_is_still_refused_on_state(self):
        cid = self.open_hand_pinned()
        self.issue_state("CLOSED")
        res = self.answer(cid, "a")
        self.assertTrue(res["isError"], res)
        self.assertIn("subject moved: state open -> closed", self.text(res))
        self.assertNotIn("head", self.text(res).split("subject moved:")[1])

    def test_refresh_drops_a_hand_pinned_head(self):
        cid = self.open_hand_pinned(hours=5)
        os.environ["FLEET_NAME"] = "pr-acme-widget-12"
        try:
            res = mesh.call_tool("decision_refresh", {"id": cid})
        finally:
            os.environ.pop("FLEET_NAME", None)
        self.assertFalse(res["isError"], res)
        subj = self.rows()[cid]["subject"]
        self.assertNotIn("headSha", subj)
        self.assertEqual((subj["state"], subj.get("kind")), ("open", "issue"))

    def test_pr_whose_head_reads_empty_still_counts_as_moved(self):
        """Control: only a read that says issue skips the head; a PR pin vs a PR read with no head is a move."""
        self.assertTrue(stale.subject_moved({"headSha": "abc1234"}, {"kind": "pr", "headSha": ""}))
        self.assertEqual(stale.subject_moved({"headSha": "abc1234", "state": "open"},
                                             {"kind": "issue", "headSha": "", "state": "open"}), [])

    def test_refresh_with_a_bare_issue_subject_needs_no_head(self):
        cid = self.open_issue_call(hours=5)
        os.environ["FLEET_NAME"] = "pr-acme-widget-12"
        try:
            res = mesh.call_tool("decision_refresh", {"id": cid, "subject": {"ref": ISSUE}})
        finally:
            os.environ.pop("FLEET_NAME", None)
        self.assertFalse(res["isError"], res)


class TestWatchRechecksIssue(IssueBase):
    def setUp(self):
        super().setUp()
        self.W = _load("fleet_watch_t313", os.path.join(ROOT, "lib", "fleet_watch.py"))
        self.eng = self.W.Engine(self.state, {})

    def run_stale(self):
        self.eng._stale([], datetime.datetime.now(datetime.timezone.utc), {})

    def rechecks(self):
        return [ln for m in self.inbox("DECISIONS") for ln in m["text"].splitlines() if ln.startswith("RECHECK ")]

    def test_unchanged_issue_is_refreshed_not_failed(self):
        cid = self.open_issue_call(hours=5)
        self.run_stale()
        self.assertEqual(self.rechecks(), [])
        self.assertEqual(self.rows()[cid]["refreshedBy"], "WATCH")

    def test_hand_pinned_issue_is_refreshed_not_moved(self):
        cid = self.open_hand_pinned(hours=5)
        self.run_stale()
        self.assertEqual(self.rechecks(), [])
        self.assertEqual(self.rows()[cid]["refreshedBy"], "WATCH")

    def test_closed_issue_sends_a_recheck_naming_the_state(self):
        cid = self.open_issue_call(hours=5)
        self.issue_state("CLOSED")
        self.run_stale()
        lines = self.rechecks()
        self.assertEqual(len(lines), 1, lines)
        self.assertRegex(lines[0], r"^RECHECK %s .* passed; moved: state open -> closed$" % cid)
        self.assertNotIn("subject check failed", lines[0])


if __name__ == "__main__":
    unittest.main()
