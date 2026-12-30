"""Call upkeep through fleet commands and the installed mesh protocol, using isolated state."""
import datetime
import fcntl
import json
import os
import re
import random
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from unittest.mock import patch

from test.test_call_ttl import HEAD1, HEAD2, TD, TtlBase, iso_ago, mesh, stale


class CallUpkeep(TtlBase):
    def rpc(self, name, lane, *, env=None, **arguments):
        if name == "decision_answer":
            row = mesh.get_decision(arguments["id"])
            if row and row.get("status") == "open":
                arguments.setdefault("version", mesh.decision_version(row))
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        result = self.run_ok(["python3", TD.MESH, "serve"], env={"FLEET_NAME": lane, "FLEET_ROLE": "decide" if lane == "DECISIONS" else "worker", **(env or {})},
                             stdin=json.dumps(request) + "\n")
        return json.loads(result.stdout)["result"]

    def desk_answer(self, verb, cid, answer, *recipients, version=None):
        if version is None:
            version = mesh.decision_version(mesh.get_decision(cid))
        return self.run_ok([TD.DESK, verb, cid, answer, "--version", version, *recipients])

    def ask(self, question, lane, options):
        out = self.run_ok([TD.FLEET, "decisions", "ask", question, "--options", options],
                          env={"FLEET_NAME": lane, "FLEET_ROLE": "worker"})
        return re.match(r"opened (Q\d+)", out.stdout).group(1)

    def read_upkeep(self, cid):
        # In process: decision_upkeep reads FLEET_STATE etc. at call time (set in os.environ by Base.setUp) and keeps
        # no cache. The JSON round trip gives the types the subprocess printed.
        return json.loads(json.dumps(mesh.decision_upkeep(mesh.get_decision(cid))))

    def read_upkeep_subprocess(self, cid):
        out = self.run_ok(["python3", "-c",
                           "import fleet_mesh as m; import json, sys; "
                           "print(json.dumps(m.decision_upkeep(m.get_decision(sys.argv[1]))))", cid],
                          env={"PYTHONPATH": os.path.join(TD.ROOT, "lib")})
        return json.loads(out.stdout)

    def test_read_upkeep_in_process_matches_a_fresh_interpreter(self):
        fresh = self.pin_ask("lane-a")
        old = self.pin_ask("lane-a", "Which other icon fits the demo?")
        self.set_row(old, at=iso_ago(30))
        for cid in (fresh, old):
            self.assertEqual(self.read_upkeep(cid), self.read_upkeep_subprocess(cid))
        self.assertEqual(self.read_upkeep(fresh)["state"], "fresh")
        self.assertEqual(self.read_upkeep(old)["state"], "stale")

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

    def test_same_asker_refresh_notifies_the_desk(self):
        cid = self.pin_ask("lane-a")
        self.set_row(cid, at=iso_ago(5))
        self.assertEqual(self.pin_ask("lane-a"), cid)
        self.assertEqual(self.read_upkeep(cid)["state"], "fresh")
        prefix = f"[refreshed {cid} by lane-a]"
        self.assertEqual(sum(row["text"].startswith(prefix) for row in self.inbox("DECISIONS")), 1)
        self.assertEqual(self.pin_ask("lane-a"), cid)
        self.assertEqual(sum(row["text"].startswith(prefix) for row in self.inbox("DECISIONS")), 1)

    def test_refresh_distinguishes_missing_host_from_a_known_host_change(self):
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"prSweep": {"hosts": [{"kind": "bitbucket", "repos": ["acme/widget"]}]}}, f)

        for asker_count in (1, 2):
            for old_host in (None, "github"):
                with self.subTest(askers=asker_count, old_host=old_host):
                    question = f"Which icon fits call {asker_count} for {old_host or 'legacy pin'}?"
                    old_pin = {"host": old_host} if old_host else {}
                    cid = self.pin_ask("lane-a", question, **old_pin)
                    if asker_count == 2:
                        self.assertEqual(self.pin_ask("lane-b", question, **old_pin), cid)
                    before = self.rows()[cid]
                    result = self.rpc("decision_refresh", "lane-a", id=cid,
                                      subject={"ref": "acme/widget#12", "host": "bitbucket",
                                               "headSha": HEAD1, "state": "open"})
                    after = self.rows()[cid]
                    if asker_count == 2 and old_host:
                        self.assertTrue(result["isError"], result)
                        self.assertIn("has other askers on the prior subject", self.text(result))
                        self.assertEqual(after, before)
                    else:
                        self.assertFalse(result["isError"], result)
                        self.assertEqual(after["subject"]["host"], "bitbucket")
                        self.assertEqual(after["refreshedBy"], "lane-a")
                        self.assertEqual(mesh.decision_askers(after), mesh.decision_askers(before))
                        if asker_count == 2:
                            self.assertTrue(any(m["text"].startswith(f"[refreshed {cid} by lane-a]")
                                                for m in self.inbox("lane-b")))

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
        self.assertFalse(self.rows()[old]["answerDelivery"]["lanes"]["lane-a"]["inbox"])
        self.assertTrue(self.rows()[old]["answerDelivery"]["lanes"]["lane-c"]["inbox"])
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        self.assertEqual(len(self.answers_in("lane-c")), 1)
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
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

    def test_prior_desk_mark_recovers_only_its_stored_answer(self):
        old = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), old)
        self.run_ok([TD.DESK, "take", old])
        mesh.mark_decision(old, "a", extra={"via": "desk"})
        self.assertNotIn("answerDelivery", self.rows()[old])
        self.assertTrue(self.rpc("decision_answer", "DECISIONS", id=old, answer="b")["isError"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        for lane in ("lane-a", "lane-b"):
            self.assertEqual(self.answers_in(lane), [self.pinned_answer(old, "a: round icon")])

    def test_desk_already_closed_ghost_without_receipt_can_send(self):
        cid = self.pin_ask("lane-a")
        self.run_ok([TD.DESK, "take", cid])
        goal = self.goalfile()
        item = next(item for item in goal["openCalls"] if item["id"] == cid)
        item.update(status="answered", answer="b: line icon")
        with open(self.goal, "w") as f:
            json.dump(goal, f)
        result = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertFalse(result["isError"], result)
        self.assertEqual(self.rows()[cid]["status"], "answered")
        self.assertEqual(self.answers_in("lane-a"), [self.pinned_answer(cid, "a: round icon")])

    def test_malformed_rows_are_reported_and_do_not_block_an_ask(self):
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path, "a") as f:
            f.write('null\n{"id":"Q100","laneCall":true,"question":null}\n')
        result = self.sh([TD.FLEET, "decisions", "ask", "Which direction?", "--options", "left,right"],
                         env={"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped malformed line", result.stderr)
        self.assertIn("opened Q101", result.stdout)

    def crash(self, body, *, lane="DECISIONS"):
        return self.sh(["python3", "-c", "import os, fleet_mesh as m\n" + body], timeout=5,
                       env={"PYTHONPATH": os.path.join(TD.ROOT, "lib"), "FLEET_NAME": lane,
                            "FLEET_ROLE": "decide" if lane == "DECISIONS" else "worker"})

    def assert_crashed(self, result):
        self.assertEqual(result.returncode, 37, result.stdout + result.stderr)

    def mesh_answer_script(self, cid, answer="a"):
        return ("m.t_decision_answer({'id': %r, 'answer': %r, 'version': "
                "m.decision_version(m.get_decision(%r))})") % (cid, answer, cid)

    def test_reopen_has_its_own_answer_receipt(self):
        cid = self.pin_ask("lane-a")
        self.run_ok([TD.DESK, "take", cid])
        self.assertFalse(self.answer(cid, "a")["isError"])
        # With a logged answer the doctor closes the desk copy. Without the log it reopens, which this test needs.
        os.remove(os.path.join(os.environ["FLEET_STATE"], "decisions-log.jsonl"))
        self.assertEqual(self.fleet("doctor", "--apply").returncode, 0)
        self.assertEqual(self.rows()[cid]["status"], "open")
        self.assertFalse(self.answer(cid, "b")["isError"])
        self.assertFalse(self.answer(cid, "b")["isError"])
        self.assertEqual(self.answers_in("lane-a"), [self.pinned_answer(cid, "a: round icon"),
                                                   self.pinned_answer(cid, "b: line icon")])

    def test_split_removes_legacy_desk_relay_target_before_pick(self):
        cid = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), cid)
        self.run_ok([TD.DESK, "take", cid, "lane-a"])
        revised = self.rpc("decision_revise", "lane-b", id=cid, question="Which icon fits the demo now?",
                           options=["draw boxes", "hold"], why="Scope changed")
        self.assertFalse(revised["isError"], revised)
        card = next(r for r in self.goalfile()["openCalls"] if r["id"] == cid)
        self.assertEqual(card["relayTo"], ["lane-b"])
        version = next(r for r in self.state_json()["open"] if r["id"] == cid).get("pickVersion")
        cmd = ["pick", cid] + (["--version", version] if version else []) + ["a"]
        out = self.fleet(*cmd)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.answers_in("lane-a"), [])
        self.assertTrue(self.answers_in("lane-b")[0].endswith("a: draw boxes"))

    def test_kill_after_inbox_before_wake_recovers_after_restart(self):
        cid = self.pin_ask("lane-b")
        self.assert_crashed(self.crash("m.wake=lambda *a: os._exit(37)\n" + self.mesh_answer_script(cid)))
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        with patch.object(mesh, "wake", return_value=("stub", True, "ok")) as wake:
            mesh.retry_decision_delivery(cid, retry_wakes=True)
            mesh.retry_decision_delivery(cid, retry_wakes=True)
        # The asker's answer goes first, then DECIDE's one "was this you?" (issue #1093); a second retry sends neither.
        self.assertEqual([args.args[1] for args in wake.call_args_list], ["lane-b", "DECISIONS"])
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    @patch.object(mesh, "answer_fence", lambda **_: "decide")  # DECIDE answers: no #1045 ask, so no wake of its own
    def test_oserror_before_wake_is_still_owed_on_repeat_answer(self):
        cid = self.pin_ask("lane-b")
        with patch.object(mesh, "wake", side_effect=OSError("wake interrupted")):
            self.assertFalse(self.answer(cid, "a")["isError"])
        with patch.object(mesh, "wake", return_value=("stub", True, "ok")) as wake:
            self.assertFalse(self.answer(cid, "a")["isError"])
        self.assertEqual(wake.call_count, 1)
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_overlapping_retries_cannot_clear_an_unsuccessful_wake(self):
        cid = self.pin_ask("lane-b")
        self.assert_crashed(self.crash("m.deliver=lambda *a, **k: os._exit(37)\n" + self.mesh_answer_script(cid)))
        attempts = []
        lock_busy = threading.Event()

        def retry_from_another_worker():
            with self.assertRaises(BlockingIOError):
                with mesh.decision_delivery_lock(cid, blocking=False):
                    pass
            lock_busy.set()
            return mesh.retry_decision_delivery(cid, retry_wakes=True)

        with ThreadPoolExecutor(max_workers=1) as worker:
            overlapping_retry = None

            def overlapping(*args):
                nonlocal overlapping_retry
                attempts.append(args[1])
                if overlapping_retry is None:
                    overlapping_retry = worker.submit(retry_from_another_worker)
                    self.assertTrue(lock_busy.wait(5), "second retry never reached the held lock")
                return "stub", False, "wake failed"

            with patch.object(mesh, "wake", side_effect=overlapping):
                mesh.retry_decision_delivery(cid, retry_wakes=True)
                self.assertIsNotNone(overlapping_retry)
                overlapping_retry.result(timeout=5)
        # DECIDE's "was this you?" (issue #1093) wakes the desk too; this is about the asker's wakes.
        self.assertEqual([to for to in attempts if to != "DECISIONS"], ["lane-b", "lane-b"])
        self.assertFalse(mesh.get_decision(cid)["answerDelivery"]["lanes"]["lane-b"]["wake"])
        with patch.object(mesh, "wake", return_value=("stub", True, "ok")) as wake:
            mesh.retry_decision_delivery(cid, retry_wakes=True)
            mesh.retry_decision_delivery(cid, retry_wakes=True)
        self.assertEqual(wake.call_count, 1)
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_explicit_retry_rewakes_failed_result_once(self):
        cid = self.pin_ask("lane-b")
        with patch.object(mesh, "wake", return_value=("stub", False, "wake failed")):
            self.assertFalse(self.answer(cid, "a")["isError"])
        with patch.object(mesh, "wake", return_value=("stub", True, "ok")) as wake:
            mesh.retry_decision_delivery(cid)
            wake.assert_not_called()
            mesh.retry_decision_delivery(cid, retry_wakes=True)
            mesh.retry_decision_delivery(cid, retry_wakes=True)
            self.assertEqual(wake.call_count, 1)
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_desk_record_after_direct_relay_is_terminal_for_those_recipients(self):
        cid = self.pin_ask("lane-b")
        self.run_ok([TD.DESK, "take", cid])
        self.desk_answer("check", cid, "a")
        text = self.pinned_answer(cid, "a: round icon").replace("(open)", "(open [provider])")
        self.rpc("peer_send", "DECISIONS", to="lane-b", text=text)
        self.desk_answer("answer", cid, "a")
        mesh.retry_decision_delivery(cid, retry_wakes=True)
        self.assertEqual(self.answers_in("lane-b"), [text])

    def test_desk_record_survives_facts_moving_after_direct_relay(self):
        cid = self.pin_ask("lane-b", options=["merge the change", "hold"])
        self.run_ok([TD.DESK, "take", cid])
        self.desk_answer("check", cid, "a")
        self.rpc("peer_send", "DECISIONS", to="lane-b", text=f"[answer {cid}] a: merge the change")
        self.pr(HEAD2)
        self.desk_answer("answer", cid, "a")
        self.assertEqual(self.rows()[cid]["status"], "answered")
        receipt = self.rows()[cid]["answerDelivery"]
        self.assertIn("facts moved", receipt["note"])
        self.assertEqual([line.get("warning") for line in self.log_lines()
                          if line.get("deliveryId") == receipt["key"]], [receipt["note"]])
        mesh.retry_decision_delivery(cid, retry_wakes=True)
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def _moved_pin_case(self, case, names, already_sent):
        self.pr(HEAD1)
        q = f"Merge the {case} change?"
        cid = self.pin_ask("lane-a", q, ["merge it", "hold"])
        self.assertEqual(self.pin_ask("lane-b", q, ["merge it", "hold"]), cid)
        self.run_ok([TD.DESK, "take", cid])
        version = mesh.decision_version(mesh.get_decision(cid))
        self.desk_answer("check", cid, "a", version=version)
        text = f"[answer {cid}] a: merge it"
        for lane in already_sent:
            self.rpc("peer_send", "DECISIONS", to=lane, text=text)
        self.pr(HEAD2)
        result = self.sh([TD.DESK, "answer", cid, "a", "--version", version, *names])
        self.assertEqual(result.returncode, 0 if case == "complete" else 4, result.stderr)
        self.assertEqual(self.rows()[cid]["status"], "answered" if case == "complete" else "open")
        for lane in ("lane-a", "lane-b", "ORCHESTRATOR"):
            self.assertEqual([line for line in self.answers_in(lane) if line.startswith(f"[answer {cid}]")],
                             [text] if lane in already_sent else [])

    def test_moved_pin_claimed_by_one_asker_is_refused(self):
        self._moved_pin_case("claimed", ["lane-a"], [])

    def test_moved_pin_claimed_by_a_non_asker_is_refused(self):
        self._moved_pin_case("non-asker", ["ORCHESTRATOR"], [])

    def test_moved_pin_with_inbox_proof_for_one_of_two_askers_is_refused(self):
        self._moved_pin_case("partial", [], ["lane-a"])

    def test_moved_pin_with_inbox_proof_for_every_asker_is_answered(self):
        self._moved_pin_case("complete", [], ["lane-a", "lane-b"])

    def test_store_obeys_legacy_inode_lock_and_stable_lock(self):
        path = os.path.join(self.state, "decisions.jsonl")
        for lock_path in (path, path + ".lock"):
            with self.subTest(lock=lock_path), ThreadPoolExecutor(max_workers=1) as pool:
                ready = threading.Event()

                def write():
                    ready.set()
                    return mesh.append_decision({"question": "New writer", "status": "open"})

                with open(lock_path, "a+") as old:
                    fcntl.flock(old, fcntl.LOCK_EX)
                    future = pool.submit(write)
                    self.assertTrue(ready.wait(2))
                    try:
                        with self.assertRaises(TimeoutError):
                            future.result(.2)
                        if lock_path == path:
                            old.write(json.dumps({"id": "Q91", "question": "Legacy writer"}) + "\n")
                            old.flush()
                    finally:
                        fcntl.flock(old, fcntl.LOCK_UN)
                self.assertGreater(int(future.result(3)["id"][1:]), 91)
        self.assertEqual(sum(r["question"] == "New writer" for r in self.rows().values()), 2)
        self.assertEqual(self.rows()["Q91"]["question"], "Legacy writer")

    def test_legacy_inode_lock_is_held_from_snapshot_through_commit(self):
        snap = threading.Event()
        finish = threading.Event()
        path = os.path.join(self.state, "decisions.jsonl")

        def update(rows):
            snap.set()
            if not finish.wait(3):
                raise TimeoutError("test did not release the store writer")
            rows.append({"id": "Q92", "question": "Concurrent update"})

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(mesh._with_decisions, update)
            try:
                self.assertTrue(snap.wait(2))
                with open(path, "a+") as legacy:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                finish.set()
            writer.result(3)
        self.assertEqual(self.rows()["Q92"]["question"], "Concurrent update")

    def test_explicit_desk_recipient_evidence_is_intersected_with_store_membership(self):
        cid = self.pin_ask("lane-b")
        self.run_ok([TD.DESK, "take", cid])
        self.configure_watch("acme/widget#12")
        self.desk_answer("check", cid, "a")
        text = "Go with the icon you showed first, please"
        self.rpc("peer_send", "DECISIONS", to="lane-b", text=text)
        self.desk_answer("answer", cid, text, "lane-b", "lane-c")
        for _ in range(3):
            self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertEqual([m["text"] for m in self.inbox("lane-b")], [text])
        self.assertEqual(len([r for r in self.log_lines() if r["id"] == cid and r.get("deliveryId")]), 1)
        delivery = mesh.retry_decision_delivery(cid, retry_wakes=True)
        self.assertEqual(set(delivery), {"lane-b"})
        self.assertIn("desk relay recorded", delivery["lane-b"])
        self.assertEqual(self.answers_in("lane-b"), [])
        self.assertEqual(self.answers_in("lane-c"), [])
        self.run_ok([TD.DESK, "amend", cid, "and keep the footer"])
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        rows = [r for r in self.log_lines() if r["id"] == cid]
        self.assertEqual([r.get("amend", False) for r in rows], [False, True])
        self.assertTrue(rows[-1]["verbatim"].endswith(" | amended: and keep the footer"))

    def test_equal_ask_recovers_a_crashed_open_notice(self):
        self.assert_crashed(self.crash(
            "m.deliver=lambda *a, **k: os._exit(37)\n"
            "m.t_decision_open({'question': 'Which icon fits the demo?', 'options': ['round icon', 'line icon'], "
            "'subject': {'ref': 'acme/widget#12', 'headSha': %r, 'state': 'open'}})" % HEAD1, lane="lane-a"))
        cid = self.pin_ask("lane-a")
        self.assertTrue(any(m["text"].startswith(f"[decision {cid} from lane-a") for m in self.inbox("DECISIONS")))

    def test_repeat_answer_recovers_a_crashed_log_append(self):
        cid = self.pin_ask("lane-b")
        self.assert_crashed(self.crash("original=m._append_line\n"
                                      "def fail(path, text):\n"
                                      " if path == m.decisions_log_path(): os._exit(37)\n"
                                      " return original(path, text)\n"
                                      "m._append_line=fail\n"
                                      "if hasattr(m, '_record_answer_log'): "
                                      "m._record_answer_log=lambda *a, **kw: os._exit(37)\n"
                                      + self.mesh_answer_script(cid)))
        self.assertFalse(self.answer(cid, "a")["isError"])
        rows = [r for r in self.log_lines() if r["id"] == cid]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["relayedTo"], ["lane-b"])
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_equal_ask_recovers_split_notices_after_crash(self):
        cid = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), cid)
        self.assert_crashed(self.crash(
            "m.deliver=lambda *a, **k: os._exit(37)\n"
            "m.t_decision_revise({'id': %r, 'options': ['draw boxes', 'hold'], 'why': 'Scope changed'})" % cid,
            lane="lane-a"))
        split = self.pin_ask("lane-b")
        self.assertNotEqual(split, cid)
        for lane in ("lane-b", "DECISIONS"):
            self.assertTrue(any(m["text"].startswith(f"[decision {split} split from {cid}]") for m in self.inbox(lane)))

    def test_split_notice_survives_bounded_failing_desk_helper(self):
        from fleet_decisions import goal_items
        cid = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), cid)
        self.run_ok([TD.DESK, "take", cid])
        self.assertTrue(any(item["id"] == cid for item in goal_items()))
        self.assert_crashed(self.crash(
            "m.flush_decision_notices=lambda *a, **k: os._exit(37)\n"
            "m.t_decision_revise({'id': %r, 'options': ['draw boxes', 'hold'], 'why': 'Scope changed'})" % cid,
            lane="lane-b"))
        t0 = time.time()
        with patch("fleet_decisions._desk_sh", return_value=(False, "desk unavailable")) as helper:
            with patch.object(mesh.time, "time", return_value=t0):
                mesh.retry_pending_decision_deliveries()
            split = next(row["id"] for row in self.rows().values() if row.get("splitFrom") == cid)
            prefix = f"[decision {split} split from {cid}]"
            self.assertEqual(sum(row["text"].startswith(prefix) for row in self.inbox("DECISIONS")), 1)
            for elapsed, attempts in ((1, 1), (61, 2), (62, 2), (362, 3), (2163, 4), (10000, 4)):
                with patch.object(mesh.time, "time", return_value=t0 + elapsed):
                    mesh.retry_pending_decision_deliveries()
                self.assertEqual(helper.call_count, attempts)
        self.assertFalse(self.rows()[split].get("pendingNotices"))
        self.assertEqual(sum(row["text"].startswith(prefix) for row in self.inbox("DECISIONS")), 1)

    def test_watch_recovers_notice_after_event_was_marked_seen(self):
        cid = self.pin_ask("lane-b")
        self.set_row(cid, at=iso_ago(1), claims=[{"id": "c1", "refs": ["acme/widget#12"]}])
        self.configure_watch("acme/widget#12")
        self.assert_crashed(self.crash("import fleet_watch as w\n"
                                      "send=w._send\n"
                                      "w._send=lambda to, text, *args: os._exit(37) if text.startswith('STALE') else send(to,text,*args)\n"
                                      "w.main(['run','--once','--force','--json'])"))
        self.assertIn("facts-changed", self.read_upkeep(cid)["reasons"])
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertTrue(any(m["text"].startswith(f"STALE {cid} ") for m in self.inbox("DECISIONS")))

    def test_watch_retries_a_pending_wake_and_recovers_the_answer_log(self):
        cid = self.pin_ask("lane-b")
        self.configure_watch("acme/widget#12")
        self.assert_crashed(self.crash("m.wake=lambda *a, **k: os._exit(37)\n"
                                      + self.mesh_answer_script(cid)))
        self.assertEqual(len(self.answers_in("lane-b")), 1)
        self.assertEqual([r for r in self.log_lines() if r["id"] == cid], [])
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertTrue(self.rows()[cid]["answerDelivery"]["lanes"]["lane-b"]["wake"])
        self.assertEqual([r["relayedTo"] for r in self.log_lines() if r["id"] == cid], [["lane-b"]])
        self.assertEqual(len(self.answers_in("lane-b")), 1)

    def test_desk_words_then_a_different_letter_is_refused(self):
        cid = self.pin_ask("lane-b", options=["merge the change", "hold"])
        self.run_ok([TD.DESK, "take", cid])
        mesh.mark_decision(cid, "hold for the reviewer", extra={"via": "desk"})
        self.pr(HEAD2)
        result = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertTrue(result["isError"], result)
        self.assertIn("already answered", self.text(result))
        self.assertEqual(self.rows()[cid]["answer"], "hold for the reviewer")
        self.assertEqual(self.answers_in("lane-b"), [])
        self.assertEqual(self.log_lines(), [])

    def test_legacy_pinned_answer_with_nested_note_is_not_relayed_again(self):
        """The asker hears once. A log line that names nobody is no answer's line: the repeat writes one, and only one."""
        for name, by, lines in (("nobody", {}, 2), ("the desk", {"by": mesh.desk_name()}, 1)):
            with self.subTest(by=name):
                cid = self.pin_ask("lane-a", question="Which icon, by %s?" % name)
                row = mesh.mark_decision(cid, "a: round icon")
                self.set_row(cid, laneCall=False)
                sent = self.pinned_answer(cid, "a: round icon")
                self.rpc("peer_send", "DECISIONS", to="lane-a", text=sent)
                old = dict(id=cid, verbatim=row["answer"], at=row["answeredAt"], **by)
                mesh._append_line(mesh.decisions_log_path(), json.dumps(old))
                for _ in range(2):
                    self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")["isError"])
                    self.assertEqual([m for m in self.answers_in("lane-a") if cid in m], [sent])
                    logged = [r for r in self.log_lines() if r["id"] == cid]
                    self.assertEqual((len(logged), logged[0]), (lines, old))
                    self.assertTrue(mesh.answer_signed(logged[-1], self.rows()[cid]))
                    self.assertTrue(mesh.check_answer(self.rows()[cid]).ok)

    def test_no_retry_or_recovery_can_relay_an_answer_after_amendment(self):
        cid = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), cid)
        mesh.mark_decision(cid, "a: round icon", extra={"via": "desk"},
                           answer_delivery=("DECISIONS", ""))
        self.run_ok([TD.DESK, "take", cid])
        self.run_ok([TD.DESK, "amend", cid, "hold for the reviewer"])
        amendment = self.log_lines()[-1]
        self.assertTrue(amendment["amend"])
        blocked = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertTrue(blocked["isError"], blocked)
        self.configure_watch("acme/widget#12")
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.fleet("retry", cid)
        self.run_ok([TD.FLEET, "decisions", "queue", "--receipt"])
        self.assertEqual(self.answers_in("lane-a") + self.answers_in("lane-b"), [])
        self.assertEqual(self.log_lines(), [amendment])
        current = self.rows()[cid]
        self.assertEqual(current["answer"], amendment["verbatim"])
        self.assertEqual(current["answerAmendment"], amendment)
        self.assertNotIn("answerDelivery", current)

    def test_late_joiners_only_receive_the_current_answer_after_an_amendment(self):
        cid = self.pin_ask("lane-a")
        shown = mesh.decision_version(mesh.get_decision(cid))
        self.assertEqual(self.pin_ask("lane-b"), cid)
        self.assertEqual(mesh.decision_version(mesh.get_decision(cid)), shown)
        old = mesh.mark_decision(cid, "a: round icon", checked=mesh.get_decision(cid),
                                 answer_delivery=("DECISIONS", ""))
        self.assertEqual(set(old["answerDelivery"]["lanes"]), {"lane-a", "lane-b"})
        self.run_ok([TD.DESK, "take", cid])
        # Save the withdrawal, but simulate a crash before its log append.
        with patch.object(mesh, "_flush_amendment", side_effect=OSError("injected append failure")):
            with self.assertRaisesRegex(mesh.Refused, "amendment saved in the store"):
                mesh.amend_decision(cid, "withdraw this answer")
        mesh.retry_pending_decision_deliveries()
        mesh.retry_pending_decision_deliveries()
        self.assertEqual(self.answers_in("lane-a") + self.answers_in("lane-b"), [])
        amendment, = self.log_lines()
        self.assertIn("withdraw this answer", amendment["verbatim"])

        mesh.update_decision(cid, mesh.reopen_decision)
        self.assertEqual(self.pin_ask("lane-c"), cid)
        result = self.rpc("decision_answer", "DECISIONS", id=cid, answer="b")
        self.assertFalse(result["isError"], result)
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=cid, answer="b")["isError"])
        mesh.retry_pending_decision_deliveries()
        receipt = self.rows()[cid]["answerDelivery"]
        self.assertNotEqual(receipt["key"], old["answerDelivery"]["key"])
        self.assertEqual(set(receipt["lanes"]), {"lane-a", "lane-b", "lane-c"})
        for lane in receipt["lanes"]:
            answers = [line for line in self.inbox(lane) if line["text"].startswith(f"[answer {cid}]")]
            line, = answers
            self.assertTrue(line["text"].endswith(" b: line icon"), line)
            self.assertEqual(line["id"], "decision-answer-" + receipt["key"])
        self.assertEqual(len(self.log_lines()), 2)

    def test_delivery_checks_receipt_key_at_the_actual_inbox_write(self):
        cid = self.pin_ask("lane-a")
        first = mesh.mark_decision(cid, "a: round icon", answer_delivery=("DECISIONS", "old note"))
        replacement = "replacement-receipt"
        child = self.crash(f"""send = m.deliver

def replace_before_append(frm, lane, text, **kw):
    def replace(row):
        row['answerDelivery'].update(key={replacement!r}, text='[answer {cid}] a: round icon')
    m.update_decision({cid!r}, replace)
    return send(frm, lane, text, **kw)

m.deliver = replace_before_append
m.retry_decision_delivery({cid!r})
""")
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertEqual(self.answers_in("lane-a"), [])
        saved = self.rows()[cid]["answerDelivery"]
        self.assertNotEqual(first["answerDelivery"]["key"], saved["key"])
        self.assertEqual(saved["key"], replacement)
        self.assertFalse(saved["lanes"]["lane-a"]["inbox"])
        self.run_ok([TD.FLEET, "decisions", "retry", cid])
        self.assertEqual(self.answers_in("lane-a"), [f"[answer {cid}] a: round icon"])

    def test_recheck_reports_provider_errors_as_unavailable(self):
        cid = self.pin_ask("lane-b")
        row = self.rows()[cid]
        for error in (OSError("offline"), ValueError("invalid"), TimeoutError("slow")):
            with self.subTest(error=error), patch.object(mesh._stale(), "read_subject", side_effect=error):
                self.assertEqual(mesh.decision_recheck(row)["subjectCheck"], "unavailable")

    def test_legacy_ttl_is_capped_and_malformed_ttl_warns_without_losing_the_call(self):
        old = self.ask("Which icon fits?", "lane-a", "round,line")
        malformed = self.ask("Which label fits?", "lane-b", "title,caption")
        result = self.rpc("decision_open", "lane-b", question="Which icon?", options=["round", "line"], ttl="400d")
        self.assertTrue(result["isError"], result)
        self.assertIn("366d", self.text(result))
        self.set_row(old, ttl="400d")
        self.set_row(malformed, ttl="soon")
        self.assertEqual(mesh.get_decision(old)["ttl"], "400d")
        self.assertEqual(self.read_upkeep(old)["ttl"], "366d")
        self.assertEqual(self.read_upkeep(malformed)["ttl"], "24h")
        ll = self.run_ok([TD.FLEET, "decisions", "ll"])
        self.assertIn(malformed, ll.stdout)
        self.assertIn("malformed stored TTL", ll.stdout + ll.stderr)
        state = json.loads(self.run_ok([TD.FLEET, "decisions", "state", "--json"]).stdout)
        cards = {card["id"]: card for card in state["open"]}
        self.assertEqual(cards[old]["ttl"], "366d")
        self.assertIn("malformed stored TTL", cards[malformed]["ageText"])
        self.assertFalse(self.rpc("decision_refresh", "lane-a", id=old)["isError"])
        self.run_ok([TD.DESK, "take", old])
        from fleet_decisions import goal_items
        self.assertIn(old, [item["id"] for item in goal_items()])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertEqual(self.answers_in("lane-a"), [f"[answer {old}] a: round"])
        self.assertEqual(self.rows()[old]["ttl"], "400d")
        self.assertEqual(self.rows()[malformed]["ttl"], "soon")

    def test_stored_ttl_warns_once_across_repeated_reads(self):
        cid = self.ask("Which icon fits?", "lane-a", "round,line")
        self.set_row(cid, ttl="soon")
        result = self.run_ok(
            ["python3", "-c", "import fleet_mesh as m, sys; "
             "assert all(m.get_decision(sys.argv[1])['ttl'] == 'soon' for _ in range(3))", cid],
            env={"PYTHONPATH": os.path.join(TD.ROOT, "lib")},
        )
        self.assertEqual(result.stderr.count("malformed stored TTL"), 1, result.stderr)

    def test_join_requires_qualified_refs_and_lane_independent_wording(self):
        for ref in ("step-2", "pr-12", "abcdef123456", "acme/widget#12"):
            with self.subTest(ref=ref):
                ids = []
                for lane in ("lane-a", "lane-b"):
                    result = self.rpc("decision_open", lane, question=f"Keep the icon for {ref}?",
                                      options=["round", "line"], claims=[{"text": "Icon", "refs": [ref]}])
                    self.assertFalse(result["isError"], result)
                    ids.append(self.text(result).split()[1].rstrip(";"))
                self.assertEqual(ids[0] == ids[1], ref == "acme/widget#12")
        question = "Should I push my fix to this branch?"
        self.assertNotEqual(self.pin_ask("lane-a", question), self.pin_ask("lane-b", question))

    def _lane_relative_case(self, question, options):
        self.assertNotEqual(self.pin_ask("lane-a", question, options), self.pin_ask("lane-b", question, options))

    def test_join_keeps_lane_relative_we_separate(self):
        self._lane_relative_case('Should we push the fix?', ['push', 'hold'])

    def test_join_keeps_lane_relative_our_separate(self):
        self._lane_relative_case('Should the PR take our fix?', ['push', 'hold'])

    def test_join_keeps_lane_relative_current_branch_separate(self):
        self._lane_relative_case('Push the fix from the current branch?', ['push', 'hold'])

    def test_join_keeps_lane_relative_this_checkout_separate(self):
        self._lane_relative_case('Push the fix from this checkout?', ['push', 'hold'])

    def test_join_keeps_lane_relative_here_separate(self):
        self._lane_relative_case('Continue here?', ['push', 'hold'])

    def test_join_keeps_lane_relative_option_names_the_current_branch_separate(self):
        self._lane_relative_case('How should the fix be pushed?', ['push from the current branch', 'hold'])

    def test_join_keeps_lane_relative_downside_names_my_checkout_separate(self):
        self._lane_relative_case('Which icon fits?', [{'text': 'round', 'downside': 'My checkout needs a rebuild'}, 'line'])

    def test_claude_answer_uses_the_managed_inbox_without_a_late_native_send(self):
        cid = self.ask("Which icon fits?", "lane-a", "round,line")
        env = {"CLAUDECODE": "1", "FLEET_NATIVE_GRACE": "3600"}
        for _ in range(2):
            result = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a", env=env)
            self.assertFalse(result["isError"], result)
            self.assertNotIn("Now call SendMessage", self.text(result))
        line, = [row for row in self.inbox("lane-a") if row["text"].startswith(f"[answer {cid}]")]
        receipt = self.rows()[cid]["answerDelivery"]
        self.assertNotIn("native", line)
        self.assertEqual(line["id"], "decision-answer-" + receipt["key"])
        self.assertEqual(len([row for row in self.log_lines() if row["id"] == cid]), 1)

    def test_legacy_native_answer_waits_for_ack_or_grace_without_duplicate_inbox(self):
        for confirm in (False, True):
            with self.subTest(confirm=confirm):
                cid = self.ask(f"Which icon fits case {confirm}?", "lane-a", "round,line")
                row = mesh.mark_decision(cid, "a: round", answer_delivery=("DECISIONS", ""))
                key = "decision-answer-" + row["answerDelivery"]["key"]
                mesh._append_line(mesh._inbox_path("lane-a"), json.dumps(
                    dict(id=key, at=mesh.now(), text=f"[answer {cid}] a: round", native="pending",
                         to="lane-a", **{"from": "DECISIONS"})))
                until = time.time() + 3600
                mesh.update_decision(cid, lambda current: current["answerDelivery"]["lanes"]["lane-a"].update(
                    inbox=True, nativeAfter=until, result="delivered (inbox written; native wake pending): lane-a"))
                with patch.object(mesh, "wake", return_value=("stub", True, "ok")) as wake:
                    mesh.retry_pending_decision_deliveries()
                    mesh.retry_decision_delivery(cid, retry_wakes=True)
                    wake.assert_not_called()
                    if confirm:
                        mesh._append_line(os.path.join(self.state, "inbox", "lane-a.native"), key)
                    with patch.object(mesh.time, "time", return_value=until + 1):
                        mesh.retry_pending_decision_deliveries()
                        mesh.retry_pending_decision_deliveries()
                    self.assertEqual(wake.call_count, 0 if confirm else 1)
                self.assertTrue(self.rows()[cid]["answerDelivery"]["lanes"]["lane-a"]["wake"])
                self.assertEqual([text for text in self.answers_in("lane-a") if text.startswith(f"[answer {cid}]")],
                                 [f"[answer {cid}] a: round"])

    def test_send_approval_calls_cannot_join_ordinary_calls(self):
        row = {"from": "lane-a", "at": mesh.now(), "status": "open", "question": "Which icon fits?",
               "subject": {"ref": "acme/widget#12", "headSha": HEAD1, "state": "open"},
               "options": ["round", "line"]}
        ordinary = mesh.append_decision(dict(row), join=True)["id"]
        send = mesh.append_decision(dict(row, **{"from": "lane-b", "sendApproval": True}), join=True)["id"]
        self.assertNotEqual(send, ordinary)
        self.assertEqual(mesh.append_decision(dict(row, **{"from": "lane-c", "sendApproval": False}),
                                              join=True)["id"], ordinary)
        self.assertNotIn(mesh.append_decision(dict(row, sendApproval="unknown"), join=True)["id"], (ordinary, send))

    def test_legacy_receipt_keeps_primary_and_explicit_targets(self):
        cid = self.ask("Which icon fits?", "lane-a", "round,line")
        mesh.update_decision(cid, lambda row: row.pop("laneCall"))
        mesh.mark_decision(cid, "a: round", answer_delivery=("DECISIONS", ""), askers=["lane-b"])
        self.assertEqual(set(mesh.retry_decision_delivery(cid, retry_wakes=True)), {"lane-a", "lane-b"})
        self.assertFalse(self.answer(cid, "a")["isError"])
        mesh.retry_pending_decision_deliveries()
        for lane in ("lane-a", "lane-b"):
            self.assertEqual(self.answers_in(lane), [f"[answer {cid}] a: round"])
        self.assertEqual(self.answers_in("lane-c"), [])

    def test_damaged_recovery_rows_do_not_block_ask_answer_or_watch(self):
        def receipt(cid, step):
            return {"key": cid, "from": "DECISIONS", "text": "[answer %s] a" % cid,
                    "identity": [cid, 1, "a", "2030-01-01T00:00:00Z", 0], "lanes": {"lane-b": step}}

        cases = [
            {"answerDelivery": receipt("Q90", {"inbox": True})},
            {"answerDelivery": {k: v for k, v in receipt("Q91", {}).items() if k != "lanes"}},
            {"pendingNotices": [{}]},
            {"pendingNotices": [{"key": "lost", "from": "lane-b", "to": "DECISIONS", "text": "t", "relayTo": "Q99"}]},
            {"answerDelivery": receipt("Q94", "yes")},
        ]
        good = self.ask("Which color?", "lane-a", "green,blue")
        for n, fields in enumerate(cases, start=90):
            mesh._append_line(mesh._decisions_path(), json.dumps(
                dict(id=f"Q{n}", at=mesh.now(), status="answered", question="Damaged", answer="a",
                     answeredAt="2030-01-01T00:00:00Z", **fields)))
        self.assertNotIn("Damaged", [row["question"] for row in mesh.decisions()])
        self.assertEqual(self.ask("Which icon?", "lane-b", "round,line"), "Q100")
        self.assertFalse(self.answer(good, "a")["isError"])
        self.configure_watch("acme/widget#12")
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertEqual(len(self.answers_in("lane-a")), 1)

    def test_busy_unwritable_or_bad_recipient_never_blocks_other_watch_deliveries(self):
        self.configure_watch("acme/widget#12")
        for case in ("busy", "unwritable", "surrogate", "torn"):
            with self.subTest(case=case):
                cid = self.ask("Choose for %s?" % case, "lane-b", "left,right")
                bad = "\ud800" if case == "surrogate" else "lane-a"
                self.set_row(cid, askers=[bad, "lane-c"])
                row = mesh.mark_decision(cid, "a: left", {"answerCaller": "decide"},
                                         answer_delivery=("DECISIONS", "checked after relay"))
                key = row["answerDelivery"]["key"]
                path = mesh._inbox_path("lane-a")
                busy = None
                if case == "busy":
                    busy = open(path, "a+b")
                    fcntl.flock(busy, fcntl.LOCK_EX)
                elif case == "unwritable":
                    if os.path.exists(path):
                        os.unlink(path)
                    os.mkdir(path)
                elif case == "torn":
                    with open(path, "ab") as stream:
                        stream.write(b'{"text":"\xff')
                try:
                    result = self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"], timeout=10)
                    self.assertIn('"recheck":', result.stdout)
                    delivery = self.rows()[cid]["answerDelivery"]
                    for lane in ("lane-b", "lane-c"):
                        current = [item for item in self.inbox(lane) if item["id"] == "decision-answer-" + key]
                        self.assertEqual([item["text"] for item in current],
                                         [f"[answer {cid}] (checked after relay) a: left"])
                        self.assertTrue(delivery["lanes"][lane]["inbox"])
                    self.assertEqual(delivery["lanes"][bad]["inbox"], case == "torn")
                    lines = [line for line in self.log_lines() if line.get("deliveryId") == key]
                    self.assertEqual([line.get("warning") for line in lines], ["checked after relay"])
                    self.assertNotIn("subjectCheck", lines[0])
                finally:
                    if busy:
                        busy.close()
                    if case == "unwritable":
                        os.rmdir(path)
                if case in ("busy", "unwritable"):
                    self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"], timeout=10)
                    self.assertTrue(self.rows()[cid]["answerDelivery"]["lanes"][bad]["inbox"])

    def test_watch_skips_a_busy_amendment_lock_and_recovers_other_calls(self):
        self.configure_watch("acme/widget#12")
        busy = self.ask("Choose first?", "lane-a", "left,right")
        healthy = self.ask("Choose second?", "lane-b", "left,right")
        for cid in (busy, healthy):
            mesh.mark_decision(cid, "a: left", answer_delivery=("DECISIONS", ""))

        with mesh.decision_delivery_lock(busy):
            self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"], timeout=10)
            self.assertEqual(self.answers_in("lane-a"), [])
            self.assertEqual(self.answers_in("lane-b"), [f"[answer {healthy}] a: left"])

        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"], timeout=10)
        self.assertEqual(self.answers_in("lane-a"), [f"[answer {busy}] a: left"])
        self.assertEqual(self.answers_in("lane-b"), [f"[answer {healthy}] a: left"])

    def test_damaged_asker_row_cannot_hide_the_healthy_calls(self):
        cid = self.pin_ask("lane-a")
        for i, bad in enumerate((["lane-a"], {"lane-a": True}), start=90):
            mesh._append_line(mesh._decisions_path(), json.dumps(
                {"id": f"Q{i}", "status": "open", "at": mesh.now(), "question": "Damaged", "from": bad}))
        out = self.run_ok([TD.FLEET, "decisions", "state", "--json"])
        self.assertIn("skipped malformed line", out.stderr)
        self.assertEqual({row["id"] for row in json.loads(out.stdout)["open"]}, {"Q1", "Q2", cid})

    def test_nonfinite_revision_cannot_stop_watch_recovering_a_healthy_answer(self):
        mesh._append_line(mesh._decisions_path(), json.dumps(dict(
            id="Q90", at=mesh.now(), status="answered", question="Damaged", answer="a", rev=float("inf"))))
        cid = self.pin_ask("lane-b")
        mesh.mark_decision(cid, "a: round icon", answer_delivery=("DECISIONS", ""))
        self.configure_watch("acme/widget#12")
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertEqual(self.answers_in("lane-b"), [f"[answer {cid}] a: round icon"])

    def test_torn_parent_does_not_hide_split_or_prevent_its_notice(self):
        cid = self.pin_ask("lane-a")
        self.assertEqual(self.pin_ask("lane-b"), cid)
        self.assert_crashed(self.crash("m.flush_decision_notices = lambda: os._exit(37)\n"
                                       + "m.t_decision_revise({'id': %r, 'question': 'Which icon fits the release demo?',"
                                       " 'why': 'release demo'})" % cid, lane="lane-a"))
        split = next(row["id"] for row in self.rows().values() if row.get("splitFrom") == cid)
        path = mesh._decisions_path()
        with open(path) as stream:
            lines = [line[:40] + "\n" if json.loads(line)["id"] == cid else line for line in stream]
        with open(path, "w") as stream:
            stream.writelines(lines)
        out = self.run_ok([TD.FLEET, "decisions", "state", "--json"])
        self.assertEqual({row["id"] for row in json.loads(out.stdout)["open"]}, {"Q1", "Q2", split})
        self.configure_watch("acme/widget#12")
        self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertTrue(any(f"[decision {split} split from {cid}]" in item["text"] for item in self.inbox("DECISIONS")))
        self.assertTrue(any(f"[decision {split} split from {cid}]" in item["text"] for item in self.inbox("lane-b")))

    def test_unwritable_first_inbox_does_not_stop_refresh_for_other_askers(self):
        cid = self.pin_ask("lane-a", options=["merge the change", "hold"])
        self.assertEqual(self.pin_ask("lane-b", options=["merge the change", "hold"]), cid)
        self.pr(HEAD2)
        os.mkdir(mesh._inbox_path("lane-a"))
        result = self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")
        self.assertTrue(result["isError"], result)
        self.assertIn("subject moved", self.text(result))
        self.assertTrue(any(item["text"].startswith(f"[refresh {cid}]") for item in self.inbox("lane-b")))
        self.assertEqual(self.answers_in("lane-b"), [])

    def test_checked_refresh_and_revision_clear_a_future_move_marker(self):
        for route in ("refresh", "revise"):
            with self.subTest(route=route):
                cid = self.pin_ask("lane-b", f"Which icon fits the {route} demo?", ["merge the change", "hold"])
                self.set_row(cid, subjectChangedAt="2099-01-01T00:00:00Z")
                if route == "refresh":
                    result = self.rpc("decision_refresh", "lane-b", id=cid)
                else:
                    result = self.rpc("decision_revise", "lane-b", id=cid, why="revise the demo",
                                      question="Which icon fits the final revise demo?")
                self.assertFalse(result["isError"], result)
                self.assertNotIn("subjectChangedAt", self.rows()[cid])
                self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=cid, answer="a")["isError"])

    def test_ask_succeeds_if_notice_recovery_throws_after_the_write(self):
        with patch.dict(os.environ, {"FLEET_NAME": "lane-a", "FLEET_ROLE": "worker"}), \
                patch.object(mesh, "flush_decision_notices", side_effect=OSError("transport unavailable")):
            output = mesh.t_decision_open({"question": "Which icon?", "options": ["round", "line"]})
        cid = output.split()[1]
        self.assertTrue(output.startswith("opened "))
        self.assertTrue(mesh.get_decision(cid)["pendingNotices"])
        mesh.flush_decision_notices()
        self.assertTrue(any(m["text"].startswith(f"[decision {cid} from lane-a")
                            for m in self.inbox("DECISIONS")))

    def test_watch_keeps_running_other_tasks_if_decision_recovery_throws(self):
        self.configure_watch("acme/widget#12")
        result = self.crash(
            "import fleet_watch as w\n"
            "def broken(): raise OSError('decision store unavailable')\n"
            "def loops(*a, **k): print('loops checked')\n"
            "def sweep(*a, **k): print('PR sweep checked')\n"
            "def held(*a, **k): print('held calls checked'); return []\n"
            "m.retry_pending_decision_deliveries=broken\n"
            "w.Engine._wake_pr_loops=loops\n"
            "w.Engine._pr_sweep=sweep\n"
            "w.release_held=held\n"
            "w.main(['run','--once','--force','--json'])")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for marker in ("loops checked", "PR sweep checked", "held calls checked"):
            self.assertIn(marker, result.stdout)

    def test_standalone_upkeep_runs_without_watch_configuration(self):
        config = os.path.join(mesh.state_dir(), "watch.json")
        self.assertFalse(os.path.exists(config))
        due = self.ask("Choose overdue icon?", "lane-a", "round,line")
        self.set_row(due, at=iso_ago(30))
        pinned = self.pin_ask("lane-a", "Choose pinned icon for the demo?")
        self.set_row(pinned, at=iso_ago(30))
        answered = self.ask("Choose current icon?", "lane-b", "round,line")
        mesh.mark_decision(answered, "a: round", answer_delivery=("DECISIONS", ""))
        events = os.path.join(mesh.state_dir(), "watch", "events.jsonl")
        result = self.run_ok([TD.FLEET, "decisions", "upkeep"])
        self.assertEqual(json.loads(result.stdout), {"stale": 0, "recheck": 1, "recheckRefreshed": 1})
        self.assertFalse(os.path.exists(config))
        self.assertFalse(os.path.exists(events))
        self.assertEqual(self.answers_in("lane-b"), [f"[answer {answered}] a: round"])
        self.assertTrue(mesh.get_decision(pinned).get("refreshedAt"))
        self.assertTrue(any(m["text"].startswith(f"RECHECK {due} ") for m in self.inbox("DECISIONS")))

    def test_upkeep_replays_a_recheck_after_an_interrupted_send(self):
        due = self.ask("Choose overdue icon?", "lane-a", "round,line")
        self.set_row(due, at=iso_ago(30))
        answered = self.ask("Choose current icon?", "lane-b", "round,line")
        mesh.mark_decision(answered, "a: round", answer_delivery=("DECISIONS", ""))
        result = self.crash("import fleet_watch as w\n"
                            "def broken(*a): raise OSError('interrupted before sending notices')\n"
                            "w._send = broken\nprint(w.run_call_upkeep())\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stale notice recovery failed: OSError", result.stdout)
        self.assertFalse(any(m["text"].startswith(f"RECHECK {due} ") for m in self.inbox("DECISIONS")))
        self.assertEqual(self.answers_in("lane-b"), [f"[answer {answered}] a: round"])
        for _ in range(2):
            self.run_ok([TD.FLEET, "decisions", "upkeep"])
        self.assertEqual(sum(m["text"].startswith(f"RECHECK {due} ") for m in self.inbox("DECISIONS")), 1)
        self.assertEqual(self.answers_in("lane-b"), [f"[answer {answered}] a: round"])

    @patch.object(mesh, "answer_fence", lambda **_: "decide")  # DECIDE answers: no #1045 ask, so no wake of its own
    def test_watch_wake_backoff_survives_each_pass_and_warns_once(self):
        cid = self.ask("Which icon?", "lane-a", "round,line")
        outcomes = [("stub", False, "failed"), ("stub", True, "deferred (busy)"),
                    RuntimeError("pane gone"), ("stub", False, "failed")]
        with patch.object(mesh.time, "time", return_value=10000) as clock, \
                patch.object(mesh, "wake", side_effect=outcomes) as wake, patch.object(mesh, "log", wraps=mesh.log) as log:
            self.assertFalse(self.answer(cid, "a")["isError"])
            for gap in (60, 300, 1800):
                same_count = wake.call_count
                clock.return_value += gap - 1
                mesh.retry_pending_decision_deliveries()
                self.assertEqual(wake.call_count, same_count)
                clock.return_value += 1
                mesh.retry_pending_decision_deliveries()
                self.assertEqual(wake.call_count, same_count + 1)
            clock.return_value += 86400
            mesh.retry_pending_decision_deliveries()
            mesh.retry_pending_decision_deliveries()
            self.assertEqual(wake.call_count, len(outcomes))
            self.assertEqual(sum("wake retries exhausted" in c.args[0] for c in log.call_args_list), 1)
        self.assertEqual(len(self.answers_in("lane-a")), 1)

    def test_watch_does_not_reopen_a_lane_that_already_read_its_answer(self):
        cid = self.ask("Which icon?", "lane-a", "round,line")
        with patch.object(mesh, "wake", return_value=("stub", True, "deferred (busy)")):
            self.assertFalse(self.answer(cid, "a")["isError"])
        mesh.read_inbox("lane-a")
        self.roster["lane-a"]["status"] = "parked"
        self.write_roster()
        with patch.object(mesh.time, "time", return_value=time.time() + 7200), \
                patch.object(mesh, "reopen_or_heal") as reopen:
            for _ in range(3):
                mesh.retry_pending_decision_deliveries()
        reopen.assert_not_called()
        self.assertTrue(self.rows()[cid]["answerDelivery"]["lanes"]["lane-a"]["wake"])
        self.assertEqual(len(self.answers_in("lane-a")), 1)

    @patch.object(mesh, "answer_fence", lambda **_: "decide")  # DECIDE answers: no #1045 ask, so no wake of its own
    def test_watch_finishes_skipped_missing_and_night_wakes(self):
        for case, lane in (("skipped", "lane-a"), ("missing", "lane-b"), ("night", "lane-c")):
            with self.subTest(case=case):
                cid = self.ask(f"Which icon for the {case} fixture?", lane, "round,line")
                if case == "missing":
                    self.roster.pop(lane)
                if case == "night":
                    self.roster[lane].update(status="parked", nightParked=True)
                    with open(os.path.join(self.state, "night.json"), "w") as f:
                        json.dump({"on": True}, f)
                self.write_roster()
                with patch.object(mesh, "wake", return_value=("stub", True, "skipped (nothing unread)")) as wake, \
                        patch.object(mesh, "reopen_or_heal") as reopen:
                    self.assertFalse(self.answer(cid, "a")["isError"])
                    for _ in range(3):
                        mesh.retry_pending_decision_deliveries()
                    self.assertEqual(wake.call_count, 1 if case == "skipped" else 0)
                    reopen.assert_not_called()
                step = self.rows()[cid]["answerDelivery"]["lanes"][lane]
                self.assertTrue(step.get("wake") or step.get("wakeStopped"))
                self.assertEqual(step.get("wakeAttempts", 0), 0)
                self.assertEqual(len(self.answers_in(lane)), 1)

    def test_watch_reads_log_once_for_missing_logs_then_skips_finished_rows(self):
        for i in range(15):
            cid = mesh.append_decision(dict(at=mesh.now(), question=f"Icon {i}?", status="open",
                                            **{"from": "lane-a"}), join=True)["id"]
            mesh.deliver("DECISIONS", "lane-a", f"[answer {cid}] round", record_only=True)
            mesh.mark_decision(cid, "round", {"answerCaller": "decide"}, answer_delivery=("DECISIONS", ""),
                               desk_relay=True)
        with patch.object(mesh, "_with_decisions", wraps=mesh._with_decisions) as writes, \
                patch.object(mesh, "_read_decision_rows", wraps=mesh._read_decision_rows) as read_rows:
            def log_scans():
                return sum(call.kwargs.get("require_id") is False for call in read_rows.call_args_list)
            mesh.retry_pending_decision_deliveries()
            self.assertEqual(log_scans(), 1)
            self.assertLessEqual(writes.call_count, 2)  # one fewer when the calls are kept from an earlier read (#1184)
            writes.reset_mock()
            read_rows.reset_mock()
            mesh.retry_pending_decision_deliveries()
            self.assertEqual(log_scans(), 0)
            self.assertLessEqual(writes.call_count, 1)
        self.assertEqual(len(self.log_lines()), 15)

    def test_comment_on_pr_in_claims_only_does_not_stale(self):
        cid = self.pin_ask("lane-b")
        row = self.rows()[cid]
        row.pop("subject")
        row["claims"] = [{"id": "c1", "refs": ["acme/widget#12"]}]
        event = {"eid": "test:comment", "type": "pr.comment", "ref": "acme/widget#12", "at": mesh.now()}
        self.assertEqual(stale.match([row], [event]), [])
        self.assertEqual(len(stale.match([row], [dict(event, type="pr.pushed")])), 1)

    def test_seeded_answer_delivery_state_machine(self):
        rng = random.Random(458_002)
        deadline = time.monotonic() + 90  # a hang guard: a busy machine takes 20 s
        current = {}
        expected = {}
        wakes = []
        exercised = set()
        lanes = ("lane-a", "lane-b", "lane-c")
        options = ["round", "line"]

        def open_call(lane):
            return mesh.append_decision({
                "question": "Which shape for acme/widget#12?", "status": "open", "at": mesh.now(), "from": lane,
                "options": options, "claims": [{"id": "c1", "refs": ["acme/widget#12"]}],
            }, join=True)["id"]

        def record_wake(sender, lane, text, entry, *_):
            if text.startswith("[answer "):
                wakes.append((lane, TD.without_note(text)))
            return "stub", True, "ok"

        first = open_call("lane-a")
        self.assertEqual(open_call("lane-b"), first)
        current[first] = {"askers": {"lane-a", "lane-b"}, "answer": None}
        with patch.object(mesh, "wake", side_effect=record_wake):
            for step in range(44):
                self.assertLess(time.monotonic(), deadline, "seed 458002 exceeded its time limit")
                cid = rng.choice(sorted(current))
                model = current[cid]
                if model["answer"]:
                    verb = rng.choice(("retry", "retry", "reopen"))
                else:
                    verb = rng.choice(("answer", "kill", "revise", "retry"))
                exercised.add(verb)
                if verb == "retry":
                    mesh.retry_decision_delivery(cid, retry_wakes=True)
                elif verb == "reopen":
                    mesh.retry_decision_delivery(cid, retry_wakes=True)
                    mesh.update_decision(cid, lambda row: row.update(status="open", answer=None, answeredAt=None))
                    model["answer"] = None
                elif verb == "revise":
                    actor = rng.choice(sorted(model["askers"]))
                    old_ids = set(self.rows())

                    def revise(row):
                        rev = mesh._revisions().current_rev(row) + 1
                        row.update(rev=rev, options=["round", f"square {step}"], refreshedAt=mesh.now())
                        row["revisions"] = (row.get("revisions") or []) + [{"rev": rev, "by": actor, "at": mesh.now()}]

                    mesh.update_decision(cid, revise)
                    other = model["askers"] - {actor}
                    if other:
                        exercised.add("split")
                        (split,) = set(self.rows()) - old_ids
                        current[split] = {"askers": other, "answer": None}
                        model["askers"] = {actor}
                    else:
                        self.assertEqual(set(self.rows()), old_ids)
                else:
                    answer = f"shape choice {step}"
                    if verb == "kill":
                        self.assert_crashed(self.crash("m.wake=lambda *a: os._exit(37)\n"
                                                      + self.mesh_answer_script(cid, answer)))
                    else:
                        self.assertFalse(self.answer(cid, answer)["isError"])
                    model["answer"] = answer
                    expected[f"[answer {cid}] {answer}"] = model["askers"].copy()
            for cid in sorted(current):
                mesh.retry_decision_delivery(cid, retry_wakes=True)

        self.assertEqual(exercised, {"retry", "reopen", "revise", "split", "answer", "kill"})
        for lane in lanes:
            want = [text for text, askers in expected.items() if lane in askers]
            self.assertCountEqual(self.answers_in(lane), want)
            for text in want:
                self.assertIn((lane, text), wakes)
        self.assertTrue(all(lane in expected[text] for lane, text in wakes))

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
        self.assertIn("changed facts", self.text(refused))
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
