#!/usr/bin/env python3
"""Exercise fleet table through the real CLI and background watcher on a private socket."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lane_env import run_as_person

run_as_person()  # issue #1034: these tests answer as the human or DECIDE, so no lane may be above them
from no_host_tick import no_host_tick
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners

ROOT = Path(__file__).resolve().parents[1]


def stamp(seconds=0):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).isoformat()


class TableTest(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tbl-test.*"))  # #913: what an earlier killed run left
        temp = tempfile.TemporaryDirectory(prefix="tbl-test.")
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.socket = "table-test-" + uuid.uuid4().hex
        self.addCleanup(kill_own_tmux, self.socket)
        guard_own_tmux(self.socket, None, [temp.name])  # #913: TERM, HUP, INT or an exit past the cleanups stops both
        self.env = no_host_tick(dict(os.environ), temp.name)
        for key in ("FLEET_NAME", "FLEET_ROLE", "FLEET_SIDE_ID", "FLEET_DESK_GOAL", "FLEET_DECIDE",
                    "FLEET_ROUTE", "TMUX", "TMUX_PANE"):
            self.env.pop(key, None)
        self.env.update(FLEET_STATE=temp.name, FLEET_TMUX_SOCKET=self.socket, FLEET_TMUX_SESSION="table-test",
                        FLEET_ACCOUNT_DIALOG_POLL="0.15", FLEET_MESH_PY=str(ROOT / "lib/fleet_mesh.py"),
                        FLEET_GOAL_BIN=str(ROOT / "bin/fleet-goal"))

    def run_cmd(self, cmd, expected=0, data=None, **env):
        p = subprocess.run(cmd, env=dict(self.env, **env), input=data, capture_output=True, text=True, timeout=12)
        self.assertEqual(p.returncode, expected, p.stdout + p.stderr)
        return p.stdout

    def fleet(self, *args, **kw):
        return self.run_cmd([str(ROOT / "bin/fleet"), *args], **kw)

    def decision(self, *args, **kw):
        return self.run_cmd([sys.executable, str(ROOT / "lib/fleet_mesh.py"), "decision", *args], **kw)

    def items(self):
        return json.loads(self.fleet("table", "ls", "--json"))

    def inbox(self, owner):
        path = self.state / "inbox" / (owner + ".jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def poll(self, condition, limit=8):
        deadline = time.monotonic() + limit
        value = condition()
        while not value and time.monotonic() < deadline:
            time.sleep(.05)
            value = condition()
        self.assertTrue(value, "timed out waiting for condition")
        return value

    def stub_codex(self):
        stub = self.state / "bin"
        stub.mkdir()
        exe = stub / "codex"
        exe.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$FLEET_STATE/queue.log"\n')
        exe.chmod(0o700)
        self.env["PATH"] = str(stub) + os.pathsep + self.env["PATH"]
        return self.state / "queue.log"

    def test_call_survives_downtime_with_options_and_note(self):
        self.fleet("table", "--help")
        options = ["(a) Keep", "(b) Change"]
        cid = self.decision("append", data=json.dumps({
            "from": "example-lane", "question": "Which example?", "options": options,
        })).strip()
        self.assertIn(cid, self.fleet("decisions", "ll"))
        self.fleet("decisions", "snooze", cid, "30")  # issue #859: a snooze tables the call until its time
        self.assertEqual(json.loads(self.fleet("decisions", "state", "--json"))["snoozed"], 1)
        self.assertEqual(self.items()[0]["reason"], "Snoozed in DECIDE")
        self.fleet("table", "resume", cid)
        resumed = self.inbox("DECIDE")  # the resume is a return: one notice, before the table below
        self.assertEqual([m["text"].splitlines()[-1] for m in resumed], ["Reason: Snoozed in DECIDE"])
        until = stamp(15)
        self.fleet("table", "call", cid, "--until", until, "--reason", "Waiting on a quota",
                   "--note", "Keep the two options", "--next", "Review both options")
        self.assertNotIn(cid, self.fleet("decisions", "ll"))
        self.assertEqual(self.items()[0]["reason"], "Waiting on a quota")
        self.fleet("decisions", "pick", cid, "a", expected=3)
        self.decision("mark", cid, "Keep", expected=1)
        kill_own_tmux(self.socket)
        self.poll(lambda: stamp() >= until, limit=18)
        self.assertEqual(self.items()[0]["status"], "ready")
        self.assertEqual(self.inbox("DECIDE"), resumed)
        self.fleet("account-dialog", "ensure")
        notice = self.poll(lambda: self.inbox("DECIDE")[len(resumed):])
        self.assertEqual(len(notice), 1)
        self.assertIn("Keep the two options", notice[0]["text"])
        self.assertIn("Keep the two options", self.fleet("decisions", "ll", "--width", "120"))
        row = json.loads(self.decision("get", cid))
        self.assertEqual((row["status"], row["options"], row["answer"]), ("open", options, None))
        self.assertEqual(self.items(), [])
        self.fleet("account-dialog", "run", "--once")
        self.assertEqual(self.inbox("DECIDE"), resumed + notice)
        self.assertFalse((self.state / "decisions-log.jsonl").exists())
        self.assertEqual(json.loads(self.fleet("decisions", "state", "--json"))["openCount"], 1)
        self.fleet("decisions", "snooze", cid, "30")
        self.assertEqual(json.loads(self.fleet("decisions", "state", "--json"))["snoozed"], 1)
        self.assertEqual([i["reason"] for i in self.items()], ["Snoozed in DECIDE"])

    def test_notes_on_tabled_items_are_kept_and_change_nothing_else(self):
        """Issue #1072."""
        goal_file = self.state / "desk.json"
        self.env["FLEET_DESK_GOAL"] = str(goal_file)
        self.run_cmd([str(ROOT / "bin/fleet-goal"), "new", str(goal_file), "--goal", "Review examples"])
        cid = self.decision("append", data=json.dumps({
            "from": "example-lane", "question": "Which widget colour?", "options": ["(a) Blue", "(b) Green"],
        })).strip()
        self.fleet("table", "call", cid, "--until", stamp(60), "--reason", "Ask later", "--note", "First thought")
        work = self.fleet("table", "work", "Paint the widget", "--until", stamp(60), "--owner", "example-lane",
                          "--reason", "Paint is drying", "--next", "Add a second coat").split()[0]
        inboxes = sorted(os.listdir(self.state / "inbox")) if (self.state / "inbox").exists() else []
        before = {i["id"]: (i["trigger"], i["token"]) for i in self.items()}

        decide = {"FLEET_NAME": "DECIDE", "FLEET_ROLE": "decide"}
        lane = {"FLEET_NAME": "example-lane", "FLEET_ROLE": "worker"}
        other = {"FLEET_NAME": "other-lane", "FLEET_ROLE": "worker"}
        self.fleet("table", "note", cid, "Blue is in stock", **decide)
        self.fleet("table", "note", cid, "Green\nis  cheaper")
        self.fleet("table", "note", work, "First coat is on", **lane)
        self.fleet("table", "note", work, "Primer ran out")
        self.fleet("table", "note", cid, "not mine", expected=4, **lane)
        self.fleet("table", "note", work, "not mine", expected=4, **other)
        self.fleet("table", "note", cid, "  ", expected=1)

        kept = {i["id"]: i for i in self.items()}
        self.assertEqual({i: (row["trigger"], row["token"]) for i, row in kept.items()}, before)
        self.assertEqual([(n["by"], n["text"]) for n in kept[cid]["notes"]],
                         [("DECIDE", "Blue is in stock"), ("human", "Green is cheaper")])
        self.assertEqual([(n["by"], n["text"]) for n in kept[work]["notes"]],
                         [("example-lane", "First coat is on"), ("human", "Primer ran out")])
        self.assertEqual(kept[cid]["note"], "First thought")
        listing = self.fleet("table", "ls")
        for text in ("by DECIDE: Blue is in stock", "by human: Green is cheaper", "by example-lane: First coat is on",
                     "by human: Primer ran out"):
            self.assertIn(text, listing)
        self.assertIn(kept[cid]["notes"][0]["at"], listing)

        # nobody was told, and nothing was answered
        self.assertEqual(sorted(os.listdir(self.state / "inbox")) if (self.state / "inbox").exists() else [], inboxes)
        row = json.loads(self.decision("get", cid))
        self.assertEqual((row["status"], row.get("answer")), ("tabled", None))
        self.assertFalse((self.state / "decisions-log.jsonl").exists())
        self.fleet("decisions", "pick", cid, "a", expected=3)

        # table call --note on a tabled call names the new command, with or without the other flags
        for extra in ((), ("--until", stamp(60), "--reason", "Again")):
            p = subprocess.run([str(ROOT / "bin/fleet"), "table", "call", cid, "--note", "more", *extra],
                               env=self.env, capture_output=True, text=True, timeout=12)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn('fleet table note %s "text"' % cid, p.stderr)
        self.assertEqual(len(self.items()[0]["notes"]), 2)
        # a lane may add none, so it gets the usual refusal and no hint
        self.fleet("table", "call", cid, "--note", "more", "--until", stamp(60), "--reason", "Again", expected=4,
                   **lane)
        self.fleet("table", "call", "Q999", "--note", "x", expected=2)  # still needs a time or an event

        self.fleet("table", "resume", cid, work)
        returned = {m["to"]: m["text"] for name in ("DECIDE", "example-lane") for m in self.inbox(name)
                    if m["from"] == "table"}
        self.assertIn("by DECIDE: Blue is in stock", returned["DECIDE"])
        self.assertIn("by human: Green is cheaper", returned["DECIDE"])
        self.assertIn("by example-lane: First coat is on", returned["example-lane"])
        self.assertIn("by human: Primer ran out", returned["example-lane"])
        page = json.loads(self.fleet("decisions", "state", "--json"))
        self.assertIn("Blue is in stock", json.dumps(page))  # what the web card draws from
        self.assertIn("table.notes", (ROOT / "lib/decisions-ui.html").read_text())
        for card in (self.fleet("decisions", "ll", "--width", "120"), self.fleet("decisions", "queue")):
            self.assertIn("by DECIDE: Blue is in stock", card)
            self.assertIn("by human: Green is cheaper", card)

        for item_id, why in ((cid, "already back"), (work, "already back"), ("Q999", "no tabled call"),
                             ("T" + "0" * 32, "no tabled work"), ("nonsense", "use a Q or T id")):
            p = subprocess.run([str(ROOT / "bin/fleet"), "table", "note", item_id, "late"],
                               env=self.env, capture_output=True, text=True, timeout=12)
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn(why, p.stderr)

        # tabled again, the earlier notes stay with the call
        self.fleet("table", "call", cid, "--until", stamp(60), "--reason", "Once more")
        self.assertEqual(len(self.items()[0]["notes"]), 2)
        self.fleet("table", "resume", cid)
        self.fleet("decisions", "pick", cid, "a")
        p = subprocess.run([str(ROOT / "bin/fleet"), "table", "note", cid, "late"], env=self.env,
                           capture_output=True, text=True, timeout=12)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("already answered", p.stderr)

        dropped = self.decision("append", data=json.dumps({"from": "example-lane", "question": "Still needed?"})).strip()
        self.fleet("table", "call", dropped, "--until", stamp(60), "--reason", "Later")
        self.fleet("table", "drop", dropped)
        p = subprocess.run([str(ROOT / "bin/fleet"), "table", "note", dropped, "late"], env=self.env,
                           capture_output=True, text=True, timeout=12)
        self.assertIn("was dropped", p.stderr)

    def test_a_half_written_note_stops_no_return(self):
        """Issue #1072."""
        item = self.fleet("table", "work", "Paint the widget", "--until", stamp(60), "--owner", "example-lane",
                          "--reason", "Paint is drying", "--next", "Add a second coat").split()[0]
        path = self.state / "table" / (item + ".json")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), notes=[{"text": "no time"}, "odd"])))
        self.fleet("table", "ls")
        self.fleet("table", "resume", item)
        self.assertIn("Note ? by ?: no time", self.inbox("example-lane")[0]["text"])

    def test_a_damaged_note_does_not_stop_the_call_list(self):
        """Issue #1072."""
        cid = self.decision("append", data=json.dumps({"from": "example-lane", "question": "Which widget?"})).strip()
        other = self.decision("append", data=json.dumps({"from": "example-lane", "question": "Which gadget?"})).strip()
        self.fleet("table", "call", cid, "--until", stamp(60), "--reason", "Out of stock")
        self.fleet("table", "note", cid, "Blue is due")
        self.fleet("table", "resume", cid)
        path = self.state / "decisions.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        row = [r for r in rows if r["id"] == cid][-1]
        row["table"]["notes"] = [{"at": "bad \ud800 time", "by": "odd \ud800", "text": "x \ud800 y"}]
        path.write_text(path.read_text() + json.dumps(row) + "\n")
        listed = self.fleet("decisions", "ll", "--width", "120")
        self.assertIn(other, listed)
        self.assertIn("x \ufffd y", listed)

    def test_many_notes_leave_the_question_on_the_queue_card(self):
        """Issue #1072."""
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        import fleet_decide_queue

        row = {"id": "Q1", "question": "Which day?", "status": "open", "table": {
            "state": "returned", "notes": [{"at": "t", "by": "human", "text": "note %d" % n} for n in range(20)]}}
        card = {"id": "Q1", "question": row["question"], "options": [], "sourceTag": ""}
        for budget in range(3, 17):
            lines = fleet_decide_queue.render(card, row, 80, budget)[0]
            self.assertIn("  Which day?", lines, budget)
            self.assertLessEqual(len(lines), budget)
        options = [{"letter": x, "text": "Colour " + x, "tradeoff": None, "rec": False} for x in "abcd"]
        for budget in range(3, 12):
            lines = fleet_decide_queue.render(dict(card, options=options), row, 80, budget)[0]
            self.assertIn("notes", "\n".join(lines).lower(), budget)
            self.assertLessEqual(len(lines), budget)

    def test_work_waits_for_known_reset_and_returns_to_parked_owner(self):
        queue = self.stub_codex()
        (self.state / "roster.json").write_text(json.dumps({
            "example-lane": {"status": "parked", "cli": "codex"},
            "ROUTE": {"status": "live", "cli": "codex", "session_id": "route-session"},
        }))
        self.fleet("table", "work", "Check the examples", "--owner", "example-lane",
                   "--event", "account-reset:examples", "--reason", "Waiting on quota",
                   "--note", "Draft saved", "--next", "Compare the examples", "--file", "examples.md")
        item, = self.items()
        self.assertEqual(item["status"], "unknown")
        self.fleet("table", "reset", "examples", "--at", stamp(-1), expected=4,
                   FLEET_ROLE="worker", FLEET_NAME="example-lane")
        self.fleet("table", "reset", "examples", "--at", stamp(-1))
        notice, = self.poll(lambda: self.inbox("example-lane"))
        for part in ("Check the examples", "Draft saved", "Compare the examples", "examples.md"):
            self.assertIn(part, notice["text"])
        self.assertEqual(json.loads((self.state / "roster.json").read_text())["example-lane"]["status"], "parked")
        self.poll(lambda: self.items() == [])
        route_notice, = self.inbox("ROUTE")
        for part in (item["id"], "Check the examples", "example-lane", "owner is parked: reopen it"):
            self.assertIn(part, route_notice["text"])
        self.poll(lambda: queue.exists() and "queue --thread route-session" in queue.read_text())

        # Replay the durable state left by a crash after the two appends and before work is marked returned.
        kill_own_tmux(self.socket)
        row_path = self.state / "table" / (item["id"] + ".json")
        row = json.loads(row_path.read_text())
        self.assertEqual(row["state"], "returned")
        row.update(state="tabled")
        row_path.write_text(json.dumps(row))
        self.fleet("account-dialog", "ensure")
        self.poll(lambda: self.items() == [])
        self.assertEqual(self.inbox("example-lane"), [notice])
        self.assertEqual(self.inbox("ROUTE"), [route_notice])
        self.fleet("table", "work", "Next quota cycle", "--owner", "example-lane",
                   "--event", "account-reset:examples", "--reason", "Waiting on quota", "--next", "Check again")
        self.assertEqual(self.items()[0]["status"], "unknown")

    def test_call_answer_event_and_manual_actions(self):
        def call(question):
            return self.decision("append", data=json.dumps({"from": "example-lane", "question": question,
                                                           "options": ["(a) Keep", "(b) Change"]})).strip()

        source = call("Has the check finished?")
        target = call("Which plan should we use?")
        args = ("table", "call", target, "--event", "call-answered:" + source, "--reason", "Wait for the check")
        self.fleet(*args, expected=4, FLEET_ROLE="worker", FLEET_NAME="example-lane")
        self.fleet(*args)
        self.assertEqual(self.items()[0]["status"], "waiting")
        self.fleet("decisions", "pick", source, "a")
        self.poll(lambda: self.inbox("DECIDE"))
        self.poll(lambda: self.items() == [])
        self.assertIn(target, self.fleet("decisions", "ll"))

        dropped = call("Do we still need this?")
        self.fleet("table", "call", dropped, "--until", stamp(60), "--reason", "Decide later")
        self.fleet("table", "drop", dropped)
        self.fleet("decisions", "pick", dropped, "a", expected=3)
        self.assertNotIn(dropped, self.fleet("decisions", "ll"))
        self.assertEqual(self.items(), [])

        item = self.fleet("table", "work", "Read the draft", "--until", stamp(60), "--owner", "example-lane",
                          "--reason", "Do it later", "--next", "Open the draft").split()[0]
        self.fleet("table", "resume", item, expected=4, FLEET_ROLE="worker", FLEET_NAME="other-lane")
        self.fleet("table", "resume", item, FLEET_ROLE="worker", FLEET_NAME="example-lane")
        self.fleet("table", "resume", item, expected=1)
        returned = [row for row in self.inbox("example-lane") if row["from"] == "table"]
        self.assertEqual(len(returned), 1)
        self.assertIn("Open the draft", returned[0]["text"])

    def test_only_unavailable_work_owners_notify_route(self):
        queue = self.stub_codex()
        (self.state / "roster.json").write_text(json.dumps({
            "live-lane": {"status": "live", "cli": "codex", "session_id": "live-session"},
            "stopped-lane": {"status": "live", "cli": "codex", "transport": "acp", "name": "stopped-lane"},
            "held-desk": {"status": "live", "cli": "codex", "session_id": "held-session"},
            "ROUTE": {"status": "live", "cli": "codex", "session_id": "route-session"},
        }))
        (self.state / "desks-off.json").write_text(json.dumps({"HELD-DESK": {"why": "on hold"}}))
        for owner, unavailable in (("live-lane", None), ("stopped-lane", "owner is stopped"),
                                   ("held-desk", "owner is held"), ("absent-lane", "no longer on the roster")):
            before = len(self.inbox("ROUTE"))
            self.fleet("table", "work", "Read the draft", "--until", stamp(-1), "--owner", owner,
                       "--reason", "Deferred", "--next", "Open the draft")
            self.poll(lambda: self.inbox(owner))
            self.poll(lambda: self.items() == [])
            notes = self.inbox("ROUTE")
            self.assertEqual(len(notes), before + bool(unavailable))
            if unavailable:
                self.assertIn(unavailable, notes[-1]["text"])
        self.poll(lambda: queue.exists() and len(queue.read_text().splitlines()) == 4)
        wakes = queue.read_text().splitlines()
        self.assertIn("queue --thread live-session", wakes[0])
        self.assertTrue(all("queue --thread route-session" in wake for wake in wakes[1:]))

    def test_goal_and_issue_evidence_fail_closed(self):
        goal_file = self.state / "example-goal.json"
        (self.state / "roster.json").write_text(json.dumps({
            "example-lane": {"status": "parked", "goalFile": str(goal_file)},
        }))
        gh = self.state / "gh"
        gh.write_text("#!/bin/sh\n[ \"$*\" = 'issue view 42 -R demo/examples --json state' ] || exit 8\n"
                      "cat \"$FLEET_STATE/issue.json\"\n")
        gh.chmod(0o700)
        self.env["FLEET_GH_BIN"] = str(gh)
        for title, event in (("Goal follow-up", "goal-done:example-lane"),
                             ("Issue follow-up", "issue-closed:demo/examples#42")):
            self.fleet("table", "work", title, "--event", event, "--reason", "Wait for evidence",
                       "--next", "Follow up")
        self.assertEqual([i["status"] for i in self.items()], ["unknown", "unknown"])
        self.assertFalse(self.inbox("ROUTE"))
        kill_own_tmux(self.socket)
        goal = {"phases": [{"id": "P1"}], "gates": {"G1": "proof"}, "done": [{"phase": "P1"}], "openCalls": []}
        goal_file.write_text(json.dumps(goal))
        (self.state / "issue.json").write_text('{"state": "OPEN"}')
        self.assertEqual([i["status"] for i in self.items()], ["waiting", "waiting"])
        goal["done"].append({"gate": "G1"})
        goal_file.write_text(json.dumps(goal))
        (self.state / "issue.json").write_text('{"state": "CLOSED"}')
        self.fleet("account-dialog", "ensure")
        self.poll(lambda: len(self.inbox("ROUTE")) == 2)
        self.assertEqual(self.items(), [])

    def test_table_restores_legacy_desk_call_under_its_id(self):
        goal_file = self.state / "desk.json"
        self.env["FLEET_DESK_GOAL"] = str(goal_file)
        self.run_cmd([str(ROOT / "bin/fleet-goal"), "new", str(goal_file), "--goal", "Review examples"])
        cid = self.fleet("decisions", "desk", "add", "-", "example-lane", "Which layout should we keep?").strip()
        store = self.state / "decisions.jsonl"
        store.unlink()

        self.decision("append", data=json.dumps({"id": cid, "question": "A different call"}), expected=1)
        table = ("table", "call", cid, "--until", stamp(60), "--reason", "Wait for evidence")
        damaged = ('{"id":"%s","question":' % cid).encode("utf-8")
        store.write_bytes(damaged)
        self.fleet(*table, expected=1)
        self.assertEqual(store.read_bytes(), damaged)
        store.unlink()

        self.fleet(*table)
        saved = json.loads(self.decision("get", cid))
        self.assertEqual((saved["id"], saved["status"], saved["question"], saved["from"]),
                         (cid, "tabled", "Which layout should we keep?", "example-lane"))
        self.assertEqual([item["id"] for item in self.items()], [cid])

    def test_desk_mirror_cannot_answer_a_tabled_call(self):
        goal_file = self.state / "desk.json"
        self.env["FLEET_DESK_GOAL"] = str(goal_file)
        self.run_cmd([str(ROOT / "bin/fleet-goal"), "new", str(goal_file), "--goal", "Review examples"])
        cid = self.fleet("decisions", "desk", "add", "-", "example-lane", "Can we proceed?").strip()
        self.assertIn(cid, self.fleet("decisions", "desk", "open"))
        self.fleet("table", "call", cid, "--until", stamp(60), "--reason", "Wait for evidence")
        self.assertNotIn(cid, self.fleet("decisions", "desk", "open"))
        self.fleet("decisions", "desk", "answer", cid, "yes", expected=3)
        self.assertFalse((self.state / "decisions-log.jsonl").exists())
        self.fleet("table", "resume", cid)
        self.assertIn(cid, self.fleet("decisions", "desk", "open"))
        self.fleet("decisions", "desk", "answer", cid, "yes")
        self.assertEqual(json.loads(self.decision("get", cid))["answer"], "yes")


if __name__ == "__main__":
    unittest.main()
