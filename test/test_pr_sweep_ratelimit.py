#!/usr/bin/env python3
"""Issue #281: WATCH's PR sweep tripped GitHub's secondary rate limit (the anti-scraping 403) on both accounts and
kept calling every pass, and the FYI line to DECIDE carried the raw gh text.

A fake `gh` on PATH only (never the real GitHub), a mktemp FLEET_STATE per test. It answers the REST search, the
GraphQL search and the per-PR GraphQL snapshot from one data file, logs every call with its token, and can play
GitHub's secondary limit (a 403 whose stderr is GitHub's long message, the limit words at the head, with or
without a Retry-After header under `gh api -i`) or a plain 502. Every positive check has a control that differs."""
import datetime
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

HEAD = "a" * 40

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
S = os.environ["FLEET_STATE"]
a = sys.argv[1:]
tok = os.environ.get("GH_TOKEN", "")
with open(os.path.join(S, "gh.log"), "a") as f:
    f.write(json.dumps({"tok": tok, "argv": a}) + "\n")
c = json.load(open(os.path.join(S, "fake.json")))
logins = {"tok-one": "one-dev", "tok-two": "two-dev", "": "one-dev"}
login = logins.get(tok, "one-dev")
inc = "-i" in a or "--include" in a

def out(body, status="200 OK", headers=None):
    if inc:
        sys.stdout.write("HTTP/2.0 %s\r\n" % status)
        for k, v in (headers or {}).items():
            sys.stdout.write("%s: %s\r\n" % (k, v))
        sys.stdout.write("Content-Type: application/json\r\n\r\n")
    sys.stdout.write(body if isinstance(body, str) else json.dumps(body))

if a == ["auth", "token"]:  # gh's own account (no --user): the token the plain entries run as
    print(c.get("defaultToken", "tok-one"))
    sys.exit(0)
if a[:3] == ["auth", "token", "--user"]:
    print({"one-dev": "tok-one", "two-dev": "tok-two"}[a[3]])
    sys.exit(0)
mode = (c.get("mode") or {}).get(tok, "ok")
if mode == "limit":
    msg = ("You have exceeded a secondary rate limit. Please wait a few minutes before you try again; in some cases "
           "this may take up to an hour. " + "x" * 400 + " For more on scraping GitHub and how it may affect your "
           "rights, please review our Terms of Service (https://docs.github.com/en/site-policy/github-terms/"
           "github-terms-of-service)")
    h = {"X-Ratelimit-Remaining": "4990"}
    if c.get("retryAfter"):
        h["Retry-After"] = str(c["retryAfter"])
    out({"message": msg}, "403 Forbidden", h)
    sys.stderr.write("gh: %s (HTTP 403)\n" % msg)
    sys.exit(1)
if mode == "error":
    out({"message": "Server Error"}, "502 Bad Gateway")
    sys.stderr.write("gh: Server Error raw-detail-example (HTTP 502)\n")
    sys.exit(1)

def mine(role):
    return [p for p in c["prs"] if p["login"] == login and role in p["roles"]]

def fv(name):
    for i, x in enumerate(a):
        if x in ("-f", "-F") and i + 1 < len(a) and a[i + 1].startswith(name + "="):
            return a[i + 1].split("=", 1)[1]
    return None

if a[:1] == ["api"] and "user" in a[1:3]:
    out(json.dumps({"login": login}) if "--jq" not in a else login + "\n")
elif a[:1] == ["api"] and "search/issues" in a:
    q = fv("q") or ""
    role = next(r for r in ("review-requested", "reviewed-by", "author", "assignee") if r + ":" in q)
    items = ([{"repository_url": "https://api.example.invalid/repos/" + t["repo"], "number": t["number"],
               "title": t["title"], "html_url": "https://example.invalid/" + t["repo"], "updated_at": t["updatedAt"]}
              for t in c["tickets"] if t["login"] == login] if role == "assignee" else
             [{"repository_url": "https://api.example.invalid/repos/" + p["repo"], "number": p["number"]}
              for p in mine(role)])
    out({"items": items})
