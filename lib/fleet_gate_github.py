"""fleet release-gate's github leg (refs #611): did GitHub run the whole Linux suite, green, for one exact commit?

`look()` asks GitHub (`gh api`, read-only) about the newest run of tests.yml that was started by hand for that commit
(`gh workflow run tests.yml --ref BRANCH -f macos=none`) and `decide_run()` / `decide_jobs()` judge the answers. PASS
needs all of: this repo, not a fork; the workflow tests.yml; the same full commit id on the run and on every job; the
newest run and its newest attempt, completed with success; no older run started again after it that is not green; every Linux part 1/26 to 26/26 exactly once, completed with success;
and "suite complete" green, the job that checks that every test file ran exactly once. Only a run started by hand
counts: a pull request's run may test a merge commit. GitHub's answer does not show what a run's inputs were, so
"whole suite" rests on the part names and "suite complete". Anything else is a refusal with a one-line reason.
"""
import json
import os
import re
import subprocess
import sys
import time
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

WORKFLOW = ".github/workflows/tests.yml"
CHECK_JOB = "suite complete"
LINUX_PARTS = 26  # test/test_release_gate_github.py compares it with tests.yml
PART = "suite (ubuntu-latest, "
SETTLE = 600  # seconds to wait for a run that is not listed yet, or for GitHub to answer again


class Refused(Exception):
    """Not a proof. kind: no (final), going (not finished yet), absent (no such run yet), unread (no usable answer)."""

    def __init__(self, why, kind="no"):
        super().__init__(" ".join(str(why).split())[:300])
        self.kind = kind


def slug(url):
    """owner/repo of a github.com remote URL (https, ssh or scp form)."""
    m = re.match(r"^(?:https://(?:[^/@]+@)?github\.com/|ssh://(?:[^/@]+@)?(?:ssh\.)?github\.com(?::\d+)?/|(?:[^/@]+@)?github\.com:/?)"
                 r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url or "", re.I)
    if not m:
        raise Refused("origin is not a github.com repository")
    return m[1]


def pick_run(answer, sha):
    """The newest run of a runs list that was started by hand for sha. An older run that was started again after it is a
    newer result: it must be green too."""
    runs = answer["workflow_runs"]
    if answer["total_count"] != len(runs):
        raise Refused(f"GitHub's answer can't be read: {len(runs)} of {answer['total_count']} runs", "unread")
    mine = [r for r in runs if r["event"] == "workflow_dispatch" and r["head_sha"] == sha]
    if not mine:
        raise Refused(f"no hand-started tests.yml run for {sha}", "absent")
    newest = max(mine, key=lambda r: r["id"])
    if newest["status"] == "completed" and newest["conclusion"] != "success":
        return newest  # refused for itself: no waiting for an older one
    for r in mine:
        if r["run_started_at"] > newest["run_started_at"] and (r["status"], r["conclusion"]) != ("completed", "success"):
            again = f"run {r['id']} attempt {r['run_attempt']}, started after run {newest['id']},"
            if r["status"] != "completed":
                raise Refused(f"{again} is still {r['status']}", "going")
            raise Refused(f"{again} ended {r['conclusion']}; a new run settles it: {r['html_url']}")
    return newest


def decide_run(run, repo, sha):
    who = f"run {run['id']} attempt {run['run_attempt']}"
    if run["repository"]["full_name"].lower() != repo.lower():
        raise Refused(f"{who} belongs to {run['repository']['full_name']}, not {repo}")
    if run["head_repository"]["full_name"].lower() != repo.lower():
        raise Refused(f"{who} comes from the fork {run['head_repository']['full_name']}")
    if run["path"].split("@")[0] != WORKFLOW:
        raise Refused(f"{who} is a run of {run['path']}, not {WORKFLOW}")
    if run["event"] != "workflow_dispatch" or run["head_sha"] != sha:
        raise Refused(f"{who} is a {run['event']} run of {run['head_sha']}, not a hand-started one of {sha}")
    if run["status"] != "completed":
        raise Refused(f"{who} is still {run['status']}", "going")
    if run["conclusion"] != "success":
        raise Refused(f"{who} ended {run['conclusion']}: {run['html_url']}")


def decide_jobs(answer, sha):
    jobs = answer["jobs"]
    if answer["total_count"] != len(jobs):
        raise Refused(f"GitHub's answer can't be read: {len(jobs)} of {answer['total_count']} jobs", "unread")
    want = {f"{PART}{i}/{LINUX_PARTS})": f"Linux part {i}/{LINUX_PARTS}" for i in range(1, LINUX_PARTS + 1)}
    odd = sorted(j["name"] for j in jobs if j["name"].startswith(PART) and j["name"] not in want)
    if odd:
        raise Refused(f"not the whole suite in {LINUX_PARTS} parts: {', '.join(odd)}")
    want[CHECK_JOB] = CHECK_JOB
    for name, label in want.items():
        got = [j for j in jobs if j["name"] == name]
        if not got:
            raise Refused(f"{label} is missing")
        if len(got) > 1:
            raise Refused(f"{label} is there {len(got)} times")
        j = got[0]
        if j["head_sha"] != sha:
            raise Refused(f"{label} tested {j['head_sha']}, not {sha}")
        if j["status"] != "completed" or j["conclusion"] != "success":
            raise Refused(f"{label} is {j['conclusion'] if j['status'] == 'completed' else j['status']}")


