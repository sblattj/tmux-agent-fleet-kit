#!/usr/bin/env python3
"""Issue #369: `fleet pr-loop repos suggest` ranks the human's repos by how much lands through merged PRs, and the
PR sweep's repo call (fleet_pr_repos.reconcile) uses that ranking. GitHub is a fake `gh` on PATH answering from a
fixture file: no network. Every test has its own mktemp FLEET_STATE and never touches a live fleet."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)

import fleet_pr_repos as R  # noqa: E402
import fleet_pr_repos_rank as K  # noqa: E402
import fleet_watch_contract as C  # noqa: E402

KEYS = ("FLEET_STATE", "FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE", "FLEET_ROUTE", "FLEET_TMUX_SOCKET", "TMUX",
        "GH_TOKEN", "GITHUB_TOKEN", "PATH", "FLEET_PR_SWEEP_GAP_SEC")
NOW = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
FMT = "%Y-%m-%dT%H:%M:%SZ"
RECENT = (NOW - datetime.timedelta(days=5)).strftime(FMT)
OLD = (NOW - datetime.timedelta(days=180)).strftime(FMT)


def hist(total, merged, sampled, open_prs=0, trunk="main"):
    nodes = [{"associatedPullRequests": {"nodes": [{"merged": i < merged}]}} for i in range(sampled)]
    return {"data": {"repository": {"defaultBranchRef": {"name": trunk, "target": {"history": {
        "totalCount": total, "nodes": nodes}}}, "pullRequests": {"totalCount": open_prs}}}}


def owner(login, repos):
    return {"data": {"repositoryOwner": {"login": login, "repositories": {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"nameWithOwner": n, "pushedAt": p, "isFork": f, "isArchived": a} for n, p, f, a in repos]}}}}


# the failure case from the issue: widget has 25 commits in the window, 38 of its last 40 from merged PRs, and no
# open PR today, so the open-PR suggestion never shows it
FIXTURE = {
    "owner:acme-example": owner("acme-example", [
        ("acme-example/widget", RECENT, False, False),
        ("acme-example/scratch", RECENT, False, False),
        ("acme-example/empty", RECENT, False, False),
        ("acme-example/broken", RECENT, False, False),
        ("acme-example/listed", RECENT, False, False),
        ("acme-example/forked", RECENT, True, False),
        ("acme-example/attic", RECENT, False, True),
        ("acme-example/dusty", OLD, False, False)]),
    "repo:acme-example/widget": hist(25, 38, 40),
    "repo:acme-example/scratch": hist(10, 2, 10, open_prs=1),
    "repo:acme-example/empty": {"data": {"repository": {"defaultBranchRef": None, "pullRequests": {"totalCount": 0}}}},
    "repo:acme-example/broken": "ERROR",
    "repo:acme-example/listed": hist(30, 30, 30, open_prs=2),
    "owner:team-example": owner("team-example", [("team-example/service", RECENT, False, False)]),
    "repo:team-example/service": hist(12, 9, 12, open_prs=3, trunk="develop"),
    "owner:limited-example": "LIMIT",
}

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
st = os.environ["FLEET_STATE"]
with open(os.path.join(st, "gh.log"), "a") as f:
    f.write(" ".join(a).replace("\n", " ") + "\n")
fx = json.load(open(os.path.join(st, "fixture.json")))
if a[:2] == ["auth", "token"]:
    print("tok-example"); sys.exit(0)
if a[:2] != ["api", "graphql"]:
    sys.stderr.write("unexpected gh call\n"); sys.exit(1)
vals = {}
for i, x in enumerate(a):
    if x in ("-F", "-f") and i + 1 < len(a):
        k, _, v = a[i + 1].partition("=")
        vals[k] = v
q = vals.get("query", "")
if "viewer" in q and "login" not in vals:
    print(json.dumps({"data": {"viewer": {"login": "acme-example"}}})); sys.exit(0)
key = ("owner:%s" % vals.get("login")) if "repositoryOwner" in q else ("repo:%s/%s" % (vals.get("owner"), vals.get("name")))
v = fx.get(key)
if v == "LIMIT":
    print("HTTP/2.0 403 Forbidden\nRetry-After: 60\n\n{\"message\":\"You have exceeded a secondary rate limit\"}")
    sys.exit(1)
if v is None or v == "ERROR":
    sys.stderr.write("gh: Could not resolve to a Repository\n"); sys.exit(1)
print("HTTP/2.0 200 OK\nContent-Type: application/json\n\n" + json.dumps(v))
'''


def read(p):
    with open(p) as f:
        return f.read()


class Base(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="prrank-test-")
        self.saved = {k: os.environ.get(k) for k in KEYS}
        for k in KEYS:
            if k != "PATH":
                os.environ.pop(k, None)
        self.bin = os.path.join(self.st, "bin")
        os.makedirs(self.bin)
        p = os.path.join(self.bin, "gh")
        with open(p, "w") as f:
            f.write(FAKE_GH.replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
        os.chmod(p, 0o755)
        with open(os.path.join(self.st, "fixture.json"), "w") as f:
            json.dump(FIXTURE, f)
        os.environ.update({"FLEET_STATE": self.st, "FLEET_TMUX_SOCKET": "prrank-none", "FLEET_PR_SWEEP_GAP_SEC": "0",
                           "PATH": self.bin + os.pathsep + (self.saved["PATH"] or "")})

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.st, ignore_errors=True)

    def cfg(self, **kw):
        ps = {"hosts": [{"kind": "github", "name": "gh", "account": "acme-example", "owners": ["team-example"]},
                        {"kind": "bitbucket", "name": "bb", "repos": ["ws/app"]}],
              "repos": ["acme-example/listed"]}
        ps.update(kw)
        return ps

    def write_watch(self, ps):
        with open(os.path.join(self.st, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]}, "prSweep": ps}, f, indent=2)
            f.write("\n")

    def gh_log(self):
        p = os.path.join(self.st, "gh.log")
        return read(p).splitlines() if os.path.exists(p) else []

    def rows(self, res):
        return {r["repo"]: r for r in res["rows"]}


class TestRank(Base):
    def test_failure_case_ranks_first_with_its_numbers(self):
        res = K.rank(self.cfg(), state=self.st, now=NOW)
        rows = self.rows(res)
        w = rows["acme-example/widget"]
        self.assertEqual((w["commits"], w["viaPR"], w["sampled"], w["openPRs"], w["trunk"]),
                         (25, 38, 40, 0, "main"))
        self.assertTrue(w["qualifies"])
        self.assertFalse(w["listed"])
        self.assertEqual(res["rows"][0]["repo"], "acme-example/listed")  # 100% via PR ranks first, marked listed
        self.assertTrue(rows["acme-example/listed"]["listed"])
        self.assertFalse(rows["acme-example/scratch"]["qualifies"])  # 2 of 10 via PR
        self.assertTrue(rows["team-example/service"]["qualifies"])  # owners on the entry are listed too
        self.assertEqual(rows["team-example/service"]["trunk"], "develop")
        order = [r["repo"] for r in res["rows"]]
        self.assertLess(order.index("acme-example/widget"), order.index("team-example/service"))
        self.assertLess(order.index("team-example/service"), order.index("acme-example/scratch"))
        self.assertEqual(res["since"], (NOW - datetime.timedelta(days=30)).strftime(FMT))

    def test_skips_forks_archived_stale_and_empty_and_reports_errors_without_stopping(self):
        res = K.rank(self.cfg(), state=self.st, now=NOW)
        rows = self.rows(res)
        for gone in ("acme-example/forked", "acme-example/attic", "acme-example/dusty"):
            self.assertNotIn(gone, rows)
        queried = [ln for ln in self.gh_log() if "repository(" in ln]
        self.assertFalse(any("name=dusty" in ln or "name=forked" in ln for ln in queried))
        self.assertNotIn("acme-example/empty", rows)
        self.assertIn("acme-example/empty", [s.get("repo") for s in res["skipped"]])
        errs = {e["scope"]: e["error"] for e in res["errors"]}
        self.assertIn("acme-example/broken", errs)
        self.assertIn("team-example/service", rows)  # an error on one repo never stops the next
        self.assertIn("bb", [s.get("host") for s in res["skipped"]])  # non-GitHub host: a reported skip

    def test_rate_limit_stops_that_account_only(self):
        cfg = self.cfg(hosts=[{"kind": "github", "name": "gh", "account": "acme-example"},
                              {"kind": "github", "name": "gh2", "account": "limited-example",
                               "owners": ["team-example"]}])
        res = K.rank(cfg, state=self.st, now=NOW)
        errs = {e["scope"]: e["error"] for e in res["errors"]}
        self.assertIn("rate limit", errs.get("limited-example", ""))
        self.assertIn("skipped: rate", errs.get("team-example", ""))  # same token: no more calls on it
        self.assertFalse(any("login=team-example" in ln for ln in self.gh_log()))
        self.assertIn("acme-example/widget", self.rows(res))  # the other account still ranks

    def test_owner_flag_and_thresholds(self):
        res = K.rank(self.cfg(), state=self.st, now=NOW, owners=["team-example"], min_share=0.8)
        rows = self.rows(res)
        self.assertEqual(list(rows), ["team-example/service"])
        self.assertFalse(rows["team-example/service"]["qualifies"])  # 9/12 = 75% < 80%

    def test_deadline_bounds_the_run(self):
        res = K.rank(self.cfg(), state=self.st, now=NOW, deadline=0)
        self.assertEqual(res["rows"], [])
        self.assertTrue(any("deadline" in e["error"] for e in res["errors"]))

    def test_save_load_and_freshness(self):
        res = K.rank(self.cfg(), state=self.st, now=NOW)
        K.save(self.st, res)
        self.assertEqual(K.load(self.st)["since"], res["since"])
        self.assertFalse(K.due(self.st, 24, now=NOW + datetime.timedelta(hours=1)))
        self.assertTrue(K.due(self.st, 24, now=NOW + datetime.timedelta(hours=25)))
        self.assertFalse(K.due(self.st, 0, now=NOW + datetime.timedelta(days=99)))  # 0 = off
        ranked = K.ranked(self.st, {"repos": ["acme-example/listed"]}, now=NOW)
        self.assertEqual([r["repo"] for r in ranked], ["acme-example/widget", "team-example/service"])
        self.assertEqual(K.ranked(self.st, {}, now=NOW + datetime.timedelta(days=8)), [])  # stale: no ranking


class TestGuards(Base):
    """Review fixes: the sweep's backoff is honored and written, a failed or narrowed run never replaces the cache."""

    def test_account_in_sweep_backoff_gets_no_call(self):
        import fleet_pr_hosts as H
        e = {"kind": "github", "name": "gh", "account": "acme-example"}
        until = (NOW + datetime.timedelta(minutes=30)).strftime(FMT)
        os.makedirs(os.path.join(self.st, "pr-sweep"))
        with open(os.path.join(self.st, "pr-sweep", "backoff.json"), "w") as f:
            json.dump({H.account_key(e): {"until": until, "streak": 1, "kind": "secondary"}}, f)
        res = K.rank(self.cfg(hosts=[e]), state=self.st, now=NOW)
        self.assertEqual(res["rows"], [])
        self.assertFalse(any("api graphql" in ln for ln in self.gh_log()), self.gh_log())
        self.assertTrue(any("backoff until" in x["error"] for x in res["errors"]), res["errors"])

    def test_a_limit_hit_here_goes_into_the_sweep_ledger(self):
        cfg = self.cfg(hosts=[{"kind": "github", "name": "gh2", "account": "limited-example"}])
        K.rank(cfg, state=self.st, now=NOW)
        led = json.loads(read(os.path.join(self.st, "pr-sweep", "backoff.json")))
        self.assertTrue(led and all(v["until"] > NOW.strftime(FMT) for v in led.values()), led)
        self.gh_log_before = len(self.gh_log())
        K.rank(cfg, state=self.st, now=NOW + datetime.timedelta(seconds=5))
        self.assertFalse(any("api graphql" in ln for ln in self.gh_log()[self.gh_log_before:]))

    def test_failed_refresh_keeps_the_previous_ranking(self):
        ps = self.cfg()
        K.save(self.st, K.rank(ps, state=self.st, now=NOW - datetime.timedelta(hours=25)))
        before = read(K.path(self.st))
        fx = dict(FIXTURE, **{"owner:acme-example": "ERROR", "owner:team-example": "ERROR"})
        with open(os.path.join(self.st, "fixture.json"), "w") as f:
            json.dump(fx, f)
        line = K.refresh_if_due(ps, self.st, now=NOW)
        self.assertIn("kept the previous ranking", line)
        self.assertEqual(read(K.path(self.st)), before)

    def test_failed_refresh_waits_before_retrying(self):
        ps = self.cfg()
        fx = dict(FIXTURE, **{"owner:acme-example": "ERROR", "owner:team-example": "ERROR"})
        with open(os.path.join(self.st, "fixture.json"), "w") as f:
            json.dump(fx, f)
        self.assertIn("kept the previous ranking", K.refresh_if_due(ps, self.st, now=NOW))
        n = len(self.gh_log())
        self.assertIsNone(K.refresh_if_due(ps, self.st, now=NOW + datetime.timedelta(minutes=15)))
        self.assertEqual(len(self.gh_log()), n)  # the next pass makes no call
        self.assertIsNotNone(K.refresh_if_due(ps, self.st, now=NOW + datetime.timedelta(hours=1, minutes=1)))

    def test_question_says_the_cached_window(self):
        ps = self.cfg()
        self.write_watch(ps)
        K.save(self.st, K.rank(ps, state=self.st, days=14))
        R.reconcile(self.st, ps, seen=[])
        import fleet_mesh as mesh
        q = [d for d in mesh.decisions() if d.get("from") == "WATCH"][-1]["question"]
        self.assertIn("last 14 days", q)


