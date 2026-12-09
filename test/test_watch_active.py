"""Issue #149: WATCH derives its GitHub repos from the developer's own activity (lib/fleet_watch_active.py).
Fake identities only (octo-dev active, alt-dev a listed private account, stray-dev signed in but not listed); a fake
gh runner and a fake HTTP layer, a temp FLEET_STATE. Every positive check has a control that must differ.
Run: python3 -m unittest test/test_watch_active.py
"""
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)

import fleet_watch_active as A  # noqa: E402
import fleet_watch_contract as C  # noqa: E402

NOW = "2026-12-01T12:00:00Z"
TOKENS = {"octo-dev": "ghp_fakeOcto000000000000000000000000000", "alt-dev": "ghp_fakeAlt0000000000000000000000000000",
          "stray-dev": "ghp_fakeStray00000000000000000000000000"}


def gh_status(active="octo-dev"):
    accts = [{"login": l, "active": l == active, "state": "success", "host": "github.com"}
             for l in ("octo-dev", "alt-dev", "stray-dev")]
    return json.dumps({"hosts": {"github.com": accts}})


class FakeRun:
    def __init__(self, emails=(), status=None):
        self.emails, self.status, self.calls = list(emails), status, []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[1:4] == ["auth", "status", "--json"]:
            return 0, self.status if self.status is not None else gh_status()
        if argv[1:3] == ["auth", "token"]:
            return 0, TOKENS[argv[-1]] + "\n"
        if argv[:2] == ["git", "config"]:
            return (0, "\n".join(self.emails) + "\n") if self.emails else (1, "")
        return 127, ""


def contrib(commits=(), prs=(), reviews=(), archived=(), restricted=0, login="x"):
    def rows(pairs):
        return [{"repository": {"nameWithOwner": r, "isArchived": r in archived}, "contributions": {"totalCount": n}}
                for r, n in pairs]
    return {"data": {"viewer": {"login": login, "contributionsCollection": {
        "commitContributionsByRepository": rows(commits), "pullRequestContributionsByRepository": rows(prs),
        "pullRequestReviewContributionsByRepository": rows(reviews), "restrictedContributionsCount": restricted}}}}


OCTO = contrib(commits=[("octo-dev/kit", 40), ("octo-dev/tool", 12), ("octo-dev/old", 30), ("lab/shared", 2)],
               prs=[("octo-dev/tool", 10), ("lab/shared", 1)], reviews=[("lab/shared", 6), ("octo-dev/kit", 1)],
               archived=("octo-dev/old",), restricted=5, login="octo-dev")
ALT = contrib(commits=[("alt-dev/secret-notes", 9)], login="alt-dev")


class FakeHTTP:
    def __init__(self, by_token, search=None, status=200):
        self.by_token, self.search, self.status, self.calls = by_token, search or {}, status, []

    def __call__(self, method, url, headers, body, timeout):
        tok = headers["Authorization"].split(" ", 1)[1]
        self.calls.append((method, url, tok))
        if self.status != 200:
            return self.status, b"{}"
        if url.endswith("/graphql"):
            return 200, json.dumps(self.by_token[tok]).encode()
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]
        path = urllib.parse.urlsplit(url).path
        pairs = [p for key, ps in self.search.items() if q.startswith(key) for p in ps]
        if "/search/issues" in path:  # issues carry repository_url, not repository
            items = [{"repository_url": "https://api.github.com/repos/" + r} for r, n in pairs for _ in range(n)]
        else:
            items = [{"repository": {"full_name": r}} for r, n in pairs for _ in range(n)]
        return 200, json.dumps({"total_count": len(items), "items": items}).encode()


