"""Issue #166: a SUGGESTED repo list (from git activity) that WATCH acts on only once the human ACCEPTS it.

Acceptance, one class per point of the issue (each fails on a kit without #166 for a behaviour reason):
  1 SplitTest      the derived list is a suggestion: a "repos": "active" source polls nothing (zero HTTP calls, no
                   notifications, no webhook mapping) until a repo is accepted; then only the accepted repos
  2 AskTest        a suggestion that differs from the accepted list opens exactly one DECIDE call; only the desk's
                   (the human's) answer copies repos to the accepted list; the same difference is never asked twice
  3 LiveGateTest   a problem line outside an active whosaid call starts no problem probe
  4 MigrationTest  a kit upgraded from #149 (legacy active-repos.json + "repos": "active") polls nothing and asks
                   once, offering the old derived list as the first suggestion
  5 EmptyScanTest  (#288) a scan that comes back empty for an account offers no drop of its accepted repos, and the
                   suggestion records why the list is empty (counts only)
Fake identities (octo-dev, alt-dev), fake gh runner and HTTP, a temp FLEET_STATE and FLEET_LIVE_GLOB.
Run: python3 -m unittest test/test_watch_repos.py
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, LIB)
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them

import fleet_watch_active as A  # noqa: E402
import fleet_watch_contract as C  # noqa: E402
from test_watch_active import FakeRun, FakeHTTP, TOKENS, contrib, default_http, NOW  # noqa: E402

GH = C.load_source("github")
SENTINEL_CFG = {"sources": [{"name": "github", "kind": "github", "repos": "active"}]}
LEGACY = {"at": NOW, "windowDays": 30, "cap": 10, "default": "octo-dev", "present": 1,
          "accounts": {"octo-dev": {"private": False, "restricted": 0, "repos": [
              {"repo": "octo-dev/kit", "score": 40, "commits": 40, "prs": 0, "reviews": 0},
              {"repo": "lab/shared", "score": 4, "commits": 2, "prs": 1, "reviews": 0}]}}}


class FakeGH(GH):
    """The real github Source with a token (so notifications would be on) and a recording HTTP layer."""
    calls = []

    def __init__(self, cfg, creds, state):
        super().__init__(cfg, {"token": "ghp_fakeTok000000000000000000000000000"}, state)

    @staticmethod
    def http(method, url, headers, timeout):
        FakeGH.calls.append(url)
        return 200, {}, b"[]"


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(LIB, name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Base(unittest.TestCase):
    KEYS = ("FLEET_STATE", "FLEET_ACTIVE_NOW", "FLEET_AUTO_NOW", "FLEET_COST_MODE", "FLEET_GH", "FLEET_NAME",
            "FLEET_ROLE", "FLEET_DECIDE", "FLEET_ORCH", "FLEET_LIVE_GLOB", "FLEET_LIVE_SERVE_PATTERN", "FLEET_WATCH_MAX_LOOPS", "WHOSAID_WORKSPACE",
            "FLEET_TMUX_SOCKET", "TMUX")

    def setUp(self):
        self.st = tempfile.mkdtemp()
        self.live = tempfile.mkdtemp()
        self.env = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)
        os.environ.update({"FLEET_STATE": self.st, "FLEET_ACTIVE_NOW": NOW, "FLEET_AUTO_NOW": NOW, "FLEET_GH": "gh",
                           "FLEET_LIVE_GLOB": os.path.join(self.live, "*.jsonl"),
                           "FLEET_LIVE_SERVE_PATTERN": "fleet-test-no-serve-watchrepos-%d-zq" % os.getpid(),  # #327/#348: unique
                           "FLEET_TMUX_SOCKET": "watchrepos-none"})  # never the live fleet's tmux server
        os.environ.pop("TMUX", None)
        with open(os.path.join(self.st, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)
        FakeGH.calls = []

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.st, ignore_errors=True)
        shutil.rmtree(self.live, ignore_errors=True)

    def engine(self, cfg=None):
        import fleet_watch as W
        return W.Engine(self.st, json.loads(json.dumps(cfg or SENTINEL_CFG)), sources={"github": FakeGH})

    def poll(self, cfg=None):
        FakeGH.calls = []
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.engine(cfg).run_once(force=True)
        return list(FakeGH.calls)

    def loop(self, cfg=None):
        """The real scheduled entry point: `fleet watch run` without --once, one iteration."""
        import argparse
        import fleet_watch as W
        os.environ["FLEET_WATCH_MAX_LOOPS"] = "1"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            W.run_loop(self.engine(cfg), self.st, argparse.Namespace(once=False, force=True, source=None, json=False))
        return out.getvalue()

    def calls_from_watch(self):
        import fleet_mesh as mesh
        return [d for d in mesh.decisions() if d.get("from") == "WATCH"]

    def answer_as(self, who, cid, answer):
        import fleet_mesh as mesh
        old_role = os.environ.get("FLEET_ROLE")
        os.environ.update(FLEET_NAME=who, FLEET_ROLE="decide" if who == mesh.desk_name() else "worker")
        try:
            return mesh.call_tool("decision_answer", {"id": cid, "answer": answer,
                                                       "version": mesh.decision_version(mesh.get_decision(cid))})
        finally:
            os.environ.pop("FLEET_NAME", None)
            if old_role is None:
                os.environ.pop("FLEET_ROLE", None)
            else:
                os.environ["FLEET_ROLE"] = old_role

    def accepted(self, account=None):
        import fleet_watch_repos as R
        return R.accepted_for(self.st, account)


class SplitTest(Base):
    def test_suggestion_alone_polls_nothing_then_only_accepted_repos(self):
        A.refresh(self.st, FakeRun(), default_http())  # a fresh suggestion: kit, tool, shared
        calls = self.poll()
        self.assertEqual(calls, [], "a suggestion alone made WATCH call GitHub: %s" % calls)
        import fleet_watch_repos as R
        R.accept(["octo-dev/kit"], by="human-test", state=self.st)
        calls = self.poll()  # control: the next poll uses the accepted list, and only it
        self.assertTrue(calls, "an accepted repo is polled")
        self.assertEqual(sorted({u.split("/repos/")[1].split("/events")[0] for u in calls if "/repos/" in u}),
                         ["octo-dev/kit"])

    def test_webhook_for_an_unaccepted_repo_maps_nothing(self):
        A.refresh(self.st, FakeRun(), default_http())
        src = SENTINEL_CFG["sources"][0]
        hook = {"repository": {"full_name": "octo-dev/tool"}, "action": "opened",
                "pull_request": {"number": 3, "title": "t", "html_url": "https://github.com/octo-dev/tool/pull/3",
                                 "user": {"login": "someone"}, "updated_at": NOW}}
        gh = GH(C.source_cfg_with_me(SENTINEL_CFG, src), {}, {})
        self.assertEqual(gh.accept_webhook({"x-github-event": "pull_request"}, json.dumps(hook).encode()), [])

    def test_notifications_of_an_unaccepted_repo_are_dropped(self):
        A.refresh(self.st, FakeRun(), default_http())
        import fleet_watch_repos as R
        R.accept(["octo-dev/kit"], by="human-test", state=self.st)
        src = SENTINEL_CFG["sources"][0]
        gh = GH(C.source_cfg_with_me(SENTINEL_CFG, src), {"token": "ghp_fakeTok000000000000000000000000000"}, {})
        gh.me_names = {"octo-dev"}

        def note(repo):
            return {"id": repo, "reason": "review_requested", "updated_at": NOW, "repository": {"full_name": repo},
                    "subject": {"title": "t", "type": "Issue", "url": "https://api.github.com/repos/%s/issues/1" % repo}}
        body = json.dumps([note("octo-dev/kit"), note("octo-dev/tool")]).encode()
        gh.http = lambda m, u, h, t: (200, {}, body)
        evs, _ = gh._poll_notifications({}, 10)
        self.assertNotIn("octo-dev/tool", repr([getattr(e, "__dict__", e) for e in evs]))
        self.assertIn("octo-dev/kit", repr([getattr(e, "__dict__", e) for e in evs]), "control: an accepted repo's notification maps")

    def test_literal_list_is_already_accepted(self):
        plain = {"sources": [{"name": "github", "kind": "github", "repos": ["lab/shared"]}]}
        calls = self.poll(plain)
        self.assertTrue(any("/repos/lab/shared/" in u for u in calls), calls)


class AskTest(Base):
    def test_one_call_desk_answer_accepts_and_no_reask(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        rows = self.calls_from_watch()
        self.assertEqual(len(rows), 1, "a suggestion that differs from the accepted list opens one call: %s" % rows)
        q = rows[0]["question"]
        for r in ("+octo-dev/kit", "+octo-dev/tool", "+lab/shared"):
            self.assertIn(r, q)
        self.loop()
        self.assertEqual(len(self.calls_from_watch()), 1, "the same difference is asked once")
        self.assertEqual(self.accepted(), [], "nothing is accepted before the answer")
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), rows[0]["id"], "a")  # (a) accept all, given in the desk pane
        self.loop()
        self.assertEqual(sorted(self.accepted()), ["lab/shared", "octo-dev/kit", "octo-dev/tool"])
        self.assertEqual(len(self.calls_from_watch()), 1, "no new call once the lists match")
        log = [json.loads(l) for l in open(os.path.join(self.st, "watch", "repos-log.jsonl"))]
        self.assertEqual((log[-1]["by"], log[-1]["callId"]), (mesh.HUMAN, rows[0]["id"]),
                         "issue #1045: a caller that is not DECIDE's own session signs `human`, whatever name it uses")
        calls = self.poll()  # the next poll uses the accepted list
        self.assertTrue(any("/repos/octo-dev/tool/" in u for u in calls))

    def test_a_changed_answer_writes_nothing_and_is_asked_again_once(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        import fleet_mesh as mesh
        for n in (1, 2):  # each changed answer gives one new call
            cid = self.calls_from_watch()[-1]["id"]
            self.answer_as(mesh.desk_name(), cid, "a")
            mesh.amend_decision(cid, "no, leave them", caller="decide")
            for _ in range(3):
                self.loop()
            self.assertEqual((self.accepted(), len(self.calls_from_watch())), ([], n + 1))
        self.answer_as(mesh.desk_name(), self.calls_from_watch()[-1]["id"], "a")
        self.loop()
        self.loop()
        self.assertEqual((len(self.accepted()), len(self.calls_from_watch())), (3, 3))

    def test_keep_as_is_changes_nothing_and_is_not_reasked_until_the_suggestion_moves(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        cid = self.calls_from_watch()[0]["id"]
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), cid, "c")
        self.loop()
        self.loop()
        self.assertEqual(self.accepted(), [])
        self.assertEqual(len(self.calls_from_watch()), 1)
        os.environ["FLEET_ACTIVE_NOW"] = "2026-12-03T12:00:00Z"  # a new suggestion with a new repo in it
        from test_watch_active import FakeHTTP, TOKENS, contrib
        A.refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: contrib(
            commits=[("octo-dev/kit", 5), ("octo-dev/new", 9)], login="octo-dev")}))
        self.loop()
        rows = self.calls_from_watch()
        self.assertEqual(len(rows), 2, "a changed suggestion asks again")
        self.assertIn("+octo-dev/new", rows[1]["question"])

    def test_typed_pick_takes_only_the_named_repos(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), self.calls_from_watch()[0]["id"], "+octo-dev/kit +evil/repo")
        self.loop()
        self.assertEqual(self.accepted(), ["octo-dev/kit"], "only offered repos are taken")
        self.loop()
        self.assertEqual(len(self.calls_from_watch()), 1, "what he saw and did not take is not asked again")
        os.environ["FLEET_ACTIVE_NOW"] = "2026-12-03T12:00:00Z"  # control: a moved suggestion asks again
        from test_watch_active import FakeHTTP, TOKENS, contrib
        A.refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: contrib(
            commits=[("octo-dev/kit", 5), ("octo-dev/new", 9)], login="octo-dev")}))
        self.loop()
        self.assertEqual(len(self.calls_from_watch()), 2)

    def test_the_answers_log_line_decides(self):
        """An answer waits for its line in the decisions log, and without one it changes nothing."""
        import fleet_mesh as mesh
        from answer_log_tools import relog, unlog
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        cid = self.calls_from_watch()[0]["id"]
        self.answer_as(mesh.desk_name(), cid, "a")
        lines = unlog(self.st, cid, late=True)
        self.loop()
        self.assertEqual((self.accepted(), len(self.calls_from_watch())), ([], 1))
        relog(self.st, lines)
        unlog(self.st, cid)
        for _ in range(3):
            self.loop()
        self.assertEqual((self.accepted(), len(self.calls_from_watch())), ([], 2), "asked again once")
        self.answer_as(mesh.desk_name(), self.calls_from_watch()[-1]["id"], "a")
        self.loop()
        self.assertEqual(len(self.accepted()), 3)

    def test_a_desk_mark_by_anyone_is_not_the_humans_answer(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        import fleet_mesh as mesh  # `fleet mesh mark` stamps via=desk for any caller
        mesh.mark_decision(self.calls_from_watch()[0]["id"], "a", extra={"via": "desk"}, only_open=True,
                           status="answered")
        self.loop()
        self.assertEqual(self.accepted(), [])

    def test_cost_mode_holds_the_ask(self):
        A.refresh(self.st, FakeRun(), default_http())
        os.environ["FLEET_COST_MODE"] = "on"
        self.loop()
        self.assertEqual(self.calls_from_watch(), [])
        os.environ.pop("FLEET_COST_MODE")  # control
        self.loop()
        self.assertEqual(len(self.calls_from_watch()), 1)

    def test_an_answer_not_given_by_the_desk_writes_nothing(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        result = self.answer_as("WATCH", self.calls_from_watch()[0]["id"], "a")
        self.assertTrue(result["isError"], result)
        self.loop()
        self.assertEqual(self.accepted(), [])

    def test_cli_accept_refused_for_an_agent_role(self):
        A.refresh(self.st, FakeRun(), default_http())
        env = dict(os.environ, FLEET_ROLE="watch")
        r = subprocess.run([FLEET, "watch", "repos", "accept", "octo-dev/kit"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only the human", r.stderr)
        env.pop("FLEET_ROLE")  # control: the human's own shell
        r = subprocess.run([FLEET, "watch", "repos", "accept", "octo-dev/kit"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.accepted(), ["octo-dev/kit"])

    def test_private_account_names_stay_out_of_the_call(self):
        self.local_private()
        A.refresh(self.st, FakeRun(), default_http())
        cfg = {"sources": [{"name": "github-2", "kind": "github", "repos": "active", "account": "alt-dev"}]}
        self.loop(cfg)
        rows = self.calls_from_watch()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("secret-notes", json.dumps(rows))
        self.assertIn("private account: +1", rows[0]["question"])

    def local_private(self):
        p = A.paths(self.st)["config"]
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump({"accounts": [{"login": "alt-dev", "private": True}]}, f)


class LiveGateTest(Base):
    PROBLEM = "the nightly build has timed out twice this week"

    def run_hear(self, lines):
        H = load("fleet_probe_hear")
        L = load("fleet_listen")
        started = []

        def problem(text, speaker, clock, statement, cands):
            started.append(text)
            return "PROBE-REQUEST probe-%d %s" % (len(started), cands[0])
        H.run(lines, {"problemRepos": ["acme/platform"], "minGapSec": 0, "workOwners": ["acme"]}, lambda s: None, lambda s: None,
              L.is_secret, lambda line: L.parse_utterance(line, {}), problem=problem,
              accepted=lambda: ["acme/platform"])  # #181: candidates come from the accepted list
        return started

    def ev(self, event, **kw):
        d = {"event": event, "session": "s1"}
        d.update(kw)
        return json.dumps(d)

    def test_problem_outside_a_call_starts_no_probe(self):
        plain = [json.dumps({"clock": "10:00:20", "speaker": "Bob_Example", "text": self.PROBLEM})]
        self.assertEqual(self.run_hear(plain), [], "no live call: a problem line starts nothing")
        after = [self.ev("call_started"), self.ev("call_ended"),
                 json.dumps({"clock": "10:00:20", "speaker": "Bob_Example", "text": self.PROBLEM})]
        self.assertEqual(self.run_hear(after), [], "after call_ended: nothing")
        inside = [self.ev("call_started"),  # control: the same line inside the call
                  self.ev("utterance", clock="10:00:20", speaker="Bob_Example", text=self.PROBLEM)]
        self.assertEqual(self.run_hear(inside), [self.PROBLEM])

    def test_a_growing_live_transcript_counts_as_a_call(self):
        plain = [json.dumps({"clock": "10:00:20", "speaker": "Bob_Example", "text": self.PROBLEM})]
        p = os.path.join(self.live, "call.jsonl")
        with open(p, "w") as f:
            f.write(json.dumps({"meta": {"started": time.time()}}) + "\n")
        self.assertEqual(self.run_hear(plain), [self.PROBLEM], "a follower resumed mid-call still probes")
        with open(p, "w") as f:  # control: the transcript says the call ended
            f.write(json.dumps({"meta": {"started": time.time(), "ended": time.time()}}) + "\n")
        self.assertEqual(self.run_hear(plain), [])

    def test_listener_replay_is_not_a_live_call(self):
        L = load("fleet_listen")
        lis = L.Listener(L.load_config({"probe": {"problemRepos": ["acme/platform"], "minGapSec": 0},
                                        "batchSec": 0}))
        got = []
        lis.probe.accepted = lambda: ["acme/platform"]  # #181: so only the live gate can stop it
        lis.probe.problem = lambda *a: (got.append(a[0]), "PROBE-REQUEST probe-1 acme/platform")[1]
        lis.feed(L.parse_utterance(json.dumps({"clock": "10:00:20", "speaker": "Bob_Example", "text": self.PROBLEM})))
        lis.flush()
        self.assertEqual(got, [], "fleet listen with no live call starts no problem probe")


class MigrationTest(Base):
    def write_legacy(self):
        d = os.path.join(self.st, "watch")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "active-repos.json"), "w") as f:
            json.dump(LEGACY, f)

    def test_upgrade_polls_nothing_and_offers_the_old_list(self):
        self.write_legacy()
        calls = self.poll()
        self.assertEqual(calls, [], "after the upgrade the old derived list is not polled: %s" % calls)
        import fleet_watch_repos as R
        self.assertEqual(R.suggested_for(self.st), ["octo-dev/kit", "lab/shared"])
        self.loop()
        rows = self.calls_from_watch()
        self.assertEqual(len(rows), 1)
        self.assertIn("+octo-dev/kit", rows[0]["question"])
        self.assertIn("+lab/shared", rows[0]["question"])
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), rows[0]["id"], "a")
        self.loop()
        calls = self.poll()  # control: accepted, now polled
        self.assertTrue(any("/repos/lab/shared/" in u for u in calls))


class EmptyScanTest(Base):
    """Issue #288: an account whose suggestion scan succeeded with no repos ("repos": [] in suggested.json) must not
    offer to drop every repo the human accepted for it."""

    def accept_all_through_the_desk(self):
        A.refresh(self.st, FakeRun(), default_http())
        self.loop()
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), self.calls_from_watch()[0]["id"], "a")
        self.loop()
        self.assertEqual(sorted(self.accepted()), ["lab/shared", "octo-dev/kit", "octo-dev/tool"])

    def test_empty_scan_offers_no_drop(self):
        self.accept_all_through_the_desk()
        doc = A.refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: contrib(login="octo-dev")}))
        self.assertEqual(doc["accounts"]["octo-dev"]["repos"], [], "the scan came back empty")
        self.loop()
        rows = self.calls_from_watch()
        self.assertEqual(len(rows), 1, "an empty scan opened a call: %s" % [r["question"] for r in rows[1:]])
        self.assertEqual(sorted(self.accepted()), ["lab/shared", "octo-dev/kit", "octo-dev/tool"])
        # control: a non-empty suggestion that leaves out accepted repos still offers to drop them
        moved = contrib(commits=[("octo-dev/kit", 5), ("octo-dev/new", 3)], login="octo-dev")
        A.refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: moved}))
        self.loop()
        rows = self.calls_from_watch()
        self.assertEqual(len(rows), 2, "a real difference is still asked")
        for r in ("+octo-dev/new", "-octo-dev/tool", "-lab/shared"):
            self.assertIn(r, rows[1]["question"])

    def test_empty_list_records_why_no_activity(self):
        doc = A.refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: contrib(login="octo-dev")}))
        why = doc["accounts"]["octo-dev"]["empty"]
        self.assertEqual((why["seen"], why["restricted"], why["searched"], why["incomplete"]), (0, 0, False, False))
        self.assertIn("octo-dev: 0 repos (no activity in the window)", A.summary(doc))
        full = A.refresh(self.st, FakeRun(), default_http())  # control: a non-empty list carries no "empty"
        self.assertNotIn("empty", full["accounts"]["octo-dev"])
        self.assertNotIn("(", A.summary(full))

    def test_empty_list_records_filtered_repos(self):
        self.write_local(exclude=["octo-dev/kit"])
        data = contrib(commits=[("octo-dev/kit", 4), ("octo-dev/old", 2)], archived=("octo-dev/old",), login="octo-dev")
        doc = A.refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: data}))
        why = doc["accounts"]["octo-dev"]["empty"]
        self.assertEqual((why["seen"], why["excluded"], why["archived"]), (2, 1, 1))
        self.assertIn("0 repos (2 seen: 1 excluded, 1 archived)", A.summary(doc))
        self.assertNotIn("octo-dev/kit", json.dumps(why))

    def test_empty_list_records_an_incomplete_search(self):
        inner = FakeHTTP({TOKENS["octo-dev"]: contrib(login="octo-dev", restricted=3)})

        def http(method, url, headers, body, timeout):
            st, raw = inner(method, url, headers, body, timeout)
            if "/search/" in url:
                d = json.loads(raw)
                d["incomplete_results"] = True
                raw = json.dumps(d).encode()
            return st, raw
        doc = A.refresh(self.st, FakeRun(), http)
        why = doc["accounts"]["octo-dev"]["empty"]
        self.assertEqual((why["restricted"], why["searched"], why["incomplete"]), (3, True, True))
        self.assertIn("search incomplete", A.summary(doc))

    def test_private_account_reason_names_no_repo(self):
        self.write_local(accounts=[{"login": "alt-dev", "private": True}], exclude=["alt-dev/secret-notes"])
        doc = A.refresh(self.st, FakeRun(), default_http())
        self.assertIn("private account: 0 repos (1 seen: 1 excluded)", A.summary(doc))
        self.assertNotIn("alt-dev", A.summary(doc))
        self.assertNotIn("secret-notes", json.dumps(doc["accounts"]["alt-dev"]))

    def test_scheduled_refresh_reason_shows_why(self):
        ran, why = A.scheduled_refresh(self.st, FakeRun(), FakeHTTP({TOKENS["octo-dev"]: contrib(login="octo-dev")}))
        self.assertTrue(ran, why)
        self.assertIn("octo-dev: 0 repos (no activity in the window)", why)

    def write_local(self, **cfg):
        p = A.paths(self.st)["config"]
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(cfg, f)


if __name__ == "__main__":
    unittest.main()
