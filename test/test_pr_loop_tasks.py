"""Tests for issue #551: a reviewer pr-loop is no longer held waiting on us by PR-body checkboxes it already answered
in one of its own comments, or acked with `fleet pr-loop ack --task`, nor by a stamp the human declined to post
(`fleet pr-loop ack --stamp`, pinned at the head sha). The author's own open tasks keep counting. Every positive check
has a control that must differ.
Run: python3 -m unittest test.test_pr_loop_tasks
"""
import copy
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fleet_pr_loop as P  # noqa: E402
from test_pr_loop import GQL, HEAD, ME, OLD, StateCase, base_snap, codes, write_exe  # noqa: E402

KEY = "acme/widget#12"
TASK = "docs updated"


def reviewer_snap(answer=None, tasks=None):
    """The origin case: we review, our stamp is current, every thread's last word ours, one unticked box."""
    s = base_snap()
    s["tasks"] = tasks if tasks is not None else [{"open": True, "text": TASK}]
    if answer is not None:
        s["threads"].append({"id": "conversation", "resolved": False, "comments": [
            {"id": "900", "author": ME, "at": "2026-11-22T10:00:00Z", "body": answer}]})
    return s


def author_snap(answer=None):
    s = reviewer_snap(answer)
    s["pr"].update(author=ME, reviewers=["dev-example"])
    return s


class TestAnsweredTasks(unittest.TestCase):
    def test_control_unanswered_task_holds_the_reviewer(self):
        ev = P.evaluate(reviewer_snap())
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("open-task", codes(ev))

    def test_origin_case_task_answered_in_our_comment_is_a_note(self):
        ev = P.evaluate(reviewer_snap("%s: not needed, no user-facing change" % TASK))
        self.assertEqual(ev["as"], "reviewer")
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("task-answered", codes(ev))
        self.assertNotIn("open-task", codes(ev))

    def test_match_ignores_case_and_whitespace(self):
        ev = P.evaluate(reviewer_snap("re the boxes:\n  DOCS   Updated :  fine as is"))
        self.assertEqual(ev["state"], "waiting-on-them", ev)

    def test_a_quoted_box_then_our_verdict_answers(self):
        ev = P.evaluate(reviewer_snap("> - [ ] **docs updated**\n\nNot needed, no user-facing change"))
        self.assertEqual(ev["state"], "waiting-on-them", ev)

    def test_a_quoted_claim_is_not_our_verdict(self):
        # we quote the author's claim to dispute it: the answer is theirs, not ours
        ev = P.evaluate(reviewer_snap("> docs updated: yes, added README\nWhere? I don't see it"))
        self.assertIn("open-task", codes(ev))

    def test_an_unticked_list_repeated_back_does_not_answer(self):
        for body in ("- [ ] %s\n- [ ] tests" % TASK, "> - [ ] %s\n- [ ] tests" % TASK,
                     "> - [ ] %s\n> - [ ] tests" % TASK, "%s\nsee above" % TASK):
            self.assertIn("open-task", codes(P.evaluate(reviewer_snap(body))), body)

    def test_the_words_inside_a_sentence_do_not_answer(self):
        ev = P.evaluate(reviewer_snap("I have not run the tests yet", tasks=[{"open": True, "text": "tests"}]))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("open-task", codes(ev))
        ev = P.evaluate(reviewer_snap("tests: ran them, green", tasks=[{"open": True, "text": "tests"}]))  # control
        self.assertEqual(ev["state"], "waiting-on-them", ev)

    def test_common_answer_shapes_answer(self):
        for line in ("1. docs updated: n/a", "2) Docs Updated = n/a", "| docs updated | n/a |",
                     "docs updated (not needed)", "**Docs** updated: n/a", "- [x] `docs updated` - fine",
                     "docs updated -> n/a", "docs updated \u2014 n/a", "docs updated? not needed",
                     "Re docs updated: fine", "| [ ] | docs updated | n/a |", "### Docs updated\nnot needed",
                     "- [x] docs updated", "**docs updated:** n/a"):
            ev = P.evaluate(reviewer_snap("verdicts:\n" + line, tasks=[{"open": True, "text": "Docs **updated**"}]))
            self.assertEqual(ev["state"], "waiting-on-them", (line, ev))

    def test_a_hyphenated_word_or_an_empty_cell_does_not_answer(self):
        for task, line in (("docs", "docs-related changes look fine"), ("follow", "follow-up needed"),
                           ("docs updated", "| docs updated |"), ("docs updated", "| docs updated | |"),
                           ("docs updated", "| docs updated |  |"), ("docs updated", "docs updated:"),
                           ("docs updated", "> - [ ] docs updated\n## Other notes"),
                           ("docs updated", "### docs updated\n### tests added")):
            ev = P.evaluate(reviewer_snap(line, tasks=[{"open": True, "text": task}]))
            self.assertIn("open-task", codes(ev), (task, line))

    def test_a_bare_quote_of_the_box_does_not_answer(self):
        ev = P.evaluate(reviewer_snap("> - [ ] %s" % TASK))
        self.assertIn("open-task", codes(ev))
        # our line right after the quoted box is our word on it, even when it asks the author to tick it:
        # the reviewer has done its part and the ball is with the author
        ev = P.evaluate(reviewer_snap("> - [ ] %s\nplease tick this" % TASK))
        self.assertIn("task-answered", codes(ev))

    def test_a_longer_box_starting_with_the_same_words_is_not_answered(self):
        ev = P.evaluate(reviewer_snap("docs: fine", tasks=[{"open": True, "text": "docs updated"}]))
        self.assertIn("open-task", codes(ev))

    def test_our_review_body_answers(self):
        s = reviewer_snap()
        s["myReviewBodies"] = ["two nits inline\n\n%s: not needed" % TASK]
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("task-answered", codes(ev))

    def test_a_comment_by_someone_else_does_not_answer(self):
        s = reviewer_snap()
        s["threads"].append({"id": "conversation", "resolved": False, "comments": [
            {"id": "901", "author": ME, "at": "2026-11-22T09:00:00Z", "body": "looking"},
            {"id": "902", "author": "dev-example", "at": "2026-11-22T10:00:00Z", "body": "%s: will do" % TASK}]})
        ev = P.evaluate(s)
        self.assertIn("open-task", codes(ev))
        self.assertEqual(ev["state"], "waiting-on-us", ev)

    def test_a_bot_comment_under_our_id_does_not_answer(self):
        s = reviewer_snap()
        s["threads"].append({"id": "conversation", "resolved": False, "comments": [
            {"id": "903", "author": ME, "at": "2026-11-22T10:00:00Z", "body": "%s ok" % TASK, "bot": True}]})
        self.assertIn("open-task", codes(P.evaluate(s)))

    def test_a_second_unanswered_task_still_holds_the_reviewer(self):
        ev = P.evaluate(reviewer_snap("%s: fine" % TASK, tasks=[{"open": True, "text": TASK},
                                                               {"open": True, "text": "changelog entry"}]))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertEqual([r["text"] for r in ev["reasons"] if r["code"] == "open-task"],
                         ["open task: changelog entry"])
        self.assertIn("1 open task(s)", " ".join(ev["actions"]))

    def test_author_tasks_keep_counting_even_when_answered(self):
        ev = P.evaluate(author_snap("%s: will do" % TASK))
        self.assertEqual(ev["as"], "author")
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("open-task", codes(ev))
        self.assertNotIn("task-answered", codes(ev))


