#!/usr/bin/env python3
"""Issue #354: the PR sweep acts only on prSweep.repos. Unit tests for lib/fleet_pr_repos.py (the list, the
suggestion, the human-approved copy) and the contract checks for both keys. The discover/sweep/start/wake wiring is
covered in test_pr_sweep.py, test_pr_loop.py and test_pr_loop.sh."""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "test"))
from lane_env import run_as_person  # noqa: E402

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)

import fleet_pr_repos as R  # noqa: E402
import fleet_watch_contract as C  # noqa: E402

KEYS = ("FLEET_STATE", "FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE", "FLEET_ROUTE", "FLEET_TMUX_SOCKET", "TMUX")


class Base(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="prrepos-test-")
        self.saved = {k: os.environ.get(k) for k in KEYS}
        for k in KEYS:
            os.environ.pop(k, None)
        os.environ.update({"FLEET_STATE": self.st, "FLEET_TMUX_SOCKET": "prrepos-none"})  # never the live fleet

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.st, ignore_errors=True)

    def write_watch(self, ps, raw=None):
        with open(os.path.join(self.st, "watch.json"), "w") as f:
            f.write(raw if raw is not None else json.dumps({"me": {"names": ["Human_Example"]}, "prSweep": ps}))

    def block(self):
        with open(os.path.join(self.st, "watch.json")) as f:
            return json.load(f)["prSweep"]

    def log(self):
        p = R.paths(self.st)["log"]
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(x) for x in f]

    def calls(self):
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


class TestList(Base):
    def test_missing_and_empty_list_refuse_every_key(self):
        for cfg in ({}, {"repos": []}, None):
            self.assertEqual(R.allow_list(cfg or {}), [])
            self.assertEqual(R.refusal("acme/widget#1", cfg or {}), R.NO_LIST)

    def test_exact_repo_match_case_insensitive_no_prefix_or_wildcard(self):
        cfg = {"repos": ["Acme/Widget", "org-example/proj-example/app", "grp/sub/svc"]}
        self.assertIsNone(R.refusal("acme/widget#12", cfg))
        self.assertIsNone(R.refusal("org-example/proj-example/app#7", cfg))  # ado: org/project/repo
        self.assertIsNone(R.refusal("grp/sub/svc#3", cfg))  # gitlab nested group
        for key in ("acme/widget-two#1", "acme/wid#1", "other/widget#1", "org-example/proj-example/other#7",
                    "sub/svc#3"):
            self.assertIn("not on prSweep.repos", R.refusal(key, cfg), key)
        self.assertFalse(R.is_allowed({"repos": ["acme/*"]}, "acme/widget#1"))  # no wildcards

    def test_repo_of_strips_only_the_pr_number(self):
        self.assertEqual(R.repo_of("grp/sub/svc#3"), "grp/sub/svc")
        self.assertEqual(R.repo_of("acme/widget"), "acme/widget")

    def test_box_list_is_read_when_no_cfg_is_given(self):
        self.write_watch({"hosts": [{"kind": "github"}], "repos": ["acme/widget"]})
        self.assertIsNone(R.refusal("acme/widget#1"))
        self.assertIsNotNone(R.refusal("acme/gadget#1"))


