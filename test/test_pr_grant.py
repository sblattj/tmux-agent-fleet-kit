"""Exercise the real fleet dispatch with isolated state and a fake gh executable."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


FLEET = Path(__file__).resolve().parents[1] / "bin" / "fleet"
PR = "example-lab/fixture#12"
REPO = "repos/example-lab/fixture"
BASE = "release/v1"
HEAD = "a" * 40
NEXT = "b" * 40
THEN = "2026-01-01T00:00:00Z"
YES = "Yes, grant standing PR actions"


FAKE = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

cfg = json.loads(Path(os.environ["FIXTURE"]).read_text())
assert sys.argv[1:5] == ["api", "--hostname", "github.com", "--method"], sys.argv
method, endpoint = sys.argv[5], sys.argv[8]
assert "--admin" not in sys.argv
data = json.load(sys.stdin) if "--input" in sys.argv else None
with Path(os.environ["REQUESTS"]).open("a") as f:
    print(json.dumps([method, endpoint, data]), file=f)

if cfg.get("hold") == endpoint:
    Path(os.environ["READY"]).touch()
    deadline = time.monotonic() + 4
    while not Path(os.environ["RELEASE"]).exists():
        if time.monotonic() > deadline:
            sys.exit("fake host timed out")
        time.sleep(.02)

key = method + " " + endpoint
if key in cfg.get("failures", {}):
    print("gh: rules violation (HTTP %s)" % cfg["failures"][key], file=sys.stderr)
    sys.exit(1)
if key not in cfg["responses"]:
    sys.exit("unexpected request: " + key)
response = cfg["responses"][key]
print(json.dumps(response))
"""


class GrantCLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pr-grant-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        fake = self.root / "gh"
        fake.write_text(FAKE)
        fake.chmod(0o700)
        self.fixture = self.root / "fixture"
        self.requests = self.root / "requests"
        self.ready = self.root / "ready"
        self.release = self.root / "release"
        self.body = self.root / "body"
        self.body.write_text("Please add an assertion for the empty response.")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "GH_"))}
        self.env.update(PATH=f"{self.root}:{os.environ['PATH']}", FLEET_STATE=str(self.state),
                        FIXTURE=str(self.fixture), REQUESTS=str(self.requests), READY=str(self.ready),
                        RELEASE=str(self.release))
        self.responses = {}
        self.failures = {}
        self.pr_path = f"{REPO}/pulls/12"
        self.rules_path = f"{REPO}/rules/branches/release%2Fv1?per_page=100"
        self.events_path = f"{REPO}/issues/12/events?per_page=100"
        self.set_pr()
        self.responses[f"GET {self.events_path}"] = [[]]
        self.responses[f"GET {self.rules_path}"] = [[]]
        self.responses[f"GET {REPO}"] = {"fork": False}
        self.responses[f"GET {REPO}/rulesets?includes_parents=true&targets=push&per_page=100"] = [[]]

    def set_pr(self, head=HEAD, state="open", pr_id=34):
        self.responses[f"GET {self.pr_path}"] = {
            "id": pr_id, "number": 12, "state": state, "head": {"sha": head},
            "base": {"ref": BASE, "repo": {"full_name": PR.split("#")[0]}},
        }

    def answer(self, call="Q1", words="Yes", by="DECIDE", at=THEN, key=PR, **changes):
        with (self.state / "decisions.jsonl").open("a") as f:
            record = {"id": call, "status": "answered", "answer": words, "answeredAt": at,
                      "question": f"Authorize standing PR actions for {key} until stopped or closed?",
                      "options": [{"letter": "a", "text": YES}]}
            print(json.dumps(dict(record, **changes)), file=f)
        with (self.state / "decisions-log.jsonl").open("a") as f:
            print(json.dumps({"id": call, "at": at, "verbatim": words, "by": by}), file=f)

    def configure(self, **extra):
        self.fixture.write_text(json.dumps(dict(responses=self.responses, failures=self.failures, **extra)))

    def cli(self, *args, error=None, env=None):
        self.configure()
        result = subprocess.run([str(FLEET), "pr-grant", *args], env=dict(self.env, **(env or {})),
                                text=True, capture_output=True, timeout=8)
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def grant(self):
        self.answer()
        self.assertEqual(self.cli("grant", PR.upper(), "--call", "Q1")["state"], "active")

    def mutations(self):
        if not self.requests.exists():
            return []
        return [r for r in map(json.loads, self.requests.read_text().splitlines()) if r[0] != "GET"]

    def test_scope_answer_source_revision_and_verbatim(self):
        self.answer("Q1", by="worker")
        self.cli("grant", PR, "--call", "Q1", error="explicit current grant")
        self.answer("Q2", words="No")
        self.cli("grant", PR, "--call", "Q2", error="explicit current grant")
        self.answer("Q3", key="example-lab/fixture#13")
        self.cli("grant", PR, "--call", "Q3", error="no answered standing grant")
        self.answer("Q4", rev=2, answeredRev=1)
        self.cli("grant", PR, "--call", "Q4", error="previous call revision")
        self.answer("Q5", words="a: " + YES)
        with (self.state / "decisions-log.jsonl").open("a") as f:
            print(json.dumps({"id": "Q5", "at": THEN, "asker": "lane", "verbatim": "a", "relayedTo": ["lane"]}), file=f)
        self.cli("grant", PR, "--call", "Q5")
        row = self.cli("status", PR)
        self.assertEqual((row["call"], row["words"], row["answered_at"]), ("Q5", "a", THEN))
        self.assertEqual(self.state.joinpath("pr-grants.sqlite3").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.mutations(), [])

    def test_operator_pick_flows_into_grant(self):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        row = {"id": "Q1", "from": "fixture-lane", "at": at, "status": "open",
               "question": f"Authorize standing PR actions for {PR} until stopped or closed?",
               "options": [YES, "Decline the grant"]}
        (self.state / "decisions.jsonl").write_text(json.dumps(row) + "\n")
        cmd = [str(FLEET), "decisions", "pick", "Q1", "a"]
        result = subprocess.run(cmd, env=dict(self.env, FLEET_ROLE="worker"),
                                capture_output=True, text=True, timeout=8)
        self.assertNotEqual(result.returncode, 0)
        self.cli("grant", PR, "--call", "Q1", error="no answered standing grant")
        result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.cli("grant", PR, "--call", "Q1")
        self.assertEqual(self.cli("status", PR)["words"], "a")

    def test_actions_cover_later_head_and_log_across_processes(self):
        comment = f"{REPO}/issues/12/comments"
        reply = f"{self.pr_path}/comments/24/replies"
        reviews = f"{self.pr_path}/reviews"
        self.responses[f"POST {comment}"] = {"id": 41}
        self.responses[f"POST {reply}"] = {"id": 42}
        self.responses[f"POST {reviews}"] = {"id": 43, "commit_id": NEXT}
        body = str(self.body)
        self.cli("run", PR, "comment", "--body-file", body, error="no active")
        self.grant()
        self.cli("run", PR, "comment", "--body-file", body)
        self.set_pr(NEXT)
        self.cli("run", "example-lab/fixture#13", "approve", error="no active")
        self.cli("run", PR, "reply", "--comment-id", "24", "--body-file", body)
        self.cli("run", PR, "review", "--event", "REQUEST_CHANGES", "--body-file", body)
        self.cli("run", PR, "approve", "--head", HEAD, error="differs from the head")
        self.cli("run", PR, "approve", "--head", NEXT)
        self.cli("run", PR, "nudge", error="invalid choice")
        self.body.write_text("@reviewer please review")
        self.cli("run", PR, "comment", "--body-file", body, error="mention notifications")
        actions = self.cli("log", PR)
        self.assertEqual([(r["call"], r["action"], r["head"], r["outcome"]) for r in actions],
                         [("Q1", action, sha, "succeeded") for action, sha in
                          [("comment", HEAD), ("reply", NEXT), ("review", NEXT), ("approve", NEXT)]])
        self.assertEqual([(r[1], r[2].get("event"), r[2].get("commit_id")) for r in self.mutations()],
                         [(comment, None, None), (reply, None, None),
                          (reviews, "REQUEST_CHANGES", NEXT), (reviews, "APPROVE", NEXT)])

    def test_stop_during_host_read_prevents_write(self):
        self.grant()
        self.configure(hold=self.events_path)
        command = [str(FLEET), "pr-grant", "run", PR, "approve"]
        with subprocess.Popen(command, env=self.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as pending:
            try:
                deadline = time.monotonic() + 3
                while not self.ready.exists() and pending.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.ready.exists())
                self.cli("stop", PR, error="operator or DECIDE", env={"FLEET_NAME": "worker", "FLEET_ROLE": "worker"})
                self.assertEqual(self.cli("stop", PR)["state"], "stopped")
            finally:
                self.release.touch()
            _, err = pending.communicate(timeout=5)
            self.assertNotEqual(pending.returncode, 0)
            self.assertIn("no active PR grant", err)
        self.assertEqual(self.cli("status", PR)["state"], "stopped")
        self.cli("grant", PR, "--call", "Q1", error="predates the stop")
        self.answer("Q2", at="2099-01-01T00:00:00Z")
        self.assertEqual(self.cli("grant", PR, "--call", "Q2")["state"], "active")
        self.assertEqual(self.mutations(), [])

    def test_closed_and_reopened_prs_end_grant(self):
        self.grant()
        self.responses[f"GET {self.events_path}"] = [
            [{"event": "closed", "created_at": "2025-12-01T00:00:00Z"}],
            [{"event": "closed", "created_at": "2026-01-02T00:00:00Z"},
             {"event": "reopened", "created_at": "2026-01-03T00:00:00Z"}],
        ]
        self.cli("run", PR, "approve", error="closed after the grant answer")
        self.assertEqual(self.cli("status", PR)["state"], "closed")
        self.answer("Q2", at="2026-01-04T00:00:00Z")
        self.cli("grant", PR, "--call", "Q2")
        self.set_pr(state="closed")
        self.cli("run", PR, "approve", error="PR has closed")
        self.set_pr()
        self.cli("run", PR, "approve", error="no active PR grant")
        self.assertEqual(self.mutations(), [])

    def test_grant_cannot_be_reused_for_replacement_pr_at_same_address(self):
        self.grant()
        self.assertEqual(self.cli("status", PR)["pr_id"], 34)
        self.set_pr(pr_id=90)
        self.cli("run", PR, "approve", error="different PR at this address")
        self.assertEqual(self.cli("status", PR)["state"], "closed")
        self.assertEqual(self.mutations(), [])

    def test_ruleset_denials_on_merge_and_base_update(self):
        self.grant()
        self.set_pr(NEXT)
        self.responses[f"GET {self.rules_path}"] = [[{"type": "pull_request", "ruleset_id": 52}]]
        rule = f"{REPO}/rulesets/52?includes_parents=true"
        ref = f"{REPO}/git/refs/heads/{BASE}"
        merge = f"{self.pr_path}/merge"
        self.responses[f"GET {rule}"] = {"id": 52, "enforcement": "active", "bypass_actors": [{"actor_type": "RepositoryRole"}]}
        self.cli("run", PR, "push-base", error="without bypass")
        self.cli("run", PR, "merge", "--method", "squash", error="without bypass")
        self.assertEqual(self.mutations(), [])
        self.responses[f"GET {rule}"]["bypass_actors"] = []
        self.failures[f"GET {self.rules_path}"] = 503
        self.cli("run", PR, "push-base", error="HTTP 503")
        self.cli("run", PR, "merge", "--method", "squash", error="HTTP 503")
        self.assertEqual(self.mutations(), [])
        del self.failures[f"GET {self.rules_path}"]
        self.failures.update({f"PATCH {ref}": 422, f"PUT {merge}": 405})
        self.cli("run", PR, "push-base", error="rules violation (HTTP 422)")
        self.cli("run", PR, "merge", "--method", "squash", error="rules violation (HTTP 405)")
        self.assertEqual(self.mutations(), [
            ["PATCH", ref, {"sha": NEXT, "force": False}],
            ["PUT", merge, {"sha": NEXT, "merge_method": "squash", "bypass_rules": False}],
        ])
        self.assertEqual([(r["rulesets"], r["outcome"]) for r in self.cli("log", PR)],
                         [([52], "rejected"), ([52], "rejected")])
        self.failures.clear()
        self.responses[f"PATCH {ref}"] = {"ref": f"refs/heads/{BASE}", "object": {"sha": NEXT}}
        self.responses[f"PUT {merge}"] = {"merged": True, "sha": HEAD}
        self.cli("run", PR, "push-base")
        self.cli("run", PR, "merge", "--method", "squash")
        self.assertEqual(self.cli("status", PR)["state"], "closed")

    def test_empty_rules_allow_base_update_and_merge_but_ambiguous_rules_do_not(self):
        self.grant()
        self.responses[f"GET {self.rules_path}"] = [{"message": "not a paginated rules result"}]
        self.cli("run", PR, "push-base", error="unreadable response")
        self.cli("run", PR, "merge", "--method", "squash", error="unreadable response")
        self.assertEqual(self.mutations(), [])
        self.responses[f"GET {self.rules_path}"] = [[]]
        self.responses[f"GET {REPO}"] = {}
        self.cli("run", PR, "push-base", error="did not confirm the push ruleset source")
        self.cli("run", PR, "merge", "--method", "squash", error="did not confirm the push ruleset source")
        self.assertEqual(self.mutations(), [])
        self.responses[f"GET {REPO}"] = {"fork": False}
        ref = f"{REPO}/git/refs/heads/{BASE}"
        merge = f"{self.pr_path}/merge"
        self.responses[f"PATCH {ref}"] = {"ref": f"refs/heads/{BASE}", "object": {"sha": HEAD}}
        self.responses[f"PUT {merge}"] = {"merged": True, "sha": NEXT}
        self.cli("run", PR, "push-base")
        self.cli("run", PR, "merge", "--method", "squash")
        self.assertEqual([(r["rulesets"], r["outcome"]) for r in self.cli("log", PR)],
                         [([], "succeeded"), ([], "succeeded")])

    def test_fork_push_ruleset_must_be_verified(self):
        self.grant()
        self.responses[f"GET {self.rules_path}"] = [[{"type": "pull_request", "ruleset_id": 52}]]
        self.responses[f"GET {REPO}/rulesets/52?includes_parents=true"] = {
            "id": 52, "enforcement": "active", "bypass_actors": [],
        }
        source = "repos/example-root/upstream"
        self.responses[f"GET {REPO}"] = {"fork": True, "source": {"full_name": "example-root/upstream"}}
        sets = f"{source}/rulesets?includes_parents=true&targets=push&per_page=100"
        rule = f"{source}/rulesets/86?includes_parents=true"
        self.responses[f"GET {sets}"] = [[{"id": 86, "enforcement": "active"}]]
        self.responses[f"GET {rule}"] = {"id": 86, "enforcement": "active"}
        self.cli("run", PR, "push-base", error="without bypass")
        self.assertEqual(self.mutations(), [])
        self.responses[f"GET {sets}"] = [[]]
        ref = f"{REPO}/git/refs/heads/{BASE}"
        self.responses[f"PATCH {ref}"] = {"ref": f"refs/heads/{BASE}", "object": {"sha": HEAD}}
        self.cli("run", PR, "push-base")
        self.assertEqual(self.cli("log", PR)[0]["rulesets"], [52])

    def test_unconfirmed_action_stays_auditable(self):
        self.grant()
        self.failures[f"POST {self.pr_path}/reviews"] = 503
        self.cli("run", PR, "approve", error="unknown")
        receipt, = self.cli("log", PR)
        self.assertEqual((receipt["outcome"], receipt["head"], receipt["call"]), ("unknown", HEAD, "Q1"))


if __name__ == "__main__":
    unittest.main()
