#!/usr/bin/env python3
"""Unsent drafts (issue #492): damage, faults that clear, and one bad item never stops the others.

Everything runs through bin/fleet with scratch state, a fake chat adapter and a fake copy command. Each claim has a control
that must differ. usage: test_outbox_living_faults.py [unittest args]
"""
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import FLEET, HANG, HERE, HOUR, LivingBase  # noqa: E402


class Living(LivingBase):
    # ---- damage, faults that clear, fleet tick

    def test_a_damaged_row_is_set_aside_and_the_others_go_on(self):
        self.ready("good")
        self.ready("bad", thread="t-2", chat="Sam")
        d = self.ledger()
        d["bad"]["state"] = ["?"]
        d["worse"] = "not a row"
        (self.odir / "ledger.json").write_text(json.dumps(d))
        for _ in range(3):
            self.tick()
        told = self.inbox("ROUTE", "damage")
        self.assertEqual(len(told), 1)
        self.assertTrue("draft bad" in told[0] and "draft worse" in told[0])
        self.assertIn("damaged", self.add("bad", "again", rc=1))
        self.assertIn("damaged", self.send("bad", rc=1))
        self.approve("good")
        self.send("good")
        self.assertEqual([x["id"] for x in self.sent()], ["good"])
        self.assertEqual((self.ledger()["bad"], self.ledger()["worse"]), (d["bad"], "not a row"))
        d["extra"] = 5
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.tick()
        self.assertEqual(len(self.inbox("ROUTE", "damage")), 2)  # control: new damage is told
        (self.odir / "ledger.json").write_text("{torn")
        self.tick()
        self.tick()
        self.assertEqual(len(self.inbox("ROUTE", "damage")), 3)

    def test_ll_shows_and_counts_a_damaged_row(self):
        self.add("good", "one")
        self.assertNotIn("damaged", self.fleet("ll"))
        d = dict(self.ledger(), bad="not a row")
        (self.odir / "ledger.json").write_text(json.dumps(d))
        out = self.fleet("ll")
        self.assertIn("1 unsent", out)
        self.assertRegex(out, r"(?m)^bad .* damaged")
        self.assertIn("1 damaged", out)
        self.assertEqual({m["id"]: m["state"] for m in json.loads(self.fleet("ll", "--json"))},
                         {"good": "drafted", "bad": "damaged"})

    def test_damaged_reminder_state_is_rebuilt(self):
        t = int(time.time())
        self.old("d1", t)
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        path = self.odir / "living.json"
        good = json.loads(path.read_text())
        rec = good["drafts"]["d1"]
        line = {"to": "DECIDE", "text": "x", "apply": {}}

        def drafts(**change):
            return dict(good, drafts={"d1": dict(rec, **change)})

        bad = {"asked": drafts(asked="x"), "asked-value": drafts(asked={"w": "x"}), "nan": drafts(next=float("nan")),
               "bool": drafts(count=True), "told": dict(good, told=[]), "told-value": dict(good, told={"ledger": 5}),
               "question": dict(good, questions={"a": {"id": "d1", "first": 1, "asked": "x"}}),
               "to": dict(good, out={"k": dict(line, to="../../x")}),
               "remind": dict(good, out={"k": dict(line, apply={"remind": 5})}),
               "record": dict(good, out={"k": dict(line, apply={"remind": {"d1": {}}})}),
               "done": dict(good, out={"k": dict(line, apply={"done": [5]})}), "torn": None, "binary": None, "folder": None}
        for n, (name, value) in enumerate(bad.items(), 1):
            with self.subTest(name):
                if name == "folder":
                    path.unlink()
                    path.mkdir()
                else:
                    path.write_bytes({"torn": b"{", "binary": b"\xff\xfe\x00"}.get(name) or json.dumps(value).encode())
                out = self.tick(t + 5 * HOUR + n)
                self.assertIn("rebuilt", out)
                self.assertNotIn("Traceback", out)
                self.assertEqual(self.tick(t + 5 * HOUR + n), "")
                self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)  # rebuilt from the log, so not asked again
        self.assertEqual((len(self.inbox("OUTBOX")), len(self.inbox("OUTBOX", "saved"))), (1, 1))  # the add (#1104), no tick
        self.assertEqual(sorted(p.name for p in (self.state / "inbox").iterdir() if p.suffix == ".jsonl"),
                         ["DECIDE.jsonl", "OUTBOX.jsonl"])
        self.tick(t + 30 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)  # control: the daily one still comes

    def test_faults_of_the_machine_are_told_in_one_line(self):
        self.add("d1", "one")
        before = self.tree()
        binary = self.root / "latin.txt"
        binary.write_bytes(b"caf\xe9")
        where = ("--chat", "B", "--app", "teams", "--thread", "b")
        self.assertIn("UTF-8", self.fleet("add", "d2", *where, "--text-file", str(binary), rc=1))
        self.assertEqual(self.tree(), before)
        full = dict(PYTHONPATH=str(self.root / "site"), FULL="ledger.json")
        out = self.add("d2", "two", thread="b", chat="B", rc=1, **full)
        self.assertTrue(out.startswith("FAIL") and "No space left" in out and "Traceback" not in out, out)
        self.assertEqual(self.ledger(), json.loads(before[str(self.odir / "ledger.json")]))
        self.assertEqual([p.name for p in self.odir.iterdir() if "tmp" in p.name or p.name.startswith(".new")], [])
        self.add("d2", "two", thread="b", chat="B")  # control: with space again

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_an_unreadable_ledger_is_told_once(self):
        self.add("d1", "one")
        ledger = self.odir / "ledger.json"
        ledger.chmod(0)
        self.addCleanup(ledger.chmod, 0o600)
        for _ in range(3):
            self.assertNotIn("Traceback", self.tick())
        self.assertEqual(len(self.inbox("ROUTE", "damage")), 1)
        out = self.fleet("ll", rc=1)
        self.assertTrue(out.startswith("FAIL") and "Traceback" not in out, out)
        ledger.chmod(0o600)
        self.assertIn("d1", self.fleet("ll"))

    def test_what_the_adapter_prints_stays_out_of_every_automatic_place(self):
        marker = "MARKER-BODY-TEXT"
        self.unclear("d1")
        self.ready("d2", thread="b", chat="B")
        leaks = {"exit": "echo '[{\"id\":\"d1\",\"line\":\"%s\"}]'\nexit 7\n", "stderr": "echo %s >&2\nexit 7\n",
                 "not-json": "echo '%s'\n", "state": "echo '[{\"id\":\"d1\",\"state\":\"staged\",\"messageId\":\"a\"},"
                                               "{\"id\":\"d2\",\"state\":\"sent\",\"messageId\":\"%s x\"}]'\n"}
        for name, body in leaks.items():
            for command in ("list", "reconcile"):
                with self.subTest(name, command=command):
                    run = {"list": [sys.executable, str(self.root / "adapter.py"), "list"]}
                    run[command] = [self.script("leak.sh", body % marker)]
                    self.configure(adapter=run)
                    p = subprocess.run([FLEET, "tick"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       encoding="utf-8", timeout=90)
                    self.assertNotIn(marker, p.stdout)
                    if name in ("exit", "stderr"):
                        self.assertRegex(p.stdout, r"adapter command %s .*exited 7" % command)
                        self.assertIn(marker, self.fleet("sync", rc=1))  # control: by hand it is shown
                    if name == "state" and command == "list":
                        self.fleet("sync")  # the tick's one check is over by now; this writes the same log
                        self.assertIn("sync-sent", self.fleet("log"))
        self.tick(int(time.time()) + HOUR)
        self.assertEqual(len(self.questions()), 1)
        for p in self.state.rglob("*"):
            if p.is_file() and p.name != "ledger.json":
                self.assertNotIn(marker.encode(), p.read_bytes(), str(p))

    def test_a_stopped_adapter_leaves_no_process_behind(self):
        # no exec, and a command after the sleep: the shell stays the parent of what hangs
        hang = self.script("hang.sh", 'sleep 300 &\necho $! >> "$FIXTURE/pids"\necho $$ >> "$FIXTURE/pids"\nwait\necho late\n')

        def clean():
            for pid in self.alive(self.lines("pids")):
                os.kill(int(pid), signal.SIGKILL)

        self.addCleanup(clean)
        self.unclear("d1")
        self.configure(adapter={"list": [hang]})
        self.assertIn("was stopped", self.tick(FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT="2"))
        self.ready("d2", thread="b", chat="B")
        self.configure(send={"command": [hang, "{approval_file}"]})
        self.approve("d2")
        self.assertIn("approval is spent", self.send("d2", rc=1, FLEET_OUTBOX_TIMEOUT="2"))
        # the tick itself is ended from outside, as fleet tick does at its limit
        self.configure(adapter={"list": [hang]})
        tick = subprocess.Popen([sys.executable, str(HERE.parent / "lib" / "fleet_outbox.py"), "tick"], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        due = time.monotonic() + 10
        while len(self.lines("pids")) < 6 and time.monotonic() < due:
            time.sleep(.05)
        self.assertEqual(len(self.alive(self.lines("pids"))), 2)  # control: these two do run until the tick is ended
        tick.terminate()
        tick.wait(timeout=10)
        self.assertEqual(len(self.lines("pids")), 6)
        due = time.monotonic() + 5
        while self.alive(self.lines("pids")) and time.monotonic() < due:
            time.sleep(.05)
        self.assertEqual(self.alive(self.lines("pids")), [])

    # ---- one bad item never stops the others

    def test_an_odd_adapter_answer_means_the_chat_could_not_be_checked(self):
        for mid in ("d1", "d2"):
            self.unclear(mid, thread=mid, chat=mid)
        t = int(time.time())
        run = {"list": [sys.executable, str(self.root / "adapter.py"), "list"]}
        fine, unchecked = "doesn't confirm it", "couldn't be checked"
        other = {"id": "other", "state": "drafted", "chat": "X", "line": 5, "topic": [1], "updatedAt": {}, "replied": []}
        cases = {
            "compose-chat": ({"compose": [{"chat": 5, "sha": "a"}]}, run, fine),
            "compose-line": ({"compose": [{"chat": "X", "line": 5}]}, run, fine),
            "compose-sha": ({"compose": [{"chat": "X", "sha": ["a"]}, 7, {"chat": {}}]}, run, fine),
            "compose-shape": ({"compose": 5}, run, fine),
            "rows": ([5, None, other, {"id": []}, {"id": "a\0b"}, {"id": "half \ud83d"}], run, fine),
            "owner": ([{"id": "w1", "to": "X", "owner": "lane-a"}], dict(run, format="whosaid"), fine),
            "shape": (5, run, unchecked),
            "nested": ("[" * 200000, run, unchecked),
            "command": ([], {"list": [run["list"][0], "a\0b"]}, unchecked),
        }
        for name, (answer, adapter, words) in cases.items():
            with self.subTest(name):
                for path in (self.state / "decisions.jsonl", self.odir / "living.json"):
                    if path.exists():
                        path.unlink()
                self.configure(adapter=adapter)
                (self.root / "list.json").write_text(answer if isinstance(answer, str) else json.dumps(answer))
                self.tick(t)
                self.assertEqual(len(self.questions()), 2 if words == fine else 0)
                self.tick(t + 1801)
                self.assertEqual([words in q["question"] for q in self.questions()], [True, True])

    def test_odd_values_from_an_adapter_never_reach_the_ledger(self):
        (self.root / "list.json").write_text(json.dumps([
            {"id": "a\0b", "state": "drafted"}, {"id": "two words", "state": "drafted"}, {"id": "half \ud83d", "state": "drafted"},
            {"id": ["x"], "state": "drafted"},
            {"id": "odd", "state": "drafted", "chat": ["x"], "line": {}, "topic": [1], "from": {}, "sha": 5.5, "messageId": {}},
            {"id": "good", "state": "drafted", "chat": "Pat", "line": "text", "topic": "t", "from": "lane-a", "sha": "ab"}]))
        self.fleet("sync")
        self.assertEqual(sorted(self.ledger()), ["good", "odd"])
        self.assertEqual([self.row("odd").get(k) for k in ("chat", "line", "topic", "from", "messageId", "sha")],
                         [None] * 5 + ["5.5"])
        self.assertEqual([self.row("good")[k] for k in ("chat", "line", "topic", "from", "sha")],
                         ["Pat", "text", "t", "lane-a", "ab"])

    def test_an_odd_row_for_one_draft_leaves_the_question_about_the_other(self):
        for mid in ("d1", "d2"):
            self.unclear(mid, thread=mid, chat=mid)
        t = int(time.time())
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": ["sent"], "messageId": {}},
                                                         {"id": "d2", "state": "staged"}]))
        self.tick(t)
        self.assertEqual([q["question"].split()[1] for q in self.questions()], ["d2"])
        self.assertIn("doesn't confirm it", self.questions()[0]["question"])
        self.tick(t + 1801)
        self.assertEqual([q["question"].split()[1] for q in self.questions()], ["d2", "d1"])
        self.assertIn("couldn't be checked", self.questions()[1]["question"])

    def test_a_draft_whose_send_cannot_be_looked_at_is_not_called_settled(self):
        for mid in ("d1", "d2"):
            self.unclear(mid, thread=mid, chat=mid)
        self.tick()
        asked = {q["question"].split()[1]: q["id"] for q in self.questions()}
        self.assertEqual(sorted(asked), ["d1", "d2"])
        snapshot = self.odir / "send-aaaaaaaa"
        snapshot.mkdir()
        (snapshot / ".lease").symlink_to("nowhere")
        self.edit("d1", sendSnapshot=snapshot.name)
        self.decide(asked["d2"], "a")
        self.assertIn("WARN d1: cannot check the active send snapshot", self.tick())
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("delivery-unclear", "sent"))
        self.assertEqual(self.inbox("DECIDE", "settled"), [])
        self.edit("d1", sendSnapshot=None)
        self.decide(asked["d1"], "a")
        self.tick()
        self.assertEqual((self.row("d1")["state"], len(self.questions())), ("sent", 2))

    def test_a_send_that_cannot_be_looked_at_after_the_check_is_asked_about_later(self):
        self.unclear("d1")
        lease = self.odir / "send-aaaaaaaa" / ".lease"
        lease.parent.mkdir()
        self.edit("d1", sendSnapshot=lease.parent.name)
        # fine when the tick starts, unreadable when the adapter is done
        self.configure(adapter={"list": [self.script("list.sh", 'ln -s nowhere "%s"\necho "[]"\n' % lease)]})
        self.assertIn("WARN d1: cannot check the active send snapshot", self.tick())
        self.assertEqual(self.questions(), [])
        lease.unlink()
        self.configure()
        self.tick()
        self.assertEqual(len(self.questions()), 1)
        self.decide(self.questions()[0]["id"], "b")
        self.tick()
        self.assertEqual((self.row("d1")["state"], len(self.sent())), ("verified", 1))

    def test_a_lease_that_is_a_folder_stops_only_its_own_draft(self):
        self.unclear("d1", thread="a", chat="A")
        self.add("d2", "two", thread="b", chat="B")
        odd, done = self.odir / "send-aaaaaaaa", self.odir / "send-bbbbbbbb"
        (odd / ".lease").mkdir(parents=True)
        done.mkdir()
        (done / ".lease").touch()
        self.edit("d1", sendSnapshot=odd.name)
        out = self.fleet("ll")
        self.assertRegex(out, r"(?m)^d1\s")
        self.assertRegex(out, r"(?m)^d2\s")
        self.assertEqual((odd.exists(), done.exists()), (True, False))  # control: a finished send is still cleaned up
        for mid in ("d1", "d2"):
            self.fleet("show", mid)
        self.assertIn("cannot check the active send snapshot", self.fleet("drop", "d1", "--reason", "test", rc=1))
        self.fleet("drop", "d2", "--reason", "test")
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("delivery-unclear", "dropped"))

    def test_a_lease_that_is_a_named_pipe_stops_only_its_own_draft(self):
        self.unclear("d1", thread="a", chat="A")
        self.ready("d2", "two", thread="b", chat="B")
        self.fleet("copy", "d2")
        _, number = self.card("d2")
        odd = self.odir / "send-aaaaaaaa"
        odd.mkdir()
        os.mkfifo(odd / ".lease")
        self.edit("d1", sendSnapshot=odd.name)
        for args in (("ll",), ("show", "d1"), ("show", "d2"), ("tick",), ("status",)):
            with self.subTest(args):
                p = subprocess.run(self.argv(*args), env=self.env, capture_output=True, text=True, timeout=20)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.typed("not sent %d" % number)["id"], "d2")
        self.assertIn("cannot check the active send snapshot", self.fleet("drop", "d1", "--reason", "test", rc=1))
        self.fleet("drop", "d2", "--reason", "test")
        self.assertTrue(odd.exists())

    def test_a_list_with_odd_rows_shows_every_row(self):
        for mid in ("good", "line", "flag", "flags", "half", "chat"):
            self.add(mid, "text of " + mid, thread=mid, chat=mid)
        self.edit("line", line=5)
        self.edit("flag", flag=["x"])
        self.edit("flags", flag={"a": 1}, line={"a": 1})
        self.edit("half", line="half \ud83d of it")
        self.edit("chat", chat="half \ud83d")
        d = self.ledger()
        d["n\0l"] = dict(d["good"], id="n\0l", chat="two\nlines")
        d["bad \ud83d"] = "not a row"
        (self.odir / "ledger.json").write_text(json.dumps(d))
        out = self.fleet("ll")
        for mid in ("good", "line", "flag", "flags", "half", "chat", r"n\\x00l", "bad"):
            self.assertRegex(out, r"(?m)^%s\s" % mid)
        self.assertNotIn("\0", out)
        self.assertIn("text of good", out)
        self.assertEqual(sorted(m["id"] for m in json.loads(self.fleet("ll", "--json"))), sorted(d))
        for mid in ("good", "line", "flag", "flags", "half", "chat"):
            with self.subTest(show=mid):
                self.fleet("show", mid)
                self.fleet("show", mid, "--json")
        with (self.odir / "log.jsonl").open("a") as f:
            f.write('5\n{"id": ["x"], "sha": 5, "chat": "\\ud83d", "event": {}}\n')
        self.assertIn("good", self.fleet("log"))

    def test_words_that_are_not_utf8_are_refused_before_anything_is_saved(self):
        self.add("d1", "one")
        before = {p: p.read_bytes() for p in self.odir.rglob("*") if p.is_file()}
        args = ["add", "d2", "--chat", "Sam", "--app", "teams", "--thread", "t-2", "--topic", "x", "--from", "y"]
        for word in ("--chat", "--topic", "--from"):
            with self.subTest(word):
                at = args.index(word) + 1
                out = self.fleet(*args[:at], b"caf\xe9", *args[at + 1:], "--text-file", "-", text="two", rc=1)
                self.assertIn("%s isn't UTF-8; nothing was written" % word, out)
                self.assertEqual(len(out.splitlines()), 1, out)
                self.assertEqual({p: p.read_bytes() for p in self.odir.rglob("*") if p.is_file()}, before)
        self.fleet(*args, "--text-file", "-", text="two")  # control
        self.assertIn("2 unsent", self.fleet("ll"))

    def test_an_inbox_nobody_can_read_holds_only_its_own_lines(self):
        t = int(time.time())
        self.unclear("d1", thread="a", chat="A")
        self.tick(t)
        self.old("d2", t)
        box, away = self.state / "inbox" / "DECIDE.jsonl", self.root / "away"
        box.rename(away)
        box.mkdir()
        self.tick(t + 5 * HOUR)  # the reminder is outgoing now, and nobody knows whether it arrived
        self.assertEqual([x["to"] for x in json.loads((self.odir / "living.json").read_text())["out"].values()], ["DECIDE"])
        self.decide(self.questions()[0]["id"], "a")
        d = dict(self.ledger(), bad="not a row")
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.assertIn("the inbox of DECIDE can't be read", self.tick(t + 6 * HOUR))
        self.assertEqual(self.row("d1")["state"], "sent")
        self.assertEqual(len(self.inbox("ROUTE", "damage")), 1)
        box.rmdir()
        away.rename(box)
        box.chmod(0o200)  # a new line could be written, but whether the last one is there can't be seen
        self.tick(t + 6 * HOUR + 60)
        box.chmod(0o600)
        self.assertEqual(self.inbox("DECIDE", "reminder"), [])
        for hours in (7, 8):
            self.tick(t + hours * HOUR)
            self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.assertEqual(len(self.inbox("ROUTE", "damage")), 1)

    def test_an_inbox_that_can_be_read_again_during_a_tick_gets_no_second_line(self):
        t = int(time.time())
        self.old("d1", t)
        self.tick(t + 5 * HOUR)
        # killed after the delivery, before it was noted
        saved = json.loads((self.odir / "living.json").read_text())
        key = self.inbox("DECIDE", "reminder")[0].split("]")[0].split()[-1]
        rec = saved["drafts"]["d1"]
        saved["out"][key] = {"to": "DECIDE", "apply": {"remind": {"d1": dict(rec)}}}
        saved["drafts"]["d1"] = dict(rec, next=t + 4 * HOUR, count=0)
        self.unclear("d2", thread="b", chat="B")  # so that the tick runs the adapter, which makes the inbox readable
        (self.odir / "living.json").write_text(json.dumps(saved))
        box = self.state / "inbox" / "DECIDE.jsonl"
        box.chmod(0o200)
        self.configure(adapter={"list": [self.script("list.sh", 'chmod 600 "%s"\necho "[]"\n' % box)]})
        out = self.tick(t + 5 * HOUR)
        self.assertIn("the inbox of DECIDE can't be read", out)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 6 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 30 * HOUR)  # control: the next day's line comes
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    def test_direction_marks_in_a_label_are_shown_escaped(self):
        marks = "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        family = "\U0001f469\u200d\U0001f467"  # control: the joiner inside an emoji stays
        t = int(time.time())
        for n, mark in enumerate(marks):
            self.old("d%d" % n, t, chat="%s%d %s" % (mark, n, family))
        self.unclear("stuck", thread="s", chat="Pat %s \u202e" % family)
        self.tick(t + 5 * HOUR)
        said = {"question": self.questions()[0]["question"], "reminder": self.inbox("DECIDE", "reminder")[0],
                "ll": self.fleet("ll")}
        for name, text in said.items():
            with self.subTest(name):
                self.assertEqual([hex(ord(x)) for x in marks if x in text], [])
                self.assertIn(family, text)
                for mark in "\u202e" if name == "question" else marks:
                    self.assertIn("\\u%04x" % ord(mark), text)

    def test_a_hash_nobody_can_read_voids_the_approval(self):
        self.ready("d1")
        sha = self.row("d1")["sha"]

        def sync(**fields):
            (self.root / "list.json").write_text(json.dumps([dict({"id": "d1", "state": "verified"}, **fields)]))
            self.fleet("sync")

        for odd in ("new hash words", "", ["x"], {}, False):
            with self.subTest(odd=odd):
                self.approve("d1")
                sync(sha=odd)
                self.assertIn("draft changed", self.send("d1", rc=1))
                self.assertEqual((self.row("d1")["sha"], self.sent()), (sha, []))
        self.approve("d1")
        for same in ({}, {"sha": None}, {"sha": sha}):  # control: no hash, or the same one, changes nothing
            sync(**same)
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_messages_that_are_not_a_list_mean_the_chat_was_not_checked(self):
        self.unclear("d1")
        t = int(time.time())
        for n, odd in enumerate((0, "", False, {}, 5, "x")):
            with self.subTest(odd=odd):
                (self.root / "list.json").write_text(json.dumps({"messages": odd}))
                self.assertIn("expected a JSON list", self.tick(t + n))
                self.assertEqual(self.questions(), [])
                self.assertIn("expected a JSON list", self.fleet("sync", rc=1))
        self.tick(t + 1801)
        self.assertIn("couldn't be checked", self.questions()[0]["question"])
        for n, empty in enumerate(({"messages": []}, {"messages": None}, {})):  # control: these say there are none
            with self.subTest(empty=empty):
                self.unclear("e%d" % n, thread="e%d" % n, chat="E")
                (self.root / "list.json").write_text(json.dumps(empty))
                self.tick(t)
                self.assertIn("doesn't confirm it", self.questions()[-1]["question"])
        self.assertEqual(len(self.questions()), 4)

    def test_a_stopped_copy_leaves_no_process_and_no_text_behind(self):
        self.addCleanup(lambda: [os.kill(int(pid), signal.SIGKILL) for pid in self.alive(self.lines("pids"))])
        temp = self.root / "temp"
        temp.mkdir()
        self.configure(copy={"command": [self.script("copy.sh", HANG), "{body_file}"]})
        self.ready("d1")
        self.while_it_runs = lambda: self.assertEqual(len(list(temp.glob("fleet-copy-*/draft.md"))), 1)
        for name, rc, run in self.stop_cases(self.argv("copy", "d1"), TMPDIR=str(temp)):
            with self.subTest(name):
                self.assertEqual((run(), list(temp.iterdir())), ((rc, []), []))
        self.assertEqual(len(self.lines("second")), 1)  # control: the second signal was sent

    def test_a_stopped_tick_leaves_no_process_behind(self):
        self.addCleanup(lambda: [os.kill(int(pid), signal.SIGKILL) for pid in self.alive(self.lines("pids"))])
        self.unclear("d1")
        self.configure(adapter={"list": [self.script("hang.sh", HANG)]})
        for name, rc, run in self.stop_cases(self.argv("tick"), FLEET_OUTBOX_TIMEOUT="60"):
            with self.subTest(name):
                self.assertEqual(run(), (rc, []))
        self.assertEqual(len(self.lines("second")), 1)

    def test_a_stop_while_the_ledger_is_written_leaves_no_half_file(self):
        self.ready("d1")
        self.configure(copy={"command": ["true", "{body_file}"]})
        before = self.ledger()
        env = self.hook("real = json.dump\n"
                        "def dump(d, f, **kw):\n"
                        "    real(d, f, **kw)\n"
                        "    if '/ledger.json.tmp.' in str(f.name):\n"
                        "        open(os.environ['FIXTURE'] + '/second', 'a').write('x\\n')\n"
                        "        os.kill(os.getpid(), signal.SIGTERM)\n"
                        "        time.sleep(.05)\n"
                        "json.dump = dump\n")
        p = subprocess.run(self.argv("copy", "d1"), env=dict(self.env, **env), capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, len(self.lines("second"))), (143, 1), p.stderr)
        self.assertEqual((list(self.odir.glob("ledger.json.tmp.*")), self.ledger()), ([], before))

    def test_an_adapter_that_ends_by_itself_leaves_no_process_behind(self):
        self.addCleanup(lambda: [os.kill(int(pid), signal.SIGKILL) for pid in self.alive(self.lines("pids"))])
        for name, where in (("quiet", ">/dev/null 2>&1 "), ("holds-the-output", "")):
            for end in (0, 7):
                with self.subTest(name, exit=end):
                    self.configure(adapter={"list": [self.script("leave.sh", 'sleep 300 %s&\necho $! >> "$FIXTURE/pids"\n'
                                                                 "echo '[]'\nexit %d\n" % (where, end))]})
                    start = time.monotonic()
                    self.fleet("sync", rc=1 if end else 0)
                    self.assertLess(time.monotonic() - start, 15)  # the adapter's own limit is 20 s
                    due = time.monotonic() + 5
                    while self.alive(self.lines("pids")) and time.monotonic() < due:
                        time.sleep(.05)
                    self.assertEqual(self.alive(self.lines("pids")), [])
        self.assertEqual(len(self.lines("pids")), 4)
        # control: a copy tool may stay to serve the clipboard
        self.configure(copy={"command": [self.script("copy.sh", 'sleep 300 >/dev/null 2>&1 &\necho $! >> "$FIXTURE/pids"\n'),
                                   "{body_file}"]})
        self.ready("d1")
        self.fleet("copy", "d1")
        self.assertEqual(self.alive(self.lines("pids")), self.lines("pids")[4:])

    def test_the_adapters_own_words_stay_out_of_the_log(self):
        marker = "MARKER"
        self.add("local", "text", thread=None, chat="Robin")
        self.assertIn("Robin", (self.odir / "log.jsonl").read_text())  # control: a label typed here is logged
        (self.root / "list.json").write_text(json.dumps({
            "messages": [{"id": "theirs", "state": "drafted", "chat": marker + " chat", "sha": marker + " sha"},
                         {"id": "token", "state": "drafted", "chat": marker, "sha": "ab12-token"},
                         {"id": "local", "state": "drafted", "chat": marker + " relabel"}],
            "compose": [{"chat": marker + " box", "sha": marker + " box sha", "line": marker}]}))
        self.fleet("sync")
        box = "compose:%s_box" % marker
        self.assertEqual((self.row("theirs").get("sha"), self.row("token")["sha"], self.row(box)["sha"]),
                         (None, "ab12-token", None))
        self.assertEqual(self.row("theirs")["chat"], marker + " chat")  # the list still shows it
        for mid in ("theirs", "local"):
            self.fleet("drop", mid, "--reason", "test")
        (self.root / "list.json").write_text("[]")
        self.fleet("sync")
        self.assertEqual(self.row(box)["state"], "dropped")
        log = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines()]
        self.assertNotIn(marker, json.dumps(log))
        self.assertIn("ab12-token", [x.get("sha") for x in log])
        boxes = [x for x in log if str(x["id"]).startswith("compose:")]
        self.assertEqual(([x["event"] for x in boxes], len({x["id"] for x in boxes})), (["sync-orphan", "drop"], 1))

    def test_a_hash_an_older_kit_stored_stays_out_of_the_log(self):
        for mid in ("d1", "d2"):
            self.add(mid, "text", thread=None, chat=mid)
        self.edit("d1", sha="MARKER of the text")
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "staged", "sha": "MARKER again"}]))
        self.fleet("sync")
        for mid in ("d1", "d2"):
            self.fleet("drop", mid, "--reason", "test")
        self.assertNotIn("MARKER", (self.odir / "log.jsonl").read_text())
        drops = {x["id"]: x["sha"] for x in map(json.loads, (self.odir / "log.jsonl").read_text().splitlines())
                 if x["event"] == "dropped"}
        self.assertEqual(drops, {"d1": None, "d2": self.row("d2")["sha"]})

    def test_a_compose_box_nobody_can_read_is_not_an_empty_one(self):
        def sync(compose):
            (self.root / "list.json").write_text(json.dumps({"messages": [], "compose": compose}))
            self.fleet("sync")
            return self.row("compose:Pat")["state"]

        box = {"chat": "Pat", "sha": "a1", "line": "x"}
        self.assertEqual(sync([box]), "staged")
        for odd in ({}, 0, "", False, 5, [7], [{"chat": []}], [{"sha": "a1"}], [{"chat": "Sam", "sha": "b"}, None]):
            with self.subTest(odd=odd):
                self.assertEqual(sync(odd), "staged")
        self.assertEqual(sync([{"chat": "Sam", "sha": "b"}]), "dropped")  # control: this list says Pat's box is empty

    def test_odd_names_in_one_draft_leave_the_reminder_for_the_others(self):
        t = int(time.time())
        for mid in ("d1", "d2", "d3", "d4"):
            self.old(mid, t)
        self.edit("d2", **{"from": "half \ud83d", "app": "two\nlines \ud83d", "chat": "two\nlines \ud83d"})
        self.edit("d4", rechecks=5)  # a damaged row is set aside: no reminder, and ROUTE hears about it
        self.tick(t + 5 * HOUR)
        said = self.inbox("DECIDE", "reminder")
        self.assertEqual([[mid + " (" in x for mid in ("d1", "d2", "d3", "d4")] for x in said], [[True, True, True, False]])
        self.assertEqual(len(said[0].splitlines()), 1)
        said[0].encode("utf-8")
        self.assertEqual(len(self.inbox("ROUTE", "damage")), 1)

    def test_a_draft_that_comes_back_keeps_its_label_and_takes_nothing_in(self):
        # #628: a not-sent return folds nothing; d2, added for the same thread under a newer label, stays its own draft
        self.unclear("d1", thread="t", chat="Old")
        self.assertIn("delivery unclear for d1", self.add("d2", "two", thread="t", chat="New", rc=3))  # one chat, two names
        self.add("d2", "two", "--separate", thread="t", chat="New")
        self.tick()
        self.decide(self.questions()[0]["id"], "b")
        self.tick()
        self.assertEqual((self.row("d1")["state"], self.row("d1")["chat"], self.row("d2")["state"]),
                         ("verified", "Old", "drafted"))  # d1 is back as it was approved: nothing folded in
        self.assertEqual(("merge" in self.row("d1"), "mergedInto" in self.row("d2")), (False, False))

    def test_the_newest_label_counts_when_a_draft_moves_in(self):
        for n, stamps in enumerate((("2026-01-01T00:00:00Z",) * 2, ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"),
                                    ("2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z"))):
            with self.subTest(stamps=stamps):
                a, b = "a%d" % n, "b%d" % n
                self.add(a, "one", thread=a, chat="Old %d" % n)
                self.add(b, "two", thread=b, chat="Other %d" % n)
                for mid, stamp in zip((a, b), stamps):
                    self.edit(mid, createdAt=stamp)
                self.add(b, "two", "--join", a, thread=a, chat="New %d" % n)
                host = b if stamps[1] < stamps[0] else a
                self.assertEqual((self.row(host)["chat"], self.row(b if host == a else a)["state"]), ("New %d" % n, "dropped"))
                self.assertEqual({p["id"]: p["chat"] for p in self.parts(host)["parts"]},
                                 {a: "Old %d" % n, b: "New %d" % n})

    def test_a_busy_lock_holds_the_line_for_the_next_tick(self):
        t = int(time.time())
        self.old("d1", t)
        with open(self.odir / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertIn("busy", self.tick(t + 5 * HOUR, rc=None, FLEET_OUTBOX_TICK_LOCK_WAIT="1"))
        self.assertEqual((self.inbox("DECIDE"), self.inbox("ROUTE")), ([], []))
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)

    def test_fleet_tick_runs_it_and_a_slow_adapter_is_cut_off(self):
        t = int(time.time())
        self.unclear("stuck", thread="t-2", chat="Sam")
        self.old("d1", t - 5 * HOUR)
        self.env.pop("FLEET_NOW", None)
        self.env["FLEET_OUTBOX_TICK_ADAPTER_TIMEOUT"] = "2"
        run = lambda *args: subprocess.run([FLEET, "tick", *args], env=self.env, stdout=subprocess.PIPE,  # noqa: E731
                                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=110)
        self.assertEqual(run("--no-hooks").returncode, 0)
        self.assertEqual(self.inbox("DECIDE", "reminder"), [])
        (self.root / "list-slow").touch()
        began = time.monotonic()
        p = run()
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertLess(time.monotonic() - began, 60)
        self.assertIn("WARN outbox check", p.stdout)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)  # the other job still ran


if __name__ == "__main__":
    unittest.main(verbosity=2)
