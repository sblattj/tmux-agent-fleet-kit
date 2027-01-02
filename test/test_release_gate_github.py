"""fleet release-gate, the github leg (refs #611): GitHub's Linux result for the same commit allows the tag, and the VM
leg runs right after it.

GitHub is a fake `gh` on PATH that answers from a JSON file; no case reaches the network, OrbStack or the live fleet.
Every refusal is the accepted answer with one thing changed, and is checked by its own reason, so it is red without
that one check. Cases: the accepted answer; pull request, push and nightly runs, another sha (run or job), another repo, a fork,
another workflow, a run or part still going, cancelled, skipped, failed, missing, twice, a part of another split, no
"suite complete", an older green run or attempt behind a newer red one, an older run started again and red, a run that was started again meanwhile;
GitHub down, signed out, hanging, or answering something unreadable; the VM leg alone still allows the tag then; the
record keeps both Linux results apart; after-tag runs the VM leg for the tagged commit, a failure there is loud in
status, and no ref ever changes.
Run: python3 -m unittest test/test_release_gate_github.py
"""
import copy
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GATE = os.path.join(ROOT, "bin", "fleet-release-gate")
sys.path.insert(0, os.path.join(ROOT, "lib"))
REPO = "acme/kit"

STUB = """#!/usr/bin/env bash
echo ran >> "$STUB_OUT/%(leg)s.ran"
mode_var=STUB_MODE_%(leg)s
if [ "${!mode_var:-pass}" = pass ]; then echo "GATE-LEG %(leg)s PASS $1 1s"; else echo "GATE-LEG %(leg)s FAIL $1 1s"; exit 1; fi
"""

# answers `gh api PATH` from $GH_FAKE: {"mode", "runs": [...], "jobs": {"ID/ATTEMPT": [...]}, "again": [runs listed once the jobs were read]}
FAKE_GH = """#!/usr/bin/env python3
import json, os, re, sys, time
with open(os.environ["GH_FAKE"] + ".calls", "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
fake = json.load(open(os.environ["GH_FAKE"]))
mode = fake.get("mode", "ok")
if mode == "down":
    sys.exit("error connecting to api.github.com\\ncheck your internet connection")
if mode == "signedout":
    sys.exit("gh: Bad credentials (HTTP 401)")
if mode == "hang":
    time.sleep(20)
if mode == "html":
    print("<html>unicorn</html>"); sys.exit(0)
if mode == "list":
    print("[]"); sys.exit(0)
path = [a for a in sys.argv[1:] if a.startswith("repos/")][0]
if "/actions/workflows/" in path:
    if "again" in fake and "/attempts/" in open(os.environ["GH_FAKE"] + ".calls").read():
        fake["runs"] = fake["again"]
    print(json.dumps({"total_count": fake.get("total", len(fake["runs"])), "workflow_runs": fake["runs"]})); sys.exit(0)
m = re.search(r"/actions/runs/(\\d+)/attempts/(\\d+)/jobs", path)
if m:
    jobs = fake["jobs"][m[1] + "/" + m[2]]
    print(json.dumps({"total_count": fake.get("jobs_total", len(jobs)), "jobs": jobs})); sys.exit(0)
sys.exit("gh: Not Found (HTTP 404)")
"""


def green_run(sha, rid=7001, attempt=1, **over):
    r = {"id": rid, "run_number": rid - 7000, "event": "workflow_dispatch", "head_sha": sha, "head_branch": "release/v9",
         "status": "completed", "conclusion": "success", "run_attempt": attempt, "path": ".github/workflows/tests.yml",
         "html_url": f"https://github.com/{REPO}/actions/runs/{rid}", "repository": {"full_name": REPO},
         "head_repository": {"full_name": REPO}, "run_started_at": f"2026-01-01T{rid - 7000:02}:{attempt:02}:00Z"}
    r.update(over)
    return r


