"""Tests for PR loops (issue #115): lib/fleet_pr_loop.py (the waiting-on-us predicate, ownership, the registry, the
GitHub snapshot producer) and the WATCH wake of a loop lane (lib/fleet_watch.py).
Every positive check has a control that must differ. Every test uses a temp FLEET_STATE.
Run: python3 -m unittest test.test_pr_loop
"""
import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
import fleet_pr_loop as P  # noqa: E402

ME = "me-example"
HEAD = "c0ffee1234567890c0ffee1234567890c0ffee12"
OLD = "abad1dea00000000abad1dea00000000abad1dea"
FIX = "f1e2d3c4b5a6"


def base_snap(**kw):
    """An open PR by someone else, us as reviewer, our stamp current, every thread's last word ours: waiting-on-them."""
    s = {
        "pr": {"key": "acme/widget#12", "url": "https://example.invalid/acme/widget/pull/12", "state": "open",
               "author": "dev-example", "title": "Add the widget cache", "branch": "feature/cache",
               "reviewers": [ME, "other-example"], "build": "passing", "reviewState": "pending", "headSha": HEAD},
        "me": {"ids": [ME]},
        "threads": [{"id": "T1", "resolved": False, "comments": [
            {"author": "dev-example", "at": "2026-11-20T10:00:00Z", "body": "why a cache here?"},
            {"author": ME, "at": "2026-11-20T11:00:00Z", "body": "a cache keeps the lookups cheap"}]}],
        "tasks": [{"open": False, "text": "update docs"}],
        "lastReviewedSha": HEAD,
        "myStamp": {"value": "needs-work", "sha": HEAD},
    }
    for k, v in kw.items():
        s[k] = v
    return s


def codes(ev):
    return [r["code"] for r in ev["reasons"]]


class TestPredicate(unittest.TestCase):
    def test_control_all_quiet_is_waiting_on_them(self):
        ev = P.evaluate(base_snap())
        self.assertEqual(ev["as"], "reviewer")
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertEqual(ev["actions"], [])

    def test_fixed_in_sha_reply_to_our_blocking_thread(self):
        """Acceptance: a "fixed in <sha>" reply to our blocking comment -> waiting-on-us with ONE next action that
        re-reviews the head, verifies the fix and drafts stamp + resolve (a single DECIDE call)."""
        s = base_snap(lastReviewedSha=OLD, myStamp={"value": "needs-work", "sha": OLD})
        s["pr"]["headSha"] = HEAD
        s["threads"] = [{"id": "T7", "resolved": False, "comments": [
            {"id": "c1", "author": ME, "at": "2026-11-20T09:00:00Z", "body": "blocking: this leaks the handle"},
            {"id": "c2", "author": "dev-example", "at": "2026-11-21T09:00:00Z", "body": "fixed in %s" % FIX,
             "replyTo": "c1"}]}]
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("reply-to-us", codes(ev))
        self.assertIn("fix-claimed", codes(ev))
        self.assertIn("new-commits", codes(ev))
        self.assertEqual(len(ev["actions"]), 1, ev["actions"])  # one item -> one DECIDE call
        nxt = ev["next"]
        for word in ("re-review", HEAD[:12], FIX, "stamp", "resolve", "T7", "one DECIDE call"):
            self.assertIn(word, nxt)
        # control: the same thread with our word last waits on them
        s2 = copy.deepcopy(s)
        s2["threads"][0]["comments"].append({"author": ME, "at": "2026-11-22T09:00:00Z", "body": "thanks"})
        s2["lastReviewedSha"] = HEAD
        s2["myStamp"] = {"value": "approved", "sha": HEAD}
        self.assertEqual(P.evaluate(s2)["state"], "waiting-on-them")

    def test_tasks_closed_but_open_thread_with_their_last_word(self):
        """Acceptance: "are there todo items?" uses the predicate, never task checkboxes alone. As reviewer, a
        thread waits on us when it names us (issue #265)."""
        s = base_snap()
        s["threads"] = [{"id": "T2", "resolved": False, "comments": [
            {"author": "other-example", "at": "2026-11-20T10:00:00Z", "body": "@%s should this be async?" % ME}]}]
        s["tasks"] = [{"open": False}, {"open": False}]
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("thread-theirs", codes(ev))
        self.assertTrue(any("T2" in a for a in ev["actions"]))
        # control: resolving the thread leaves nothing waiting on us
        s["threads"][0]["resolved"] = True
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-them")

    def test_comments_ordered_by_time_not_array(self):
        s = base_snap()
        s["threads"] = [{"id": "T3", "resolved": False, "comments": [
            {"author": ME, "at": "2026-11-21T10:00:00Z", "body": "done, thanks"},
            {"author": "dev-example", "at": "2026-11-20T10:00:00Z", "body": "please look"}]}]
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-them")
        s["threads"][0]["comments"][0]["at"] = "2026-11-19T10:00:00Z"
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-us")

    def test_open_task(self):
        s = base_snap(tasks=[{"open": True, "text": "add a test"}])
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("open-task", codes(ev))

    def test_reviewer_never_stamped(self):
        s = base_snap(myStamp=None, lastReviewedSha=None)
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("no-stamp", codes(ev))
        self.assertIn("re-review", ev["next"])
        # a comment-only review (lastReviewedSha set, no stamp) is still unstamped
        s = base_snap(myStamp=None, lastReviewedSha=HEAD)
        self.assertIn("no-stamp", codes(P.evaluate(s)))

    def test_commits_since_last_review(self):
        s = base_snap(lastReviewedSha=OLD, myStamp={"value": "approved", "sha": HEAD})
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("new-commits", codes(ev))

    def test_author_failing_build_and_needs_work(self):
        s = base_snap(myStamp=None, lastReviewedSha=None)
        s["pr"]["author"] = ME
        s["pr"]["reviewers"] = ["other-example"]
        ev = P.evaluate(s)
        self.assertEqual(ev["as"], "author")
        self.assertEqual(ev["state"], "waiting-on-them", ev)  # stamp rules are reviewer-only
        s["pr"]["build"] = "failing"
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("build-failing", codes(ev))
        s["pr"]["build"] = "passing"
        s["pr"]["reviewState"] = "needs-work"
        ev = P.evaluate(s)
        self.assertIn("needs-work", codes(ev))
        self.assertEqual(ev["state"], "waiting-on-us")

    def test_merged_and_declined_are_done(self):
        for st in ("merged", "declined"):
            s = base_snap(tasks=[{"open": True}])
            s["pr"]["state"] = st
            ev = P.evaluate(s)
            self.assertEqual(ev["state"], "done", st)
            self.assertIn(st, codes(ev))

    def test_reasons_carry_code_and_text(self):
        ev = P.evaluate(base_snap(tasks=[{"open": True}]))
        for r in ev["reasons"]:
            self.assertTrue(r["code"] and r["text"], r)

    def test_states_are_exactly_three(self):
        self.assertEqual(set(P.STATES), {"waiting-on-us", "waiting-on-them", "done"})


class TestOwnership(unittest.TestCase):
    def bot_pr(self):
        s = base_snap(myStamp=None, lastReviewedSha=None)
        s["pr"].update({"author": "build-bot[bot]", "title": "PROJ-123: bump the parser", "branch": "bot/PROJ-123",
                        "reviewers": ["other-example"]})
        return s

    def test_bot_opened_pr_with_ticket_assigned_to_me_is_authored(self):
        """Acceptance: bot-opened PRs on our tickets count as authored."""
        s = self.bot_pr()
        s["ticket"] = {"id": "PROJ-123", "assignee": ME}
        self.assertEqual(P.ownership(s), "author")
        self.assertEqual(P.evaluate(s)["as"], "author")
        # control: the same PR on someone else's ticket is not ours
        s["ticket"] = {"id": "PROJ-123", "assignee": "other-example"}
        self.assertIsNone(P.ownership(s))

    def test_ticket_id_parsed_from_title_or_branch(self):
        s = self.bot_pr()
        s["ticket"] = {"assignee": [ME]}  # no id: parsed from the title
        self.assertEqual(P.ticket_id(s), "PROJ-123")
        self.assertEqual(P.ownership(s), "author")
        s = self.bot_pr()
        s["pr"]["title"] = "bump the parser"
        self.assertEqual(P.ticket_id(s), "PROJ-123")  # from the branch
        s["me"]["tickets"] = ["PROJ-123"]  # the producer knows our assigned tickets
        self.assertEqual(P.ownership(s), "author")
        s["me"]["tickets"] = ["PROJ-999"]
        self.assertIsNone(P.ownership(s))
        s = self.bot_pr()
        s["pr"]["title"], s["pr"]["branch"] = "fix the parser (#45)", "bot/parser"
        self.assertEqual(P.ticket_id(s), "#45")
        self.assertEqual(P.ticket_id(s, r"ZZ-\d+"), None)  # configurable regex

    def test_reviewer_when_listed(self):
        s = base_snap()
        self.assertEqual(P.ownership(s), "reviewer")
        s["pr"]["reviewers"] = ["other-example"]
        self.assertIsNone(P.ownership(s))
        ev = P.evaluate(s)
        self.assertEqual(ev["as"], None)
        self.assertIn("not-ours", codes(ev))

    def test_ids_match_case_insensitively(self):
        s = base_snap()
        s["pr"]["author"] = ME.upper()
        self.assertEqual(P.ownership(s), "author")


