"""A lane's approval, or request for changes, on a GitHub PR needs the human's recorded yes for it (issue #1192).

The real gh wrapper (lib/pr-shim/gh) runs in front of a stand-in for GitHub's gh, on made-up calls."""
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "lib"), str(ROOT / "test")]
from lane_env import run_as_person  # noqa: E402

run_as_person()

PR, HEAD, OLD = "example/one#1", "a" * 40, "b" * 40
R = ("-R", "example/one")
REVIEWS = "repos/example/one/pulls/1/reviews"
APPROVE = ("pr", "review", "1", *R, "--approve")
CHANGES = ("pr", "review", "1", *R, "--request-changes", "-b", "x")
THEN = "2026-01-01T00:00:00Z"
LIMIT = 60

# `pr view` answers from pr.json; every other call is a post, kept with what it read from stdin
GH = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
s, a = Path(os.environ["BOX"]), sys.argv[1:]
if a[:2] == ["pr", "view"]:
    with (s / "views").open("a") as f:
        f.write(json.dumps(a) + "\n")
    if os.environ.get("CLICOLOR_FORCE"):
        print("\033[1m{\033[m")
        sys.exit(0)
    if not (s / "pr.json").exists():
        sys.exit("no pull requests found")
    print((s / "pr.json").read_text())
    sys.exit(0)
stdin = sys.stdin.read() if "-" in a or "--input=-" in a or any(x.endswith("@-") for x in a) else None
for x in a:  # an input the wrapper copied: gh gets it as an open file
    if "/dev/fd/" in x:
        stdin = Path(x[x.index("/dev/fd/"):]).read_text()
with (s / "posts").open("a") as f:
    f.write(json.dumps([a, stdin]) + "\n")
if (s / "wait").exists():
    import time
    (s / "posted").touch()
    for _ in range(1500):
        if not (s / "wait").exists():
            break
        time.sleep(.02)
