#!/usr/bin/env python3
"""Unsent drafts stay current (issue #492): merging, changed facts, reminders, unclear deliveries, app switches, damage.

Everything runs through bin/fleet with scratch state, a fake chat adapter and a fake copy command. Each claim has a control
that must differ. usage: test_outbox_living.py [unittest args]
"""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from no_host_tick import no_host_tick  # noqa: E402

FLEET = str(HERE.parent / "bin" / "fleet")
HOUR = 3600

# The fake chat: "send" appends to dispatches, "list" prints list.json, both log that they ran.
ADAPTER = r'''
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FIXTURE"])
verb = sys.argv[1]
with (root / "calls").open("a") as f:
    f.write(verb + "\n")
if verb == "send":
    receipt = json.loads(Path(sys.argv[3]).read_text())
    with (root / "dispatches").open("a") as f:
        f.write(json.dumps({"id": sys.argv[2], "text": Path(receipt["body_file"]).read_text()}) + "\n")
    with (root / "files").open("a") as f:
        f.write(json.dumps([Path(x["path"]).read_text() for x in receipt["attachments"]]) + "\n")
    (root / "sending").touch()
    while (root / "hold").exists():
        time.sleep(.02)
    if (root / "signal").exists():
        os.kill(os.getpid(), 9)
    print((root / "receipt").read_text())
    sys.exit(int((root / "rc").read_text()))
if verb == "list":
    if (root / "list-slow").exists():
        time.sleep(120)
    if (root / "list-fails").exists():
        sys.exit(7)
    print((root / "list.json").read_text())
if verb == "copy":
    (root / "clipboard").write_text(Path(sys.argv[2]).read_text())
'''

# Kills the process at one os.replace: CRASH="before:ledger.json" or "after:bodies/". FULL="ledger.json" makes that replace
# fail like a full disk. PAUSE=send holds that verb at its first lock while the file "pause" exists.
SITE = r'''
import errno, fcntl, os, signal, sys, time
full = os.environ.get("FULL")
if full:
    whole = os.replace
    def no_space(src, dst, *a, **k):
        if full in str(dst):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(dst))
        whole(src, dst, *a, **k)
    os.replace = no_space
if os.environ.get("PAUSE"):
    flock, root = fcntl.flock, os.environ["FIXTURE"]
    def held(f, how):
        if sys.argv[0].endswith("fleet_outbox.py") and sys.argv[1:2] == [os.environ["PAUSE"]]:
            open(os.path.join(root, "paused"), "w").close()
            due = time.monotonic() + 30
            while os.path.exists(os.path.join(root, "pause")) and time.monotonic() < due:
                time.sleep(.02)
        return flock(f, how)
    fcntl.flock = held
when, _, part = os.environ.get("CRASH", "").partition(":")
if part:
    real = os.replace
    def replace(src, dst, *a, **k):
        hit = part in str(dst)
        if hit and when == "before":
            os.kill(os.getpid(), signal.SIGKILL)
        real(src, dst, *a, **k)
        if hit and when == "after":
            os.kill(os.getpid(), signal.SIGKILL)
    os.replace = replace
'''


# A command that hangs with a child of its own, and writes down both pids.
HANG = 'sleep 300 &\necho $! >> "$FIXTURE/pids"\necho $$ >> "$FIXTURE/pids"\nwait\n'


