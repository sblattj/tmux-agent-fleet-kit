"""Exercise the real fleet dispatch with isolated state and a fake gh executable."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch



FLEET = Path(__file__).resolve().parents[1] / "bin" / "fleet"
sys.path.insert(0, str(FLEET.parents[1] / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_mesh as mesh
import fleet_pr_grant as pr_grant
from fleet_pr_grant import GitHub, HostError
from fleet_revisions import apply_revision
from loopback_httpd import Server
from lane_env import run_as_person

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them


PR = "example-lab/fixture#12"
REPO = "repos/example-lab/fixture"
BASE = "release/v1"
LIMIT = 60  # seconds for one command; a locked database alone takes 5 of them, more on a busy machine
HEAD = "a" * 40
NEXT = "b" * 40
THEN = "2026-01-01T00:00:00Z"
YES = "Yes, grant standing PR actions"
POSTER = {"id": 31}


FAKE = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

cfg = json.loads(Path(os.environ["FIXTURE"]).read_text())
assert os.environ["GH_HOST"] == "github.com"
args = sys.argv[1:]
if "--repo" in args:
    owner = args[args.index("--repo") + 1].split("/")[0]
elif args[-1] == "user":
    assert Path.cwd() == Path("/")
    # An owner-aware wrapper tries the current Git remote before GH_OWNER.
    if os.environ.get("GIT_DIR"):
        import subprocess
        remote = subprocess.check_output(["git", "remote", "get-url", "origin"], text=True)
        owner = remote.split("/")[-2]
        if owner == "other-owner":
            print(json.dumps({"id": 78}))
            sys.exit(0)
    owner = os.environ["GH_OWNER"]
elif args[:2] == ["api", "graphql"]:
    owner = next(arg.split("=", 1)[1] for arg in args if arg.startswith("owner="))
else:
    owner = next(arg.split("/")[1] for arg in args if arg.startswith("repos/"))
if any(arg.startswith("repos/example-root/upstream/rulesets") for arg in args):
    assert owner == "example-root", args
else:
    assert owner == "example-lab", args
if sys.argv[1:3] == ["pr", "view"]:
    assert sys.argv[3:7] == ["12", "--repo", "example-lab/fixture", "--json"]
    print(json.dumps(cfg["merge_view"]))
    sys.exit(0)
if sys.argv[1:3] == ["pr", "checks"]:
    assert "--required" in sys.argv
    print(json.dumps(cfg["required_checks"]))
    sys.exit(0)
if sys.argv[1:3] == ["api", "graphql"]:
    assert "branch=release/v1" in sys.argv
    print(json.dumps(cfg["queue"]))
    sys.exit(0)
assert os.environ["GH_DEBUG"] == ""
assert sys.argv[1:5] == ["api", "--hostname", "github.com", "--method"], sys.argv
method, endpoint = sys.argv[5], sys.argv[8]
assert "--admin" not in sys.argv
data = json.load(sys.stdin) if "--input" in sys.argv else None
with Path(os.environ["REQUESTS"]).open("a") as f:
    print(json.dumps([method, endpoint, data]), file=f)

if cfg.get("hold") == endpoint:
    Path(os.environ["READY"]).touch()
    deadline = time.monotonic() + 15  # below the 20 s that the command gives gh
    while not Path(os.environ["RELEASE"]).exists():
        if time.monotonic() > deadline:
            sys.exit("fake host timed out")
        time.sleep(.02)

key = method + " " + endpoint
if key in cfg.get("failures", {}):
    failure = cfg["failures"][key]
    print(failure if isinstance(failure, str) else "gh: rules violation (HTTP %s)" % failure, file=sys.stderr)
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
        self.env["TMUX_TMPDIR"] = str(self.root)  # its own tmux folder, never the live fleet's
        self.env.update(PATH=f"{self.root}:{os.environ['PATH']}", FLEET_STATE=str(self.state),
                        GH_HOST="elsewhere.invalid", FIXTURE=str(self.fixture), REQUESTS=str(self.requests), READY=str(self.ready),
                        RELEASE=str(self.release))
        self.responses = {"GET user": POSTER}
        self.failures = {}
        self.pr_path = f"{REPO}/pulls/12"
        self.rules_path = f"{REPO}/rules/branches/release%2Fv1?per_page=100"
        self.events_path = f"{REPO}/issues/12/events?per_page=100"
        self.branch_path = f"{REPO}/branches/release%2Fv1"
        self.responses[f"GET {self.branch_path}"] = {
            "name": BASE, "protected": False, "protection": {"enabled": False},
        }
        self.queue = {"data": {"repository": {"mergeQueue": None}}}
        self.required_checks = []
        self.merge_view = {"state": "OPEN", "isDraft": False, "headRefOid": HEAD, "baseRefName": BASE,
                           "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED"}
        self.set_pr()
        self.responses[f"GET {self.events_path}"] = [[]]
        self.responses[f"GET {self.rules_path}"] = [[]]
        self.responses[f"GET {REPO}"] = {"fork": False}
        self.responses[f"GET {REPO}/rulesets?includes_parents=true&targets=push&per_page=100"] = [[]]

    def set_pr(self, head=HEAD, state="open", pr_id=34):
        self.responses[f"GET {self.pr_path}"] = {
            "id": pr_id, "number": 12, "state": state, "merged": False, "head": {"sha": head},
            "base": {"ref": BASE, "repo": {"full_name": PR.split("#")[0]}},
        }

    def bound_pick(self, call, by="DECIDE", via="ui", frontend="cli"):
        token = sha256(json.dumps(call, sort_keys=True).encode()).hexdigest()[:32]
        delivery_id = "delivery-" + call["id"]
        call = dict(call, shownVersion=token, answerKind="pick", via=via, answerFrontend=frontend,
                    answerDelivery={"key": delivery_id, "from": by, "text": call["answer"], "pending": []})
        log = {"id": call["id"], "at": call["answeredAt"], "verbatim": call["answer"], "by": by,
               "via": via, "frontend": frontend, "kind": "pick", "shownVersion": token,
               "answeredRev": call["answeredRev"], "deliveryId": delivery_id}
        return call, log

    def answer(self, call="Q1", words="Yes", by="DECIDE", at=THEN, key=PR, **changes):
        record = {"id": call, "status": "answered", "answer": words, "answeredAt": at, "answeredRev": 1,
                  "question": f"Authorize standing PR actions for {key} until stopped or closed?",
                  "options": [{"letter": "a", "text": YES}]}
        record, log = self.bound_pick(dict(record, **changes), by=by)
        with (self.state / "decisions.jsonl").open("a") as f:
            print(json.dumps(record), file=f)
        with (self.state / "decisions-log.jsonl").open("a") as f:
            print(json.dumps(log), file=f)

    def configure(self, **extra):
        self.fixture.write_text(json.dumps(dict(responses=self.responses, failures=self.failures, merge_view=self.merge_view,
                                                queue=self.queue, required_checks=self.required_checks, **extra)))

    def cli(self, *args, error=None, env=None):
        self.configure()
        if args[0] == "run" and "--request-id" not in args:
            args += ("--request-id", sha256(json.dumps(args).encode()).hexdigest())
        result = subprocess.run([str(FLEET), "pr-grant", *args], env=dict(self.env, **(env or {})),
                                text=True, capture_output=True, timeout=LIMIT)
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def grant(self):
        self.answer()
        self.assertEqual(self.cli("grant", PR.upper(), "--call", "Q1")["state"], "active")

    def test_an_answer_given_elsewhere_never_grants(self):
        elsewhere = {"by": "answered-elsewhere", "kind": "answered-elsewhere", "where": "unknown", "elsewhereId": "e1"}
        rows = {"given": dict(elsewhere, how="given"), "derived": dict(elsewhere, how="derived", derivedFrom="Q9"),
                "unknown": dict(elsewhere, how="unknown"),
                "taken back": dict(elsewhere, how="given", takenBack=True),
                "one mark on a signed row": {"elsewhereId": "e1"},
                "unknown kind": {"kind": "made-up"}, "damaged kind": {"kind": None}}
        calls, log = self.state / "decisions.jsonl", self.state / "decisions-log.jsonl"
        self.answer()
        call, line = json.loads(calls.read_text()), json.loads(log.read_text())
        for status in ("answered", "answered-elsewhere"):
            for name, change in rows.items():
                with self.subTest(row=name, status=status):
                    calls.write_text(json.dumps(dict(call, status=status)) + "\n")
                    log.write_text(json.dumps(dict(line, **change)) + "\n")
                    error = ("no answered standing grant" if status != "answered" else "explicit current grant"
                             if name.startswith("one mark") else "missing a matching shown version")
                    self.cli("grant", PR, "--call", "Q1", error=error)
        calls.write_text(json.dumps(dict(call, status="answered-elsewhere")) + "\n")
        log.write_text(json.dumps(line) + "\n")
        self.cli("grant", PR, "--call", "Q1", error="no answered standing grant")  # a typed line left from before the call was reopened
        calls.write_text(json.dumps(call) + "\n")
        self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")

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
        self.answer("Q5", words="a: " + YES, at="2026-01-02T00:00:00Z")
        self.cli("grant", PR, "--call", "Q5")
        row = self.cli("status", PR)
        self.assertEqual((row["call"], row["words"], row["answered_at"]), ("Q5", "a", "2026-01-02T00:00:00Z"))
        self.assertEqual(self.state.joinpath("pr-grants.sqlite3").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.mutations(), [])

    def decisions(self, *args, **env):
        return subprocess.run([str(FLEET), "decisions", *args], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=LIMIT, check=True).stdout

    def reset_grant_records(self):
        for name in ("decisions.jsonl", "decisions-log.jsonl", "pr-grants.sqlite3", "pr-grant-authority.sqlite3"):
            (self.state / name).unlink(missing_ok=True)

    def open_grant_call(self, subject=None):
        script = """
import json
import sys
from unittest.mock import patch
import fleet_mesh as mesh

with patch.object(mesh, 'deliver', return_value='local fixture'):
    mesh.t_decision_open(json.loads(sys.argv[1]))
