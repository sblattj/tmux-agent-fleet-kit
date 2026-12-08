"""Exercise the real fleet dispatch with isolated state and a fake gh executable."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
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
from fleet_pr_grant import GitHub, HostError
from fleet_revisions import apply_revision
from loopback_httpd import Server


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
assert os.environ["GH_HOST"] == "github.com"
args = sys.argv[1:]
if "--repo" in args:
    owner = args[args.index("--repo") + 1].split("/")[0]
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
    deadline = time.monotonic() + 4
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
        self.env.update(PATH=f"{self.root}:{os.environ['PATH']}", FLEET_STATE=str(self.state),
                        GH_HOST="elsewhere.invalid", FIXTURE=str(self.fixture), REQUESTS=str(self.requests), READY=str(self.ready),
                        RELEASE=str(self.release))
        self.responses = {}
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

    def answer(self, call="Q1", words="Yes", by="DECIDE", at=THEN, key=PR, **changes):
        with (self.state / "decisions.jsonl").open("a") as f:
            record = {"id": call, "status": "answered", "answer": words, "answeredAt": at,
                      "question": f"Authorize standing PR actions for {key} until stopped or closed?",
                      "options": [{"letter": "a", "text": YES}]}
            print(json.dumps(dict(record, **changes)), file=f)
        with (self.state / "decisions-log.jsonl").open("a") as f:
            print(json.dumps({"id": call, "at": at, "verbatim": words, "by": by}), file=f)

    def configure(self, **extra):
        self.fixture.write_text(json.dumps(dict(responses=self.responses, failures=self.failures, merge_view=self.merge_view,
                                                queue=self.queue, required_checks=self.required_checks, **extra)))

    def cli(self, *args, error=None, env=None):
        self.configure()
        if args[0] == "run" and "--request-id" not in args:
            args += ("--request-id", sha256(json.dumps(args).encode()).hexdigest())
        result = subprocess.run([str(FLEET), "pr-grant", *args], env=dict(self.env, **(env or {})),
                                text=True, capture_output=True, timeout=8)
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
            return result.stderr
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
        self.answer("Q5", words="a: " + YES, at="2026-01-02T00:00:00Z")
        with (self.state / "decisions-log.jsonl").open("a") as f:
            print(json.dumps({"id": "Q5", "at": THEN, "asker": "lane", "verbatim": "a", "relayedTo": ["lane"]}), file=f)
        self.cli("grant", PR, "--call", "Q5")
        row = self.cli("status", PR)
        self.assertEqual((row["call"], row["words"], row["answered_at"]), ("Q5", "a", "2026-01-02T00:00:00Z"))
        self.assertEqual(self.state.joinpath("pr-grants.sqlite3").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.mutations(), [])

    def pick_command(self, row):
        cmd = [str(FLEET), "decisions", "pick", row["id"]]
        if hasattr(mesh, "decision_version"):
            cmd += ["--version", mesh.decision_version(row)]
        return cmd + ["a"]

    def test_operator_pick_flows_into_grant(self):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        row = {"id": "Q1", "from": "fixture-lane", "at": at, "status": "open",
               "question": f"Authorize standing PR actions for {PR} until stopped or closed?",
               "options": [YES, "Decline the grant"]}
        (self.state / "decisions.jsonl").write_text(json.dumps(row) + "\n")
        cmd = self.pick_command(row)
        result = subprocess.run(cmd, env=dict(self.env, FLEET_ROLE="worker"),
                                capture_output=True, text=True, timeout=8)
        self.assertNotEqual(result.returncode, 0)
        self.cli("grant", PR, "--call", "Q1", error="no answered standing grant")
        result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.cli("grant", PR, "--call", "Q1", error="must have a role", env={"FLEET_NAME": "roleless"})
        self.cli("grant", PR, "--call", "Q1", env={"FLEET_NAME": "fixture-lane", "FLEET_ROLE": "worker"})
        self.assertEqual(self.cli("status", PR)["words"], "a")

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
                path.write_text(json.dumps(call) + "\n")
                result = subprocess.run(self.pick_command(call),
                                        env=self.env, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr)
                if initial or malformed:
                    self.cli("grant", PR, "--call", "Q1", error="open a new call")
                else:
                    self.assertEqual(self.cli("grant", PR, "--call", "Q1")["state"], "active")
        self.assertEqual(self.mutations(), [])

    def test_copied_legacy_pick_never_grants_a_hidden_call(self):
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        options = [YES, "Decline the grant"]
        path = self.state / "decisions.jsonl"
        log = self.state / "decisions-log.jsonl"
        first = {"id": "Q1", "from": "first-lane", "at": THEN, "status": "open",
                 "question": question.replace(PR, "example/lab-fixture#12"), "options": options}
        answer = f"a: {YES}"
        second = dict(first, id="Q2", **{"from": "second-lane"}, question=question,
                      status="answered", answer=answer, answeredAt=THEN, answeredRev=1)
        pick = {"id": "Q2", "via": "ui", "frontend": "cli", "kind": "pick", "at": THEN,
                "verbatim": answer, "relayedTo": ["first-lane", "second-lane"]}
        inline = f"{first['question']} (a) {YES} (b) Decline the grant"
        for escaped, other in (
            (False, first),
            (True, dict(first, status="answered", answer=answer, answeredAt=THEN, answeredRev=1)),
            (False, dict(first, at="2025-12-31T00:00:00Z")),
            (False, dict(first, question=inline)),
            (False, dict(first, question="Different question?", revisions=[{"old": {"question": inline}}])),
        ):
            with self.subTest(escaped=escaped, other=other):
                path.write_text(json.dumps(other) + "\n" + json.dumps(second) + "\n")
                rows = [dict(pick, id="Q1")] if escaped else []
                rows.append(pick)
                log.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.cli("grant", PR, "--call", "Q2", error="open a fresh call")
        path.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n")
        log.write_text(json.dumps(dict(pick, answeredRev=1, relayedTo=["second-lane"])) + "\n")
        self.cli("grant", PR, "--call", "Q2")
        self.assertEqual(self.mutations(), [])

    def test_bound_answer_requires_matching_shown_version_and_revision(self):
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        subject = {"ref": PR, "headSha": HEAD, "state": "open"}
        call = {"id": "Q1", "question": question, "options": [YES], "subject": subject,
                "status": "answered", "answeredAt": THEN, "answer": f"a: {YES}", "answeredRev": 1,
                "shownVersion": "b" * 32, "answerKind": "pick"}
        neighbor = {"id": "Q2", "question": question, "at": THEN, "status": "open"}
        pick = {"id": "Q1", "via": "ui", "frontend": "cli", "kind": "pick",
                "verbatim": call["answer"], "answeredRev": 1, "shownVersion": call["shownVersion"],
                "warning": f"subject {PR} @ {HEAD[:7]} (open) re-checked: unchanged"}
        path = self.state / "decisions.jsonl"
        path.write_text(json.dumps(call) + "\n" + json.dumps(neighbor) + "\n")
        log = self.state / "decisions-log.jsonl"
        for changes in ({"shownVersion": None}, {"shownVersion": "c" * 32}, {"answeredRev": 2}, {"kind": "own"}):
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
        subject = {"ref": PR, "headSha": HEAD, "state": "OPEN"}
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        token = "a82786fbc5c868c2d14c659f096f94b6"
        call = {"id": "Q1", "question": question, "options": [YES], "subject": subject,
                "status": "answered", "answeredAt": THEN, "answer": f"a: {YES}", "answeredRev": 1,
                "shownVersion": token, "answerKind": "pick", "via": "quiet-queue", "answerFrontend": "cli",
                "answerDelivery": {"key": "delivered"}}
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
            ("log", {"kind": "own"}, "missing an explicit current grant answer"),
        ):
            with self.subTest(field=field, changes=changes):
                path.write_text(json.dumps(dict(call, **changes) if field == "call" else call) + "\n")
                log.write_text(json.dumps(dict(pick, **changes) if field == "log" else pick) + "\n")
                self.cli("grant", PR, "--call", "Q1", error=error)
        path.write_text(json.dumps(call) + "\n")
        log.write_text(json.dumps(pick) + "\n")
        self.cli("grant", PR, "--call", "Q1")
        self.assertEqual(self.cli("status", PR)["words"], "a")

    def legacy_copy(self, key, cid, at):
        question = f"Authorize standing PR actions for {key} until stopped or closed?"
        answer = f"a: {YES}"
        call = {"id": cid, "at": at, "from": "second-lane", "status": "answered", "question": question,
                "options": [YES, "Decline the grant"], "answer": answer, "answeredAt": at, "answeredRev": 1}
        log = {"id": cid, "at": at, "via": "ui", "frontend": "cli", "kind": "pick",
               "verbatim": answer, "relayedTo": ["first-lane", "second-lane"]}
        return call, log

    def test_old_inline_desk_pick_refuses_the_other_pr(self):
        at = datetime.now(timezone.utc).isoformat()
        desk = FLEET.parents[1] / "skills" / "running-the-decisions-desk" / "desk.sh"
        goal = FLEET.with_name("fleet-goal")
        env = dict(self.env, FLEET_GOAL_BIN=str(goal))
        subprocess.run([str(goal), "new", str(self.state / "desk.goal.json"), "--goal", "Run the decisions desk"],
                       env=env, text=True, capture_output=True, timeout=8, check=True)
        template = "Authorize standing PR actions for example/lab-fixture#12 until stopped or closed?"
        other = {"id": "Q1", "from": "first-lane", "at": at, "status": "open",
                 "question": f"{template} a) {YES} b) Decline the grant"}
        path = self.state / "decisions.jsonl"
        path.write_text(json.dumps(other) + "\n")
        shown = f"{template} (a) {YES} (b) Decline the grant"
        subprocess.run(["bash", str(desk), "add", "Q1", "first-lane", shown, "first-lane"],
                       env=env, text=True, capture_output=True, timeout=8, check=True)
        # Preserve the answer the old picker copied. This still exercises the reader
        # after DECIDE stops producing legacy copies.
        call, log = self.legacy_copy(PR, "Q2", at)
        with path.open("a") as file:
            print(json.dumps(call), file=file)
        (self.state / "decisions-log.jsonl").write_text(json.dumps(log) + "\n")
        self.cli("grant", PR, "--call", "Q2", error="similar decision call was open")
        self.assertEqual(self.mutations(), [])

    def test_old_pick_compares_stored_and_desk_questions_and_revisions(self):
        template = "Authorize standing PR actions for example/lab-fixture#12 until stopped or closed?"
        opts = [YES, "Decline the grant"]
        inline = f"{template} (a) {opts[0]} (b) {opts[1]}"
        plain = f"{template} a) {opts[0]} b) {opts[1]}"
        store = {"id": "Q1", "from": "first-lane", "at": THEN, "status": "answered",
                 "answer": f"a: {YES}", "answeredAt": THEN, "answeredRev": 1}
        desk = {"id": "Q1", "from": "first-lane", "at": THEN, "status": "open"}
        cases = (
            ("S1 desk inline", dict(store, question=inline), dict(desk, question=inline)),
            ("S2 store plain with matching desk options", dict(store, question=plain), dict(desk, question=inline)),
            ("S3 uppercase and whitespace", dict(store, question=f"  {template.upper()}   (A)  {opts[0]}\t(B) {opts[1]}  "), None),
            ("S4 desk-only with explicit and inline options", None, dict(desk, id="Q50", question=inline, options=opts)),
            ("S5 recommended option", dict(store, question=inline.replace("(a)", "(a, rec)")), None),
            ("S6 desk alias", dict(store, aliases=["Q90"], question=plain), dict(desk, id="Q90", question=inline)),
            ("S7 stored explicit and inline options", dict(store, question=inline, options=opts), None),
            ("S8 inline without spaces", dict(store, question=f"{template}(a){opts[0]}(b){opts[1]}"), None),
            ("S9 lane call mirrored on desk", dict(store, origin="lane", question=plain), dict(desk, question=inline)),
            ("old desk revision", dict(store, question=plain),
             dict(desk, question="Different desk question", revisions=[{"old": {"question": inline}}])),
        )
        for number, (label, stored, mirror) in enumerate(cases, start=100):
            with self.subTest(label=label):
                cid = f"Q{number}"
                (self.state / "pr-grants.sqlite3").unlink(missing_ok=True)
                call, log = self.legacy_copy(PR, cid, THEN)
                rows = [stored, call] if stored else [call]
                (self.state / "decisions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
                (self.state / "desk.goal.json").write_text(json.dumps({"openCalls": [mirror] if mirror else []}))
                (self.state / "decisions-log.jsonl").write_text(json.dumps(log) + "\n")
                self.cli("grant", PR, "--call", cid, error="similar decision call was open")
        call, log = self.legacy_copy(PR, "Q200", THEN)
        call["aliases"] = ["Q201"]
        (self.state / "decisions.jsonl").write_text(json.dumps(call) + "\n")
        mirror = dict(desk, id="Q201", question=call["question"])
        (self.state / "desk.goal.json").write_text(json.dumps({"openCalls": [mirror]}))
        (self.state / "decisions-log.jsonl").write_text(json.dumps(log) + "\n")
        self.assertEqual(self.cli("grant", PR, "--call", "Q200")["state"], "active")
        self.assertEqual(self.mutations(), [])

    def test_grant_notes_distinguish_confirmation_stale_and_unknown(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        old = (now - timedelta(hours=25)).isoformat()
        current = now.isoformat()
        question = f"Authorize standing PR actions for {PR} until stopped or closed?"
        subject = {"ref": PR, "headSha": HEAD, "state": "open"}
        record = {"id": "Q1", "question": question, "options": [YES], "status": "answered",
                  "at": current, "answeredAt": current, "answer": f"a: {YES}", "answeredRev": 1}
        picked = {"id": "Q1", "via": "ui", "frontend": "cli", "kind": "pick",
                  "at": current, "verbatim": record["answer"], "answeredRev": 1}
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
        row = {"id": "Q1", "at": THEN, "asker": "fixture-lane", "verbatim": call["answer"],
               "relayedTo": ["fixture-lane"], "via": "quiet-queue", "frontend": "cli", "kind": "pick",
               "answeredRev": 2, "copiedTo": [], "delivery": {}}
        decision_file.write_text(json.dumps(call) + "\n")

        def recorded(record):
            log_file.write_text(json.dumps(record) + "\n")

        for change in ({"answeredRev": 1}, {"kind": "own"}, {"via": "other"}, {"frontend": "web"}):
            with self.subTest(change=change):
                recorded(dict(row, **change))
                self.cli("grant", PR, "--call", "Q1", error="explicit current grant")
        recorded({key: value for key, value in row.items() if key != "answeredRev"})
        self.cli("grant", PR, "--call", "Q1", error="explicit current grant")
        refusal = "b: Decline the grant"
        decision_file.write_text(json.dumps(dict(call, answer=refusal)) + "\n")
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
        self.responses[f"GET {path}?per_page=100"][0].append({"id": 95, "body": "Edited on GitHub.\r\n" + posted.splitlines()[-1]})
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
        row = {"id": 95, "body": posted, "state": "APPROVED", "commit_id": NEXT}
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
                deadline = time.monotonic() + 3
                while not self.ready.exists() and pending.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(self.ready.exists())
                self.cli(*args, error="action 1 started")
            finally:
                self.release.touch()
            stdout, err = pending.communicate(timeout=5)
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
            _, err = process.communicate(timeout=8)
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
        db = sqlite3.connect(self.state / "pr-grants.sqlite3")
        try:
            db.execute("BEGIN IMMEDIATE")
            err = self.cli("status", PR, error="PR grant receipts are busy; try again")
            self.assertNotIn("restore", err)
        finally:
            db.close()
        self.assertEqual(self.cli("status", PR)["state"], "active")

    def test_run_help_discloses_withdrawn_review_gap(self):
        result = subprocess.run([str(FLEET), "pr-grant", "run", "--help"], env=self.env,
                                text=True, capture_output=True, timeout=8, check=True)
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
