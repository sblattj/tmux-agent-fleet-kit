#!/usr/bin/env python3
"""Re-run a tests run's failed jobs when the only trouble was parts GitHub found no runner for (#943).

Run by .github/workflows/rerun-no-runner.yml when a tests run completes with conclusion failure:

    python3 test/ci_rerun_no_runner.py --repo OWNER/REPO --run-id ID --attempt N [--dry-run]

It reads that attempt's run, jobs and the annotations of every job that is not green (gh api, GH_TOKEN), and POSTs
rerun-failed-jobs only when all of these hold:

- the attempt is completed with conclusion failure (a cancelled run is never re-run);
- the attempt is 1 or 2, so a run gets at most 2 automatic re-runs;
- every job that is not green (success or skipped) is either the `suite complete` check or a part cancelled before a
  runner picked it up: no steps, no runner name, and an annotation "The job was not acquired by Runner ...";
- at least one such no-runner part exists;
- no job has a "The run was canceled by @..." annotation (a person cancelled it, including the whole-run cancel where
  no part got a runner yet);
- the run is still at that attempt when it asks (nobody re-ran it meanwhile).

It prints one line, RERUN: <why> or SKIP: <why>, and exits 0 either way; a gh failure exits non-zero.
"""
import argparse
import json
import subprocess
import sys

CHECK_JOB = "suite complete"
MAX_ATTEMPT = 2
NOT_ACQUIRED = "was not acquired by runner"
PERSON_CANCEL = "the run was canceled by @"
GREEN = ("success", "skipped")


def _msgs(annotations, job_id):
    return [str(m).lower() for m in (annotations.get(str(job_id)) or [])]


def decide(run, jobs, annotations, check_job=CHECK_JOB, max_attempt=MAX_ATTEMPT):
    """Return (rerun, reason). annotations maps job id (str) to a list of annotation messages."""
    if run.get("status") != "completed":
        return False, f"attempt is {run.get('status')}, not completed"
    if run.get("conclusion") != "failure":
        return False, f"run conclusion is {run.get('conclusion')}, not failure (a cancelled run is never re-run)"
    attempt = int(run.get("run_attempt") or 0)
    if attempt < 1 or attempt > max_attempt:
        return False, f"attempt {attempt} is past the bound of {max_attempt} automatic re-runs"
    for j in jobs:
        if any(PERSON_CANCEL in m for m in _msgs(annotations, j["id"])):
            return False, f"a person cancelled the run ({j['name']})"
    no_runner, bad = [], []
    for j in jobs:
        if j.get("conclusion") in GREEN:
            continue
        if j.get("name") == check_job:
            continue
        msgs = _msgs(annotations, j["id"])
        if (j.get("conclusion") == "cancelled" and not j.get("steps") and not j.get("runner_name")
                and any(NOT_ACQUIRED in m for m in msgs)):
            no_runner.append(j["name"])
        else:
            bad.append(f"{j['name']} ({j.get('conclusion')})")
    if bad:
        return False, "a job that is not green had a runner or a real failure: " + ", ".join(sorted(bad))
    if not no_runner:
        return False, "no part was lost to a missing runner"
    return True, f"attempt {attempt}: {len(no_runner)} part(s) got no runner: " + ", ".join(sorted(no_runner))


def gh_api(*args):
    out = subprocess.run(["gh", "api", *args], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"ci_rerun_no_runner: gh api {' '.join(args)} failed: {out.stderr.strip()}")
    return json.loads(out.stdout or "null")


def fetch(repo, run_id, attempt):
    base = f"repos/{repo}/actions/runs/{run_id}"
    run = gh_api(f"{base}/attempts/{attempt}")
    jobs, page = [], 1
    while True:
        got = gh_api(f"{base}/attempts/{attempt}/jobs?per_page=100&page={page}")
        jobs += got.get("jobs") or []
        if len(jobs) >= int(got.get("total_count") or 0) or not got.get("jobs"):
            break
        page += 1
    annotations = {}
    for j in jobs:
        if j.get("conclusion") not in GREEN:
            annotations[str(j["id"])] = [a.get("message", "") for a in gh_api(f"repos/{repo}/check-runs/{j['id']}/annotations")]
    return run, jobs, annotations


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--attempt", required=True, type=int)
    ap.add_argument("--dry-run", action="store_true", help="decide and print, never POST")
    a = ap.parse_args(argv)
    run, jobs, annotations = fetch(a.repo, a.run_id, a.attempt)
    ok, why = decide(run, jobs, annotations)
    if ok:
        latest = int(gh_api(f"repos/{a.repo}/actions/runs/{a.run_id}").get("run_attempt") or 0)
        if latest != a.attempt:
            ok, why = False, f"the run is at attempt {latest} now, not {a.attempt}: someone re-ran it already"
    if not ok:
        print(f"SKIP: {why}")
        return 0
    if a.dry_run:
        print(f"RERUN (dry run, not sent): {why}")
        return 0
    gh_api("-X", "POST", f"repos/{a.repo}/actions/runs/{a.run_id}/rerun-failed-jobs")
    print(f"RERUN: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