class TestAckedTasksAndStamp(unittest.TestCase):
    def test_acked_task_is_a_note_for_the_reviewer(self):
        s = reviewer_snap()
        s["ackedTasks"] = {TASK: {"call": "Q5"}}
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("task-acked", codes(ev))

    def test_edited_task_text_raises_it_again(self):
        s = reviewer_snap(tasks=[{"open": True, "text": "docs updated for v2"}])
        s["ackedTasks"] = {TASK: {"call": "Q5"}}
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-us")

    def test_acked_task_still_counts_for_the_author(self):
        s = author_snap()
        s["ackedTasks"] = {TASK: {"call": "Q5"}}
        self.assertIn("open-task", codes(P.evaluate(s)))

    def test_control_no_stamp_holds_the_reviewer(self):
        ev = P.evaluate(base_snap(myStamp=None, lastReviewedSha=None))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("no-stamp", codes(ev))

    def test_declined_stamp_at_head_is_a_note(self):
        for kw in ({"myStamp": None, "lastReviewedSha": None},
                   {"myStamp": {"value": "needs-work", "sha": OLD}, "lastReviewedSha": OLD}):
            s = base_snap(ackedStamp={"sha": HEAD, "call": "Q6"}, **kw)
            ev = P.evaluate(s)
            self.assertEqual(ev["state"], "waiting-on-them", (kw, ev))
            self.assertIn("stamp-declined", codes(ev))
            self.assertFalse(set(codes(ev)) & {"no-stamp", "stale-stamp", "new-commits"}, ev)

    def test_declined_stamp_at_an_old_head_raises_it_again(self):
        ev = P.evaluate(base_snap(myStamp=None, lastReviewedSha=None, ackedStamp={"sha": OLD}))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("no-stamp", codes(ev))

    def test_no_declined_note_when_our_stamp_is_current(self):
        ev = P.evaluate(base_snap(ackedStamp={"sha": HEAD}))
        self.assertEqual(ev["state"], "waiting-on-them")
        self.assertNotIn("stamp-declined", codes(ev))

    def test_declined_stamp_does_not_hide_a_reply_to_us(self):
        s = base_snap(myStamp=None, lastReviewedSha=None, ackedStamp={"sha": HEAD})
        s["threads"][0]["comments"].append({"author": "dev-example", "at": "2026-11-21T10:00:00Z", "body": "why?"})
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-us")

    def test_with_acks_merges_task_and_stamp_acks(self):
        loops = {KEY: {"acked": {"T1": "x"}, "ackedTasks": {TASK: True}, "ackedStamp": {"sha": HEAD}}}
        s = P.with_acks(dict(reviewer_snap(), acked={}, ackedChecks={}), loops)
        self.assertEqual(s["ackedTasks"], {TASK: True})
        self.assertEqual(s["ackedStamp"], {"sha": HEAD})