ALLOWED = ["acme/widget", "acme-one/widget", "acme-two/widget", "acme-two/open-thing"]


class StateCase(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="prloop-test-")
        self.saved = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ROLE", "FLEET_BIN", "FLEET_NAME")}
        os.environ["FLEET_STATE"] = self.state
        for k in ("FLEET_ROLE", "FLEET_BIN", "FLEET_NAME"):
            os.environ.pop(k, None)
        with open(os.path.join(self.state, "watch.json"), "w") as f:  # issue #354: loops act only on listed repos
            json.dump({"prSweep": {"hosts": [{"kind": "github"}], "repos": ALLOWED}}, f)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.state, ignore_errors=True)

    def env(self, **kw):
        e = dict(os.environ)
        for k in ("FLEET_ROLE", "FLEET_BIN", "FLEET_NAME", "FLEET_DECIDE", "FLEET_ROUTE", "FLEET_LEARN", "TMUX"):
            e.pop(k, None)
        e["FLEET_STATE"] = self.state
        e.update(kw)
        return e

    def fleet(self, *args, stdin=None, **kw):
        return subprocess.run([FLEET, "pr-loop"] + list(args), env=self.env(**kw), input=stdin, capture_output=True,
                              text=True, timeout=60)


BOT_FIXTURE = os.path.join(ROOT, "test", "fixtures", "pr-loop", "bot-conversation.json")


def conv_snap(*comments, tid="conversation", **thread):
    """Our open PR, every review thread quiet, plus one issue-level thread holding the given comments."""
    s = base_snap()
    s["pr"].update(author=ME, reviewers=["dev-example"])
    th = {"id": tid, "resolved": False, "comments": [
        dict({"id": "c%d" % i, "at": "2026-11-21T09:%02d:00Z" % i, "body": "x"}, **c) for i, c in enumerate(comments)]}
    th.update(thread)
    s["threads"].append(th)
    return s


class TestBotComments(unittest.TestCase):
    """Issue #256: a bot's issue-level comment (a deploy preview, a CI notice) is no reply waiting on us."""
    US = {"author": ME, "body": "ready for another look"}
    HUMAN = {"author": "dev-example", "body": "what about the eviction?"}
    BOT = {"author": "preview-host", "bot": True, "body": "Deploy preview ready"}

    def test_only_a_bot_after_us_waits_on_them(self):
        ev = P.evaluate(conv_snap(self.US, self.BOT))
        self.assertEqual((ev["as"], ev["state"]), ("author", "waiting-on-them"), ev)

    def test_control_a_human_after_us_still_waits_on_us(self):
        ev = P.evaluate(conv_snap(self.US, self.HUMAN))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("reply-to-us", codes(ev))
        self.assertEqual(ev["next"], "reply on thread conversation: draft the reply and the resolve (one DECIDE call)")

    def test_a_human_question_then_a_bot_still_waits_on_us(self):
        """The bot is filtered out, not taken as the last word: the human's question under it still waits."""
        ev = P.evaluate(conv_snap(self.US, self.HUMAN, self.BOT))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("dev-example replied", ev["reasons"][0]["text"])

    def test_every_bot_signal(self):
        for bot in ({"author": "preview-host[bot]"}, {"author": "Preview-Host[BOT]"},
                    {"author": "preview-host", "authorType": "Bot"},
                    {"author": "project_42_bot_3f9a1c"}, {"author": "group_7_bot"}):
            with self.subTest(bot=bot):
                self.assertEqual(P.evaluate(conv_snap(self.US, dict(bot, body="notice")))["state"], "waiting-on-them")
        # control: logins that only look botty are people
        for who in ("robot-example", "bot-example", "project_bot_example", "abbott"):
            with self.subTest(who=who):
                self.assertEqual(P.evaluate(conv_snap(self.US, {"author": who}))["state"], "waiting-on-us")

    def test_general_thread_from_a_bot_alone_is_quiet(self):
        """Bitbucket and other hosts mark an issue-level thread general: true instead of id conversation."""
        ev = P.evaluate(conv_snap(self.BOT, tid="501", general=True))
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        ev = P.evaluate(conv_snap(self.HUMAN, tid="501", general=True))  # control
        self.assertEqual(ev["state"], "waiting-on-us", ev)

    def test_a_review_bots_inline_finding_still_counts(self):
        """Review threads keep every author: a review bot's open finding on a line waits on us, as before."""
        for bot in ({"author": "review-bot-example", "bot": True}, {"author": "review-bot-example[bot]"}):
            with self.subTest(bot=bot):
                ev = P.evaluate(conv_snap(dict(bot, body="possible null dereference here"), tid="PRRT_9"))
                self.assertEqual(ev["state"], "waiting-on-us", ev)
                self.assertIn("thread-theirs", codes(ev))
        # issue #265: the same bot finding on a PR we only review is the author's to answer: a note, no action
        s = conv_snap({"author": "review-bot-example", "bot": True, "body": "null deref"}, tid="PRRT_9")
        s["pr"].update(author="dev-example", reviewers=[ME])
        ev = P.evaluate(s)
        self.assertEqual((ev["state"], ev["actions"]), ("waiting-on-them", []), ev)
        self.assertIn("thread-others", codes(ev))


def rev_snap(*comments, tid="PRRT_5"):
    """Someone else's PR, us as reviewer with a current stamp, plus one open review thread holding the comments."""
    s = base_snap()
    s["threads"].append({"id": tid, "resolved": False, "comments": [
        dict({"id": "r%d" % i, "at": "2026-11-22T09:%02d:00Z" % i, "body": "x"}, **c) for i, c in enumerate(comments)]})
    return s


