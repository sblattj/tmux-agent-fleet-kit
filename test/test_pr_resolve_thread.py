#!/usr/bin/env python3
"""`fleet pr-grant resolve-thread` (issue #1193): the real command and the real gh shim, with a stand-in for GitHub."""
from contextlib import closing
import copy
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_pr_grant as grants  # noqa: E402
from pr_lanes_box import AUTHORED, Box, ROOT  # noqa: E402

PR, OTHER = grants.PR, grants.PR.replace("#12", "#13")
THREAD = "PRRT_kwDOfixture%d" % os.getpid()  # its own, so that ps finds only this file's processes
OURS, THEIRS = grants.POSTER["id"], 99
NEVER = "a-lane-with-no-pr"

# GraphQL goes by its fields, not by an address: this part answers the command's read of the thread ("thread"), the gh
# shim's own read right before the send ("again", the same answer unless the test sets another) and the send ("resolve").
# Each of them can wait (hold).
GRAPHQL = r'''
def under_way():
    """A send has its receipt: the read comes from the gh shim's check."""
    import sqlite3
    from datetime import datetime, timedelta, timezone
    db = sqlite3.connect(os.path.join(os.environ["FLEET_STATE"], "pr-grants.sqlite3"), timeout=10)
    since = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    return db.execute("SELECT count(*) FROM actions WHERE outcome = 'started' AND at > ?", (since,)).fetchone()[0]


if sys.argv[1:3] == ["api", "graphql"] and not any("mergeQueue" in a for a in sys.argv):
    fields = dict(a.split("=", 1) for a in sys.argv if "=" in a)
    assert fields["owner"] == "example-lab" and os.environ["GH_OWNER"] == "example-lab"
    writes = "mutation" in fields["query"]
    stage = "resolve" if writes else "again" if under_way() else "thread"
    with Path(os.environ["REQUESTS"]).open("a") as f:
        print(json.dumps(["RESOLVE" if writes else "GET", "graphql", fields["thread"]]), file=f)
    if cfg.get("hold") == stage:
        Path(os.environ["READY"]).touch()
        deadline = time.monotonic() + 15
        while not Path(os.environ["RELEASE"]).exists():
            if time.monotonic() > deadline:
                sys.exit("fake host timed out")
            time.sleep(.02)
    answer = cfg["responses"].get(stage, cfg["responses"]["thread"])
    if isinstance(answer, str):
        sys.stdout.write(answer)
        sys.exit(0)
    print(json.dumps(answer))
    sys.exit(1 if isinstance(answer, dict) and answer.get("errors") and not answer.get("quiet") else 0)
'''
FAKE = grants.FAKE.replace('args = sys.argv[1:]\n', 'args = sys.argv[1:]\n' + GRAPHQL, 1)
assert FAKE != grants.FAKE


def comment(author=OURS, state="SUBMITTED"):
    return {"state": state, "author": author and {"__typename": "User", "databaseId": author}}


def node(comments=None, **changes):
    rows = [comment()] if comments is None else comments
    return dict({"__typename": "PullRequestReviewThread", "id": THREAD, "isResolved": False, "viewerCanResolve": True, "resolvedBy": None,
                 "pullRequest": {"number": 12, "state": "OPEN", "fullDatabaseId": "34",
                                 "repository": {"nameWithOwner": "Example-Lab/fixture"}},
                 "comments": {"totalCount": len(rows), "pageInfo": {"hasNextPage": False}, "nodes": rows}}, **changes)


