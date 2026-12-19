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

LIB = os.path.join(ROOT, "lib")
if LIB not in sys.path:
    sys.path.insert(0, LIB)

PR = "acme/widget#40"
URL = "https://github.example.com/acme/widget/pull/40"
E_APPROVED = "mail:pr-notify:acme/widget#40:2026-12-15T09:00:00Z:approved"
E_MERGED = "mail:pr-notify:acme/widget#40:2026-12-15T10:00:00Z:merged"
E_COMMENT = "mail:pr-notify:acme/widget#40:2026-12-15T11:00:00Z:comment.7:created"
E_GH = "github:gh-main:acme/widget#40:2026-12-15T09:00:00Z:pr.opened"
L_APPROVED = 'TASK-CANDIDATE %s %s "other-dev\'s PR was approved" %s' % (E_APPROVED, PR, URL)
L_MERGED = 'TASK-CANDIDATE %s %s "other-dev\'s PR was merged" %s' % (E_MERGED, PR, URL)
L_COMMENT = 'TASK-CANDIDATE %s %s "can you also update the docs page?" %s' % (E_COMMENT, PR, URL)
L_GH = 'TASK-CANDIDATE %s %s "add the widget cache" %s' % (E_GH, PR, URL)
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

    def switch(self, value, identities=("sam-dev",)):
        """intakeIdentities makes the identities cover every source kind, so fyi and drop may act."""
        cfg = {"intakeNotOurs": value}
        if identities:
            cfg["intakeIdentities"] = list(identities)
        self.write_json("decisions-ui.json", cfg)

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



class TestHideOnlyWhenSure(OwnerBase):
    """ROUTE's limit 4: fyi and drop hide a candidate only when its owner fields name someone, none of them is the
    human, and the identities surely cover it. Anything less falls back to mark, so the human's own item is never
    hidden."""

    def test_no_identities_under_drop_still_opens_a_plain_call(self):
        self.switch("drop", identities=())
        res = self.take(L_APPROVED + " author=other-dev")
        self.assertEqual(len(res["calls"]), 1, "nothing to compare with: never hidden")
        self.assertNotIn("not yours", self.task_calls()[0]["question"])

    def test_no_identities_under_fyi_still_opens_a_plain_call(self):
        self.switch("fyi", identities=())
        res = self.take(L_APPROVED + " author=other-dev")
        self.assertEqual(len(res["calls"]), 1)
        self.assertEqual(self.fyi_lines(), [])

    def test_partial_identity_kind_not_covered_marks_instead_of_hiding(self):
        """Identities only for github; the item comes from mail, where the human may go by another login."""
        self.identities()  # me.ids has github only
        self.switch("drop", identities=())
        res = self.take(L_APPROVED + " author=other-dev")
        self.assertEqual(len(res["calls"]), 1, "not sure, so not dropped")
        self.assertIn("not yours: owner other-dev", self.task_calls()[0]["question"])
        self.assertIn("no identity for mail", self.meta()[res["calls"][0]].get("notOursWhy", ""))

    def test_partial_identity_covered_kind_is_dropped(self):
        """The control: the same identities do cover a github item, so drop acts there."""
        self.identities()
        self.switch("drop", identities=())
        res = self.take(L_GH + " author=other-dev")
        self.assertEqual(res["calls"], [])
        self.assertTrue(any("not yours: owner other-dev" in w["why"] for w in res.get("why") or []), res)

    def test_partial_identity_own_item_is_never_hidden(self):
        """Only the github login is configured; the item's author is someone else but the human is its assignee."""
        self.identities(me={"ids": {"github": "sam-gh"}})
        self.switch("drop", identities=())
        res = self.take(L_GH + " author=other-dev assignee=sam-gh")
        self.assertEqual(len(res["calls"]), 1)
        self.assertNotIn("not yours", self.task_calls()[0]["question"])

    def test_address_matches_its_login(self):
        self.identities(me={"names": ["sam-dev"]})
        self.switch("drop")
        res = self.take(L_APPROVED + " author=sam-dev@example.invalid")
        self.assertEqual(len(res["calls"]), 1, "sam-dev@... is the human sam-dev")
        self.assertNotIn("not yours", self.task_calls()[0]["question"])

    def test_empty_owner_field_marks_instead_of_hiding(self):
        self.switch("drop")
        res = self.take(L_APPROVED + " author=other-dev assignee=")
        self.assertEqual(len(res["calls"]), 1)
        self.assertIn("not yours: owner other-dev", self.task_calls()[0]["question"])
        self.assertIn("empty assignee=", self.meta()[res["calls"][0]].get("notOursWhy", ""))

    def test_reviewer_only_marks_instead_of_hiding(self):
        """A reviewer says who reviews, not whose work it is: the human may be the author."""
        self.switch("fyi")
        res = self.take(L_APPROVED + " reviewer=other-dev")
        self.assertEqual(len(res["calls"]), 1)
        self.assertEqual(self.fyi_lines(), [])
        self.assertIn("not yours: owner other-dev", self.task_calls()[0]["question"])

    def test_any_login_in_a_comma_list_makes_it_ours(self):
        self.switch("drop")
        res = self.take(L_APPROVED + " author=other-dev reviewer=third-dev,sam-dev")
        self.assertEqual(len(res["calls"]), 1)
        self.assertNotIn("not yours", self.task_calls()[0]["question"])