class TestReviewerThreads(unittest.TestCase):
    """Issue #265: as reviewer, only a thread we joined or one that names us waits on us. A review bot's finding
    on someone else's PR, or a thread between other people, is the author's: a note, never an action."""
    BOT = {"author": "review-bot-example[bot]", "body": "possible null dereference"}
    OTHER = {"author": "other-example", "body": "should this be async?"}
    AUTHOR = {"author": "dev-example", "body": "good point, will change"}

    def test_review_bot_finding_on_their_pr_is_a_note(self):
        ev = P.evaluate(rev_snap(self.BOT))
        self.assertEqual((ev["as"], ev["state"], ev["actions"]), ("reviewer", "waiting-on-them", []), ev)
        self.assertIn("thread-others", codes(ev))
        self.assertNotIn("thread-theirs", codes(ev))

    def test_thread_between_other_people_is_a_note(self):
        ev = P.evaluate(rev_snap(self.OTHER, self.AUTHOR))
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("thread-others", codes(ev))

    def test_control_a_mention_of_us_still_waits(self):
        for body in ("@%s can you check this?" % ME, "cc @%s" % ME.upper()):
            with self.subTest(body=body):
                ev = P.evaluate(rev_snap(dict(self.OTHER, body=body)))
                self.assertEqual(ev["state"], "waiting-on-us", ev)
                self.assertIn("thread-theirs", codes(ev))
                self.assertTrue(any("PRRT_5" in a for a in ev["actions"]), ev["actions"])
        # a login that only starts with ours is someone else
        self.assertEqual(P.evaluate(rev_snap(dict(self.OTHER, body="@%s-bot hi" % ME)))["state"], "waiting-on-them")

    def test_control_a_thread_we_joined_still_waits(self):
        ev = P.evaluate(rev_snap(self.BOT, {"author": ME, "body": "agreed, please fix"}, self.AUTHOR))
        self.assertEqual(ev["state"], "waiting-on-us", ev)
        self.assertIn("reply-to-us", codes(ev))

    def test_control_author_role_unchanged(self):
        s = rev_snap(self.BOT)
        s["pr"].update(author=ME, reviewers=["dev-example"])
        ev = P.evaluate(s)
        self.assertEqual((ev["as"], ev["state"]), ("author", "waiting-on-us"), ev)
        self.assertIn("thread-theirs", codes(ev))

    def test_acked_thread_is_quiet_until_a_new_comment(self):
        s = rev_snap(dict(self.OTHER, body="@%s thoughts?" % ME))
        s["acked"] = {"PRRT_5": "r0"}
        ev = P.evaluate(s)
        self.assertEqual(ev["state"], "waiting-on-them", ev)
        self.assertIn("thread-acked", codes(ev))
        # a newer comment voids the ack
        s["threads"][-1]["comments"].append({"id": "r9", "author": "other-example", "at": "2026-11-23T09:00:00Z",
                                             "body": "@%s ping" % ME})
        self.assertEqual(P.evaluate(s)["state"], "waiting-on-us")
        # an ack also quiets an author-role thread (the human said post nothing on it)
        a = rev_snap(self.BOT)
        a["pr"].update(author=ME, reviewers=["dev-example"])
        a["acked"] = {"PRRT_5": "r0"}
        self.assertEqual(P.evaluate(a)["state"], "waiting-on-them")


class TestAckCli(StateCase):
    """Issue #265: `fleet pr-loop ack` records threads in the registry; eval, update and sweep read them."""

    def test_ack_then_eval_and_update_read_it(self):
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "x"})
        snap = rev_snap({"author": "other-example", "body": "@%s thoughts?" % ME})
        path = os.path.join(self.state, "SNAP.json")
        with open(path, "w") as f:
            json.dump(snap, f)
        r = self.fleet("eval", path)
        self.assertIn("state=waiting-on-us", r.stdout)  # control: before the ack
        r = self.fleet("ack", "acme/widget#12", path, "PRRT_5", FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PRRT_5", r.stdout)
        self.assertEqual(P.load_registry()["loops"]["acme/widget#12"]["acked"], {"PRRT_5": "r0"})
        r = self.fleet("eval", path)
        self.assertIn("state=waiting-on-them", r.stdout, r.stdout)
        self.assertIn("thread-acked", r.stdout)
        r = self.fleet("update", "acme/widget#12", path, FLEET_ROLE="worker")
        self.assertIn("state=waiting-on-them", r.stdout, r.stdout + r.stderr)
        self.assertEqual(P.load_registry()["loops"]["acme/widget#12"]["state"], "waiting-on-them")

    def test_ack_with_call_records_a_human_decline(self):  # issue #276
        P.put_loop({"key": "acme/widget#12", "as": "author", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "x"})
        snap = rev_snap({"author": "review-bot[bot]", "body": "nit: rename this"})
        snap["pr"].update(author=ME, reviewers=["dev-example"])
        path = os.path.join(self.state, "SNAP.json")
        with open(path, "w") as f:
            json.dump(snap, f)
        self.assertIn("state=waiting-on-us", self.fleet("eval", path).stdout)  # control: the bot thread is pending
        r = self.fleet("ack", "acme/widget#12", path, "PRRT_5", "--call", "Q7", FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("declined by human (Q7)", r.stdout)
        self.assertEqual(P.load_registry()["loops"]["acme/widget#12"]["acked"], {"PRRT_5": {"at": "r0", "call": "Q7"}})
        r = self.fleet("eval", path)
        self.assertIn("state=waiting-on-them", r.stdout, r.stdout)
        self.assertIn("declined by human (Q7)", r.stdout)
        # a new comment raises it again
        snap["threads"][-1]["comments"].append({"id": "r9", "author": "review-bot[bot]", "at": "2026-11-23T09:00:00Z",
                                                "body": "still open"})
        with open(path, "w") as f:
            json.dump(snap, f)
        self.assertIn("state=waiting-on-us", self.fleet("eval", path).stdout)

    def test_ack_refuses_an_unknown_thread_or_loop(self):
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "x"})
        path = os.path.join(self.state, "SNAP.json")
        with open(path, "w") as f:
            json.dump(rev_snap(self.__class__.OTHER), f)
        r = self.fleet("ack", "acme/widget#12", path, "PRRT_nope")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PRRT_nope", r.stderr)
        r = self.fleet("ack", "acme/widget#99", path, "PRRT_5")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("acked", P.load_registry()["loops"]["acme/widget#12"])

    OTHER = {"author": "other-example", "body": "hi"}


