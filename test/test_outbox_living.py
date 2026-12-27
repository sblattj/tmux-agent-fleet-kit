#!/usr/bin/env python3
"""Unsent drafts stay current (issue #492): merging, changed facts, which state allows which verb, the chat app's own drafts.

Everything runs through bin/fleet with scratch state, a fake chat adapter and a fake copy command. Each claim has a control
that must differ. usage: test_outbox_living.py [unittest args]
"""
import json
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HERE, HOUR, LivingBase  # noqa: E402


class Living(LivingBase):
    # The case lists. The methods that run them are generated after the class, from these.
    EVERY = "drafted verified staged stale".split()
    UNCLEAR_STATES = ["unclear", "unclear-journal", "unclear-repaired"]
    STATES = EVERY + UNCLEAR_STATES + ["sent", "dropped", "drafted+", "unclear+", "dropped+"]
    CRASH_ADD = ("after:bodies/", "after:parts/", "before:ledger.json", "after:ledger.json")
    CRASH_COMBINE = ("before:bodies/", "after:bodies/", "before:ledger.json", "after:ledger.json")
    CHANGES = ("text", "destination", "thread", "app", "attachment")
    CHANGED_FILE = ("file", "clear", "label", "bytes", "same")
    KINDS = ("merged", "single")

    # ---- merging

    def test_two_drafts_for_one_thread_become_one_and_no_text_is_lost(self):
        one, two = "First point.\nSecond line\n", "Another point, with ümlauts.\n"
        a, b = self.root / "a.txt", self.root / "b.txt"
        a.write_text("a"), b.write_text("b")
        self.add("d1", one, "--attachment", str(a), FLEET_NAME="lane-a")
        self.assertIn("MERGE d2 into d1", self.add("d2", two, "--attachment", str(b), "--join", "d1", chat="Pat (work)", FLEET_NAME="lane-b"))
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("drafted", "dropped"))
        shown = self.parts("d1")
        self.assertEqual([(p["id"], p["from"], p["text"]) for p in shown["parts"]],
                         [("d1", "lane-a", one.rstrip()), ("d2", "lane-b", two.rstrip())])
        plain = self.fleet("merge", "d1")
        self.assertTrue(one in plain and two in plain)
        self.assertIn("merge-pending", self.fleet("ll"))
        for verb, desk in (("verify", None), ("stage", None), ("preview", "decide"), ("copy", None),
                           ("mark-sent", "human")):
            with self.subTest(verb=verb):
                self.fleet(verb, "d1", desk=desk, rc=1)
        self.combine("d1", "Both points.\n")
        m = self.row("d1")
        self.assertEqual((m["state"], m["attachments"], "merge" in m), ("drafted", [str(a), str(b)], False))
        self.fleet("verify", "d1")
        card, _ = self.approve("d1")
        self.assertEqual((card["id"], card["text"]), ("d1", "Both points."))
        self.send("d1")
        self.assertEqual(self.sent(), [{"id": "d1", "text": "Both points."}])
        # the single texts are still on disk
        kept = [p.read_text() for p in (self.odir / "parts").iterdir()]
        self.assertTrue(one.rstrip() in kept and two.rstrip() in kept)

    def test_other_places_stay_apart(self):
        self.add("d1", "one")
        for mid, app, thread, chat in (("app", "messages", "t-1", "Pat"), ("thread", "teams", "t-10", "Pat")):
            with self.subTest(mid):
                self.assertNotIn("MERGE", self.add(mid, "two", app=app, thread=thread, chat=chat))
        # the same name without a thread isn't certain: ask, write nothing
        before = self.ledger()
        out = self.add("name", "two", thread=None, rc=3)
        self.assertIn("ASK", out)
        self.assertIn("isn't certain", out)
        self.assertEqual(self.ledger(), before)
        self.add("name", "two", "--separate", thread=None)
        self.assertEqual([m["state"] for m in self.ledger().values()], ["drafted"] * 4)
        # the exact thread stays apart too, unless the add names the draft to join (#628)
        out = self.add("e1", "two", chat="Sam")
        self.assertIn("stays apart from d1", out)
        self.assertIn("--join d1", out)
        self.assertNotIn("MERGE", out)
        self.assertIn("stays apart from d1", self.add("sep", "two", "--separate", chat="Sam"))
        self.assertEqual([self.row(x)["state"] for x in ("d1", "e1", "sep")], ["drafted"] * 3)
        self.assertIn("MERGE e1 into d1", self.add("e1", "two", "--join", "d1", chat="Sam"))

    def test_being_sent_unclear_and_sent_drafts_take_nothing_in(self):
        self.ready("d1")
        self.approve("d1")
        (self.root / "hold").touch()
        p = self.start("send", "d1", desk="outbox", signal="sending")
        self.assertIn("ASK", self.add("d2", "while sending", rc=3))
        self.assertIn("stays apart from d1", self.add("d2", "while sending", "--separate"))
        (self.root / "hold").unlink()
        out, _ = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, out)
        self.assertEqual(self.sent(), [{"id": "d1", "text": "The report is done."}])
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("sent", "drafted"))
        # control: d2 is waiting, so it does take one in
        self.assertIn("MERGE d3 into d2", self.add("d3", "later", "--join", "d2"))

    def test_an_approval_from_before_a_merge_sends_nothing(self):
        self.ready("d1")
        card, _ = self.approve("d1")
        self.add("d2", "more", "--join", "d1")
        self.assertIn("aren't combined yet", self.send("d1", rc=1))
        self.combine("d1", "The report is done, and more.\n")
        self.send("d1", rc=1)
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.assertIn("preview", self.fleet("approve", "d1", "--version", card["version"], "--words",
                                             "send %d" % card["number"], desk="decide", rc=4))
        self.assertEqual(self.sent(), [])
        # control: the same steps without a merge in between do send
        self.ready("c1", thread="t-2", chat="Sam")
        self.approve("c1")
        self.send("c1")
        new, _ = self.approve("d1")
        self.assertEqual(new["number"], card["number"])  # #950: same number, a new version
        self.assertNotEqual(new["version"], card["version"])
        self.send("d1")
        self.assertEqual([x["id"] for x in self.sent()], ["c1", "d1"])

    # one method per crash point (generated after the class); each case builds its own drafts, so none relies on another
    def crash_in_add(self, n, crash):
        site = dict(PYTHONPATH=str(self.root / "site"))
        host, new, thread = "h%d" % n, "n%d" % n, "crash-%d" % n
        self.ready(host, "old text", thread=thread, chat=thread)
        self.approve(host)
        self.add(new, "new text", "--join", host, thread=thread, chat=thread, rc=None, CRASH=crash, **site)
        merged = crash == "after:ledger.json"
        self.assertEqual("merge" in self.row(host), merged)
        self.assertEqual((self.odir / "bodies" / (host + ".md")).read_text(), "old text")
        self.add(new, "new text", "--join", host, thread=thread, chat=thread)  # the lane runs its command again
        self.assertEqual([p["text"] for p in self.parts(host)["parts"]], ["old text", "new text"])
        self.send(host, rc=1)
        self.assertEqual(self.sent(), [])

    def crash_in_combine(self, crash):
        site = dict(PYTHONPATH=str(self.root / "site"))
        mid = "c" + crash.replace(":", "-").replace("/", "").replace(".", "")
        self.add(mid, "old text", thread=mid, chat=mid)
        self.add(mid + "-2", "new text", "--join", mid, thread=mid, chat=mid)
        token = self.parts(mid)["token"]
        self.combine(mid, "combined", token, rc=None, CRASH=crash, **site)
        if crash == "after:ledger.json":
            self.assertNotIn("merge", self.row(mid))
        else:
            self.assertEqual([p["text"] for p in self.parts(mid)["parts"]], ["old text", "new text"])
            self.fleet("verify", mid, rc=1)
            self.combine(mid, "combined", token)
        self.fleet("verify", mid)
        self.assertEqual(self.preview(mid)["text"], "combined")
        self.assertEqual(self.sent(), [])

    def test_drafts_added_at_once(self):
        self.add("p0", "text 0")
        procs = []
        for n in range(1, 6):
            body = self.root / ("body-%d" % n)
            body.write_text("text %d" % n)
            procs.append(subprocess.Popen(self.argv("add", "p%d" % n, "--chat", "Pat", "--app", "teams", "--thread", "t-1",
                                                    "--join", "p0", "--text-file", str(body)), env=self.env, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, encoding="utf-8"))
        outs = [p.communicate(timeout=60)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * 5, outs)
        waiting = [m["id"] for m in self.ledger().values() if m["state"] == "drafted"]
        self.assertEqual(len(waiting), 1)
        self.assertEqual(sorted(p["text"] for p in self.parts(waiting[0])["parts"]), ["text %d" % n for n in range(6)])
        self.assertEqual(sum("MERGE" in x for x in outs), 5)

    def test_texts_that_arrive_late_or_twice(self):
        self.add("d1", "one")
        self.add("d2", "two", "--join", "d1")
        token = self.parts("d1")["token"]
        self.assertIn("unchanged", self.add("d2", "two"))
        self.assertEqual(self.parts("d1")["token"], token)
        self.add("d3", "three", "--join", "d1")
        self.assertIn("another text arrived", self.combine("d1", "one two", token, rc=1))
        self.assertEqual(len(self.parts("d1")["parts"]), 3)
        self.combine("d1", "one two three")
        # both the merged id and the draft's own id bring a new text, never an overwrite
        self.assertIn("MERGE d2 into d1", self.add("d2", "two, corrected"))
        self.combine("d1", "one two-corrected three")
        self.add("d1", "one, corrected")
        self.assertEqual([p["text"] for p in self.parts("d1")["parts"]], ["one two-corrected three", "one, corrected"])
        self.assertIn("--with-merged", self.fleet("drop", "d1", rc=1))
        self.fleet("drop", "d1", "--with-merged")
        self.assertIn("use a new id", self.add("d2", "too late", rc=1))
        # ids that share one text file don't overwrite each other
        self.add("x:1", "colon", thread="t-5", chat="A")
        self.assertIn("share one text file", self.add("x_1", "underscore", thread="t-6", chat="B", rc=1))
        self.assertEqual((self.odir / "bodies" / "x_1.md").read_text(), "colon")

    def test_the_chat_app_sent_one_of_the_texts(self):
        self.add("d1", "one")
        self.add("d2", "two", "--join", "d1")
        (self.root / "list.json").write_text(json.dumps([{"id": "d2", "state": "sent", "messageId": "m-2"}]))
        token = self.parts("d1")["token"]
        self.fleet("sync")
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("drafted", "dropped"))
        self.assertIn("already went out", self.fleet("merge", "d1"))
        self.combine("d1", "one two", token, rc=1)
        self.combine("d1", "one")
        self.fleet("verify", "d1")
        self.fleet("sync")  # the same row again changes nothing
        self.assertEqual(self.row("d1")["state"], "verified")
        self.assertEqual(self.preview("d1")["earlierTextSent"], ["d2"])

    # ---- changed facts

    # one method per change (generated after the class); each change readies its own draft
    def change_voids_the_approval(self, name):
        extra = self.root / "file.txt"
        extra.write_text("x")
        changes = {"text": lambda m: self.add(m, "changed", thread=m, chat=m),
                   "destination": lambda m: self.add(m, "The report is done.\n", thread=m, chat="Other " + m),
                   "thread": lambda m: self.add(m, "The report is done.\n", thread=m + "-b", chat=m),
                   "app": lambda m: self.add(m, "The report is done.\n", thread=m, chat=m, app="messages"),
                   "attachment": lambda m: self.add(m, "The report is done.\n", "--attachment", str(extra), thread=m, chat=m)}
        self.assertEqual(sorted(changes), sorted(self.CHANGES))
        self.configure(send={"apps": ["teams", "messages"]})
        self.ready(name, thread=name, chat=name)
        self.approve(name)
        changes[name](name)
        self.send(name, rc=1)
        self.fleet("verify", name)
        self.assertIn("draft changed", self.send(name, rc=1))
        self.assertEqual(self.sent(), [])

    def test_every_change_voids_the_approval_and_a_recheck_does_not_same(self):
        self.configure(send={"apps": ["teams", "messages"]})
        self.ready("same", thread="same", chat="same")
        self.approve("same")
        self.fleet("recheck", "same")
        self.send("same")
        self.assertEqual(len(self.sent()), 1)

    # one method per case and kind (generated after the class); each case has its own id and files
    def changed_file_or_label(self, name, kind):
        wrong, right = self.root / "wrong.pdf", self.root / "right.pdf"
        wrong.write_text("wrong"), right.write_text("right")
        old, new = ("--attachment", str(wrong)), ("--attachment", str(right))
        # name: (add arguments, label, the files that go out after a fresh preview)
        cases = {"file": (new, None, ["right"]), "clear": (("--clear-attachments",), None, []),
                 "label": ((), "Other", ["wrong"]), "bytes": (None, None, ["changed"]), "same": ((), None, None)}
        self.assertEqual(sorted(cases), sorted(self.CHANGED_FILE))
        extra, label, files = cases[name]
        mid = "%s-%s" % (name, kind)
        if kind == "merged":
            self.merged(mid, *old)
        else:
            self.add(mid, "one", *old, thread=mid, chat=mid)
            self.fleet("verify", mid)
            self.approve(mid)
        before = len(self.sent())
        if extra is None:
            wrong.write_text("changed")  # the same path, and nobody runs add
        else:
            self.add(mid, "one", *extra, thread=mid, chat=label or mid)
        if files is None:  # control: nothing changed, so the approval still counts
            self.send(mid)
            self.assertEqual(self.files()[-1], ["wrong"])
            return
        self.assertEqual(self.row(mid)["state"], "verified" if extra is None else "stale")
        self.send(mid, rc=1)
        self.fleet("verify", mid)
        self.assertIn("draft changed", self.send(mid, rc=1))
        self.assertEqual(len(self.sent()), before)
        card, _ = self.approve(mid)
        self.assertEqual(card["destination"], label or mid)
        self.send(mid)
        self.assertEqual(self.files()[-1], files)

    def test_each_text_keeps_its_own_files(self):
        path = {}
        for name in ("a", "b", "both", "new"):
            path[name] = self.root / (name + ".txt")
            path[name].write_text(name)
        use = lambda *names: [x for n in names for x in ("--attachment", str(path[n]))]  # noqa: E731
        have = lambda *names: [str(path[n]) for n in names]  # noqa: E731
        self.add("d1", "one", *use("a", "both"))
        self.add("d2", "two", "--join", "d1", *use("b", "both"))
        token = self.parts("d1")["token"]
        # while the merge waits: the files change, and a text written for the old ones is refused
        self.assertIn("changed", self.add("d2", "two", *use("new", "both")))
        self.assertEqual(self.parts("d1")["attachments"], have("a", "both", "new"))
        self.assertIn("another text arrived", self.combine("d1", "all", token, rc=1))
        self.combine("d1", "all")
        self.assertEqual(self.row("d1")["attachments"], have("a", "both", "new"))
        self.fleet("verify", "d1")
        self.approve("d1")
        # through the id that was merged away; the file the other text also names stays
        self.add("d2", "two", "--clear-attachments")
        self.assertEqual((self.row("d1")["state"], self.row("d1")["attachments"]), ("stale", have("a", "both")))
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        # a new text of the other id takes nothing from the first one's files
        self.add("d2", "two, corrected", *use("b"))
        self.combine("d1", "all again")
        self.assertEqual(self.row("d1")["attachments"], have("a", "both", "b"))
        self.add("d2", "two, corrected", "--clear-attachments")
        # a new text with other files: the old file doesn't come back with the next combined text
        self.add("d1", "one, corrected", "--clear-attachments")
        self.combine("d1", "all, corrected")
        self.assertEqual(self.row("d1")["attachments"], [])
        self.assertEqual(self.sent(), [])

    def test_a_clear_through_the_merged_id_clears_every_joined_part(self):
        path = {n: self.root / (n + ".html") for n in ("a1", "a2", "a3", "b1", "b2", "b3")}
        for name, p in path.items():
            p.write_text(name)
        have = lambda *names: [str(path[n]) for n in names]  # noqa: E731
        # while the three texts wait to be combined: the old token is refused and nothing of theirs stays
        self.add("a1", "one")  # the merged id has no page of its own: only the joined texts do
        self.add("a2", "two", "--join", "a1", "--attachment", str(path["a2"]))
        self.add("a3", "three", "--join", "a1", "--attachment", str(path["a3"]))
        token = self.parts("a1")["token"]
        self.assertEqual(self.parts("a1")["attachments"], have("a2", "a3"))  # control: the joined parts had pages
        self.assertIn("changed", self.add("a1", "one", "--clear-attachments"))
        self.assertEqual(self.parts("a1")["attachments"], [])
        self.assertIn("another text arrived", self.combine("a1", "all", token, rc=1))
        self.combine("a1", "all three")
        self.assertEqual(self.row("a1")["attachments"], [])
        # after the combined text is approved: a clear with the combined text voids it, and the send takes no file
        self.add("b1", "one", "--attachment", str(path["b1"]), thread="t-2")
        self.add("b2", "two", "--join", "b1", "--attachment", str(path["b2"]), thread="t-2")
        self.add("b3", "three", "--join", "b1", "--attachment", str(path["b3"]), thread="t-2")
        self.combine("b1", "all three")
        self.fleet("verify", "b1")
        self.approve("b1")
        self.add("b2", "two", "--clear-attachments", thread="t-2")  # control: a joined id clears only its own page
        self.assertEqual(self.row("b1")["attachments"], have("b1", "b3"))
        self.fleet("verify", "b1")
        self.approve("b1")
        self.add("b1", "all three", "--clear-attachments", thread="t-2")
        self.assertEqual((self.row("b1")["state"], self.row("b1")["attachments"]), ("stale", []))
        self.send("b1", rc=1)
        self.fleet("verify", "b1")
        self.assertIn("draft changed", self.send("b1", rc=1))
        self.approve("b1")
        self.send("b1")
        self.assertEqual(self.files(), [[]])
        # a new text through the merged id with a clear: the joined pages don't come back with the next combine
        for n in "123":
            self.add("c" + n, "text " + n, *(("--join", "c1") if n != "1" else ()), "--attachment", str(path["a" + n]),
                     thread="t-3")
        self.combine("c1", "all three")
        self.assertEqual(self.row("c1")["attachments"], have("a1", "a2", "a3"))  # control
        self.add("c1", "all three, corrected", "--clear-attachments", thread="t-3")
        self.assertEqual(self.parts("c1")["attachments"], [])
        self.combine("c1", "all three, corrected")
        self.assertEqual(self.row("c1")["attachments"], [])

    def test_a_mention_through_the_merged_id_is_kept(self):
        self.merged("mn")
        self.add("mn", "one and two", "--mention", "Pat Doe", thread="mn", chat="mn")
        self.assertEqual((self.row("mn")["state"], self.row("mn").get("mentions")), ("stale", ["Pat Doe"]))
        self.add("mn", "one and two", "--clear-mentions", thread="mn", chat="mn")
        self.assertEqual(self.row("mn").get("mentions"), [])
        self.add("mn-2", "two", "--mention", "Sam Roe", thread="mn", chat="mn")  # through the joined id too
        self.assertEqual(self.row("mn").get("mentions"), ["Sam Roe"])

        # a joined draft's mentions go with its text into the merged draft
        self.add("mj", "one", "--mention", "Pat Doe", thread="mj", chat="mj")
        self.add("mj-2", "two", "--mention", "Sam Roe", "--join", "mj", thread="mj", chat="mj")
        self.assertEqual(self.row("mj").get("mentions"), ["Pat Doe", "Sam Roe"])

    def test_a_topic_through_the_merged_id_is_kept(self):
        self.merged("tp")
        self.add("tp", "one and two", "--topic", "renamed", thread="tp", chat="tp")
        self.assertEqual(self.row("tp").get("topic"), "renamed")

    def test_a_replaced_file_does_not_come_back_with_the_combined_text(self):
        path = {name: self.root / (name + ".txt") for name in "abc"}
        for name in path:
            path[name].write_text(name)
        self.add("d1", "one", "--attachment", str(path["a"]))
        self.add("d2", "two", "--join", "d1", "--attachment", str(path["b"]))
        self.combine("d1", "both")
        self.assertEqual(self.row("d1")["attachments"], [str(path["a"]), str(path["b"])])  # control: b was there
        self.add("d3", "three", "--join", "d1")
        self.add("d2", "two", "--attachment", str(path["c"]))
        self.combine("d1", "all three")
        self.assertEqual(self.row("d1")["attachments"], [str(path["a"]), str(path["c"])])
        self.fleet("verify", "d1")
        self.approve("d1")
        self.send("d1")
        self.assertEqual([json.loads(x) for x in self.lines("files")], [["a", "c"]])

    def test_another_place_for_a_merged_draft_voids_it_and_moves_nothing(self):
        for name, kw in (("thread", {"thread": "elsewhere"}), ("app", {"app": "messages", "thread": "app"})):
            for who in ("", "-2"):
                mid = name + who + "-m"
                with self.subTest(mid):
                    self.merged(mid)
                    where = {**kw, "thread": mid} if name == "app" else kw
                    self.assertIn("use a new id", self.add(mid + who, "one" if not who else "two", chat=mid, rc=1, **where))
                    self.assertEqual((self.row(mid)["state"], self.row(mid)["threadId"]), ("stale", mid))
                    self.fleet("verify", mid)
                    self.assertIn("draft changed", self.send(mid, rc=1))
        self.assertEqual(self.sent(), [])

    def test_a_lost_part_file_comes_back_with_the_same_text(self):
        self.add("d1", "one")
        self.add("d2", "two", "--join", "d1")
        lost, = [p for p in (self.odir / "parts").iterdir() if p.read_text() == "two"]
        lost.unlink()
        self.assertIn("cannot read the text of d2", self.fleet("merge", "d1", rc=1))
        self.add("d2", "two")
        self.assertEqual([p["text"] for p in self.parts("d1")["parts"]], ["one", "two"])

    # ---- which state allows which verb

    def verb_table(self):
        every, unclear = self.EVERY, self.UNCLEAR_STATES
        # verb: the states that allow it. "+" means: other texts wait to be combined.
        table = {"add": every + ["drafted+"], "recheck": every + ["drafted+"], "drop-ask": every + ["drafted+"],
                 "snooze": every + ["drafted+"], "merge": ["drafted+"],
                 "verify": ["drafted", "stale", "verified"], "stage": ["verified", "staged"], "copy": ["verified", "staged"],
                 "preview": ["verified", "staged"], "approve": ["verified", "staged"], "send": ["verified", "staged"],
                 # #731: OUTBOX records its own hand press of an approved card; the approval is made below
                 "hand-sent": ["verified", "staged"], "tell": ["verified", "staged"],
                 "mark-sent": every + unclear, "drop": every + unclear + ["drafted+"], "answer": unclear + ["unclear+"],
                 # #619: only a send recorded on a person's word, or an open sent N question, is undone; none here
                 "mark-unsent": [], "repair-approvals": None,
                 # needs a tab and its box: test_outbox_hand_press.py, States.test_hand_begin_against_each_state
                 "hand-begin": None}
        return every, unclear, table, self.STATES

    def test_each_verb_against_each_state(self):
        every, unclear, table, names = self.verb_table()
        code = ("import json, sys; sys.path.insert(0, %r); import fleet_outbox as o; "
                "print(json.dumps([sorted(o.VERBS), o.STATES]))" % str(HERE.parent / "lib"))
        verbs, states = json.loads(subprocess.check_output([sys.executable, "-c", code], env=self.env, timeout=30))
        self.assertEqual(sorted(table), verbs)
        usage = self.fleet("--help")
        commands = set(re.search(r"\{([a-z,-]+)\}", usage).group(1).split(","))
        reads = {"ll", "show", "log", "config", "switches", "status", "cards", "text", "jira-check", "backups"}  # cards (#835), text (#997), jira-check: no state change
        # a new verb must be put in one of the lists. refresh (#557) stays out of the torn-ledger table: claims, override and
        # plan write only refresh.json, while check and event hand moved drafts to the dispatcher, which writes the ledger
        # under its own lock (test_outbox_dispatch covers that half). mark-staged (#711) is the stage verb: the same
        # check(m, "stage") gate, so the stage row covers which states allow it. jira-body and jira-posted (#724) act
        # only on an unclear draft whose Jira MCP post ticket matches the attempt, and check that themselves
        # (test_jira_mcp_send covers them). check-delivery and delivery-answer (#778) act only on a draft OUTBOX sent with a
        # delivery check, and check that themselves (test_outbox_send_delivered covers them). tell (#891) and read-check
        # (#890) change no state (test_outbox_current_draft_number and test_outbox_new_reply_stops_send cover them).
        # unsnooze (#1054) acts only on a snoozed draft and checks that itself (test_outbox_snooze covers it)
        # restore brings back only drafts the ledger doesn't have (test_outbox_restore covers it)
        self.assertEqual(commands - set(table),
                         reads | {"sync", "tick", "refresh", "refresh-dispatch", "mark-staged", "jira-body", "jira-posted",
                                  "check-delivery", "delivery-answer", "read-check", "unsnooze", "hand-cancel", "hold-answer",
                                  "restore"})
        # hand-cancel and hold-answer end an open press or a hold and check that themselves (test_outbox_hand_press)
        self.assertEqual({n.rstrip("+").split("-")[0] for n in names}, set(states) | {"unclear"})
        self.assertEqual(len(names), len(set(names)))  # the generated method of each state is in the class
        self.assertEqual(sorted(x for x in dir(self) if x.startswith("test_each_verb_against_state_")),
                         sorted("test_each_verb_against_state_" + _slug(n.replace("+", "_plus")) for n in names))

    # one method per state (generated after the class); each rebuilds the state from an empty one, so none relies on another
    def each_verb_in_state(self, state):
        every, unclear, table, names = self.verb_table()

        def torn():
            with (self.odir / "approvals.jsonl").open("a") as f:
                f.write("garbage\n")
            self.fleet("repair-approvals")

        def make(state):
            plus, kind = state.endswith("+"), state.rstrip("+")
            if kind == "unclear" and not plus:
                return self.unclear("d1", text="one")
            self.add("d1", "one")
            if kind != "drafted":
                self.fleet("verify", "d1")
            if kind == "staged":
                self.fleet("stage", "d1")
            if kind == "stale":
                self.add("d1", "one, changed")
            if kind.startswith("unclear") or kind == "sent":
                self.approve("d1")
            if kind == "unclear-journal":
                self.send("d1", rc=None, PYTHONPATH=str(self.root / "site"), CRASH="before:ledger.json")
                self.assertEqual(self.row("d1")["state"], "verified")  # only the journal knows
            if kind == "sent":
                self.send("d1")
            if plus:
                self.add("d2", "two", "--join", "d1")
            if kind in ("unclear-repaired", "unclear"):
                torn()
            if kind == "dropped":
                self.fleet("drop", "d1", *(["--with-merged"] if plus else []))

        shutil.rmtree(str(self.state))
        self.state.mkdir()
        self.answer_with('{"sent":true,"mid":"first-mid"}')
        make(state)
        self.answer_with('{"sent":true,"mid":"first-mid"}')
        real = json.loads(self.fleet("show", "d1", "--json"))
        word = {"unclear": "delivery-unclear"}.get(state.rstrip("+").split("-")[0], state.rstrip("+"))
        self.assertEqual((real["state"], bool(real.get("merge"))), (word, state.endswith("+")), state)
        kept = self.root / "kept"
        shutil.copytree(str(self.state), str(kept))
        token = (real.get("merge") or {}).get("token", "0" * 12)
        attempt = json.loads(self.fleet("show", "d1", "--json")).get("approval") or "ap-none"
        if state.startswith("unclear"):
            self.tick(int(time.time()) + 2 * HOUR)
            attempt = re.match(r"\[outbox d1 (\S+)\]", self.questions()[-1]["question"]).group(1)
        for verb, allowed in table.items():
            if allowed is None:
                continue
            with self.subTest(state=state, verb=verb):
                shutil.rmtree(str(self.state))
                shutil.copytree(str(kept), str(self.state))
                ok = state in allowed
                args = {"add": ["--chat", "Pat", "--app", "teams", "--thread", "t-1", "--text-file", "-"],
                        "merge": ["--token", token, "--text-file", "-"], "answer": ["not-sent", "--attempt", attempt],
                        "approve": ["--version", "v", "--words", "send 1"],
                        "drop-ask": ["--reason", "moot"], "mark-unsent": ["--reason", "moot"],
                        "drop": ["--with-merged"] if state.endswith("+") else [],
                        # Q793: a staged draft restages only with --replace (test_outbox.sh covers the refusal)
                        "stage": ["--replace"] if word == "staged" else []}.get(verb, [])
                desk = {"preview": "decide", "approve": "decide", "answer": "decide", "snooze": "decide", "send": "outbox", "hand-sent": "outbox",
                        "mark-sent": "human", "mark-unsent": "human"}.get(verb)
                if ok and verb == "approve":
                    card = self.preview("d1")
                    args = ["--version", card["version"], "--words", "send %d" % card["number"]]
                if ok and verb in ("send", "hand-sent"):
                    self.approve("d1")
                rc = 0 if ok else 1
                if not ok and verb == "approve":  # its card was shown, so only the state is left to refuse it
                    self.edit("d1", sendPreview=dict(self.row("d1").get("sendPreview") or {}, version="v"))
                    rc = 4 if word in ("drafted", "stale") else 1  # 4: changed since the card, show a new one
                before = self.tree()
                out = self.fleet(verb, "d1", *args, desk=desk, rc=rc, text="other text")
                if ok:
                    self.assertNotEqual(self.tree(), before)
                else:
                    why = ("a previous attempt is spent" if verb in ("send", "hand-sent") and state in unclear else
                           "aren't combined yet" if state == "drafted+" and verb not in ("answer", "approve") else word)
                    self.assertIn(why, out)  # refused because of the state, not the desk or the usage
                    if verb == "hand-sent" and state not in unclear + ["unclear+", "sent"]:
                        self.only_a_hold_is_new(before, "d1")
                        continue
                    self.assertEqual(self.tree(), before)
        shutil.rmtree(str(kept))

    def only_a_hold_is_new(self, before, mid):
        """A refused hand-sent reports a press that was made: one hold for that text, at most one number, no other byte but copies of the holds."""
        after, holds, numbers = self.tree(), str(self.odir / "holds.json"), str(self.odir / "preview-sequence")
        self.assertNotIn(holds, before)
        row, = json.loads(after.pop(holds))
        self.assertEqual((row["id"], row["sha"], row["reason"]), (mid, self.row(mid)["sha"], "reported"))
        self.assertIn(int(after.pop(numbers, b"0")) - int(before.get(numbers, b"0")), (0, 1))
        copies = str(self.odir / "backups" / "holds-")  # the record is written twice, so its first state is copied
        after = {k: v for k, v in after.items() if k in before or not k.startswith(copies)}
        self.assertEqual(after, {k: v for k, v in before.items() if k != numbers})

    def test_a_merged_away_id_follows_the_state_of_the_draft_that_holds_its_text(self):
        for state in ("open", "unclear", "sent", "dropped"):
            with self.subTest(state):
                mid, guest = state + "-m", state + "-m-2"
                self.merged(mid)
                if state == "unclear":
                    self.answer_with("no answer")
                    self.send(mid, rc=None)
                    self.answer_with('{"sent":true,"mid":"first-mid"}')
                elif state == "sent":
                    self.send(mid)
                elif state == "dropped":
                    self.fleet("drop", mid)
                word = {"open": "verified", "unclear": "delivery-unclear"}.get(state, state)
                self.assertEqual(self.row(mid)["state"], word)
                before, rc = self.tree(), 0 if state == "open" else 1
                for verb in (lambda: self.fleet("recheck", guest, rc=rc),
                             lambda: self.add(guest, "two", "--clear-attachments", thread=mid, chat="Other", rc=rc),
                             lambda: self.add(guest, "two, changed", thread=mid, chat=mid, rc=rc)):
                    out = verb()
                    if rc:
                        self.assertIn(word, out)
                        self.assertEqual(self.tree(), before)
                if not rc:  # control
                    self.assertEqual(len(self.parts(mid)["parts"]), 2)

    def test_repair_leaves_settled_drafts_alone(self):
        self.ready("sent", thread="a", chat="a")
        self.approve("sent")
        self.send("sent")
        for mid in ("gone", "open"):
            self.ready(mid, thread=mid, chat=mid)
            self.approve(mid)
        self.fleet("drop", "gone")
        before = self.ledger()
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write("garbage\n")
        self.fleet("repair-approvals")
        self.assertEqual([self.row(m) == before[m] for m in ("sent", "gone", "open")], [True, True, False])
        self.assertEqual(self.row("open")["state"], "delivery-unclear")

    def test_an_unclear_draft_with_waiting_texts_stays_unclear_until_answered(self):
        self.ready("d1", "one")
        self.approve("d1")
        self.add("d2", "two", "--join", "d1")
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write("garbage\n")
        self.fleet("repair-approvals")
        self.assertIn("answer whether it arrived first", self.combine("d1", "both", rc=1))
        self.tick(int(time.time()) + HOUR)
        attempt = re.match(r"\[outbox d1 (\S+)\]", self.questions()[0]["question"]).group(1)
        self.assertEqual((self.row("d1")["state"], self.inbox("DECIDE", "settled")), ("delivery-unclear", []))
        self.fleet("answer", "d1", "not-sent", "--attempt", attempt, desk="decide")
        self.combine("d1", "both")  # control: after the answer it goes on
        self.assertEqual((self.row("d1")["state"], self.sent()), ("drafted", []))

    # ---- drafts the chat app owns

    def test_one_thread_is_one_chat_however_the_name_is_spelled(self):
        self.whosaid({"id": "w1"}, {"id": "w2", "to": "doe, pat"}, {"id": "w3", "thread_id": "t-3"})
        self.assertEqual(self.dup(), ["w1", "w2"])  # w3 has w1's name and another thread
        self.assertEqual([self.preview(x).get("sameChat") for x in ("w1", "w2", "w3")], [["w2"], ["w1"], None])
        self.assertIn("Other unsent drafts for this chat: w2\n", self.card("w1")[0])
        self.assertNotIn("Other unsent drafts", self.card("w3")[0])
        # The label decides only while a thread id is missing.
        self.whosaid({"id": "w1"}, {"id": "w2", "to": "doe, pat", "thread_id": None}, {"id": "w3", "thread_id": None})
        self.assertEqual(self.dup(), ["w1", "w3"])

    def test_another_app_or_another_thread_is_another_chat(self):
        self.add("d1", "one", app=None, thread="t-1")
        self.add("d2", "two", app=None, thread="t-2")  # the same name: no question, no flag
        self.add("d3", "three", app="messages", thread="t-3")
        self.add("d4", "four", app="teams", thread="t-3")
        self.assertEqual(self.dup(), [])
        out = self.add("d5", "five", app=None, thread="t-1", chat="P. Doe", rc=3)
        self.assertIn("already holds open draft d1", out)
        self.assertIn("Both have the same thread id", out)
        self.assertNotIn("d5", self.ledger())

    def test_a_fleet_draft_for_a_thread_the_chat_app_has_a_draft_for_is_asked_about(self):
        self.whosaid({"id": "w1"})
        out = self.add("d1", "one", chat="P. Doe", rc=3)
        self.assertIn("already holds open draft w1", out)
        self.assertIn("which the chat app owns", out)
        self.assertNotIn("--join", out)
        self.assertIn("the chat app owns that draft", self.add("d1", "one", "--join", "w1", chat="P. Doe", rc=1))
        self.assertEqual({k: m["state"] for k, m in self.ledger().items()}, {"w1": "staged"})
        self.add("m1", "other app", app="messages", chat="Pat Doe")
        self.add("d1", "one", "--separate", chat="P. Doe")
        self.assertEqual(self.dup(), ["d1", "w1"])

    def test_a_superseded_draft_is_not_unsent(self):
        self.whosaid({"id": "w1"})
        self.approve("w1")
        self.whosaid({"id": "w1", "state": "superseded"}, {"id": "w2", "supersedes": "w1"})
        self.assertEqual([self.row(x)["state"] for x in ("w1", "w2")], ["dropped", "staged"])
        self.assertEqual(self.dup(), [])
        t = int(time.time())
        for hours in (5, 30, 60):
            self.tick(t + hours * HOUR)
        reminders = self.inbox("DECIDE", "reminder")
        self.assertTrue(reminders and all("w2" in x and "w1" not in x for x in reminders), reminders)
        self.assertIn("w1 is dropped", self.send("w1", rc=1))
        self.preview("w1", rc=1)
        self.assertEqual(self.sent(), [])
        self.approve("w2")
        self.send("w2")
        self.assertEqual([x["text"] for x in self.sent()], ["Text of w2."])