class TestSameAsk(OwnerBase):
    """ROUTE's limits 1 and 2: only the same ask on the same ref merges, the call shows every merged quote, and a yes
    forwards every merged eid."""

    def test_a_different_ask_on_the_same_open_ref_stays_its_own_call(self):
        res = self.take(L_APPROVED + "\n" + L_COMMENT)
        self.assertEqual(len(res["calls"]), 2, "a comment asking for more work is not a state update")
        self.assertEqual(res.get("merged") or [], [])

    def test_state_updates_merge_and_the_call_shows_each_quote(self):
        res = self.take(L_APPROVED + "\n" + L_MERGED)
        cid = res["calls"][0]
        q = [c for c in self.task_calls() if c["id"] == cid][0]["question"]
        self.assertIn("PR was approved", q)
        self.assertIn("PR was merged", q, "the merged candidate's quote shows on the call")
        self.assertIn("PR was merged", self.fleet("ll").stdout)
        self.assertEqual([t["eid"] for t in self.meta()[cid].get("mergedTasks") or []], [E_MERGED])

    def test_the_same_words_asked_again_merge(self):
        other = L_COMMENT.replace("2026-12-15T11:00:00Z:comment.7", "2026-12-15T12:00:00Z:comment.8")
        res = self.take(L_COMMENT + "\n" + other)
        self.assertEqual(len(res["calls"]), 1)
        self.assertEqual(len(res.get("merged") or []), 1)

    def test_ours_does_not_merge_into_a_not_yours_call(self):
        self.identities()
        res = self.take(L_APPROVED + " author=other-dev\n" + L_MERGED + " author=sam-dev")
        self.assertEqual(len(res["calls"]), 2, "the human's own update never hides under a not-yours call")

    def test_a_yes_forwards_every_merged_eid_in_one_task(self):
        res = self.take(L_APPROVED + "\n" + L_MERGED)
        cid = res["calls"][0]
        card = [c for c in json.loads(self.fleet("ll", "--json").stdout)["calls"] if c["id"] == cid][0]
        self.run_ok([FLEET, "decisions", "pick", cid, "--version", card["pickVersion"], "a"])
        sent = [m["text"] for m in self.inbox("ORCHESTRATOR") if m["text"].startswith("TASK ")]
        self.assertEqual(len(sent), 1, "one delivery for one PR: %s" % sent)
        lines = sent[0].split("\n")
        self.assertTrue(lines[0].startswith("TASK %s %s " % (E_APPROVED, PR)), lines)
        self.assertTrue(lines[1].startswith("TASK %s %s " % (E_MERGED, PR)), lines)
        self.assertTrue(all(ln.endswith("by human:%s" % cid) for ln in lines[:2]), lines)
        self.assertTrue(lines[2].startswith("Items: 1 (%s)" % PR), lines[2])

    def test_a_single_candidate_forwards_as_before(self):
        res = self.take(L_APPROVED)
        self.run_ok([FLEET, "decisions", "pick", res["calls"][0], "a"])
        sent = [m["text"] for m in self.inbox("ORCHESTRATOR") if m["text"].startswith("TASK ")]
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0].split("\n")), 2, "TASK line, then the items line")


