"""Call upkeep through fleet commands and the installed mesh protocol, using isolated state."""
import datetime
import json
import os
import re
import unittest
from concurrent.futures import ThreadPoolExecutor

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

    def test_restart_retains_the_first_number_and_relays_to_each_asker(self):
        question = "Which icon fits the demo?"
        old = self.ask(question, "lane-a", "round icon,line icon")
        same = self.ask(question, "lane-b", "round icon,line icon")
        self.assertEqual(same, old)
        self.assertEqual(self.ask(question, "lane-b", "round icon,line icon"), old)
        control = self.ask(question, "lane-c", "round icon,solid icon")
        self.assertNotEqual(control, old)
        self.assertEqual(self.read_upkeep(old)["askerCount"], 2)
        self.assertEqual(self.read_upkeep(control)["askerCount"], 1)
        self.assertEqual(self.rows()[old]["from"], "lane-a")
        self.assertEqual(self.rows()[old]["askers"], ["lane-a", "lane-b"])
        self.assertFalse(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertTrue(self.rpc("decision_answer", "DECISIONS", id=old, answer="a")["isError"])
        self.assertEqual(self.answers_in("lane-a"), [f"[answer {old}] a: round icon"])
        self.assertEqual(self.answers_in("lane-b"), self.answers_in("lane-a"))
        self.assertEqual(self.answers_in("lane-c"), [])
        self.assertEqual([row["relayedTo"] for row in self.log_lines() if row["id"] == old],
                         [["lane-a", "lane-b"]])
        self.assertEqual(self.read_upkeep(old)["state"], "closed")

    def test_simultaneous_opens_share_a_row(self):
        def submit(lane):
            return self.ask("What color for the sample?", lane, "red,blue")

        names = ["lane-a", "lane-b", "lane-c"]
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            ids = set(pool.map(submit, names))
        self.assertEqual(len(ids), 1)
        self.assertCountEqual(self.read_upkeep(ids.pop())["askers"], names)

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
        refused = self.fleet("pick", cid, "a")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("subject moved", refused.stderr + refused.stdout)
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
        events = os.path.join(self.tmp, "events.jsonl")
        with open(events, "w") as f:
            f.write(json.dumps({"type": "pr.merged", "ref": "example/widget#6", "at": iso_ago(.5)}) + "\n")
        with open(os.path.join(self.state, "watch.json"), "w") as f:
            json.dump({"sources": [{"name": "demo", "kind": "command", "argv": ["cat", events]}],
                       "filters": [{"kind": "fyi", "when": {"any": True}}]}, f)
        watch = self.run_ok([TD.FLEET, "watch", "run", "--once", "--force", "--json"])
        self.assertEqual(json.loads(watch.stdout.splitlines()[-1])["stale"], 1)
        self.assertEqual(self.read_upkeep(cid)["reasons"], ["facts-changed"])
        self.assertEqual(self.read_upkeep(control)["state"], "fresh")
        refused = self.fleet("pick", cid, "a")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("tracked facts changed", refused.stderr + refused.stdout)
        self.assertEqual(self.answers_in("lane-a"), [])
        self.assertEqual(self.answers_in("lane-b"), [])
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


if __name__ == "__main__":
    unittest.main()