class TestRegistryAndCli(StateCase):
    def test_eval_cli_text_and_json(self):
        r = self.fleet("eval", "-", stdin=json.dumps(base_snap(tasks=[{"open": True}])))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("waiting-on-us", r.stdout)
        self.assertIn("open-task", r.stdout)
        self.assertIn("next:", r.stdout)
        r = self.fleet("eval", "--json", "-", stdin=json.dumps(base_snap()))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["state"], "waiting-on-them")

    def test_eval_cli_bot_conversation_fixture(self):
        """Issue #256 acceptance: the only open conversation item is a deploy-preview bot's notice."""
        r = self.fleet("eval", BOT_FIXTURE)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("acme/widget#31 as=author state=waiting-on-them", r.stdout)
        self.assertNotIn("conversation", r.stdout)
        # control: the same notice from a person waits on us
        with open(BOT_FIXTURE) as f:
            s = json.load(f)
        c = s["threads"][1]["comments"][1]
        c.pop("bot")
        c["author"] = "dev-example"
        r = self.fleet("eval", "-", stdin=json.dumps(s))
        self.assertIn("state=waiting-on-us", r.stdout)
        self.assertIn("reply on thread conversation", r.stdout)

    def two_line_jsonl(self):
        a = base_snap(tasks=[{"open": True, "text": "fix the docs"}])
        b = base_snap()
        b["pr"]["key"] = "acme/widget#13"
        return json.dumps(a) + "\n" + json.dumps(b) + "\n"

    def test_eval_reads_the_jsonl_a_sweep_reads(self):
        """eval [FILE|-] takes the same JSONL as sweep: one block per snapshot, exit 0."""
        r = self.fleet("eval", "-", stdin=self.two_line_jsonl())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("acme/widget#12 as=reviewer state=waiting-on-us", r.stdout)
        self.assertIn("acme/widget#13 as=reviewer state=waiting-on-them", r.stdout)
        r = self.fleet("eval", "--json", "-", stdin=self.two_line_jsonl())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e["state"] for e in json.loads(r.stdout)], ["waiting-on-us", "waiting-on-them"])
        # control: one snapshot still gives one object, and bad JSON is exit 2
        r = self.fleet("eval", "--json", "-", stdin=json.dumps(base_snap()))
        self.assertIsInstance(json.loads(r.stdout), dict)
        self.assertEqual(self.fleet("eval", "-", stdin="{nope").returncode, 2)

    def test_update_picks_its_key_from_jsonl(self):
        P.put_loop({"key": "acme/widget#13", "as": "reviewer", "lane": "prl-widget-13", "state": "waiting-on-us",
                    "next": "x"})
        r = self.fleet("update", "acme/widget#13", "-", stdin=self.two_line_jsonl())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(P.load_registry()["loops"]["acme/widget#13"]["state"], "waiting-on-them")
        # control: a key no snapshot names is refused
        P.put_loop({"key": "acme/widget#14", "as": "reviewer", "lane": "prl-widget-14", "state": "waiting-on-us",
                    "next": "x"})
        self.assertNotEqual(self.fleet("update", "acme/widget#14", "-", stdin=self.two_line_jsonl()).returncode, 0)

    def test_start_derives_as_from_a_snapshot(self):
        """With --as absent, start derives the role from the snapshot (a bot PR on our ticket -> author)."""
        fake = os.path.join(ROOT, "test", "fixtures", "pr-loop", "fakefleet")
        s = base_snap(myStamp=None, lastReviewedSha=None)
        s["pr"].update({"author": "build-bot[bot]", "title": "PROJ-123: bump", "reviewers": []})
        s["ticket"] = {"id": "PROJ-123", "assignee": [ME]}
        r = self.fleet("start", "acme/widget#12", "-", stdin=json.dumps(s), FLEET_BIN=fake)
        self.assertEqual(r.returncode, 0, r.stderr)
        e = P.load_registry()["loops"]["acme/widget#12"]
        self.assertEqual((e["as"], e["lane"], e["state"]), ("author", "prl-widget-12", "waiting-on-us"))
        # controls: no --as and no snapshot is refused; a PR that is not ours is refused and launches nothing
        r = self.fleet("start", "acme/widget#20", FLEET_BIN=fake)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--as", r.stderr)
        s["ticket"] = {"id": "PROJ-123", "assignee": ["other-example"]}
        s["pr"]["key"] = "acme/widget#21"
        r = self.fleet("start", "acme/widget#21", "-", stdin=json.dumps(s), FLEET_BIN=fake)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not ours", r.stderr)
        self.assertNotIn("acme/widget#21", P.load_registry()["loops"])

    def test_registry_path_and_atomic_update(self):
        self.assertEqual(P.registry_path(), os.path.join(self.state, "pr-loops.json"))
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "x"})
        d = json.load(open(P.registry_path()))
        self.assertEqual(d["loops"]["acme/widget#12"]["lane"], "prl-widget-12")
        self.assertEqual([f for f in os.listdir(self.state) if f.startswith(".pr-loops")], [])  # no tmp left over

    def test_update_records_state(self):
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "x"})
        r = self.fleet("update", "acme/widget#12", "-", stdin=json.dumps(base_snap()), FLEET_ROLE="worker")
        self.assertEqual(r.returncode, 0, r.stderr)
        e = P.load_registry()["loops"]["acme/widget#12"]
        self.assertEqual(e["state"], "waiting-on-them")
        self.assertTrue(e["updated"])
        self.assertEqual(e["headSha"], HEAD)
        # control: an unknown key is refused
        r = self.fleet("update", "acme/widget#99", "-", stdin=json.dumps(base_snap()))
        self.assertNotEqual(r.returncode, 0)

    def test_concurrent_updates_lose_nothing(self):
        n = 12
        for i in range(n):
            P.put_loop({"key": "acme/widget#%d" % i, "as": "reviewer", "lane": "prl-widget-%d" % i,
                        "state": "waiting-on-us", "next": "x"})
        procs = []
        for i in range(n):
            s = base_snap()
            s["pr"]["key"] = "acme/widget#%d" % i
            procs.append(subprocess.Popen([FLEET, "pr-loop", "update", "acme/widget#%d" % i, "-"], env=self.env(),
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          text=True))
            procs[-1].stdin.write(json.dumps(s))
            procs[-1].stdin.close()
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0, p.stderr.read())
        loops = P.load_registry()["loops"]
        self.assertEqual(sorted(e["state"] for e in loops.values()), ["waiting-on-them"] * n)

    def test_lane_names(self):
        self.assertEqual(P.lane_for("acme/widget#12"), "prl-widget-12")
        self.assertEqual(P.lane_for("Acme/My.Widget_x#7"), "prl-my-widget-x-7")
        with self.assertRaises(ValueError):
            P.parse_key("widget12")

    def test_lane_waiting_for_park_guard(self):
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "x"})
        self.assertEqual(P.lane_waiting("prl-widget-12"), "acme/widget#12")
        self.assertIsNone(P.lane_waiting("someone-else"))
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-them",
                    "next": "x"})
        self.assertIsNone(P.lane_waiting("prl-widget-12"))

    def test_ls(self):
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-us",
                    "next": "re-review abc", "updated": "2026-11-30T00:00:00Z"})
        r = self.fleet("ls")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = [ln for ln in r.stdout.splitlines() if "acme/widget#12" in ln][0]
        for part in ("reviewer", "prl-widget-12", "waiting-on-us", "re-review abc", "2026-11-30T00:00:00Z"):
            self.assertIn(part, line)
        js = json.loads(self.fleet("ls", "--json").stdout)
        self.assertEqual(js[0]["key"], "acme/widget#12")

    def test_goal_never_achieved_while_waiting(self):
        g = P.goal_doc("acme/widget#12", "reviewer", "prl-widget-12", "https://example.invalid/acme/widget/pull/12")
        gate_ids = list(g["gates"])
        self.assertTrue(any("done" in k for k in gate_ids), gate_ids)
        text = json.dumps(g)
        for word in ("fleet pr-loop eval", "fleet pr-loop update", "decision_open", "waiting-on-us", "pr-loop wake"):
            self.assertIn(word, text)
        self.assertIn("never", " ".join(g["mustNot"]).lower())

    def test_reviewer_bot_thread_replies_are_one_call_per_pr(self):
        """A reviewer loop puts every review-bot thread reply in ONE call per PR: a table of the threads with a rec
        each and an `a: take every rec` option. An author loop keeps one call per post."""
        rev = json.dumps(P.goal_doc("acme/widget#12", "reviewer", "prl-widget-12"))
        for word in ("ONE DECIDE call per PR", "table", "take every rec", "fleet pr-loop ack"):
            self.assertIn(word, rev)
        self.assertNotIn("never batch several posts into one DECIDE call,", rev)
        auth = json.dumps(P.goal_doc("acme/widget#12", "author", "prl-widget-12"))
        self.assertNotIn("take every rec", auth)  # control
        self.assertIn("never batch several posts into one DECIDE call", auth)


def write_exe(path, text):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


GQL = {"data": {"repository": {"pullRequest": {
    "url": "https://github.com/acme/widget/pull/12", "state": "OPEN", "merged": False,
    "title": "PROJ-123 add the cache", "body": "- [x] code\n- [ ] docs\n", "headRefName": "feature/cache",
    "headRefOid": HEAD, "author": {"login": "dev-example"},
    "reviewRequests": {"nodes": [{"requestedReviewer": {"login": "other-example"}}]},
    "reviews": {"nodes": [
        {"state": "COMMENTED", "author": {"login": ME}, "commit": {"oid": OLD}, "submittedAt": "2026-11-20T09:00:00Z"},
        {"state": "CHANGES_REQUESTED", "author": {"login": ME}, "commit": {"oid": OLD},
         "submittedAt": "2026-11-20T09:01:00Z"},
        {"state": "APPROVED", "author": {"login": "other-example"}, "commit": {"oid": HEAD},
         "submittedAt": "2026-11-21T09:00:00Z"}]},
    "reviewThreads": {"nodes": [
        {"id": "PRRT_1", "isResolved": False, "comments": {"nodes": [
            {"databaseId": 11, "author": {"login": ME}, "createdAt": "2026-11-20T09:00:00Z", "body": "blocking",
             "replyTo": None},
            {"databaseId": 12, "author": {"login": "dev-example"}, "createdAt": "2026-11-21T08:00:00Z",
             "body": "fixed in %s" % FIX, "replyTo": {"databaseId": 11}}]}},
        {"id": "PRRT_2", "isResolved": True, "comments": {"nodes": [
            {"databaseId": 13, "author": {"login": "dev-example"}, "createdAt": "2026-11-20T09:00:00Z",
             "body": "note", "replyTo": None}]}}]},
    "comments": {"nodes": []},
    "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": {"state": "FAILURE"}}}]}}}}}


