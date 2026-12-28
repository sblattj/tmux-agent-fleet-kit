"""Issue #327: `fleet probe hear` never aims a probe built from work-call text at a repo outside the work owners.

The live call stream carries no call source, so every call is a work call unless listener.json says
probe.callScope "personal". On a work call a problem probe searches only accepted repos whose owner is a work owner
(probe.workOwners, plus the owners of a watch.json prSweep github entry marked "work": true), and a PROBE-ASK goes
only to a work owner's repo. Nothing fits: nothing is sent, one note. Invented owners and lines only.

Run: python3 -m unittest test.test_probe_hear_work   (from the repo root)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, LIB)

WORK = "acme"            # an invented work org
HOME_ACCT = "human-example"  # an invented personal account with public repos
LINE = "the nightly export timed out again"
REF_LINE = "the date picker bug is PR 12"


def call(*lines):
    ev = [{"event": "call_started", "session": "s-327", "clock": "10:00:00"}]
    for i, t in enumerate(lines):
        ev.append({"event": "utterance", "session": "s-327", "clock": "10:00:%02d" % (10 + i),
                   "speaker": "Pat_Example", "text": t})
    return "\n".join(json.dumps(e) for e in ev) + "\n"


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class WorkCallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="probehear327-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "watch"))
        self.env = dict(os.environ)
        self.env.update({"FLEET_STATE": self.state, "FLEET_NAME": "LISTEN", "FLEET_DECIDE": "DECISIONS",
                         "FLEET_ROUTE": "ORCHESTRATOR", "FLEET_TMUX_SOCKET": "probehear327-none",
                         "FLEET_ROLE": "listen", "FLEET_LIVE_GLOB": os.path.join(self.tmp, "live", "*.jsonl"),
                         # a unique serve pattern: a real `whosaid live serve` on this machine never counts
                         "FLEET_LIVE_SERVE_PATTERN": "fleet-test-serve-327-%d" % os.getpid()})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def accept(self, accounts):
        with open(os.path.join(self.state, "watch", "accepted-repos.json"), "w") as f:
            json.dump({"default": list(accounts)[0], "accounts": accounts, "by": "human"}, f)

    def watch_json(self, hosts):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": "Human_Example", "prSweep": {"hosts": hosts}, "sources": []}, f)

    def hear(self, probe, data):
        p = os.path.join(self.tmp, "listener.json")
        with open(p, "w") as f:
            json.dump({"probe": probe}, f)
        return subprocess.run([FLEET, "probe", "hear", "--config", p, "--plain"], input=data,
                              capture_output=True, text=True, timeout=60, env=self.env)

    def route(self):
        return [m["text"] for m in read_jsonl(os.path.join(self.state, "inbox", "ORCHESTRATOR.jsonl"))]

    def desk(self):
        return [m["text"] for m in read_jsonl(os.path.join(self.state, "inbox", "DECISIONS.jsonl"))
                if m["text"].startswith("PROBE-ASK")]

    def briefs(self):
        d = os.path.join(self.state, "decide", "probe-briefs")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []

    # --- the failure case of #327 -------------------------------------------------------------------------------
    def test_work_call_problem_with_only_personal_repos_accepted_sends_nothing(self):
        self.accept({HOME_ACCT: [HOME_ACCT + "/notes", HOME_ACCT + "/dotfiles"]})
        r = self.hear({"minGapSec": 0}, call(LINE))
        self.assertEqual(r.returncode, 0, r.stderr)
        print("RESULT problem-personal-only route=%r" % self.route())
        self.assertEqual(self.route(), [], "no PROBE-REQUEST for a personal repo from a work call")
        self.assertEqual(self.briefs(), [], "no brief holding call text")
        self.assertIn("no work repo", r.stdout)

    def test_work_call_problem_with_mixed_accepted_list_probes_only_the_work_repo(self):
        self.accept({HOME_ACCT: [HOME_ACCT + "/notes"], WORK: [WORK + "/platform"]})
        r = self.hear({"minGapSec": 0, "workOwners": [WORK]}, call(LINE))
        self.assertEqual(r.returncode, 0, r.stderr)
        msgs = self.route()
        self.assertEqual(len(msgs), 1, msgs)
        self.assertTrue(msgs[0].startswith("PROBE-REQUEST probe-1 %s/platform " % WORK), msgs[0])
        self.assertTrue(msgs[0].split("\n")[1].endswith("candidates=%s/platform" % WORK), msgs[0])
        self.assertNotIn(HOME_ACCT, msgs[0])

    def test_prsweep_entry_marked_work_adds_its_owners(self):
        self.accept({HOME_ACCT: [HOME_ACCT + "/notes"], WORK: [WORK + "/platform"]})
        self.watch_json([{"kind": "github", "owners": [HOME_ACCT], "account": HOME_ACCT},
                         {"kind": "github", "owners": [WORK], "account": "human-work", "work": True}])
        self.hear({"minGapSec": 0}, call(LINE))
        msgs = self.route()
        self.assertEqual(len(msgs), 1, msgs)
        self.assertTrue(msgs[0].split("\n")[1].endswith("candidates=%s/platform" % WORK), msgs[0])

    def test_problem_repos_cannot_add_a_personal_repo_to_a_work_call(self):
        self.accept({HOME_ACCT: [HOME_ACCT + "/notes"], WORK: [WORK + "/platform"]})
        r = self.hear({"minGapSec": 0, "workOwners": [WORK], "problemRepos": [HOME_ACCT + "/notes"]}, call(LINE))
        self.assertEqual(self.route(), [])
        self.assertIn("no work repo", r.stdout)

    def test_personal_scope_keeps_every_accepted_repo(self):
        self.accept({HOME_ACCT: [HOME_ACCT + "/notes"]})
        self.hear({"minGapSec": 0, "callScope": "personal"}, call(LINE))
        msgs = self.route()
        self.assertEqual(len(msgs), 1, msgs)
        self.assertTrue(msgs[0].split("\n")[1].endswith("candidates=%s/notes" % HOME_ACCT), msgs[0])

    # --- the PROBE-ASK path ---------------------------------------------------------------------------------------
    def test_work_call_default_alias_at_a_personal_repo_sends_no_ask(self):
        r = self.hear({"minGapSec": 0, "aliases": {"default": HOME_ACCT + "/notes"}}, call(REF_LINE))
        self.assertEqual(r.returncode, 0, r.stderr)
        print("RESULT ask-default-alias desk=%r" % self.desk())
        self.assertEqual(self.desk(), [], "no PROBE-ASK quoting a work line at a personal repo")
        self.assertIn("not a work repo", r.stdout)

    def test_work_call_url_to_a_personal_repo_sends_no_ask(self):
        self.hear({"minGapSec": 0, "workOwners": [WORK]},
                  call("see https://github.com/%s/notes/pull/3 for the same thing" % HOME_ACCT))
        self.assertEqual(self.desk(), [])

    def test_work_call_alias_at_a_work_repo_still_asks(self):
        self.hear({"minGapSec": 0, "workOwners": [WORK], "aliases": {"default": WORK + "/docs"}}, call(REF_LINE))
        self.assertEqual(self.desk(), ['PROBE-ASK %s/docs "%s" (Pat_Example, 10:00:10)' % (WORK, REF_LINE)])

    # --- Q483: a call proxied to another box never starts a probe, whatever the config ------------------------
    def live_transcript(self, meta):
        os.makedirs(os.path.join(self.tmp, "live"), exist_ok=True)
        with open(os.path.join(self.tmp, "live", "call.jsonl"), "w") as f:
            f.write(json.dumps({"meta": meta}) + "\n")

    OPEN = {"minGapSec": 0, "callScope": "personal", "workOwners": [WORK], "aliases": {"default": WORK + "/docs"}}

    def test_pulled_call_sends_nothing(self):
        self.accept({WORK: [WORK + "/platform"]})
        self.live_transcript({"started": 1770026400.0, "source": "remote:http://10.0.0.9:8765"})
        r = self.hear(self.OPEN, call(LINE, REF_LINE))
        print("RESULT proxied-pull route=%r desk=%r" % (self.route(), self.desk()))
        self.assertEqual((self.route(), self.desk(), self.briefs()), ([], [], []))
        self.assertEqual(r.stdout.count("this call is proxied to another box"), 1, r.stdout)

    def test_served_call_sends_nothing(self):
        self.accept({WORK: [WORK + "/platform"]})
        tag = self.env["FLEET_LIVE_SERVE_PATTERN"]
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", tag])
        try:
            r = self.hear(self.OPEN, call(LINE, REF_LINE))
        finally:
            sleeper.kill()
            sleeper.wait()
        print("RESULT proxied-serve route=%r desk=%r" % (self.route(), self.desk()))
        self.assertEqual((self.route(), self.desk(), self.briefs()), ([], [], []))
        self.assertIn("this call is proxied to another box", r.stdout)

    def test_a_failed_pgrep_counts_as_a_serve(self):
        self.accept({WORK: [WORK + "/platform"]})
        fake = os.path.join(self.tmp, "bin", "pgrep")
        os.mkdir(os.path.dirname(fake))
        self.env["PATH"] = os.path.dirname(fake) + os.pathsep + self.env["PATH"]
        for code, sent in ((2, 0), (3, 0), (1, 1)):  # 1: it ran and found no serve
            with open(fake, "w") as f:
                f.write("#!/bin/sh\nexit %d\n" % code)
            os.chmod(fake, 0o755)
            r = self.hear(self.OPEN, call(LINE, REF_LINE))
            self.assertEqual((len(self.route()), len(self.desk()), len(self.briefs())), (sent,) * 3, (code, r.stdout))
            self.assertEqual("this call is proxied to another box" in r.stdout, not sent, (code, r.stdout))

    def test_control_a_local_call_with_the_same_config_probes(self):
        self.accept({WORK: [WORK + "/platform"]})
        self.live_transcript({"started": 1770026400.0, "source": "local"})
        self.hear(self.OPEN, call(LINE, REF_LINE))
        self.assertEqual(len(self.route()), 1, self.route())
        self.assertEqual(len(self.desk()), 1, self.desk())

    def test_control_an_ended_pulled_transcript_does_not_count(self):
        self.accept({WORK: [WORK + "/platform"]})
        self.live_transcript({"started": 1770026400.0, "source": "remote:http://10.0.0.9:8765", "ended": True})
        self.hear(self.OPEN, call(LINE))
        self.assertEqual(len(self.route()), 1, self.route())

    def test_start_problem_from_listen_refuses_a_proxied_call(self):
        self.accept({WORK: [WORK + "/platform"]})
        with open(os.path.join(self.state, "listener.json"), "w") as f:
            json.dump({"probe": {"workOwners": [WORK]}}, f)
        self.live_transcript({"started": 1770026400.0, "source": "remote:http://10.0.0.9:8765"})
        r = subprocess.run([FLEET, "probe", "start", WORK + "/platform", "--problem", "timeout: " + LINE,
                            "--heard", LINE], capture_output=True, text=True, timeout=60, env=self.env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("PROXIED", r.stdout)
        self.assertEqual((self.route(), self.briefs()), ([], []))

    # --- the chokepoint: LISTEN cannot start one around the matcher -----------------------------------------------
    def test_start_problem_from_listen_refuses_a_non_work_repo(self):
        self.accept({HOME_ACCT: [HOME_ACCT + "/notes"]})
        os.makedirs(os.path.join(self.tmp, "live"))
        with open(os.path.join(self.tmp, "live", "call.jsonl"), "w") as f:  # a growing live transcript: a live call
            f.write(json.dumps({"meta": {"started": 1770026400.0}}) + "\n")
        r = subprocess.run([FLEET, "probe", "start", HOME_ACCT + "/notes", "--problem", "timeout: " + LINE,
                            "--heard", LINE], capture_output=True, text=True, timeout=60, env=self.env)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 3, out)
        self.assertIn("NOT WORK", out)
        print("RESULT start-problem-listen rc=%d out=%r" % (r.returncode, out.strip()[:200]))
        self.assertEqual(self.route(), [], out)
        self.assertEqual(self.briefs(), [], out)


if __name__ == "__main__":
    unittest.main()
