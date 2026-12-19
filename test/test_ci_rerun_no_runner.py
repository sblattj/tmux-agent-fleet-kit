"""The no-runner re-run rule (test/ci_rerun_no_runner.py, .github/workflows/rerun-no-runner.yml) fires only when it should (#943).

A tests run attempt is re-run ("re-run failed jobs") only when it ended failure, every job that is not green is either a
part GitHub cancelled before a runner picked it up (no steps, no runner, a "not acquired" annotation) or the
`suite complete` check, no job says a person cancelled the run, and the attempt is 1 or 2 (at most 2 re-runs a run).

- decide: recorded run, job and annotation JSON of real runs (test/fixtures/ci_rerun_no_runner/): no-runner only
  (push attempt 2 and a manual attempt 1) re-runs; a real failure beside the no-runner part, a person cancel, the
  whole-run cancel where 31 parts never got a runner, and a third attempt do not. Mutated copies: attempt 2 still
  re-runs, attempt 3 does not; a no-runner part with no annotation, with a runner name or with steps does not; a
  person-cancel annotation on any job does not; a skipped job does not block.
- cli: the script run against a fake `gh` on PATH serving those fixtures POSTs rerun-failed-jobs once for the
  re-run cases and never for the others, and not when the run has moved on to a newer attempt meanwhile.
- workflow: rerun-no-runner.yml runs on the tests workflow's completed runs, only for a failure conclusion, with
  actions: write, and passes the run id and attempt to the script; tests.yml's header points at it.
Run: python3 -m unittest test/test_ci_rerun_no_runner.py
"""
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIX = os.path.join(HERE, "fixtures", "ci_rerun_no_runner")
SCRIPT = os.path.join(HERE, "ci_rerun_no_runner.py")
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "rerun-no-runner.yml")
TESTS_YML = os.path.join(ROOT, ".github", "workflows", "tests.yml")
REPO = "sblattj/tmux-agent-fleet-kit"

RERUN = ["no_runner_only", "no_runner_only_dispatch"]
SKIP = ["mixed_real_failure", "person_cancel", "whole_run_cancel", "third_attempt"]


def load(name):
    with open(os.path.join(FIX, name + ".json")) as f:
        return json.load(f)


def module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ci_rerun_no_runner", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def decide(case):
    return module().decide(case["run"], case["jobs"], case["annotations"])


def no_runner_jobs(case):
    return [j for j in case["jobs"] if j["conclusion"] == "cancelled" and not j["steps"]]


class Decide(unittest.TestCase):
    def test_fixtures_are_the_shapes_they_name(self):
        whole = load("whole_run_cancel")
        self.assertEqual(whole["run"]["conclusion"], "cancelled")
        names = [j["name"] for j in no_runner_jobs(whole)]
        self.assertEqual(sum("ubuntu-latest" in n for n in names), 26, names)
        self.assertEqual(sum("macos-latest" in n for n in names), 5, names)
        person = "The run was canceled by @"
        self.assertTrue(all(any(m.startswith(person) for m in whole["annotations"][str(j["id"])]) for j in no_runner_jobs(whole)))
        self.assertTrue(any(m.startswith(person) for v in load("person_cancel")["annotations"].values() for m in v))
        self.assertEqual(load("third_attempt")["run"]["run_attempt"], 3)
        for name in RERUN:
            case = load(name)
            self.assertEqual(case["run"]["conclusion"], "failure", name)
            self.assertTrue(no_runner_jobs(case), name)

    def test_no_runner_only_reruns(self):
        for name in RERUN:
            ok, why = decide(load(name))
            self.assertTrue(ok, f"{name}: {why}")

    def test_other_shapes_skip_with_a_reason(self):
        expect = {"mixed_real_failure": "real failure", "person_cancel": "never re-run",
                  "whole_run_cancel": "never re-run", "third_attempt": "past the bound"}
        for name in SKIP:
            ok, why = decide(load(name))
            self.assertFalse(ok, name)
            self.assertIn(expect[name], why.lower(), f"{name}: {why}")

    def test_attempt_bound(self):
        case = load("no_runner_only_dispatch")
        for attempt, want in ((1, True), (2, True), (3, False), (4, False)):
            c = copy.deepcopy(case)
            c["run"]["run_attempt"] = attempt
            self.assertEqual(decide(c)[0], want, attempt)

    def test_no_runner_part_needs_every_sign(self):
        base = load("no_runner_only")
        jid = str(no_runner_jobs(base)[0]["id"])
        mutations = {
            "no annotation": lambda c: c["annotations"].pop(jid),
            "empty annotations": lambda c: c["annotations"].__setitem__(jid, []),
            "runner name": lambda c: next(j for j in c["jobs"] if str(j["id"]) == jid).__setitem__("runner_name", "GitHub Actions 1"),
            "steps": lambda c: next(j for j in c["jobs"] if str(j["id"]) == jid).__setitem__("steps", ["Set up job"]),
            "person cancel note": lambda c: c["annotations"][jid].append("The run was canceled by @someone."),
            "run cancelled": lambda c: c["run"].__setitem__("conclusion", "cancelled"),
            "run in progress": lambda c: c["run"].__setitem__("status", "in_progress"),
        }
        for label, mutate in mutations.items():
            c = copy.deepcopy(base)
            mutate(c)
            self.assertFalse(decide(c)[0], label)

    def test_person_cancel_annotation_alone_blocks(self):
        # Even if GitHub ended a person-cancelled run as failure, the annotation alone keeps it from a re-run.
        for name in ("person_cancel", "whole_run_cancel"):
            c = load(name)
            c["run"]["conclusion"] = "failure"
            ok, why = decide(c)
            self.assertFalse(ok, name)
            self.assertIn("a person cancelled", why, name)

    def test_person_cancel_on_the_check_job_blocks(self):
        c = load("no_runner_only")
        check = next(j for j in c["jobs"] if j["name"] == "suite complete")
        c["annotations"].setdefault(str(check["id"]), []).append("The run was canceled by @someone.")
        self.assertFalse(decide(c)[0])

    def test_skipped_job_does_not_block(self):
        c = load("no_runner_only")
        j = next(j for j in c["jobs"] if j["conclusion"] == "success")
        j["conclusion"] = "skipped"
        self.assertTrue(decide(c)[0])

    def test_only_green_is_no_rerun(self):
        c = load("no_runner_only")
        for j in c["jobs"]:
            j["conclusion"] = "success"
        self.assertFalse(decide(c)[0])


FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
case = json.load(open(os.environ["FAKE_GH_FIXTURE"]))
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
if args[0] != "api":
    sys.exit("fake gh: only api")
method = "GET"
if "-X" in args:
    method = args[args.index("-X") + 1]
path = [a for a in args[1:] if a.startswith("repos/")][0]
run = case["run"]
base = f"repos/{os.environ['FAKE_GH_REPO']}/actions/runs/{run['id']}"
if method == "POST" and path == base + "/rerun-failed-jobs":
    print("{}")
elif path == base:
    r = dict(run)
    r["run_attempt"] = int(os.environ.get("FAKE_GH_LATEST", run["run_attempt"]))
    print(json.dumps(r))
elif path == f"{base}/attempts/{run['run_attempt']}":
    print(json.dumps(run))
elif path.startswith(f"{base}/attempts/{run['run_attempt']}/jobs"):
    jobs = [dict(j, steps=[{"name": s} for s in j["steps"]]) for j in case["jobs"]]
    print(json.dumps({"total_count": len(jobs), "jobs": jobs}))
elif path.startswith(f"repos/{os.environ['FAKE_GH_REPO']}/check-runs/") and path.endswith("/annotations"):
    jid = path.split("/")[-2]
    print(json.dumps([{"message": m, "annotation_level": "failure"} for m in case["annotations"].get(jid, [])]))
else:
    sys.exit("fake gh: unknown path " + path)
'''


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ci-rerun-")
        bindir = os.path.join(self.tmp, "bin")
        os.mkdir(bindir)
        gh = os.path.join(bindir, "gh")
        with open(gh, "w") as f:
            f.write(FAKE_GH)
        os.chmod(gh, 0o755)
        self.bindir = bindir

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, name, latest=None):
        case = load(name)
        log = os.path.join(self.tmp, name + ".log")
        env = dict(os.environ, PATH=self.bindir + os.pathsep + os.environ["PATH"],
                   FAKE_GH_FIXTURE=os.path.join(FIX, name + ".json"), FAKE_GH_LOG=log, FAKE_GH_REPO=REPO)
        if latest is not None:
            env["FAKE_GH_LATEST"] = str(latest)
        p = subprocess.run([sys.executable, SCRIPT, "--repo", REPO, "--run-id", str(case["run"]["id"]),
                            "--attempt", str(case["run"]["run_attempt"])],
                           env=env, capture_output=True, text=True, timeout=60)
        calls = []
        if os.path.exists(log):
            with open(log) as f:
                calls = [json.loads(line) for line in f]
        posts = [c for c in calls if "POST" in c]
        return p, posts

    def test_rerun_cases_post_once(self):
        for name in RERUN:
            p, posts = self.run_cli(name)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(len(posts), 1, f"{name}: {posts}")
            self.assertTrue(posts[0][-1].endswith("/rerun-failed-jobs"), posts)
            self.assertIn("RERUN", p.stdout, name)

    def test_skip_cases_never_post(self):
        for name in SKIP:
            p, posts = self.run_cli(name)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(posts, [], name)
            self.assertIn("SKIP", p.stdout, name)

    def test_newer_attempt_meanwhile_never_posts(self):
        p, posts = self.run_cli("no_runner_only", latest=3)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(posts, [])
        self.assertIn("SKIP", p.stdout)


class Workflow(unittest.TestCase):
    def setUp(self):
        with open(WORKFLOW) as f:
            self.text = f.read()

    def test_trigger_and_guard(self):
        self.assertRegex(self.text, r"workflow_run:\s*\n\s*workflows:\s*\[\s*tests\s*\]")
        self.assertRegex(self.text, r"types:\s*\[\s*completed\s*\]")
        self.assertIn("github.event.workflow_run.conclusion == 'failure'", self.text)

    def test_permissions(self):
        perms = re.search(r"^permissions:\s*\n((?:\s+.*\n)+)", self.text, re.M)
        self.assertTrue(perms, "top-level permissions block")
        block = perms.group(1)
        self.assertRegex(block, r"actions:\s*write")
        self.assertRegex(block, r"checks:\s*read")
        self.assertRegex(block, r"contents:\s*read")
        self.assertEqual(re.findall(r"(\w+):\s*write", block), ["actions"], "only actions may write")

    def test_a_script_failure_fails_the_step(self):
        step = self.text.split("python3 test/ci_rerun_no_runner.py", 1)[0].rsplit("- name:", 1)[1]
        self.assertRegex(step, r"shell:\s*bash")
        self.assertIn("set -o pipefail", self.text)

    def test_passes_run_and_attempt(self):
        self.assertIn("test/ci_rerun_no_runner.py", self.text)
        self.assertIn("github.event.workflow_run.id", self.text)
        self.assertIn("github.event.workflow_run.run_attempt", self.text)

    def test_tests_yml_points_at_it(self):
        with open(TESTS_YML) as f:
            head = f.read().split("\nname:", 1)[0]
        self.assertIn("rerun-no-runner.yml", head)


if __name__ == "__main__":
    unittest.main()