def green_jobs(sha, rid=7001, attempt=1):
    names = [f"suite (ubuntu-latest, {i}/26)" for i in range(1, 27)] + ["suite complete"]
    return [{"id": 100 + n, "run_id": rid, "run_attempt": attempt, "name": name, "head_sha": sha,
             "status": "completed", "conclusion": "success"} for n, name in enumerate(names)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="test_release_gate_github.")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo, self.state, self.out, self.home = (os.path.join(self.tmp, d) for d in ("repo", "state", "out", "home"))
        binp = os.path.join(self.tmp, "bin")
        for d in (self.repo, self.out, self.home, binp):
            os.makedirs(d)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        self.commit("one")
        self.sha = self.git("rev-parse", "HEAD")
        self.stubs = {}
        for leg in ("mac", "linux"):
            self.stubs[leg] = self.script(os.path.join(self.tmp, f"stub_{leg}.sh"), STUB % {"leg": leg})
        self.script(os.path.join(binp, "gh"), FAKE_GH)
        self.path = binp + os.pathsep + os.environ["PATH"]
        self.fake_file = os.path.join(self.tmp, "gh.json")
        self.answer(runs=[green_run(self.sha)], jobs={"7001/1": green_jobs(self.sha)})

    def script(self, path, text):
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, 0o755)
        return path

    def commit(self, text):
        with open(os.path.join(self.repo, "README"), "w") as f:
            f.write(text + "\n")
        self.git("add", "README")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", text)

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def answer(self, **fake):
        if os.path.exists(self.fake_file + ".calls"):
            os.unlink(self.fake_file + ".calls")
        with open(self.fake_file + ".tmp", "w") as f:
            json.dump(fake, f)
        os.replace(self.fake_file + ".tmp", self.fake_file)  # a gate may be reading it

    def gate(self, *args, timeout=120, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "STUB_", "TAFK_GATE_", "GH_"))}
        env.update(FLEET_STATE=self.state, HOME=self.home, STUB_OUT=self.out, PATH=self.path, GH_FAKE=self.fake_file,
                   FLEET_RELEASE_GATE_MAC_LEG=self.stubs["mac"], FLEET_RELEASE_GATE_LINUX_LEG=self.stubs["linux"],
                   FLEET_RELEASE_GATE_GITHUB_WAIT="0", FLEET_TEST_BOX_CHECK="off")
        env.update(extra)
        return subprocess.run([sys.executable, GATE, *args], cwd=self.repo, env=env, capture_output=True, text=True,
                              timeout=timeout)

    def record(self):
        with open(os.path.join(self.state, "release-gate", f"{self.sha}.json")) as f:
            return json.load(f)

    def ran(self, leg):
        return os.path.exists(os.path.join(self.out, f"{leg}.ran"))