elif a[:2] == ["api", "graphql"] or (a[:1] == ["api"] and "graphql" in a):
    q = fv("query") or ""
    if "search(" in q:
        data = {}
        for i, x in enumerate(a):
            if x in ("-f", "-F") and i + 1 < len(a) and a[i + 1][:1] == "q" and not a[i + 1].startswith("query="):
                k, v = a[i + 1].split("=", 1)
                who = v.rsplit(":", 1)[1]
                role = next(r for r in ("review-requested", "reviewed-by", "author", "assignee") if r + ":" in v)
                if role == "assignee":
                    nodes = [{"number": t["number"], "title": t["title"], "url": "https://example.invalid/" + t["repo"],
                              "updatedAt": t["updatedAt"], "repository": {"nameWithOwner": t["repo"]}}
                             for t in c["tickets"] if t["login"] == who]
                else:
                    nodes = [{"number": p["number"], "updatedAt": p["updatedAt"], "headRefOid": p["head"],
                              "repository": {"nameWithOwner": p["repo"]},
                              "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}}}]},
                              "reviewThreads": {"nodes": []}}
                             for p in c["prs"] if p["login"] == who and role in p["roles"]]
                data[k] = {"issueCount": len(nodes), "nodes": nodes}
        out({"data": data})
    else:
        repo = "%s/%s" % (fv("owner"), fv("name"))
        p = next(p for p in c["prs"] if p["repo"] == repo and str(p["number"]) == fv("n"))
        rr = [{"requestedReviewer": {"login": p["login"]}}] if "review-requested" in p["roles"] else []
        out({"data": {"viewer": {"login": login}, "repository": {"pullRequest": {
            "url": "https://example.invalid/%s/pull/%d" % (repo, p["number"]), "state": "OPEN", "merged": False,
            "title": "Add a cache", "body": "", "headRefName": "feature/cache", "headRefOid": p["head"],
            "author": {"login": p["login"] if "author" in p["roles"] else "dev-example"},
            "reviewRequests": {"nodes": rr}, "reviews": {"nodes": []}, "reviewThreads": {"nodes": []},
            "comments": {"nodes": []},
            "commits": {"nodes": [{"commit": {"oid": p["head"], "statusCheckRollup": {"state": "SUCCESS"}}}]}}}}})
else:
    sys.stderr.write("unexpected gh call: %s\n" % " ".join(a))
    sys.exit(1)