class TestKitProducers(OwnerBase):
    """ROUTE's limit 3: the kit's own feeds carry owner keys, so the fix fires for them."""

    PAYLOAD = {"type": "PullRequestEvent", "created_at": "2026-12-15T09:00:00Z", "actor": {"login": "other-dev"},
               "repo": {"name": "acme/widget"},
               "payload": {"action": "opened", "number": 40, "pull_request": {
                   "number": 40, "title": "add the widget cache", "body": "add the widget cache",
                   "html_url": URL, "state": "open", "user": {"login": "other-dev"},
                   "assignees": [{"login": "third-dev"}], "requested_reviewers": [{"login": "fourth-dev"}],
                   "created_at": "2026-12-15T09:00:00Z", "updated_at": "2026-12-15T09:00:00Z",
                   "base": {"ref": "main"}, "head": {"ref": "cache"}}}}

    def github_event(self):
        from watch_sources import github as gh
        src = gh.GitHubSource({"name": "gh-main", "kind": "github", "repos": ["acme/widget"]}, {}, {})
        return src.map_event(json.loads(json.dumps(self.PAYLOAD)))

    def test_github_source_fills_the_owner_fields(self):
        ev = self.github_event()
        self.assertEqual((ev.fields["author"], ev.fields["assignees"], ev.fields["reviewers"]),
                         ("other-dev", ["third-dev"], ["fourth-dev"]))

    def test_a_not_ours_pr_from_the_watcher_is_marked(self):
        """The real path: the github source's event, through `fleet watch run` (a command feed replays it), to the
        TASK-CANDIDATE WATCH sends DECIDE, through intake, to a marked call."""
        ev = self.github_event().to_dict()
        feed = os.path.join(self.state, "feed.jsonl")
        with open(feed, "w") as f:
            f.write(json.dumps(ev) + "\n")
        self.write_json("watch.json", {
            "me": ME, "defaults": {"pollSec": 900},
            "sources": [{"name": "gh-main", "kind": "command", "argv": ["cat", feed], "timeoutSec": 10}],
            "filters": [{"kind": "task-candidate", "when": {"type": ["pr.opened"]}}, {"kind": "fyi", "when": {"any": True}}]})
        env = dict(os.environ, FLEET_STATE=self.state)
        for k in ("FLEET_NAME", "FLEET_ROLE", "TMUX", "FLEET_DECIDE", "FLEET_ROUTE"):
            env.pop(k, None)
        import subprocess
        r = subprocess.run([FLEET, "watch", "run", "--once", "--json"], env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = [ln for m in self.inbox("DECIDE") for ln in m["text"].split("\n") if ln.startswith("TASK-CANDIDATE")]
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].endswith(" author=other-dev assignee=third-dev reviewer=fourth-dev"), lines[0])
        self.take(lines[0])
        self.assertTrue(self.task_calls()[0]["question"].startswith("not yours: owner other-dev. "),
                        self.task_calls()[0]["question"])

    def test_actor_is_not_the_owner(self):
        """Someone else approving the human's PR: the actor is other-dev, the author is the human."""
        import fleet_watch as W
        import fleet_watch_contract as C
        ev = C.Event(eid=E_GH, source="gh-main", sourceKind="github", at="2026-12-15T09:00:00Z", type="pr.review.approved",
                     ref=PR, actor="other-dev", fields={"author": "sam-gh"})
        self.assertEqual(W.event_owners(ev), {"author": "sam-gh"})

    def test_jira_custom_query_tickets_carry_the_assignee(self):
        import fleet_pr_hosts as H
        got = []

        class FakeHttp:
            def __init__(self, *a, **k):
                pass

            def get(self, path, params):
                got.append(params)
                return {"issues": [{"key": "ACME-7", "fields": {"summary": "fix it", "assignee": {"accountId": "acc-9"}}},
                                   {"key": "ACME-8", "fields": {"summary": "nobody", "assignee": None}}]}
        real = H._Http
        H._Http = FakeHttp
        try:
            custom = H.tickets_jira({"api": "https://jira.example.invalid", "jql": "project = ACME"})
            default = H.tickets_jira({"api": "https://jira.example.invalid"})
        finally:
            H._Http = real
        self.assertIn("assignee", got[0]["fields"])
        self.assertNotIn("assignee", got[1]["fields"])
        self.assertTrue(H.task_candidate(custom[0]).endswith(" assignee=acc-9"), H.task_candidate(custom[0]))
        self.assertTrue(H.task_candidate(custom[1]).endswith(" assignee="), "unassigned: known and empty, mark only")
        self.assertNotIn("assignee", H.task_candidate(default[0]), "the default query is assigned-to-me already")

