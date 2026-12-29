#!/usr/bin/env python3
"""fleet outbox restore: a copy is joined into the live list, by the right callers only, and nothing it brings back can be
sent without a new card and a new typed send, also when it dies between two of its writes."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import fleet_outbox_living as living  # noqa: E402
from outbox_living_base import LivingBase  # noqa: E402

NAMES = {"ledger": "ledger.json", "approvals": "approvals.jsonl", "holds": "holds.json"}


class Restore(LivingBase):
    def setUp(self):
        super().setUp()
        self.site = {"PYTHONPATH": str(self.root / "site")}

    # ---- helpers

    def plant(self, kind, data=None, stood=999999999):
        """A copy of this list as it is now, or of these bytes, under the name the kit gives it."""
        data = (self.odir / NAMES[kind]).read_bytes() if data is None else data
        folder = self.odir / "backups"
        folder.mkdir(mode=0o700, exist_ok=True)
        name = "%s-20260101T000000.%06dZ-%d-%s.copy" % (kind, len(os.listdir(folder)), stood, hashlib.sha256(data).hexdigest()[:16])
        (folder / name).write_bytes(data)
        return name

    def restore(self, name, *more, desk="human", rc=0, **env):
        return self.fleet("restore", name, *more, desk=desk, rc=rc, **self.restore_on(**env))

    def lose(self, *ids):
        """Test code wrote its own rows over the ledger: these drafts are gone from it."""
        d = {k: v for k, v in self.ledger().items() if k not in ids}
        d["made-up"] = {"id": "made-up", "state": "drafted", "chat": "nobody"}
        (self.odir / "ledger.json").write_text(json.dumps(d))

    def journal(self):
        return [json.loads(x) for x in (self.odir / "approvals.jsonl").read_text().splitlines()]

    def approved(self, mid="d1", **kw):
        self.ready(mid, **kw)
        self.approve(mid)

    def not_sendable(self, mid="d1"):
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        n = len(self.sent())
        self.send(mid, rc=None)
        self.assertEqual(len(self.sent()), n, "the old draft went out")

    # ---- the commands

    def test_the_dry_run_changes_nothing_and_names_what_is_only_live(self):
        self.approved(text="A line nobody else may read.\n")
        name = self.plant("ledger")
        self.lose("d1")
        before = self.tree()
        out = self.restore(name)
        self.assertEqual(self.tree(), before)
        self.assertIn("comes back: d1 as verified", out)
        self.assertIn("only in the live list, stays: made-up (drafted)", out)
        self.assertNotIn("A line nobody", out)
        self.assertNotIn("Pat", out)

    def test_apply_is_off_in_this_version_and_changes_nothing(self):
        off = ("restore --apply is off in this version; nothing was changed. `fleet outbox restore COPY` still shows what a "
               "copy would bring back.")
        self.approved()
        names = [self.plant(kind) for kind in ("ledger", "approvals")]
        self.lose("d1")
        before = self.tree()
        for desk in ("human", "decide"):
            for name in names + ["no-such-copy"]:
                with self.subTest(desk=desk, name=name):
                    self.assertEqual(self.fleet("restore", name, "--apply", desk=desk, rc=1).strip(), "FAIL " + off)
                    self.assertEqual(self.tree(), before)
            shown = self.fleet("restore", names[0], desk=desk)
            self.assertIn("comes back: d1 as verified", shown)
            self.assertNotIn("--apply", shown)
            self.assertEqual(self.tree(), before)
        self.assertIn("--apply", self.restore(names[0]))  # control: with the switch on it names the next step and does it
        self.restore(names[0], "--apply")
        self.assertIn("d1", self.ledger())

    def test_who_may_run_it(self):
        self.approved()
        name = self.plant("ledger")
        self.lose("d1")
        before = self.tree()
        for desk in ("outbox", "worker"):
            for more in ((), ("--apply",)):
                out = self.restore(name, *more, desk=desk, rc=1)
                self.assertIn("only the live DECIDE desk or the human's own shell restores a list", out)
                self.assertNotIn("comes back", out)
        self.assertEqual(self.tree(), before)
        self.restore(name, "--apply", desk="decide")
        self.assertIn("d1", self.ledger())

    def test_a_damaged_copy_or_a_name_with_a_path_is_refused(self):
        self.approved()
        name, good = self.plant("ledger"), self.plant("ledger")
        self.lose("d1")
        folder = self.odir / "backups"
        (folder / name).write_bytes((folder / name).read_bytes()[:-20])
        changed = self.plant("ledger", b"{}")  # still a ledger, but not the one that was copied
        (folder / changed).write_bytes(b'{ }')
        broken = self.plant("ledger", b"[not a ledger")
        away = self.root / name
        away.write_bytes(b"{}")
        linked = "ledger-20260102T000000.000000Z-5-%s.copy" % hashlib.sha256(b"{}").hexdigest()[:16]
        (folder / linked).symlink_to(away)
        before = (self.odir / "ledger.json").read_bytes()
        for bad in (name, changed, broken, linked, str(folder / good), "../backups/" + good, "../ledger.json", "ledger.json", ".."):
            with self.subTest(bad):
                self.assertIn("FAIL restore:", self.restore(bad, "--apply", rc=1))
        self.assertEqual((self.odir / "ledger.json").read_bytes(), before)
        rows = {r["copy"]: r["rows"] for r in json.loads(self.fleet("backups", "--json"))["backups"]}
        self.assertIsNone(rows[name])
        self.assertIsNone(rows[changed])
        self.assertIsNone(rows[broken])
        self.assertNotIn(linked, rows)
        self.assertIn("comes back: d1", self.restore(good))  # control: without a path this one is fine

    def test_when_the_lists_cant_be_copied_first_nothing_is_restored(self):
        self.approved()
        name = self.plant("ledger")
        self.lose("d1")
        folder = self.root / "disk"
        folder.mkdir()
        (folder / "sitecustomize.py").write_text(
            "import errno, os\ndef full(*a, **k):\n    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))\nos.rename = full\n")
        before = (self.odir / "ledger.json").read_bytes(), (self.odir / "approvals.jsonl").read_bytes()
        out = self.restore(name, "--apply", rc=1, PYTHONPATH=str(folder))
        self.assertIn("nothing was restored", out)
        self.assertEqual(((self.odir / "ledger.json").read_bytes(), (self.odir / "approvals.jsonl").read_bytes()), before)

    def test_the_copy_in_use_is_not_thinned_out_by_its_own_restore(self):
        self.approved()
        name = self.plant("ledger", stood=0)
        self.lose("d1")
        for n in range(19):
            self.plant("ledger", b'{"x%d": {}}' % n, stood=1)
        self.restore(name, "--apply")
        self.assertTrue((self.odir / "backups" / name).exists())

    # ---- drafts

    def test_an_open_draft_comes_back_without_its_card_and_goes_out_only_after_a_new_one(self):
        self.approved()
        was = self.row("d1")
        name = self.plant("ledger")
        self.lose("d1")
        lost = (self.odir / "ledger.json").read_bytes()
        self.restore(name, "--apply")
        now = self.row("d1")
        self.assertEqual(now["state"], "verified")
        self.assertNotIn("sendPreview", now)
        self.assertNotEqual(now["sendRevision"], was.get("sendRevision"))
        self.assertTrue(all(r["voided"] for r in self.journal()))
        self.assertIn("made-up", self.ledger())
        self.assertIn(lost, [p.read_bytes() for p in (self.odir / "backups").glob("ledger-*")])
        self.not_sendable()
        card = self.preview("d1")
        self.assertGreater(card["number"], was["sendPreview"]["number"])
        self.not_sendable()
        self.approve("d1")
        self.send("d1")
        self.assertEqual(len(self.sent()), 1)

    def test_a_draft_sent_after_the_copy_never_comes_back_open(self):
        for n, gone in enumerate(((), ("approvals.jsonl",), ("log.jsonl",), ("approvals.jsonl", "log.jsonl"))):
            with self.subTest(lost_too=gone):
                mid = "s%d" % n
                self.answer_with('{"sent":true,"mid":"m%d"}' % n)
                self.approved(mid, text="Text %d.\n" % n, thread="t-s%d" % n)
                name = self.plant("ledger")
                self.send(mid)
                self.lose(mid)
                kept = {x: (self.odir / x).read_bytes() for x in gone}
                for x in gone:
                    (self.odir / x).unlink()
                self.assertIn("comes back: %s as delivery-unclear" % mid, self.restore(name))
                self.restore(name, "--apply")
                self.assertEqual(self.row(mid)["state"], "delivery-unclear")
                self.not_sendable(mid)
                for x in kept:
                    (self.odir / x).write_bytes(kept[x])

    def test_a_used_approval_the_log_says_nothing_about_is_enough(self):
        self.approved()  # the send spent the approval and died before the log had a line about it
        name = self.plant("ledger")
        self.answer_with('{"sent":true,"mid":"m1"}')
        self.send("d1")
        self.lose("d1")
        rows = [x for x in (self.odir / "log.jsonl").read_text().splitlines(True) if json.loads(x)["event"] in ("add", "verified")]
        (self.odir / "log.jsonl").write_text("".join(rows))
        self.assertIn("comes back: d1 as delivery-unclear (its approval was used)", self.restore(name, "--apply"))
        self.not_sendable()

    def test_a_staged_draft_an_open_question_and_damaged_approval_lines(self):
        self.approved()
        row = self.row("d1")
        staged = self.plant("ledger", json.dumps({"d1": dict(row, state="staged", stagedAt=row["updatedAt"], stagedTab="t")}).encode())
        asked = self.plant("ledger", json.dumps({"d1": dict(row, sentAsk={"at": row["updatedAt"]})}).encode())
        plain = self.plant("ledger")
        self.lose("d1")
        self.assertIn("comes back: d1 as delivery-unclear (it had an open question", self.restore(asked))
        self.restore(staged, "--apply")
        self.assertEqual(self.row("d1")["state"], "verified")
        self.assertFalse({"stagedAt", "stagedTab", "sendPreview"} & set(self.row("d1")))
        self.not_sendable()
        self.lose("d1")
        with (self.odir / "approvals.jsonl").open("a") as f:
            f.write('{"id": "d1", "appro')
        self.assertIn("comes back: d1 as delivery-unclear (the approval list has damaged", self.restore(plain, "--apply"))
        self.assertIn('{"id": "d1", "appro', (self.odir / "approvals.jsonl").read_text())
        self.not_sendable()

    def test_a_live_sent_or_unclear_row_wins(self):
        self.approved("a", thread="t-a", text="One.\n")
        self.approved("b", thread="t-b", text="Two.\n")
        name = self.plant("ledger")
        self.send("a")
        self.answer_with("no idea", 3)
        self.send("b")
        out = self.restore(name, "--apply")
        self.assertIn("differs, the live row stays: a (sent; in the copy verified)", out)
        self.assertEqual((self.row("a")["state"], self.row("b")["state"]), ("sent", "delivery-unclear"))

    def test_a_try_settled_as_not_sent_can_come_back_open_and_one_by_word_of_sent_cant(self):
        this = self.unclear("a", thread="t-a", text="One.\n")
        self.ready("b", thread="t-b", text="Two.\n")
        name = self.plant("ledger", json.dumps({
            k: dict(v, state="verified", approval=None) for k, v in self.ledger().items()}).encode())
        self.fleet("answer", "a", "not-sent", "--attempt", this, desk="decide")
        self.fleet("mark-sent", "b", desk="human")
        self.lose("a", "b")
        self.restore(name, "--apply")
        self.assertEqual((self.row("a")["state"], self.row("b")["state"]), ("verified", "delivery-unclear"))
        self.not_sendable("a")

    def test_a_try_that_failed_then_went_out_by_hand_or_was_dropped_stays_unclear(self):
        """The kit's own copy from the middle of the first try says unclear. The approval list proves that try sent
        nothing, but not what happened to the draft after it."""
        self.configure(send={"not_delivered_exit": [1]})
        for mid, end in (("a", ("mark-sent", "a")), ("b", ("drop", "b", "--reason", "sent by phone"))):
            self.ready(mid, thread="t-" + mid, text="Text %s.\n" % mid)
            self.approve(mid)
            self.answer_with(json.dumps({"ok": False, "sent": False, "result": "not_sent", "exit": 1, "error": "x"}), 1)
            self.send(mid, rc=None)
            self.assertEqual(self.row(mid)["state"], "verified")
            self.fleet(*end, desk="human")
            for approvals_too in (False, True):
                with self.subTest(mid, approvals_too=approvals_too):
                    mine = [b["copy"] for b in json.loads(self.fleet("backups", "--json"))["backups"] if b["list"] == "ledger"]
                    mine = [c for c in mine if json.loads((self.odir / "backups" / c).read_text()).get(mid, {}).get("state")
                            == "delivery-unclear"]
                    self.assertTrue(mine, "the kit kept no copy from the middle of the try")
                    self.lose(mid)
                    approvals = self.plant("approvals")
                    if approvals_too:  # the approvals are gone as well and come back after the ledger
                        (self.odir / "approvals.jsonl").write_text("")
                    self.restore(mine[-1], "--apply")
                    if approvals_too:
                        self.restore(approvals, "--apply")
                    self.assertEqual(json.loads(self.fleet("show", mid, "--json"))["state"], "delivery-unclear")
                    self.not_sendable(mid)

    def test_a_dropped_draft_stays_dropped_and_a_joined_one_is_not_opened(self):
        self.ready("a", thread="t-a")
        self.ready("b", thread="t-b", text="Two.\n")
        self.ready("c", thread="t-b", text="Three.\n")
        name = self.plant("ledger")
        self.fleet("drop", "a", "--reason", "not needed")
        self.add("c", "Three.\n", "--join", "b", thread="t-b")
        self.lose("a", "c")
        self.assertIn("comes back: c as delivery-unclear (its text went into b)", self.restore(name))
        self.lose("b")  # then only the log knows
        self.restore(name, "--apply")
        self.assertEqual((self.row("a")["state"], self.row("c")["state"]), ("dropped", "delivery-unclear"))

    def test_a_sent_row_whose_hold_is_open_doesnt_free_the_same_text_elsewhere(self):
        self.unclear("a", thread="t-1")
        gone = self.row("a")
        name = self.plant("ledger", json.dumps({"a": dict(gone, state="sent", sentAt="2026-01-01T00:00:00Z",
                                                          sentBy="outbox")}).encode())
        self.lose("a")
        self.ready("b", thread="t-1")
        self.preview("b", rc=None)
        self.restore(name, "--apply")
        self.assertEqual(self.row("a")["state"], "delivery-unclear")
        self.fleet("approve", "b", "--version", (self.row("b").get("sendPreview") or {}).get("version", "x"), "--words",
                   "send 9", desk="decide", rc=None)
        self.not_sendable("b")

    def test_a_ledger_nobody_can_read(self):
        self.approved()
        name = self.plant("ledger")
        (self.odir / "ledger.json").write_text("{torn")
        self.assertIn("the live ledger list can't be read", self.restore(name))
        self.restore(name, "--apply")
        self.assertEqual(self.row("d1")["state"], "verified")
        self.assertIn(b"{torn", [p.read_bytes() for p in (self.odir / "backups").glob("ledger-*")])
        self.not_sendable()

    # ---- approvals

    def test_approvals_from_a_copy_come_back_voided(self):
        self.approved()
        name = self.plant("approvals")
        (self.odir / "approvals.jsonl").write_text('{"id": "other", "approval": "ap-live", "used": true}\n')
        out = self.restore(name)
        self.assertIn("only in the live list, stays: approval ap-live of other, used", out)
        self.restore(name, "--apply")
        rows = self.journal()
        self.assertEqual([r["id"] for r in rows], ["d1", "other"])
        self.assertTrue(rows[0]["voided"])
        self.assertNotIn("voided", rows[1])
        self.not_sendable()  # the ledger still has the card this approval was given for

    def test_used_or_voided_since_the_copy_wins(self):
        self.approved("a", thread="t-a", text="One.\n")
        self.approved("b", thread="t-b", text="Two.\n")
        name = self.plant("approvals")
        self.send("a")
        self.fleet("snooze", "b", "30")
        before = (self.odir / "approvals.jsonl").read_bytes()
        self.assertIn("nothing to restore", self.restore(name, "--apply"))
        self.assertEqual((self.odir / "approvals.jsonl").read_bytes(), before)
        self.assertTrue(any(r["used"] for r in self.journal() if r["id"] == "a"))
        self.assertTrue(all(r["voided"] for r in self.journal() if r["id"] == "b"))

    def test_used_or_voided_in_the_copy_wins_over_an_older_live_list(self):
        self.approved("a", thread="t-a", text="One.\n")
        self.approved("b", thread="t-b", text="Two.\n")
        older, ledger = (self.odir / "approvals.jsonl").read_bytes(), (self.odir / "ledger.json").read_bytes()
        self.answer_with("no idea", 3)
        self.send("a")
        self.fleet("snooze", "b", "30")
        name = self.plant("approvals")
        (self.odir / "approvals.jsonl").write_bytes(older)
        (self.odir / "ledger.json").write_bytes(ledger)
        self.restore(name, "--apply")
        (self.root / "chat.json").write_text("[]")
        for mid in "ab":
            self.not_sendable(mid)
        self.assertEqual(json.loads(self.fleet("show", "a", "--json"))["state"], "delivery-unclear")

    def test_an_answer_in_a_copy_never_closes_a_question_that_is_open_now(self):
        this = self.unclear("a")
        old = (self.odir / "ledger.json").read_bytes(), (self.odir / "approvals.jsonl").read_bytes()
        self.fleet("answer", "a", "not-sent", "--attempt", this, desk="decide")
        name = self.plant("approvals")
        (self.odir / "ledger.json").write_bytes(old[0])
        for live in (old[1], b""):
            (self.odir / "approvals.jsonl").write_bytes(live)
            self.restore(name, "--apply")
            self.assertEqual(json.loads(self.fleet("show", "a", "--json"))["state"], "delivery-unclear")
            self.assertIn(this, [r["approval"] for r in living.unsettled(self.journal())])
            self.not_sendable("a")

    def test_card_numbers_never_go_down(self):
        self.approved()
        rows = [dict(r, number=40) for r in self.journal()]
        cases = {"approvals": b"".join(json.dumps(r).encode() + b"\n" for r in rows),
                 "ledger": json.dumps({"old": dict(self.row("d1"), id="old", sendPreview=dict(
                     self.row("d1")["sendPreview"], number=50))}).encode()}
        for kind, least in (("approvals", 40), ("ledger", 50)):
            with self.subTest(kind):
                self.restore(self.plant(kind, cases[kind]), "--apply")
                self.assertGreaterEqual(int((self.odir / "preview-sequence").read_text()), least)
        self.ready("d2", text="Two.\n", thread="t-2")
        self.assertGreater(self.preview("d2")["number"], 50)

    # ---- holds

    def test_holds_are_joined_and_go_on_holding(self):
        self.unclear("a", thread="t-1")
        name = self.plant("holds")
        held = json.loads((self.odir / "holds.json").read_text())[0]
        live = dict(held, key="live-hold", id="z", hashes=["0" * 64], keys=[], places=[dict(held["places"][0], thread="t-9")])
        (self.odir / "holds.json").write_text(json.dumps([live]))
        out = self.restore(name)
        self.assertIn("only in the live list, stays: hold live-hold of z", out)
        self.restore(name, "--apply")
        self.assertEqual({r["key"] for r in json.loads((self.odir / "holds.json").read_text())}, {"live-hold", held["key"]})
        self.lose("a")
        self.ready("b", thread="t-1")
        self.approve_anyway("b")
        self.not_sendable("b")

    def test_an_answered_hold_in_a_copy_never_ends_one_that_holds_now(self):
        self.ready("a", thread="t-1")
        self.fleet("copy", "a")
        held = json.loads((self.odir / "holds.json").read_text())[0]
        name = self.plant("holds", json.dumps([dict(held, key="answered", answer="sent", answeredAt=held["since"])]).encode())
        (self.odir / "holds.json").unlink()
        self.ready("b", thread="t-1")
        self.approve_anyway("b")
        self.not_sendable("b")  # control: the ledger alone holds this text
        with contextlib.suppress(FileNotFoundError):
            (self.odir / "holds.json").unlink()  # the lines above may have written it down
        self.restore(name, "--apply")
        self.approve_anyway("b")
        self.not_sendable("b")
        self.assertTrue([r for r in json.loads((self.odir / "holds.json").read_text()) if not r.get("answer")])

    def approve_anyway(self, mid):
        out = self.fleet("preview", mid, desk="decide", rc=None)
        if out.startswith("{"):
            card = json.loads(out)
            self.fleet("approve", mid, "--version", card["version"], "--words", "send %s" % card["label"], desk="decide", rc=None)

    # ---- a crash between the writes

    def test_no_crash_point_leaves_anything_sendable_and_a_second_run_finishes(self):
        points = [w + x for x in ("preview-sequence", "approvals.jsonl", "ledger.json") for w in ("before:", "after:")]
        for n, crash in enumerate(points):
            with self.subTest(crash):
                mid = "c%d" % n
                self.approved(mid, text="Text %d.\n" % n, thread="t-c%d" % n)
                name = self.plant("ledger")
                self.lose(mid)
                (self.odir / "preview-sequence").unlink()  # so that it is written too
                self.restore(name, "--apply", rc=None, CRASH=crash, **self.site)
                there = mid in self.ledger()
                self.not_sendable(mid)
                self.assertEqual(there, crash == "after:ledger.json")  # control: it died where it should
                self.restore(name, "--apply")
                self.assertEqual(self.row(mid)["state"], "verified")
                self.not_sendable(mid)

    def test_a_crash_while_approvals_or_holds_come_back(self):
        self.approved()
        approvals, holds = self.plant("approvals"), None
        self.unclear("h", thread="t-h", text="Held.\n")
        holds = self.plant("holds")
        (self.odir / "approvals.jsonl").write_text("")
        (self.odir / "holds.json").write_text("[]")
        for name, file in ((approvals, "approvals.jsonl"), (holds, "holds.json")):
            for when in ("before:", "after:"):
                with self.subTest(when + file):
                    self.restore(name, "--apply", rc=None, CRASH=when + file, **self.site)
                    self.not_sendable()
                    self.not_sendable("h")
        self.assertTrue(json.loads((self.odir / "holds.json").read_text()))
        self.assertTrue(all(r["voided"] for r in self.journal()))


if __name__ == "__main__":
    unittest.main()
