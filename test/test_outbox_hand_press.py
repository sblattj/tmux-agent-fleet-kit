#!/usr/bin/env python3
"""A hand press is recorded before it is made (`fleet outbox hand-begin`), and one hold per text and place.

hand-begin makes the checks of a send, compares the compose box in the named tab with the card, and spends the approval;
then OUTBOX presses and reports with hand-sent, or takes the start back with hand-cancel. While one draft's delivery is
open (unclear, pressed, copied, or reported too late) no other draft with the same text for the same place gets a card,
an approval, a copy or a send. The human ends a hold with `sent N` or `not sent N`; the post being found ends it too.

Everything the human types goes through `decisions queue input` (say), as DECIDE does it."""
import json
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import HERE, LivingBase  # noqa: E402

TEXT = "The report is done.\n"
THREAD = "19:one@thread.v2"
TAB = "tabA"
MOVED = {"claim": "c1", "kind": "pr-head", "ref": "o/r#12", "was": "oldtip", "now": "newtip", "reason": "moved"}

# whosaid's `drafts send ID --approval-file F [--tab T] [--dry-run]`: a dry run compares the box of the tab with the text,
# a real one adds to dispatches.
SENDER = r'''
import hashlib, json, os, sys
from pathlib import Path
root, args = Path(os.environ["FIXTURE"]), sys.argv[1:]
receipt = json.loads(Path(args[args.index("--approval-file") + 1]).read_text())
text = Path(receipt["body_file"]).read_text()
if "--dry-run" in args:
    tab = args[args.index("--tab") + 1]
    with (root / "readbacks").open("a") as f:
        f.write(tab + "\n")
    if (root / "box-fails").exists():
        sys.exit("the browser does not answer")
    box = root / "box" / tab
    if box.exists() and box.read_text() == text:
        print(json.dumps({"ok": True, "result": "dry-run", "hash": hashlib.sha256(text.encode()).hexdigest(), "target": tab}))
        sys.exit(0)
    print(json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1,
                      "error": "the compose box is not the staged draft"}))
    sys.exit(1)
with (root / "dispatches").open("a") as f:
    f.write(json.dumps({"id": args[2], "text": text}) + "\n")
print((root / "receipt").read_text())
sys.exit(int((root / "rc").read_text()))
'''

# whosaid's `drafts posted|arrived`: the posts of posts.json in that thread since then, compared with the body file.
CHAT = r'''
import json, os, re, sys
from pathlib import Path
root, args = Path(os.environ["FIXTURE"]), sys.argv[1:]
at = lambda name: args[args.index(name) + 1]
with (root / "looks").open("a") as f:
    f.write(json.dumps(args) + "\n")
if (root / "chat-fails").exists():
    sys.exit(9)
key = lambda s: re.sub(r"[@\s]", "", s)
body = key(Path(at("--body-file")).read_text())
rows = [{"mid": p["mid"], "message_id": p["mid"], "mine": p["mine"], "at": p["at"], "text": p["text"],
         "matches": key(p["text"]) == body}
        for p in json.loads((root / "posts.json").read_text()) if p["thread"] == at("--thread") and (p["at"] >= at("--since") or (root / "whole-chat").exists())]
hits = [r["mid"] for r in rows if r["mine"] and r["matches"]]
rc = {0: 1, 1: 0}.get(len(hits), 3)
print(json.dumps({"posts": rows, "match": {"matched": hits, "count": len(hits), "near": [], "unidentified": 0}, "exit": rc,
                  "result": {0: "arrived", 1: "not_found", 3: "several"}[rc]}))
sys.exit(rc)
'''