class TestGithubProducer(StateCase):
    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.state, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(GQL, f)
        write_exe(os.path.join(self.bin, "gh"), "\n".join([
            "#!/usr/bin/env bash",
            'printf "%s\\n" "$*" >> "$FLEET_STATE/gh.log"',
            'case "$*" in',
            '  *"api user"*) echo %s ;;' % ME,
            '  *"api graphql"*) cat "$FLEET_STATE/gql.json" ;;',
            '  *) echo "unexpected gh call: $*" >&2; exit 1 ;;',
            "esac", ""]))

    def test_snapshot_github_maps_the_schema(self):
        path = self.bin + os.pathsep + os.environ.get("PATH", "")
        r = self.fleet("snapshot", "github", "acme/widget#12", PATH=path)
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(r.stdout)
        self.assertEqual(s["pr"]["key"], "acme/widget#12")
        self.assertEqual(s["pr"]["state"], "open")
        self.assertEqual(s["pr"]["build"], "failing")
        self.assertEqual(s["pr"]["headSha"], HEAD)
        self.assertEqual(s["pr"]["branch"], "feature/cache")
        self.assertEqual(s["pr"]["reviewState"], "needs-work")
        self.assertIn(ME, s["pr"]["reviewers"])  # reviewed counts as a reviewer even with no open request
        self.assertIn("other-example", s["pr"]["reviewers"])
        self.assertEqual(s["me"]["ids"], [ME])
        self.assertEqual(s["myStamp"], {"value": "needs-work", "sha": OLD})
        self.assertEqual(s["lastReviewedSha"], OLD)
        self.assertEqual([t["open"] for t in s["tasks"]], [False, True])
        self.assertEqual([t["resolved"] for t in s["threads"]], [False, True])
        self.assertEqual(s["threads"][0]["comments"][1]["replyTo"], "11")
        ev = P.evaluate(s)
        self.assertEqual(ev["as"], "reviewer")
        self.assertEqual(ev["state"], "waiting-on-us")
        self.assertIn("fix-claimed", codes(ev))
        # control: --me overrides the gh user lookup
        r = self.fleet("snapshot", "github", "acme/widget#12", "--me", "dev-example", PATH=path)
        self.assertEqual(json.loads(r.stdout)["me"]["ids"], ["dev-example"])

    def test_snapshot_github_flags_bot_authors(self):
        """GraphQL gives a GitHub App's account as a bare slug; __typename Bot is the signal (issue #256)."""
        g = copy.deepcopy(GQL)
        pr = g["data"]["repository"]["pullRequest"]
        pr["reviewThreads"]["nodes"] = []
        pr["comments"]["nodes"] = [
            {"databaseId": 21, "author": {"__typename": "User", "login": ME}, "createdAt": "2026-11-21T09:00:00Z",
             "body": "ready for another look"},
            {"databaseId": 22, "author": {"__typename": "Bot", "login": "preview-host"},
             "createdAt": "2026-11-21T09:05:00Z", "body": "Deploy preview ready"}]
        pr["reviews"]["nodes"] = []
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        path = self.bin + os.pathsep + os.environ.get("PATH", "")
        r = self.fleet("snapshot", "github", "acme/widget#12", "--me", "dev-example", PATH=path)
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(r.stdout)
        conv = [t for t in s["threads"] if t["id"] == "conversation"]
        self.assertEqual(conv, [], "we never spoke there as dev-example: no conversation thread")
        r = self.fleet("snapshot", "github", "acme/widget#12", "--me", ME, PATH=path)
        s = json.loads(r.stdout)
        conv = [t for t in s["threads"] if t["id"] == "conversation"][0]["comments"]
        self.assertEqual([c.get("bot") for c in conv], [None, True])
        self.assertEqual(conv[1]["author"], "preview-host")
        s["pr"]["author"] = ME
        ev = P.evaluate(s)  # the fixture's failing build and open task still wait; the bot's notice does not
        self.assertFalse([r for r in ev["reasons"] if "conversation" in r["text"]], ev)
        # control: the same comment from a User waits on us
        pr["comments"]["nodes"][1]["author"]["__typename"] = "User"
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        s = json.loads(self.fleet("snapshot", "github", "acme/widget#12", "--me", ME, PATH=path).stdout)
        s["pr"]["author"] = ME
        self.assertIn("reply-to-us", codes(P.evaluate(s)))
        with open(os.path.join(self.state, "gh.log")) as f:
            self.assertIn("author{__typename login} createdAt body}", f.read())

    def test_snapshot_merged(self):
        g = copy.deepcopy(GQL)
        g["data"]["repository"]["pullRequest"].update({"state": "MERGED", "merged": True})
        with open(os.path.join(self.state, "gql.json"), "w") as f:
            json.dump(g, f)
        r = self.fleet("snapshot", "github", "acme/widget#12", "--me", ME,
                       PATH=self.bin + os.pathsep + os.environ.get("PATH", ""))
        self.assertEqual(json.loads(r.stdout)["pr"]["state"], "merged")


OWNER_STUB = r'''#!/usr/bin/env python3
# A fake gh for two accounts (issue #258): it answers a repo only for a token that can read that repo's owner.
# Logins differ from owners, so passing the owner as the account cannot pass. No network, ever.
import json, os, sys
S = os.environ["FLEET_STATE"]
c = json.load(open(os.path.join(S, "stub.json")))
a = sys.argv[1:]
env_tok = os.environ.get("GH_TOKEN")
tok = env_tok or c["active"]
with open(os.path.join(S, "gh.log"), "a") as f:
    f.write(json.dumps({"tok": tok, "env": bool(env_tok), "argv": a}) + "\n")
login = c["logins"][tok]

def can(repo):
    return repo in c["public"] or repo.split("/")[0] in c["access"].get(tok, [])

def die(msg):
    sys.stderr.write(msg + "\n")
    sys.exit(1)

def not_found():
    die("gh: Not Found (HTTP 404)")

def gql_denied(repo):
    if c.get("style") == "404":
        not_found()
    die("GraphQL: Could not resolve to a Repository with the name '%s'. (repository)" % repo)

if a[:3] == ["auth", "token", "--user"]:
    t = c["tokens"].get(a[3])
    if not t:
        die("no oauth token found for github.com account " + a[3])
    print(t)
elif a[:2] == ["api", "user"]:
    print(login)
elif a[:1] == ["api"] and "search/issues" in a:  # the PRs this account authored, in repos it can read
    items = [{"repository_url": "https://api.example.invalid/repos/" + k.split("#")[0], "number": int(k.split("#")[1])}
             for k, p in sorted(c["prs"].items()) if p["author"]["login"] == login and can(k.split("#")[0])
             and "author:@me" in " ".join(a)]
    print(json.dumps({"items": items}))
elif a[:2] == ["api", "graphql"] and any(x.startswith("query=") and "search(" in x for x in a):
    # issue #281: the sweep's one search request per account; only `author:LOGIN` finds anything here
    data = {}
    for i, x in enumerate(a):
        if x == "-f" and i + 1 < len(a) and x != a[-1] and a[i + 1][:1] == "q" and not a[i + 1].startswith("query="):
            k, v = a[i + 1].split("=", 1)
            who = v.rsplit(":", 1)[1] if "author:" in v else None
            data[k] = {"nodes": [{"number": int(key.split("#")[1]), "repository": {"nameWithOwner": key.split("#")[0]},
                                  "updatedAt": "2026-11-30T00:00:00Z", "headRefOid": p["headRefOid"]}
                                 for key, p in sorted(c["prs"].items())
                                 if who and p["author"]["login"] == who and can(key.split("#")[0])]}
    print(json.dumps({"data": data}))
elif a[:2] == ["api", "graphql"]:
    f = {}
    for i, x in enumerate(a):
        if x in ("-f", "-F") and i + 1 < len(a) and "=" in a[i + 1]:
            k, v = a[i + 1].split("=", 1)
            f[k] = v
    repo = "%s/%s" % (f.get("owner") or f.get("o"), f.get("name") or f.get("r"))
    if not can(repo):
        gql_denied(repo)
    pr = c["prs"].get("%s#%s" % (repo, f.get("n")))
    print(json.dumps({"data": {"viewer": {"login": login}, "repository": {"pullRequest": pr}}}))
elif a[:1] == ["api"] and len(a) > 1 and a[1].startswith("repos/"):
    p = a[1].split("/")
    repo = p[1] + "/" + p[2]
    if not can(repo):
        not_found()
    iss = c["issues"].get("%s#%s" % (repo, p[4]))
    if iss is None:
        not_found()
    print(json.dumps(iss))
elif a[:2] == ["pr", "view"]:
    repo = a[a.index("-R") + 1]
    if not can(repo):
        gql_denied(repo)
    print(json.dumps({"headRefOid": "%s" % c["prs"]["%s#%s" % (repo, a[2])]["headRefOid"], "state": "OPEN",
                      "reviewDecision": "", "updatedAt": "2026-11-30T00:00:00Z"}))
else:
    die("unexpected gh call: %s" % " ".join(a))
'''