print(mesh.decision_version(mesh.decisions()[0]))
"""
        args = {"question": f"Authorize standing PR actions for {PR} until stopped or closed?",
                "options": [YES, "Decline the grant"]}
        if subject is not None:
            args["subject"] = subject
        lib = str(FLEET.parents[1] / "lib")
        return subprocess.run([sys.executable, "-c", script, json.dumps(args)],
                              env=dict(self.env, PYTHONPATH=lib, FLEET_NAME="fixture-lane"),
                              capture_output=True, text=True, timeout=LIMIT, check=True).stdout.strip()

    def pick_grant_call(self, subject=None):
        token = self.open_grant_call(subject)
        self.decisions("pick", "Q1", "--version", token, "a")

    def test_subject_host_and_ref_bind_grant_to_the_github_pr(self):
        seen = []

        class Bitbucket(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                payload = json.dumps({"state": "OPEN", "source": {"commit": {"hash": HEAD}}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        with Server(("127.0.0.1", 0), Bitbucket) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                watch = self.state / "watch.json"
                bitbucket = {"kind": "bitbucket", "name": "bb", "repos": ["example-lab/fixture", "other-org/other"],
                             "api": f"http://127.0.0.1:{server.server_port}"}
                wrong_ref = "other-org/other#99"
                for fields, expected, reads in (
                    ({"ref": PR}, "does not resolve to github.com", 2),
                    ({"ref": PR, "host": "bb"}, "does not resolve to github.com", 2),
                    ({"ref": PR, "headSha": HEAD, "state": "open"}, "subject has no recorded host", 1),
                    ({"ref": wrong_ref}, "subject does not match", 2),
                ):
                    with self.subTest(subject=fields):
                        self.reset_grant_records()
                        watch.write_text(json.dumps({"prSweep": {"hosts": [bitbucket]}}))
                        seen.clear()
                        self.pick_grant_call(fields)
                        self.assertEqual(seen, ["/repositories/" + fields["ref"].replace("#", "/pullrequests/")] * reads)
                        if "headSha" in fields:
                            watch.unlink()
                        self.cli("grant", PR, "--call", "Q1", error=expected)
            finally:
                server.shutdown()
                thread.join()
        self.assertFalse(self.requests.exists())

    def test_unpinned_grant_refuses_non_github_ambiguous_and_unreadable_host(self):
        watch = self.state / "watch.json"
        bb = {"kind": "bitbucket", "name": "bb", "repos": ["example-lab/fixture"]}
        gh = {"kind": "github", "name": "gh", "repos": ["example-lab/fixture"]}
        for index, (config, error) in enumerate((
            (json.dumps({"prSweep": {"hosts": [bb]}}), "does not resolve to github.com"),
            (json.dumps({"prSweep": {"hosts": [bb, gh]}}), "cannot resolve the grant PR host"),
            ("{", "cannot read PR host configuration"),
            ('{"prSweep":{"hosts":"invalid"}}', "cannot read PR host configuration"),
        ), 1):
            with self.subTest(config=config):
                call = f"Q{index}"
                watch.write_text(config)
                self.answer(call)
                self.cli("grant", PR, "--call", call, error=error)
        self.assertFalse(self.requests.exists())

    def test_github_grant_host_stays_pinned_after_configuration_changes(self):
        watch = self.state / "watch.json"
        bb = {"kind": "bitbucket", "name": "bb", "repos": ["example-lab/fixture"]}
        gh = {"kind": "github", "name": "gh", "repos": ["example-lab/fixture"]}
        watch.write_text(json.dumps({"prSweep": {"hosts": [bb, gh]}}))
        self.answer(subject={"ref": PR, "host": "github", "headSha": HEAD, "state": "open"})
        self.cli("grant", PR, "--call", "Q1")
        watch.write_text(json.dumps({"prSweep": {"hosts": [bb]}}))
        endpoint = f"{REPO}/issues/12/comments"
        self.responses[f"POST {endpoint}"] = {"id": 7}
        self.assertEqual(self.cli("run", PR, "comment", "--body-file", str(self.body))["host_id"], "7")
        self.assertEqual([(method, path) for method, path, _ in self.mutations()], [("POST", endpoint)])

    def test_real_github_pick_grants_with_and_without_subject(self):
        subject_reader = self.root / "subject-reader"
        subject_reader.write_text("""#!/usr/bin/env python3
import json
import sys
assert sys.argv[1:] == ["pr", "view", "12", "-R", "example-lab/fixture",
                        "--json", "headRefOid,state,reviewDecision,updatedAt"]
print(json.dumps({"headRefOid": "a" * 40, "state": "OPEN", "reviewDecision": ""}))
""")
        subject_reader.chmod(0o700)
        self.env["FLEET_GH_BIN"] = str(subject_reader)
        for subject in (None, {"ref": PR}, {"ref": PR, "headSha": HEAD, "state": "open", "host": "github"}):
            with self.subTest(subject=subject):
                self.reset_grant_records()
                self.pick_grant_call(subject)
                self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")

    def test_github_grant_refuses_unresolved_subject_host(self):
        self.answer(subject={"ref": PR, "headSha": HEAD, "host": "missing-host"})
        self.cli("grant", PR, "--call", "Q1", error="cannot resolve the grant PR host")

    def test_unrelated_decision_log_damage_does_not_block_grants(self):
        damage = (b'[]', b'["Q1"]', b'"hi"', b'7', b'null', b'\xff', b'{"amend":true}', b'{"id":"Q99","amend":')
        for raw in damage:
            with self.subTest(raw=raw):
                self.reset_grant_records()
                self.answer()
                with (self.state / "decisions-log.jsonl").open("ab") as log:
                    log.write(raw + b"\n")
                self.cli("grant", PR, "--call", "Q1")

    def test_real_non_answer_log_writers_do_not_block_import(self):
        roles = dict(self.env, FLEET_NAME="DECIDE", FLEET_ROLE="decide")
        lib = str(FLEET.parents[1] / "lib")
        listen = """
from fleet_listen import Listener, load_config

listener = Listener(load_config())
listener._route("DECIDED", "Use the existing fixture", {},
                {"speaker": "Fixture", "clock": "12:00", "entry": {"notes": []}}, False)
"""
        for command, env, stdin, kind in (
            ([str(FLEET), "decisions", "intake"], roles, "FYI build is green\n", "fyi-forward"),
            ([sys.executable, "-c", listen], dict(self.env, PYTHONPATH=lib), None, "decided-on-call"),
            ([str(FLEET), "auto", "off", "watch", "--why", "see Q1"], roles, None, "auto"),
        ):
            with self.subTest(kind=kind):
                self.reset_grant_records()
                self.pick_grant_call()
                result = subprocess.run(command, env=env, input=stdin, capture_output=True, text=True, timeout=LIMIT)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                log = self.state / "decisions-log.jsonl"
                row = json.loads(log.read_bytes().splitlines()[-1])
                self.assertEqual(row.get("kind", row.get("action")), kind)
                self.assertIsNone(row.get("id"))
                self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")

    def test_damage_before_latest_answer_does_not_block_import(self):
        log = self.state / "decisions-log.jsonl"
        self.pick_grant_call()
        log.write_bytes(b'{"id":"Q1","amend":\n{\n' + log.read_bytes())
        self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")

    def test_decision_log_damage_for_this_call_reports_line_and_refuses(self):
        damage = (b'{"id":"Q1","amend":', b'{"id":"Q1","amended":"\xff"}',
                  b'{"id":"Q', b'{')
        for raw in damage:
            with self.subTest(raw=raw):
                self.reset_grant_records()
                self.answer()
                with (self.state / "decisions-log.jsonl").open("ab") as log:
                    log.write(b"\n" + raw + b"\n")
                reason = self.cli("grant", PR, "--call", "Q1", error="decisions-log.jsonl line 3")
                self.assertIn("Open a fresh call and answer it", reason)
        self.assertFalse(self.requests.exists())

    def test_unreadable_host_routing_files_refuse_grants(self):
        watch = self.state / "watch.json"
        bb = {"kind": "bitbucket", "name": "bb", "repos": "accepted"}
        watch.write_text(json.dumps({"prSweep": {"hosts": [bb]}}))
        accepted = self.state / "watch" / "accepted-repos.json"
        accepted.parent.mkdir()
        for path in (accepted, self.state / "pr-loops.json"):
            with self.subTest(path=path.name):
                self.reset_grant_records()
                self.answer()
                path.symlink_to(self.state / "missing")
                try:
                    reason = self.cli("grant", PR, "--call", "Q1", error="cannot read PR host configuration")
                    self.assertIn(path.name, reason)
                finally:
                    path.unlink()
        self.assertFalse(self.requests.exists())

    def test_deeply_nested_watch_configuration_refuses_with_guidance(self):
        self.answer()
        watch = self.state / "watch.json"
        watch.write_text('{"prSweep":' + "[" * 5000 + "0" + "]" * 5000 + "}")
        self.cli("grant", PR, "--call", "Q1", error="Repair it and open a fresh call")

    def amend_grant_call(self):
        root = FLEET.parents[1]
        goal = self.state / "desk.goal.json"
        subprocess.run([str(root / "bin/fleet-goal"), "new", str(goal), "--goal", "Run the decisions desk"],
                       env=self.env, capture_output=True, text=True, timeout=LIMIT, check=True)
        desk = ["bash", str(root / "skills/running-the-decisions-desk/desk.sh")]
        env = dict(self.env, FLEET_GOAL_BIN=str(root / "bin/fleet-goal"))
        for action in (("take", "Q1"), ("amend", "Q1", "Withdraw the grant")):
            result = subprocess.run([*desk, *action], env=env, capture_output=True, text=True, timeout=LIMIT)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_torn_real_desk_amendment_cannot_resurrect_yes(self):
        self.pick_grant_call()
        log = self.state / "decisions-log.jsonl"
        initial = log.read_bytes()
        self.amend_grant_call()
        appended = log.read_bytes()[len(initial):]
        amendment = json.loads(appended)
        self.assertEqual((amendment["id"], amendment["amended"]), ("Q1", "Withdraw the grant"))
        self.assertTrue(amendment["amend"])
        torn = appended[:appended.index(b'"amend":') + len(b'"amend":')]
        log.write_bytes(initial + torn)
        line = len(initial.splitlines()) + 1
        self.cli("grant", PR, "--call", "Q1", error=f"decisions-log.jsonl line {line}")

    def test_amendment_before_pick_refuses_only_its_own_call(self):
        log = self.state / "decisions-log.jsonl"
        for amended in (None, "Q2", "Q1"):
            with self.subTest(amended=amended):
                self.reset_grant_records()
                self.pick_grant_call()
                if amended:
                    amendment = {"id": amended, "amend": True, "amended": "Withdraw the grant"}
                    log.write_bytes(json.dumps(amendment).encode() + b"\n" + log.read_bytes())
                if amended == "Q1":
                    self.cli("grant", PR, "--call", "Q1", error="Open a fresh call and answer it again")
                else:
                    self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")

    def test_amendment_before_real_pick_recovery_refuses_import(self):
        script = """
import os
import sys
from unittest.mock import patch
import fleet_decisions as decisions

def die_in_delivery(*args, **kwargs):
    os._exit(77)

with patch.object(decisions.mesh, "retry_decision_delivery", side_effect=die_in_delivery):
    decisions.pick("Q1", option="a", version=sys.argv[1], frontend="cli")