def secs(name, default):
    """The seconds in FLEET_RELEASE_GATE_GITHUB_<name>, or default when unset."""
    text = os.environ.get(f"FLEET_RELEASE_GATE_GITHUB_{name}")
    if not text:
        return default
    try:
        n = float(text)
    except ValueError:
        n = -1
    if not 0 <= n < 1e6:
        raise Refused(f"FLEET_RELEASE_GATE_GITHUB_{name} is not a number of seconds: {text!r}")
    return n


def ask(path):
    limit = secs("CALL", 60)
    # another host, or colours in the JSON
    env = {k: v for k, v in os.environ.items() if k not in ("GH_HOST", "GH_FORCE_TTY", "CLICOLOR_FORCE")}
    try:
        p = subprocess.run(["gh", "api", path], capture_output=True, text=True, errors="replace", timeout=limit,
                           stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        raise Refused(f"GitHub can't be read: no answer in {limit:g} s", "unread") from None
    except OSError as e:
        raise Refused(f"GitHub can't be read: gh does not start: {e.strerror}", "unread") from None
    if p.returncode != 0:
        said = (p.stderr.strip().splitlines() or [f"gh exit {p.returncode}"])[0]
        raise Refused(f"GitHub can't be read: {said}", "unread")
    return json.loads(p.stdout)


def look(repo, sha):
    """-> {run, attempt, url}, or Refused."""
    base = f"repos/{repo}/actions"
    listing = f"{base}/workflows/{os.path.basename(WORKFLOW)}/runs?event=workflow_dispatch&head_sha={sha}&per_page=100"
    try:
        run = pick_run(ask(listing), sha)
        decide_run(run, repo, sha)
        rid, attempt = int(run["id"]), int(run["run_attempt"])
        decide_jobs(ask(f"{base}/runs/{rid}/attempts/{attempt}/jobs?per_page=100"), sha)
        now = pick_run(ask(listing), sha)  # the jobs were read after the list: is that run, that attempt, still the newest?
        if now["id"] != rid:
            raise Refused(f"run {now['id']} was started while run {rid} was read", "going")
        if now["run_attempt"] != attempt or now["status"] != "completed":
            raise Refused(f"run {rid} was started again while it was read", "going")
        return {"run": rid, "attempt": attempt, "url": str(run["html_url"])}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise Refused(f"GitHub's answer can't be read: {type(e).__name__} {e}", "unread") from None


def wait(repo, sha, say):
    """look() until there is a verdict. A run still going is waited for until the gate's --timeout ends this leg; a run
    that is not listed, or a GitHub that does not answer, for SETTLE seconds in a row.
    FLEET_RELEASE_GATE_GITHUB_WAIT caps every wait (0: one look)."""
    cap, poll = secs("WAIT", None), secs("POLL", 30)
    start = since = time.monotonic()
    said = None
    while True:
        try:
            return look(repo, sha)
        except Refused as e:
            now = time.monotonic()
            if e.kind == "going":
                since = now
            if e.kind == "no" or (cap is not None and now - start >= cap) or now - since >= SETTLE:
                raise
            if str(e) != said:
                said = str(e)
                say(f"github: WAITING: {said}")
        time.sleep(poll)


def leg(sha, origin):
    """The github leg: its log lines, and the GATE-LEG line last."""
    t0 = time.monotonic()
    verdict = "FAIL"
    try:
        proof = wait(slug(origin), sha, lambda s: print(s, flush=True))
        print("github: PROOF " + json.dumps(proof, sort_keys=True), flush=True)
        verdict = "PASS"
    except Refused as e:
        print(f"github: REFUSED: {e}", flush=True)
    print(f"GATE-LEG github {verdict} {sha} {int(round(time.monotonic() - t0))}s", flush=True)
    return 0 if verdict == "PASS" else 1


def from_log(path):
    """-> (proof or None, the last REFUSED or WAITING reason or "") of a github leg's log."""
    proof, why = None, ""
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if line.startswith("github: PROOF "):
                    try:
                        proof = json.loads(line[len("github: PROOF "):])
                    except ValueError:
                        pass
                m = re.match(r"^github: (?:REFUSED|WAITING): (.*)$", line)
                if m:
                    why = m[1].strip()
    except OSError:
        pass
    return proof, why


if __name__ == "__main__":
    sys.exit(__doc__)