def owner_pr(author, title="Add the widget cache", reviewers=()):
    p = copy.deepcopy(GQL["data"]["repository"]["pullRequest"])
    p.update({"author": {"login": author}, "title": title, "headRefName": "feature/cache",
              "reviewRequests": {"nodes": [{"requestedReviewer": {"login": r}} for r in reviewers]},
              "reviews": {"nodes": []}, "reviewThreads": {"nodes": []}})
    return p


class TestPerOwnerAccounts(StateCase):
    """Issue #258: two gh accounts, each owning its own repos. Every GitHub read for a PR runs as the account the
    prSweep mapping names for the repo's owner, and `me` comes from that same mapping, with no manual GH_TOKEN."""
    TOKENS = {"acme-one-dev": "tok-one", "acme-two-dev": "tok-two"}

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.state, "bin")
        os.makedirs(self.bin)
        write_exe(os.path.join(self.bin, "gh"), OWNER_STUB)
        self.stub = {
            "tokens": self.TOKENS, "active": "tok-one",
            "logins": {"tok-one": "acme-one-dev", "tok-two": "acme-two-dev"},
            "access": {"tok-one": ["acme-one"], "tok-two": ["acme-two"]},
            "public": ["acme-two/open-thing"], "style": "resolve",
            "prs": {"acme-one/widget#1": owner_pr("dev-example", reviewers=["acme-one-dev"]),
                    "acme-two/widget#7": owner_pr("acme-two-dev"),
                    "acme-two/widget#8": owner_pr("bot-example", title="#5 bump the cache"),
                    "acme-two/open-thing#3": owner_pr("acme-two-dev"),
                    "acme-one/widget#2": owner_pr("acme-two-dev")},
            "issues": {"acme-two/widget#5": {"number": 5, "assignees": [{"login": "acme-two-dev"}]}},
        }
        self.write_stub()
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"prSweep": {"hosts": [
                {"kind": "github", "name": "gh", "account": "acme-one-dev", "owners": ["acme-one"]},
                {"kind": "github", "name": "gh-2", "account": "acme-two-dev", "owners": ["acme-two"]}],
                "repos": ALLOWED}}, f)
        self.path = os.pathsep.join([self.bin, os.path.dirname(sys.executable), "/usr/bin", "/bin"])

    def write_stub(self):
        with open(os.path.join(self.state, "stub.json"), "w") as f:
            json.dump(self.stub, f)

    def env(self, **kw):
        e = super().env(**kw)
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "GH_OWNER", "GH_HOST", "GH_REPO", "GH_ENTERPRISE_TOKEN",
                  "FLEET_GH_BIN"):
            if k not in kw:
                e.pop(k, None)
        e.setdefault("PATH", self.path)
        if "PATH" not in kw:
            e["PATH"] = self.path
        return e

    def snap(self, key, *extra, **kw):
        return self.fleet("snapshot", "github", key, *extra, **kw)

    def calls(self):
        with open(os.path.join(self.state, "gh.log")) as f:
            return [json.loads(x) for x in f]

    def test_second_owner_private_repo_snapshot_runs_as_its_account(self):
        for style, needle in (("resolve", "Could not resolve to a Repository"), ("404", "HTTP 404")):
            with self.subTest(style=style):
                self.stub["style"] = style
                self.write_stub()
                r = self.snap("acme-two/widget#7")
                self.assertEqual(r.returncode, 0, "%s: %s" % (style, r.stderr))
                self.assertNotIn(needle, r.stderr)
                s = json.loads(r.stdout)
                self.assertEqual(s["pr"]["key"], "acme-two/widget#7")
                self.assertIn("acme-two-dev", s["me"]["ids"])
                self.assertEqual(P.evaluate(s)["as"], "author", style)
                # every read of an acme-two repo carried the acme-two token, none ran as the active account
                reads = [c for c in self.calls() if c["argv"][:2] != ["auth", "token"]]
                self.assertTrue(reads)
                self.assertEqual({c["tok"] for c in reads}, {"tok-two"})

    def test_control_first_owner_still_passes(self):
        r = self.snap("acme-one/widget#1")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(r.stdout)
        self.assertEqual(P.evaluate(s)["as"], "reviewer")
        self.assertEqual({c["tok"] for c in self.calls() if c["argv"][:2] != ["auth", "token"]}, {"tok-one"})
        # and with no mapping at all, gh's own account still reads it (the pre-#258 behaviour)
        os.remove(os.path.join(self.state, "watch.json"))
        r = self.snap("acme-one/widget#1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["me"]["ids"], ["acme-one-dev"])
        # control that must differ: no mapping, the private acme-two repo is unreadable again
        r = self.snap("acme-two/widget#7")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Could not resolve to a Repository", r.stderr)

    def test_second_account_authored_pr_reads_as_ours(self):
        """A public acme-two repo: gh's active account can read it, so main snapshots it, but as the wrong `me`."""
        r = self.snap("acme-two/open-thing#3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(P.evaluate(json.loads(r.stdout))["as"], "author")
        # either mapped account counts as us, even on the other owner's repo
        r = self.snap("acme-one/widget#2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(P.evaluate(json.loads(r.stdout))["as"], "author")
        # control: --me pins identity to exactly that login
        r = self.snap("acme-two/open-thing#3", "--me", "someone-else")
        self.assertEqual(json.loads(r.stdout)["me"]["ids"], ["someone-else"])
        self.assertIsNone(P.evaluate(json.loads(r.stdout))["as"])

    def test_ticket_lookup_runs_as_the_owner_account(self):
        """The REST ticket read swallows a 404; a wrong account there silently drops ownership."""
        r = self.snap("acme-two/widget#8")
        self.assertEqual(r.returncode, 0, r.stderr)
        s = json.loads(r.stdout)
        self.assertEqual(s.get("ticket"), {"id": "#5", "assignee": ["acme-two-dev"]})
        self.assertEqual(P.evaluate(s)["as"], "author")

    def test_explicit_gh_token_in_the_env_still_wins(self):
        r = self.snap("acme-two/widget#7", GH_TOKEN="tok-one")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Could not resolve to a Repository", r.stderr)
        self.assertEqual({c["tok"] for c in self.calls()}, {"tok-one"})

    def test_sweep_uses_each_hosts_account_and_both_logins(self):
        """`fleet pr-loop discover` (WATCH's sweep): each host reads as its own account; ids carry every mapped login,
        so the acme-two PR the acme-one host never sees and the cross-owner one both read as ours."""
        out = os.path.join(self.state, "sweep.jsonl")
        r = self.fleet("discover", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(out) as f:
            snaps = {s["pr"]["key"]: s for s in map(json.loads, f)}
        self.assertEqual(sorted(snaps), ["acme-two/open-thing#3", "acme-two/widget#7"])
        gql = [c for c in self.calls() if c["argv"][:2] == ["api", "graphql"]
               and not any(x.startswith("query=") and "search(" in x for x in c["argv"])]  # the PR snapshot reads
        self.assertEqual({c["tok"] for c in gql}, {"tok-two"})
        searches = [c for c in self.calls() if c["argv"][:2] == ["api", "graphql"] and c not in gql]
        self.assertEqual(sorted(c["tok"] for c in searches), ["tok-one", "tok-two"])  # issue #281: one per account
        for k, s in snaps.items():
            self.assertEqual(sorted(x.casefold() for x in s["me"]["ids"]), ["acme-one-dev", "acme-two-dev"], k)
            self.assertEqual(P.evaluate(s)["as"], "author", k)

    def test_discover_and_lane_snapshot_fingerprint_alike(self):
        """Issue #344: the sweep fingerprints discover's rows, the lane records the fingerprint of its own `snapshot
        github`; for an unchanged PR they must match, or the idle skip never fires."""
        out = os.path.join(self.state, "sweep.jsonl")
        r = self.fleet("discover", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(out) as f:
            swept = {s["pr"]["key"]: s for s in map(json.loads, f)}
        self.assertTrue(swept)
        for key, s in swept.items():
            P.put_loop({"key": key, "as": P.evaluate(s)["as"], "host": "github",
                        "state": "waiting-on-them", "lane": "prl-fingerprint"})
            r = self.snap(key)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(P.fingerprint(json.loads(r.stdout)), P.fingerprint(s), key)
        # control that must differ: a new head on the PR changes the lane's snapshot fingerprint
        self.stub["prs"]["acme-two/widget#7"]["headRefOid"] = OLD
        self.write_stub()
        r = self.snap("acme-two/widget#7")
        self.assertNotEqual(P.fingerprint(json.loads(r.stdout)), P.fingerprint(swept["acme-two/widget#7"]))

    def test_decision_subject_read_runs_as_the_owner_account(self):
        import fleet_stale
        os.environ["PATH"], saved = self.path, os.environ.get("PATH")
        try:
            for k in ("GH_TOKEN", "GITHUB_TOKEN", "FLEET_GH_BIN"):
                os.environ.pop(k, None)
            got = fleet_stale.read_subject("acme-two/widget#7")
            self.assertEqual(got["headSha"], HEAD)
            self.assertEqual({c["tok"] for c in self.calls() if c["argv"][:2] == ["pr", "view"]}, {"tok-two"})
            # control: acme-one still reads as acme-one
            fleet_stale.read_subject("acme-one/widget#1")
            self.assertEqual([c["tok"] for c in self.calls() if c["argv"][:2] == ["pr", "view"]][-1], "tok-one")
        finally:
            os.environ["PATH"] = saved


class TestWatchWake(StateCase):
    repos = ALLOWED

    def run_watch(self, events):
        path = os.path.join(self.state, "events.jsonl")
        with open(path, "w") as f:
            for e in events:
                f.write(json.dumps(e) + "\n")
        cfg = {"me": {"names": ["Human_Example"], "ids": {"replay": "human-example"}}, "defaults": {"pollSec": 900},
               "sources": [{"name": "replay", "kind": "command", "argv": ["cat", path], "timeoutSec": 10}],
               "filters": [{"kind": "fyi", "when": {"type": ["issue.comment"]}}], "learn": {"minScore": 3},
               # issue #354: an event wakes only loops on prSweep.repos; the sweep itself is not due (no host call)
               "prSweep": {"hosts": [{"kind": "github"}], "repos": self.repos}}
        os.makedirs(os.path.join(self.state, "watch"), exist_ok=True)
        with open(os.path.join(self.state, "watch", "pr-sweep.json"), "w") as f:
            json.dump({"nextAt": "2099-01-01T00:00:00Z"}, f)
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump(cfg, f)
        r = subprocess.run([FLEET, "watch", "run", "--once", "--json"], env=self.env(), capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def inbox(self, name):
        p = os.path.join(self.state, "inbox", name + ".jsonl")
        return [json.loads(ln) for ln in open(p) if ln.strip()] if os.path.exists(p) else []

    def ev(self, n, ref, type_="pr.comment", url=""):
        return {"actor": "dev-example", "at": "2026-11-20T10:0%d:00Z" % n, "eid": "command:fx:%s:%d" % (ref, n),
                "fields": {}, "quote": "fixed in %s" % FIX, "ref": ref, "tags": [], "title": "t", "type": type_,
                "url": url}

    def test_event_on_a_loop_pr_wakes_its_lane_and_decide_routing_is_unchanged(self):
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-them",
                    "next": "x", "branch": "feature/cache"})
        P.put_loop({"key": "acme/widget#13", "as": "reviewer", "lane": "prl-widget-13", "state": "done",
                    "next": "x"})
        self.run_watch([self.ev(1, "acme/widget#12"),  # dropped by the filters, still a change on the PR
                        self.ev(2, "acme/widget#13"),  # loop done: no wake
                        self.ev(3, "PROJ-7", "issue.comment"),  # routed to DECIDE as before
                        self.ev(4, "acme/widget@feature/cache", "push")])  # a push to the loop's branch
        woke = self.inbox("prl-widget-12")
        self.assertEqual(len(woke), 1, woke)  # one wake per loop per run
        self.assertEqual(woke[0]["from"], "WATCH")
        self.assertIn("acme/widget#12", woke[0]["text"])
        self.assertEqual(self.inbox("prl-widget-13"), [])  # control: a done loop is not woken
        decide = self.inbox("DECIDE")
        self.assertTrue(any(m["text"].startswith("FYI 1 events:") for m in decide), decide)
        self.assertFalse(any("PR-LOOP" in m["text"] for m in decide))
        self.assertFalse(os.path.exists(os.path.join(self.state, "inbox", "ROUTE.jsonl")))

    def test_event_on_a_loop_off_the_list_wakes_nothing(self):
        """Issue #354: a loop whose repo is not on prSweep.repos is never woken by an event; control: listed is."""
        P.put_loop({"key": "acme/widget#12", "as": "reviewer", "lane": "prl-widget-12", "state": "waiting-on-them",
                    "next": "x"})
        P.put_loop({"key": "acme/gizmo#14", "as": "reviewer", "lane": "prl-gizmo-14", "state": "waiting-on-them",
                    "next": "x"})
        self.run_watch([self.ev(1, "acme/widget#12"), self.ev(2, "acme/gizmo#14")])
        self.assertEqual(len(self.inbox("prl-widget-12")), 1)
        self.assertEqual(self.inbox("prl-gizmo-14"), [])
        self.repos = []  # no list at all: nothing is woken
        self.run_watch([self.ev(5, "acme/widget#12")])
        self.assertEqual(len(self.inbox("prl-widget-12")), 1)

    def test_no_registry_no_wake(self):
        self.run_watch([self.ev(1, "acme/widget#12")])
        self.assertFalse(os.path.exists(os.path.join(self.state, "inbox", "prl-widget-12.jsonl")))


class TestSweepSkipsIdleLoop(StateCase):
    """Issue #344: the sweep never wakes a parked loop lane whose PR is unchanged since the lane's last `update` and
    whose lane is on GOAL WAIT with every waiting call still open. A new head or an answered call still wakes it."""
    KEY, LANE = "acme/widget#12", "prl-widget-12"
    FAKE = os.path.join(ROOT, "test", "fixtures", "pr-loop", "fakefleet")

    def setUp(self):
        super().setUp()
        P.put_loop({"key": self.KEY, "as": "reviewer", "lane": self.LANE, "state": "waiting-on-us",
                    "next": "x", "actions": [], "reasons": []})
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({self.LANE: {"name": self.LANE, "cli": "claude", "role": "worker", "status": "parked"}}, f)
        self.snap = base_snap(myStamp=None)  # no stamp from us: waits on us
        self.write("snap.json", self.snap)
        r = self.fleet("update", self.KEY, os.path.join(self.state, "snap.json"))
        self.assertEqual(r.returncode, 0, r.stderr)
        os.makedirs(os.path.join(self.state, "pr-loops"), exist_ok=True)
        self.goal = os.path.join(self.state, "pr-loops", self.LANE + ".goal.json")
        self.write(self.goal, {"goal": "pr loop"})
        self.write(os.path.join("goal-wait", self.LANE + ".json"),
                   {"lane": self.LANE, "goal": self.goal, "calls": ["Q12"], "prLoop": self.KEY,
                    "prLoopState": "waiting-on-us", "goalMtime": os.path.getmtime(self.goal)})
        self.decision("open")

    def write(self, rel, obj):
        p = os.path.join(self.state, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(obj, f)

    def decision(self, status):
        with open(os.path.join(self.state, "decisions.jsonl"), "w") as f:
            f.write(json.dumps({"id": "Q12", "from": self.LANE, "question": "approve?", "status": status}) + "\n")

    def sweep(self, snap):
        self.write("sweep.jsonl", snap)
        r = self.fleet("sweep", os.path.join(self.state, "sweep.jsonl"), FLEET_BIN=self.FAKE)
        log = os.path.join(self.state, "fake.log")
        sends = []
        if os.path.exists(log):
            with open(log) as f:
                sends = f.readlines()
        return r, [ln for ln in sends if ln.startswith("send ")]

    def test_unchanged_pr_and_open_call_is_skip(self):
        r, sends = self.sweep(self.snap)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^SKIP acme/widget#12 idle lane=prl-widget-12 .*waiting=Q12")
        self.assertEqual(sends, [])

    def test_wake_names_its_sender(self):
        # the schedule runs the sweep with no lane name; a wake must not rely on `fleet send`'s default
        log = os.path.join(self.state, "sender.log")
        fake = os.path.join(self.state, "senderfleet")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "$1 ${FLEET_NAME:-none}" >> "%s"\n' % log)
        os.chmod(fake, 0o755)
        saved = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_BIN", "FLEET_NAME")}

        def restore():
            for k, v in saved.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

        self.addCleanup(restore)
        os.environ.update(FLEET_STATE=self.state, FLEET_BIN=fake)
        with mock.patch.object(P, "allow_gate"):
            os.environ.pop("FLEET_NAME", None)
            P.wake(self.KEY)
            os.environ["FLEET_NAME"] = "ROUTE"
            P.wake(self.KEY)
        with open(log) as f:
            self.assertEqual(f.read().splitlines(), ["send pr-loop", "send ROUTE"])

    def test_new_head_wakes(self):
        snap = copy.deepcopy(self.snap)
        snap["pr"]["headSha"] = OLD
        r, sends = self.sweep(snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def review_drafts(self, value):
        with open(os.path.join(self.state, "watch.json")) as f:
            cfg = json.load(f)
        cfg["prSweep"]["reviewDrafts"] = value
        self.write("watch.json", cfg)

    def test_draft_new_head_skips_with_review_drafts_false_and_wakes_otherwise(self):
        """Issue #786: prSweep.reviewDrafts false keeps a parked reviewer lane asleep on a draft's new head;
        unset or true wakes it as before, and a draft flag on an author loop changes nothing."""
        snap = copy.deepcopy(self.snap)
        snap["pr"].update(headSha=OLD, draft=True)
        self.review_drafts(False)
        r, sends = self.sweep(snap)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^SKIP acme/widget#12 draft as=reviewer state=waiting-on-them ")
        self.assertEqual(sends, [])
        snap["pr"]["draft"] = False  # control: the same PR once it is ready
        r, sends = self.sweep(snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)
        snap["pr"]["draft"] = True
        self.review_drafts(True)  # control: a fleet that reviews drafts
        r, sends = self.sweep(snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 2, sends)

    def test_two_pushes_to_a_draft_both_skip_with_review_drafts_false(self):
        """Issue #786: every push to a draft evaluates to waiting-on-them (draft-hold), the first and the next."""
        self.review_drafts(False)
        r = self.fleet("update", self.KEY, os.path.join(self.state, "snap.json"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        snap = copy.deepcopy(self.snap)
        for head in (OLD, "c" * 40):
            snap["pr"].update(headSha=head, draft=True)
            r, sends = self.sweep(snap)
            self.assertRegex(r.stdout, r"(?m)^SKIP acme/widget#12 draft as=reviewer state=waiting-on-them ", head)
            self.assertEqual(sends, [], head)
        snap["threads"][0]["comments"].append({"author": "dev-example", "at": "2026-11-21T09:00:00Z", "body": "ping"})
        r, sends = self.sweep(snap)  # control: a reply after the pushes still wakes
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def lane_state_after_update(self, snap):
        self.write("snap.json", snap)
        r = self.fleet("update", self.KEY, os.path.join(self.state, "snap.json"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.fleet("lane-state", self.LANE)  # the fleet park guard's own command
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.state, "pr-loops.json")) as f:
            state = json.load(f)["loops"][self.KEY]["state"]
        return r.stdout.strip(), state

    def test_draft_is_not_waiting_on_us_for_lane_state_park_and_tick_with_review_drafts_false(self):
        """Issue #786: with reviewDrafts false, a reviewer loop on a draft with no stamp is waiting-on-them, so
        lane-state (the park guard) and lane_waiting (tick's keep-pr-loop) agree the lane may park."""
        snap = copy.deepcopy(self.snap)
        snap["pr"]["draft"] = True
        out, state = self.lane_state_after_update(snap)  # control: the setting unset waits on us as before
        self.assertEqual((out, state), ("waiting-on-us " + self.KEY, "waiting-on-us"))
        self.review_drafts(False)
        out, state = self.lane_state_after_update(snap)
        self.assertEqual((out, state), ("", "waiting-on-them"))
        env = dict(os.environ, FLEET_STATE=self.state)
        tick = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_pr_loop "
                               "as P; print(P.lane_waiting(sys.argv[2]))", os.path.join(ROOT, "lib"), self.LANE],
                              capture_output=True, text=True, env=env)
        self.assertEqual(tick.stdout.strip(), "None", tick.stderr)
        snap["threads"][0]["comments"].append({"author": "dev-example", "at": "2026-11-21T09:00:00Z", "body": "ping"})
        out, state = self.lane_state_after_update(snap)  # a reply on our thread still waits on us
        self.assertEqual((out, state), ("waiting-on-us " + self.KEY, "waiting-on-us"))
        snap["threads"][0]["comments"].pop()
        snap["pr"]["draft"] = False  # ready: the review waits on us again
        out, state = self.lane_state_after_update(snap)
        self.assertEqual((out, state), ("waiting-on-us " + self.KEY, "waiting-on-us"))

    def test_no_lane_starts_for_a_draft_review_request_with_review_drafts_false(self):
        """Issue #786: a draft that asks for our review starts no loop lane while reviewDrafts is false; it starts
        once the PR is ready."""
        snap = copy.deepcopy(self.snap)
        snap["pr"].update(key="acme/widget#13", url="https://example.invalid/acme/widget/pull/13", draft=True)
        self.review_drafts(False)
        r, _ = self.sweep(snap)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"(?m)^SKIP acme/widget#13 draft as=reviewer state=waiting-on-them ")
        self.assertNotRegex(r.stdout, r"(?m)^START acme/widget#13 ")
        snap["pr"]["draft"] = False  # control: ready, the lane starts
        r, _ = self.sweep(snap)
        self.assertRegex(r.stdout, r"(?m)^START acme/widget#13 ", r.stdout + r.stderr)

    def test_draft_reply_on_our_thread_still_wakes_with_review_drafts_false(self):
        """Issue #786: reviewDrafts false only hides a push to a draft; a reply on one of our threads still wakes."""
        snap = copy.deepcopy(self.snap)
        snap["pr"].update(headSha=OLD, draft=True)
        snap["threads"][0]["comments"].append({"author": "dev-example", "at": "2026-11-21T09:00:00Z", "body": "ping"})
        self.review_drafts(False)
        r, sends = self.sweep(snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def test_new_comment_wakes(self):
        snap = copy.deepcopy(self.snap)
        snap["threads"][0]["comments"].append({"author": "dev-example", "at": "2026-11-21T09:00:00Z", "body": "ping"})
        r, sends = self.sweep(snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def test_answered_call_wakes(self):
        self.decision("answered")
        r, sends = self.sweep(self.snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def test_no_goal_wait_marker_wakes(self):
        os.remove(os.path.join(self.state, "goal-wait", self.LANE + ".json"))
        r, sends = self.sweep(self.snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def test_goal_edited_after_the_wait_wakes(self):
        st = os.stat(self.goal)
        os.utime(self.goal, (st.st_atime, st.st_mtime + 10))
        r, sends = self.sweep(self.snap)
        self.assertRegex(r.stdout, r"(?m)^WAKE acme/widget#12 ")
        self.assertEqual(len(sends), 1, sends)

    def test_fingerprint_ignores_fetch_noise_and_tracks_changes(self):
        a = P.fingerprint(self.snap)
        self.assertEqual(a, P.fingerprint(dict(copy.deepcopy(self.snap), fetchedAt="2026-12-01T00:00:00Z")))
        b = copy.deepcopy(self.snap)
        b["pr"]["build"] = "failing"
        self.assertNotEqual(a, P.fingerprint(b))


class TestSpendCapYes(unittest.TestCase):
    """Issue #147: past the cost-mode spend cap a launch needs --yes; pr-loop start/sweep pass it through."""

    def test_yes_is_passed_to_the_launch_only_when_asked(self):
        self.assertNotIn("--yes", P.launch_argv("PR-acme-widget-7", "claude", "/tmp/c.txt"))
        a = P.launch_argv("PR-acme-widget-7", "claude", "/tmp/c.txt", yes=True)
        self.assertEqual(a[-4:], ["--yes", "PR-acme-widget-7", "goal", "/tmp/c.txt"])

    def test_start_and_sweep_accept_yes(self):
        for verb in ("start", "sweep"):
            r = subprocess.run([sys.executable, os.path.join(LIB, "fleet_pr_loop.py"), verb, "--help"],
                               capture_output=True, text=True, timeout=30)
            self.assertIn("--yes", r.stdout, verb)


if __name__ == "__main__":
    unittest.main()