def stamp(ago=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


class Hand(LivingBase):
    def setUp(self):
        super().setUp()
        (self.root / "sender.py").write_text(SENDER)
        (self.root / "chat.py").write_text(CHAT)
        (self.root / "posts.json").write_text("[]")
        (self.root / "box").mkdir()
        self.setup_config()
        self.agent_tab(TAB)
        self.last_rc = 0

    # ---- helpers

    def setup_config(self, look=False, **top):
        run = [sys.executable, str(self.root / "adapter.py")]
        chat = [sys.executable, str(self.root / "chat.py")]
        fields = ["--thread", "{thread}", "--since", "{since}", "--body-file", "{body_file}", "--json"]
        adapter = {"list": run + ["list"]}
        if look:
            adapter.update(posted=chat + ["posted"] + fields, arrived=chat + ["arrived"] + fields)
        self.configure(adapter=adapter, send={"command": [sys.executable, str(self.root / "sender.py"), "drafts", "send",
                                                          "{id}", "--approval-file", "{approval_file}"]}, **top)

    def agent_tab(self, tab):
        folder = Path(self.env["CDP_ARTIFACT_DIR"])
        folder.mkdir(parents=True, exist_ok=True)
        (folder / ("origin-chrome-%s.json" % tab)).write_text(json.dumps(
            {"backend": "chrome", "targetId": tab, "openedBy": "cli", "kept": False, "label": "outbox", "createdAt": 1, "pid": 1}))

    def box(self, text=TEXT, tab=TAB):
        (self.root / "box" / tab).write_text(text.rstrip())  # as the kit keeps a text (issue #870)

    def fleet(self, *args, desk=None, rc=0, text=None, **env):
        out = super().fleet(*args, desk=desk, rc=None, text=text, **env)
        self.last_rc = self.code
        if rc is not None:
            self.assertEqual(self.code, rc, "%s: %s" % (args, out))
        return out

    def argv(self, *args, desk=None):
        """Every fleet call also leaves its exit code in a file, so a test can read it after rc=None."""
        return [sys.executable, "-c", "import subprocess, sys\nrc = subprocess.call(sys.argv[2:])\n"
                "open(sys.argv[1], 'w').write(str(rc))\nsys.exit(rc if 0 <= rc < 256 else 137)",
                str(self.root / "last-rc"), *super().argv(*args, desk=desk)]

    @property
    def code(self):
        return int((self.root / "last-rc").read_text())

    def say(self, words, card=None):
        """What the human types in DECIDE, then what DECIDE runs. (rc, output)."""
        extra = ["--send-card", *map(str, card)] if card else []
        out = self.fleet_plain("decisions", "queue", "input", *extra, "--", words)
        if self.code:
            return self.code, out
        route = json.loads(out)
        if route["route"] == "send":
            out = self.fleet("approve", route["id"], "--version", route["version"], "--words", route["words"],
                             desk="decide", rc=None)
            return self.code, out
        if not route.get("run"):
            return 0, route.get("note", "")
        self.assertEqual(route["run"][:2], ["fleet", "outbox"])
        out = self.fleet(*route["run"][2:], desk="decide", rc=None)
        return self.code, out

    def fleet_plain(self, *args):
        real = LivingBase.argv
        cut = real(self, desk="decide")[:-1] + list(args)
        p = subprocess.run(cut, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        (self.root / "last-rc").write_text(str(p.returncode))
        return p.stdout

    def draft(self, mid, text=TEXT, thread=THREAD, *extra, **kw):
        self.add(mid, text, "--separate", *extra, thread=thread, **kw)
        self.fleet("verify", mid)

    def shown(self, mid):
        """(label, id, version) of the card DECIDE shows for mid."""
        out = self.fleet("preview", mid, "--card", desk="decide")
        last = out.strip().splitlines()[-1].split()
        self.assertEqual(last[:2], ["Send", "card:"], out)
        return last[2], last[3], last[4]

    def approved(self, mid="a", text=TEXT, thread=THREAD, **kw):
        """A verified draft with a card and the human's send N for it. Its label; self.cards keeps the card."""
        self.draft(mid, text, thread, **kw)
        return self.approve_shown(mid)

    def approve_shown(self, mid):
        card = self.shown(mid)
        rc, out = self.say("send %s" % card[0], card)
        self.assertEqual(rc, 0, out)
        self.cards = dict(getattr(self, "cards", {}), **{mid: card})
        return card[0]

    def begin(self, mid="a", rc=0, tab=TAB, **env):
        return self.fleet("hand-begin", mid, "--tab", tab, desk="outbox", rc=rc, **env)

    def cancel(self, mid="a", rc=0, **env):
        return self.fleet("hand-cancel", mid, desk="outbox", rc=rc, **env)

    def press(self, mid="a", readback=None, rc=0, **env):
        extra = []
        if readback is not None:
            path = self.root / "readback.txt"
            path.write_text(readback)
            extra = ["--readback-file", str(path)]
        return self.fleet("hand-sent", mid, *extra, desk="outbox", rc=rc, **env)

    def post(self, mid, text=TEXT, thread=THREAD, ago=0, mine=True):
        path = self.root / "posts.json"
        path.write_text(json.dumps(json.loads(path.read_text())
                                   + [{"mid": mid, "thread": thread, "text": text, "mine": mine, "at": stamp(ago)}]))

    def journal(self, mid):
        path = self.odir / "approvals.jsonl"
        rows = map(json.loads, path.read_text().splitlines()) if path.exists() else []
        return [r for r in rows if r["id"] == mid]

    def used(self, mid):
        return [r for r in self.journal(mid) if r["used"] and not r.get("outcome")]

    def expire(self, mid):
        """The approval of mid was given long ago."""
        path = self.odir / "approvals.jsonl"
        rows = [json.loads(x) for x in path.read_text().splitlines()]
        for r in rows:
            if r["id"] == mid:
                r["at"] = "2026-12-01T00:00:00Z"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def state_of(self, mid):
        return self.row(mid)["state"]

    def is_held(self, label, *argv, desk="decide", words=True):
        """This verb is refused and the refusal names the card to answer."""
        out = self.fleet(*argv, desk=desk, rc=None)
        self.assertNotEqual(self.last_rc, 0, "%s went through: %s" % (" ".join(argv[:2]), out))
        if words:
            self.assertIn("sent %s" % label, out, argv)
            self.assertIn("held", out, argv)
        return out

    def no_post(self, mid):
        """Whatever the human types on the cards of mid now, nothing of it goes out."""
        before = self.sent()
        out = self.fleet("preview", mid, "--card", desk="decide", rc=None)
        last = (out.strip().splitlines() or [""])[-1].split()
        for card in [self.cards.get(mid)] + ([last[2:5]] if last[:2] == ["Send", "card:"] else []):
            if card:
                rc, out = self.say("send %s" % card[0], card)
                self.assertNotEqual(rc, 0, "send %s counted: %s" % (card[0], out))
        self.fleet("send", mid, desk="outbox", rc=None)
        self.assertEqual(self.sent(), before)

    def is_free(self, mid):
        """mid gets a card, the human's send N counts, and the kit sends it once."""
        before = len(self.sent())
        card = self.shown(mid)
        rc, out = self.say("send %s" % card[0], card)
        self.assertEqual(rc, 0, out)
        self.answer_with('{"sent":true,"mid":"mid-of-%s"}' % mid)
        self.send(mid)
        self.assertEqual([x["id"] for x in self.sent()[before:]], [mid])


class Report(Hand):
    """Tests 1, 9 and 10: the report comes when the approval no longer counts."""

    def late(self, mid="a"):
        out = self.press(mid, TEXT, rc=1)
        self.assertIn("already posted, so do not send it again", out)
        self.no_post(mid)
        self.draft("b")
        self.is_held(self.cards[mid][0], "preview", "b")
        return out

    def test_01_refused_report_then_a_new_card_and_send_n(self):
        self.approved()
        self.expire("a")
        self.late()

    def test_09_the_post_moved_the_chat_and_the_card_was_shown_again(self):
        self.approved()
        self.says("own-1", TEXT, own=True)
        self.shown("a")
        self.late()

    def test_09_with_hand_begin(self):
        n = self.approved()
        self.box()
        self.begin()
        self.says("own-1", TEXT, own=True)
        self.fleet("preview", "a", "--card", desk="decide", rc=None)
        self.no_post("a")
        self.press("a", TEXT)
        self.assertEqual(self.state_of("a"), "sent")
        self.no_post("a")
        self.assertEqual(len([r for r in self.used("a") if r.get("handSent")]), 1, n)

    def refresh(self):
        stub = self.root / "stub-fleet"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        self.fleet("refresh-dispatch", "--rows-file", "-", "--json", FLEET_BIN=str(stub),
                   text=json.dumps([{"id": "a", "owner": "x", "state": "?", "moved": [MOVED]}]))

    def takeover(self):
        subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_outbox as ob; "
                        "ob.void_for_takeover('DECIDE')", str(HERE.parent / "lib")], env=self.env, check=True, timeout=60)

    def test_10_voided_by_the_refresh_pass(self):
        self.approved()
        self.refresh()
        self.assertEqual(self.state_of("a"), "stale")
        self.press("a", TEXT, rc=1)
        self.fleet("refresh-answer", "a", "--unchanged", rc=None)
        self.fleet("recheck", "a", rc=None)
        self.edit("a", state="verified", refresh=None)  # the owner answered: nothing changed
        self.late()

    def test_10_voided_by_a_desk_takeover(self):
        self.approved()
        self.takeover()
        self.late()

    def test_10_with_hand_begin(self):
        for name, void in (("refresh", self.refresh), ("takeover", self.takeover)):
            with self.subTest(name):
                if name == "takeover":
                    self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                self.box()
                self.begin()
                void()
                self.no_post("a")
                self.press()  # no read-back: unclear
                self.no_post("a")
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.assertEqual(self.say("not sent %s" % n)[0], 0)
                self.is_free("b")