'''


def read(path):
    with open(path) as f:
        return f.read()


def jsonl(path):
    return [json.loads(ln) for ln in read(path).splitlines() if ln.strip()] if os.path.exists(path) else []


class Case(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp(prefix="prsweep-limit-test-")
        self.bin = os.path.join(self.state, "bin")
        os.makedirs(self.bin)
        p = os.path.join(self.bin, "gh")
        with open(p, "w") as f:
            f.write(FAKE_GH)
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)
        self.fake = {
            "mode": {},
            "prs": [{"repo": "acme-one/widget", "number": 12, "login": "one-dev", "roles": ["review-requested"],
                     "head": HEAD, "updatedAt": "2026-11-30T10:00:00Z"},
                    {"repo": "acme-two/gadget", "number": 7, "login": "two-dev", "roles": ["review-requested"],
                     "head": HEAD, "updatedAt": "2026-11-30T10:00:00Z"}],
            "tickets": [{"repo": "acme-one/widget", "number": 40, "login": "one-dev", "title": "Flaky test",
                         "updatedAt": "2026-11-30T10:00:00Z"}]}
        self.write_fake()
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]}, "prSweep": {
                "everyMin": 15, "repos": ["acme-one/widget", "acme-two/gadget"], "watchBabysits": False,  # issue #354; #355 pins the per-PR lane path, as before
                "hosts": [{"kind": "github", "name": "gh-one", "account": "one-dev", "owners": ["acme-one"]},
                          {"kind": "github", "name": "gh-two", "account": "two-dev", "owners": ["acme-two"]}],
                "tickets": [{"kind": "github", "name": "gh-one-issues", "account": "one-dev"}]}}, f)

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)

    def write_fake(self):
        with open(os.path.join(self.state, "fake.json"), "w") as f:
            json.dump(self.fake, f)

    def env(self):
        e = dict(os.environ)
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "FLEET_ROLE", "FLEET_BIN", "FLEET_NAME", "FLEET_DECIDE", "FLEET_ROUTE",
                  "FLEET_LEARN", "TMUX", "FLEET_GH_BIN", "GH_HOST"):
            e.pop(k, None)
        e.update({"FLEET_STATE": self.state, "FLEET_PR_SWEEP_GAP_SEC": "0",
                  "PATH": os.pathsep.join([self.bin, os.path.dirname(sys.executable), "/usr/bin", "/bin"])})
        return e

    def run_watch(self, force=True):
        r = subprocess.run([FLEET, "watch", "run", "--once", "--json"] + (["--force"] if force else []),
                           env=self.env(), capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)

    def calls(self, tok=None):
        """API calls (not the local `gh auth token`), optionally for one token."""
        return [c for c in jsonl(os.path.join(self.state, "gh.log"))
                if c["argv"][:2] != ["auth", "token"] and (tok is None or c["tok"] == tok)]

    def all_calls(self, tok):
        return [c for c in jsonl(os.path.join(self.state, "gh.log")) if c["tok"] == tok
                or (c["argv"][:3] == ["auth", "token", "--user"] and c["argv"][3] == {"tok-one": "one-dev",
                                                                                     "tok-two": "two-dev"}[tok])]

    def reset_log(self):
        p = os.path.join(self.state, "gh.log")
        if os.path.exists(p):
            os.remove(p)

    def decide(self):
        return [m.get("text") or "" for m in jsonl(os.path.join(self.state, "inbox", "DECIDE.jsonl"))]

    def expire_backoff(self):
        p = os.path.join(self.state, "pr-sweep", "backoff.json")
        d = json.loads(read(p))
        for v in d.values():
            v["until"] = "2000-01-01T00:00:00Z"
        with open(p, "w") as f:
            json.dump(d, f)


class TestSecondaryLimitBackoff(Case):
    def test_secondary_limit_backs_off_the_account_until_it_ends(self):
        """The acceptance case: one pass hits the secondary limit on account one; the next pass makes NO gh call for
        that account (not even `gh auth token`) while the other account still sweeps, and DECIDE gets one line that
        names the host and the kind, with no raw gh text. Once the backoff ends, the account is called again."""
        self.fake["mode"] = {"tok-one": "limit"}
        self.write_fake()
        out = self.run_watch()
        self.assertTrue(self.calls("tok-one"), "control: account one was called in the first pass")
        lines = self.decide()
        print("\nDECIDE after the limited pass:\n" + "\n".join(lines))
        fyi = [ln for ln in lines if ln.startswith("FYI WATCH: pr sweep")]
        self.assertEqual(len(fyi), 1, lines)
        self.assertRegex(fyi[0], r"^FYI WATCH: pr sweep host gh-one: secondary rate limit, backing off until "
                                 r"\d\d:\d\dZ$")
        for raw in ("exceeded", "Terms of Service", "scraping", "gh api", "HTTP 403", "xxxx", "one-dev", "acme"):
            self.assertNotIn(raw, "\n".join(fyi))
        self.assertIn("acme-two/gadget#7(as=reviewer", "\n".join(lines))  # the other account still reported
        self.assertEqual(out["prSweep"]["failedHosts"][0]["reasons"], ["secondary-rate-limit"], out["prSweep"])

        # next pass, GitHub fine again but the backoff is not over: no call at all for account one
        self.fake["mode"] = {}
        self.write_fake()
        self.reset_log()
        n = len(self.decide())
        out = self.run_watch()
        self.assertEqual(self.all_calls("tok-one"), [], self.all_calls("tok-one"))
        self.assertTrue(self.calls("tok-two"), "control: the other account was called")
        self.assertEqual(self.decide()[n:], [], "a pass inside the backoff sends DECIDE nothing new")
        log = read(os.path.join(self.state, "watch", "watch.log"))
        self.assertRegex(log, r"pr-sweep host gh-one backing off until \d\d:\d\dZ \(secondary-rate-limit\)")
        self.assertRegex(log, r"pr-sweep host gh-one-issues backing off until \d\d:\d\dZ")

        # the backoff ends: account one is read again, and its PR (sent before? no: it never was) is reported once
        self.expire_backoff()
        self.reset_log()
        self.run_watch()
        self.assertTrue(self.calls("tok-one"))
        self.assertIn("acme-one/widget#12(as=reviewer", "\n".join(self.decide()[n:]))

    def test_control_a_plain_error_does_not_back_off(self):
        self.fake["mode"] = {"tok-one": "error"}
        self.write_fake()
        self.run_watch()
        fyi = [ln for ln in self.decide() if ln.startswith("FYI WATCH: pr sweep")]
        self.assertTrue(fyi, self.decide())
        self.assertIn("FYI WATCH: pr sweep host gh-one failed: http-502", fyi)
        self.assertNotIn("raw-detail-example", "\n".join(self.decide()))  # never the raw gh text
        self.assertFalse(os.path.exists(os.path.join(self.state, "pr-sweep", "backoff.json"))
                         and json.loads(read(os.path.join(self.state, "pr-sweep", "backoff.json"))))
        self.reset_log()
        self.run_watch()
        self.assertTrue(self.calls("tok-one"), "a plain error leaves the next pass free to call")

    def test_retry_after_is_honored(self):
        self.fake.update(mode={"tok-one": "limit"}, retryAfter=5400)
        self.write_fake()
        t0 = datetime.datetime.now(datetime.timezone.utc)
        self.run_watch()
        d = json.loads(read(os.path.join(self.state, "pr-sweep", "backoff.json")))
        self.assertEqual(len({v["until"] for v in d.values()}), 1, d)  # one backoff (under each key of the account)
        v = next(iter(d.values()))
        until = datetime.datetime.strptime(v["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        self.assertAlmostEqual((until - t0).total_seconds(), 5400, delta=120)
        for leak in ("one-dev", "tok-one"):
            self.assertNotIn(leak, json.dumps(d))  # the state file keys the account by a hash

    def test_without_retry_after_the_backoff_doubles_across_passes(self):
        self.fake["mode"] = {"tok-one": "limit"}
        self.write_fake()
        spans = []
        for _ in range(3):
            t0 = datetime.datetime.now(datetime.timezone.utc)
            self.run_watch()
            v = next(iter(json.loads(read(os.path.join(self.state, "pr-sweep", "backoff.json"))).values()))
            until = datetime.datetime.strptime(v["until"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
            spans.append(round((until - t0).total_seconds() / 60))
            self.expire_backoff()
        self.assertEqual(spans, [30, 60, 120], spans)
        # control: a clean pass resets the streak
        self.fake["mode"] = {}
        self.write_fake()
        self.run_watch()
        self.fake["mode"] = {"tok-one": "limit"}
        self.write_fake()
        t0 = datetime.datetime.now(datetime.timezone.utc)
        self.run_watch()
        v = next(iter(json.loads(read(os.path.join(self.state, "pr-sweep", "backoff.json"))).values()))
        until = datetime.datetime.strptime(v["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        self.assertEqual(round((until - t0).total_seconds() / 60), 30)

    def test_discover_cli_honors_the_backoff_too(self):
        self.fake["mode"] = {"tok-one": "limit"}
        self.write_fake()
        cfg = os.path.join(self.state, "watch.json")
        r = subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg], env=self.env(), capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("secondary rate limit, backing off until", r.stdout)
        self.assertNotIn("Terms of Service", r.stdout + r.stderr)
        self.reset_log()
        r = subprocess.run([FLEET, "pr-loop", "discover", "--config", cfg], env=self.env(), capture_output=True,
                           text=True, timeout=120)
        self.assertEqual(self.all_calls("tok-one"), [])
        self.assertIn("PENDING acme-two/gadget#7", r.stdout)


class TestCallsPerPass(Case):
    def test_one_request_per_account_and_no_snapshot_for_an_unchanged_pr(self):
        """Before (#281): per pass 2 `api user` + 6 PR searches + 1 ticket search + 1 graphql per PR. After: one
        GraphQL search request per account (the same-account ticket search folded in) and a snapshot only for a PR
        that changed."""
        self.run_watch()
        first = self.calls()
        print("\ngh API calls, first pass: %d" % len(first))
        for c in first:
            print("  %s %s" % (c["tok"], " ".join(x[:60] for x in c["argv"][:4])))
        searches = [c for c in first if "search/issues" in c["argv"] or any("search(" in x for x in c["argv"])]
        self.assertEqual(len(searches), 2, searches)  # one per account, tickets folded into account one's
        self.assertFalse([c for c in first if c["argv"][:2] == ["api", "user"]], first)
        self.reset_log()
        self.run_watch()
        second = self.calls()
        print("gh API calls, second pass (nothing changed): %d" % len(second))
        self.assertEqual(len(second), 2, second)
        # control: a new head on one PR re-reads exactly that PR
        self.fake["prs"][0]["head"] = "c" * 40
        self.write_fake()
        self.reset_log()
        n = len(self.decide())
        self.run_watch()
        third = self.calls()
        snaps = [c for c in third if any(x.startswith("owner=") for x in c["argv"])]
        self.assertEqual([x for c in snaps for x in c["argv"] if x.startswith("owner=")], ["owner=acme-one"])
        self.assertIn("acme-one/widget#12(as=reviewer", "\n".join(self.decide()[n:]))

    def test_tickets_still_reported_from_the_folded_search(self):
        self.run_watch()
        self.assertIn("TASK-CANDIDATE ticket:acme-one/widget#40", "\n".join(self.decide()))


class TestLiveShape(Case):
    """The watch.json shape that hit the limit: both hosts name an `account`, the first ticket entry names none, so it
    runs as gh's own account, which is account one. It must fold into account one's request and share its backoff."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"me": {"names": ["Human_Example"]}, "prSweep": {
                "everyMin": 15, "repos": ["acme-one/widget", "acme-two/gadget"], "watchBabysits": False,  # issue #354; #355 pins the per-PR lane path, as before
                "hosts": [{"kind": "github", "name": "gh-one", "account": "one-dev", "owners": ["acme-one"]},
                          {"kind": "github", "name": "gh-two", "account": "two-dev", "owners": ["acme-two"]}],
                "tickets": [{"kind": "github"}, {"kind": "github", "name": "gh-two-issues", "account": "two-dev"}]}},
                f)

    def test_a_ticket_entry_with_no_account_folds_into_its_accounts_request(self):
        self.run_watch()
        first = self.calls()
        print("\nlive shape, gh API calls, first pass: %d" % len(first))
        for c in first:
            print("  %s %s" % (c["tok"], " ".join(x[:60] for x in c["argv"][:4])))
        self.assertFalse([c for c in first if "search/issues" in c["argv"]], first)  # no separate REST search
        searches = [c for c in first if any("search(" in x for x in c["argv"])]
        self.assertEqual(sorted(c["tok"] for c in searches), ["tok-one", "tok-two"], searches)
        self.assertIn("TASK-CANDIDATE ticket:acme-one/widget#40", "\n".join(self.decide()))

    def test_a_limit_on_the_account_holds_its_no_account_ticket_entry_too(self):
        self.run_watch()  # a clean pass first: the account learns its token identity
        self.fake["mode"] = {"tok-one": "limit"}
        self.write_fake()
        self.run_watch()
        self.fake["mode"] = {}
        self.write_fake()
        self.reset_log()
        self.run_watch()
        self.assertEqual(self.calls("tok-one"), [], "no API call as account one, from either entry")
        self.assertTrue(self.calls("tok-two"), "control: account two still sweeps")
        log = read(os.path.join(self.state, "watch", "watch.log"))
        self.assertRegex(log, r"pr-sweep host github backing off until \d\d:\d\dZ")
        backoff = read(os.path.join(self.state, "pr-sweep", "backoff.json"))
        ident = read(os.path.join(self.state, "pr-sweep", "identity.json"))
        for raw in ("tok-one", "one-dev", "tok-two", "two-dev"):
            self.assertNotIn(raw, backoff)
            self.assertNotIn(raw, ident)

    def test_a_limit_on_the_no_account_entry_holds_the_named_account_too(self):
        """The reverse spelling: the limit lands on the plain entry's own REST search (it cannot fold when its host
        is not configured to search), and the named host on the same token stays quiet next pass."""
        with open(os.path.join(self.state, "watch.json")) as f:
            w = json.load(f)
        w["prSweep"]["hosts"] = [{"kind": "github", "name": "gh-one", "account": "one-dev", "owners": ["acme-one"]}]
        w["prSweep"]["tickets"] = [{"kind": "github"}]
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump(w, f)
        self.run_watch()  # clean: the host learns its identity
        self.fake["mode"] = {"tok-one": "limit"}
        self.write_fake()
        self.run_watch()
        self.fake["mode"] = {}
        self.write_fake()
        self.reset_log()
        self.run_watch()
        self.assertEqual(self.calls("tok-one"), [])


class TestReasonVocabulary(unittest.TestCase):
    def test_full_output_classifies_the_secondary_limit(self):
        import fleet_watch as W
        self.assertEqual(W.sweep_reason("secondary rate limit, backing off until 16:20Z"), "secondary-rate-limit")
        self.assertEqual(W.sweep_reason("gh api -X: Server Error (HTTP 502)"), "http-502")

    def test_a_spent_hourly_quota_is_not_called_secondary(self):
        import fleet_pr_hosts as H
        import fleet_watch as W
        t = H.limit_text("2026-12-02T16:20:00Z", "primary")
        self.assertEqual(t, "rate limit (hourly quota spent), backing off until 16:20Z")
        self.assertEqual(W.sweep_reason(t), "rate-limited")
        self.assertEqual(H.limit_text("2026-12-02T16:20:00Z"), "secondary rate limit, backing off until 16:20Z")


if __name__ == "__main__":
    unittest.main()