print("out")
print("err", file=sys.stderr)
sys.exit(int((s / "gh-rc").read_text()) if (s / "gh-rc").exists() else 0)
'''


class Verdict(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="pr-verdict-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        self.state, self.bin = self.root / "state", self.root / "bin"
        for d in (self.state, self.bin, self.root / "home", self.root / "tmp"):
            d.mkdir()
        (self.bin / "gh").write_text(GH)
        (self.bin / "gh").chmod(0o700)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "GH_", "GITHUB_", "GIT_"))}
        self.env.update(HOME=str(self.root / "home"), BOX=str(self.root), FLEET_STATE=str(self.state), FLEET_NAME="lane-one",
                        TMPDIR=str(self.root / "tmp"), FLEET_ROLES_FILE=str(self.root / "no-roles.toml"),
                        PATH="%s:%s:%s" % (ROOT / "lib" / "pr-shim", self.bin, os.environ["PATH"]))
        self.pr(HEAD)

    def pr(self, head, key=PR):
        (self.root / "pr.json").write_text(json.dumps(
            {"headRefOid": head, "url": "https://github.com/%s/pull/%s" % tuple(key.split("#"))}))

    def lines(self, name):
        path = self.root / name
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def gh(self, *args, text=None, env=None):
        """(exit code, posts that reached GitHub)"""
        before = len(self.lines("posts"))
        p = subprocess.run(["gh", *args], env=env or self.env, cwd=str(self.root), text=True, input=text or "",
                           capture_output=True, timeout=LIMIT)
        self.said, self.out = p.stderr, p.stdout
        return p.returncode, len(self.lines("posts")) - before

    def call(self, did="Q1", act="approve", ref=PR, head=HEAD, by="DECIDE", log=True, line_changes=None, **changes):
        row = {"id": did, "status": "answered", "question": "Post it?", "answer": "a", "answeredAt": THEN, "rev": 1,
               "answeredRev": 1, "answerKind": "pick", "via": "ui", "answerFrontend": "cli",
               "subject": {"ref": ref, "headSha": head},
               "options": [{"letter": "a", "text": "Post it", "action": act}, {"letter": "b", "text": "Leave it"}]}
        row["shownVersion"] = sha256(did.encode()).hexdigest()[:32]
        row.update(changes)
        row["answerDelivery"] = {"key": "delivery-" + did, "from": by, "text": row["answer"], "pending": []}
        line = {"id": did, "at": THEN, "verbatim": row["answer"], "by": by, "via": "ui", "frontend": "cli", "kind": "pick",
                "shownVersion": row["shownVersion"], "answeredRev": 1, "deliveryId": "delivery-" + did}
        line.update(line_changes or {})
        for name, item in (("decisions.jsonl", row), ("decisions-log.jsonl", line if log else None)):
            if item:
                with (self.state / name).open("a") as f:
                    f.write(json.dumps(item) + "\n")

    def refused(self, args, *texts, text=None):
        self.assertEqual(self.gh(*args, text=text), (3, 0), self.said)
        for t in texts:
            self.assertIn(t, self.said)

    # ---- the yes
    def test_a_yes_for_this_pr_and_act_posts_once(self):
        for did, act, args in (("Q1", "approve", APPROVE), ("Q2", "request-changes", CHANGES)):
            with self.subTest(act=act):
                self.refused(args, "no recorded yes")
                self.call(did, act)
                self.assertEqual(self.gh(*args), (0, 1), self.said)
                self.assertEqual((self.out, self.said), ("out\n", "err\n"))
                self.assertEqual(self.lines("posts")[-1][0], list(args))
                self.refused(args, did + " was already used for one review", "To ask:")

    def test_a_failed_gh_keeps_the_yes_used(self):
        self.call()
        (self.root / "gh-rc").write_text("4")  # the review can be posted all the same
        self.assertEqual(self.gh(*APPROVE), (4, 1))
        (self.root / "gh-rc").unlink()
        self.refused(APPROVE, "ended with an error", "ask again only if the review isn't there")

    def test_runs_at_the_same_time_post_once(self):
        self.call()
        runs = [subprocess.Popen(["gh", *APPROVE], env=self.env, cwd=str(self.root), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(6)]
        self.assertEqual(sorted(p.wait(LIMIT) for p in runs), [0, 3, 3, 3, 3, 3])
        self.assertEqual(len(self.lines("posts")), 1)

    def test_the_check_waits_for_the_lock_on_what_was_used(self):
        import fcntl
        self.call()
        with (self.state / "pr-verdicts.jsonl").open("a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            p = subprocess.Popen(["gh", *APPROVE], env=self.env, cwd=str(self.root), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.addCleanup(p.stderr.close)
            self.until(lambda: self.lines("views"))
            f.write(json.dumps({"answer": "delivery-Q1", "state": "posted"}) + "\n")  # another lane was first
        self.assertEqual(p.wait(LIMIT), 3)
        self.assertEqual(self.lines("posts"), [])

    def until(self, seen):
        end = time.monotonic() + LIMIT
        while not seen():
            self.assertLess(time.monotonic(), end)
            time.sleep(.02)

    def test_a_signal_to_the_lane_after_the_post_leaves_the_yes_used(self):
        self.call()
        (self.root / "wait").touch()
        p = subprocess.Popen(["gh", *APPROVE], env=self.env, cwd=str(self.root), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.until((self.root / "posted").exists)
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(LIMIT)
        (self.root / "wait").unlink()
        self.refused(APPROVE, "look at the PR on GitHub")

    def test_a_call_answered_again_has_a_new_yes(self):
        self.call()
        self.assertEqual(self.gh(*APPROVE), (0, 1))
        rows = [json.loads(x) for x in (self.state / "decisions.jsonl").read_text().splitlines()]
        rows[0]["answerDelivery"]["key"] = "delivery-again"
        (self.state / "decisions.jsonl").write_text(json.dumps(rows[0]) + "\n")
        line = json.loads((self.state / "decisions-log.jsonl").read_text())
        with (self.state / "decisions-log.jsonl").open("a") as f:
            f.write(json.dumps(dict(line, deliveryId="delivery-again")) + "\n")
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    def test_the_newest_answer_on_the_pr_counts(self):
        later = "2026-01-02T00:00:00Z"
        for name, newer in (("leave it", dict(answer="b")), ("the other act", dict(act="request-changes")),
                            ("said elsewhere", dict(answer="b", status="answered-elsewhere"))):
            with self.subTest(name):
                self.clear()
                self.call("Q1")
                self.call("Q2", answeredAt=later, line_changes={"at": later}, **newer)
                self.refused(APPROVE, "Q1 is older than the human's answer to Q2")
        self.clear()
        self.call("Q1")
        self.call("Q2", answer="b", ref="example/one#2", answeredAt=later)  # another PR says nothing about this one
        self.call("Q3", answer="b", head=OLD, answeredAt=later)  # and neither does another commit
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    def test_a_short_commit_and_a_renamed_repo_are_the_same_pr(self):
        self.call(head=HEAD[:7])
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)
        self.call("Q2")
        self.pr(HEAD, "example/new-name#1")
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    def test_colours_forced_on_do_not_hide_the_pr(self):
        self.call()
        self.assertEqual(self.gh(*APPROVE, env=dict(self.env, CLICOLOR_FORCE="1")), (0, 1), self.said)

    def test_a_post_whose_end_was_not_seen_is_not_sent_again(self):
        self.call()
        (self.state / "pr-verdicts.jsonl").write_text(json.dumps({"answer": "delivery-Q1", "state": "started"}) + "\n")
        self.refused(APPROVE, "look at the PR on GitHub")

    def test_a_second_yes_covers_a_second_review(self):
        self.call("Q1")
        self.assertEqual(self.gh(*APPROVE), (0, 1))
        self.call("Q2", answeredAt="2026-01-02T00:00:00Z", line_changes={"at": "2026-01-02T00:00:00Z"})
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    # ---- an approval waits while another question about the same PR and commit is open
    def open_call(self, did="Q2", act="approve", ref=PR, head=HEAD, **changes):
        row = {"id": did, "at": THEN, "from": "lane-one", "status": "open", "question": "Post it?", "answer": None,
               "answeredAt": None, "rev": 1, "subject": {"ref": ref, "headSha": head},
               "options": [{"letter": "a", "text": "Post it", "action": act}, {"letter": "b", "text": "Leave it"}]}
        with (self.state / "decisions.jsonl").open("a") as f:
            f.write(json.dumps(dict(row, **changes)) + "\n")

    def test_it_waits_while_another_question_on_the_pr_is_open(self):
        for name, changes in (("the same act", {}), ("the other act", dict(act="request-changes")),
                              ("another lane's", {"from": "lane-two"}), ("a short commit", dict(head=HEAD[:7])),
                              ("asked before the yes", dict(at="2025-12-31T00:00:00Z"))):
            with self.subTest(name):
                self.clear()
                self.call("Q1")
                self.open_call(**changes)
                self.refused(APPROVE, "Q2 on this PR and commit is still open", "answered or closed first")
        self.clear()
        self.call("Q1", "request-changes")
        self.open_call()
        self.refused(CHANGES, "Q2 on this PR and commit is still open")

    def test_it_waits_under_a_renamed_repos_old_and_new_name(self):
        new = "example/new-name#1"
        self.pr(HEAD, new)
        for name in (PR, new):
            with self.subTest(name):
                self.clear()
                self.call("Q1")
                self.open_call(ref=name)
                self.refused(APPROVE, "Q2 on this PR and commit is still open")

    def test_the_yes_posts_once_the_other_question_is_closed(self):
        self.call("Q1")
        self.open_call()
        self.refused(APPROVE, "Q2 on this PR and commit is still open")
        self.clear()
        self.call("Q1")
        self.open_call(status="withdrawn")
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    def test_an_open_question_about_something_else_holds_nothing(self):
        self.call("Q1")
        self.open_call("Q2", ref="example/one#2")
        self.open_call("Q3", head=OLD)
        self.open_call("Q4", act="merge")
        self.open_call("Q5", subject=None)
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    def test_it_waits_for_a_question_the_doctor_left_open(self):
        text = {"from": "lane-one", "question": "Post the review?", "at": "2026-01-01T12:00:00Z"}
        later = "2026-01-02T00:00:00Z"
        options = [{"letter": "a", "text": "Post it", "action": "approve"}, {"letter": "b", "text": "Leave it"}]
        item = dict(text, id="Q900", short="review (mesh Q2)", options=options, subject={"ref": PR, "headSha": HEAD})
        for name in ("open in the calls file", "open at the desk"):
            with self.subTest(name):
                self.clear()
                self.call("Q1")
                if name == "open at the desk":
                    self.call("Q2", answer="b", answeredAt=later, line_changes={"at": later}, **text)
                    desk = dict(item, status="open")
                else:
                    self.open_call(**text)
                    desk = dict(item, status="answered", answer="b: Leave it", answeredAt=later)
                    with (self.state / "decisions-log.jsonl").open("a") as f:
                        f.write(json.dumps({"id": "Q900", "at": later, "asker": "lane-one", "verbatim": "b: Leave it",
                                            "by": "DECIDE", "kind": "pick", "caller": "decide"}) + "\n")
                goal = self.root / "desk.json"
                goal.write_text(json.dumps({"goal": "desk", "phases": [{"id": "P1"}], "gates": {}, "done": [], "decisions": [],
                                            "nextAction": "x", "openCalls": [desk]}))
                env = dict(self.env, FLEET_DESK_GOAL=str(goal), FLEET_GOAL_BIN=str(ROOT / "bin" / "fleet-goal"))
                del env["FLEET_NAME"]
                p = subprocess.run([sys.executable, str(ROOT / "lib" / "fleet_decisions_doctor.py"), "--apply"], env=env,
                                   text=True, capture_output=True, timeout=LIMIT)
                rows = {r["id"]: r for r in self.lines("state/decisions.jsonl")}
                self.assertEqual(rows["Q2"]["status"], "open", p.stdout + p.stderr)
                self.refused(APPROVE, "Q2 on this PR and commit is still open")

    # ---- a yes that isn't one
    def test_no_yes_is_refused_without_asking_github(self):
        self.refused(APPROVE, "no recorded yes from the human to approve example/one#1", "decision_open", '"approve"')
        self.refused(CHANGES, "request changes on example/one#1", '"request-changes"')
        self.assertEqual(self.lines("views"), [])

    def test_another_pr_act_or_commit_never_counts(self):
        cases = {"another PR": (dict(ref="example/one#2"), "no recorded yes"),
                 "another repo": (dict(ref="example/two#1"), "no recorded yes"),
                 "no PR": (dict(subject=None), "no recorded yes"),
                 "another act": (dict(act="request-changes"), "no recorded yes"),
                 "a merge": (dict(act="merge"), "no recorded yes"),
                 "an older commit": (dict(head=OLD), "is about commit " + OLD[:12]),
                 "no commit": (dict(head=None), "is about commit unknown"),
                 "another host": (dict(subject={"ref": PR, "headSha": HEAD, "host": "bitbucket"}), "is about a PR on bitbucket")}
        (self.state / "watch.json").write_text(json.dumps(
            {"prSweep": {"hosts": [{"kind": "bitbucket", "name": "bb", "repos": ["example/other"]}]}}))
        for name, (changes, why) in cases.items():
            with self.subTest(name):
                self.clear()
                self.call(**changes)
                self.refused(APPROVE, why, "To ask:")

    def test_a_call_the_human_did_not_answer_never_counts(self):
        cases = {"open": (dict(status="open"), "is still open"),
                 "withdrawn": (dict(status="withdrawn"), "is withdrawn"),
                 "another option": (dict(answer="b"), "another option (b)"),
                 "words": (dict(answerKind="typed", answer="sure"), "in words"),
                 "changed later": (dict(rev=2), "changed after it was answered"),
                 "no answered revision": (dict(answeredRev=None), "changed after it was answered"),
                 "answered by a lane": (dict(by="lane-one"), "no line in the answer log"),
                 "the desk's name on a lane's answer": (dict(by="lane-one", line_changes={"by": "DECIDE"}), "no line in the answer log"),
                 "no log line": (dict(log=False), "no line in the answer log")}
        for field, value in (("human", False), ("deliveryId", "other"), ("verbatim", "b"), ("by", "lane-one")):
            cases["log line with another " + field] = (dict(line_changes={field: value}), "no line in the answer log")
        cases["a letter that was no pick"] = (dict(answerKind="typed"), "in words")
        for name, (changes, why) in cases.items():
            with self.subTest(name):
                self.clear()
                self.call(**changes)
                self.refused(APPROVE, why)

    def test_an_amended_answer_never_counts(self):
        self.call()
        with (self.state / "decisions-log.jsonl").open("a") as f:
            f.write(json.dumps({"id": "Q1", "at": "2026-01-01T01:00:00Z", "amend": True, "verbatim": "b", "by": "DECIDE",
                                "previous": "a"}) + "\n")
        self.refused(APPROVE)

    def test_the_pr_moved_after_the_yes(self):
        self.call()
        self.pr(OLD)
        self.refused(APPROVE, "the PR is now at " + OLD[:12])
        self.refused(("api", REVIEWS, "-f", "event=APPROVE", "-f", "commit_id=" + HEAD), "is now at")

    def test_a_pr_on_another_host_is_refused(self):
        self.call()
        (self.root / "pr.json").write_text(json.dumps({"headRefOid": HEAD, "url": "https://git.example.com/example/one/pull/1"}))
        self.refused(APPROVE, "only name a PR on github.com")
        self.pr(HEAD)
        self.refused(("api", "--hostname", "git.example.com", REVIEWS, "-f", "event=APPROVE"), "only name a PR on github.com")
        self.refused(("api", "https://git.example.com/api/v3/" + REVIEWS, "-f", "event=APPROVE"), "only name a PR on github.com")

    def test_two_repos_or_two_commits_are_refused(self):
        self.call()
        for args in ((*APPROVE[:3], "--repo", "example/one", "-R", "example/other", "-a"),
                     (*APPROVE[:3], "-R", "example/other", "--repo", "example/one", "-a")):
            self.refused(args, "more than one repo")
        self.refused(("api", REVIEWS, "-f", "event=APPROVE", "-f", "commit_id=" + HEAD, "-f", "commit_id=" + OLD),
                     "more than one commit")

    def test_a_review_of_another_commit_than_the_head_is_refused(self):
        self.call()
        self.refused(("api", REVIEWS, "-f", "event=APPROVE", "-f", "commit_id=" + OLD), "it reviews commit " + OLD[:12])

    def test_both_acts_at_once_are_refused(self):
        self.call()
        self.refused(("pr", "review", "1", *R, "-a", "-r"), "at once")

    def test_a_pr_that_cannot_be_read_is_refused(self):
        self.call()
        (self.root / "pr.json").unlink()
        self.refused(APPROVE, "can't be read from GitHub", "no pull requests found")

    def clear(self):
        for name in ("decisions.jsonl", "decisions-log.jsonl", "pr-verdicts.jsonl"):
            if (self.state / name).exists():
                (self.state / name).unlink()

    # ---- a record that can't be read
    def test_an_unreadable_record_refuses_and_says_so(self):
        for name in ("decisions.jsonl", "decisions-log.jsonl", "pr-verdicts.jsonl"):
            with self.subTest(name):
                self.clear()
                self.call()
                path = self.state / name
                if path.exists():
                    path.unlink()
                path.mkdir()
                self.refused(APPROVE, "can't be read", "Nothing was posted")
                self.assertEqual(self.gh("pr", "comment", "1", *R, "-b", "x"), (0, 1))  # the rest goes on
                path.rmdir()

    def test_a_damaged_line_refuses_even_beside_a_yes(self):
        self.call()
        with (self.state / "decisions.jsonl").open("a") as f:
            f.write("{broken\n")  # it can hold a newer no
        self.refused(APPROVE, "1 line of the record of the human's answers can't be read", "Tell ROUTE")

    def test_a_check_that_did_not_run_refuses(self):
        self.call()
        (self.bin / "python3").write_text("#!/bin/sh\ncase $* in *fleet_pr_verdict.py*) exit 1 ;; esac\nexec %s \"$@\"\n" % sys.executable)
        (self.bin / "python3").chmod(0o700)
        self.refused(APPROVE, "did not run")

    # ---- every way to write one
    def test_every_spelling_of_the_two_acts_is_checked(self):
        body = self.root / "body.json"
        body.write_text(json.dumps({"event": "APPROVE", "body": "x"}))
        word = self.root / "word"
        word.write_text("APPROVE")
        mutation = "query=mutation{%s(input:{pullRequestId:\"x\",event:APPROVE}){clientMutationId}}"
        by_variable = "query=mutation($e:PullRequestReviewEvent!){addPullRequestReview(input:{event:$e}){clientMutationId}}"
        whole = "query=mutation($i:AddPullRequestReviewInput!){addPullRequestReview(input:$i){clientMutationId}}"
        for args, text in [
                (("pr", "review", "-a", "1", *R), None), (("pr", "review", "-ab", "x", "1", *R), None),
                (("pr", "review", "1", *R, "-rb", "x"), None), (("pr", *R, "review", "1", "-a"), None),
                (("-R", "example/one", "pr", "review", "1", "-a"), None), (("pr", "review", "--approve=true", "1", *R), None),
                (("pr", "review", "--comment", "--approve", "1", *R), None), (("pr", "review", "1", *R), None),
                (("pr", "review", "https://github.com/example/one/pull/1", "-a"), None), (("pr", "review", "-a"), None),
                (("api", REVIEWS, "-f", "event=APPROVE"), None), (("api", REVIEWS, "-fevent=REQUEST_CHANGES"), None),
                (("api", "-X", "POST", "/" + REVIEWS + "?event=APPROVE"), None),
                (("api", "https://api.github.com/" + REVIEWS, "-F", "event=APPROVE"), None),
                (("api", "repos/example/one/pulls/%31/revie%77s", "-f", "event=APPROVE"), None),
                (("api", REVIEWS + "/5/events", "-f", "event=APPROVE"), None),
                (("api", "repositories/5/pulls/1/reviews", "-f", "event=APPROVE"), None),
                (("api", REVIEWS, "--input", str(body)), None), (("api", REVIEWS, "-F", "event=@%s" % word), None),
                (("api", REVIEWS, "--input", "-"), body.read_text()), (("api", REVIEWS, "--input=-"), body.read_text()),
                (("api", REVIEWS, "-F", "event=@-"), "APPROVE"),
                (("api", REVIEWS, "--input", "-"), '{"event":"APPROVE","event":"COMMENT"}'),
                (("api", "graphql", "-f", mutation % "addPullRequestReview"), None),
                (("api", "graphql", "-f", mutation % "submitPullRequestReview"), None),
                (("api", "graphql", "-f", by_variable, "-f", "e=APPROVE"), None),
                (("api", "graphql", "-f", by_variable), None),
                (("api", "--method", "GET", REVIEWS, "-f", "event=APPROVE", "-X", "POST"), None),
                (("api", "-X", "PUT", "-H", "X-HTTP-Method-Override: POST", REVIEWS, "-f", "event=APPROVE"), None),
                (("-X", "POST", "api", REVIEWS, "-f", "event=APPROVE"), None),
                (("--approve=true", "pr", "review", "1", *R), None),
                (("--body=x", "pr", "review", "1", *R, "--approve"), None),
                (("api", "graphql", "--input", "-"), json.dumps(
                    {"query": whole[6:], "variables": {"i": {"event": "REQUEST_CHANGES"}}})),
                (("api", "graphql", "--input", "-"), json.dumps(
                    {"query": by_variable[6:].replace("!", ""), "variables": '{"e":"APPROVE"}'}))]:
            with self.subTest(args=args, text=text):
                self.refused(args, "yes", text=text)

    def test_a_gh_alias_is_checked_as_what_it_stands_for(self):
        conf = self.root / "home" / ".config" / "gh"
        conf.mkdir(parents=True)
        (conf / "config.yml").write_text(  # written by gh 2.92's `gh alias set`
            "version: 1\naliases:\n    co: pr checkout\n    ok: pr review $1 --approve\n"
            "    sh1: '!gh pr review \"$1\" -a | cat'\n    rv: pr review\n    multi: |-\n        pr review\n        -a\n"
            "    q: 'pr review -b \"it\'\'s: ok\" -a'\n    two: ok\n    say: pr review --comment\n    ls: '!gh pr list | cat'\n"
            "    post: api repos/example/one/pulls/1/reviews -f\n    in: api repos/example/one/pulls/1/reviews --input -\n"
            "    gq: api graphql --input -\n    any: '!gh pr review \"$@\"'\n    cm: '!gh pr review \"$1\" --comment -b \"$2\"'\n"
            "    mine: '!gh pr list --search \"review-requested:@me\" --json url | jq -r \".[].url\"'\n    last: \'pr review -a\'\n"
            "    sub: '!bash -c \"gh pr review $1 --approve\"'\n    out: '!echo \"$(gh pr review $1 --approve)\"'\n"
            "    quoted: '!echo \"`gh pr review $1 --approve`\"'\n    say2: '!bash -c \"gh pr comment $1 -b ok\"'\n# a comment\nbrowser:\n")
        for args in (("ok", "1"), ("rv", "1", "-a"), ("multi", "1"), ("q", "1"), ("two", "1"), ("last", "1"),
                     ("post", "event=APPROVE"), (*R, "last", "1")):
            with self.subTest(args=args):
                self.refused(args, "no recorded yes")
        for args in (("sh1", "1"), ("any", "1", "-a"), ("sub", "1"), ("out", "1"), ("quoted", "1")):
            with self.subTest(args=args):
                self.refused(args, "an alias for a shell command", "Run that `gh` command itself")
        self.refused(("in",), "no recorded yes", text='{"event":"APPROVE"}')
        for args, text in ((("co", "1"), None), (("say", "1", "-b", "approve"), None), (("rv", "1", "-cb", "x"), None),
                           (("ls",), None), (("say2", "1"), None), (("not-one", "1"), None), (("post", "event=COMMENT"), None),
                           (("mine",), None), (("cm", "1", "use -a here"), None), (("in",), '{"event":"COMMENT"}'),
                           (("gq",), '{"query":"query{viewer{login}}"}'), (("any", "1", "-cb", "x"), None)):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args, text=text), (0, 1), self.said)
        self.call()
        self.assertEqual(self.gh("ok", "1"), (0, 1), self.said)  # with the yes an alias posts too
        self.assertEqual(self.lines("posts")[-1][0], ["ok", "1"])
        self.clear()
        for text in ("aliases: {co: pr checkout, ok: pr review --approve}\n", "\"aliases\":\n    ok: pr review --approve\n",
                     "aliases: {co: pr checkout,\n    \"ok\": \"pr review --approve\"}\n",
                     "aliases: {\n  ok: 'pr review --approve'\n}\nbrowser:\n"):
            with self.subTest(text):
                (conf / "config.yml").write_text(text)
                self.refused(("ok", "1"), "no recorded yes")
                self.assertEqual(self.gh("co", "1"), (0, 1), self.said)

    def test_an_input_that_can_be_read_once_reaches_gh(self):
        def run(line):
            p = subprocess.run(["bash", "-c", line], env=dict(self.env, BASH_ENV=""), cwd=str(self.root), text=True,
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=LIMIT)
            self.said = p.stderr
            return p.returncode
        comment, query = '{"event":"COMMENT"}', "query{viewer{login}}"
        for line, sent in (("gh api %s --input <(printf %%s '%s')" % (REVIEWS, comment), comment),
                           ("gh api %s --input=<(printf %%s '%s')" % (REVIEWS, comment), comment),
                           ("gh api graphql -F query=@<(printf %%s '%s')" % query, query),
                           ("gh api graphql -iF query=@<(printf %%s '%s')" % query, query)):
            with self.subTest(line):
                self.assertEqual(run(line), 0, self.said)
                self.assertEqual(self.lines("posts")[-1][1], sent)
        self.assertEqual(run("gh pr review 1 -R example/one -c -b 'see a=@/dev/null'"), 0, self.said)
        self.assertEqual(self.lines("posts")[-1][0][-1], "see a=@/dev/null")  # a comment's own words
        self.assertEqual(run("gh api %s --input <(printf %%s '{\"event\":\"APPROVE\"}')" % REVIEWS), 3)
        self.assertIn("no recorded yes", self.said)
        self.assertEqual(list((self.root / "tmp").iterdir()), [])

    def test_a_comment_that_only_looks_like_stdin_does_not_wait_for_it(self):
        r, w = os.pipe()
        self.addCleanup(os.close, w)
        p = subprocess.Popen(["gh", "api", REVIEWS, "-f", "event=COMMENT", "-f", "body=@me"], env=self.env, stdin=r,
                             cwd=str(self.root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(r)
        self.assertEqual(p.wait(LIMIT), 0)

    def test_a_yes_lets_the_api_post_with_the_same_input(self):
        text = json.dumps({"event": "APPROVE", "body": "caf\u00e9\n", "commit_id": HEAD}) + "\n"
        self.call()
        self.assertEqual(self.gh("api", REVIEWS, "--input", "-", text=text), (0, 1), self.said)
        self.assertEqual(self.lines("posts")[-1], [["api", REVIEWS, "--input", "-"], text])
        self.assertEqual(list((self.root / "tmp").iterdir()), [])

    # ---- what stays the same
    def test_everything_else_goes_through_as_before(self):
        (self.state / "decisions.jsonl").mkdir()  # nothing below may need the record
        pending = "query=mutation($e:PullRequestReviewEvent){addPullRequestReview(input:{event:$e}){clientMutationId}}"
        question = "query=mutation{addPullRequestReview(input:{pullRequestId:\"x\",body:\"event: APPROVE\"}){clientMutationId}}"
        for args, text in [
                (("pr", "review", "1", *R, "--comment", "-b", "approve"), None), (("pr", "review", "1", *R, "-cb", "x"), None),
                (("pr", "review", "--help"), None), (("pr", "comment", "1", *R, "-b", "the pr review says approve"), None),
                (("pr", "comment", "1", *R, "-F", "-"), "my api review\n"), (("pr", "merge", "1", *R), None),
                (("pr", "ready", "1", *R), None), (("api", REVIEWS), None), (("api", REVIEWS + "/5"), None),
                (("api", REVIEWS, "-f", "event=COMMENT", "-f", "body=APPROVE"), None), (("api", REVIEWS, "-f", "body=x"), None),
                (("api", REVIEWS, "--input", "-"), '{"event":"COMMENT","body":"APPROVE"}'),
                (("api", "-X", "PUT", REVIEWS + "/5", "-f", "body=APPROVE"), None),
                (("api", "repos/example/one/pulls/1/comments/5/replies", "-f", "body=APPROVE this review"), None),
                (("api", "repos/example/one/pulls/1/requested_reviewers", "-f", "reviewers[]=x"), None),
                (("api", "graphql", "-f", "query=query{viewer{login}}"), None), (("api", "graphql", "-f", question), None),
                (("api", "graphql", "-f", pending), None),
                (("api", "graphql", "-f", "query=query{viewer{login}} # review", "-f", "variables=approve"), None),
                (("api", "graphql", "-f", "query=mutation{resolveReviewThread(input:{threadId:\"T\"}){clientMutationId}}"), None),
                (("issue", "comment", "1", *R, "-b", "x"), None), (("--version",), None)]:
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args, text=text), (0, 1), self.said)
                self.assertEqual((self.said, self.lines("posts")[-1]), ("err\n", [list(args), self.lines("posts")[-1][1]]))
                if text:
                    self.assertEqual(self.lines("posts")[-1][1], text)

    def test_ordinary_commands_start_no_check(self):
        (self.bin / "python3").write_text("#!/bin/sh\necho \"$*\" >> \"$BOX/pythons\"\nexec %s \"$@\"\n" % sys.executable)
        (self.bin / "python3").chmod(0o700)

        def checks():
            path = self.root / "pythons"
            return path.read_text().count("fleet_pr_verdict.py") if path.exists() else 0
        for args in (("pr", "comment", "1", *R, "-b", "x"), ("pr", "merge", "1", *R), ("pr", "view", "1"), ("api", "user"),
                     ("api", "graphql", "-f", "query=query{viewer{login}}"), ("pr", "edit", "1", *R, "--title", "x")):
            self.gh(*args)
            self.assertEqual(checks(), 0, args)
        self.gh(*APPROVE)
        self.assertEqual(checks(), 1)  # control

    def test_a_new_pr_labelled_review_is_still_recorded(self):
        (self.bin / "gh").write_text("#!/bin/sh\necho https://github.com/example/one/pull/7\n")
        for label in ("other", "review"):
            with self.subTest(label):
                p = subprocess.run(["gh", "pr", "create", "--title", "x", "--label", label, "--body", "b"], env=self.env,
                                   cwd=str(self.root), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=LIMIT)
                self.assertEqual(p.returncode, 0, p.stderr)
                ledger = self.state / "pr-ledger.jsonl"
                self.assertEqual(len(ledger.read_text().splitlines()), 1, p.stderr)
                ledger.unlink()

    def test_a_shell_that_is_no_lane_is_untouched(self):
        env = {k: v for k, v in self.env.items() if k != "FLEET_NAME"}
        self.assertEqual(self.gh(*APPROVE, env=env), (0, 1))

    def test_a_standing_grant_posts_its_own_review_only(self):
        import fleet_pr_verdict as V
        import fleet_pr_grant as G
        old = os.environ.get("FLEET_STATE")
        self.addCleanup(lambda: os.environ.pop("FLEET_STATE") if old is None else os.environ.update(FLEET_STATE=old))
        os.environ["FLEET_STATE"] = str(self.state)
        mark, other = "1" * 32, "2" * 32

        def body(marker, event="APPROVE", commit=HEAD):
            return json.dumps({"event": event, "commit_id": commit, "body": "x\n\n<!-- fleet-pr-grant:%s -->" % marker})
        args = ("api", "--hostname", "github.com", "--method", "POST", REVIEWS, "--input", "-")
        self.refused(args, "no recorded yes", text=body(mark))
        G.connect().close()
        db = sqlite3.connect(str(G.receipt_path()))
        cols = {r[1]: r for r in db.execute("PRAGMA table_info(actions)")}
        row = {k: ("" if "TEXT" in r[2].upper() else 0) for k, r in cols.items() if r[3] and r[4] is None}
        row.update(pr=PR, head=HEAD, event="APPROVE", marker=mark, outcome="started")
        with db:
            db.execute("INSERT INTO actions (%s) VALUES (%s)" % (",".join(row), ",".join("?" * len(row))), list(row.values()))
        self.assertEqual(self.gh(*args, text=body(mark)), (0, 1), self.said)
        for wrong in (body(other), body(mark, event="REQUEST_CHANGES"), body(mark, commit=OLD)):
            self.refused(args, text=wrong)
        with db:
            db.execute("UPDATE actions SET outcome = 'succeeded'")
        db.close()
        self.refused(args, text=body(mark))
        self.assertEqual(V.MARKER.search(G.marked_body("x", mark))[1], mark)  # the mark a grant really writes


if __name__ == "__main__":
    unittest.main()