class Begin(Hand):
    """Tests 2, 3, 4 and 7: the start of a press, and taking it back."""

    def test_02_nothing_reopens_the_draft_while_a_press_is_open(self):
        self.setup_config(look=True)
        n = self.approved()
        self.box()
        self.begin()
        self.assertEqual(self.state_of("a"), "delivery-unclear")
        self.assertEqual(len(self.used("a")), 1)
        for late in (0, 700, 5 * 3600):
            self.tick(time.time() + late)
        self.assertEqual(self.state_of("a"), "delivery-unclear")
        rc, out = self.say("not sent %s" % n)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("hand-cancel", out)
        self.assertIn("hand-cancel", self.is_held(n, "drop", "a", desk=None, words=False))
        out = self.fleet("preview", "a", "--card", desk="decide", rc=None)
        self.assertIn("hand-cancel", out)
        self.assertNotIn("Reply: send", out)
        self.is_held(n, "copy", "a", desk="decide", words=False)
        self.begin(rc=1)
        self.assertEqual((self.state_of("a"), len(self.used("a")), self.sent()), ("delivery-unclear", 1, []))
        self.no_post("a")
        self.press("a", TEXT)
        self.assertEqual(self.state_of("a"), "sent")

    def test_02_sent_n_and_a_found_post_end_an_open_press(self):
        self.setup_config(look=True)
        n = self.approved()
        self.box()
        self.begin()
        self.assertEqual(self.say("sent %s" % n)[0], 0)
        self.assertEqual(self.state_of("a"), "sent")
        self.approved("c", "Another text.\n")
        self.box("Another text.\n")
        self.begin("c")
        self.post("p-1", "Another text.\n")
        self.tick()
        self.assertEqual(self.state_of("c"), "sent")

    def test_03_refused_and_nothing_spent(self):
        self.draft("a")
        self.box()
        self.assertIn("preview", self.begin(rc=1))
        self.shown("a")
        self.assertIn("approv", self.begin(rc=1))  # a card, no send N
        self.approve_shown("a")
        self.box("Another text.\n")
        self.assertIn("compose box", self.begin(rc=1))
        self.assertIn("compose box", self.begin(rc=1, tab=self.other_tab()))
        self.box()
        self.assertIn("origin record", self.begin(rc=1, tab="the-humans-tab"))
        self.says("new-1", "wait, not yet")
        self.assertIn("new message", self.begin(rc=1))
        (self.root / "chat.json").write_text("[]")
        (self.root / "read-fails").touch()
        self.begin(rc=1)
        (self.root / "read-fails").unlink()
        self.assertEqual((self.used("a"), self.state_of("a")), ([], "verified"))
        self.assertFalse((self.odir / "holds.json").exists())
        self.begin()  # control: the same approval still counts
        self.assertEqual(len(self.used("a")), 1)

    def other_tab(self):
        self.agent_tab("tabB")
        return "tabB"

    def test_03_only_outbox_begins(self):
        self.approved()
        self.box()
        for desk in ("decide", None):
            self.fleet("hand-begin", "a", "--tab", TAB, desk=desk, rc=1)
        self.assertEqual(self.used("a"), [])

    def test_04_nobody_reports(self):
        n = self.approved()
        self.box()
        self.begin()
        self.tick(time.time() + 24 * 3600)
        self.assertEqual(self.state_of("a"), "delivery-unclear")
        self.no_post("a")
        self.draft("b")
        self.is_held(n, "preview", "b")

    def test_04_decide_hears_once_that_a_press_stays_open(self):
        self.approved()
        self.box()
        self.begin()
        told = lambda: [x for x in self.inbox("DECIDE") if "hand-cancel a if it didn't press" in x]  # noqa: E731
        self.tick()
        self.assertEqual(told(), [])
        for _ in range(2):
            self.tick(int(time.time()) + 11 * 60)
            self.assertEqual(len(told()), 1, self.inbox("DECIDE"))

    def test_04_killed_inside_hand_begin(self):
        for where, spent in (("after:holds.json", False), ("before:ledger.json", True), ("after:ledger.json", True)):
            with self.subTest(where):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                self.box()
                self.draft("b")
                self.begin(rc=None, CRASH=where, PYTHONPATH=str(self.root / "site"))
                self.assertNotEqual(self.last_rc, 0)
                self.assertEqual(len(self.used("a")), int(spent))
                if spent:
                    self.is_held(n, "preview", "b")
                    self.no_post("a")
                else:  # nothing was spent and nobody was told to press: the same approval starts again
                    self.shown("b")
                    self.begin()
                    self.assertEqual(len(self.used("a")), 1)

    def test_07_a_cancel_after_a_real_press_changes_nothing(self):
        n = self.approved()
        for i, box in enumerate(("", "The report is", None)):  # emptied by the press, part of it, no answer
            with self.subTest(repr(box)):
                if i:
                    self.tearDown(), self.doCleanups(), self.setUp()
                    n = self.approved()
                self.box()
                self.begin()
                self.box(box) if box is not None else (self.root / "box-fails").touch()
                self.cancel(rc=3)
                self.assertEqual(self.state_of("a"), "delivery-unclear")
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.no_post("a")
                self.assertIn("sent %s" % n, self.fleet("preview", "a", "--card", desk="decide"))
                self.assertEqual(self.say("not sent %s" % n)[0], 0)
                self.is_free("b")

    def test_07_a_box_that_still_holds_the_text_ends_the_press(self):
        self.approved()
        self.box()
        self.begin()
        self.cancel()
        self.assertEqual(self.state_of("a"), "verified")
        self.no_old_approval("a")
        self.cancel(rc=1)
        self.is_free("a")

    def no_old_approval(self, mid):
        self.send(mid, rc=1)
        self.assertNotEqual(self.say("send %s" % self.cards[mid][0], self.cards[mid])[0], 0)
        self.assertEqual(self.sent(), [])