"""
        log = self.state / "decisions-log.jsonl"
        for torn in (False, True):
            with self.subTest(torn=torn):
                self.reset_grant_records()
                (self.state / "desk.goal.json").unlink(missing_ok=True)
                token = self.open_grant_call()
                result = subprocess.run([sys.executable, "-c", script, token],
                                        env=dict(self.env, PYTHONPATH=str(FLEET.parents[1] / "lib")),
                                        capture_output=True, text=True, timeout=LIMIT)
                self.assertEqual(result.returncode, 77, result.stdout + result.stderr)
                self.assertFalse(log.exists() and log.read_bytes())
                if torn:
                    log.write_bytes(b'{"id":"Q1","verbatim":\n')
                self.amend_grant_call()
                self.decisions("queue", "--receipt")
                lines = log.read_bytes().splitlines()
                # The amendment cancels the pick's unfinished delivery, so recovery adds no Yes after it.
                self.assertEqual(len(lines), 2 if torn else 1)
                amendment = json.loads(lines[-1])
                self.assertEqual((amendment["id"], amendment["amend"]), ("Q1", True))
                self.assertNotIn("shownVersion", amendment)
                self.cli("grant", PR, "--call", "Q1", error="Open a fresh call and answer it again")
        self.assertFalse(self.requests.exists())

    def test_imported_grant_uses_stored_authority_after_amendment(self):
        self.pick_grant_call()
        self.cli("grant", PR, "--call", "Q1")
        log = self.state / "decisions-log.jsonl"
        pick = log.read_bytes()
        self.amend_grant_call()
        log.write_bytes(log.read_bytes()[len(pick):] + pick)
        endpoint = f"{REPO}/issues/12/comments"
        self.responses[f"POST {endpoint}"] = {"id": 7}
        self.assertEqual(self.cli("status", PR)["state"], "active")
        self.assertEqual(self.cli("run", PR, "comment", "--body-file", str(self.body))["host_id"], "7")
        self.cli("grant", PR, "--call", "Q1", error="Open a fresh call and answer it again")
        self.cli("stop", PR)
        self.cli("run", PR, "comment", "--body-file", str(self.body), "--request-id", "after-stop",
                 error="no active PR grant")
        self.assertEqual([(method, path) for method, path, _ in self.mutations()], [("POST", endpoint)])

    def test_bound_picks_from_cli_web_tui_and_quiet_queue(self):
        if not hasattr(mesh, "decision_version"):
            self.skipTest("requires the #470 producer")
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        shown = {"id": "Q1", "from": "fixture-lane", "at": at, "status": "open",
                 "question": f"Authorize standing PR actions for {PR} until stopped or closed?",
                 "options": [YES, "Decline the grant"]}
        lookalike = dict(shown, id="Q2", question=shown["question"].replace(PR, "example/lab-fixture#12"))
        path = self.state / "decisions.jsonl"
        log = self.state / "decisions-log.jsonl"
        token = mesh.decision_version(shown)
        for frontend in ("cli", "web", "tui", "quiet-queue"):
            with self.subTest(frontend=frontend):
                path.write_text(json.dumps(shown) + "\n" + json.dumps(lookalike) + "\n")
                log.unlink(missing_ok=True)
                for db in ("pr-grants.sqlite3", "pr-grant-authority.sqlite3"):
                    (self.state / db).unlink(missing_ok=True)
                if frontend == "cli":
                    with self.assertRaises(subprocess.CalledProcessError):
                        self.decisions("pick", "Q1", "--version", token, "a", FLEET_ROLE="worker")
                    self.decisions("pick", "Q1", "--version", token, "a")
                elif frontend == "quiet-queue":
                    view = self.decisions("queue", "--receipt")
                    receipt = re.search(r"^View receipt: ([a-f0-9]+)$", view, re.M)[1]
                    self.decisions("queue", "input", "--shown", receipt, "Q1a")
                else:
                    action = ("d.pick('Q1', option='a', version=d.find_open('Q1')['pickVersion'])"
                              if frontend == "web" else
                              "t = d.Tui(sys.stderr); t.screen(); "
                              "t.cursor = next(i for i, card in enumerate(t.shown) if card['id'] == 'Q1'); "
                              "t.do('a')")
                    subprocess.run([sys.executable, "-c", "import fleet_decisions as d; import sys; " + action],
                                   env=dict(self.env, PYTHONPATH=str(FLEET.parents[1] / "lib")),
                                   capture_output=True, text=True, timeout=LIMIT, check=True)
                calls = {row["id"]: row for row in map(json.loads, path.read_text().splitlines())}
                self.assertEqual(calls["Q2"]["status"], "open")
                written, = [row for row in map(json.loads, log.read_text().splitlines()) if row["id"] == "Q1"]
                self.assertEqual(written["shownVersion"], token)
                expected = ("quiet-queue", "cli") if frontend == "quiet-queue" else ("ui", frontend)
                self.assertEqual((written["via"], written["frontend"]), expected)
                if frontend != "quiet-queue":  # issue #1045: signed `human`, which counts only beside the stored caller
                    self.assertEqual((written["by"], written["caller"]), ("human", calls["Q1"]["answerCaller"]))
                    kept = log.read_text()
                    for caller in ("page", "decide", None):
                        log.write_text(kept.replace('"caller": "%s"' % written["caller"], '"caller": %s' % json.dumps(caller)))
                        self.assertNotEqual(log.read_text(), kept)
                        self.cli("grant", PR, "--call", "Q1", error="missing an explicit current grant answer")
                    log.write_text(kept)
                self.cli("grant", PR, "--call", "Q1", error="must have a role", env={"FLEET_NAME": "roleless"})
                self.cli("grant", PR, "--call", "Q1", env={"FLEET_NAME": "fixture-lane", "FLEET_ROLE": "worker"})
                self.assertEqual(self.cli("status", PR)["words"], "a")
        self.assertEqual(self.mutations(), [])

    def test_real_doctor_reopened_call_needs_a_fresh_call(self):
        if not hasattr(mesh, "decision_version"):
            self.skipTest("requires the #470 producer")
        root = FLEET.parents[1]
        goal = self.state / "desk.goal.json"
        path = self.state / "decisions.jsonl"
        shown = {"id": "Q1", "from": "fixture-lane", "at": datetime.now(timezone.utc).isoformat(),
                 "status": "open", "question": f"Authorize standing PR actions for {PR} until stopped or closed?",
                 "options": [YES, "Decline the grant"]}
        path.write_text(json.dumps(shown) + "\n")
        subprocess.run([str(root / "bin/fleet-goal"), "new", str(goal), "--goal", "Run the decisions desk"],
                       env=self.env, capture_output=True, text=True, timeout=LIMIT, check=True)
        subprocess.run(["bash", str(root / "skills/running-the-decisions-desk/desk.sh"), "take", "Q1"],
                       env=dict(self.env, FLEET_GOAL_BIN=str(root / "bin/fleet-goal")),
                       capture_output=True, text=True, timeout=LIMIT, check=True)

        def token():
            result = subprocess.run(
                [sys.executable, "-c", "import fleet_decisions as d; print(d.find_open('Q1')['pickVersion'])"],
                env=dict(self.env, PYTHONPATH=str(root / "lib")),
                capture_output=True, text=True, timeout=LIMIT, check=True)
            return result.stdout.strip()

        def reopen():
            # Simulate a desk write failing after the store committed the answer.
            desk = json.loads(goal.read_text())
            row, = desk["openCalls"]
            row["status"] = "open"
            for name in ("answer", "answeredAt"):
                row.pop(name, None)
            goal.write_text(json.dumps(desk))
            # With its answer in the log the call would stay closed, so the log loses it too.
            (self.state / "decisions-log.jsonl").write_text("")
            self.assertIn("stale Q1 reopened", self.decisions("doctor", "--apply"))
            reopened = json.loads(path.read_text())
            self.assertEqual(reopened["status"], "open")
            self.assertTrue(reopened["earlierAnswers"])

        self.decisions("pick", "Q1", "--version", token(), "b")
        reopen()
        try:
            self.decisions("pick", "Q1", "a")
        except subprocess.CalledProcessError:
            # A newer producer can refuse the unversioned pick before import.
            self.assertEqual(json.loads(path.read_text())["status"], "open")
        else:
            self.cli("grant", PR, "--call", "Q1", error="reopened after an answer; open a fresh call")
            reopen()
        self.decisions("pick", "Q1", "--version", token(), "a")
        self.cli("grant", PR, "--call", "Q1", error="reopened after an answer; open a fresh call")
        self.assertIsNone(self.cli("status", PR))
        self.assertFalse(self.requests.exists())

    def test_revision_cannot_change_the_authorization_shown_to_the_human(self):
        path = self.state / "decisions.jsonl"
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        options = [YES, "Decline the grant"]
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        base = {"id": "Q1", "from": "fixture-lane", "at": at, "status": "open",
                "question": question, "options": options}
        for initial, malformed in (
            ({"options": list(reversed(options))}, None),
            ({"question": f"Authorize one comment on {PR} until stopped or closed?"}, None),
            ({}, "missing"),
            ({}, "truncated"),
            ({}, None),
        ):
            with self.subTest(initial=initial, malformed=malformed):
                call = dict(base, **initial)
                change = {key: base[key] for key in initial} or {"claims": ["Head refreshed"]}
                apply_revision(call, change, "refresh", "fixture-lane")
                if malformed == "missing":
                    del call["revisions"]
                elif malformed == "truncated":
                    del call["revisions"][0]["old"]
                call.update(status="answered", answer=f"a: {YES}", answeredAt=at, answeredRev=2)
                call, pick = self.bound_pick(call)
                path.write_text(json.dumps(call) + "\n")
                (self.state / "decisions-log.jsonl").write_text(json.dumps(pick) + "\n")
                if initial or malformed:
                    self.cli("grant", PR, "--call", "Q1", error="open a new call")
                else:
                    self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")
        self.assertEqual(self.mutations(), [])

    def lane_python(self, script, *args, name="fixture-lane", **env):
        return subprocess.run([sys.executable, "-c", script, *args],
                              env=dict(self.env, PYTHONPATH=str(FLEET.parents[1] / "lib"), FLEET_NAME=name, **env),
                              capture_output=True, text=True, timeout=LIMIT, check=True).stdout.strip()

    def open_revised_grant_call(self, options, facts, **env):
        # The real producers: open with PR facts, then the asker revises only the facts (#762).
        script = """
import json, sys
from unittest.mock import patch
import fleet_mesh as mesh, fleet_decisions as d
args = json.loads(sys.argv[1])
with patch.object(mesh, 'deliver', return_value='local fixture'):
    opened = {"question": args["question"], "options": args["options"]}
    if args["facts"][0]:
        opened["pr"] = args["facts"][0]
    mesh.t_decision_open(opened)
    for facts in args["facts"][1:]:
        d.revise("Q1", pr=facts, why="PR facts moved", by="fixture-lane")
        print(d.find_open("Q1")["pickVersion"])