class TestCommentReviewStamp(unittest.TestCase):
    def test_control_no_stamp_and_no_comment_review(self):
        self.assertIn("no-stamp", codes(P.evaluate(base_snap(myStamp=None))))

    def test_comment_review_at_head_counts_as_our_stamp(self):
        for stamp in (None, {"value": "approved", "sha": OLD}):
            ev = P.evaluate(base_snap(myStamp=stamp, myCommentReview={"sha": HEAD, "at": "2026-11-22T10:00:00Z"}))
            self.assertEqual(ev["state"], "waiting-on-them", (stamp, ev))
            self.assertIn("stamp-comment", codes(ev))

    def test_comment_review_never_covers_a_stale_needs_work_stamp(self):
        # our old needs-work still blocks the author on the host: we owe a fresh stamp
        ev = P.evaluate(base_snap(myStamp={"value": "needs-work", "sha": OLD}, myCommentReview={"sha": HEAD}))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("stale-stamp", codes(ev))
        self.assertNotIn("stamp-comment", codes(ev))

    def test_comment_review_at_an_old_head_does_not(self):
        s = base_snap(myStamp=None, lastReviewedSha=OLD, myCommentReview={"sha": OLD})
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("no-stamp", codes(ev))
        self.assertIn("new-commits", codes(ev))

    def test_a_current_stamp_needs_no_comment_note(self):
        ev = P.evaluate(base_snap(myCommentReview={"sha": HEAD}))
        self.assertEqual(ev["state"], "waiting-on-them")
        self.assertNotIn("stamp-comment", codes(ev))

    def test_fingerprint_unchanged_without_a_comment_review(self):
        # the values 0295c8d2 (before #551) computed for this snapshot: recorded fingerprints stay valid
        self.assertEqual(P.fingerprint(base_snap()), "841c0e3b9c0a9183")
        self.assertEqual(P.fingerprint(base_snap(), tracked=True), "36b78122fbf32af4")
        boxed = [{"open": True, "text": "x"}]
        self.assertNotEqual(P.fingerprint(base_snap(tasks=boxed)),
                            P.fingerprint(base_snap(tasks=boxed, myReviewBodies=["x: y"])))
        self.assertNotEqual(P.fingerprint(base_snap()), P.fingerprint(base_snap(myCommentReview={"sha": HEAD})))

    def test_fingerprint_unchanged_where_the_new_fields_cannot_matter(self):
        # an approving review body with no open task, or a COMMENT review on an older commit, changes nothing
        self.assertEqual(P.fingerprint(base_snap(tasks=[], myReviewBodies=["LGTM"])),
                         P.fingerprint(base_snap(tasks=[])))
        self.assertEqual(P.fingerprint(base_snap(myCommentReview={"sha": OLD})), "841c0e3b9c0a9183")