# One method per case, so the runner can spread them over shards. Each body is a helper above; the case lists are defined once.
def _slug(text):
    return re.sub(r"\W+", "_", text).strip("_")


def _add_cases():
    def make(call, *args):
        return lambda self: call(self, *args)

    def put(name, call, *args):
        method = make(call, *args)
        method.__name__ = name
        setattr(Living, name, method)

    for n, crash in enumerate(Living.CRASH_ADD):
        put("test_a_crash_between_the_steps_of_a_merge_add_" + _slug(crash), Living.crash_in_add, n, crash)
    for crash in Living.CRASH_COMBINE:
        put("test_a_crash_between_the_steps_of_a_merge_combine_" + _slug(crash), Living.crash_in_combine, crash)
    for name in Living.CHANGES:
        put("test_every_change_voids_the_approval_and_a_recheck_does_not_" + name, Living.change_voids_the_approval, name)
    for name in Living.CHANGED_FILE:
        for kind in Living.KINDS:
            put("test_a_changed_file_or_label_voids_a_merged_draft_like_any_other_%s_%s" % (name, kind),
                Living.changed_file_or_label, name, kind)
    for state in Living.STATES:
        put("test_each_verb_against_state_" + _slug(state.replace("+", "_plus")), Living.each_verb_in_state, state)


_add_cases()


if __name__ == "__main__":
    unittest.main(verbosity=2)