"""
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        return self.lane_python(script, json.dumps({"question": question, "options": options, "facts": facts}),
                                **env).splitlines()

    def test_pick_on_a_card_revised_only_in_pr_facts_grants(self):
        policy = self.root / "pr-policy.json"
        policy.write_text(json.dumps({"rows": [
            {"id": "green", "when": {"build": ["passing"]}, "action": "merge"},
            {"id": "red", "when": {"build": ["failing"]}, "action": "comment"}]}))
        plain = [YES, "Decline the grant"]
        acting = [{"text": YES, "action": "merge"}, {"text": "Decline the grant", "action": "comment"}]
        facts = [{"ask": "merge", "role": "author", "build": build} for build in ("unknown", "passing", "failing")]
        # Without a policy the call starts with no facts at all, so the first revise adds them.
        for options, env, first in ((plain, {}, None), (acting, {"FLEET_PR_POLICY": str(policy)}, facts[0])):
            with self.subTest(policy=bool(env)):
                self.reset_grant_records()
                versions = self.open_revised_grant_call(options, [first] + facts[1:], **env)
                row, = map(json.loads, (self.state / "decisions.jsonl").read_text().splitlines())
                self.assertEqual(row["rev"], 3)
                if env:
                    self.assertIn("options", row["revisions"][-1]["new"])  # the policy moved the rec
                # A pick on the rev 2 card is stale: the producer refuses it and nothing is granted.
                with self.assertRaises(subprocess.CalledProcessError):
                    self.decisions("pick", "Q1", "--version", versions[0], "a")
                self.cli("grant", PR, "--call", "Q1", error="no answered standing grant")
                self.decisions("pick", "Q1", "--version", versions[-1], "a")
                self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")
        self.assertEqual(self.mutations(), [])

    def test_grant_refuses_a_pick_recorded_for_an_earlier_revision(self):
        path = self.state / "decisions.jsonl"
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        call = {"id": "Q1", "from": "fixture-lane", "at": at, "status": "open",
                "question": f"Authorize standing PR actions for {PR} until stopped or closed?",
                "options": [YES, "Decline the grant"], "pr": {"build": "unknown"}}
        for build in ("passing", "failing"):
            apply_revision(call, {"pr": {"build": build}}, "PR facts moved", "fixture-lane")
        call.update(status="answered", answer=f"a: {YES}", answeredAt=at, answeredRev=2)
        call, pick = self.bound_pick(call)
        path.write_text(json.dumps(call) + "\n")
        (self.state / "decisions-log.jsonl").write_text(json.dumps(pick) + "\n")
        self.cli("grant", PR, "--call", "Q1", error="previous call revision")

    def desk_amend(self, *addenda):
        root = FLEET.parents[1]
        goal = self.state / "desk.goal.json"
        if not goal.exists():
            subprocess.run([str(root / "bin/fleet-goal"), "new", str(goal), "--goal", "Run the decisions desk"],
                           env=self.env, capture_output=True, text=True, timeout=LIMIT, check=True)
        env = dict(self.env, FLEET_GOAL_BIN=str(root / "bin/fleet-goal"), FLEET_DESK_GOAL=str(goal))
        for addendum in addenda:
            result = subprocess.run(["bash", str(root / "skills/running-the-decisions-desk/desk.sh"),
                                     "amend", "Q1", addendum], env=env, capture_output=True, text=True, timeout=LIMIT)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_amend_that_only_adds_the_humans_words_still_grants(self):
        restate = f'Typed words: "1a" = a: {YES}'
        for addenda, granted in (
            ((restate,), True),
            ((restate, f'Typed words: "go" = a: {YES}'), True),
            (('Typed words: "1b" = b: Decline the grant',), False),
            ((f"{restate}, but only comments",), False),
            ((f"{restate} | amended: x",), False),
            ((restate, "Withdraw the grant"), False),
            (("Withdraw the grant", restate), False),
        ):
            with self.subTest(addenda=addenda):
                self.reset_grant_records()
                (self.state / "desk.goal.json").unlink(missing_ok=True)
                self.pick_grant_call()
                self.desk_amend(*addenda)
                if granted:
                    # The amended call keeps no binding of its own, so the logged pick must be for the current rev.
                    log = self.state / "decisions-log.jsonl"
                    kept = log.read_text()
                    pick, *rest = kept.splitlines()
                    log.write_text("\n".join([json.dumps(dict(json.loads(pick), answeredRev=2)), *rest]) + "\n")
                    self.cli("grant", PR, "--call", "Q1", error="previous call revision")
                    log.write_text(kept)
                    self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")
                    self.assertEqual(self.cli("status", PR)["words"], "a")
                else:
                    self.cli("grant", PR, "--call", "Q1", error="Open a fresh call and answer it again")
        self.assertEqual(self.mutations(), [])

    def test_bound_answer_requires_matching_shown_version_and_revision(self):
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        subject = {"ref": PR, "headSha": HEAD, "state": "open", "host": "github"}
        call, pick = self.bound_pick({"id": "Q1", "question": question, "options": [YES], "subject": subject,
                                      "status": "answered", "answeredAt": THEN, "answer": f"a: {YES}",
                                      "answeredRev": 1})
        neighbor = {"id": "Q2", "question": question, "at": THEN, "status": "open"}
        pick["subjectCheck"] = f"subject {PR} @ {HEAD[:7]} (open) re-checked: unchanged"
        path = self.state / "decisions.jsonl"
        path.write_text(json.dumps(call) + "\n" + json.dumps(neighbor) + "\n")
        log = self.state / "decisions-log.jsonl"
        for changes in ({"shownVersion": None}, {"shownVersion": "c" * 32}, {"shownVersion": "B" * 32},
                        {"answeredRev": 2}, {"answeredRev": True}, {"kind": "own"}):
            with self.subTest(changes=changes):
                log.write_text(json.dumps(dict(pick, **changes)) + "\n")
                self.cli("grant", PR, "--call", "Q1", error="missing a matching shown version")
        without_version = dict(pick, deliveryId="delivered")
        del without_version["shownVersion"]
        log.write_text(json.dumps(without_version) + "\n")
        err = self.cli("grant", PR, "--call", "Q1", error="--version")
        self.assertIn("web or terminal UI", err)
        log.write_text(json.dumps(pick) + "\n")
        self.cli("grant", PR, "--call", "Q1")

    def test_persisted_named_desk_quiet_pick_requires_the_matching_token(self):
        # A pinned pick recorded by the quiet queue names the trusted desk in its rich log.
        subject = {"ref": PR, "headSha": HEAD, "state": "OPEN", "host": "github"}
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        token = "a82786fbc5c868c2d14c659f096f94b6"
        call = {"id": "Q1", "question": question, "options": [YES], "subject": subject,
                "status": "answered", "answeredAt": THEN, "answer": f"a: {YES}", "answeredRev": 1,
                "shownVersion": token, "answerKind": "pick", "via": "quiet-queue", "answerFrontend": "cli",
                "answerDelivery": {"key": "delivered", "from": "DECIDE", "text": f"a: {YES}", "pending": []}}
        pick = {"id": "Q1", "via": "quiet-queue", "frontend": "cli", "kind": "pick", "by": "DECIDE",
                "verbatim": call["answer"], "answeredRev": 1, "shownVersion": token, "deliveryId": "delivered",
                "subjectCheck": f"subject {PR} @ {HEAD[:7]} (OPEN) re-checked: unchanged"}
        path = self.state / "decisions.jsonl"
        log = self.state / "decisions-log.jsonl"
        for field, changes, error in (
            ("log", {"shownVersion": None}, "missing a matching shown version"),
            ("log", {"shownVersion": "b" * 32}, "missing a matching shown version"),
            ("call", {"shownVersion": None}, "missing a matching shown version"),
            ("log", {"frontend": "web"}, "missing an explicit current grant answer"),
            ("log", {"kind": "own"}, "missing a matching shown version"),
            ("log", {"deliveryId": "another-delivery"}, "missing an explicit current grant answer"),
            ("log", {"by": "another-desk"}, "missing an explicit current grant answer"),
        ):
            with self.subTest(field=field, changes=changes):
                path.write_text(json.dumps(dict(call, **changes) if field == "call" else call) + "\n")
                log.write_text(json.dumps(dict(pick, **changes) if field == "log" else pick) + "\n")
                self.cli("grant", PR, "--call", "Q1", error=error)
        path.write_text(json.dumps(call) + "\n")
        log.write_text(json.dumps(pick) + "\n")
        self.cli("grant", PR, "--call", "Q1")
        self.assertEqual(self.cli("status", PR)["words"], "a")

    def test_legacy_grouped_answer_refuses_even_after_desk_or_store_changes(self):
        at = datetime.now(timezone.utc).isoformat()
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        other_question = question.replace(PR, "example/lab-fixture#12")
        answer = f"a: {YES}"
        # Persist the two copies an old picker wrote after the operator chose Q1.
        other = {"id": "Q1", "from": "fixture-lane", "at": at, "status": "answered",
                 "question": f"{other_question} a) {YES} b) Decline the grant",
                 "answer": answer, "answeredAt": at, "answeredRev": 1}
        hidden = dict(other, id="Q2", question=question, options=[YES, "Decline the grant"])
        mirror = dict(other, question=f"{other_question} (a) {YES} (b) Decline the grant")
        copied = {"id": "Q1", "at": at, "via": "ui", "frontend": "cli", "kind": "pick",
                  "verbatim": answer, "relayedTo": ["fixture-lane"]}
        path = self.state / "decisions.jsonl"
        log = self.state / "decisions-log.jsonl"
        log.write_text(json.dumps(copied) + "\n" + json.dumps(dict(copied, id="Q2")) + "\n")
        desk = self.state / "desk.goal.json"
        moved = self.state / "old-desk.goal.json"
        for case in ("untouched", "elsewhere", "missing", "restarted", "truncated", "damaged-store",
                     "edited", "doctor-rewrite", "alias"):
            with self.subTest(case=case):
                for db in ("pr-grants.sqlite3", "pr-grant-authority.sqlite3"):
                    (self.state / db).unlink(missing_ok=True)
                moved.unlink(missing_ok=True)
                desk.write_text(json.dumps({"openCalls": [mirror]}))
                neighbor = json.dumps(other)
                call = hidden
                if case == "elsewhere":
                    desk.rename(moved)
                elif case in ("missing", "damaged-store"):
                    desk.unlink()
                    if case == "damaged-store":
                        neighbor = neighbor[:40]
                elif case == "restarted":
                    desk.rename(moved)
                    subprocess.run([str(FLEET.with_name("fleet-goal")), "new", str(desk),
                                    "--goal", "Run the decisions desk"], env=self.env,
                                   text=True, capture_output=True, timeout=LIMIT, check=True)
                elif case == "truncated":
                    desk.write_text(desk.read_text()[:40])
                elif case == "edited":
                    desk.write_text(json.dumps({"openCalls": [dict(mirror, question="Edited after the pick")]}))
                elif case == "doctor-rewrite":
                    # The doctor can replace the desk question with the store copy.
                    desk.write_text(json.dumps({"openCalls": [other]}))
                elif case == "alias":
                    call = dict(hidden, aliases=["Q1"])
                path.write_text(neighbor + "\n" + json.dumps(call) + "\n")
                err = self.cli("grant", PR, "--call", "Q2", error="missing a matching shown version")
                self.assertIn("open a fresh call", err)
                if case == "elsewhere":
                    self.cli("grant", PR, "--call", "Q2", error="missing a matching shown version",
                             env={"FLEET_DESK_GOAL": str(moved)})
        self.assertFalse(self.requests.exists())

    def test_tokenless_unambiguous_yes_needs_a_fresh_call(self):
        self.answer()
        path = self.state / "decisions.jsonl"
        log = self.state / "decisions-log.jsonl"
        call = json.loads(path.read_text())
        pick = json.loads(log.read_text())
        for key in ("answerDelivery", "shownVersion"):
            call.pop(key)
        for key in ("deliveryId", "shownVersion"):
            pick.pop(key)
        path.write_text(json.dumps(call) + "\n")
        for legacy in (pick, dict(pick, via="quiet-queue"), {"id": "Q1", "by": "DECIDE", "verbatim": "Yes"}):
            with self.subTest(via=legacy.get("via")):
                for db in ("pr-grants.sqlite3", "pr-grant-authority.sqlite3"):
                    (self.state / db).unlink(missing_ok=True)
                log.write_text(json.dumps(legacy) + "\n")
                self.cli("grant", PR, "--call", "Q1", error="open a fresh call")
        self.assertFalse(self.requests.exists())

    def test_grant_notes_distinguish_confirmation_stale_and_unknown(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        old = (now - timedelta(hours=25)).isoformat()
        current = now.isoformat()
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        subject = {"ref": PR, "headSha": HEAD, "state": "open", "host": "github"}
        record = {"id": "Q1", "question": question, "options": [YES], "status": "answered",
                  "at": current, "answeredAt": current, "answer": f"a: {YES}", "answeredRev": 1}
        record, picked = self.bound_pick(record)
        path = self.state / "decisions.jsonl"
        log = self.state / "decisions-log.jsonl"
        for note, reason in (
            ("subject moved: head changed", "subject check did not confirm"),
            ("subject could not be re-read", "subject check did not confirm"),
            ("subject wasn't confirmed", "subject check did not confirm"),
            ("unrecognized note", "unrecognized decision check note"),
        ):
            with self.subTest(note=note):
                path.write_text(json.dumps(dict(record, subject=subject)) + "\n")
                log.write_text(json.dumps(dict(picked, warning=note)) + "\n")
                self.cli("grant", PR, "--call", "Q1", error=reason)
        path.write_text(json.dumps(dict(record, at=old)) + "\n")
        log.write_text(json.dumps(dict(picked, warning="answered while STALE: asked 25h ago, not refreshed")) + "\n")
        self.cli("grant", PR, "--call", "Q1", error="stale when answered")
        path.write_text(json.dumps(dict(record, at=old, subject=subject)) + "\n")
        log.write_text(json.dumps(dict(picked, warning=f"subject {PR} @ {HEAD[:7]} (open) re-checked: unchanged")) + "\n")
        self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")

    def test_quiet_queue_requires_the_exact_human_pick_revision(self):
        decision_file = self.state / "decisions.jsonl"
        log_file = self.state / "decisions-log.jsonl"
        call = {"id": "Q1", "status": "answered", "question": f"Authorize standing PR actions for {PR} until stopped or closed?",
                "options": [YES, "Decline the grant"], "answer": f"a: {YES}", "answeredAt": THEN,
                "rev": 2, "answeredRev": 2, "answerKind": "pick", "via": "quiet-queue"}
        initial = dict(call, status="open", rev=1)
        apply_revision(initial, {"claims": ["Head refreshed"]}, "facts only", "fixture-lane")
        call.update(claims=initial["claims"], revisions=initial["revisions"])
        call, row = self.bound_pick(call, via="quiet-queue")
        decision_file.write_text(json.dumps(call) + "\n")

        def recorded(record):
            log_file.write_text(json.dumps(record) + "\n")

        for change in ({"answeredRev": 1}, {"kind": "own"}, {"via": "other"}, {"frontend": "web"}):
            with self.subTest(change=change):
                recorded(dict(row, **change))
                error = "missing a matching shown version" if {"answeredRev", "kind"} & change.keys() else "explicit current grant"
                self.cli("grant", PR, "--call", "Q1", error=error)
        recorded({key: value for key, value in row.items() if key != "answeredRev"})
        self.cli("grant", PR, "--call", "Q1", error="missing a matching shown version")
        refusal = "b: Decline the grant"
        delivery = dict(call["answerDelivery"], text=refusal)
        decision_file.write_text(json.dumps(dict(call, answer=refusal, answerDelivery=delivery)) + "\n")
        recorded(dict(row, verbatim=refusal))
        self.cli("grant", PR, "--call", "Q1", error="explicit current grant")

        decision_file.write_text(json.dumps(call) + "\n")
        recorded(row)
        changed = dict(call, status="open", rev=1, options=list(reversed(call["options"])), revisions=[])
        apply_revision(changed, {"options": call["options"]}, "switch options", "fixture-lane")
        decision_file.write_text(json.dumps(dict(changed, status="answered")) + "\n")
        self.cli("grant", PR, "--call", "Q1", error="open a new call")
        decision_file.write_text(json.dumps(call) + "\n")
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
        self.cli("run", "example-lab/fixture#13", "approve", "--head", NEXT, error="no active")
        self.cli("run", PR, "reply", "--comment-id", "24", "--body-file", body)
        self.cli("run", PR, "review", "--head", NEXT, "--event", "REQUEST_CHANGES", "--body-file", body)
        self.cli("run", PR, "approve", error="--head is required")
        self.cli("run", PR, "review", "--event", "COMMENT", "--body-file", body, error="--head is required")
        self.cli("run", PR, "approve", "--head", HEAD, error="differs from the head")
        self.cli("run", PR, "approve", "--head", NEXT)
        self.cli("run", PR, "nudge", error="invalid choice")
        self.body.write_text("@reviewer please review")
        self.cli("run", PR, "comment", "--body-file", body, error="mention notifications")
        requests = [json.loads(line)[1] for line in self.requests.read_text().splitlines()]
        self.assertNotIn(self.rules_path, requests)
        self.assertNotIn(self.branch_path, requests)
        actions = self.cli("log", PR)
        self.assertEqual([r["event"] for r in actions], [None, None, "REQUEST_CHANGES", "APPROVE"])
        self.assertEqual([(r["call"], r["action"], r["head"], r["outcome"]) for r in actions],
                         [("Q1", action, sha, "succeeded") for action, sha in
                          [("comment", HEAD), ("reply", NEXT), ("review", NEXT), ("approve", NEXT)]])
        self.assertEqual([(r[1], r[2].get("event"), r[2].get("commit_id")) for r in self.mutations()],
                         [(comment, None, None), (reply, None, None),
                          (reviews, "REQUEST_CHANGES", NEXT), (reviews, "APPROVE", NEXT)])

    def test_stop_during_host_read_prevents_write(self):
        self.grant()
        self.configure(hold=self.events_path)
        command = [str(FLEET), "pr-grant", "run", PR, "approve", "--head", HEAD, "--request-id", "stop-probe"]
        with subprocess.Popen(command, env=self.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as pending:
            try:
                deadline = time.monotonic() + LIMIT
                while not self.ready.exists() and pending.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.ready.exists())
                self.cli("stop", PR, error="operator or DECIDE", env={"FLEET_NAME": "worker", "FLEET_ROLE": "worker"})
                self.assertEqual(self.cli("stop", PR)["state"], "stopped")
            finally:
                self.release.touch()
            _, err = pending.communicate(timeout=LIMIT)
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
        self.cli("run", PR, "approve", "--head", HEAD, error="closed after the grant answer")
        self.assertEqual(self.cli("status", PR)["state"], "closed")
        self.answer("Q2", at="2026-01-04T00:00:00Z")
        self.cli("grant", PR, "--call", "Q2")
        self.set_pr(state="closed")
        self.cli("run", PR, "approve", "--head", HEAD, error="PR has closed")
        self.set_pr()
        self.cli("run", PR, "approve", "--head", HEAD, error="no active PR grant")
        self.assertEqual(self.mutations(), [])

    def test_grant_cannot_be_reused_for_replacement_pr_at_same_address(self):
        self.grant()
        self.assertEqual(self.cli("status", PR)["pr_id"], 34)
        self.set_pr(pr_id=90)
        self.cli("run", PR, "approve", "--head", HEAD, error="different PR at this address")
        self.assertEqual(self.cli("status", PR)["state"], "closed")
        self.assertEqual(self.mutations(), [])

    def test_ruleset_denials_on_merge_and_base_update(self):
        self.grant()
        self.set_pr(NEXT)
        self.responses[f"GET {self.rules_path}"] = [[{"type": "pull_request", "ruleset_id": 52}]]
        self.responses[f"GET {self.branch_path}"]["protected"] = True
        rule = f"{REPO}/rulesets/52?includes_parents=true"
        ref = f"{REPO}/git/refs/heads/{BASE}"
        merge = f"{self.pr_path}/merge"
        self.responses[f"GET {rule}"] = {"id": 52, "enforcement": "active", "current_user_can_bypass": "always"}
        self.cli("run", PR, "push-base", error="without bypass")
        self.cli("run", PR, "merge", "--method", "squash", error="exact PR head")
        self.assertEqual(self.mutations(), [])
        # GitHub can enforce the applicable rule for this user even when it hides the bypass list.
        self.responses[f"GET {rule}"]["current_user_can_bypass"] = "never"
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
            ["PUT", merge, {"sha": NEXT, "merge_method": "squash"}],
        ])
        self.assertEqual([(r["rulesets"], r["outcome"]) for r in self.cli("log", PR)],
                         [([52], "refused"), ([52], "refused")])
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
        self.responses[f"GET {self.branch_path}"]["protected"] = True
        self.cli("run", PR, "push-base", error="did not confirm branch protection")
        self.cli("run", PR, "merge", "--method", "squash", error="did not confirm branch protection")
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.cli("log", PR), [])
        self.responses[f"GET {self.branch_path}"]["protected"] = False
        ref = f"{REPO}/git/refs/heads/{BASE}"
        merge = f"{self.pr_path}/merge"
        self.responses[f"PATCH {ref}"] = {"ref": f"refs/heads/{BASE}", "object": {"sha": HEAD}}
        self.responses[f"PUT {merge}"] = {"merged": True, "sha": NEXT}
        self.cli("run", PR, "push-base")
        self.cli("run", PR, "merge", "--method", "squash")
        self.assertEqual([(r["rulesets"], r["outcome"]) for r in self.cli("log", PR)],
                         [([], "succeeded"), ([], "succeeded")])
        self.assertEqual(self.mutations(), [
            ["PATCH", ref, {"sha": HEAD, "force": False}],
            ["PUT", merge, {"sha": HEAD, "merge_method": "squash"}],
        ])

    def test_fork_push_ruleset_must_be_verified(self):
        self.grant()
        self.responses[f"GET {self.rules_path}"] = [[{"type": "pull_request", "ruleset_id": 52}]]
        self.responses[f"GET {self.branch_path}"]["protected"] = True
        self.responses[f"GET {REPO}/rulesets/52?includes_parents=true"] = {
            "id": 52, "enforcement": "active", "current_user_can_bypass": "never",
        }
        source = "repos/example-root/upstream"
        self.responses[f"GET {REPO}"] = {"fork": True, "source": {"full_name": "example-root/upstream"}}
        sets = f"{source}/rulesets?includes_parents=true&targets=push&per_page=100"
        rule = f"{source}/rulesets/86?includes_parents=true"
        self.responses[f"GET {sets}"] = [[{"id": 86, "enforcement": "active"}]]
        self.responses[f"GET {rule}"] = {"id": 86, "enforcement": "active", "current_user_can_bypass": "never"}
        self.cli("run", PR, "push-base", error="without bypass")
        self.assertEqual(self.mutations(), [])
        ref = f"{REPO}/git/refs/heads/{BASE}"
        self.responses[f"PATCH {ref}"] = {"ref": f"refs/heads/{BASE}", "object": {"sha": HEAD}}
        self.cli("run", PR, "push-base", env={"GH_TOKEN": "fixture"})
        self.assertEqual(self.cli("log", PR)[0]["rulesets"], [52, 86])

    def test_merge_eligibility_with_unreadable_ruleset_bypass(self):
        self.grant()
        self.responses[f"GET {self.rules_path}"] = [[{"ruleset_id": 52}]]
        self.responses[f"GET {REPO}/rulesets/52?includes_parents=true"] = {"id": 52, "enforcement": "active"}
        self.responses[f"GET {self.branch_path}"] = {
            "name": BASE, "protected": True, "protection": {"enabled": False},
        }
        self.cli("run", PR, "push-base", error="without bypass")
        for state in ("BLOCKED", "BEHIND", "UNKNOWN"):
            self.merge_view["mergeStateStatus"] = state
            self.cli("run", PR, "merge", "--method", "squash", error="exact PR head")
        self.merge_view.update(mergeStateStatus="CLEAN", reviewDecision="REVIEW_REQUIRED")
        self.cli("run", PR, "merge", "--method", "squash", error="REVIEW_REQUIRED")
        self.assertEqual(self.mutations(), [])
        self.merge_view["reviewDecision"] = "APPROVED"
        self.responses[f"PUT {self.pr_path}/merge"] = {"merged": True, "sha": NEXT}
        self.cli("run", PR, "merge", "--method", "squash")
        self.assertEqual(len(self.mutations()), 1)

    def test_classic_protection_controls_both_base_write_paths(self):
        self.grant()
        protection = f"{self.branch_path}/protection"
        self.responses[f"GET {self.branch_path}"] = {
            "name": BASE, "protected": True, "protection": {"enabled": True},
        }
        self.failures[f"GET {protection}"] = 403
        self.cli("run", PR, "push-base", error="without bypass")
        self.merge_view["mergeStateStatus"] = "BLOCKED"
        self.cli("run", PR, "merge", "--method", "squash", error="BLOCKED")
        self.failures.clear()
        self.responses[f"GET {protection}"] = {"enforce_admins": {"enabled": False}}
        self.cli("run", PR, "push-base", error="without bypass")
        self.merge_view["mergeStateStatus"] = "BLOCKED"
        self.cli("run", PR, "merge", "--method", "squash", error="exact PR head")
        self.assertEqual(self.mutations(), [])
        self.responses[f"GET {protection}"]["enforce_admins"]["enabled"] = True
        self.responses[f"GET {protection}"]["required_pull_request_reviews"] = {
            "bypass_pull_request_allowances": {"teams": [{"slug": "fixture-team"}]},
        }
        self.cli("run", PR, "push-base", error="without bypass")
        self.assertEqual(self.mutations(), [])
        self.merge_view["mergeStateStatus"] = "CLEAN"
        self.responses[f"PUT {self.pr_path}/merge"] = {"merged": True, "sha": NEXT}
        self.cli("run", PR, "merge", "--method", "squash")
        receipt, = self.cli("log", PR)
        self.assertTrue(receipt["classic_protection"])
        self.assertEqual(receipt["rulesets"], [])

    def test_unconfirmed_action_reconciles_without_reposting_after_head_moves(self):
        self.grant()
        path = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body))
        self.failures[f"POST {path}"] = 502
        self.cli(*args, error="action 1 unknown")
        self.failures.clear()
        posted = self.mutations()[0][2]["body"]
        self.responses[f"GET {path}?per_page=100"] = [[{"id": 94, "body": self.body.read_text()}]]
        self.set_pr(NEXT)
        self.cli(*args, error="no matching GitHub confirmation")
        self.responses[f"GET {path}?per_page=100"][0].append({
            "id": 95, "user": POSTER, "body": "Edited on GitHub.\r\n" + posted.splitlines()[-1],
        })
        reused = self.cli(*args)
        self.assertEqual(reused, self.cli(*args))
        receipt, = self.cli("log", PR)
        self.assertEqual((receipt["outcome"], receipt["head"], receipt["call"], receipt["host_id"]),
                         ("succeeded", HEAD, "Q1", "95"))
        self.assertTrue(receipt["request_key"])
        self.assertTrue(receipt["body_hash"])
        self.assertEqual(len(self.mutations()), 1)

    def test_ambiguous_approval_reconciles_the_pinned_commit(self):
        self.grant()
        path = f"{self.pr_path}/reviews"
        args = ("run", PR, "approve", "--head", HEAD)
        self.failures[f"POST {path}"] = 503
        self.cli(*args, error="action 1 unknown")
        self.failures.clear()
        posted = self.mutations()[0][2]["body"]
        self.set_pr(NEXT)
        row = {"id": 95, "body": posted, "user": POSTER, "state": "APPROVED", "commit_id": NEXT}
        self.responses[f"GET {path}?per_page=100"] = [[row]]
        self.cli(*args, error="no matching GitHub confirmation")
        row.update(commit_id=HEAD, state="COMMENTED")
        self.cli(*args, error="no matching GitHub confirmation")
        row["state"] = "APPROVED"
        self.assertEqual(self.cli(*args)["head"], HEAD)
        self.assertEqual(len(self.mutations()), 1)

    def test_concurrent_submission_reserves_one_receipt(self):
        self.grant()
        path = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "concurrent-post")
        self.responses[f"POST {path}"] = {"id": 94}
        self.responses[f"GET {path}?per_page=100"] = [[]]
        self.configure(hold=path)
        command = [str(FLEET), "pr-grant", *args]
        with subprocess.Popen(command, env=self.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as pending:
            try:
                deadline = time.monotonic() + LIMIT
                while not self.ready.exists() and pending.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.ready.exists())
                self.cli(*args, error="action 1 started")
            finally:
                self.release.touch()
            stdout, err = pending.communicate(timeout=LIMIT)
            self.assertEqual(pending.returncode, 0, err)
        self.assertEqual(self.cli(*args), json.loads(stdout))
        self.assertEqual(len(self.mutations()), 1)

    def test_markdown_mentions_in_visible_text_and_html_are_refused(self):
        self.grant()
        path = f"{REPO}/issues/12/comments"
        self.responses[f"POST {path}"] = {"id": 94}
        args = ("run", PR, "comment", "--body-file", str(self.body))
        blocked = (
            "- run `foo\n- @octocat wrote `bar`",
            "| a | b |\n|---|---|\n| `x | @octocat ` |",
            "<!--\n\n```\n-->\n@octocat\n```",
            "```\n@octocat", "Use `@types/\nnode`.",
            "See https://www.npmjs.com/package/@types/node.",
            "_@octocat_ please look", "&#64;octocat please look", "` @octocat", "&#96;@octocat&#96;",
            "a `x\n` @octocat `y`", "@@octocat", "<summary>`@octocat` notes</summary>",
            "a <!-- `x @octocat ` -->", 'a <i title="`tag @octocat`">x</i>',
            "a <https://example.invalid/`@octocat`>",
            "a <i title='> `@octocat`'>x</i>", "<!-- start\n\n`@octocat`\n-->",
        )
        for index, body in enumerate(blocked):
            with self.subTest(body=body):
                self.body.write_text(body)
                error = self.cli(*args, "--request-id", f"blocked-{index}", error="mention notifications")
                self.assertRegex(error, r"line [1-9]")
                self.assertIn("inline code in a one-line body", error)
        self.assertEqual(self.mutations(), [])
        for index, body in enumerate(("Use `@types/node`.", "```python\n@dataclass\n```",
                                      "```suggestion\n@decorator\n```")):
            self.body.write_text(body)
            self.cli(*args, "--request-id", f"markup-{index}")
        self.assertEqual(len(self.mutations()), 3)

    def test_merge_queue_applies_from_ruleset_or_branch(self):
        self.grant()
        self.responses[f"GET {self.rules_path}"] = [[{"ruleset_id": 52, "type": "merge_queue"}]]
        self.responses[f"GET {self.branch_path}"]["protected"] = True
        self.responses[f"GET {REPO}/rulesets/52?includes_parents=true"] = {
            "id": 52, "enforcement": "active", "current_user_can_bypass": "always",
        }
        args = ("run", PR, "merge", "--method", "squash")
        self.cli(*args, error="merge queue applies")
        self.responses[f"GET {self.rules_path}"][0][0]["type"] = "pull_request"
        self.queue["data"]["repository"]["mergeQueue"] = {"id": "queue"}
        self.cli(*args, error="merge queue applies")
        self.queue = {"errors": [{"message": "query denied"}]}
        self.cli(*args, error="did not confirm the merge queue")
        self.assertEqual(self.mutations(), [])
        self.queue = {"data": {"repository": {"mergeQueue": None}}}
        self.responses[f"PUT {self.pr_path}/merge"] = {"merged": True, "sha": NEXT}
        self.cli(*args)
        self.assertEqual(len(self.mutations()), 1)

    def test_classic_unreadable_allows_clean_merge_with_optional_failure(self):
        self.grant()
        self.responses[f"GET {self.branch_path}"] = {
            "name": BASE, "protected": True, "protection": {"enabled": True},
        }
        self.failures[f"GET {self.branch_path}/protection"] = "gh: unavailable (HTTP 404)\nAdditional scope required"
        self.merge_view["mergeStateStatus"] = "UNSTABLE"
        self.required_checks = [{"name": "publish checks", "state": "FAILURE"}]
        self.cli("run", PR, "push-base", error="without bypass")
        self.cli("run", PR, "merge", "--method", "squash", error="publish checks (FAILURE)")
        self.assertEqual(self.mutations(), [])
        self.required_checks = [{"name": "publish checks", "state": "SUCCESS"}]
        self.responses[f"PUT {self.pr_path}/merge"] = {"merged": True, "sha": NEXT}
        self.cli("run", PR, "merge", "--method", "squash")
        self.assertEqual(len(self.mutations()), 1)

    def test_push_ruleset_bypass_keeps_clean_merge_route(self):
        self.grant()
        self.responses[f"GET {REPO}/rulesets?includes_parents=true&targets=push&per_page=100"] = [
            [{"id": 86, "enforcement": "active"}]]
        self.responses[f"GET {REPO}/rulesets/86?includes_parents=true"] = {
            "id": 86, "enforcement": "active", "current_user_can_bypass": "always",
        }
        self.cli("run", PR, "push-base", error="without bypass")
        self.assertEqual(self.mutations(), [])
        self.responses[f"PUT {self.pr_path}/merge"] = {"merged": True, "sha": NEXT}
        self.cli("run", PR, "merge", "--method", "squash")
        self.assertEqual(len(self.mutations()), 1)

    def test_new_request_id_preserves_deliberate_repeats(self):
        self.grant()
        comment = f"{REPO}/issues/12/comments"
        self.responses[f"POST {comment}"] = {"id": 94}
        review = f"{self.pr_path}/reviews"
        self.responses[f"POST {review}"] = {"id": 97, "commit_id": NEXT}
        args = ("run", PR, "comment", "--body-file", str(self.body))
        first = self.cli(*args, "--request-id", "comment-1")
        self.set_pr(NEXT)
        self.assertEqual(first, self.cli(*args, "--request-id", "comment-1"))
        self.cli(*args, "--request-id", "comment-2")
        self.cli("stop", PR)
        self.answer("Q2", at="2099-01-01T00:00:00Z")
        self.cli("grant", PR, "--call", "Q2")
        self.cli(*args, "--request-id", "comment-3")
        approve = ("run", PR, "approve", "--head", NEXT)
        self.cli(*approve, "--request-id", "approval-1")
        self.responses[f"GET {review}?per_page=100"] = [[{"id": 97, "state": "DISMISSED", "commit_id": NEXT}]]
        self.cli(*approve, "--request-id", "approval-2")
        self.body.write_text("Different content.")
        self.cli(*args, "--request-id", "comment-1", error="different action inputs")
        self.assertEqual([r[1] for r in self.mutations()], [comment] * 3 + [review] * 2)

    def test_ambiguous_merge_retries_at_pinned_head_or_recovers_after_close(self):
        for merged in (False, True):
            with self.subTest(merged=merged):
                if merged:
                    self.set_pr(NEXT)
                    self.answer("Q2", at="2099-01-01T00:00:00Z")
                    self.cli("grant", PR, "--call", "Q2")
                else:
                    self.grant()
                request = f"merge-{merged}"
                args = ("run", PR, "merge", "--method", "squash", "--request-id", request)
                endpoint = f"PUT {self.pr_path}/merge"
                self.failures[endpoint] = 502
                self.cli(*args, error="unknown")
                self.failures.clear()
                self.responses[endpoint] = {"merged": True, "sha": "c" * 40}
                if merged:
                    self.responses[f"GET {self.pr_path}"].update(state="closed", merged=True, merge_commit_sha="c" * 40)
                before = len(self.mutations())
                receipt = self.cli(*args)
                self.assertEqual(receipt["outcome"], "succeeded")
                self.assertEqual(receipt["head"], NEXT if merged else HEAD)
                self.assertEqual(len(self.mutations()), before + (0 if merged else 1))

    def test_operator_resolves_unknown_post_without_posting_and_can_retry(self):
        self.grant()
        path = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body))
        self.failures[f"POST {path}"] = 502
        self.cli(*args, error="unknown")
        self.failures.clear()
        self.responses[f"GET {path}?per_page=100"] = [[]]
        self.responses[f"POST {path}"] = {"id": 94}
        self.cli(*args, error="no matching GitHub confirmation")
        resolve = ("resolve", PR, "1", "--outcome", "not-posted")
        self.cli(*resolve, error="operator or DECIDE", env={"FLEET_NAME": "roleless"})
        self.assertEqual(self.cli(*resolve)["outcome"], "not-posted")
        self.assertEqual(len(self.mutations()), 1)
        self.cli(*args)
        self.assertEqual(len(self.mutations()), 2)
        later = (*args, "--request-id", "confirmed-post")
        self.failures[f"POST {path}"] = 502
        self.cli(*later, error="action 3 unknown")
        self.failures.clear()
        posted = self.cli("resolve", PR, "3", "--outcome", "posted")
        self.assertEqual(posted["outcome"], "succeeded")
        self.assertEqual(self.cli(*later), posted)
        self.assertEqual(len(self.mutations()), 3)

    def test_receipt_initialization_publishes_only_a_complete_database(self):
        import fleet_pr_grant as module
        link = os.link

        def crash_before_publish(src, dest):
            if Path(dest).name == "pr-grants.sqlite3":
                raise OSError("simulated crash")
            link(src, dest)

        with patch.dict(os.environ, self.env), patch.object(module.os, "link", crash_before_publish):
            with self.assertRaisesRegex(OSError, "simulated crash"):
                module.connect()
        self.assertFalse(self.state.joinpath("pr-grants.sqlite3").exists())
        command = [str(FLEET), "pr-grant", "status", PR]
        pending = [subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                   for _ in range(2)]
        for process in pending:
            _, err = process.communicate(timeout=LIMIT)
            self.assertEqual(process.returncode, 0, err)
        self.cli("stop", PR)

    def test_stop_survives_damaged_and_deleted_receipts(self):
        self.grant()
        db = self.state / "pr-grants.sqlite3"
        db.write_bytes(b"")
        self.cli("stop", PR)
        db.unlink()
        self.cli("grant", PR, "--call", "Q1", error="predates the stop")
        self.answer("Q2", at="2026-01-02T00:00:00Z")
        self.cli("grant", PR, "--call", "Q2", error="predates the stop")
        self.answer("Q3", at="2099-01-01T00:00:00Z")
        self.cli("grant", PR, "--call", "Q3")
        db.unlink()
        self.cli("grant", PR, "--call", "Q3", error="already been used")
        self.assertEqual(self.mutations(), [])

    def test_lost_authority_refuses_old_yes_and_allows_new_call(self):
        self.grant()
        self.cli("stop", PR)
        self.answer("Q2", at="2026-01-02T00:00:00Z")
        db = self.state / "pr-grant-authority.sqlite3"
        db.unlink()
        self.cli("grant", PR, "--call", "Q2", error="Do not delete it")
        self.cli("grant", PR, "--call", "Q2", error="Open a fresh call")
        self.answer("Q3", at="2099-01-01T00:00:00Z")
        self.assertEqual(self.cli("grant", PR, "--call", "Q3")["state"], "active")
        self.assertEqual(self.mutations(), [])

    def test_damaged_authority_explains_recovery(self):
        self.grant()
        db = self.state / "pr-grant-authority.sqlite3"
        db.write_bytes(b"damaged")
        err = self.cli("stop", PR, error="Do not delete it")
        self.assertIn("restore it from a trusted backup", err)
        self.cli("run", PR, "approve", "--head", HEAD, error="PR grant authority")
        self.assertEqual(self.mutations(), [])

    def test_damaged_receipts_explain_recovery_and_stop_still_works(self):
        self.grant()
        db = self.state / "pr-grants.sqlite3"
        bad = b"damaged"
        db.write_bytes(bad)
        err = self.cli("run", PR, "approve", "--head", HEAD, error="Do not delete it")
        self.assertIn("Preserve the file and restore it from a trusted backup", err)
        self.cli("stop", PR)
        self.assertEqual(db.read_bytes(), bad)
        self.assertEqual(self.mutations(), [])

    def test_locked_receipts_can_be_retried(self):
        self.grant()
        # One child meets one lock that is held until it exits, so the whole
        # timeout is waited out whatever its value; a short one cannot flake.
        self.env["FLEET_PR_GRANT_DB_TIMEOUT"] = "0.2"
        db = sqlite3.connect(self.state / "pr-grants.sqlite3")
        try:
            db.execute("BEGIN IMMEDIATE")
            err = self.cli("status", PR, error="PR grant receipts are busy; try again")
            self.assertNotIn("restore", err)
        finally:
            db.close()
        self.assertEqual(self.cli("status", PR)["state"], "active")

    def locked_authority_reports_retry_for_every_command(self, mode):
        self.grant()
        self.env["FLEET_PR_GRANT_DB_TIMEOUT"] = "1"
        commands = (
            ("status", PR), ("log", PR), ("grant", PR, "--call", "Q1"), ("stop", PR),
            ("run", PR, "approve", "--head", HEAD, "--request-id", "approve"),
            ("run", PR, "merge", "--method", "squash", "--request-id", "merge"),
            ("resolve", PR, "1", "--outcome", "not-posted"),
        )
        db = self.state / "pr-grant-authority.sqlite3"
        self.configure()
        with sqlite3.connect(db) as locker:
            locker.execute("BEGIN " + mode)
            processes = [subprocess.Popen([str(FLEET), "pr-grant", *args], env=self.env,
                                          text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                         for args in commands]
            try:
                for args, process in zip(commands, processes):
                    with self.subTest(mode=mode, args=args):
                        out, err = process.communicate(timeout=LIMIT)
                        self.assertNotEqual(process.returncode, 0, out)
                        self.assertIn("PR grant authority is busy; try again", err)
                        self.assertNotIn("damaged", err)
                        self.assertNotIn("backup", err)
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                    process.communicate()
        self.assertEqual(self.cli("status", PR)["state"], "active")
        self.assertEqual(self.cli("stop", PR)["state"], "stopped")
        self.assertEqual(self.mutations(), [])

    def test_locked_authority_reports_retry_for_every_command_immediate(self):
        self.locked_authority_reports_retry_for_every_command("IMMEDIATE")

    def test_locked_authority_reports_retry_for_every_command_exclusive(self):
        self.locked_authority_reports_retry_for_every_command("EXCLUSIVE")

    @contextmanager
    def held_cli(self, args, endpoint):
        self.configure(hold=endpoint)
        cmd = [str(FLEET), "pr-grant", *args]
        self.ready.unlink(missing_ok=True)
        self.release.unlink(missing_ok=True)
        with subprocess.Popen(cmd, env=self.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as pending:
            try:
                deadline = time.monotonic() + LIMIT
                while not self.ready.exists() and pending.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.ready.exists())
                yield pending
            finally:
                self.release.touch()

    def cli_with_late_lock(self, args, endpoint, database, *, read_only=False):
        # One child meets one lock that is held until it exits, so the whole
        # timeout is waited out whatever its value; a short one cannot flake.
        self.env["FLEET_PR_GRANT_DB_TIMEOUT"] = "0.2"
        with self.held_cli(args, endpoint) as pending:
            with closing(sqlite3.connect(self.state / database)) as locker:
                if read_only:
                    locker.execute("BEGIN")
                    locker.execute("SELECT 1 FROM grants").fetchall()
                else:
                    locker.execute("BEGIN IMMEDIATE")
                self.release.touch()
                out, err = pending.communicate(timeout=LIMIT)
                self.assertNotEqual(pending.returncode, 0, out)
        return err

    def test_authority_lock_after_host_read_reports_retry_from_write(self):
        self.grant()
        args = ("run", PR, "approve", "--head", HEAD, "--request-id", "locked")
        err = self.cli_with_late_lock(args, self.events_path, "pr-grant-authority.sqlite3")
        self.assertIn("PR grant authority is busy; try again", err)
        self.assertEqual(self.cli("log", PR), [])
        self.assertEqual(self.mutations(), [])

    def test_receipt_read_lock_consumes_yes_and_retry_asks_for_fresh_call(self):
        self.answer()
        err = self.cli_with_late_lock(("grant", PR, "--call", "Q1"), self.events_path,
                                      "pr-grants.sqlite3", read_only=True)
        with self.subTest("initial lock"):
            self.assertIn("yes was used; open a fresh call", err)
            self.assertNotIn("try again", err)
        self.assertIsNone(self.cli("status", PR))
        with self.subTest("retry with a consumed yes"):
            self.cli("grant", PR, "--call", "Q1", error="has already been used; open a fresh call")
        self.answer("Q2")
        self.assertEqual(self.cli("grant", PR, "--call", "Q2")["call"], "Q2")
        self.assertEqual(self.mutations(), [])

    def test_late_receipt_lock_prevents_send_or_reconciles_one_post(self):
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "locked")
        self.responses["POST " + endpoint] = {"id": 7}
        with self.subTest("before host write"):
            err = self.cli_with_late_lock(args, self.events_path, "pr-grants.sqlite3")
            self.assertEqual(self.cli("log", PR), [])
            self.assertEqual(self.mutations(), [])
            self.assertIn("PR grant receipts are busy; try again", err)
        with self.subTest("after host write"):
            err = self.cli_with_late_lock(args, endpoint, "pr-grants.sqlite3")
            self.assertEqual(self.cli("log", PR)[0]["outcome"], "started")
            self.assertIn("action 1 may have been sent", err)
            self.assertIn("retry with the same request ID", err)
        (_, _, posted), = self.mutations()
        self.responses[f"GET {endpoint}?per_page=100"] = [[dict(id=7, body=posted["body"], user=POSTER)]]
        self.assertEqual(self.cli(*args)["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 1)

    def test_late_push_base_receipt_lock_asks_to_check_and_resolve(self):
        self.grant()
        endpoint = f"{REPO}/git/refs/heads/{BASE}"
        self.responses["PATCH " + endpoint] = {"ref": f"refs/heads/{BASE}", "object": {"sha": HEAD}}
        args = ("run", PR, "push-base", "--request-id", "base-locked")
        err = self.cli_with_late_lock(args, endpoint, "pr-grants.sqlite3")
        self.assertIn("action 1 may have been sent", err)
        self.assertIn("check GitHub and use resolve", err)
        self.assertEqual(self.cli("log", PR)[0]["outcome"], "started")
        self.assertEqual(len(self.mutations()), 1)

    def test_refused_comment_checks_marker_before_resending(self):
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        listing = f"GET {endpoint}?per_page=100"
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id")
        for posted in (True, False):
            with self.subTest(posted=posted):
                request_id = f"comment-{posted}"
                self.failures["POST " + endpoint] = 403
                self.cli(*args, request_id, error="refused")
                before = len(self.mutations())
                body = self.mutations()[-1][2]["body"]
                del self.failures["POST " + endpoint]
                self.responses["POST " + endpoint] = {"id": 8}
                if posted:
                    self.failures[listing] = 502
                    with self.subTest("unreadable marker search"):
                        self.cli(*args, request_id, error="HTTP 502")
                        self.assertEqual(len(self.mutations()), before)
                    del self.failures[listing]
                    self.responses[listing] = [[{"id": n, "body": body} for n in (7, 8)]]
                    with self.subTest("ambiguous marker search"):
                        self.cli(*args, request_id, error="ambiguous match")
                        self.assertEqual(len(self.mutations()), before)
                self.responses[listing] = [[{"id": 7, "body": body, "user": POSTER}]] if posted else [[]]
                result = self.cli(*args, request_id)
                self.assertEqual(result["host_id"], "7" if posted else "8")
                self.assertEqual(len(self.mutations()), before if posted else before + 1)
                if not posted:
                    self.assertEqual(self.mutations()[-1][2]["body"], body)

    def review_post_cases(self):
        replies = f"{self.pr_path}/comments"
        reviews = f"{self.pr_path}/reviews"
        return (
            ("reply", ("--comment-id", "11", "--body-file", str(self.body)),
             f"{replies}/11/replies", replies, {"in_reply_to_id": 11}),
            ("review", ("--head", HEAD, "--event", "COMMENT", "--body-file", str(self.body)),
             reviews, reviews, {"commit_id": HEAD, "state": "COMMENTED"}),
            ("approve", ("--head", HEAD), reviews, reviews, {"commit_id": HEAD, "state": "APPROVED"}),
        )

    def test_refused_replies_reviews_and_approvals_check_the_marker(self):
        self.grant()
        for action, flags, endpoint, listing, fields in self.review_post_cases():
            with self.subTest(action=action):
                args = ("run", PR, action, *flags, "--request-id", action)
                submit = f"POST {endpoint}"
                search = f"GET {listing}?per_page=100"
                self.failures[submit] = 422
                self.cli(*args, error="refused")
                before = len(self.mutations())
                body = self.mutations()[-1][2]["body"]
                del self.failures[submit]
                self.responses[submit] = {"id": 8, "commit_id": HEAD}
                self.failures[search] = 502
                with self.subTest("unreadable marker search"):
                    self.cli(*args, error="HTTP 502")
                    self.assertEqual(len(self.mutations()), before)
                del self.failures[search]
                mismatched = {"in_reply_to_id": 12} if action == "reply" else {"commit_id": NEXT}
                self.responses[search] = [[{**fields, **mismatched, "id": 7, "body": body, "user": POSTER}]]
                self.cli(*args, error="no matching GitHub confirmation")
                self.assertEqual(len(self.mutations()), before)
                self.responses[search] = [[dict(fields, id=7, body=body, user=POSTER)]]
                self.assertEqual(self.cli(*args)["host_id"], "7")
                self.assertEqual(len(self.mutations()), before)

    def copied_marker_with_original_deleted_cannot_settle_receipt(self, action):
        self.grant()
        comments = f"{REPO}/issues/12/comments"
        cases = (("comment", ("--body-file", str(self.body)), comments, comments, {}),
                 *self.review_post_cases())
        for case_action, flags, endpoint, listing, fields in cases:
            if case_action != action:
                continue
            with self.subTest(action=action):
                args = ("run", PR, action, *flags, "--request-id", action)
                submit = f"POST {endpoint}"
                search = f"GET {listing}?per_page=100"
                self.failures[submit] = 422
                self.cli(*args, error="refused")
                del self.failures[submit]
                before = len(self.mutations())
                original = dict(fields, id=7, body=self.mutations()[-1][2]["body"], user=POSTER)
                copied = dict(original, id=99, user={"id": 78})
                self.responses[search] = [[copied]]
                self.cli(*args, error="author differs from the posting account")
                self.responses[search] = [[dict(copied, user=None)]]
                self.cli(*args, error="could not verify the author")
                self.assertEqual(self.cli("log", PR)[-1]["outcome"], "refused")
                self.assertEqual(len(self.mutations()), before)
                self.responses[search] = [[original]]
                self.assertEqual(self.cli(*args)["host_id"], "7")
                self.assertEqual(len(self.mutations()), before)
                return
        self.fail(f"no case for {action}")

    def test_copied_marker_with_original_deleted_cannot_settle_comment_receipt(self):
        self.copied_marker_with_original_deleted_cannot_settle_receipt("comment")

    def test_copied_marker_with_original_deleted_cannot_settle_reply_receipt(self):
        self.copied_marker_with_original_deleted_cannot_settle_receipt("reply")

    def test_copied_marker_with_original_deleted_cannot_settle_review_receipt(self):
        self.copied_marker_with_original_deleted_cannot_settle_receipt("review")

    def test_copied_marker_with_original_deleted_cannot_settle_approve_receipt(self):
        self.copied_marker_with_original_deleted_cannot_settle_receipt("approve")

    def test_posting_account_ignores_git_hook_repository(self):
        self.grant()
        git_dir = self.root / "other.git"
        git_env = {name: value for name, value in self.env.items() if not name.startswith("GIT_")}
        subprocess.run(["git", "init", "--bare", str(git_dir)], capture_output=True,
                       env=git_env, check=True)
        subprocess.run(["git", "--git-dir", str(git_dir), "remote", "add", "origin",
                        "https://github.com/other-owner/fixture.git"], env=git_env, check=True)
        env = {"GIT_DIR": str(git_dir)}
        endpoint = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "hook")
        self.failures[f"POST {endpoint}"] = 502
        self.cli(*args, error="action 1 unknown", env=env)
        (_, _, post), = self.mutations()
        self.responses[f"GET {endpoint}?per_page=100"] = [[dict(post, id=7, user=POSTER)]]
        self.assertEqual(self.cli(*args, env=env)["host_id"], "7")
        self.assertEqual(len(self.mutations()), 1)

    def test_unreadable_or_changed_posting_account_cannot_send(self):
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "identity")
        self.responses["GET user"] = {"id": True}
        self.cli(*args, error="could not verify the posting account")
        self.assertEqual(self.mutations(), [])
        self.failures["GET user"] = 502
        self.cli(*args, error="could not verify the posting account")
        self.assertEqual(self.mutations(), [])
        del self.failures["GET user"]
        self.responses["GET user"] = POSTER
        self.failures["POST " + endpoint] = 422
        self.cli(*args, error="refused")
        del self.failures["POST " + endpoint]
        self.responses[f"GET {endpoint}?per_page=100"] = [[]]
        self.responses["GET user"] = {"id": 78}
        reason = self.cli(*args, error="action 1 refused: GitHub posting account changed")
        self.assertIn("Switch back to the earlier GitHub account", reason)
        self.assertIn(f"fleet pr-grant resolve {PR} 1 --outcome not-posted", reason)
        self.assertIn("run again with the same request ID", reason)
        self.assertEqual(len(self.mutations()), 1)

    def parallel_retry_after_4xx_resends_action_once(self, action):
        self.grant()
        for case_action, flags, endpoint, listing, _ in self.review_post_cases():
            if case_action != action:
                continue
            with self.subTest(action=action):
                args = ("run", PR, action, *flags, "--request-id", action)
                submit = f"POST {endpoint}"
                self.failures[submit] = 422
                self.cli(*args, error="refused")
                del self.failures[submit]
                before = len(self.mutations())
                body = self.mutations()[-1][2]["body"]
                self.responses[f"GET {listing}?per_page=100"] = [[]]
                self.responses[submit] = {"id": 8, "commit_id": HEAD}
                with self.held_cli(args, endpoint) as retry:
                    cmd = [str(FLEET), "pr-grant", *args]
                    with subprocess.Popen(cmd, env=self.env, text=True, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE) as concurrent:
                        out, err = concurrent.communicate(timeout=LIMIT)
                    self.assertNotEqual(concurrent.returncode, 0, out)
                    self.assertIn("no matching GitHub confirmation", err)
                    self.release.touch()
                    out, err = retry.communicate(timeout=LIMIT)
                    self.assertEqual(retry.returncode, 0, err)
                result = json.loads(out)
                self.assertEqual(result["host_id"], "8")
                self.assertEqual(self.cli(*args), result)
                self.assertEqual(len(self.mutations()), before + 1)
                self.assertEqual(self.mutations()[-1][2]["body"], body)
            return
        self.fail(f"no case for {action}")

    def test_parallel_retry_after_4xx_resends_reply_once(self):
        self.parallel_retry_after_4xx_resends_action_once("reply")

    def test_parallel_retry_after_4xx_resends_review_once(self):
        self.parallel_retry_after_4xx_resends_action_once("review")

    def test_parallel_retry_after_4xx_resends_approve_once(self):
        self.parallel_retry_after_4xx_resends_action_once("approve")

    def test_operator_resolves_ambiguous_refused_comment_without_sending(self):
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "ambiguous")
        self.failures[f"POST {endpoint}"] = 422
        self.cli(*args, error="action 1 refused")
        search = f"GET {endpoint}?per_page=100"
        self.responses[search] = [[]]
        self.cli(*args, error="action 2 refused")
        self.responses[search] = [[{"id": n, "body": post[2]["body"]}
                                   for n, post in enumerate(self.mutations(), 7)]]
        self.cli(*args, error="action 2 refused: GitHub returned an ambiguous match")
        requests = self.requests.read_bytes()
        resolved = self.cli("resolve", PR, "2", "--outcome", "posted")
        self.assertEqual(resolved["outcome"], "succeeded")
        self.assertEqual(self.cli(*args), resolved)
        self.assertEqual(self.requests.read_bytes(), requests)
        self.assertEqual(len(self.mutations()), 2)

    def test_late_receipt_lock_reports_retry_in_resolve(self):
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        self.failures["POST " + endpoint] = 502
        self.cli("run", PR, "comment", "--body-file", str(self.body), error="unknown")
        self.assertEqual(self.cli("log", PR)[0]["outcome"], "unknown")
        args = pr_grant.parser().parse_args(["resolve", PR, "1", "--outcome", "not-posted"])
        path = self.state / "pr-grants.sqlite3"
        with patch.dict(os.environ, self.env, clear=True), closing(pr_grant.connect()) as db:
            db.execute("PRAGMA busy_timeout = 0")
            with closing(sqlite3.connect(path)) as locker:
                locker.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(pr_grant.Refused, "PR grant receipts are busy; try again"):
                    pr_grant.resolve(db, PR, args)
        self.assertEqual(self.cli("resolve", PR, "1", "--outcome", "not-posted")["outcome"], "not-posted")
        self.assertEqual(len(self.mutations()), 1)

    def test_read_only_authority_prevents_host_write(self):
        if os.geteuid() == 0:
            self.skipTest("root can write a chmod 400 file")
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        self.responses["POST " + endpoint] = {"id": 7}
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "readonly")
        path = self.state / "pr-grant-authority.sqlite3"
        path.chmod(0o400)
        try:
            self.cli("stop", PR, error="readonly database")
            self.cli(*args, error="read-only; cannot record a stop")
            self.assertEqual(self.mutations(), [])
            self.assertEqual(self.cli("log", PR), [])
        finally:
            path.chmod(0o600)
        self.assertEqual(self.cli(*args)["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 1)

    def test_authority_that_becomes_read_only_during_preflight_prevents_send(self):
        if os.geteuid() == 0:
            self.skipTest("root can write a chmod 400 file")
        self.grant()
        endpoint = f"{REPO}/issues/12/comments"
        self.responses["POST " + endpoint] = {"id": 7}
        args = ("run", PR, "comment", "--body-file", str(self.body), "--request-id", "mid-readonly")
        path = self.state / "pr-grant-authority.sqlite3"
        with self.held_cli(args, self.events_path) as pending:
            path.chmod(0o400)
            try:
                self.cli("stop", PR, error="readonly database")
                self.release.touch()
                out, err = pending.communicate(timeout=LIMIT)
                self.assertNotEqual(pending.returncode, 0, out)
                self.assertIn("read-only; cannot record a stop", err)
                self.assertEqual(self.mutations(), [])
                self.assertEqual(self.cli("log", PR), [])
            finally:
                path.chmod(0o600)
        self.assertEqual(self.cli(*args)["outcome"], "succeeded")
        self.assertEqual(len(self.mutations()), 1)

    def test_run_help_discloses_withdrawn_review_gap(self):
        result = subprocess.run([str(FLEET), "pr-grant", "run", "--help"], env=self.env,
                                text=True, capture_output=True, timeout=LIMIT, check=True)
        self.assertIn("withdrawn after eligibility", " ".join(result.stdout.split()))

    def test_pr_view_and_checks_use_owner_repo_with_an_explicit_host(self):
        gh = GitHub()
        view = dict(self.merge_view, mergeStateStatus="UNSTABLE")
        with patch.dict(os.environ, {"GH_HOST": "elsewhere.invalid"}), \
                patch.object(gh, "gh", side_effect=[json.dumps(view), "[]"]) as command:
            gh.require_clean_merge(PR, HEAD, BASE)
        for call in command.call_args_list:
            args = call.args[0]
            self.assertEqual(args[args.index("--repo") + 1], "example-lab/fixture")

    def test_empty_existing_receipt_database_refuses_replay(self):
        self.grant()
        self.cli("stop", PR)
        self.state.joinpath("pr-grants.sqlite3").write_bytes(b"")
        self.cli("grant", PR, "--call", "Q1", error="database is empty")
        self.assertEqual(self.mutations(), [])

    def test_multiline_refusal_keeps_the_full_reason_in_the_receipt(self):
        self.grant()
        message = "gh: Repository rule violations found\n\nAt least 1 approving review is required (HTTP 405)"
        self.failures[f"PUT {self.pr_path}/merge"] = message
        stderr = self.cli("run", PR, "merge", "--method", "squash", error=message)
        self.assertIn("action 1 refused", stderr)
        receipt, = self.cli("log", PR)
        self.assertEqual((receipt["outcome"], receipt["detail"]), ("refused", message))


class GitHubError(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gh"), "GitHub CLI is unavailable")
    def test_actual_cli_reports_multiline_refusal(self):
        reason = "Repository rule violations found\n\nAt least 1 approving review is required"
        response = {"status": 405, "body": {"message": reason}, "headers": {}}

        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self):
                body = json.dumps(response["body"]).encode()
                self.send_response(response["status"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in response["headers"].items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with Server(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as config:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                proxy = f"http://127.0.0.1:{server.server_port}"
                env = dict(GH_CONFIG_DIR=config, GH_ENTERPRISE_TOKEN="fixture", GH_TOKEN="fixture",
                           HTTP_PROXY=proxy, http_proxy=proxy, https_proxy=proxy, HTTPS_PROXY=proxy,
                           NO_PROXY="", no_proxy="")
                host = GitHub()
                host.hostname = "github.localhost"
                with patch.dict(os.environ, env), self.assertRaises(HostError) as caught:
                    host.api("repos/example-lab/fixture/pulls/12/merge", "PUT")
                self.assertTrue(caught.exception.rejected, str(caught.exception))
                self.assertEqual(str(caught.exception), f"gh: {reason} (HTTP 405)")
                response.update(status=422, body={
                    "message": "Unprocessable Entity", "errors": ["Can not approve your own pull request"],
                })
                with patch.dict(os.environ, dict(env, GH_DEBUG="api")), self.assertRaises(HostError) as caught:
                    host.api("repos/example-lab/fixture/pulls/12/merge", "PUT")
                self.assertEqual(caught.exception.status, 422)
                self.assertTrue(caught.exception.rejected)
                self.assertIn("Can not approve your own pull request", str(caught.exception))
                self.assertNotIn("Authorization", str(caught.exception))
                for status, message in ((403, "Forbidden"), (404, "Not Found")):
                    response.update(status=status, body={"message": message},
                                    headers={"X-Accepted-OAuth-Scopes": "repo", "X-OAuth-Scopes": "gist"})
                    with self.subTest(status=status), patch.dict(os.environ, env), self.assertRaises(HostError) as caught:
                        host.api("repos/example-lab/fixture/pulls/12/merge", "PUT")
                    self.assertEqual(caught.exception.status, status)
                    self.assertTrue(caught.exception.rejected)
                    self.assertIn("scope", str(caught.exception))
            finally:
                server.shutdown()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