class Accept(Base):
    def test_mac_and_github_allow_the_tag_and_the_record_says_which_proof(self):
        p = self.gate("run", "--legs", "mac,github")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertRegex(p.stdout, rf"(?m)^GATE PASS {self.sha} ")
        self.assertFalse(self.ran("linux"))
        rec = self.record()
        self.assertEqual((rec["overall"], rec["linux_proof"], rec["install_ok"]), ("PASS", "github", False))
        self.assertNotIn("linux", rec["legs"])
        self.assertEqual(rec["legs"]["github"]["proof"],
                         {"run": 7001, "attempt": 1, "url": f"https://github.com/{REPO}/actions/runs/7001"})
        s = self.gate("status", self.sha)
        self.assertEqual(s.returncode, 0, s.stdout)
        self.assertRegex(s.stdout, rf"(?m)^GATE PASS {self.sha} .*Linux proof: GitHub run 7001 attempt 1")
        self.assertRegex(s.stdout, rf"(?m)^GATE-LEG linux MISSING {self.sha} .*after-tag")
        self.assertEqual(self.gate("status", self.sha, "--install").returncode, 1)  # the VM leg is still to come

    def test_github_alone_takes_no_test_slot_and_is_not_enough(self):
        p = self.gate("run", "--legs", "github")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("SLOT", p.stdout)
        self.assertEqual(self.record()["overall"], "FAIL")
        self.assertEqual(self.gate("status", self.sha).returncode, 1)

    def test_waiting_for_github_alone_holds_no_slot_and_halves_no_share(self):
        self.commit("another commit")
        other = self.git("rev-parse", "HEAD")
        self.script(self.stubs["mac"], (STUB % {"leg": "mac"}).replace(
            "echo ran", 'echo "$FLEET_TEST_SLOT_JOBS" >> "$STUB_OUT/jobs"\necho ran', 1))
        self.answer(runs=[green_run(self.sha, status="queued", conclusion=None)], jobs={"7001/1": green_jobs(self.sha)})
        got = []
        first = threading.Thread(target=lambda: got.append(self.gate(
            "run", "--commit", self.sha, "--legs", "mac,github", FLEET_TEST_SLOTS="1",
            FLEET_RELEASE_GATE_GITHUB_WAIT="90", FLEET_RELEASE_GATE_GITHUB_POLL="0.1")))
        first.start()
        self.addCleanup(first.join)
        end = time.monotonic() + 60
        while time.monotonic() < end and not self.ran("mac"):
            time.sleep(0.05)
        self.assertTrue(self.ran("mac"))
        p = self.gate("run", "--commit", other, "--legs", "mac", "--timeout", "40", FLEET_TEST_SLOTS="1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)  # the box's only slot is free
        self.assertTrue(first.is_alive(), "the first gate ended early, so this proved nothing")
        self.answer(runs=[green_run(self.sha)], jobs={"7001/1": green_jobs(self.sha)})
        first.join(60)
        self.assertEqual(got[0].returncode, 0, got[0].stdout + got[0].stderr)
        with open(os.path.join(self.out, "jobs")) as f:
            shares = f.read().split()
        self.assertEqual(len(shares), 2)
        self.assertEqual(shares[0], shares[1])

    def test_a_failed_mac_leg_still_blocks(self):
        self.assertEqual(self.gate("run", "--legs", "mac,github", STUB_MODE_mac="fail").returncode, 1)
        self.assertEqual(self.gate("status", self.sha).returncode, 1)

    def test_newest_attempt_counts(self):
        self.answer(runs=[green_run(self.sha, attempt=2)], jobs={"7001/2": green_jobs(self.sha, attempt=2)})
        self.assertEqual(self.gate("run", "--legs", "github").returncode, 0)
        self.assertEqual(self.record()["legs"]["github"]["proof"]["attempt"], 2)

    def test_a_push_run_for_the_same_commit_beside_it_changes_nothing(self):
        red = green_run(self.sha, rid=7009, event="push", conclusion="failure")
        self.answer(runs=[red, green_run(self.sha)], jobs={"7001/1": green_jobs(self.sha)})
        self.assertEqual(self.gate("run", "--legs", "github").returncode, 0)

    def test_an_amended_commit_starts_without_any_result(self):
        self.assertEqual(self.gate("run", "--legs", "mac,github").returncode, 0)
        self.commit("amended")
        self.assertEqual(self.gate("status", "HEAD").returncode, 3)
        self.assertEqual(self.gate("run", "--legs", "mac,github").returncode, 1)  # GitHub's list names the old commit

    def test_it_waits_for_a_run_that_is_still_going(self):
        going = green_run(self.sha, status="in_progress", conclusion=None)
        self.answer(runs=[going], jobs={"7001/1": green_jobs(self.sha)})
        # the fake turns green on its second listing
        with open(self.fake_file + ".next", "w") as f:
            json.dump({"runs": [green_run(self.sha)], "jobs": {"7001/1": green_jobs(self.sha)}}, f)
        text = FAKE_GH.replace('fake = json.load(open(os.environ["GH_FAKE"]))',
                               'n = len(open(os.environ["GH_FAKE"] + ".calls").readlines())\n'
                               'fake = json.load(open(os.environ["GH_FAKE"] + (".next" if n > 1 else "")))')
        self.script(os.path.join(self.tmp, "bin", "gh"), text)
        p = self.gate("run", "--legs", "github", FLEET_RELEASE_GATE_GITHUB_WAIT="60", FLEET_RELEASE_GATE_GITHUB_POLL="0.1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


class Refuse(Base):
    def refused(self, why, **fake):
        base = {"runs": [green_run(self.sha)], "jobs": {"7001/1": green_jobs(self.sha)}}
        base.update(fake)
        self.answer(**base)
        p = self.gate("run", "--legs", "mac,github")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertRegex(p.stdout, rf"(?m)^GATE FAIL {self.sha} ")
        rec = self.record()
        reason = rec["legs"]["github"]["reason"]
        self.assertRegex(reason, why)
        self.assertNotIn("\n", reason)
        with open(rec["legs"]["github"]["log"]) as f:
            self.assertNotIn("Traceback", f.read())
        self.assertEqual((rec["overall"], rec["linux_proof"]), ("FAIL", "none"))
        self.assertNotIn("proof", rec["legs"]["github"])
        s = self.gate("status", self.sha)
        self.assertEqual(s.returncode, 1)
        self.assertRegex(s.stdout, why)

    def job(self, name, **change):
        jobs = green_jobs(self.sha)
        for j in jobs:
            if j["name"] == name:
                j.update(change)
        return {"7001/1": jobs}

    def test_runs_nobody_started_by_hand(self):
        for event in ("pull_request", "push", "schedule"):
            with self.subTest(event):
                self.refused("no hand-started tests.yml run", runs=[green_run(self.sha, event=event)])

    def test_run_fields(self):
        other = "f" * 40
        for why, over in [
                ("no hand-started tests.yml run", {"head_sha": other}),
                ("belongs to other/kit, not acme/kit", {"repository": {"full_name": "other/kit"}}),
                ("comes from the fork other/kit", {"head_repository": {"full_name": "other/kit"}}),
                ("is a run of .github/workflows/other.yml", {"path": ".github/workflows/other.yml"}),
                ("still in_progress", {"status": "in_progress", "conclusion": None}),
                ("still queued", {"status": "queued", "conclusion": None}),
                ("run 7001 attempt 1 ended failure", {"conclusion": "failure"}),
                ("run 7001 attempt 1 ended cancelled", {"conclusion": "cancelled"})]:
            with self.subTest(why):
                self.refused(why, runs=[green_run(self.sha, **over)])

    def test_part_states(self):
        part = "suite (ubuntu-latest, 7/26)"
        for state in ("cancelled", "skipped", "failure", "neutral"):
            with self.subTest(state):
                self.refused(rf"Linux part 7/26 is {state}", jobs=self.job(part, conclusion=state))
        self.refused("Linux part 7/26 is in_progress", jobs=self.job(part, status="in_progress", conclusion=None))
        self.refused("Linux part 7/26 tested f{40}", jobs=self.job(part, head_sha="f" * 40))

    def test_part_list(self):
        jobs = green_jobs(self.sha)
        self.refused("Linux part 7/26 is missing", jobs={"7001/1": [j for j in jobs if " 7/26" not in j["name"]]})
        self.refused("Linux part 7/26 is there 2 times", jobs={"7001/1": jobs + [copy.deepcopy(jobs[6])]})
        self.refused("not the whole suite in 26 parts: suite \\(ubuntu-latest, 1/2\\)",
                     jobs={"7001/1": jobs + [dict(jobs[0], name="suite (ubuntu-latest, 1/2)")]})

    def test_suite_complete(self):
        jobs = green_jobs(self.sha)
        self.refused("suite complete is missing", jobs={"7001/1": jobs[:-1]})
        self.refused("suite complete is failure", jobs=self.job("suite complete", conclusion="failure"))
        self.refused("suite complete is skipped", jobs=self.job("suite complete", conclusion="skipped"))

    def test_an_older_green_result_never_stands_in_for_a_newer_red_one(self):
        self.refused("run 7002 attempt 1 ended failure",
                     runs=[green_run(self.sha, rid=7002, conclusion="failure"), green_run(self.sha)])
        self.refused("run 7001 attempt 2 ended failure", runs=[green_run(self.sha, attempt=2, conclusion="failure")],
                     jobs={"7001/1": green_jobs(self.sha), "7001/2": green_jobs(self.sha, attempt=2)})

    def test_an_older_run_started_again_after_the_newest_one_counts_too(self):
        late = {"attempt": 2, "run_started_at": "2026-01-01T09:00:00Z"}
        both = lambda **over: [green_run(self.sha, rid=7002), green_run(self.sha, **{**late, **over})]
        jobs = {"7002/1": green_jobs(self.sha, rid=7002)}
        self.refused("run 7001 attempt 2, started after run 7002, ended failure", runs=both(conclusion="failure"), jobs=jobs)
        self.refused("run 7001 attempt 2, started after run 7002, is still queued", runs=both(status="queued", conclusion=None),
                     jobs=jobs)
        red = green_run(self.sha, rid=7002, conclusion="failure")  # final, whatever the older one is still doing
        self.refused("run 7002 attempt 1 ended failure", runs=[red, both(status="queued", conclusion=None)[1]], jobs=jobs)
        for runs in (both(), [green_run(self.sha, rid=7002), green_run(self.sha, conclusion="failure")]):  # green, or red before
            self.answer(runs=runs, jobs=jobs)
            self.assertEqual(self.gate("run", "--legs", "github").returncode, 0)
            self.assertEqual(self.record()["legs"]["github"]["proof"]["run"], 7002)

    def test_a_run_started_again_while_it_is_read(self):
        self.refused("run 7001 was started again", again=[green_run(self.sha, attempt=2)])
        self.refused("run 7001 was started again", again=[green_run(self.sha, status="queued", conclusion=None)])
        self.refused("run 7002 was started while run 7001 was read",
                     again=[green_run(self.sha), green_run(self.sha, rid=7002, conclusion="failure")])

    def test_github_down_or_unreadable(self):
        self.refused("GitHub can't be read: error connecting to api.github.com", mode="down")
        self.refused("GitHub can't be read: gh: Bad credentials", mode="signedout")
        for mode in ("html", "list"):
            self.refused("GitHub's answer can't be read", mode=mode)
        self.refused("GitHub's answer can't be read", runs=[{"id": 1}])
        self.refused("GitHub's answer can't be read: 27 of 30 jobs", jobs_total=30)
        self.refused("GitHub's answer can't be read: 1 of 200 runs", total=200)

    def test_a_call_that_hangs_is_cut(self):
        self.answer(mode="hang")
        p = self.gate("run", "--legs", "github", FLEET_RELEASE_GATE_GITHUB_CALL="1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("GitHub can't be read: no answer in 1 s", self.record()["legs"]["github"]["reason"])

    def test_a_setting_that_is_no_number_says_so(self):
        self.answer(mode="down")
        for name in ("WAIT", "POLL", "CALL"):
            with self.subTest(name):
                self.gate("run", "--legs", "github", **{f"FLEET_RELEASE_GATE_GITHUB_{name}": "x"})
                self.assertIn(f"FLEET_RELEASE_GATE_GITHUB_{name} is not a number of seconds",
                              self.record()["legs"]["github"]["reason"])

    def test_a_record_that_names_no_run_is_no_proof(self):
        self.assertEqual(self.gate("run", "--legs", "mac,github").returncode, 0)
        path = os.path.join(self.state, "release-gate", f"{self.sha}.json")
        for proof in (None, "x", {}, {"run": 7001}):
            with self.subTest(proof=proof):
                rec = self.record()
                rec["legs"]["github"]["proof"] = proof
                with open(path, "w") as f:
                    json.dump(rec, f)
                s = self.gate("status", self.sha)
                self.assertEqual((s.returncode, s.stderr), (1, ""))
                self.assertRegex(s.stdout, rf"(?m)^GATE FAIL {self.sha} ")

    def test_a_missing_gh(self):
        import fleet_gate_github as g
        with mock.patch.dict(os.environ, PATH=self.out):  # a folder without any gh
            with self.assertRaisesRegex(g.Refused, "GitHub can't be read: gh does not start") as c:
                g.ask("x")
        self.assertEqual(c.exception.kind, "unread")

    def test_gh_is_asked_about_github_com_without_colours(self):
        import fleet_gate_github as g
        self.script(os.path.join(self.tmp, "bin", "gh"), "#!/usr/bin/env python3\nimport json, os\nprint(json.dumps(dict(os.environ)))\n")
        with mock.patch.dict(os.environ, PATH=self.path, GH_HOST="git.example.invalid", GH_FORCE_TTY="1", CLICOLOR_FORCE="1", KEPT="1"):
            got = g.ask("x")
        self.assertEqual({k for k in ("GH_HOST", "GH_FORCE_TTY", "CLICOLOR_FORCE", "KEPT") if k in got}, {"KEPT"})

    def test_a_pass_that_names_no_run_is_a_fail(self):
        loader = importlib.machinery.SourceFileLoader("release_gate_under_test", GATE)
        gate = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(gate)
        log = os.path.join(self.tmp, "github.log")
        for proof, verdict in (("", "FAIL"), ('github: PROOF {"attempt": 1, "run": 7001, "url": "u"}\n', "PASS")):
            with open(log, "w") as f:
                f.write(f"{proof}GATE-LEG github PASS {self.sha} 1s\n")
            leg = types.SimpleNamespace(leg="github", sha=self.sha, rc=0, log=log, timed_out=False, stopped=False, error=None,
                                        t0=0, t1=1, started="", ended="")
            got = gate.Leg.result(leg)
            self.assertEqual((got["verdict"], got["reason"]), (verdict, "" if proof else "the leg named no GitHub run"))

    def test_origin_forms(self):
        import fleet_gate_github as g
        for url in ("https://github.com/acme/kit", "https://github.com/acme/kit.git", "https://me@github.com/acme/kit.git/",
                    "git@github.com:acme/kit.git", "github.com:acme/kit", "ssh://git@github.com/acme/kit.git",
                    "ssh://git@github.com:22/acme/kit.git", "ssh://git@ssh.github.com:443/acme/kit.git"):
            with self.subTest(url):
                self.assertEqual(g.slug(url), REPO)
        for url in ("", None, "/srv/kit.git", "https://github.com.example.invalid/acme/kit", "https://git.example.invalid/github.com/acme/kit",
                    "git@example.invalid:github.com/acme/kit", "https://github.com/acme"):
            with self.subTest(url):
                self.assertRaises(g.Refused, g.slug, url)

    def test_no_github_origin(self):
        self.git("remote", "set-url", "origin", "https://git.example.invalid/acme/kit.git")
        self.refused("origin is not a github.com repository")

    def test_the_gate_time_limit_says_what_it_waited_for(self):
        self.answer(runs=[green_run(self.sha, status="queued", conclusion=None)], jobs={})
        p = self.gate("run", "--legs", "github", "--timeout", "15", FLEET_RELEASE_GATE_GITHUB_WAIT="",
                      FLEET_RELEASE_GATE_GITHUB_POLL="0.1")
        self.assertEqual(p.returncode, 1)
        self.assertRegex(self.record()["legs"]["github"]["reason"], "timed out.*still queued")


class VmLeg(Base):
    def setUp(self):
        super().setUp()
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "tag", "-a", "v9.0.0", "-m", "v9.0.0")
        self.commit("later work on main")  # HEAD is past the tag: after-tag must test the tagged commit

    def refs(self):
        return self.git("for-each-ref"), self.git("rev-parse", "HEAD")

    def test_with_github_down_the_vm_leg_still_allows_the_tag(self):
        self.answer(mode="down")
        self.assertEqual(self.gate("run", "--commit", self.sha, "--legs", "mac,github").returncode, 1)
        self.assertEqual(self.gate("status", self.sha).returncode, 1)
        p = self.gate("run", "--commit", self.sha, "--legs", "linux")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.record()["legs"]["github"]["verdict"], "FAIL")  # still in the record, and no obstacle
        s = self.gate("status", self.sha)
        self.assertEqual(s.returncode, 0, s.stdout)
        self.assertRegex(s.stdout, rf"(?m)^GATE PASS {self.sha} .*Linux proof: VM leg")
        self.assertEqual(self.gate("status", self.sha, "--install").returncode, 0)
        self.assertEqual(self.record()["linux_proof"], "vm")

    def test_the_exit_code_of_a_whole_gate_is_its_gate_line(self):
        self.answer(mode="down")
        p = self.gate("run", "--commit", self.sha, "--legs", "mac,linux,github")
        self.assertRegex(p.stdout, rf"(?m)^GATE PASS {self.sha} .*Linux proof: VM leg")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.gate("run", "--commit", self.sha, "--legs", "linux", STUB_MODE_linux="fail").returncode, 1)
        self.answer(runs=[green_run(self.sha)], jobs={"7001/1": green_jobs(self.sha)})
        self.gate("run", "--commit", self.sha, "--legs", "mac", STUB_MODE_mac="fail")
        p = self.gate("run", "--commit", self.sha, "--legs", "linux,github")  # no mac leg in it: only what it ran counts
        self.assertRegex(p.stdout, rf"(?m)^GATE FAIL {self.sha} ")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.gate("run", "--commit", self.sha, "--legs", "linux", STUB_MODE_linux="fail")
        p = self.gate("run", "--commit", self.sha, "--legs", "mac,github")  # both pass, the VM's failure stays
        self.assertRegex(p.stdout, rf"(?m)^GATE FAIL {self.sha} ")
        self.assertEqual(p.returncode, 1, p.stdout)

    def test_the_default_run_never_asks_github(self):
        self.answer(mode="down")
        self.assertEqual(self.gate("run", "--commit", self.sha).returncode, 0)
        self.assertFalse(os.path.exists(self.fake_file + ".calls"))
        self.assertEqual(self.gate("status", self.sha).returncode, 0)

    def test_after_tag_runs_the_vm_leg_for_the_tagged_commit(self):
        self.assertEqual(self.gate("run", "--commit", self.sha, "--legs", "mac,github").returncode, 0)
        before = self.refs()
        p = self.gate("after-tag", "v9.0.0")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertRegex(p.stdout, rf"(?m)^GATE-LEG linux PASS {self.sha} ")
        rec = self.record()
        self.assertEqual((rec["linux_proof"], rec["install_ok"], rec["tag"]), ("github+vm", True, "v9.0.0"))
        self.assertEqual(rec["legs"]["github"]["proof"]["run"], 7001)  # kept beside the VM's
        self.assertEqual(self.gate("status", "v9.0.0", "--install").returncode, 0)
        self.assertEqual(self.refs(), before)

    def test_a_failed_vm_leg_after_the_tag_is_loud_and_moves_nothing(self):
        self.assertEqual(self.gate("run", "--commit", self.sha, "--legs", "mac,github").returncode, 0)
        before = self.refs()
        p = self.gate("after-tag", "v9.0.0", STUB_MODE_linux="fail")
        self.assertEqual(p.returncode, 1)
        for out in (p.stdout, self.gate("status", "v9.0.0").stdout):
            self.assertRegex(out, rf"(?m)^!!! VM LEG FAILED AFTER THE TAG v9.0.0 {self.sha}: do not install v9.0.0")
            self.assertRegex(out, rf"(?m)^GATE FAIL {self.sha} ")
        self.assertEqual(self.gate("status", "v9.0.0").returncode, 1)
        self.assertEqual(self.gate("status", "v9.0.0", "--install").returncode, 1)
        self.assertEqual(self.refs(), before)
        # a later look at GitHub alone keeps the VM's failure and the tag's name
        self.gate("run", "--commit", self.sha, "--legs", "github")
        self.assertIn("!!! VM LEG FAILED AFTER THE TAG v9.0.0", self.gate("status", self.sha).stdout)

    def test_a_failed_vm_leg_before_the_tag_blocks_it_whatever_github_says(self):
        self.gate("run", "--commit", self.sha, "--legs", "mac,linux,github", STUB_MODE_linux="fail")
        s = self.gate("status", self.sha)
        self.assertEqual(s.returncode, 1, s.stdout)
        self.assertNotIn("AFTER THE TAG", s.stdout)
        self.assertRegex(s.stdout, rf"(?m)^!!! VM LEG FAILED {self.sha}: do not tag it")
        self.answer(mode="down")  # a later look at a GitHub that is down keeps the line
        self.gate("run", "--commit", self.sha, "--legs", "github")
        self.assertRegex(self.gate("status", self.sha).stdout, rf"(?m)^!!! VM LEG FAILED {self.sha}: do not tag it")

    def test_a_leg_named_twice_runs_once(self):
        self.assertEqual(self.gate("run", "--commit", self.sha, "--legs", "mac,mac").returncode, 0)
        with open(os.path.join(self.out, "mac.ran")) as f:
            self.assertEqual(f.read().split(), ["ran"])

    def test_after_tag_takes_a_lightweight_tag(self):
        self.git("tag", "light", self.sha)
        self.assertEqual(self.gate("after-tag", "light").returncode, 0)
        self.assertEqual(self.record()["tag"], "light")

    def test_after_tag_wants_a_tag(self):
        for name in ("v9.9.9", "main", self.sha, "v9.0.0~0"):
            p = self.gate("after-tag", name)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
            self.assertIn("is not a tag", p.stderr)
        self.assertFalse(self.ran("linux"))


