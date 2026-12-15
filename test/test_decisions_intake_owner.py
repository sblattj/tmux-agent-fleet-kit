"""Issue #821: `fleet decisions intake` tells a TASK-CANDIDATE that is not the human's own work, and merges candidates
for the same PR or issue ref into one call.

A candidate may carry owner fields (author=, assignee=, reviewer= after the url, or a row in the JSON sidecar
$FLEET_STATE/decide/candidate-owners.jsonl). Intake checks them against the box's identities (watch.json `me`, the
prSweep hosts' `me` / `account`, decisions-ui.json `intakeIdentities`). decisions-ui.json `intakeNotOurs` picks what a
not-ours candidate becomes: mark (default, a call that says "not yours: owner X"), fyi (one FYI line to ROUTE, no call)
or drop (skipped with a reason). Every test runs on a temp FLEET_STATE with stub binaries (the test_decisions harness),
so nothing reaches a live fleet. Run: python3 -m unittest test/test_decisions_intake_owner.py
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_decisions import FLEET, ROOT, DeskBase, _load  # noqa: E402

PR = "acme/widget#40"
URL = "https://github.example.com/acme/widget/pull/40"
E_APPROVED = "mail:pr-notify:acme/widget#40:2026-12-15T09:00:00Z:approved"
E_MERGED = "mail:pr-notify:acme/widget#40:2026-12-15T10:00:00Z:merged"
L_APPROVED = 'TASK-CANDIDATE %s %s "other-dev\'s PR was approved" %s' % (E_APPROVED, PR, URL)
L_MERGED = 'TASK-CANDIDATE %s %s "other-dev\'s PR was merged" %s' % (E_MERGED, PR, URL)
ME = {"names": ["sam-dev"], "ids": {"github": "sam-gh"}}


class OwnerBase(DeskBase):
    def write_json(self, name, obj):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump(obj, f)

    def identities(self, me=ME, pr_sweep=None):
        cfg = {"me": me}
        if pr_sweep is not None:
            cfg["prSweep"] = pr_sweep
        self.write_json("watch.json", cfg)

    def switch(self, value):
        self.write_json("decisions-ui.json", {"intakeNotOurs": value})

    def sidecar(self, *rows):
        d = os.path.join(self.state, "decide")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "candidate-owners.jsonl"), "a") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def take(self, text):
        p = self.intake(text)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def task_calls(self):
        return [c for c in self.state_json()["open"] if c.get("task") == "task-candidate"]

    def fyi_lines(self):
        return [m["text"] for m in self.inbox("ORCHESTRATOR") if "not yours" in m["text"]]


class TestNotOurs(OwnerBase):
    def test_two_not_ours_candidates_for_one_pr_give_one_marked_call(self):
        """The reported case: someone else's PR is approved, then merged; today that is two writing-lane calls."""
        self.identities()
        self.sidecar({"eid": E_APPROVED, "author": "other-dev"}, {"eid": E_MERGED, "author": "other-dev"})
        res = self.take(L_APPROVED + "\n" + L_MERGED)
        calls = self.task_calls()
        self.assertEqual(len(calls), 1, "one call for one PR, got %s" % [c["question"] for c in calls])
        self.assertEqual(res["calls"], [calls[0]["id"]])
        self.assertIn("not yours: owner other-dev", calls[0]["question"])
        self.assertEqual([m["eid"] for m in res.get("merged") or []], [E_MERGED])
        self.assertTrue(calls[0]["question"].startswith("not yours: owner other-dev. pr-notify %s:" % PR),
                        calls[0]["question"])
        for view in ("ll", "lc"):
            p = self.fleet(view)
            self.assertIn("not yours: owner other-dev", p.stdout, "the human sees it in %s too" % view)

    def test_line_keys_mark_the_call(self):
        self.identities()
        self.take(L_APPROVED + " author=other-dev reviewer=third-dev")
        calls = self.task_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("not yours: owner other-dev", calls[0]["question"])

    def test_line_keys_win_over_the_sidecar(self):
        self.identities()
        self.sidecar({"eid": E_APPROVED, "author": "other-dev"})
        self.take(L_APPROVED + " author=sam-dev")
        self.assertNotIn("not yours", self.task_calls()[0]["question"], "the line says it is the human's own PR")

    def test_own_pr_still_makes_a_normal_call(self):
        self.identities()
        self.take(L_APPROVED + " author=SAM-GH")  # a watch.json me.ids login, any case
        q = self.task_calls()[0]["question"]
        self.assertNotIn("not yours", q)
        self.assertIn("start a writing lane?", q)

    def test_reviewer_me_is_ours(self):
        self.identities()
        self.take(L_APPROVED + " author=other-dev reviewer=@sam-dev")
        self.assertNotIn("not yours", self.task_calls()[0]["question"], "a review asked of the human is the human's")

    def test_pr_sweep_host_login_is_an_identity(self):
        self.identities(me={}, pr_sweep={"hosts": [{"kind": "github", "account": "sam-gh2", "owners": ["acme"]}]})
        self.take(L_APPROVED + " author=sam-gh2")
        self.assertNotIn("not yours", self.task_calls()[0]["question"])
        self.take(L_MERGED.replace("#40", "#41").replace("/40", "/41") + " author=other-dev")
        self.assertTrue(any("not yours: owner other-dev" in c["question"] for c in self.task_calls()))

    def test_decisions_ui_identities_count(self):
        self.write_json("decisions-ui.json", {"intakeIdentities": ["sam-alt"]})
        self.take(L_APPROVED + " assignee=sam-alt")
        self.assertNotIn("not yours", self.task_calls()[0]["question"])

    def test_no_identities_configured_behaves_as_today(self):
        self.take(L_APPROVED + " author=other-dev")
        q = self.task_calls()[0]["question"]
        self.assertNotIn("not yours", q, "with no identity to compare, intake cannot tell")

    def test_switch_fyi_forwards_once_and_opens_no_call(self):
        self.identities()
        self.switch("fyi")
        res = self.take(L_APPROVED + " author=other-dev")
        self.assertEqual(res["calls"], [])
        self.assertEqual(self.task_calls(), [])
        lines = self.fyi_lines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(PR, lines[0])
        self.assertIn("not yours: owner other-dev", lines[0])
        again = self.take(L_APPROVED + " author=other-dev")
        self.assertEqual(len(self.fyi_lines()), 1, "a replay forwards nothing more")
        self.assertTrue(again["skipped"], again)

    def test_switch_drop_skips_with_a_reason(self):
        self.identities()
        self.switch("drop")
        res = self.take(L_APPROVED + " author=other-dev")
        self.assertEqual(res["calls"], [])
        self.assertEqual(self.task_calls(), [])
        self.assertEqual(self.fyi_lines(), [])
        self.assertTrue(any("not yours: owner other-dev" in w["why"] for w in res.get("why") or []), res)

    def test_switch_mark_is_the_default_and_bad_values_fall_back_to_it(self):
        self.identities()
        self.switch("explode")
        self.take(L_APPROVED + " author=other-dev")
        self.assertIn("not yours: owner other-dev", self.task_calls()[0]["question"])

    def test_bad_owner_value_is_skipped(self):
        self.identities()
        res = self.take(L_APPROVED + ' author=a"b')
        self.assertEqual(res["calls"], [])
        self.assertTrue(res["skipped"])
        res = self.take(L_APPROVED + " owner=other-dev")
        self.assertEqual(res["calls"], [], "only author, assignee and reviewer go after the url")