class TestReconcileUsesRanking(Base):
    def test_ranked_repo_joins_the_suggestion_and_the_question_and_nothing_is_accepted(self):
        ps = self.cfg()
        self.write_watch(ps)
        K.save(self.st, K.rank(ps, state=self.st))
        before = read(os.path.join(self.st, "watch.json"))
        out = R.reconcile(self.st, ps, seen=["other-example/app"])
        self.assertIn("asked DECIDE", out or "")
        blk = json.loads(read(os.path.join(self.st, "watch.json")))["prSweep"]
        self.assertEqual(blk["repos"], json.loads(before)["prSweep"]["repos"])  # never auto-accepted
        self.assertEqual(blk["suggestedRepos"], ["acme-example/widget", "other-example/app", "team-example/service"])
        import fleet_mesh as mesh
        q = [d for d in mesh.decisions() if d.get("from") == "WATCH"][-1]["question"]
        self.assertIn("+acme-example/widget (25 commits", q)
        self.assertIn("38/40 via merged PRs", q)
        self.assertLess(q.index("+acme-example/widget"), q.index("+team-example/service"))
        self.assertLess(q.index("+team-example/service"), q.index("+other-example/app"))
        self.assertNotIn("acme-example/scratch", q)

    def test_no_ranking_falls_back_to_open_pr_suggestion(self):
        ps = self.cfg()
        self.write_watch(ps)
        R.reconcile(self.st, ps, seen=["other-example/app"])
        blk = json.loads(read(os.path.join(self.st, "watch.json")))["prSweep"]
        self.assertEqual(blk["suggestedRepos"], ["other-example/app"])


