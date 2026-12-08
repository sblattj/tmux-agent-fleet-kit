"""Call upkeep through fleet commands and the installed mesh protocol, using isolated state."""
import datetime
import json
import os
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test.test_call_ttl import HEAD1, HEAD2, TD, TtlBase, iso_ago, mesh, stale


class CallUpkeep(TtlBase):
    def rpc(self, name, lane, **arguments):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        result = self.run_ok(["python3", TD.MESH, "serve"], env={"FLEET_NAME": lane, "FLEET_ROLE": "worker"},
                             stdin=json.dumps(request) + "\n")
        return json.loads(result.stdout)["result"]

    def ask(self, question, lane, options):
        out = self.run_ok([TD.FLEET, "decisions", "ask", question, "--options", options],
                          env={"FLEET_NAME": lane, "FLEET_ROLE": "worker"})
        return re.match(r"opened (Q\d+)", out.stdout).group(1)

    def read_upkeep(self, cid):
        out = self.run_ok(["python3", "-c",
                           "import fleet_mesh as m; import json, sys; "
                           "print(json.dumps(m.decision_upkeep(m.get_decision(sys.argv[1]))))", cid],
                          env={"PYTHONPATH": os.path.join(TD.ROOT, "lib")})
        return json.loads(out.stdout)

    def pin_ask(self, lane, question="Which icon fits the demo?", options=None, **pin):
        result = self.rpc("decision_open", lane, question=question, options=options or ["round icon", "line icon"],
                          subject=dict(ref="acme/widget#12", headSha=HEAD1, state="open", **pin))
        self.assertFalse(result["isError"], result)
        return self.text(result).split()[1].rstrip(";")

    def pinned_answer(self, cid, choice):
        return f"[answer {cid}] (subject acme/widget#12 @ {HEAD1[:7]} (open) re-checked: unchanged) {choice}"

    def test_lookalike_without_an_identity_keeps_both_numbers(self):
        question = "Push my branch now?"
        self.assertNotEqual(self.ask(question, "lane-a", "yes,hold"), self.ask(question, "lane-b", "yes,hold"))

    def test_restart_retains_the_first_number_and_relays_to_each_asker(self):
        old = self.pin_ask("lane-a", updatedAt="2030-01-02T10:00:00Z")
        same = self.pin_ask("lane-b", updatedAt="2030-01-02T11:00:00Z")
        self.assertEqual(same, old)
        self.assertEqual(self.pin_ask("lane-b"), old)
        control = self.pin_ask("lane-c", options=["round icon", "solid icon"])
        self.assertNotEqual(control, old)
        self.assertEqual(self.read_upkeep(old)["askerCount"], 2)
        self.assertEqual(self.read_upkeep(control)["askerCount"], 1)
        self.assertEqual(self.rows()[old]["from"], "lane-a")
        self.assertEqual(self.rows()[old]["askers"], ["lane-a", "lane-b"])
        self.assertEqual([m["text"] for m in self.inbox("DECISIONS") if m["text"].startswith("[joined ")],
                         [f"[joined {old} from lane-b] Asking lanes: lane-a, lane-b"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertEqual(self.answers_in("lane-a"), [self.pinned_answer(old, "a: round icon")])
        self.assertEqual(self.answers_in("lane-b"), self.answers_in("lane-a"))
        self.assertEqual(self.answers_in("lane-c"), [])
        self.assertEqual([row["relayedTo"] for row in self.log_lines() if row["id"] == old],
                         [["lane-a", "lane-b"]])
        self.assertEqual(self.read_upkeep(old)["state"], "closed")

    def test_simultaneous_opens_share_a_row(self):
        def submit(lane):
            return self.pin_ask(lane, "What color for the sample?", ["red", "blue"])

        names = ["lane-a", "lane-b", "lane-c"]
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            ids = set(pool.map(submit, names))
        self.assertEqual(len(ids), 1)
        self.assertCountEqual(self.read_upkeep(ids.pop())["askers"], names)

    def test_legacy_row_does_not_join_a_new_ask(self):
        old = self.pin_ask("lane-a")
        mesh.update_decision(old, lambda row: row.pop("laneCall"))
        self.assertNotEqual(self.pin_ask("lane-b"), old)

    def test_different_claim_or_verification_keeps_a_separate_number(self):
        base = dict(question="Which icon fits the demo?", options=["round icon", "line icon"],
                    subject={"ref": "acme/widget#12", "headSha": HEAD1, "state": "open"})

        def asked(lane, text, evidence):
            result = self.rpc("decision_open", lane, **base, claims=[{"id": "c1", "text": text}],
                              verified=[{"claim": "c1", "how": evidence, "result": "held"}])
            self.assertFalse(result["isError"], result)
            return self.text(result).split()[1].rstrip(";")

        old = asked("lane-a", "The icon was retained", "the first diff shows it")
        self.assertNotEqual(asked("lane-b", "The icon was replaced", "the first diff shows it"), old)
        self.assertNotEqual(asked("lane-c", "The icon was retained", "the second diff shows it"), old)

    def test_stale_join_requires_live_confirmation(self):
        old = self.pin_ask("lane-a")
        self.set_row(old, at=iso_ago(5))
        self.pr(HEAD2)
        self.assertNotEqual(self.pin_ask("lane-b"), old)
        self.assertEqual(self.read_upkeep(old)["state"], "stale")
        self.pr(HEAD1)
        self.assertEqual(self.pin_ask("lane-c"), old)
        self.assertEqual(self.read_upkeep(old)["state"], "fresh")
        self.assertEqual(self.read_upkeep(old)["askers"], ["lane-a", "lane-c"])

    def test_join_during_mark_is_included_in_answer(self):
        old = self.pin_ask("lane-a")
        mark = mesh.mark_decision

        def join_before_mark(*args, **kwargs):
            self.assertEqual(self.pin_ask("lane-b"), old)
            return mark(*args, **kwargs)

        with patch.object(mesh, "mark_decision", side_effect=join_before_mark):
            self.assertFalse(self.answer(old, "a")["isError"])
        self.assertEqual(self.answers_in("lane-b"), [self.pinned_answer(old, "a: round icon")])

    def test_change_between_gate_and_mark_is_refused(self):
        old = self.pin_ask("lane-a")
        mark = mesh.mark_decision

        def change_before_mark(*args, **kwargs):
            self.set_row(old, rev=2, options=["delete both", "line icon"])
            return mark(*args, **kwargs)

        with patch.object(mesh, "mark_decision", side_effect=change_before_mark):
            self.assertTrue(self.answer(old, "a")["isError"])
        self.assertEqual(self.rows()[old]["status"], "open")
        self.assertEqual(self.answers_in("lane-a"), [])

    def test_delivery_recovers_after_failure_or_interruption_without_duplicate(self):
        old = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), old)
        self.assertEqual(self.pin_ask("lane-c"), old)
        send = mesh.deliver

        def interrupted(frm, to, text, **kw):
            if to == "lane-a":
                raise OSError("before inbox append")
            result = send(frm, to, text, **kw)
            if to == "lane-c":
                raise OSError("after inbox append")
            return result

        with patch.object(mesh, "deliver", side_effect=interrupted):
            self.assertFalse(self.answer(old, "a")["isError"])
        self.assertEqual(self.rows()[old]["answerDelivery"]["pending"], ["lane-a", "lane-c"])
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        self.assertEqual(len(self.answers_in("lane-c")), 1)
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertEqual(self.rows()[old]["answerDelivery"]["pending"], [])
        for lane in ("lane-a", "lane-b", "lane-c"):
            self.assertEqual(self.answers_in(lane), [self.pinned_answer(old, "a: round icon")])

    def test_revision_keeps_other_callers_on_their_old_question(self):
        old = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), old)
        revised = self.rpc("decision_revise", "lane-a", id=old, options=["line icon", "delete both"], why="Scope changed")
        self.assertFalse(revised["isError"], revised)
        prior = next(row for row in self.rows().values() if row.get("splitFrom") == old)
        self.assertEqual(prior["from"], "lane-b")
        self.assertTrue(any(m["text"].startswith(f"[decision {prior['id']} split from {old}]")
                            for m in self.inbox("lane-b")))
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="b", rev=2)["isError"])
        self.assertEqual(self.answers_in("lane-a"), [self.pinned_answer(old, "b: delete both")])
        self.assertEqual(self.answers_in("lane-b"), [])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=prior["id"], answer="a", rev=1)["isError"])
        self.assertEqual(self.answers_in("lane-b"), [self.pinned_answer(prior["id"], "a: round icon")])

    def test_prior_desk_mark_still_delivers_once_via_mesh(self):
        old = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), old)
        self.run_ok([TD.DESK, "take", old])
        self.run_ok([TD.DESK, "answer", old, "a"])
        self.assertEqual(self.rows()[old]["answerDelivery"]["pending"], ["lane-a", "lane-b"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        for lane in ("lane-a", "lane-b"):
            self.assertEqual(self.answers_in(lane), [self.pinned_answer(old, "a: round icon")])

    def test_desk_already_closed_ghost_mesh_row_cannot_send_again(self):
        cid = self.pin_ask("lane-a")
        self.run_ok([TD.DESK, "take", cid])
        goal = self.goalfile()
        item = next(item for item in goal["openCalls"] if item["id"] == cid)
        item.update(status="answered", answer="b: line icon")
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        result = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertTrue(result["isError"], result)
        self.assertIn("already answered in the desk record", self.text(result))
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertEqual(self.answers_in("lane-a"), [])

    def test_malformed_rows_are_reported_and_do_not_block_an_ask(self):
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, "a") as f:
            f.write('null\n{"id":"Q100","laneCall":true,"question":null}\n')
        result = self.sh([TD.FLEET, "decisions", "ask", "Which direction?", "--options", "left,right"],
                         env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped malformed line", result.stderr)
        self.assertIn("opened Q", result.stdout)

    def test_different_questions_and_subjects_keep_distinct_numbers(self):
        def opened(lane, question, **pin):
            res = self.rpc("decision_open", lane, question=question, options=["compare", "hold"],
                           subject=dict(ref="example/widget#6", headSha=HEAD1, state="open", **pin))
            self.assertFalse(res["isError"], res)
            return self.text(res).split()[1].rstrip(";")

        old = opened("lane-a", "Compare the two revisions?")
        self.assertEqual(opened("lane-b", "Compare the two revisions?"), old)
        self.assertNotEqual(opened("lane-c", "Compare another pair?"), old)
        self.assertNotEqual(opened("lane-c", "Compare the two revisions?", reviewDecision="APPROVED"), old)
        res = self.rpc("decision_open", "lane-c", question="Compare the two revisions?", options=["compare", "hold"],
                       subject={"ref": "example/widget#6", "headSha": HEAD2, "state": "open"})
        self.assertFalse(res["isError"], res)
        self.assertNotEqual(self.text(res).split()[1].rstrip(";"), old)

    def test_freshness_expires_at_the_external_and_local_boundaries(self):
        at = datetime.datetime(2030, 1, 2, tzinfo=datetime.timezone.utc)
        local = {"status": "open", "at": stale.iso(at), "options": ["round", "line"]}
        external = dict(local, claims=[{"refs": ["example/widget#6"]}])
        for row, hours in [(local, 24), (external, 2)]:
            boundary = at + datetime.timedelta(hours=hours)
            with self.subTest(hours=hours):
                self.assertEqual(mesh.decision_upkeep(row, boundary - datetime.timedelta(seconds=1))["state"], "fresh")
                info = mesh.decision_upkeep(row, boundary)
                self.assertEqual(info["state"], "stale")
                self.assertEqual(info["reasons"], ["ttl"])
                self.assertEqual(info["dueAt"], stale.iso(boundary))

    def test_live_subject_move_stays_stale_until_refresh_without_watch(self):
        cid = self.open_pr_call()
        self.pr(HEAD2)
        guarded = mesh.decision_recheck(self.rows()[cid])
        self.assertEqual((guarded["state"], guarded["subjectCheck"]), ("stale", "changed"))
        self.assertNotIn("subjectChangedAt", self.rows()[cid])
        refused = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertTrue(refused["isError"])
        self.assertIn("subject moved", self.text(refused))
        self.pr(HEAD1)  # Seeing the old value again does not refresh the call.
        self.assertEqual(self.read_upkeep(cid)["reasons"], ["facts-changed"])
        self.assertEqual(self.answers_in("pr-acme-widget-12"), [])
        result = self.rpc("decision_refresh", "pr-acme-widget-12", id=cid, note="Rechecked the review")
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.read_upkeep(cid)["state"], "fresh")

    def test_watch_change_refuses_pick_until_a_joined_asker_refreshes(self):
        def opened(lane, ref):
            res = self.rpc("decision_open", lane, question=f"Publish the notes for {ref}?",
                           options=["publish the notes", "hold"],
                           claims=[{"text": "The linked change is ready", "refs": [ref]}])
            self.assertFalse(res["isError"], res)
            cid = self.text(res).split()[1].rstrip(";")
            self.set_row(cid, at=iso_ago(1))
            return cid

        cid = opened("lane-a", "example/widget#6")
        self.assertEqual(opened("lane-b", "example/widget#6"), cid)
        control = opened("lane-c", "example/widget#9")
        self.assertEqual(self.read_upkeep(cid)["state"], "fresh")
        self.configure_watch("example/widget#6")
        crash = self.sh(["python3", "-c",
                         "import os, fleet_stale, fleet_watch; "
                         "from unittest.mock import patch; "
                         "with_crash = patch.object(fleet_watch.stale, 'new_stale', "
                         "side_effect=lambda *a, **k: os._exit(37)); "
                         "with_crash.start(); fleet_watch.main(['run', '--once', '--force', '--json'])"],
                        env={"PYTHONPATH": os.path.join(TD.ROOT, "lib")})
        self.assertEqual(crash.returncode, 37, crash.stdout + crash.stderr)
        self.assertEqual(self.read_upkeep(cid)["state"], "fresh")
        watch = self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertEqual(json.loads(watch.stdout.splitlines()[-1])["stale"], 1)
        self.assertEqual(self.read_upkeep(cid)["reasons"], ["facts-changed"])
        self.assertEqual(self.read_upkeep(control)["state"], "fresh")
        refused = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertTrue(refused["isError"])
        self.assertIn("tracked facts changed", self.text(refused))
        self.assertEqual(self.answers_in("lane-a"), [])
        self.assertEqual(self.answers_in("lane-b"), [])
        for lane in ("lane-a", "lane-b"):
            self.assertTrue(any(m["text"].startswith(f"[refresh {cid}]") for m in self.inbox(lane)))
        unauthorized = self.fleet("refresh-call", cid, env={"FLEET_NAME": "lane-c", "FLEET_ROLE": "worker"})
        self.assertNotEqual(unauthorized.returncode, 0)
        refreshed = self.fleet("refresh-call", cid, "--note", "Rechecked the notes after the merge",
                               env={"FLEET_NAME": "lane-b", "FLEET_ROLE": "worker"})
        self.assertEqual(refreshed.returncode, 0, refreshed.stdout + refreshed.stderr)
        self.assertEqual(self.read_upkeep(cid)["state"], "fresh")
        self.assertEqual(self.rows()[cid]["refreshedBy"], "lane-b")
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")["isError"])
        self.assertEqual(self.answers_in("lane-a"), [f"[answer {cid}] a: publish the notes"])
        self.assertEqual(self.answers_in("lane-b"), self.answers_in("lane-a"))
        self.assertEqual(self.answers_in("lane-c"), [])

    def configure_watch(self, ref):
        events = os.path.join(self.tmp, "events.jsonl")
        with open(events, "w") as f:
            f.write(json.dumps({"type": "pr.merged", "ref": ref, "at": iso_ago(.5)}) + "\n")
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"sources": [{"name": "demo", "kind": "command", "argv": ["cat", events]}],
                       "filters": [{"kind": "fyi", "when": {"any": True}}]}, f)


if __name__ == "__main__":
    unittest.main()