class TestGithubCommentReview(StateCase):
    def snap(self, reviews):
        g = copy.deepcopy(GQL)
        pr = g["data"]["repository"]["pullRequest"]
        pr["reviews"]["nodes"] = reviews
        pr["reviewThreads"]["nodes"] = []
        pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "SUCCESS"
        binp = os.path.join(self.state, "bin")
        os.makedirs(binp, exist_ok=True)
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        write_exe(os.path.join(binp, "gh"), "\n".join([
            "#!/usr/bin/env bash", 'case "$*" in', '  *"api user"*) echo %s ;;' % ME,
            '  *"api graphql"*) cat "$FLEET_STATE/gql.json" ;;', '  *) exit 1 ;;', "esac", ""]))
        r = self.fleet("snapshot", "github", KEY, PATH=binp + os.pathsep + os.environ.get("PATH", ""))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def review(self, state, sha, at, body="", replies=None):
        r = {"state": state, "body": body, "author": {"login": ME}, "commit": {"oid": sha}, "submittedAt": at}
        if replies is not None:  # one inline comment per entry: True = a reply in an existing thread
            r["comments"] = {"nodes": [{"replyTo": {"id": "c0"} if x else None} for x in replies]}
        return r

    def test_an_inline_only_comment_review_is_our_stamp(self):
        # findings left as new inline threads with no summary body: a review pass
        s = self.snap([self.review("COMMENTED", HEAD, "2026-11-22T10:00:00Z", replies=[True, False])])
        self.assertEqual(s["myCommentReview"]["sha"], HEAD)
        s["tasks"] = []
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("stamp-comment", codes(ev))

    def test_a_replies_only_comment_review_is_no_stamp(self):
        s = self.snap([self.review("COMMENTED", HEAD, "2026-11-22T10:00:00Z", replies=[True, True])])
        self.assertNotIn("myCommentReview", s)
        s["tasks"] = []
        self.assertIn("no-stamp", codes(P.evaluate(s)))

    def test_the_query_asks_for_review_comment_threading(self):
        self.assertIn("comments(first:20){nodes{replyTo{id}}}", P.GQL)
        self.assertIn("comments(first:20){nodes{replyTo{id}}}", P.TRACKED_GQL)

    def test_origin_case_comment_review_at_head_is_our_stamp(self):
        s = self.snap([self.review("COMMENTED", HEAD, "2026-11-22T10:00:00Z", "looks fine, two nits inline")])
        self.assertIsNone(s["myStamp"])
        self.assertEqual(s["myCommentReview"]["sha"], HEAD)
        s["tasks"] = []
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("stamp-comment", codes(ev))

    def test_a_pending_review_body_answers_nothing(self):
        # our unsubmitted draft review is invisible to the author: it neither answers a task nor stamps
        s = self.snap([self.review("PENDING", HEAD, None, "%s: n/a" % TASK)])
        self.assertNotIn("myReviewBodies", s)
        s["tasks"] = [{"open": True, "text": TASK}]
        self.assertIn("open-task", codes(P.evaluate(s)))
        s = self.snap([self.review("COMMENTED", HEAD, "2026-11-22T10:00:00Z", "%s: n/a" % TASK)])  # control
        self.assertEqual(s["myReviewBodies"], ["%s: n/a" % TASK])
        s["tasks"] = [{"open": True, "text": TASK}]
        self.assertIn("task-answered", codes(P.evaluate(s)))

    def test_an_empty_comment_review_is_no_stamp(self):
        # GitHub makes a bodyless COMMENTED review for a lone inline reply: that is not a stamp
        s = self.snap([self.review("COMMENTED", HEAD, "2026-11-22T10:00:00Z")])
        self.assertNotIn("myCommentReview", s)
        s["tasks"] = []
        self.assertIn("no-stamp", codes(P.evaluate(s)))


class TestReviewerGoalText(unittest.TestCase):
    def test_goal_teaches_the_answer_shape_and_the_stamp_limits(self):
        text = json.dumps(P.goal_doc(KEY, "reviewer", "lane-x"))
        for want in ("--stamp --call", "--task <text or n>", "`docs updated: not needed`",
                     "a sentence that only mentions it", "quote of someone else", "unless an older request-changes stamp"):
            self.assertIn(want, text)
        self.assertNotIn("--task", json.dumps(P.goal_doc(KEY, "author", "lane-x")))


class TestPollerTasks(unittest.TestCase):
    """The poller's wake facts follow the same task rule: an answered or acked box raises no needs-work wake."""
    def facts(self, snap, role):
        import fleet_pr_poller as W
        return W.action_inputs(snap, P.evaluate(snap, role))[0]

    def test_answered_task_raises_no_wake_for_the_reviewer(self):
        import fleet_pr_poller as W
        task_fact = W.digest("task:" + TASK)
        self.assertIn(task_fact, self.facts(reviewer_snap(), "reviewer"))  # control
        self.assertNotIn(task_fact, self.facts(reviewer_snap("%s: n/a" % TASK), "reviewer"))
        acked = dict(reviewer_snap(), ackedTasks={TASK: True})
        self.assertNotIn(task_fact, self.facts(acked, "reviewer"))
        self.assertIn(task_fact, self.facts(author_snap("%s: will do" % TASK), "author"))