class Living(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="outbox-living-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.odir = self.state / "outbox"
        self.config = self.root / "outbox.json"
        (self.root / "adapter.py").write_text(ADAPTER)
        (self.root / "site").mkdir()
        (self.root / "site" / "sitecustomize.py").write_text(SITE)
        self.env = no_host_tick({k: v for k, v in os.environ.items() if k not in (
            "FLEET_ROLE", "FLEET_NAME", "FLEET_BIN", "FLEET_NOW", "FLEET_DECIDE", "FLEET_ROUTE", "TMUX", "TMUX_PANE")},
            str(self.root))
        (self.root / "tmux").mkdir()
        self.env.update(FLEET_STATE=str(self.state), FLEET_OUTBOX_CONFIG=str(self.config), FLEET_OUTBOX_TIMEOUT="20",
                        FIXTURE=str(self.root), TMUX_TMPDIR=str(self.root / "tmux"),
                        FLEET_TMUX_SOCKET="outbox-living-%d" % os.getpid(), PYTHONDONTWRITEBYTECODE="1")
        self.answer_with('{"sent":true,"mid":"first-mid"}')
        (self.root / "list.json").write_text("[]")
        self.configure()

    # ---- helpers

    def configure(self, adapter=True, send=None, **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        cfg = {"switches": {"teams": True, "messages": True},
               "adapter": adapter if isinstance(adapter, dict) else {"list": run + ["list"]} if adapter else {},
               "copy": {"command": run + ["copy", "{body_file}"]},
               "send": {"enabled": True, "snapshot": True, "command": run + ["send", "{id}", "{approval_file}"],
                        "unconfirmed_exit": [3], **(send or {})}}
        cfg.update(top)
        self.config.write_text(json.dumps(cfg))

    def answer_with(self, receipt, rc=0):
        (self.root / "receipt").write_text(receipt)
        (self.root / "rc").write_text(str(rc))

    def argv(self, *args, desk=None):
        cmd = [FLEET, "outbox", *args]
        who = "human" if desk == "human" else "lane:%s:%s" % (desk, (desk or "").upper())
        return [sys.executable, str(HERE / "fleet_as.py"), who, "--"] + cmd if desk else cmd

    def fleet(self, *args, desk=None, rc=0, text=None, **env):
        p = subprocess.run(self.argv(*args, desk=desk), env=dict(self.env, **env), input=text, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        if rc is not None:
            self.assertEqual(p.returncode, rc, "%s: %s" % (args, p.stdout))
        return p.stdout

    def add(self, mid, text, *extra, app="teams", thread="t-1", chat="Pat", rc=0, **env):
        where = (["--app", app] if app else []) + (["--thread", thread] if thread else [])
        return self.fleet("add", mid, "--chat", chat, *where, *extra, "--text-file", "-", text=text, rc=rc, **env)

    def ledger(self):
        return json.loads((self.odir / "ledger.json").read_text())

    def row(self, mid):
        return self.ledger()[mid]

    def edit(self, mid, **fields):
        d = self.ledger()
        d[mid].update(fields)
        (self.odir / "ledger.json").write_text(json.dumps(d))

    def preview(self, mid, rc=0):
        out = self.fleet("preview", mid, desk="decide", rc=rc)
        return json.loads(out) if rc == 0 else out

    def approve(self, mid, rc=0):
        card = self.preview(mid)
        return card, self.fleet("approve", mid, "--version", card["version"], "--words", "send %d" % card["number"],
                                desk="decide", rc=rc)

    def card(self, mid):
        """The card DECIDE shows, and its number."""
        out = self.fleet("preview", mid, "--card", desk="decide")
        return out, int(re.search(r"^Send card: (\d+) ", out, re.M).group(1))

    def typed(self, words, rc=0):
        """What the human types in DECIDE: the queue names the command, and DECIDE runs it."""
        argv = self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--", words]
        p = subprocess.run(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                           timeout=90)
        self.assertEqual(p.returncode, rc, p.stdout)
        route = json.loads(p.stdout) if rc == 0 else {}
        if route.get("run"):
            self.assertEqual(route["run"][:2], ["fleet", "outbox"])
            self.fleet(*route["run"][2:], desk="decide")
        return route or p.stdout

    def ready(self, mid, text="The report is done.\n", **kw):
        self.add(mid, text, **kw)
        self.fleet("verify", mid)

    def send(self, mid, rc=0, **env):
        return self.fleet("send", mid, desk="outbox", rc=rc, **env)

    def lines(self, name):
        path = self.root / name
        return path.read_text().splitlines() if path.exists() else []

    def sent(self):
        return [json.loads(x) for x in self.lines("dispatches")]

    def unclear(self, mid, **kw):
        self.ready(mid, **kw)
        self.approve(mid)
        self.answer_with("no idea", 3)
        self.send(mid)
        self.assertEqual(self.row(mid)["state"], "delivery-unclear")
        return self.row(mid)["approval"]

    def inbox(self, name, kind=""):
        path = self.state / "inbox" / (name + ".jsonl")
        rows = [json.loads(x)["text"] for x in path.read_text().splitlines()] if path.exists() else []
        return [x for x in rows if ("[outbox %s" % kind) in x] if kind else rows

    def tick(self, t=None, rc=0, **env):
        return self.fleet("tick", rc=rc, **(dict(env, FLEET_NOW=str(t)) if t is not None else env))

    def questions(self):
        path = self.state / "decisions.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def decide(self, qid, answer):
        code = "import sys; sys.path.insert(0, %r); import fleet_mesh as m; print(m.t_decision_answer({'id': %r, 'answer': %r}))"
        subprocess.run(self.argv(desk="decide")[:-2]
                       + [sys.executable, "-c", code % (str(HERE.parent / "lib"), qid, answer)], check=True, timeout=60,
                       env=dict(self.env, FLEET_NAME="DECIDE"), stdout=subprocess.DEVNULL)

    def lane(self, name, **row):
        path = self.state / "roster.json"
        d = json.loads(path.read_text()) if path.exists() else {}
        d[name] = {"name": name, "role": "worker", "cli": "test", "status": "live", **row}
        path.write_text(json.dumps(d))

    def parts(self, mid):
        return json.loads(self.fleet("merge", mid, "--json"))

    def combine(self, mid, text, token=None, rc=0, **env):
        return self.fleet("merge", mid, "--token", token or self.parts(mid)["token"], "--text-file", "-", text=text, rc=rc,
                          **env)

    def start(self, *args, desk, signal, **env):
        p = subprocess.Popen(self.argv(*args, desk=desk), env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding="utf-8")
        self.addCleanup(lambda: p.poll() is None and p.kill())
        due = time.monotonic() + 20
        while not (self.root / signal).exists() and p.poll() is None and time.monotonic() < due:
            time.sleep(.02)
        self.assertTrue((self.root / signal).exists(), "the fake adapter never started")
        return p

    # ---- merging

    def test_two_drafts_for_one_thread_become_one_and_no_text_is_lost(self):
        one, two = "First point.\nSecond line\n", "Another point, with ümlauts.\n"
        a, b = self.root / "a.txt", self.root / "b.txt"
        a.write_text("a"), b.write_text("b")
        self.add("d1", one, "--attachment", str(a), FLEET_NAME="lane-a")
        self.assertIn("MERGE d2 into d1", self.add("d2", two, "--attachment", str(b), chat="Pat (work)", FLEET_NAME="lane-b"))
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("drafted", "dropped"))
        shown = self.parts("d1")
        self.assertEqual([(p["id"], p["from"], p["text"]) for p in shown["parts"]],
                         [("d1", "lane-a", one), ("d2", "lane-b", two)])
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
        self.assertEqual((card["id"], card["text"]), ("d1", "Both points.\n"))
        self.send("d1")
        self.assertEqual(self.sent(), [{"id": "d1", "text": "Both points.\n"}])
        # the single texts are still on disk
        kept = [p.read_text() for p in (self.odir / "parts").iterdir()]
        self.assertTrue(one in kept and two in kept)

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
        # control: the exact thread can't be kept apart
        self.assertIn("same teams thread", self.add("again", "two", "--separate", rc=1))
        self.assertIn("MERGE again into d1", self.add("again", "two"))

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
        self.assertEqual(self.sent(), [{"id": "d1", "text": "The report is done.\n"}])
        self.assertEqual((self.row("d1")["state"], self.row("d2")["state"]), ("sent", "drafted"))
        # control: d2 is waiting, so it does take one in
        self.assertIn("MERGE d3 into d2", self.add("d3", "later"))

    def test_an_approval_from_before_a_merge_sends_nothing(self):
        self.ready("d1")
        card, _ = self.approve("d1")
        self.add("d2", "more")
        self.assertIn("aren't combined yet", self.send("d1", rc=1))
        self.combine("d1", "The report is done, and more.\n")
        self.send("d1", rc=1)
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.assertIn("preview", self.fleet("approve", "d1", "--version", card["version"], "--words",
                                             "send %d" % card["number"], desk="decide", rc=1))
        self.assertEqual(self.sent(), [])
        # control: the same steps without a merge in between do send
        self.ready("c1", thread="t-2", chat="Sam")
        self.approve("c1")
        self.send("c1")
        new, _ = self.approve("d1")
        self.assertNotEqual(new["number"], card["number"])
        self.send("d1")
        self.assertEqual([x["id"] for x in self.sent()], ["c1", "d1"])

    def test_a_crash_between_the_steps_of_a_merge(self):
        site = dict(PYTHONPATH=str(self.root / "site"))
        for n, crash in enumerate(("after:bodies/", "after:parts/", "before:ledger.json", "after:ledger.json")):
            with self.subTest(step="add", crash=crash):
                host, new, thread = "h%d" % n, "n%d" % n, "crash-%d" % n
                self.ready(host, "old text", thread=thread, chat=thread)
                self.approve(host)
                self.add(new, "new text", thread=thread, chat=thread, rc=None, CRASH=crash, **site)
                merged = crash == "after:ledger.json"
                self.assertEqual("merge" in self.row(host), merged)
                self.assertEqual((self.odir / "bodies" / (host + ".md")).read_text(), "old text")
                self.add(new, "new text", thread=thread, chat=thread)  # the lane runs its command again
                self.assertEqual([p["text"] for p in self.parts(host)["parts"]], ["old text", "new text"])
                self.send(host, rc=1)
        for crash in ("before:bodies/", "after:bodies/", "before:ledger.json", "after:ledger.json"):
            with self.subTest(step="combine", crash=crash):
                mid = "c" + crash.replace(":", "-").replace("/", "").replace(".", "")
                self.add(mid, "old text", thread=mid, chat=mid)
                self.add(mid + "-2", "new text", thread=mid, chat=mid)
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
        procs = []
        for n in range(6):
            body = self.root / ("body-%d" % n)
            body.write_text("text %d" % n)
            procs.append(subprocess.Popen(self.argv("add", "p%d" % n, "--chat", "Pat", "--app", "teams", "--thread", "t-1",
                                                    "--text-file", str(body)), env=self.env, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, encoding="utf-8"))
        outs = [p.communicate(timeout=60)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * 6, outs)
        waiting = [m["id"] for m in self.ledger().values() if m["state"] == "drafted"]
        self.assertEqual(len(waiting), 1)
        self.assertEqual(sorted(p["text"] for p in self.parts(waiting[0])["parts"]), ["text %d" % n for n in range(6)])
        self.assertEqual(sum("MERGE" in x for x in outs), 5)

    def test_texts_that_arrive_late_or_twice(self):
        self.add("d1", "one")
        self.add("d2", "two")
        token = self.parts("d1")["token"]
        self.assertIn("unchanged", self.add("d2", "two"))
        self.assertEqual(self.parts("d1")["token"], token)
        self.add("d3", "three")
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
        self.add("d2", "two")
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

    def test_every_change_voids_the_approval_and_a_recheck_does_not(self):
        extra = self.root / "file.txt"
        extra.write_text("x")
        changes = {"text": lambda m: self.add(m, "changed", thread=m, chat=m),
                   "destination": lambda m: self.add(m, "The report is done.\n", thread=m, chat="Other " + m),
                   "thread": lambda m: self.add(m, "The report is done.\n", thread=m + "-b", chat=m),
                   "app": lambda m: self.add(m, "The report is done.\n", thread=m, chat=m, app="messages"),
                   "attachment": lambda m: self.add(m, "The report is done.\n", "--attachment", str(extra), thread=m, chat=m)}
        self.configure(send={"apps": ["teams", "messages"]})
        for name, change in changes.items():
            with self.subTest(name):
                self.ready(name, thread=name, chat=name)
                self.approve(name)
                change(name)
                self.send(name, rc=1)
                self.fleet("verify", name)
                self.assertIn("draft changed", self.send(name, rc=1))
        self.assertEqual(self.sent(), [])
        self.ready("same", thread="same", chat="same")
        self.approve("same")
        self.fleet("recheck", "same")
        self.send("same")
        self.assertEqual(len(self.sent()), 1)

    def files(self):
        return [json.loads(x) for x in self.lines("files")]

    def merged(self, mid, *extra):
        """mid and mid-2 combined into mid, verified and approved."""
        self.add(mid, "one", *extra, thread=mid, chat=mid)
        self.add(mid + "-2", "two", thread=mid, chat=mid)
        self.combine(mid, "one and two")
        self.fleet("verify", mid)
        self.approve(mid)

    def test_a_changed_file_or_label_voids_a_merged_draft_like_any_other(self):
        wrong, right = self.root / "wrong.pdf", self.root / "right.pdf"
        wrong.write_text("wrong"), right.write_text("right")
        old, new = ("--attachment", str(wrong)), ("--attachment", str(right))
        # name: (add arguments, label, the files that go out after a fresh preview)
        cases = {"file": (new, None, ["right"]), "clear": (("--clear-attachments",), None, []),
                 "label": ((), "Other", ["wrong"]), "bytes": (None, None, ["changed"]), "same": ((), None, None)}
        for name, (extra, label, files) in cases.items():
            for kind in ("merged", "single"):
                mid = "%s-%s" % (name, kind)
                with self.subTest(mid):
                    wrong.write_text("wrong")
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
                        continue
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
        self.add("d2", "two", *use("b", "both"))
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

    def test_a_replaced_file_does_not_come_back_with_the_combined_text(self):
        path = {name: self.root / (name + ".txt") for name in "abc"}
        for name in path:
            path[name].write_text(name)
        self.add("d1", "one", "--attachment", str(path["a"]))
        self.add("d2", "two", "--attachment", str(path["b"]))
        self.combine("d1", "both")
        self.assertEqual(self.row("d1")["attachments"], [str(path["a"]), str(path["b"])])  # control: b was there
        self.add("d3", "three")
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
        self.add("d2", "two")
        lost, = [p for p in (self.odir / "parts").iterdir() if p.read_text() == "two"]
        lost.unlink()
        self.assertIn("cannot read the text of d2", self.fleet("merge", "d1", rc=1))
        self.add("d2", "two")
        self.assertEqual([p["text"] for p in self.parts("d1")["parts"]], ["one", "two"])

    # ---- which state allows which verb

    def tree(self):
        """Everything a verb could write: the outbox, inboxes, decisions and what the fake chat and clipboard got."""
        found = {}
        for top in (self.odir, self.state / "inbox"):
            found.update({str(p): p.read_bytes() for p in top.rglob("*") if p.is_file()})
        for p in (self.state / "decisions.jsonl", *(self.root / n for n in ("calls", "dispatches", "clipboard"))):
            found[str(p)] = p.read_bytes() if p.exists() else None
        return found

    def test_each_verb_against_each_state(self):
        every = "drafted verified staged stale".split()
        # verb: the states that allow it. "+" means: other texts wait to be combined.
        unclear = ["unclear", "unclear-journal", "unclear-repaired"]
        table = {"add": every + ["drafted+"], "recheck": every + ["drafted+"], "merge": ["drafted+"],
                 "verify": ["drafted", "stale", "verified"], "stage": ["verified", "staged"], "copy": ["verified", "staged"],
                 "preview": ["verified", "staged"], "approve": ["verified", "staged"], "send": ["verified", "staged"],
                 "mark-sent": every + unclear, "drop": every + unclear + ["drafted+"], "answer": unclear + ["unclear+"],
                 "repair-approvals": None}
        code = ("import json, sys; sys.path.insert(0, %r); import fleet_outbox as o; "
                "print(json.dumps([sorted(o.VERBS), o.STATES]))" % str(HERE.parent / "lib"))
        verbs, states = json.loads(subprocess.check_output([sys.executable, "-c", code], env=self.env, timeout=30))
        self.assertEqual(sorted(table), verbs)
        usage = self.fleet("--help")
        commands = set(re.search(r"\{([a-z,-]+)\}", usage).group(1).split(","))
        reads = {"ll", "show", "log", "config", "switches", "status"}
        self.assertEqual(commands - set(table), reads | {"sync", "tick"})  # a new verb must be put in one of the lists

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
                self.add("d2", "two")
            if kind in ("unclear-repaired", "unclear"):
                torn()
            if kind == "dropped":
                self.fleet("drop", "d1", *(["--with-merged"] if plus else []))

        names = every + unclear + ["sent", "dropped", "drafted+", "unclear+", "dropped+"]
        self.assertEqual({n.rstrip("+").split("-")[0] for n in names}, set(states) | {"unclear"})
        for state in names:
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
                            "drop": ["--with-merged"] if state.endswith("+") else []}.get(verb, [])
                    desk = {"preview": "decide", "approve": "decide", "answer": "decide", "send": "outbox",
                            "mark-sent": "human"}.get(verb)
                    if ok and verb == "approve":
                        card = self.preview("d1")
                        args = ["--version", card["version"], "--words", "send %d" % card["number"]]
                    if ok and verb == "send":
                        self.approve("d1")
                    before = self.tree()
                    out = self.fleet(verb, "d1", *args, desk=desk, rc=0 if ok else 1, text="other text")
                    if ok:
                        self.assertNotEqual(self.tree(), before)
                    else:
                        why = ("a previous attempt is spent" if verb == "send" and state in unclear else
                               "aren't combined yet" if state == "drafted+" and verb != "answer" else word)
                        self.assertIn(why, out)  # refused because of the state, not the desk or the usage
                        self.assertEqual(self.tree(), before)
            shutil.rmtree(str(kept))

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
        self.add("d2", "two")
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

    # ---- reminders

    def old(self, mid, t, text="waiting", **kw):
        self.add(mid, text, thread=mid, chat=kw.pop("chat", mid), **kw)
        self.edit(mid, createdAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)))

    def test_reminders_at_four_hours_then_daily(self):
        t = int(time.time())
        self.lane("lane-a")
        self.old("d1", t, FLEET_NAME="lane-a")
        self.tick(t + 3 * HOUR)
        self.assertEqual((self.inbox("lane-a"), self.inbox("DECIDE")), ([], []))
        self.tick(t + 4 * HOUR - 600)
        self.assertEqual((len(self.inbox("lane-a", "refresh")), self.inbox("DECIDE")), (1, []))
        self.tick(t + 4 * HOUR - 60)
        self.assertEqual((len(self.inbox("lane-a", "refresh")), self.inbox("DECIDE")), (1, []))
        self.fleet("recheck", "d1", FLEET_NAME="lane-a", FLEET_NOW=str(t + 4 * HOUR - 30))
        for _ in range(3):  # every tick is a new process
            self.tick(t + 4 * HOUR)
        line = self.inbox("DECIDE", "reminder")
        self.assertEqual(len(line), 1)
        self.assertIn("rechecked", line[0])
        self.assertNotIn("not rechecked", line[0])
        self.assertNotIn("waiting\n", line[0])
        self.tick(t + 27 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 28 * HOUR)            # the owner is asked, doesn't answer
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 28 * HOUR + 901)
        line = self.inbox("DECIDE", "reminder")
        self.assertEqual(len(line), 2)
        self.assertIn("not rechecked by lane-a", line[1])
        self.fleet("drop", "d1")
        self.tick(t + 90 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    def test_a_gone_or_parked_owner_is_not_reopened_and_drafts_share_a_line(self):
        t = int(time.time())
        self.lane("parked-lane", status="parked")
        self.old("d1", t, FLEET_NAME="parked-lane")
        self.old("d2", t, FLEET_NAME="gone-lane")
        self.old("young", t + 3 * HOUR)
        self.tick(t + 5 * HOUR)
        line = self.inbox("DECIDE", "reminder")
        self.assertEqual(len(line), 1)
        for want in ("2 unsent", "not rechecked by parked-lane", "not rechecked by gone-lane"):
            self.assertIn(want, line[0])
        self.assertNotIn("young", line[0])
        self.assertEqual(self.inbox("parked-lane"), [])

    def test_ticks_at_once_crashes_and_lost_state_never_double_a_line(self):
        t = int(time.time())
        self.old("d1", t)
        at = dict(self.env, FLEET_NOW=str(t + 5 * HOUR))
        procs = [subprocess.Popen(self.argv("tick"), env=at, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                 for _ in range(6)]
        self.assertEqual([p.wait(60) for p in procs], [0] * 6, [p.stdout.read() for p in procs])
        for p in procs:
            p.stdout.close()
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        # killed after the delivery, before it was noted
        saved = json.loads((self.odir / "living.json").read_text())
        key = self.inbox("DECIDE", "reminder")[0].split("]")[0].split()[-1]
        rec = saved["drafts"]["d1"]
        saved["out"][key] = {"to": "DECIDE", "apply": {"remind": {"d1": dict(rec)}}}
        saved["drafts"]["d1"] = dict(rec, next=t + 4 * HOUR, count=0)
        (self.odir / "living.json").write_text(json.dumps(saved))
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        # control: killed before the delivery, so the line is still owed
        saved["out"] = {"0000000000": saved["out"][key]}
        (self.odir / "living.json").write_text(json.dumps(saved))
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)
        for damage in (lambda p: p.unlink(), lambda p: p.write_text("{torn")):
            damage(self.odir / "living.json")
            self.tick(t + 6 * HOUR)
            self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    def test_a_moved_clock_and_days_without_a_tick(self):
        t = int(time.time())
        self.old("d1", t)
        self.tick(t + 24 * HOUR * 9)                # nine days without a tick: one line, no catch-up
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 24 * HOUR * 9 + 60)
        self.tick(t + 5 * HOUR)                     # the clock moves back: no line now
        self.tick(t + 28 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)
        self.tick(t + 30 * HOUR)                    # and the next one is a day later, not in nine days
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 2)

    # ---- unclear deliveries

    def test_an_unclear_delivery_is_checked_and_asked_once_and_never_sent_again(self):
        self.ready("other", thread="t-9", chat="Sam")
        self.tick()
        self.assertEqual(self.lines("calls"), [])   # nothing due: no adapter call
        this = self.unclear("d1")
        for _ in range(3):
            self.tick()
        self.assertEqual(self.lines("calls"), ["send", "list"])
        asked = self.questions()
        self.assertEqual([q["status"] for q in asked], ["open"])
        self.assertIn("d1 " + this, asked[0]["question"])
        self.assertNotIn("The report is done", asked[0]["question"])
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        self.assertIn("spent", self.send("d1", rc=1))
        self.preview("d1", rc=1)
        self.fleet("copy", "d1", rc=1)
        self.assertEqual(len(self.sent()), 1)
        # control: the chat shows the other one, so nobody is asked about it
        self.approve("other")
        self.answer_with("no idea", 3)
        self.send("other")
        (self.root / "list.json").write_text(json.dumps([{"id": "other", "state": "sent", "messageId": "m-9"}]))
        self.tick()
        self.assertEqual((self.row("other")["state"], len(self.questions())), ("sent", 1))

    def test_the_answer_not_sent_needs_a_new_preview_and_send(self):
        this = self.unclear("d1")
        number = self.row("d1")["sendPreview"]["number"]
        self.tick()
        self.fleet("answer", "d1", "not-sent", "--attempt", this, rc=1)  # only DECIDE relays an answer
        self.decide(self.questions()[0]["id"], "b")
        self.tick()
        m = self.row("d1")
        self.assertEqual((m["state"], "sendPreview" in m), ("verified", False))
        self.assertEqual(len(self.sent()), 1)
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        self.send("d1", rc=1)
        card, _ = self.approve("d1")
        self.assertGreater(card["number"], number)
        self.send("d1")
        self.assertEqual((len(self.sent()), self.row("d1")["state"]), (2, "sent"))
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 2)

    def test_the_answer_sent_closes_it_and_other_words_change_nothing(self):
        for mid, words, state in (("d1", "a", "sent"), ("d2", "no idea, ask them", "delivery-unclear")):
            self.unclear(mid, thread=mid, chat=mid)
            self.tick()
            self.decide(self.questions()[-1]["id"], words)
            self.tick()
            self.tick()
            self.assertEqual(self.row(mid)["state"], state)
        self.assertEqual((len(self.sent()), len(self.questions())), (2, 2))
        this = self.row("d2")["approval"]
        self.assertIn("d2 is sent", self.fleet("answer", "d2", "sent", "--attempt", this, desk="decide"))

    def test_the_answer_typed_for_the_card_settles_the_draft_and_its_question(self):
        for mid, words, state in (("d1", "sent %d", "sent"), ("d2", "not sent %d", "verified")):
            with self.subTest(words):
                this = self.unclear(mid, thread=mid, chat=mid)
                self.tick()
                asked = self.questions()[-1]
                self.assertEqual((asked["status"], asked["sendApproval"], "outboxDraftId" in asked), ("open", False, False))
                out, number = self.card(mid)
                self.assertIn("delivery unclear", out)
                self.assertEqual(self.typed(words % number)["run"][-1], this)
                self.assertEqual((self.row(mid)["state"], self.questions()[-1]["status"]), (state, "answered"))
                self.tick()
                self.assertEqual((self.row(mid)["state"], self.inbox("DECIDE", "settled")), (state, []))
        self.assertEqual((len(self.sent()), len(self.questions())), (2, 2))

    def test_an_answer_about_an_older_attempt_changes_nothing(self):
        first = self.unclear("d1")
        self.tick()
        out = self.fleet("answer", "d1", "not-sent", "--attempt", first, desk="decide")
        self.assertIn("new preview", out)
        self.assertEqual(self.questions()[0]["status"], "answered")
        for state in ("verified", "delivery-unclear"):
            for words in ("sent", "not-sent"):
                with self.subTest(state=state, words=words):
                    before = self.row("d1")
                    self.assertEqual(before["state"], state)
                    self.assertIn("older attempt", self.fleet("answer", "d1", words, "--attempt", first, desk="decide", rc=1))
                    self.assertEqual(self.row("d1"), before)
            if state == "verified":
                self.approve("d1")
                self.send("d1")
        self.tick()
        self.assertEqual([q["status"] for q in self.questions()], ["answered", "open"])
        second = self.row("d1")["approval"]
        self.assertNotEqual(first, second)
        self.fleet("answer", "d1", "sent", "--attempt", second, desk="decide")  # control
        self.assertEqual(self.row("d1")["state"], "sent")

    def test_a_late_message_id_closes_the_draft_before_the_new_send(self):
        this = self.unclear("d1")
        self.fleet("answer", "d1", "not-sent", "--attempt", this, desk="decide")
        self.approve("d1")
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "sent", "messageId": "late"}]))
        self.fleet("sync")
        self.assertEqual((self.row("d1")["state"], self.row("d1")["messageId"]), ("sent", "late"))
        self.send("d1", rc=1)
        self.assertEqual(len(self.sent()), 1)

    def test_a_late_message_id_while_the_new_send_runs(self):
        for mid, receipt, rc in (("ok", '{"sent":true,"mid":"second-mid"}', 0), ("unclear", "no idea", 3)):
            with self.subTest(mid):
                this = self.unclear(mid, thread=mid, chat=mid)
                self.fleet("answer", mid, "not-sent", "--attempt", this, desk="decide")
                self.approve(mid)
                self.answer_with(receipt, rc)
                (self.root / "sending").unlink()
                (self.root / "hold").touch()
                before = len(self.sent())
                p = self.start("send", mid, desk="outbox", signal="sending")
                (self.root / "list.json").write_text(json.dumps([{"id": mid, "state": "sent", "messageId": "late-" + mid}]))
                self.fleet("sync")
                self.assertEqual(self.row(mid)["state"], "sent")
                (self.root / "hold").unlink()
                out, _ = p.communicate(timeout=30)
                self.assertEqual(self.row(mid)["state"], "sent")
                double = "went out twice" if rc == 0 else "may have gone out twice"
                self.assertIn(double, out)
                self.assertIn(double + ": message late-" + mid, self.inbox("DECIDE", "result")[-1])
                self.assertIn("sent-twice", self.fleet("log"))
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before + 1)

    def test_a_late_message_id_after_the_text_changed_keeps_the_new_text(self):
        this = self.unclear("d1")
        self.fleet("answer", "d1", "not-sent", "--attempt", this, desk="decide")
        self.add("d1", "A different text.")
        self.fleet("verify", "d1")
        self.approve("d1")
        (self.root / "list.json").write_text(json.dumps([{"id": "d1", "state": "sent", "messageId": "late"}]))
        self.fleet("sync")
        self.assertEqual(self.row("d1")["state"], "stale")
        self.send("d1", rc=1)
        self.fleet("verify", "d1")
        self.assertIn("draft changed", self.send("d1", rc=1))
        self.assertEqual(self.preview("d1")["earlierTextSent"], ["d1"])
        self.assertEqual(len(self.sent()), 1)

    def test_a_late_id_of_a_different_text_while_the_new_send_runs(self):
        for mid, receipt, rc in (("ok", '{"sent":true,"mid":"second-mid"}', 0), ("unclear", "no idea", 3), ("failed", "no", 9)):
            with self.subTest(mid):
                this = self.unclear(mid, thread=mid, chat=mid)
                self.fleet("answer", mid, "not-sent", "--attempt", this, desk="decide")
                self.add(mid, "A different text.", thread=mid, chat=mid)
                self.fleet("verify", mid)
                self.approve(mid)
                self.answer_with(receipt, rc)
                (self.root / "sending").unlink()
                (self.root / "hold").touch()
                p = self.start("send", mid, desk="outbox", signal="sending")
                (self.root / "list.json").write_text(json.dumps([{"id": mid, "state": "sent", "messageId": "late-" + mid}]))
                self.assertIn("WARN", self.fleet("sync"))
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")  # this attempt isn't settled by the old id
                (self.root / "hold").unlink()
                out, _ = p.communicate(timeout=30)
                self.assertIn("went out twice" if rc == 0 else "may have gone out twice" if rc == 3 else
                              "It may have gone out twice", out)
                self.assertIn("late-" + mid, out)
                self.assertRegex(self.inbox("DECIDE", "result")[-1], "gone? out twice|went out twice")
                self.fleet("sync")  # the old row is still listed
                rows = [x for x in json.loads(self.fleet("log", "--json")) if x["id"] == mid]
                twice = [x["messageId"] for x in rows if x["event"] == ("sent-twice" if rc == 0 else "maybe-sent-twice")]
                self.assertEqual(twice, ["late-" + mid])
                self.assertEqual([x["event"] for x in rows].count("sent-earlier-text"), 1)
                m = self.row(mid)
                self.assertEqual((m["state"], m.get("messageId")),
                                 ("sent", "second-mid") if rc == 0 else ("delivery-unclear", None))

    def test_a_late_id_for_a_draft_that_was_merged_away(self):
        for state in ("sent", "dropped"):
            with self.subTest(state):
                host, gone = state, state + "-2"
                self.merged(host)
                self.send(host) if state == "sent" else self.fleet("drop", host)
                own = self.row(host).get("messageId")
                (self.root / "list.json").write_text(json.dumps([{"id": gone, "state": "sent", "messageId": "late-" + gone}]))
                out = self.fleet("sync")
                self.assertTrue("WARN" in out and "late-" + gone in out, out)
                self.assertNotIn("WARN", self.fleet("sync"))  # once
                rows = [x for x in json.loads(self.fleet("log", "--json")) if x["event"] == "sent-earlier-text"]
                self.assertEqual([x["messageId"] for x in rows if x["id"] == gone], ["late-" + gone])
                m = self.row(host)
                self.assertEqual((m["state"], m.get("messageId"), m["sentOutside"]), (state, own, {gone: "late-" + gone}))
        # the merged draft's own first text, found after the combined one was sent
        (self.root / "list.json").write_text(json.dumps([{"id": "sent", "state": "sent", "messageId": "late-own"}]))
        self.assertIn("late-own", self.fleet("sync"))
        self.assertEqual(self.row("sent")["messageId"], "first-mid")

    def test_two_crashes_in_a_row_leave_a_draft_that_can_go_on(self):
        self.ready("d1")
        self.approve("d1")
        crash = dict(PYTHONPATH=str(self.root / "site"), CRASH="before:ledger.json")
        self.send("d1", rc=None, **crash)
        self.tick(int(time.time()) + HOUR)
        this = re.match(r"\[outbox d1 (\S+)\]", self.questions()[0]["question"]).group(1)
        # the tick must not have repaired the ledger: this is the crash before any write
        self.edit("d1", state="verified")
        self.fleet("answer", "d1", "not-sent", "--attempt", this, desk="decide", rc=None, **crash)
        shown = [json.loads(self.fleet("show", "d1", "--json")) for _ in range(2)]
        self.assertEqual(shown[0], shown[1])
        self.assertEqual((shown[0]["state"], self.sent()), ("verified", []))
        self.assertIn("show the current preview", self.send("d1", rc=1))
        self.approve("d1")
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_three_facts_make_a_confirmed_non_delivery(self):
        proof = '{"ok":false,"sent":false}'
        cases = (("all", "log line\n" + proof, 4, False, "verified"), ("code", proof, 5, False, "delivery-unclear"),
                 ("signal", proof, 4, True, "delivery-unclear"), ("no-json", "refused", 4, False, "delivery-unclear"),
                 ("half", '{"ok":false}', 4, False, "delivery-unclear"),
                 ("not-last", proof + "\ndone", 4, False, "delivery-unclear"),
                 ("truthy", '{"ok":0,"sent":false}', 4, False, "delivery-unclear"))
        self.configure(send={"not_delivered_exit": [4]})
        for mid, receipt, rc, signal, state in cases:
            with self.subTest(mid):
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                self.answer_with(receipt, rc)
                (self.root / "signal").touch() if signal else None
                self.send(mid, rc=1)
                (self.root / "signal").unlink() if signal else None
                self.assertEqual(self.row(mid)["state"], state)
                self.assertIn("(%s): %s" % (mid, "not sent" if state == "verified" else "unclear"),
                              self.inbox("DECIDE", "result")[-1])
                before = len(self.sent())
                self.send(mid, rc=1)
                self.assertEqual(len(self.sent()), before)
        # control: without the setting the same proof stays unclear
        self.configure()
        self.ready("off", thread="off", chat="off")
        self.approve("off")
        self.answer_with(proof, 4)
        self.send("off", rc=1)
        self.assertEqual(self.row("off")["state"], "delivery-unclear")

    def test_a_check_that_fails_is_tried_again_before_anybody_is_asked(self):
        self.unclear("d1")
        t = int(time.time())
        (self.root / "list-fails").touch()
        self.tick(t)
        self.tick(t + 600)
        self.assertEqual(self.questions(), [])
        self.tick(t + 1801)
        self.assertEqual(len(self.questions()), 1)
        self.assertIn("couldn't be checked", self.questions()[0]["question"])
        # a tick killed after asking finds its question again
        state = json.loads((self.odir / "living.json").read_text())
        state["questions"] = {}
        (self.odir / "living.json").write_text(json.dumps(state))
        (self.root / "list-fails").unlink()
        self.tick(t + 1900)
        self.assertEqual(len(self.questions()), 1)

    def test_drafts_repaired_in_the_same_second_are_each_asked_about(self):
        for mid in ("d1", "d2", "pending"):
            self.ready(mid, thread=mid, chat=mid)
            self.approve(mid)
        self.add("more", "another text", thread="pending", chat="pending")
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write("garbage\n")
        self.fleet("repair-approvals")
        stamp = "2026-01-01T00:00:00Z"
        for mid in ("d1", "d2", "pending"):
            self.assertEqual(self.row(mid)["state"], "delivery-unclear")
            self.edit(mid, updatedAt=stamp)
        self.tick()
        self.tick()
        asked = {q["question"].split()[1]: q for q in self.questions()}
        self.assertEqual((sorted(asked), len(self.questions())), (["d1", "d2", "pending"], 3))
        for mid, words in (("d1", "a"), ("d2", "b"), ("pending", "a")):
            self.decide(asked[mid]["id"], words)
        self.tick()
        self.assertEqual([self.row(x)["state"] for x in ("d1", "d2", "pending")], ["sent", "verified", "drafted"])
        # what waited beside the text that went out is still there
        self.assertEqual([p["text"] for p in self.parts("pending")["parts"]], ["The report is done.\n", "another text"])
        self.assertIn("already went out", self.fleet("merge", "pending"))
        self.assertEqual(self.sent(), [])

    def test_odd_adapter_types_are_not_damage(self):
        (self.root / "list.json").write_text(json.dumps([
            {"id": 7, "chat": 42, "from": {"x": 1}, "state": "drafted"}, {"id": "ok", "chat": "Pat", "state": "drafted"}]))
        self.fleet("sync")
        t = int(time.time())
        self.tick(t + 5 * HOUR)
        self.assertEqual((sorted(self.ledger()), self.inbox("ROUTE")), (["7", "ok"], []))
        self.assertEqual(self.inbox("DECIDE", "reminder")[0].count("not rechecked, no owner"), 2)

    # ---- switches and the copy

    def test_switches_are_off_by_default_and_name_the_setting(self):
        cfg = json.loads(self.config.read_text())
        for value in (None, {}, {"teams": "true"}, {"teams": 1}, {"messages": True}):
            with self.subTest(value=value):
                if value is None:
                    cfg.pop("switches")
                else:
                    cfg["switches"] = value
                self.config.write_text(json.dumps(cfg))
                rows = {x["app"]: x for x in json.loads(self.fleet("switches", "--json"))}
                self.assertEqual((rows["teams"]["switch"], rows["teams"]["way"]), (False, "copy"))
                self.assertIn("switches.teams", rows["teams"]["reason"])
        self.assertIn("no send adapter for messages", rows["messages"]["reason"])  # on, but nothing can send it
        self.assertEqual((rows["messages"]["switch"], rows["messages"]["way"]), (True, "copy"))
        self.assertEqual([rows[x]["way"] for x in ("email", "slack")], ["copy", "copy"])
        self.ready("d1")
        self.assertEqual(self.preview("d1")["delivery"]["way"], "copy")
        self.assertIn("switches.teams", self.approve("d1", rc=1)[1])
        self.configure()
        self.assertEqual(json.loads(self.fleet("switches", "--json"))[0]["way"], "send")
        self.approve("d1")
        self.assertEqual(self.sent(), [])  # a switch sends nothing

    def test_a_switch_turned_off_between_approval_and_send(self):
        self.ready("d1")
        self.approve("d1")
        self.configure(switches={"teams": False, "messages": True})
        self.assertIn("switches.teams", self.send("d1", rc=1))
        self.assertEqual((self.sent(), self.row("d1")["state"]), ([], "verified"))
        self.configure()
        self.assertEqual(self.sent(), [])
        self.send("d1")  # control: on again, the approval was never spent
        self.assertEqual(len(self.sent()), 1)

    def test_a_switch_turned_off_after_send_has_started(self):
        site = dict(PYTHONPATH=str(self.root / "site"), PAUSE="send")
        for mid, off in (("off", True), ("control", False)):
            with self.subTest(mid):
                self.ready(mid, thread=mid, chat=mid)
                self.approve(mid)
                (self.root / "paused").unlink(missing_ok=True)
                (self.root / "pause").touch()
                p = self.start("send", mid, desk="outbox", signal="paused", **site)
                if off:
                    self.configure(switches={"teams": False, "messages": True})
                (self.root / "pause").unlink()
                out, _ = p.communicate(timeout=40)
                self.assertEqual(p.returncode, 1 if off else 0, out)
                self.assertEqual([x["id"] for x in self.sent()], [] if off else [mid])
                if off:
                    self.assertIn("switches.teams", out)
                    self.assertEqual(self.row(mid)["state"], "verified")
                    self.configure()

    def test_the_copy(self):
        extra = self.root / "plan.txt"
        extra.write_text("x")
        self.add("d1", "Hi **there**\n", "--attachment", str(extra))
        self.fleet("copy", "d1", rc=1)  # not verified
        self.fleet("verify", "d1")
        self.approve("d1")
        out = self.fleet("copy", "d1")
        self.assertEqual((self.root / "clipboard").read_text(), "Hi **there**\n")
        self.assertIn("attach by hand: plan.txt", out)
        self.assertIn("draft changed", self.send("d1", rc=1))  # the human may have pasted it already
        self.assertEqual(self.sent(), [])
        self.assertIn("copied", self.fleet("ll"))
        self.fleet("mark-sent", "d1", desk="human")
        self.fleet("copy", "d1", rc=1)
        for mid, app in (("mail", "email"), ("none", None)):
            self.ready(mid, "for " + mid, app=app, thread=None, chat=mid)
            self.fleet("copy", mid)
            self.assertEqual((self.root / "clipboard").read_text(), "for " + mid)

    def test_a_copied_draft_is_closed_with_the_number_of_its_card(self):
        for mid, on in (("off", False), ("on", True)):  # a draft the fleet could send may be pasted by hand too
            with self.subTest(mid):
                self.configure(switches={"teams": on})
                self.ready(mid, thread=mid, chat=mid)
                self.assertIn("type sent NUMBER in DECIDE", self.fleet("copy", mid))  # no card was shown yet
                _, number = self.card(mid)
                self.assertIn("type sent %d in DECIDE" % number, self.fleet("copy", mid))
                if on:  # a card shown after the copy has a new number, and says what to type
                    out, number = self.card(mid)
                    self.assertIn("If you already pasted and sent it, type sent %d instead" % number, out)
                self.assertIsNone(self.typed("not sent %d" % number)["run"])
                self.assertEqual(self.row(mid)["state"], "verified")
                self.typed("sent %d" % number)
                self.assertEqual((self.row(mid)["state"], self.row(mid)["sentBy"]), ("sent", "decide"))
        # controls, with the switch on: never copied, and copied before the text changed
        self.ready("d1")
        self.typed("sent %d" % self.card("d1")[1], rc=1)
        self.fleet("copy", "d1")
        self.add("d1", "Another text.")
        self.fleet("verify", "d1")
        out, number = self.card("d1")
        self.assertNotIn("already pasted", out)
        self.typed("sent %d" % number, rc=1)
        self.assertEqual((self.row("d1")["state"], self.sent()), ("verified", []))

    def test_the_built_in_copy_makes_rich_text(self):
        fake = self.root / "bin"
        fake.mkdir()
        (fake / "osascript").write_text('#!/bin/sh\ncat > "$FIXTURE/script"\ncat "$4" > "$FIXTURE/html"\ncat "$5" > "$FIXTURE/plain"\n')
        (fake / "osascript").chmod(0o755)
        self.configure(copy={})
        text = "See [#4](https://example.invalid/a?b=1&c=2) **now** `a<b`\n\n- one\n- two\n"
        self.ready("d1", text)
        path = str(fake) + os.pathsep + self.env["PATH"]
        if sys.platform != "darwin":
            self.assertIn("copy.command", self.fleet("copy", "d1", rc=1, PATH=path))
            return
        self.fleet("copy", "d1", PATH=path)
        page = (self.root / "html").read_text()
        for want in ('<a href="https://example.invalid/a?b=1&amp;c=2">#4</a>', "<b>now</b>", "<code>a&lt;b</code>",
                     "<ul><li>one</li><li>two</li></ul>"):
            self.assertIn(want, page)
        self.assertEqual((self.root / "plain").read_text(), text)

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
        self.assertEqual(sorted(p.name for p in (self.state / "inbox").iterdir() if p.suffix == ".jsonl"), ["DECIDE.jsonl"])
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

    def script(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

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

    def alive(self, pids):
        running = []
        for pid in pids:
            stat = subprocess.run(["ps", "-o", "stat=", "-p", pid], stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()
            if stat and not stat.startswith("Z"):
                running.append(pid)
        return running

    def test_a_stopped_adapter_leaves_no_process_behind(self):
        # no exec, and a command after the sleep: the shell stays the parent of what hangs
        hang = self.script("hang.sh", 'sleep 300 &\necho $! >> "$FIXTURE/pids"\necho $$ >> "$FIXTURE/pids"\nwait\necho late\n')

        def clean():
            for pid in self.alive(self.lines("pids")):
                os.kill(int(pid), signal.SIGKILL)

        self.addCleanup(clean)
        self.unclear("d1")
        self.configure(adapter={"list": [hang]})
        self.assertIn("was stopped", self.tick())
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

    # ---- drafts the chat app owns

    def whosaid(self, *rows):
        """The adapter lists these drafts; `show` finds each by its id."""
        run = [sys.executable, "-c", "import json,sys; d=json.load(open(sys.argv[1])); "
               "print(json.dumps(next(x for x in d if x['id']==sys.argv[2]) if sys.argv[2:] else d))", str(self.root / "list.json")]
        self.configure(adapter={"format": "whosaid", "list": run, "show": run + ["{id}"]})
        (self.root / "list.json").write_text(json.dumps([
            dict({"state": "staged", "to": "Pat Doe", "thread_id": "t-1", "text": "Text of %s." % x["id"], "content_hash": x["id"] * 8,
                  "pages": [], "mentions": []}, **x) for x in rows]))
        self.fleet("sync")

    def dup(self):
        return sorted(m["id"] for m in json.loads(self.fleet("ll", "--json")) if "dup-chat" in m["flags"])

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
        self.add("d2", "two", thread="b", chat="B")
        odd = self.odir / "send-aaaaaaaa"
        odd.mkdir()
        os.mkfifo(odd / ".lease")
        self.edit("d1", sendSnapshot=odd.name)
        for args in (("ll",), ("show", "d1"), ("show", "d2"), ("tick",)):
            with self.subTest(args):
                p = subprocess.run(self.argv(*args), env=self.env, capture_output=True, text=True, timeout=20)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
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

    def stopped(self, argv, *sent, ignored=(), **env):
        """Start it, wait until its hanging command runs, send the signals, and give its exit code and the pids left."""
        before = len(self.lines("pids"))
        p = subprocess.Popen(argv, env=dict(self.env, **env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             preexec_fn=lambda: [signal.signal(x, signal.SIG_IGN) for x in ignored])
        self.addCleanup(lambda: p.poll() is None and p.kill())
        due = time.monotonic() + 20
        while len(self.lines("pids")) < before + 2 and time.monotonic() < due:
            time.sleep(.05)
        self.assertEqual(len(self.alive(self.lines("pids"))), 2)  # control: until the signal both run
        self.while_it_runs()
        for x in sent:
            p.send_signal(x)
        rc = p.wait(timeout=10)
        due = time.monotonic() + 5
        while self.alive(self.lines("pids")) and time.monotonic() < due:
            time.sleep(.05)
        return rc, self.alive(self.lines("pids"))

    def while_it_runs(self):
        pass

    def hook(self, code):
        """Code that every Python under this `fleet` runs first, to send a signal at one exact moment."""
        folder = self.root / "hook"
        folder.mkdir(exist_ok=True)
        (folder / "sitecustomize.py").write_text("import json, os, signal, time\n" + code)
        return {"PYTHONPATH": str(folder)}

    # The second signal arrives when the cleanup is about to end the command's process group.
    SECOND = ("real = os.killpg\n"
              "def killpg(*a):\n"
              "    open(os.environ['FIXTURE'] + '/second', 'a').write('x\\n')\n"
              "    os.kill(os.getpid(), signal.SIGTERM)\n"
              "    time.sleep(.05)\n"
              "    real(*a)\n"
              "os.killpg = killpg\n")

    def stop_cases(self, argv, **env):
        hup, term = signal.SIGHUP, signal.SIGTERM
        return (("SIGTERM", 143, lambda: self.stopped(argv, term, **env)),
                ("SIGHUP", 129, lambda: self.stopped(argv, hup, **env)),
                ("SIGTERM, ignored by the caller", 143, lambda: self.stopped(argv, term, ignored=(term,), **env)),
                # nohup: the SIGHUP does nothing, so the exit code is that of the SIGTERM after it
                ("nohup", 143, lambda: self.stopped(argv, hup, term, ignored=(hup,), **env)),
                ("a second signal", 129, lambda: self.stopped(argv, hup, **dict(env, **self.hook(self.SECOND)))))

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

    def test_the_newest_label_counts_when_a_draft_comes_back(self):
        self.unclear("d1", thread="t", chat="Old")
        self.assertIn("delivery unclear for d1", self.add("d2", "two", thread="t", chat="New", rc=3))  # one chat, two names
        self.add("d2", "two", "--separate", thread="t", chat="New")
        self.tick()
        self.decide(self.questions()[0]["id"], "b")
        self.tick()
        self.assertEqual((self.row("d1")["state"], self.row("d1")["chat"], self.row("d2")["state"]),
                         ("drafted", "New", "dropped"))
        self.assertEqual({p["id"]: p["chat"] for p in self.parts("d1")["parts"]}, {"d1": "Old", "d2": "New"})

    def test_the_newest_label_counts_when_a_draft_moves_in(self):
        for n, stamps in enumerate((("2026-01-01T00:00:00Z",) * 2, ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"),
                                    ("2026-01-02T00:00:00Z", "2026-01-01T00:00:00Z"))):
            with self.subTest(stamps=stamps):
                a, b = "a%d" % n, "b%d" % n
                self.add(a, "one", thread=a, chat="Old %d" % n)
                self.add(b, "two", thread=b, chat="Other %d" % n)
                for mid, stamp in zip((a, b), stamps):
                    self.edit(mid, createdAt=stamp)
                self.add(b, "two", thread=a, chat="New %d" % n)
                host = b if stamps[1] < stamps[0] else a
                self.assertEqual((self.row(host)["chat"], self.row(b if host == a else a)["state"]), ("New %d" % n, "dropped"))
                self.assertEqual({p["id"]: p["chat"] for p in self.parts(host)["parts"]},
                                 {a: "Old %d" % n, b: "New %d" % n})

    def test_a_busy_lock_holds_the_line_for_the_next_tick(self):
        t = int(time.time())
        self.old("d1", t)
        with open(self.odir / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertIn("busy", self.tick(t + 5 * HOUR, rc=None))
        self.assertEqual((self.inbox("DECIDE"), self.inbox("ROUTE")), ([], []))
        self.tick(t + 5 * HOUR)
        self.assertEqual(len(self.inbox("DECIDE", "reminder")), 1)

    def test_fleet_tick_runs_it_and_a_slow_adapter_is_cut_off(self):
        t = int(time.time())
        self.unclear("stuck", thread="t-2", chat="Sam")
        self.old("d1", t - 5 * HOUR)
        self.env.pop("FLEET_NOW", None)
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