class NewDraft(Hand):
    """Tests 5 and 6: another draft with the same text for the same place, at every step it could go out by."""

    def unclear_(self):
        self.answer_with("no idea", 3)
        self.send("a")

    def differs(self):
        self.press("a", "Another text.")

    def open_(self):
        self.box()
        self.begin()

    def copied(self):
        self.fleet("copy", "a", desk="decide")

    def reported(self):
        self.expire("a")
        self.press("a", TEXT, rc=1)

    def test_05_every_step_for_every_reason(self):
        for name in ("unclear_", "differs", "open_", "copied", "reported"):
            self.tearDown(), self.doCleanups(), self.setUp()
            n = self.approved()
            for mid in ("b-card", "b-shown", "b-ok"):
                self.draft(mid)
            shown = self.shown("b-shown")
            self.approve_shown("b-ok")
            with self.subTest(name):
                getattr(self, name)()
            self.answer_with('{"sent":true,"mid":"second"}')
            sent, self_ledger = self.sent(), self.used("b-ok")
            self.box()
            for step, argv, desk in (
                    ("preview", ("preview", "b-card"), "decide"),
                    ("card again", ("preview", "b-ok", "--card"), "decide"),
                    ("approve", ("approve", "b-shown", "--version", shown[2], "--words", "send %s" % shown[0]), "decide"),
                    ("approve line", ("approve", "--words", "send %s" % shown[0], "--send-card", *shown), "decide"),
                    ("copy", ("copy", "b-card"), "decide"),
                    ("hand-begin", ("hand-begin", "b-ok", "--tab", TAB), "outbox"),
                    ("send", ("send", "b-ok"), "outbox")):
                with self.subTest("%s, %s" % (name, step)):
                    self.is_held(n, *argv, desk=desk)
                    self.assertEqual((self.sent(), self.used("b-ok"), self.journal("b-shown")), (sent, self_ledger, []))
            with self.subTest("%s, controls" % name):  # another text, and the same text for another chat
                self.draft("other", "Another report.\n")
                self.is_free("other")
                self.draft("elsewhere", thread="19:two@thread.v2")
                self.is_free("elsewhere")

    def test_05_a_changed_layout_is_the_same_text(self):
        n = self.approved("a", "The report  is done.\n\nSee it.\n")
        self.unclear_()
        self.draft("b", "The report is done.\nSee it.\n")
        self.is_held(n, "preview", "b")

    def test_05_the_hold_outlives_an_edit_and_a_drop(self):
        for name in ("drop", "edit"):
            with self.subTest(name):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                self.fleet("copy", "a", desk="decide")
                if name == "drop":
                    self.fleet("drop", "a", "--reason", "changed my mind")
                else:
                    self.add("a", "Another text.\n", "--separate", thread=THREAD)
                self.draft("b")
                self.is_held(n, "preview", "b")
                if name == "edit":  # the first draft's own new text is free, its old one is not
                    self.fleet("verify", "a")
                    self.shown("a")
                    self.add("a", TEXT, "--separate", thread=THREAD)

    def test_06_a_new_chat_and_then_its_thread(self):
        self.draft("a", TEXT, None, "--member", "Pat Doe", "--member", "Kim Lee", chat="Pat, Kim")
        self.fleet("copy", "a", desk="decide")
        self.draft("b", chat="Pat, Kim")
        out = self.fleet("preview", "b", desk="decide", rc=None)
        self.assertNotEqual(self.last_rc, 0, out)
        self.assertIn("held", out)

    def test_06_other_members_are_another_place(self):
        self.draft("a", TEXT, None, "--member", "Pat Doe", "--member", "Kim Lee", chat="Pat, Kim")
        self.fleet("copy", "a", desk="decide")
        self.draft("same", TEXT, None, "--member", "kim lee", "--member", "Pat Doe", chat="Kim, Pat")
        self.is_held("", "preview", "same")
        self.draft("b", TEXT, None, "--member", "Pat Doe", "--member", "Sam Roe", chat="Pat, Sam")
        self.preview("b")

    def test_06_a_name_with_and_without_the_at_sign(self):
        n = self.approved("a", "@Pat Doe can you look?\n")
        self.unclear_()
        self.draft("b", "Pat Doe can you look?\n")
        self.is_held(n, "preview", "b")