class TestEdit(Base):
    def test_accept_adds_takes_out_of_suggestion_and_logs_the_human(self):
        self.write_watch({"hosts": [{"kind": "github"}], "suggestedRepos": ["acme/widget", "acme/gadget"]})
        self.assertEqual(R.accept(["acme/widget"], self.st), ["acme/widget"])
        b = self.block()
        self.assertEqual((b["repos"], b["suggestedRepos"]), (["acme/widget"], ["acme/gadget"]))
        self.assertEqual(R.drop(["acme/widget"], self.st), [])
        self.assertEqual([(x["added"], x["dropped"], x["by"]) for x in self.log()],
                         [(["acme/widget"], [], "human"), ([], ["acme/widget"], "human")])

    def test_a_lane_or_watch_role_cannot_change_the_list(self):
        self.write_watch({"hosts": [{"kind": "github"}]})
        for role in ("worker", "watch", "route"):
            os.environ["FLEET_ROLE"] = role
            with self.assertRaises(PermissionError):
                R.accept(["acme/widget"], self.st)
        self.assertNotIn("repos", self.block())
        os.environ["FLEET_ROLE"] = "decide"  # DECIDE relaying the human's typed answer
        self.assertEqual(R.accept(["acme/widget"], self.st), ["acme/widget"])

    def test_a_file_with_comments_is_never_rewritten(self):
        raw = '// my notes\n{"prSweep": {"hosts": [{"kind": "github"}]}}\n'
        self.write_watch(None, raw=raw)
        with self.assertRaises(ValueError):
            R.accept(["acme/widget"], self.st)
        with open(os.path.join(self.st, "watch.json")) as f:
            self.assertEqual(f.read(), raw)

    def test_bad_repo_path_is_refused(self):
        self.write_watch({"hosts": [{"kind": "github"}]})
        with self.assertRaises(ValueError):
            R.accept(["no-slash"], self.st)

    def test_cli_exit_codes(self):
        self.write_watch({"hosts": [{"kind": "github"}]})
        os.environ["FLEET_ROLE"] = "worker"
        self.assertEqual(R.main(["accept", "acme/widget"]), 3)
        os.environ.pop("FLEET_ROLE")
        self.assertEqual(R.main(["accept", "acme/widget"]), 0)
        self.assertEqual(self.block()["repos"], ["acme/widget"])