class ResolveThread(Box, unittest.TestCase):
    set_pr = grants.GrantCLI.set_pr
    bound_pick = grants.GrantCLI.bound_pick
    answer = grants.GrantCLI.answer
    configure = grants.GrantCLI.configure
    cli = grants.GrantCLI.cli
    grant = grants.GrantCLI.grant
    mutations = grants.GrantCLI.mutations

    def setUp(self):
        grants.GrantCLI.setUp(self)
        fake = self.env
        Box.setUp(self)
        (self.bin / "gh").write_text(FAKE)
        self.env.update({k: fake[k] for k in ("GH_HOST", "FIXTURE", "REQUESTS", "READY", "RELEASE")})
        self.env["PATH"] = "%s:%s" % (ROOT / "lib" / "pr-shim", self.env["PATH"])  # as on every lane
        self.put("watch.json", {"prSweep": {"repos": ["example-lab/fixture"]}})
        self.thread()
        self.responses["resolve"] = {"data": {"resolveReviewThread": {"thread": {"id": THREAD, "isResolved": True}}}}
        self.on()
        self.start(PR)

    def thread(self, comments=None, viewer=OURS, **changes):
        self.responses["thread"] = {"data": {"viewer": {"databaseId": viewer}, "node": node(comments, **changes)}}

    def resolve(self, lane=AUTHORED, thread=THREAD, key=PR, role="worker", **kw):
        return self.cli("resolve-thread", key, thread, env=dict(FLEET_NAME=lane, FLEET_ROLE=role), **kw)

    def lose_another(self):
        """The lane hands one more open PR to another lane; from here on the gh shim refuses it what can't be checked."""
        self.start(OTHER)
        self.failing(OTHER)
        self.dedicate(OTHER)
        self.assertNotEqual(self.owner(OTHER), AUTHORED)

    def log(self):
        return [(r["action"], r["outcome"], r["host_id"]) for r in self.cli("log", PR)]

    def refused(self, error, lane=AUTHORED, **kw):
        out = self.resolve(lane, error=error, **kw)
        self.assertEqual(self.mutations(), [], "nothing was sent")
        return out

    def age(self):
        with closing(sqlite3.connect(str(self.state / "pr-grants.sqlite3"))) as db, db:
            db.execute("UPDATE actions SET at = '2026-01-01T00:00:00+00:00'")

    # ---- all three hold
    def test_our_own_thread_on_our_own_pr_with_a_grant_is_resolved_and_logged(self):
        self.grant()
        got = self.resolve()
        self.assertEqual((got["pr"], got["action"], got["outcome"], got["host_id"]),
                         (PR, "resolve-thread", "succeeded", THREAD))
        self.assertEqual(self.mutations(), [["RESOLVE", "graphql", THREAD]])
        self.assertEqual(self.log(), [("resolve-thread", "succeeded", THREAD)])

    def test_a_lane_that_handed_over_another_pr_can_resolve_it_too(self):
        self.grant()
        self.lose_another()
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 1)

    def test_our_own_replies_do_not_stop_it(self):
        self.grant()
        self.thread([comment(), comment()])
        self.assertEqual(self.resolve()["outcome"], "succeeded")

    # ---- one condition missing at a time
    def test_a_pr_of_another_lane_is_refused(self):
        self.grant()
        self.failing(PR)
        self.dedicate(PR)
        own = self.owner(PR)
        self.refused("belongs to " + own)
        self.assertEqual(self.resolve(own)["outcome"], "succeeded")  # control

    def test_only_a_lane_with_the_pr_on_record_may_ask(self):
        self.grant()
        self.refused("belongs to " + AUTHORED, lane=NEVER)
        self.refused("belongs to " + AUTHORED, lane="ROUTE", role="route")
        self.assertIn("run it from the lane that owns the PR", self.cli("resolve-thread", PR, THREAD, error="no lane"))
        doc = self.get("pr-loops.json")
        self.put("pr-loops.json", dict(doc, loops={}))
        self.refused("has no owner on record")
        self.put("pr-loops.json", doc)
        self.edit_row(PR, state="done")
        self.refused("is closed on record")

    def test_with_pr_lanes_off_the_owner_still_counts(self):
        self.grant()
        cfg = self.get("watch.json")
        del cfg["prSweep"]["lanes"]
        self.put("watch.json", cfg)
        self.refused("belongs to " + AUTHORED, lane=NEVER)
        self.assertEqual(self.resolve()["outcome"], "succeeded")

    def test_a_thread_on_another_pr_is_refused(self):
        self.grant()
        self.lose_another()
        for name, pr in (("number", {"number": 13}), ("repo", {"repository": {"nameWithOwner": "example-lab/other"}}),
                         ("id", {"fullDatabaseId": "35"})):
            with self.subTest(name):
                self.thread(pullRequest=dict(node()["pullRequest"], **pr))
                self.refused("is not on " + PR)

    def test_a_thread_somebody_else_started_is_refused(self):
        self.grant()
        for rows in ([comment(THEIRS)], [comment(THEIRS), comment()]):
            self.thread(rows)
            self.refused("somebody else started")

    def test_a_reply_by_somebody_else_is_refused(self):
        self.grant()
        for rows in ([comment(), comment(THEIRS)], [comment(), comment(THEIRS), comment()]):
            self.thread(rows)
            self.refused("somebody else replied")

    def test_no_grant_or_a_stopped_one_is_refused(self):
        self.refused("no active PR grant")
        self.grant()
        self.cli("stop", PR)
        self.refused("no active PR grant")

    def test_a_closed_pr_is_refused(self):
        self.grant()
        self.set_pr(state="closed")
        self.refused("PR has closed")
        self.assertNotIn("active", self.run_fleet("pr-grant", "status", PR).stdout, "as with `pr-grant run`, the grant ends")

    # ---- a change between the look and the act
    def test_a_handover_between_the_look_and_the_act_is_refused(self):
        self.grant()
        self.failing(PR)
        self.held("thread", lambda: self.dedicate(PR), "belongs to ")
        self.assertNotEqual(self.owner(PR), AUTHORED)
        self.assertEqual((self.mutations(), self.log()), ([], []))

    def test_a_stop_between_the_look_and_the_act_is_refused(self):
        self.grant()
        # the CLI helper would write the fixture again, without the hold
        self.held("thread", lambda: self.run_fleet("pr-grant", "stop", PR), "no active PR grant")
        self.assertEqual(self.mutations(), [])

    def held(self, where, act, error=None):
        self.configure(hold=where)
        p = self.spawn("pr-grant", "resolve-thread", PR, THREAD, env=self.as_lane(AUTHORED))
        try:
            self.wait_for(self.ready)
            act()
        finally:
            self.release.touch()
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode == 0, error is None, out + err)
        self.assertIn(error or "", err)

    def test_no_handover_while_it_is_being_sent(self):
        self.grant()
        self.failing(PR)
        self.held("resolve", lambda: self.assertIn("is being sent", self.dedicate(PR, rc=75).stderr))
        self.assertEqual(self.owner(PR), AUTHORED)
        self.assertEqual(self.log(), [("resolve-thread", "succeeded", THREAD)])

    # ---- what can't be read
    def test_an_answer_that_is_not_whole_is_refused(self):
        self.grant()
        good = self.responses["thread"]

        def bad(path, value):
            doc = copy.deepcopy(good)
            at = doc
            for step in path[:-1]:
                at = at[step]
            if value is KeyError:
                del at[path[-1]]
            else:
                at[path[-1]] = value
            return doc
        n, c = ("data", "node"), ("data", "node", "comments")
        cases = {
            "not JSON": "<html>", "empty": "", "a list": [], "no data": {}, "null data": {"data": None},
            "errors beside the data": dict(good, errors=[{"message": "timeout"}]),
            "errors beside the data, exit 0": dict(good, errors=[{"message": "timeout"}], quiet=True),
            "null node": bad(n, None), "another type": bad(n + ("__typename",), "Issue"),
            "another thread": bad(n + ("id",), "PRRT_else"), "no viewer": bad(("data", "viewer"), None),
            "another viewer": bad(("data", "viewer", "databaseId"), THEIRS),
            "viewer true": bad(("data", "viewer", "databaseId"), True),
            "no PR": bad(n + ("pullRequest",), None),
            "PR number no number": bad(n + ("pullRequest", "number"), float("inf")), "PR closed": bad(n + ("pullRequest", "state"), "CLOSED"), "PR state unknown": bad(n + ("pullRequest", "state"), KeyError),
            "resolved unknown": bad(n + ("isResolved",), None),
            "may resolve unknown": bad(n + ("viewerCanResolve",), KeyError),
            "may not resolve": bad(n + ("viewerCanResolve",), False),
            "no comments": bad(c, None), "no comment": bad(c + ("nodes",), []), "null comment": bad(c + ("nodes",), [None]),
            "a gone author": bad(c + ("nodes",), [comment(None)]),
            "a second gone author": bad(c + ("nodes",), [comment(), comment(None)]),
            "a draft comment": bad(c + ("nodes",), [comment(state="PENDING")]),
            "more pages": bad(c + ("pageInfo", "hasNextPage"), True), "pages unknown": bad(c + ("pageInfo",), None),
            "fewer comments than the count": bad(c + ("totalCount",), 2), "count unknown": bad(c + ("totalCount",), KeyError),
        }
        for name, doc in cases.items():
            with self.subTest(name):
                self.responses["thread"] = doc
                self.assertNotIn("Traceback", self.refused("pr-grant: "))
        self.assertEqual(self.log(), [])
        self.responses["thread"] = good
        self.assertEqual(self.resolve()["outcome"], "succeeded")  # control

    def test_a_pr_an_account_or_a_registry_that_cannot_be_read_is_refused(self):
        self.grant()
        for name in ("GET " + self.pr_path, "GET " + self.events_path, "GET user"):
            with self.subTest(name):
                self.failures = {name: 502}
                self.refused("pr-grant: ")
        self.failures = {}
        good = self.get("pr-loops.json")
        (self.state / "pr-loops.json").write_text("{ broken")
        self.refused("can't be read")
        self.put("pr-loops.json", good)
        self.edit_row(PR, lane=7)
        self.refused("pr-grant: ")
        self.put("pr-loops.json", good)
        (self.state / "pr-grant-authority.sqlite3").write_text("damaged")
        self.refused("damaged")

    def test_a_thread_id_that_is_none_is_refused_before_github_is_asked(self):
        self.grant()
        before = self.requests.read_text()
        for bad in ("", "a b", "@file", "x" * 300, "PRRT_\n1"):
            with self.subTest(bad):
                self.refused("thread id", thread=bad)
        self.assertEqual(self.requests.read_text(), before)

    # ---- receipts
    def test_a_thread_that_is_resolved_already_sends_nothing(self):
        self.grant()
        self.thread(isResolved=True, viewerCanResolve=False)
        self.assertEqual(self.resolve()["outcome"], "already-resolved")
        self.assertEqual((self.mutations(), self.log()), ([], []))

    def test_a_lost_answer_is_settled_by_the_next_run(self):
        self.grant()
        good = self.responses["resolve"]
        self.responses["resolve"] = ""
        self.resolve(error="unknown")
        self.assertEqual([r[1] for r in self.log()], ["unknown"])
        self.assertIn("fleet pr-grant resolve-thread %s %s" % (PR, THREAD), self.lanes("brief", lane=AUTHORED).stdout)
        self.thread(isResolved=True, viewerCanResolve=False, resolvedBy={"databaseId": OURS})
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (1, ["succeeded"]))
        self.thread()  # somebody opened it again: a new send, with a receipt of its own
        self.responses["resolve"] = good
        self.resolve()
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (2, ["succeeded"] * 2))

    def unclear(self):
        good = self.responses["resolve"]
        self.responses["resolve"] = ""
        self.resolve(error="unknown")
        self.responses["resolve"] = good

    def test_a_lost_answer_is_settled_after_a_stop_or_a_reply_too(self):
        """Settling sends nothing, so what stops a send does not stop it."""
        self.grant()
        self.unclear()
        self.run_fleet("pr-grant", "stop", PR)
        self.thread([comment(), comment(THEIRS)], isResolved=True, resolvedBy={"databaseId": OURS})
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (1, ["succeeded"]))

    def test_a_lost_answer_is_settled_on_a_pr_that_is_closed_on_record(self):
        self.grant()
        self.unclear()
        self.edit_row(PR, state="done")
        self.thread(isResolved=True, resolvedBy={"databaseId": OURS})
        self.resolve(NEVER, error="belongs to")
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.thread()
        self.resolve(error="is closed on record")
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (1, ["succeeded"]))

    def test_a_late_look_does_not_change_a_receipt_that_was_settled_meanwhile(self):
        self.grant()
        self.unclear()
        self.thread(isResolved=True, resolvedBy={"databaseId": OURS})

        def settled():
            with closing(sqlite3.connect(str(self.state / "pr-grants.sqlite3"))) as db, db:
                db.execute("UPDATE actions SET outcome = 'not-posted'")
        self.held("thread", settled, "settled meanwhile")
        self.assertEqual([r[1] for r in self.log()], ["not-posted"])

    def test_a_thread_that_stayed_open_is_settled_after_a_stop_too(self):
        self.grant()
        self.unclear()
        self.run_fleet("pr-grant", "stop", PR)
        self.resolve(error="no active PR grant")
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (1, ["not-posted"]))

    def test_a_lost_answer_is_not_settled_as_ours_when_somebody_else_resolved_it(self):
        self.grant()
        self.unclear()
        self.thread(isResolved=True, resolvedBy=None)
        self.resolve(error="doesn't say who")
        self.assertEqual([r[1] for r in self.log()], ["unknown"])
        self.thread(isResolved=True, resolvedBy={"databaseId": THEIRS})
        self.assertEqual(self.resolve()["outcome"], "already-resolved")
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (1, ["not-posted"]))

    def test_another_actions_receipt_is_left_alone(self):
        self.grant()
        with closing(sqlite3.connect(str(self.state / "pr-grants.sqlite3"))) as db, db:
            db.execute("INSERT INTO actions (pr, call, action, head, rulesets, at, outcome, request_key) VALUES "
                       "(?, 'Q1', 'comment', ?, 'null', ?, 'unknown', ?)",
                       (PR, grants.HEAD, "2026-01-01T00:00:00+00:00", "thread:" + THREAD))
        self.thread(isResolved=True, resolvedBy={"databaseId": OURS})
        self.assertEqual(self.resolve()["outcome"], "already-resolved")
        self.thread()
        self.resolve()
        self.assertEqual(sorted(r[:2] for r in self.log()), [("comment", "unknown"), ("resolve-thread", "succeeded")])
        import fleet_pr_thread
        self.assertNotRegex(fleet_pr_thread.request_key(THREAD), r"\A[A-Za-z0-9_.:-]{1,128}\Z", "no request id can be this")

    def test_a_run_with_an_old_look_does_not_send_after_another_run(self):
        self.grant()

        def first():
            self.configure()
            self.resolve()
        self.held("thread", first, "another run sent")
        self.assertEqual((len(self.mutations()), [r[1] for r in self.log()]), (1, ["succeeded"]))

    def test_another_grant_between_the_look_and_the_act_is_refused(self):
        self.grant()

        def swap():
            self.run_fleet("pr-grant", "stop", PR)
            self.answer("Q2", at=grants.pr_grant.now())
            self.cli("grant", PR, "--call", "Q2")
        self.held("thread", swap, "grant changed")
        self.assertEqual((self.mutations(), self.log()), ([], []))

    def test_a_registry_that_is_being_written_is_refused(self):
        self.grant()
        with (self.state / "pr-loops.json.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.refused("registry is busy")
        self.assertEqual(self.resolve()["outcome"], "succeeded")

    def test_two_kits_on_path_send_once(self):
        """A lane started from another checkout's lane has both shims on PATH."""
        self.grant()
        self.lose_another()
        other = self.root / "kit2"
        shutil.copytree(ROOT / "lib", other / "lib", ignore=shutil.ignore_patterns("__pycache__"))
        path = self.env["PATH"]
        self.env["PATH"] = "%s:%s" % (other / "lib" / "pr-shim", path)
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 1)
        wrap = self.root / "wrap"  # and a wrapper between them that runs gh as its child
        wrap.mkdir()
        (wrap / "gh").write_text('#!/bin/bash\nPATH=%s\ngh "$@"\nexit $?\n' % path)
        (wrap / "gh").chmod(0o755)
        self.env["PATH"] = "%s:%s:%s" % (other / "lib" / "pr-shim", wrap, path)
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 2)

    def test_a_send_that_did_not_count_can_be_sent_again(self):
        self.grant()
        good = self.responses["resolve"]
        for bad in ({"data": {"resolveReviewThread": None}, "errors": [{"message": "no"}]},
                    {"data": {"resolveReviewThread": {"thread": {"id": THREAD, "isResolved": False}}}},
                    {"data": {"resolveReviewThread": {"thread": {"id": "PRRT_else", "isResolved": True}}}}):
            self.responses["resolve"] = bad
            self.resolve(error="unknown")
        self.responses["resolve"] = good
        self.assertEqual(self.resolve()["outcome"], "succeeded")
        self.assertEqual([r[1] for r in self.log()], ["not-posted"] * 3 + ["succeeded"])

    def test_a_second_run_while_the_first_is_being_sent_sends_nothing(self):
        self.grant()

        def second():
            r = self.run_fleet("pr-grant", "resolve-thread", PR, THREAD, lane=AUTHORED, rc=1)
            self.assertIn("is being sent", r.stderr)
        self.held("resolve", second)
        self.assertEqual(len(self.mutations()), 1)

    # ---- the plain gh route
    def plain(self, args, lane=AUTHORED):
        self.configure()
        return subprocess.run(["gh", *args], env=dict(self.as_lane(lane), GH_OWNER="example-lab", GH_HOST="github.com"),
                              cwd=str(self.work), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)

    def test_the_plain_gh_route_stays_refused_and_names_the_command(self):
        self.grant()
        self.lose_another()
        text = "query=mutation{resolveReviewThread(input:{threadId:\"%s\"}){clientMutationId}}" % THREAD
        p = self.plain(("api", "graphql", "-f", text))
        self.assertEqual((p.returncode, self.mutations()), (3, []))
        self.assertIn("fleet pr-grant resolve-thread OWNER/REPO#NUMBER THREAD_ID", p.stderr)

    # ---- the gh shim looks again right before the send
    def again(self, act=None, answer=None, error="refused by fleet pr-lanes"):
        """The first look is fine; ACT or another ANSWER comes before the second one. Nothing may be sent."""
        self.grant()
        self.lose_another()
        if answer is not None:
            self.responses["again"] = answer
        self.held("again", act or (lambda: None), error)
        self.assertEqual((self.mutations(), [r[1] for r in self.log()]), ([], ["refused"]))

    def test_a_stop_right_before_the_send_is_refused(self):
        self.again(lambda: self.run_fleet("pr-grant", "stop", PR), error="no active PR grant")

    def test_another_owner_right_before_the_send_is_refused(self):
        self.again(lambda: self.edit_row(PR, lane=self.owner(OTHER)), error="belongs to")

    def test_a_registry_that_cannot_be_read_right_before_the_send_is_refused(self):
        good = []

        def damage():
            good.append(self.get("pr-loops.json"))
            (self.state / "pr-loops.json").write_text("{ broken")
        self.again(damage, error="can't be read")
        self.put("pr-loops.json", good[0])
        self.assertEqual(self.resolve()["outcome"], "succeeded")  # control: a refused send is sent by the next run

    def test_a_check_that_took_too_long_is_refused(self):
        self.again(self.age, error="too old")

    def test_a_reply_right_before_the_send_is_refused(self):
        self.again(answer={"data": {"viewer": {"databaseId": OURS}, "node": node([comment(), comment(THEIRS)])}},
                   error="somebody else replied")

    def test_another_account_right_before_the_send_is_refused(self):
        self.again(answer={"data": {"viewer": {"databaseId": THEIRS}, "node": node()}}, error="another account")

    def test_an_answer_that_cannot_be_read_right_before_the_send_is_refused(self):
        self.again(answer="<html>", error="unreadable")

    def test_a_run_that_dies_before_the_send_leaves_nothing_to_send_with(self):
        self.grant()
        self.lose_another()
        self.configure(hold="again")
        p = self.spawn("pr-grant", "resolve-thread", PR, THREAD, env=self.as_lane(AUTHORED))
        try:
            self.wait_for(self.ready)
            p.kill()  # bin/fleet execs the grant, so this is the grant itself
            p.wait(timeout=5)
            self.assertEqual([r[1] for r in self.log()], ["started"])
            self.configure()
            self.assertEqual(self.plain(self.line()).returncode, 3)
        finally:
            self.release.touch()
        end = time.monotonic() + 30
        while THREAD in subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True).stdout:
            self.assertLess(time.monotonic(), end, "the shim it left behind never ended")
            time.sleep(.05)
        self.assertEqual(self.mutations(), [])

    def line(self, key=PR, thread=THREAD):
        import fleet_pr_thread
        return fleet_pr_thread.resolve_args(key, thread)

    def test_nobody_else_can_use_a_check_that_is_under_way(self):
        self.grant()
        self.lose_another()

        def during():
            self.configure()
            for lane in (AUTHORED, NEVER, self.owner(OTHER)):
                for args in (self.line(), self.line(thread="PRRT_else")):
                    self.assertEqual(self.plain(args, lane).returncode, 3, (lane, args))
        self.held("again", during)
        self.assertEqual(self.mutations(), [["RESOLVE", "graphql", THREAD]], "only the run itself")

    def test_each_part_of_a_check_counts_and_it_is_good_for_one_send(self):
        """The records of a run, written here, so that one part at a time can differ. This process stands for the run."""
        import fleet_pr_thread
        self.grant()
        self.lose_another()

        def record(at=None, **changes):
            row = dict({"pr": PR, "call": "Q1", "action": "resolve-thread", "head": grants.HEAD, "outcome": "started",
                        "request_key": fleet_pr_thread.request_key(THREAD), "author_id": OURS,
                        "at": at or grants.pr_grant.now()}, **{k: v for k, v in changes.items() if k not in SEND})
            send = dict({"thread": THREAD, "lane": AUTHORED, "pid": os.getpid(), "used_by": None},
                        **{k: v for k, v in changes.items() if k in SEND})
            with closing(sqlite3.connect(str(self.state / "pr-grants.sqlite3"))) as db, db:
                db.execute(fleet_pr_thread.SENDS)
                db.execute("DELETE FROM actions")
                db.execute("DELETE FROM thread_sends")
                n = db.execute("INSERT INTO actions (%s) VALUES (%s)" % (", ".join(row), ", ".join("?" * len(row))),
                               list(row.values())).lastrowid
                db.execute("INSERT INTO thread_sends VALUES (?, ?, ?, ?, ?)", (n, *send.values()))
        SEND = ("thread", "lane", "pid", "used_by")
        for name, changes in {
                "another lane": {"lane": NEVER}, "another thread": {"thread": "PRRT_else"},
                "another thread in the request": {"request_key": fleet_pr_thread.request_key("PRRT_else")},
                "another PR": {"pr": OTHER}, "another account": {"author_id": THEIRS},
                "another grant": {"call": "Q2"}, "a dead or strange run": {"pid": 2 ** 22 + 1},
                "too old": {"at": "2026-01-01T00:00:00+00:00"}, "from later": {"at": "2099-01-01T00:00:00+00:00"},
                "used": {"used_by": 2 ** 22 + 1}, "settled": {"outcome": "succeeded"},
                "another action": {"action": "comment"}}.items():
            with self.subTest(name):
                record(**changes)
                self.assertEqual((self.plain(self.line()).returncode, self.mutations()), (3, []))
        record(pr=OTHER)
        p = self.plain(self.line(key=OTHER))
        self.assertEqual((p.returncode, self.mutations()), (3, []))
        self.assertIn("%s belongs to" % OTHER, p.stderr)
        record()
        for args in (self.line() + ["-f", "x=y"], self.line()[:4] + ["-i"] + self.line()[4:],
                     ["-R", "example-lab/fixture"] + self.line(), self.line(key="other-lab/fixture#12")):
            self.assertEqual((self.plain(args).returncode, self.mutations()), (3, []), args)
        self.assertEqual((self.plain(self.line()).returncode, len(self.mutations())), (0, 1), "control: all of it fits")
        self.assertEqual((self.plain(self.line()).returncode, len(self.mutations())), (3, 1), "once")

    def test_the_line_needs_a_check_from_a_lane_that_never_lost_a_pr_too(self):
        self.grant()
        for lane in (AUTHORED, NEVER):
            self.assertEqual((self.plain(self.line(), lane).returncode, self.mutations()), (3, []))


if __name__ == "__main__":
    unittest.main()