class States(Hand):
    def make(self, state):
        kind, plus = state.rstrip("+"), state.endswith("+")
        self.add("a", TEXT, thread=THREAD)
        if kind != "drafted":
            self.fleet("verify", "a")
        if kind == "staged":
            self.fleet("stage", "a")
        if kind in ("verified", "staged", "sent", "stale") or kind.startswith("unclear"):
            self.approve_shown("a")
        if kind == "stale":  # approved, then changed
            self.add("a", "Another text.\n", thread=THREAD)
        if kind == "sent":
            self.answer_with('{"sent":true,"mid":"m-1"}')
            self.send("a")
        if kind == "unclear-journal":  # the send died before the ledger was written: only the journal knows
            self.send("a", rc=None, CRASH="before:ledger.json", PYTHONPATH=str(self.root / "site"))
        elif kind.startswith("unclear") and not plus:
            self.answer_with("no idea", 3)
            self.send("a", rc=None)
        if plus:
            self.add("a-2", "And one more.\n", "--join", "a", thread=THREAD)
        if state in ("unclear-repaired", "unclear+"):
            with (self.odir / "approvals.jsonl").open("a") as f:
                f.write("garbage\n")
            self.fleet("repair-approvals")
        if kind == "dropped":
            self.fleet("drop", "a", *(["--with-merged"] if plus else []))
        word = {"unclear": "delivery-unclear"}.get(kind.split("-")[0], kind)
        real = json.loads(self.fleet("show", "a", "--json"))
        self.assertEqual((real["state"], bool(real.get("merge"))), (word, plus), state)

    def test_hand_begin_against_each_state(self):
        """The states of test_outbox_living.py's verb table. With no open press and no ended hold, hand-cancel and
        hold-answer are refused in each of them too."""
        names = re.search(r'EVERY = "([a-z ]+)"', (HERE / "test_outbox_living.py").read_text()).group(1).split()
        names += ["unclear", "unclear-journal", "unclear-repaired", "sent", "dropped", "drafted+", "unclear+", "dropped+"]
        for state in names:
            with self.subTest(state):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.make(state)
                self.box()
                before = self.tree()
                self.cancel(rc=1)
                self.fleet("hold-answer", "a", "sent", "--hold", "none", desk="decide", rc=1)
                self.assertEqual(self.tree(), before)
                if state in ("verified", "staged"):
                    self.begin()
                    self.assertEqual((self.state_of("a"), len(self.used("a"))), ("delivery-unclear", 1))
                    continue
                self.assertIn("nothing was spent, so don't press", self.begin(rc=None))
                self.assertIn(self.last_rc, (1, 4))
                self.assertEqual(self.tree(), before)