class TestCli(Base):
    def run_fleet(self, *args):
        env = dict(os.environ, FLEET_ROLE="watch")
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "pr-loop", "repos", "suggest"] + list(args),
                              capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL)

    def test_suggest_json_writes_the_cache_and_leaves_watch_json_alone(self):
        self.write_watch(self.cfg())
        before = read(os.path.join(self.st, "watch.json"))
        r = self.run_fleet("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertIn("acme-example/widget", [x["repo"] for x in d["rows"] if x["qualifies"]])
        self.assertTrue(os.path.exists(K.path(self.st)))
        self.assertEqual(read(os.path.join(self.st, "watch.json")), before)

    def test_owner_is_a_narrowed_view_and_never_cached(self):
        self.write_watch(self.cfg())
        r = self.run_fleet("--owner", "team-example")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("team-example/service", r.stdout)
        self.assertIn("not cached", r.stdout)
        self.assertFalse(os.path.exists(K.path(self.st)))

    def test_suggest_table_and_no_write(self):
        self.write_watch(self.cfg())
        r = self.run_fleet("--no-write", "--min-share", "0.9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"acme-example/widget\s+25\s+38/40\s+95%\s+0\s+main\s+yes")
        self.assertIn("ERROR acme-example/broken", r.stdout)
        self.assertFalse(os.path.exists(K.path(self.st)))


class TestWatchPass(Base):
    """WATCH's pass refreshes the ranking when due, then its sweep's repo call offers the ranked repos."""

    def run_watch(self):
        env = dict(os.environ)
        return subprocess.run([os.path.join(ROOT, "bin", "fleet"), "watch", "run", "--once", "--json"], env=env,
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)

    def test_watch_pass_ranks_then_offers_the_failure_case(self):
        self.write_watch(self.cfg(everyMin=15))
        r = self.run_watch()
        self.assertTrue(os.path.exists(K.path(self.st)), r.stdout + r.stderr)
        self.assertIn("acme-example/widget", [x["repo"] for x in K.load(self.st)["rows"] if x["qualifies"]])
        blk = json.loads(read(os.path.join(self.st, "watch.json")))["prSweep"]
        self.assertEqual(blk["repos"], ["acme-example/listed"])  # never auto-accepted
        self.assertIn("acme-example/widget", blk.get("suggestedRepos") or [])
        import fleet_mesh as mesh
        qs = [d["question"] for d in mesh.decisions() if d.get("from") == "WATCH"]
        self.assertTrue(any("+acme-example/widget (25 commits" in q for q in qs), qs)
        n = len([ln for ln in self.gh_log() if "repositoryOwner" in ln])
        self.run_watch()  # not due again within rankEveryHours: no second listing
        self.assertEqual(len([ln for ln in self.gh_log() if "repositoryOwner" in ln]), n)

    def test_rank_every_hours_zero_turns_it_off(self):
        self.write_watch(self.cfg(everyMin=15, rankEveryHours=0))
        self.run_watch()
        self.assertFalse(os.path.exists(K.path(self.st)))
        self.assertFalse(any("repositoryOwner" in ln for ln in self.gh_log()))


class TestContract(unittest.TestCase):
    def test_rank_every_hours(self):
        base = {"hosts": [{"kind": "github"}], "repos": ["a/b"]}
        for ok in (0, 24):
            self.assertEqual(C.pr_sweep_errors(dict(base, rankEveryHours=ok)), [], ok)
        for bad in (-1, "24", True):
            self.assertTrue(any("rankEveryHours" in e for e in C.pr_sweep_errors(dict(base, rankEveryHours=bad))), bad)


if __name__ == "__main__":
    unittest.main()
