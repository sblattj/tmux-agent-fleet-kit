"""A lane's approval, or request for changes, on a GitHub PR needs the human's recorded yes for it (issue #1192).

The real gh wrapper (lib/pr-shim/gh) runs in front of a stand-in for GitHub's gh, on made-up calls."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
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
    if not (s / "pr.json").exists():
        sys.exit("no pull requests found")
    print((s / "pr.json").read_text())
    sys.exit(0)
stdin = sys.stdin.read() if "-" in a or "--input=-" in a or any(x.endswith("@-") for x in a) else None
with (s / "posts").open("a") as f:
    f.write(json.dumps([a, stdin]) + "\n")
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

    def call(self, did="Q1", act="approve", ref=PR, head=HEAD, by="DECIDE", log=True, **changes):
        row = {"id": did, "status": "answered", "question": "Post it?", "answer": "a", "answeredAt": THEN, "rev": 1,
               "answeredRev": 1, "answerKind": "pick", "via": "ui", "answerFrontend": "cli",
               "subject": {"ref": ref, "headSha": head},
               "options": [{"letter": "a", "text": "Post it", "action": act}, {"letter": "b", "text": "Leave it"}]}
        row["shownVersion"] = sha256(did.encode()).hexdigest()[:32]
        row.update(changes)
        row["answerDelivery"] = {"key": "delivery-" + did, "from": by, "text": row["answer"], "pending": []}
        line = {"id": did, "at": THEN, "verbatim": row["answer"], "by": by, "via": "ui", "frontend": "cli", "kind": "pick",
                "shownVersion": row["shownVersion"], "answeredRev": 1, "deliveryId": "delivery-" + did}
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

    def test_a_failed_post_gives_the_yes_back(self):
        self.call()
        (self.root / "gh-rc").write_text("4")
        self.assertEqual(self.gh(*APPROVE), (4, 1))
        (self.root / "gh-rc").unlink()
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

    def test_a_post_whose_end_was_not_seen_is_not_sent_again(self):
        self.call()
        (self.state / "pr-verdicts.jsonl").write_text(json.dumps({"call": "Q1", "state": "started"}) + "\n")
        self.refused(APPROVE, "look at the PR on GitHub")

    def test_a_second_yes_covers_a_second_review(self):
        self.call("Q1")
        self.assertEqual(self.gh(*APPROVE), (0, 1))
        self.call("Q2")
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)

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
                 "another host": (dict(subject={"ref": PR, "headSha": HEAD, "host": "bitbucket"}), "")}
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
                 "no log line": (dict(log=False), "")}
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

    def test_a_damaged_line_is_named(self):
        (self.state / "decisions.jsonl").write_text("{broken\n")
        self.refused(APPROVE, "1 line of the record can't be read")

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
                (("api", "graphql", "--input", "-"), json.dumps(
                    {"query": whole[6:], "variables": {"i": {"event": "REQUEST_CHANGES"}}}))]:
            with self.subTest(args=args, text=text):
                self.refused(args, "yes", text=text)

    def test_a_gh_alias_for_one_of_the_two_acts_is_refused(self):
        conf = self.root / "home" / ".config" / "gh"
        conf.mkdir(parents=True)
        (conf / "config.yml").write_text(  # written by gh 2.92's `gh alias set`
            "version: 1\naliases:\n    co: pr checkout\n    ok: pr review $1 --approve\n"
            "    sh1: '!gh pr review \"$1\" -a | cat'\n    rv: pr review\n    multi: |-\n        pr review\n        -a\n"
            "    q: 'pr review -b \"it\'\'s: ok\" -a'\n    two: ok\n    say: pr review --comment\n    ls: '!gh pr list | cat'\n"
            "    post: api repos/example/one/pulls/1/reviews -f\n    last: \'pr review -a\'\n# a comment\nbrowser:\n")
        self.call()
        for args in (("ok", "1"), ("sh1", "1"), ("rv", "1", "-a"), ("multi", "1"), ("q", "1"), ("two", "1"), ("last", "1"),
                     ("post", "event=APPROVE")):
            with self.subTest(args=args):
                self.refused(args, "`gh %s` is an alias" % args[0], "Run the command it stands for")
        for args in (("co", "1"), ("say", "1", "-b", "approve"), ("rv", "1", "-cb", "x"), ("ls",), ("not-one", "1"),
                     ("post", "event=COMMENT")):
            with self.subTest(args=args):
                self.assertEqual(self.gh(*args), (0, 1), self.said)
        self.assertEqual(self.gh(*APPROVE), (0, 1), self.said)  # the yes was still there

    def test_a_yes_lets_the_api_post_with_the_same_input(self):
        text = json.dumps({"event": "APPROVE", "body": "caf\u00e9\n", "commit_id": HEAD}) + "\n"
        self.call()
        self.assertEqual(self.gh("api", REVIEWS, "--input", "-", text=text), (0, 1), self.said)
        self.assertEqual(self.lines("posts")[-1], [["api", REVIEWS, "--input", "-"], text])
        self.assertEqual(list((self.root / "tmp").iterdir()), [])

    # ---- what stays the same
    def test_everything_else_goes_through_as_before(self):
        (self.state / "decisions.jsonl").mkdir()  # nothing below may need the record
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