class Shape(unittest.TestCase):
    def test_the_parts_are_the_workflows(self):
        import fleet_gate_github as g
        with open(os.path.join(ROOT, ".github", "workflows", "tests.yml")) as f:
            text = f.read()
        self.assertEqual({int(n) for n in re.findall(r'"ubuntu-latest","part":"\d+/(\d+)"', text)}, {g.LINUX_PARTS})
        self.assertIn(f"--expect Linux={g.LINUX_PARTS} ", text)
        self.assertIn(f"name: {g.CHECK_JOB}\n", text)
        self.assertIn("name: suite (${{ matrix.os }}, ${{ matrix.part }})", text)

    def test_a_run_still_going_outlasts_the_wait_for_a_missing_one(self):
        import fleet_gate_github as g
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_RELEASE_GATE_GITHUB_")}
        clock, looks = [0.0], []

        def look(kinds):
            def answer(repo, sha):
                looks.append(sha)
                if len(looks) > len(kinds):
                    return {"run": 1}
                raise g.Refused("not yet", kinds[len(looks) - 1])
            return answer

        def sleep(secs):
            clock[0] += secs

        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(g, "time") as t:
            t.monotonic, t.sleep = (lambda: clock[0]), sleep
            hour = ["going"] * 120  # polled every 30 s
            for kinds, comes in ((hour, True), (hour + ["unread"] * 5, True), (["absent"] * 120, False), (hour + ["unread"] * 40, False)):
                looks.clear()
                with self.subTest(kinds=(len(kinds), kinds[-1])), mock.patch.object(g, "look", look(kinds)):
                    if comes:
                        self.assertEqual(g.wait(REPO, "s", lambda _: None), {"run": 1})
                    else:
                        self.assertRaises(g.Refused, g.wait, REPO, "s", lambda _: None)

    def test_readme_order(self):
        with open(os.path.join(ROOT, "README.md")) as f:
            sec = re.search(r"^## Releasing the kit\n(.*?)(?=^## )", f.read(), re.M | re.S)[1]
        steps = ["gh workflow run tests.yml", "--legs mac,github", "fleet release-gate status \"$(git rev-parse vX.Y.Z^{commit})\"",
                 "git push origin vX.Y.Z", "fleet release-gate after-tag vX.Y.Z", "fleet release-gate status vX.Y.Z --install"]
        order = sec[sec.index("The order for a release:"):]
        at = [order.index(s) for s in steps]
        self.assertEqual(at, sorted(at))
        for rule in ("never moved or deleted", "new patch release", "--legs linux"):
            self.assertIn(rule, sec)


if __name__ == "__main__":
    unittest.main()