class Ends(Hand):
    """Tests 8 and 11: every hold can be ended, whatever became of the draft, and a post that shows up later counts."""

    def unclear_(self):
        self.answer_with("no idea", 3)
        self.send("a")

    def test_08_answers_on_an_unclear_draft(self):
        for answer in ("sent", "not sent"):
            with self.subTest(answer):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                self.unclear_()
                self.draft("b")
                self.is_held(n, "preview", "b")
                rc, out = self.say("%s %s" % (answer, n))
                self.assertEqual(rc, 0, out)
                self.is_free("b")

    def test_08_the_post_is_found(self):
        self.setup_config(look=True)
        n = self.approved()
        self.unclear_()
        self.draft("b")
        self.is_held(n, "preview", "b")
        self.post("p-1")
        self.tick()
        self.assertEqual(self.state_of("a"), "sent")
        self.is_free("b")

    def answer(self, n, words):
        """`sent N` may ask once more; the human confirms."""
        rc, out = self.say("%s %s" % (words, n))
        if rc == 3 and words == "sent":
            rc, out = self.say("confirm sent %s" % n)
        self.assertEqual(rc, 0, out)

    def combined_host(self, include=False, *, own=False, report=True):
        other = "The second report is ready."
        if not own:
            self.draft("b", other)
            self.edit("b", createdAt="2025-01-01T00:00:00Z")
        n = self.approved()
        self.expire("a")
        if report:
            self.press("a", TEXT, rc=1)
        host = "a" if own else "b"
        self.add("b" if own else "a", other if own else TEXT, "--join", host, thread=THREAD)
        self.combine(host, other + "\n" + TEXT if include else other)
        self.fleet("verify", host)
        return n

    def combination(self, text, part=TEXT):
        self.add("d", "Another report.", "--separate", thread=THREAD)
        self.edit("d", createdAt="2025-01-01T00:00:00Z")
        self.add("c", part, "--join", "d", thread=THREAD)
        self.combine("d", text)

    def test_running_combination_repeats_part(self):
        self.configure()
        self.draft("b", "Another report.")
        self.edit("b", createdAt="2025-01-01T00:00:00Z")
        n = self.approved()
        self.add("a", TEXT, "--join", "b", thread=THREAD)
        self.combine("b", "Another report.\n" + TEXT)
        self.fleet("verify", "b")
        self.approve_shown("b")
        (self.root / "hold").touch()
        p = self.start("send", "b", desk="outbox", signal="sending")
        try:
            self.fleet("hand-sent", "a", desk="outbox", rc=1)
            self.answer(n, "sent")
        finally:
            (self.root / "hold").unlink()
            out = p.communicate(timeout=45)[0]
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("may have gone out twice", out)
        self.assertIn("may have gone out twice", self.inbox("DECIDE", "result")[-1])
        events = [json.loads(line)["event"] for line in (self.odir / "log.jsonl").read_text().splitlines()]
        self.assertIn("maybe-sent-twice", events)
        self.assertNotIn("sent-twice", events)

    def test_plain_send_is_not_a_held_part(self):
        self.approved()
        self.send("a")
        self.combination("Another report.\n" + TEXT)
        self.fleet("verify", "d")
        self.approve_shown("d")

    def remove_part(self, host, mid):
        part = next(p for p in self.row(host)["mergedFrom"] if p["id"] == mid)
        (self.odir / "parts" / (part["sha"] + ".md")).unlink()

    def test_missing_unheld_part(self):
        self.combination("Another report.\n" + TEXT)
        self.remove_part("d", "c")
        self.fleet("verify", "d")
        self.approve_shown("d")

    def test_missing_held_part(self):
        n = self.combined_host(include=True)
        self.remove_part("b", "a")
        self.assertIn("drop", self.fleet("preview", "b", desk="decide", rc=1))
        self.answer(n, "sent")
        self.assertIn("drop", self.fleet("verify", "b", rc=1))

    def test_copy_one_part_twice(self):
        self.combination("Another report.")
        self.fleet("verify", "d")
        self.shown("d")
        for _ in range(2):
            self.fleet("copy", "d", desk="decide")
        self.approve_shown("d")

    def test_show_own_held_part(self):
        self.combination("Another report.")
        self.fleet("verify", "d")
        n = self.approve_shown("d")
        self.expire("d")
        self.fleet("hand-sent", "d", desk="outbox", rc=1)
        self.fleet("preview", "d", "--card", desk="decide")
        self.answer(n, "not sent")

    def test_omission_does_not_remove_the_join(self):
        n = self.combined_host()
        self.assertIn("held", self.fleet("preview", "b", desk="decide", rc=1))
        self.answer(n, "sent")
        self.assertIn("drop", self.fleet("verify", "b", rc=1))
        self.fleet("drop", "b", "--with-merged")
        self.draft("other", "The second report is ready.")
        self.approve_shown("other")

    def test_unrelated_ids_are_not_joined_by_spacing(self):
        n = self.approved(text="now here")
        self.expire("a")
        self.press("a", "now here", rc=1)
        self.combination("Another report. nowhere", "nowhere")
        self.fleet("verify", "d")
        self.shown("d")
        self.answer(n, "sent")
        self.approve_shown("d")

    def test_answer_after_host_sent(self):
        n = self.combined_host(report=False)
        self.approve_shown("b")
        self.send("b")
        self.press("a", TEXT, rc=1)
        prior = self.row("b")
        rc, out = self.say("sent " + n)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("stays in", out)
        self.assertEqual(self.row("b"), prior)

    def host_result(self, second):
        n = self.combined_host(report=False)
        self.configure()
        self.approve_shown("b")
        (self.root / "hold").touch()
        p = self.start("send", "b", desk="outbox", signal="sending")
        if second:
            (self.root / "list.json").write_text(json.dumps([{"id": "a", "state": "sent", "messageId": "earlier"}]))
            self.fleet("sync")
        else:
            self.press("a", TEXT, rc=1)
            self.answer(n, "sent")
        (self.root / "hold").unlink()
        out = p.communicate(timeout=45)[0]
        self.assertEqual(p.returncode, 0, out)
        for message in (out, self.inbox("DECIDE", "result")[-1]):
            if second:
                self.assertIn("went out twice: message earlier", message)
            else:
                self.assertIn("may have gone out twice", message)
        self.assertEqual(len(self.sent()), 1)

    def test_answer_while_host_sends(self):
        self.host_result(False)

    def test_host_receives_another_message_id(self):
        self.host_result(True)

    def combined_held(self, words, own):
        n = self.combined_host(include=True, own=own)
        host = "a" if own else "b"
        out = self.fleet("preview", host, desk="decide", rc=1)
        self.assertIn("sent " + n, out)
        self.assertIn("held", out)
        self.answer(n, words)
        if words == "sent":
            for args, desk in [(("verify", host), None), (("preview", host), "decide"),
                               (("approve", host, "--version", "old", "--words", "send 1"), "decide")]:
                with self.subTest(verb=args[0]):
                    out = self.fleet(*args, desk=desk, rc=1)
                    self.assertIn("already sent", out)
                    self.assertIn("add every text that hasn't gone out yet", out)
                    self.assertIn("drop", out)
            self.fleet("drop", host, "--with-merged")
            self.draft("other", "The second report is ready.")
            host = "other"
        self.approve_shown(host)

    def test_confirmed_part_before_combining(self):
        n = self.approved()
        self.expire("a")
        self.press("a", TEXT, rc=1)
        self.add("b", "More words", "--join", "a", thread=THREAD)
        self.answer(n, "sent")
        self.combine("a", TEXT.replace(" ", "  \n") + "More words")
        self.assertIn("already sent", self.fleet("verify", "a", rc=1))
        self.assertIn("already sent", self.fleet("preview", "a", desk="decide", rc=1))

    def test_short_part_can_be_split(self):
        n = self.approved(text="ok")
        self.expire("a")
        self.press("a", "ok", rc=1)
        self.add("b", "The book is ready", "--join", "a", thread=THREAD)
        self.combine("a", "ok. The book is ready")
        self.fleet("verify", "a")
        self.assertIn("held", self.fleet("preview", "a", desk="decide", rc=1))
        self.fleet("drop", "a", "--with-merged")
        self.draft("other", "The book is ready")
        self.approve_shown("other")
        self.answer(n, "sent")

    def test_combination_after_sent(self):
        self.combined_held("sent", False)

    def test_combination_after_not_sent(self):
        self.combined_held("not sent", True)

    def test_drop_held_combination(self):
        n = self.combined_host(include=True)
        self.fleet("drop", "b", "--with-merged")
        self.assertEqual(self.state_of("b"), "dropped")
        self.answer(n, "sent")
        self.assertEqual(self.state_of("b"), "dropped")

    def test_combination_approval_checks_again(self):
        self.draft("b", "Another report.")
        self.edit("b", createdAt="2025-01-01T00:00:00Z")
        self.approved()
        self.add("a", TEXT, "--join", "b", thread=THREAD)
        self.combine("b", "Another report.\n" + TEXT)
        self.fleet("verify", "b")
        card = self.shown("b")
        self.press("a", TEXT, rc=1)
        rc, out = self.say("send " + card[0], card)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("held", out)
        self.assertIn("sent 1", out)

    def test_answer_to_an_old_joined_hold(self):
        n = self.combined_host(include=True)
        path = self.odir / "holds.json"
        rows = json.loads(path.read_text())
        for row in rows:
            row["since"] = "2020-01-01T00:00:00Z"
        path.write_text(json.dumps(rows))
        self.answer(n, "sent")
        self.assertIn("already sent", self.fleet("verify", "b", rc=1))

    def joined_answer(self, *, before=False, copied=False, reverse=False, words="sent", live=False):
        other = "The second report is ready."
        if reverse:
            self.draft("b", other)
            self.edit("b", createdAt="2025-01-01T00:00:00Z")
        n = self.approved()
        host = "b" if reverse else "a"

        def join():
            mid, text = ("a", TEXT) if reverse else ("b", other)
            self.assertIn("MERGE", self.add(mid, text, "--join", host, thread=THREAD))

        if before:
            join()
        if copied:
            self.fleet("copy", "a", desk="decide")
        else:
            if not live:
                self.expire("a")
            self.assertIn("held", self.press("a", TEXT, rc=1))
        if not before:
            join()
        prior = self.parts(host)
        self.answer(n, words)
        self.assertEqual(self.state_of(host), "drafted")
        kept = self.parts(host)
        self.assertEqual({p["id"]: p["text"].strip() for p in kept["parts"]}, {"a": TEXT.strip(), "b": other})
        if words == "sent":
            self.assertEqual(kept["sentOutside"], {"a": "unknown"})
            self.assertNotEqual(kept["token"], prior["token"])
            self.combine(host, other, token=prior["token"], rc=1)
        else:
            self.assertEqual(kept["sentOutside"], {})
        self.combine(host, other if words == "sent" else TEXT + other)
        if words == "sent":
            self.assertIn("already sent", self.fleet("verify", host, rc=1))
            self.fleet("drop", host, "--with-merged")
            host = "other"
            self.add(host, other, "--separate", thread=THREAD)
        self.fleet("verify", host)
        self.send(host, rc=1)
        self.assertEqual(self.sent(), [])
        self.approve_shown(host)
        self.answer_with('{"sent":true,"mid":"new-post"}')
        self.send(host)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn(other, self.sent()[0]["text"])

    def test_join_before_report(self):
        self.joined_answer(before=True)

    def test_join_before_live_report(self):
        self.joined_answer(before=True, live=True)

    def test_join_after_report(self):
        self.joined_answer()

    def test_join_after_copy(self):
        self.joined_answer(copied=True)

    def test_join_into_older_draft(self):
        self.joined_answer(reverse=True)

    def test_join_not_sent(self):
        self.joined_answer(words="not sent")

    def test_join_in_another_chat(self):
        n = self.approved()
        self.expire("a")
        self.press("a", TEXT, rc=1)
        other = "19:another@thread.v2"
        self.add("a", TEXT, thread=other)
        self.assertIn("MERGE", self.add("b", "Second report", "--join", "a", thread=other))
        prior = self.parts("a")
        self.answer(n, "sent")
        self.assertEqual(self.parts("a"), prior)
        self.assertEqual(self.state_of("a"), "drafted")

    def test_report_without_join(self):
        n = self.approved()
        self.expire("a")
        self.press("a", TEXT, rc=1)
        self.answer(n, "sent")
        self.assertEqual(self.state_of("a"), "sent")

    def test_08_not_sent_immediately_after_copy(self):
        self.draft("a")
        n = self.shown("a")[0]
        self.fleet("copy", "a", desk="decide")
        self.answer(n, "not sent")
        self.draft("b")
        self.is_free("b")

    def test_08_same_text_copied_to_two_threads(self):
        for answer in ("sent", "not sent"):
            with self.subTest(answer):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.draft("a")
                first = self.shown("a")[0]
                self.fleet("copy", "a", desk="decide")
                other = "19:other@thread.v2"
                self.draft("a", thread=other)
                second = self.shown("a")[0]
                self.fleet("copy", "a", desk="decide")
                self.draft("b")
                self.is_held(first, "preview", "b")
                self.answer(second, answer)
                self.is_held(first, "preview", "b")
                self.draft("c", thread=other)
                self.is_free("c")
                self.answer(first, "not sent")
                self.is_free("b")

    def test_08_copy_after_move_without_a_new_card(self):
        self.draft("a")
        first = self.shown("a")[0]
        self.fleet("copy", "a", desk="decide")
        other = "19:other@thread.v2"
        self.draft("a", thread=other)
        self.fleet("copy", "a", desk="decide")
        self.draft("b", thread=other)
        out = self.is_held("", "preview", "b")
        second = out.split(" or not sent ")[0].split()[-1]
        self.assertNotEqual(first, second)
        self.answer(first, "not sent")
        self.is_held(second, "preview", "b")
        self.answer(second, "not sent")
        self.is_free("b")

    def test_08_copied_dropped_or_edited(self):
        """A copy of a draft with a card, and of one that never had a card: the refusal gives the number to answer."""
        for card in (True, False):
            for then in ("open", "dropped", "edited"):
                for words in ("sent", "not sent"):
                    with self.subTest("card %s, %s, %s" % (card, then, words)):
                        self.tearDown(), self.doCleanups(), self.setUp()
                        self.draft("a")
                        n = self.shown("a")[0] if card else None
                        self.fleet("copy", "a", desk="decide")
                        if then == "dropped":
                            self.fleet("drop", "a", "--reason", "no")
                        elif then == "edited":
                            self.add("a", "Another text.\n", "--separate", thread=THREAD)
                        self.draft("b")
                        out = self.fleet("preview", "b", desk="decide", rc=1)
                        self.assertRegex(out, r"sent [1-9][0-9]*[b-z]? or not sent [1-9]")
                        said = out.split(" or not sent ")[0].split()[-1]
                        if card:
                            self.assertEqual(said, n)
                        self.answer(said, words)
                        self.is_free("b")

    def test_08_dropped_while_unclear(self):
        for words in ("sent", "not sent"):
            with self.subTest(words):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                self.unclear_()
                self.fleet("drop", "a", "--reason", "let go", rc=None)
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.answer(n, words)
                self.is_free("b")

    def test_08_both_texts_held_after_a_different_readback(self):
        for begin in (True, False):
            with self.subTest(begin=begin):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                if begin:
                    self.box()
                    self.begin()
                self.press("a", "Different words.")
                self.draft("b", "Different  words.")
                self.is_held(n, "preview", "b")
                self.draft("c")
                self.is_held(n, "preview", "c")
                self.answer(n, "sent")
                self.is_free("b")
                self.is_free("c")

    def test_08_another_text_was_posted(self):
        for then in ("unclear", "dropped"):
            with self.subTest(then):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                self.press("a", "Another text.")
                if then == "dropped":
                    self.fleet("drop", "a", "--reason", "let go")
                self.draft("b")
                out = self.is_held(n, "preview", "b")
                self.assertNotIn("not sent %s" % n, out)
                self.assertNotEqual(self.say("not sent %s" % n)[0], 0)
                self.is_held(n, "preview", "b")
                self.draft("changed", "A new text.\n")
                self.is_free("changed")
                self.answer(n, "sent")
                self.is_free("b")

    def test_08_a_late_report(self):
        for words in ("sent", "not sent"):
            with self.subTest(words):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.approved()
                self.expire("a")
                self.press("a", TEXT, rc=1)
                card = self.fleet("preview", "a", "--card", desk="decide")
                n = card.strip().splitlines()[-1].split()[2]
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.answer(n, words)
                if words == "not sent":
                    self.is_free("a")
                else:
                    self.assertEqual(self.state_of("a"), "sent")
                    self.is_free("b")

    def test_08_a_found_post_ends_the_hold_of_a_dropped_draft(self):
        self.setup_config(look=True)
        n = self.approved()
        self.fleet("copy", "a", desk="decide")
        self.fleet("drop", "a", "--reason", "no")
        self.draft("b")
        self.is_held(n, "preview", "b")
        self.post("p-1")
        self.tick()
        self.assertEqual(self.state_of("a"), "dropped")
        self.is_free("b")

    def press_unclear(self):
        """A press reported with no read-back, and the card DECIDE shows for it."""
        self.press()
        self.fleet("preview", "a", "--card", desk="decide")

    def test_11_not_sent_and_then_the_post_shows_up(self):
        self.setup_config(look=True)
        n = self.approved()
        self.press_unclear()
        self.assertEqual(self.say("not sent %s" % n)[0], 0)
        self.draft("b")
        self.preview("b")  # control: the chat does not show it
        self.post("early", ago=9 * 3600)  # older than the press: not this one
        self.post("theirs", mine=False)
        self.preview("b")
        (self.root / "whole-chat").touch()  # an adapter that doesn't keep to --since
        self.preview("b")
        self.post("p-1")
        out = self.is_held(n, "preview", "b")
        self.assertIn("p-1", out)
        self.assertEqual(self.state_of("a"), "delivery-unclear")
        self.no_post("a")
        self.is_held(n, "preview", "b")
        # the human looked: that post is another one. It is not asked about again, and nothing stays locked
        self.assertEqual(self.say("not sent %s" % n)[0], 0)
        self.is_free("b")

    def test_11_the_first_drafts_own_next_card(self):
        self.setup_config(look=True)
        n = self.approved()
        self.press_unclear()
        self.assertEqual(self.say("not sent %s" % n)[0], 0)
        self.post("p-1")
        self.fleet("preview", "a", desk="decide", rc=1)
        self.assertEqual(self.state_of("a"), "delivery-unclear")
        self.assertEqual(self.say("sent %s" % n)[0], 0)
        self.assertEqual(self.state_of("a"), "sent")
        self.draft("b")  # settled as sent: a second message with this text is the human's to approve
        self.is_free("b")

    def test_11_a_post_of_another_draft_is_not_the_first_ones(self):
        self.setup_config(look=True)
        n = self.approved()
        self.press_unclear()
        self.assertEqual(self.say("not sent %s" % n)[0], 0)
        self.draft("b")
        self.approve_shown("b")
        self.answer_with('{"sent":true,"mid":"p-1"}')
        self.send("b")
        self.post("p-1")
        self.is_free("a")

    def test_08_inherited_hold_survives_first_change(self):
        for change in ("drop copied", "drop unclear", "edit copied"):
            with self.subTest(change):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                if change == "drop unclear":
                    self.unclear_()
                else:
                    self.fleet("copy", "a", desk="decide")
                (self.odir / "holds.json").unlink()
                if change.startswith("drop"):
                    self.fleet("drop", "a", "--reason", "done")
                else:
                    self.add("a", "New text.", "--separate", thread=THREAD)
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.answer(n, "not sent")
                self.is_free("b")

    def test_08_refused_adapter_report_uses_the_verified_text(self):
        for posted, answer in (("Different words.", "sent"), (TEXT, "not sent")):
            with self.subTest(answer):
                self.tearDown(), self.doCleanups(), self.setUp()
                self.whosaid({"id": "a", "thread_id": THREAD, "text": TEXT})
                n = self.approve_shown("a")
                self.expire("a")
                out = self.press("a", posted, rc=1)
                self.assertIn("expired", out)
                self.draft("b", posted)
                self.is_held(n, "preview", "b")
                if answer == "sent":
                    self.assertNotIn("or not sent", out)
                    self.assertNotEqual(self.say("not sent %s" % n)[0], 0)
                    self.is_held(n, "preview", "b")
                self.answer(n, answer)
                self.shown("b")

    def test_08_repeated_refusal_keeps_readback(self):
        n = self.approved()
        self.expire("a")
        self.press("a", "Different words.", rc=1)
        out = self.press(rc=1)
        self.assertNotIn("or not sent", out)
        self.draft("b", "Different words.")
        self.is_held(n, "preview", "b")
        self.assertNotEqual(self.say("not sent %s" % n)[0], 0)
        self.answer(n, "sent")
        self.is_free("b")

    def test_08_a_draft_from_before_the_record(self):
        """Unclear or copied by a kit that wrote no holds.json: the ledger alone holds the text."""
        for name in ("unclear", "copied"):
            with self.subTest(name):
                self.tearDown(), self.doCleanups(), self.setUp()
                n = self.approved()
                if name == "unclear":
                    self.unclear_()
                else:
                    self.fleet("copy", "a", desk="decide")
                (self.odir / "holds.json").unlink()
                self.draft("b")
                self.is_held(n, "preview", "b")
                self.answer(n, "not sent")
                self.is_free("b")

    def test_11_a_chat_that_cannot_be_read_does_not_lock(self):
        self.setup_config(look=True)
        n = self.approved()
        self.press_unclear()
        self.assertEqual(self.say("not sent %s" % n)[0], 0)
        (self.root / "chat-fails").touch()
        self.draft("b")
        self.is_free("b")


class Unchanged(Hand):
    def test_a_draft_nobody_pressed(self):
        """No earlier press: no look at the chat before the card, one send, and the hold ends with it."""
        self.setup_config(look=True)
        self.approved()
        self.assertFalse((self.odir / "holds.json").exists())
        self.assertEqual(self.lines("looks"), [])
        self.send("a")
        self.assertEqual((self.state_of("a"), len(self.sent())), ("sent", 1))
        self.assertNotIn("holds", json.loads(self.fleet("status", "--json", desk="decide")))
        self.draft("b")
        self.is_free("b")


if __name__ == "__main__":
    unittest.main()