def default_http(**kw):
    return FakeHTTP({TOKENS["octo-dev"]: OCTO, TOKENS["alt-dev"]: ALT}, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp()
        self.env = {k: os.environ.get(k) for k in ("FLEET_STATE", "FLEET_ACTIVE_NOW", "FLEET_AUTO_NOW",
                                                   "FLEET_COST_MODE", "FLEET_GH", "WHOSAID_WORKSPACE", "FLEET_ROLE")}
        os.environ["FLEET_STATE"] = self.st
        with open(os.path.join(self.st, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)
        os.environ["FLEET_ACTIVE_NOW"] = NOW
        os.environ["FLEET_AUTO_NOW"] = NOW
        os.environ["FLEET_GH"] = "gh"
        for k in ("FLEET_COST_MODE", "WHOSAID_WORKSPACE"):
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.st, ignore_errors=True)

    def local(self, **cfg):
        p = A.paths(self.st)["config"]
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(cfg, f)


class Identities(Base):
    def test_active_account_only_by_default(self):
        ids = A.identities(self.st, FakeRun())
        self.assertEqual([a["login"] for a in ids["accounts"]], ["octo-dev"])
        self.assertEqual(ids["present"], 3)

    def test_listed_account_added_and_marked_private(self):
        self.local(accounts=[{"login": "alt-dev", "private": True}])
        ids = A.identities(self.st, FakeRun())
        self.assertEqual([(a["login"], a["private"]) for a in ids["accounts"]],
                         [("octo-dev", False), ("alt-dev", True)])
        self.assertNotIn("stray-dev", [a["login"] for a in ids["accounts"]])  # control: present, not listed

    def test_active_account_first_whichever_it_is(self):
        self.local(accounts=[{"login": "octo-dev"}])
        ids = A.identities(self.st, FakeRun(status=gh_status(active="alt-dev")))
        self.assertEqual([a["login"] for a in ids["accounts"]], ["alt-dev", "octo-dev"])

    def test_emails_from_git_and_local_config(self):
        self.assertEqual(A.identities(self.st, FakeRun())["emails"], [])  # no global email: none
        self.local(emails=["dev@example.test"])
        ids = A.identities(self.st, FakeRun(emails=["work@example.test"]))
        self.assertEqual(ids["emails"], ["work@example.test", "dev@example.test"])

    def test_no_gh_account_is_a_clear_error(self):
        with self.assertRaises(A.ActiveError):
            A.identities(self.st, FakeRun(status=json.dumps({"hosts": {}})))

    def test_token_never_in_argv(self):
        run = FakeRun()
        self.local(accounts=[{"login": "alt-dev", "private": True}])
        A.refresh(self.st, run, default_http())
        flat = " ".join(" ".join(c) for c in run.calls)
        for t in TOKENS.values():
            self.assertNotIn(t, flat)


class Ranking(Base):
    def test_weights_cap_archived_and_ties(self):
        rows = A.rank(A.contributions("t", A.now(), A.now(), lambda *a: (200, json.dumps(OCTO).encode())))
        self.assertEqual([r["repo"] for r in rows], ["octo-dev/kit", "octo-dev/tool", "lab/shared"])
        self.assertEqual(rows[0], {"repo": "octo-dev/kit", "score": 42, "commits": 40, "prs": 0, "reviews": 1})
        self.assertEqual(rows[1]["score"], 12 + 30)  # 12 commits + 10 PRs * 3
        self.assertNotIn("octo-dev/old", [r["repo"] for r in rows])  # archived, despite 30 commits
        self.assertEqual(len(A.rank({"commits": {"a/x": 1, "a/y": 1, "a/z": 1}}, cap=2)), 2)
        self.assertEqual([r["repo"] for r in A.rank({"commits": {"b/y": 1, "a/x": 1}})], ["a/x", "b/y"])

    def test_exclude(self):
        rows = A.rank({"commits": {"a/x": 5, "a/y": 1}}, exclude=["A/X"])
        self.assertEqual([r["repo"] for r in rows], ["a/y"])

    def test_email_commits_take_the_larger_count_not_the_sum(self):
        rows = A.rank({"commits": {"a/x": 5}, "emailCommits": {"a/x": 3, "a/y": 4}})
        self.assertEqual({r["repo"]: r["commits"] for r in rows}, {"a/x": 5, "a/y": 4})

    def test_window_and_query_sent(self):
        http = default_http()
        A.refresh(self.st, FakeRun(), http)
        self.assertEqual([c[0] for c in http.calls], ["POST", "GET", "GET", "GET"])  # restricted 5: 3 searches
        self.assertEqual(len([c for c in http.calls if "author-email" in c[1]]), 0)  # no email: no email search
        self.local(windowDays=7)
        http2 = default_http(search={"author-email:dev@example.test": [("lab/side", 3)]})
        doc = A.refresh(self.st, FakeRun(emails=["dev@example.test"]), http2)
        get = [c for c in http2.calls if "author-email" in c[1]][0][1]
        self.assertIn("committer-date%3A%3E%3D2026-11-24", get)
        self.assertEqual(doc["windowDays"], 7)
        self.assertIn("lab/side", [r["repo"] for r in doc["accounts"]["octo-dev"]["repos"]])

    def test_restricted_contributions_fall_back_to_rest_search(self):
        self.local(accounts=[{"login": "alt-dev", "private": True}])
        alt = contrib(login="alt-dev", restricted=7)  # GraphQL hides private repos: no names, only a count
        search = {"author:alt-dev": [("alt-dev/dotfiles", 7)], "type:pr author:alt-dev": [("alt-dev/dotfiles", 2)],
                  "type:pr reviewed-by:alt-dev": [], "author:octo-dev": [("octo-dev/kit", 3), ("lab/private", 4)],
                  "type:pr author:octo-dev": [], "type:pr reviewed-by:octo-dev": [("lab/private", 1)]}
        http = FakeHTTP({TOKENS["octo-dev"]: OCTO, TOKENS["alt-dev"]: alt}, search=search)
        doc = A.refresh(self.st, FakeRun(), http)
        self.assertEqual(doc["accounts"]["alt-dev"]["repos"],
                         [{"repo": "alt-dev/dotfiles", "score": 13, "commits": 7, "prs": 2, "reviews": 0}])
        rows = {r["repo"]: r for r in doc["accounts"]["octo-dev"]["repos"]}
        self.assertEqual(rows["octo-dev/kit"]["commits"], 40)  # max(40 from GraphQL, 3 from search), not 43
        self.assertEqual((rows["lab/private"]["commits"], rows["lab/private"]["reviews"]), (4, 1))
        # control: with nothing restricted, no search runs at all
        http2 = default_http()
        A.refresh(self.st, FakeRun(), http2)
        self.assertEqual([c for c in http2.calls if "/search/" in c[1] and "author%3Aalt" in c[1]], [])

    def test_http_failure_keeps_the_old_list(self):
        A.refresh(self.st, FakeRun(), default_http())
        before = A.load_list(self.st)
        with self.assertRaises(A.ActiveError):
            A.refresh(self.st, FakeRun(), default_http(status=502), at=A.now())
        self.assertEqual(A.load_list(self.st), before)


class ListFile(Base):
    def test_written_0600_in_state_and_resolved(self):
        self.local(accounts=[{"login": "alt-dev", "private": True}])
        A.refresh(self.st, FakeRun(), default_http())
        p = A.paths(self.st)["list"]
        self.assertTrue(p.startswith(self.st))
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(A.repos_for(self.st), ["octo-dev/kit", "octo-dev/tool", "lab/shared"])
        self.assertEqual(A.repos_for(self.st, "alt-dev"), ["alt-dev/secret-notes"])
        self.assertIsNone(A.repos_for(self.st, "nobody"))
        self.assertNotIn(TOKENS["octo-dev"], open(p).read())

    def test_show_withholds_private_names(self):
        self.local(accounts=[{"login": "alt-dev", "private": True}])
        doc = A.refresh(self.st, FakeRun(), default_http())
        text = "\n".join(A.render(doc))
        self.assertIn("octo-dev/kit", text)
        self.assertNotIn("secret-notes", text)
        self.assertNotIn("alt-dev", text)
        self.assertIn("private account: 1 repos", text)
        self.assertIn("secret-notes", "\n".join(A.render(doc, show_private=True)))  # control
        self.assertNotIn("alt-dev", A.summary(doc))
        self.assertNotIn("secret-notes", json.dumps(A._public_doc(doc)))


class SourceResolution(Base):
    def test_sentinel_resolves_to_the_accepted_list_not_the_suggestion(self):
        import fleet_watch_repos as R
        A.refresh(self.st, FakeRun(), default_http())
        cfg = {"sources": [{"name": "github", "kind": "github", "repos": "active"}]}
        out = C.source_cfg_with_me(cfg, cfg["sources"][0])
        self.assertEqual(out["repos"], [])  # #166: a suggestion alone is never polled
        self.assertTrue(out["noneAccepted"])
        os.environ.pop("FLEET_ROLE", None)  # the human's shell (a lane's role would be refused)
        R.accept(["lab/shared"], by="test", state=self.st)
        for sentinel in ("active", "accepted"):
            src = {"name": "github", "kind": "github", "repos": sentinel}
            self.assertEqual(C.source_cfg_with_me({"sources": [src]}, src)["repos"], ["lab/shared"])
        plain = {"name": "g2", "kind": "github", "repos": ["a/b"]}
        self.assertEqual(C.source_cfg_with_me({"sources": [plain]}, plain)["repos"], ["a/b"])  # control

    def test_nothing_accepted_polls_nothing_and_does_not_fail(self):
        src = {"name": "github", "kind": "github", "repos": "active"}
        out = C.source_cfg_with_me({"sources": [src]}, src)
        self.assertEqual(out["repos"], [])
        gh = C.load_source("github")(out, {"token": "ghp_fake"}, {})
        gh.http = lambda *a: self.fail("no HTTP call with nothing accepted")
        self.assertEqual(gh.poll(None)[0], [])

    def test_a_bare_string_never_becomes_letters(self):
        with self.assertRaises(C.SourceError):
            C.load_source("github")({"name": "g", "repos": "active"}, {}, {}).poll(None)

    def test_validate(self):
        for sentinel in ("active", "accepted"):
            ok = {"sources": [{"name": "github", "kind": "github", "repos": sentinel}]}
            self.assertEqual(C.validate_config(ok), [])
        bad = {"sources": [{"name": "github", "kind": "github", "repos": "everything"}]}
        self.assertTrue(any("repos" in e for e in C.validate_config(bad)))


class Schedule(Base):
    def test_due_by_age(self):
        self.assertTrue(A.refresh_due(self.st)[0])
        A.refresh(self.st, FakeRun(), default_http())
        self.assertFalse(A.refresh_due(self.st)[0])
        os.environ["FLEET_ACTIVE_NOW"] = "2026-12-02T12:00:01Z"
        self.assertTrue(A.refresh_due(self.st)[0])

    def test_scheduled_runs_when_due(self):
        ran, why = A.scheduled_refresh(self.st, FakeRun(), default_http())
        self.assertTrue(ran, why)
        ran, why = A.scheduled_refresh(self.st, FakeRun(), default_http())
        self.assertFalse(ran)  # control: fresh now

    def test_auto_off_skips(self):
        import fleet_auto
        fleet_auto.set_auto("watch", False, by="test")
        http = default_http()
        ran, why = A.scheduled_refresh(self.st, FakeRun(), http)
        self.assertFalse(ran)
        self.assertIn("auto is off", why)
        self.assertEqual(http.calls, [])

    def test_cost_mode_skips_even_with_auto_on(self):
        import fleet_auto
        os.environ["FLEET_COST_MODE"] = "on"  # env on: auto is left alone, so this checks cost mode itself
        self.assertTrue(fleet_auto.is_on("watch"))
        http = default_http()
        ran, why = A.scheduled_refresh(self.st, FakeRun(), http)
        self.assertFalse(ran)
        self.assertIn("cost mode", why)
        self.assertEqual(http.calls, [])

    def test_explicit_refresh_ignores_auto_and_cost_mode(self):
        import fleet_auto
        fleet_auto.set_auto("watch", False, by="test")
        os.environ["FLEET_COST_MODE"] = "on"
        self.assertIn("octo-dev", A.refresh(self.st, FakeRun(), default_http())["accounts"])

    def test_run_loop_calls_the_refresh(self):
        import argparse
        import fleet_watch as W
        seen = []
        orig = A.scheduled_refresh
        A.scheduled_refresh = lambda *a, **k: (seen.append(1), (False, "fresh"))[1]

        class Eng:
            def run_once(self, force=False, only=None, scheduled=False):  # issue #230: the loop passes scheduled=True
                return {"polled": [], C.KIND_ASK: 0, C.KIND_TASK: 0, C.KIND_FYI: 0, C.LEARN_ITEM: 0, "held": 0,
                        "failed": []}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                W.run_loop(Eng(), self.st, argparse.Namespace(once=True, force=False, source=None, json=False))
            self.assertEqual(seen, [])  # --once: an explicit poll, no scheduled refresh
            os.environ["FLEET_WATCH_MAX_LOOPS"] = "1"
            with contextlib.redirect_stdout(io.StringIO()):
                W.run_loop(Eng(), self.st, argparse.Namespace(once=False, force=False, source=None, json=False))
            self.assertEqual(seen, [1])
        finally:
            A.scheduled_refresh = orig
            os.environ.pop("FLEET_WATCH_MAX_LOOPS", None)


class Init(Base):
    def test_starter_config_github_per_account_plus_whosaid(self):
        self.local(accounts=[{"login": "alt-dev", "private": True}])
        ws = os.path.join(self.st, "ws")
        for m in ("2026-11-01-0900", "2026-11-30-1000", "_index"):
            os.makedirs(os.path.join(ws, m))
        lines = A.init(self.st, FakeRun(), default_http(), workspace=ws)
        cfg = C.load_config(os.path.join(self.st, "watch.json"))
        self.assertEqual(C.validate_config(cfg), [])
        self.assertEqual([(s["name"], s["kind"]) for s in cfg["sources"]],
                         [("github", "github"), ("github-2", "github"), ("whosaid", "whosaid")])
        self.assertEqual(cfg["sources"][1]["account"], "alt-dev")
        self.assertTrue(all(C.is_credential_ref(s["auth"]["token"]) for s in cfg["sources"][:2]))
        cur = json.load(open(os.path.join(self.st, "watch", "cursors.json")))
        self.assertEqual(cur["whosaid"]["cursor"], "2026-11-30-1000")
        self.assertNotIn("alt-dev", "\n".join(lines))
        with self.assertRaises(A.ActiveError):  # control: never overwrites without --force
            A.init(self.st, FakeRun(), default_http(), workspace=ws)

    def test_no_workspace_no_whosaid_source(self):
        lines = A.init(self.st, FakeRun(), default_http(), workspace="")
        cfg = C.load_config(os.path.join(self.st, "watch.json"))
        self.assertEqual([s["kind"] for s in cfg["sources"]], ["github"])
        self.assertTrue(any("WHOSAID_WORKSPACE" in l for l in lines))


class Cli(Base):
    def test_fleet_watch_active_show_dispatches(self):
        env = dict(os.environ, FLEET_STATE=self.st)
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "watch", "active", "show"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertIn("no active repo list yet", p.stdout)


if __name__ == "__main__":
    unittest.main()