class TestAckCli(StateCase):
    def write(self, snap):
        path = os.path.join(self.state, "SNAP.json")
        with open(path, "w") as f:
            json.dump(snap, f)
        return path

    def loop(self, role="reviewer"):
        P.put_loop({"key": KEY, "as": role, "lane": "prl-widget-12", "state": "waiting-on-us", "next": "x"})

    def test_ack_task_by_text_and_index_updates_the_registry(self):
        self.loop()
        path = self.write(reviewer_snap(tasks=[{"open": True, "text": TASK}, {"open": True, "text": "tests added"}]))
        r = self.fleet("update", KEY, path, FLEET_ROLE="worker")
        self.assertIn("state=waiting-on-us", r.stdout, r.stderr)  # control
        r = self.fleet("ack", KEY, path, "--task", TASK, "--call", "Q5", FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK acked %s task %r, declined by human (Q5)" % (KEY, TASK), r.stdout)
        self.assertIn("state=waiting-on-us", r.stdout)  # the second box still open
        r = self.fleet("ack", KEY, path, "--task", "2", FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("state=waiting-on-them", r.stdout)
        e = P.load_registry()["loops"][KEY]
        self.assertEqual(e["ackedTasks"], {TASK: {"call": "Q5"}, "tests added": True})
        self.assertEqual(e["state"], "waiting-on-them")
        self.assertIn("task-acked", self.fleet("eval", path).stdout)

    def test_ack_stamp_pins_the_head_and_a_new_head_raises_it(self):
        self.loop()
        path = self.write(base_snap(myStamp=None, lastReviewedSha=None))
        r = self.fleet("ack", KEY, path, "--stamp", "--call", "Q6", FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK acked %s stamp at %s, declined by human (Q6)" % (KEY, HEAD[:12]), r.stdout)
        self.assertIn("state=waiting-on-them", r.stdout)
        self.assertEqual(P.load_registry()["loops"][KEY]["ackedStamp"], {"sha": HEAD, "call": "Q6"})
        s = base_snap(myStamp=None, lastReviewedSha=None)
        s["pr"]["headSha"] = OLD
        r = self.fleet("update", KEY, self.write(s), FLEET_ROLE="worker")
        self.assertIn("state=waiting-on-us", r.stdout, r.stderr)

    def test_unknown_task_fails_and_lists_the_tasks(self):
        self.loop()
        r = self.fleet("ack", KEY, self.write(reviewer_snap()), "--task", "nope")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no open task 'nope'", r.stderr)
        self.assertIn(TASK, r.stderr)

    def test_task_and_stamp_acks_are_refused_on_an_author_loop(self):
        self.loop("author")
        path = self.write(author_snap())
        for args in (["--task", TASK], ["--stamp"]):
            r = self.fleet("ack", KEY, path, *args)
            self.assertEqual(r.returncode, 2, (args, r.stdout))
            self.assertIn("reviewer loop", r.stderr)
        self.assertNotIn("ackedTasks", P.load_registry()["loops"][KEY])

    def test_ack_with_nothing_to_ack_fails(self):
        self.loop()
        r = self.fleet("ack", KEY, self.write(reviewer_snap()))
        self.assertEqual(r.returncode, 2)

    def test_thread_ack_still_works_alone(self):
        self.loop()
        r = self.fleet("ack", KEY, self.write(reviewer_snap()), "T1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("OK acked %s thread T1" % KEY, r.stdout)
        e = P.load_registry()["loops"][KEY]
        self.assertEqual(e["acked"], {"T1": "2026-11-20T11:00:00Z"})
        self.assertNotIn("ackedTasks", e)
        self.assertNotIn("OK updated", r.stdout)

    def test_task_number_follows_eval_and_rejects_odd_digits(self):
        self.loop()
        path = self.write(reviewer_snap(tasks=[{"open": True, "text": ""}, {"open": True, "text": TASK}]))
        r = self.fleet("ack", KEY, path, "--task", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("task %r" % TASK, r.stdout)
        r = self.fleet("ack", KEY, path, "--task", "1")  # a box with no text cannot be pinned
        self.assertEqual(r.returncode, 2)
        r = self.fleet("ack", KEY, path, "--task", "\u00b2")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_reviewer_lane_goal_names_task_and_stamp_acks(self):
        doc = json.dumps(P.goal_doc(KEY, "reviewer", "prl-widget-12"))
        self.assertIn("ack %s SNAP.json --task" % KEY, doc)
        self.assertIn("--stamp", doc)
        self.assertNotIn("--stamp", json.dumps(P.goal_doc(KEY, "author", "prl-widget-12")))


if __name__ == "__main__":
    unittest.main()