class TestSameRefMerge(OwnerBase):
    def test_no_owner_fields_two_same_ref_candidates_merge(self):
        res = self.take(L_APPROVED + "\n" + L_MERGED)
        self.assertEqual(len(self.task_calls()), 1)
        cid = res["calls"][0]
        meta = self.meta()[cid]
        self.assertEqual(meta.get("merged"), [E_MERGED])
        again = self.take(L_MERGED)
        self.assertEqual(again["calls"], [])
        self.assertEqual(self.meta()[cid].get("merged"), [E_MERGED], "a replay merges nothing twice")

    def test_merge_across_two_intakes(self):
        first = self.take(L_APPROVED)
        second = self.take(L_MERGED)
        self.assertEqual(second["calls"], [])
        self.assertEqual(second["merged"], [{"eid": E_MERGED, "into": first["calls"][0]}])

    def test_an_answered_call_takes_no_merge(self):
        first = self.take(L_APPROVED)
        self.run_ok([FLEET, "decisions", "pick", first["calls"][0], "c"])
        second = self.take(L_MERGED)
        self.assertEqual(len(second["calls"]), 1, "the old call is settled, so the new event gets its own call")

    def test_different_refs_do_not_merge(self):
        res = self.take(L_APPROVED + "\n" + L_MERGED.replace("#40", "#41").replace("/40", "/41"))
        self.assertEqual(len(res["calls"]), 2)


class TestUnchanged(OwnerBase):
    def test_no_owner_fields_question_is_unchanged(self):
        self.identities()
        self.take(L_APPROVED)
        c = self.task_calls()[0]
        self.assertEqual(c["question"], 'pr-notify %s: start a writing lane? "other-dev\'s PR was approved"' % PR)
        self.assertEqual([o["text"] for o in c["options"]][:3],
                         ["yes: start a writing lane", "hold: only a note is kept, nothing runs", "no: drop"])


class TestBuilder(unittest.TestCase):
    def test_builder_round_trips_owner_keys(self):
        WC = _load("fleet_watch_contract", os.path.join(ROOT, "lib", "fleet_watch_contract.py"))
        line = WC.task_candidate_line(E_APPROVED, PR, "approved", URL, owners={"author": "other-dev", "reviewer": "x"})
        self.assertTrue(line.endswith(" author=other-dev reviewer=x"), line)
        self.assertEqual(WC.parse_owner_keys(line.split(URL, 1)[1]), {"author": "other-dev", "reviewer": "x"})
        self.assertEqual(WC.task_candidate_line(E_APPROVED, PR, "approved", URL),
                         'TASK-CANDIDATE %s %s "approved" %s' % (E_APPROVED, PR, URL), "no owners, same line as before")


if __name__ == "__main__":
    unittest.main()