class TestUnchanged(OwnerBase):
    def test_no_owner_fields_question_is_unchanged(self):
        self.identities()
        self.take(L_APPROVED)
        c = self.task_calls()[0]
        self.assertEqual(c["question"], 'pr-notify %s: start a writing lane? "other-dev\'s PR was approved"' % PR)
        self.assertEqual([o["text"] for o in c["options"]][:3],
                         ["yes: start a writing lane", "hold: only a note is kept, nothing runs", "no: drop"])


class TestJiraKeyMerge(OwnerBase):
    """Issue #945: a Jira key (PROJ-12) is a ref like owner/repo#N, so two status changes on one ticket merge."""

    @staticmethod
    def line(key, at, quote="PROJ ticket moved to In Review"):
        eid = "jira:tracker-example:%s:%s:status" % (key, at)
        return 'TASK-CANDIDATE %s %s "%s" https://jira.example.invalid/browse/%s' % (eid, key, quote, key)

    def test_two_status_changes_on_one_ticket_merge(self):
        res = self.take(self.line("PROJ-12", "2026-12-15T09:00:00Z") + "\n"
                        + self.line("PROJ-12", "2026-12-15T10:00:00Z", "PROJ ticket moved to Done"))
        self.assertEqual(len(self.task_calls()), 1, [c["question"] for c in self.task_calls()])
        self.assertEqual([m["eid"] for m in res.get("merged") or []],
                         ["jira:tracker-example:PROJ-12:2026-12-15T10:00:00Z:status"])

    def test_another_ticket_stays_its_own_call(self):
        res = self.take(self.line("PROJ-12", "2026-12-15T09:00:00Z") + "\n"
                        + self.line("PROJ-13", "2026-12-15T10:00:00Z"))
        self.assertEqual(len(res["calls"]), 2, "control: a different key never merges")
        self.assertEqual(res.get("merged") or [], [])


class TestBuilder(unittest.TestCase):
    def test_builder_round_trips_owner_keys(self):
        WC = _load("fleet_watch_contract", os.path.join(ROOT, "lib", "fleet_watch_contract.py"))
        line = WC.task_candidate_line(E_APPROVED, PR, "approved", URL, owners={"author": "other-dev", "reviewer": "x"})
        self.assertTrue(line.endswith(" author=other-dev reviewer=x"), line)
        self.assertEqual(WC.parse_owner_keys(line.split(URL, 1)[1]), {"author": "other-dev", "reviewer": "x"})
        line = WC.task_candidate_line(E_APPROVED, PR, "approved", URL, owners={"reviewer": ["a", "@b"], "assignee": ""})
        self.assertTrue(line.endswith(" assignee= reviewer=a,b"), line)
        self.assertEqual(WC.parse_owner_keys("assignee= reviewer=a,b"), {"assignee": "", "reviewer": "a,b"})
        self.assertEqual(WC.task_candidate_line(E_APPROVED, PR, "approved", URL),
                         'TASK-CANDIDATE %s %s "approved" %s' % (E_APPROVED, PR, URL), "no owners, same line as before")


if __name__ == "__main__":
    unittest.main()