class TestSuggestAndAsk(Base):
    def test_suggestion_is_unlisted_seen_repos_sorted(self):
        cfg = {"repos": ["acme/widget"]}
        self.assertEqual(R.suggest(cfg, ["acme/widget", "zeta/z", "acme/gadget", "Acme/Gadget", "bad"]),
                         ["acme/gadget", "zeta/z"])

    def test_one_call_then_the_humans_answer_copies_the_suggestion(self):
        self.write_watch({"hosts": [{"kind": "github"}], "repos": ["acme/widget"]})
        os.environ["FLEET_NAME"] = "WATCH"
        seen = ["acme/widget", "acme/gadget"]
        line = R.reconcile(self.st, None, seen)
        self.assertIn("asked DECIDE", line)
        self.assertEqual(self.block()["suggestedRepos"], ["acme/gadget"])
        self.assertEqual(self.block()["repos"], ["acme/widget"])  # a suggestion alone babysits nothing
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("+acme/gadget", self.calls()[0]["question"])
        R.reconcile(self.st, None, seen)  # still open: no second call
        self.assertEqual(len(self.calls()), 1)
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), self.calls()[0]["id"], "a")
        os.environ["FLEET_NAME"] = "WATCH"
        line = R.reconcile(self.st, None, seen)
        self.assertIn("added acme/gadget", line)
        b = self.block()
        self.assertEqual((b["repos"], b["suggestedRepos"]), (["acme/widget", "acme/gadget"], []))
        self.assertEqual(self.log()[-1]["callId"], self.calls()[0]["id"])
        R.reconcile(self.st, None, seen)
        self.assertEqual(len(self.calls()), 1)  # nothing new to offer

    def test_the_answers_log_line_decides(self):
        """An answer waits for its line in the decisions log, and without one it changes nothing."""
        import fleet_mesh as mesh
        from answer_log_tools import relog, unlog
        self.write_watch({"hosts": [{"kind": "github"}], "repos": []})
        os.environ["FLEET_NAME"] = "WATCH"
        R.reconcile(self.st, None, ["acme/gadget"])
        cid = self.calls()[0]["id"]
        self.answer_as(mesh.desk_name(), cid, "a")
        os.environ["FLEET_NAME"] = "WATCH"
        lines = unlog(self.st, cid, late=True)
        R.reconcile(self.st, None, ["acme/gadget"])
        self.assertEqual((self.block()["repos"], len(self.calls())), ([], 1))
        relog(self.st, lines)
        lines = unlog(self.st, cid)
        self.assertIn("doesn't count", R.reconcile(self.st, None, ["acme/gadget"]))
        self.assertEqual((self.block()["repos"], len(self.calls())), ([], 2))  # asked again
        self.answer_as(mesh.desk_name(), self.calls()[1]["id"], "a")
        os.environ["FLEET_NAME"] = "WATCH"
        R.reconcile(self.st, None, ["acme/gadget"])
        self.assertEqual(self.block()["repos"], ["acme/gadget"])

    def test_an_answer_not_from_the_desk_writes_nothing(self):
        self.write_watch({"hosts": [{"kind": "github"}], "repos": ["acme/widget"]})
        os.environ["FLEET_NAME"] = "WATCH"
        R.reconcile(self.st, None, ["acme/gadget"])
        result = self.answer_as("some-lane", self.calls()[0]["id"], "a")
        self.assertTrue(result["isError"], result)
        os.environ["FLEET_NAME"] = "WATCH"
        R.reconcile(self.st, None, ["acme/gadget"])
        self.assertEqual(self.calls()[0]["status"], "open")
        self.assertEqual(self.block()["repos"], ["acme/widget"])

    def test_own_answer_takes_only_offered_repos_it_names(self):
        self.write_watch({"hosts": [{"kind": "github"}], "repos": []})
        os.environ["FLEET_NAME"] = "WATCH"
        R.reconcile(self.st, None, ["acme/gadget", "acme/widget"])
        import fleet_mesh as mesh
        self.answer_as(mesh.desk_name(), self.calls()[0]["id"], "+acme/widget +evil/repo")
        os.environ["FLEET_NAME"] = "WATCH"
        R.reconcile(self.st, None, ["acme/gadget", "acme/widget"])
        self.assertEqual(self.block()["repos"], ["acme/widget"])

    def test_typed_repo_matching_is_whole_path(self):
        self.assertTrue(R._named("acme/widget", "+acme/widget +evil/repo"))
        self.assertTrue(R._named("acme/gadget", "+acme/widget acme/gadget"))  # two typed repos stay two
        self.assertTrue(R._named("org-example/Proj Example/app", "+org-example/Proj Example/app"))  # ado spaces
        self.assertFalse(R._named("acme/widget", "+acme/widget-two"))
        self.assertFalse(R._named("acme/gad", "+acme/gadget"))

    def test_no_ask_writes_the_suggestion_but_opens_no_call(self):
        self.write_watch({"hosts": [{"kind": "github"}]})
        R.reconcile(self.st, None, ["acme/gadget"], may_ask=False)
        self.assertEqual(self.block()["suggestedRepos"], ["acme/gadget"])
        self.assertEqual(self.calls(), [])


class TestContract(unittest.TestCase):
    def test_both_keys_validate_as_repo_path_lists(self):
        ok = {"hosts": [{"kind": "github"}], "repos": ["acme/widget", "org-example/proj-example/app", "g/s/svc"],
              "suggestedRepos": []}
        self.assertEqual(C.pr_sweep_errors(ok), [])
        for key in ("repos", "suggestedRepos"):
            for bad in ("acme/widget", ["no-slash"], [1], ["a/b/c/d/e"]):
                self.assertTrue(C.pr_sweep_errors(dict(ok, **{key: bad})), (key, bad))

    def test_warning_when_hosts_but_no_list(self):
        self.assertTrue(C.pr_sweep_warnings({"hosts": [{"kind": "github"}]}))
        self.assertTrue(C.pr_sweep_warnings({"hosts": [{"kind": "github"}], "repos": []}))
        self.assertEqual(C.pr_sweep_warnings({"hosts": [{"kind": "github"}], "repos": ["acme/widget"]}), [])


if __name__ == "__main__":
    unittest.main()
