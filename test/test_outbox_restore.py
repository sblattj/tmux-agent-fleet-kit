#!/usr/bin/env python3
"""fleet outbox restore: a copy is joined into the live list, by the right callers only, and nothing it brings back can be
sent without a new card and a new typed send, also when it dies between two of its writes."""
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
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

    def new_one_is_held(self, mid, **kw):
        """A new draft with the same text can't go out there; in another thread it can (control)."""
        self.add(mid, "The report is done.\n", "--separate", **kw)
        self.fleet("verify", mid)
        self.approve_anyway(mid)
        self.not_sendable(mid)
        self.fleet("drop", mid, "--reason", "held")
        self.add(mid + "-elsewhere", "The report is done.\n", "--separate", thread="t-elsewhere-" + mid)
        self.fleet("verify", mid + "-elsewhere")
        self.approve(mid + "-elsewhere")
        n = len(self.sent())
        self.send(mid + "-elsewhere")
        self.assertEqual(len(self.sent()), n + 1)

    def not_sendable(self, mid="d1"):
        self.answer_with('{"sent":true,"mid":"second-mid"}')
        n = len(self.sent())
        self.send(mid, rc=None)
        self.assertEqual(len(self.sent()), n, "the old draft went out")

    # ---- the commands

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
            self.assertIn("comes back: d1 as dropped", shown)
            self.assertNotIn("--apply", shown)
            self.assertEqual(self.tree(), before)
        self.assertIn("--apply", self.restore(names[0]))  # control: with the switch on it names the next step and does it
        self.restore(names[0], "--apply")
        self.assertIn("d1", self.ledger())

    def test_the_dry_run_changes_nothing_and_names_what_is_only_live(self):
        self.approved(text="A line nobody else may read.\n")
        name = self.plant("ledger")
        self.lose("d1")
        before = self.tree()
        out = self.restore(name)
        self.assertEqual(self.tree(), before)
        self.assertIn("comes back: d1 as dropped", out)
        self.assertIn("only in the live list, stays: made-up (drafted)", out)
        self.assertIn("live draft: made-up as delivery-unclear", out)
        self.assertIn("fleet outbox restore %s --apply. That closes every open draft" % name, out)
        self.assertNotIn("A line nobody", out)
        self.assertNotIn("Pat", out)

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

    def test_an_open_draft_comes_back_closed_and_its_text_goes_out_once_as_a_new_draft(self):
        self.approved()
        was = self.row("d1")
        name = self.plant("ledger")
        self.lose("d1")
        lost = (self.odir / "ledger.json").read_bytes()
        self.restore(name, "--apply")
        now = self.row("d1")
        self.assertEqual((now["state"], now["droppedReason"]), ("dropped", "closed by the restore of " + name))
        self.assertNotIn("sendPreview", now)
        self.assertNotEqual(now["sendRevision"], was.get("sendRevision"))
        self.assertTrue(all(r["voided"] for r in self.journal()))
        self.assertIn("made-up", self.ledger())
        self.assertIn(lost, [p.read_bytes() for p in (self.odir / "backups").glob("ledger-*")])
        self.not_sendable()
        self.ready("d2")
        card = self.preview("d2")
        self.assertGreater(card["number"], was["sendPreview"]["number"])
        self.not_sendable("d2")
        self.approve("d2")
        self.send("d2")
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
        self.assertEqual(self.row("d1")["state"], "dropped")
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

    def test_a_try_settled_as_not_sent_comes_back_closed_and_one_by_word_of_sent_as_a_question(self):
        this = self.unclear("a", thread="t-a", text="One.\n")
        self.ready("b", thread="t-b", text="Two.\n")
        name = self.plant("ledger", json.dumps({
            k: dict(v, state="verified", approval=None) for k, v in self.ledger().items()}).encode())
        self.fleet("answer", "a", "not-sent", "--attempt", this, desk="decide")
        self.fleet("mark-sent", "b", desk="human")
        self.lose("a", "b")
        self.restore(name, "--apply")
        self.assertEqual((self.row("a")["state"], self.row("b")["state"]), ("dropped", "delivery-unclear"))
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
        self.new_one_is_held("c", thread="t-1")

    def test_a_ledger_nobody_can_read(self):
        self.approved()
        name = self.plant("ledger")
        (self.odir / "ledger.json").write_text("{torn")
        self.assertIn("the live ledger list can't be read", self.restore(name))
        self.restore(name, "--apply")
        self.assertEqual(self.row("d1")["state"], "dropped")
        self.assertIn(b"{torn", [p.read_bytes() for p in (self.odir / "backups").glob("ledger-*")])
        self.not_sendable()

    # ---- approvals

    def test_approvals_from_a_copy_come_back_voided(self):
        self.approved()
        name, carded = self.plant("approvals"), (self.odir / "ledger.json").read_bytes()
        (self.odir / "approvals.jsonl").write_text('{"id": "other", "approval": "ap-live", "used": true}\n')
        out = self.restore(name)
        self.assertIn("only in the live list, stays: approval ap-live of other, used", out)
        self.restore(name, "--apply")
        rows = self.journal()
        self.assertEqual([r["id"] for r in rows], ["d1", "other"])
        self.assertTrue(rows[0]["voided"])
        self.assertNotIn("voided", rows[1])
        self.not_sendable()
        (self.odir / "ledger.json").write_bytes(carded)  # also with the card this approval was given for
        self.not_sendable()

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
        (self.odir / "ledger.json").write_bytes(ledger)  # also with the cards these approvals were given for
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
        self.new_one_is_held("c", thread="t-1")
        self.assertTrue([r for r in json.loads((self.odir / "holds.json").read_text()) if not r.get("answer")])

    def test_a_second_restore_before_anything_asks_keeps_the_text_held(self):
        self.ready("a", thread="t-1")
        self.fleet("copy", "a")
        held = json.loads((self.odir / "holds.json").read_text())[0]

        def answered(key):
            return self.plant("holds", json.dumps([dict(held, key=key, answer="sent", answeredAt=held["since"])]).encode())
        older, name = answered("older"), answered("answered")
        (self.odir / "holds.json").unlink()
        was = self.saved()
        for case, copy in (("same", name), ("older", older)):
            with self.subTest(case):
                self.put_back(was)
                self.assertIn("OK restored", self.restore(name, "--apply"))
                out = self.restore(copy, "--apply")
                self.assertIn("OK nothing to restore" if copy == name else "OK restored", out)
                self.new_one_is_held("b-" + case, thread="t-1")

    def approve_anyway(self, mid):
        out = self.fleet("preview", mid, desk="decide", rc=None)
        if out.startswith("{"):
            card = json.loads(out)
            self.fleet("approve", mid, "--version", card["version"], "--words", "send %s" % card["label"], desk="decide", rc=None)

    # ---- every open draft is closed

    def lists(self):
        """One copy of each list with something to bring back. The live ledger still has the approved draft "live"."""
        self.unclear("gone", thread="t-g", text="Gone.\n")
        self.approved("live", thread="t-live", text="Live text.\n")
        names = {kind: self.plant(kind) for kind in NAMES}
        self.lose("gone")
        rows = [r for r in self.journal() if r["id"] != "gone"]
        (self.odir / "approvals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (self.odir / "holds.json").write_text("[]")
        return names

    def saved(self):
        files = [self.odir / n for n in list(NAMES.values()) + ["log.jsonl"]]
        return {p.name: p.read_bytes() if p.exists() else None for p in files}

    def put_back(self, was):
        for n, data in was.items():
            (self.odir / n).unlink(missing_ok=True)
            if data is not None:
                (self.odir / n).write_bytes(data)

    def test_a_restore_of_any_list_closes_the_live_drafts_and_says_what_was_in_them(self):
        names = self.lists()
        self.ready("staged", thread="t-s", text="Staged text.\n")
        self.edit("staged", state="staged", stagedAt="2026-01-01T00:00:00Z", stagedTab="t")
        was = self.saved()
        for kind, name in names.items():
            with self.subTest(kind):
                self.put_back(was)
                revision = self.row("live").get("sendRevision")
                out = self.restore(name, "--apply")
                row = self.row("live")
                self.assertEqual((row["state"], row["droppedReason"]), ("dropped", "closed by the restore of " + name))
                self.assertFalse({"sendPreview", "approval"} & set(row))
                self.assertNotEqual(row["sendRevision"], revision)
                self.assertRegex(out, r"live draft: live as dropped\n +chat: Pat, topic: none\n +\| Live text\.\n")
                self.assertRegex(out, r"\| Staged text\.\n +it may still stand in the chat app's box\n")
                self.assertIn("Don't stop it half way", out)
                self.assertIn("a second run is safe", out)
                self.assertTrue(all(r["used"] or r.get("voided") for r in self.journal()))
                self.assertEqual(self.row("staged")["state"], "dropped")
                self.not_sendable("live")

    def test_a_restore_with_nothing_to_bring_back_closes_nothing(self):
        self.approved()
        names = [self.plant(k) for k in ("ledger", "approvals")]
        before = self.saved()
        for name in names:
            self.assertIn("OK nothing to restore", self.restore(name, "--apply"))
        self.assertEqual(self.saved(), before)

    def test_a_stop_at_any_write_and_a_second_run_end_like_a_run_without_a_stop(self):
        names = self.lists()
        was = self.saved()

        def end():
            rows = {k: (v["state"], v.get("approval"), v.get("droppedReason")) for k, v in self.ledger().items()}
            return (rows, sorted((r["id"], r["used"], bool(r.get("voided"))) for r in self.journal()),
                    sorted(r["id"] for r in json.loads((self.odir / "holds.json").read_text())))
        for kind, name in names.items():
            self.put_back(was)
            self.restore(name, "--apply")
            whole = end()
            for file in ("ledger.json", "approvals.jsonl") + (("holds.json",) if kind == "holds" else ()):
                for when in ("before:", "after:"):
                    with self.subTest(kind=kind, crash=when + file):
                        self.put_back(was)
                        self.restore(name, "--apply", rc=None, CRASH=when + file, **self.site)
                        closed = self.row("live")["state"] == "dropped"
                        self.assertEqual(closed, when + file != "before:ledger.json")  # control: it died where it should
                        if closed:
                            self.not_sendable("live")
                        self.restore(name, "--apply")
                        self.assertEqual(end(), whole)
                        self.assertIn("nothing to restore", self.restore(name, "--apply"))

    def test_a_try_only_the_copy_knows_becomes_a_question_with_its_number(self):
        self.approved()
        was = self.saved()
        self.answer_with("no idea", 3)
        self.send("d1")
        name = self.plant("approvals")
        this = self.row("d1")["approval"]
        self.put_back(was)
        (self.odir / "holds.json").write_text("[]")
        out = self.restore(name, "--apply")
        self.assertEqual((self.row("d1")["state"], self.row("d1")["approval"]), ("delivery-unclear", this))
        n = self.row("d1")["sendPreview"]["number"]
        self.assertIn("have DECIDE show its card and type sent %d or not sent %d" % (n, n), out)
        self.not_sendable()
        self.fleet("preview", "d1", "--card", desk="decide")
        self.typed("not sent %d" % n)
        self.assertNotIn("sendPreview", self.row("d1"))
        self.not_sendable()

    def test_a_hand_copied_draft_without_its_hold_becomes_a_question(self):
        self.ready("a", thread="t-1")
        self.fleet("copy", "a", desk="human")
        self.ready("other", thread="t-2", text="Other.\n")
        name = self.plant("ledger")
        self.lose("other")
        d = self.ledger()
        d["a"] = json.loads((self.odir / "backups" / name).read_text())["a"]
        (self.odir / "ledger.json").write_text(json.dumps(d))
        was = self.saved()
        for held in (True, False):
            with self.subTest(hold_row=held):
                self.put_back(was)
                if not held:
                    (self.odir / "holds.json").write_text("[]")
                self.restore(name, "--apply")
                self.assertEqual(self.row("a")["state"], "dropped" if held else "delivery-unclear")
                self.new_one_is_held("b-%s" % held, thread="t-1")

    def test_a_list_nobody_can_read_doesnt_stop_it_or_is_refused(self):
        names = self.lists()
        was = self.saved()
        for kind in NAMES:
            for torn in NAMES.values():
                with self.subTest(copy=kind, torn=torn):
                    self.put_back(was)
                    (self.odir / torn).write_text("{torn")
                    before = self.saved()
                    self.assertIn("dry run", self.restore(names[kind]))
                    self.assertEqual(self.saved(), before)
                    refused = torn == "ledger.json" and kind != "ledger"
                    out = self.restore(names[kind], "--apply", rc=1 if refused else 0)
                    if refused:
                        self.assertIn("restore a ledger copy first", out)
                        self.assertEqual(self.saved(), before)
                    else:
                        self.assertNotIn(self.row("live")["state"], ("drafted", "verified", "staged", "stale"))
                        self.not_sendable("live")

    def test_a_send_that_is_running_stops_the_restore(self):
        self.approved("gone", thread="t-g", text="Gone.\n")
        name = self.plant("ledger")
        self.lose("gone")
        self.approved("d1", text="Slow.\n")
        (self.root / "hold").touch()
        p = self.start("send", "d1", desk="outbox", signal="sending")
        before = (self.odir / "ledger.json").read_bytes()
        self.assertIn("d1 is being sent right now", self.restore(name, "--apply", rc=1))
        self.assertEqual((self.odir / "ledger.json").read_bytes(), before)
        (self.root / "hold").unlink()
        p.communicate(timeout=60)
        self.restore(name, "--apply")
        self.assertEqual((self.row("d1")["state"], self.row("gone")["state"]), ("sent", "dropped"))

    def test_a_retry_the_kit_was_about_to_carry_on_is_closed_too(self):
        this = self.unclear("d1")
        self.ready("gone", thread="t-g", text="Gone.\n")
        name = self.plant("ledger")
        self.lose("gone")
        spent = next(r for r in self.journal() if r["approval"] == this and r["used"])
        with (self.odir / "approvals.jsonl").open("a") as f:  # it died right after the proof that nothing went out
            f.write(json.dumps(dict(spent, outcome="not-sent", outcomeBy="adapter", outcomeAt=spent["at"])) + "\n")
            f.write(json.dumps(dict(spent, approval=living.retry_id(this), used=False, retryOf=this)) + "\n")
        self.assertEqual(self.row("d1")["state"], "delivery-unclear")  # control: only the restore can finish it
        self.restore(name, "--apply")
        self.assertEqual(self.row("d1")["state"], "dropped")
        self.not_sendable()

    def test_the_chat_app_can_neither_reopen_a_closed_draft_nor_lose_its_box_row(self):
        row = {"id": "w1", "chat": "Pat", "state": "verified", "sha": "ab" * 32}
        (self.root / "list.json").write_text(json.dumps([row]))
        self.fleet("sync")
        self.ready("gone", thread="t-g", text="Gone.\n", chat="Ann")
        name = self.plant("ledger")
        self.lose("gone")
        d = self.ledger()
        d["w1"] = json.loads((self.odir / "backups" / name).read_text())["w1"]
        d["compose:x"] = {"id": "compose:x", "chat": "x", "state": "staged", "orphan": True, "source": "compose", "sha": "cd" * 32}
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.restore(name, "--apply")
        self.assertEqual((self.row("w1")["state"], self.row("compose:x")["state"]), ("dropped", "staged"))
        for state in ("drafted", "verified", "staged"):
            (self.root / "list.json").write_text(json.dumps([dict(row, state=state)]))
            self.fleet("sync")
            self.assertEqual(self.row("w1")["state"], "dropped")

    def test_a_joined_draft_comes_with_a_warning(self):
        self.merged("m")
        name = self.plant("approvals")
        (self.odir / "approvals.jsonl").write_text("")
        self.assertIn("it joins more than one text: look in the chat", self.restore(name, "--apply"))
        self.assertEqual(self.row("m")["state"], "dropped")

    # ---- more than one try of a draft is open: each answer is about the try it names

    def tries(self, n, order=("approvals", "holds"), reply=False):
        """Draft d1 after n tries whose question is open, cards 1 to n. Returns their approvals, the first try first.
        reply: a reply came after each card, so the approved ones are 1b, 2b."""
        copies, tries, self.cards = [], [], {}
        self.ready("d1")
        for i in range(n):
            if reply:
                self.preview("d1")
                self.says("reply-%d" % i, "reply %d" % i)
            self.approve("d1")
            self.answer_with("no idea", 3)
            self.send("d1")
            tries.append(self.row("d1")["approval"])
            self.cards[tries[-1]] = self.row("d1")["sendPreview"]
            if i < n - 1:
                copies += [self.plant(kind) for kind in order]
                self.fleet("answer", "d1", "not-sent", "--attempt", tries[-1], desk="decide")
        (self.odir / "approvals.jsonl").write_text("".join(
            json.dumps(r) + "\n" for r in self.journal() if r["approval"] == tries[-1]))
        rows = json.loads((self.odir / "holds.json").read_text())
        (self.odir / "holds.json").write_text(json.dumps([r for r in rows if r["attempt"] == tries[-1]]))
        for name in copies:
            self.restore(name, "--apply")
        self.assertEqual({r["approval"] for r in living.unsettled(self.journal())}, set(tries))
        self.card("d1")
        return tries

    def says_to(self, words):
        """The human types it, and DECIDE runs the command it names, if any. Returns what the human reads."""
        said, real = [], self.fleet
        self.fleet = lambda *a, **kw: said.append(real(*a, **kw)) or said[-1]
        try:
            self.typed(words)
        finally:
            del self.fleet
        return " ".join(said).strip()

    def nothing_recorded(self, words):
        before = self.saved()
        p = subprocess.run(self.argv(desk="decide")[:-1] + ["decisions", "queue", "input", "--", words], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=90)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("nothing was recorded", p.stdout)
        self.assertEqual(self.saved(), before)

    def is_sent_by(self, attempt, number):
        row = self.row("d1")
        self.assertEqual((row["state"], row["approval"], row["sendPreview"]["number"]), ("sent", attempt, number))
        for k in ("number", "letter", "version", "what"):  # the card of that very try
            self.assertEqual(row["sendPreview"].get(k) or "", self.cards[attempt].get(k) or "", k)
        self.assertIn("d1 is sent", self.fleet("preview", "d1", desk="decide", rc=1))
        self.not_sendable("d1")

    def held_as(self):
        """The numbers that answer what still holds d1's text, from the list."""
        return [h["labels"] for h in json.loads(self.fleet("status", "--json")).get("holds", []) if h["id"] == "d1"]

    def test_not_sent_about_one_try_leaves_a_draft_sent_by_another_try(self):
        for sent, other in ((1, 2), (2, 1)):
            with self.subTest(sent=sent):
                self.doCleanups()
                self.setUp()
                tries = self.tries(2)
                card = self.row("d1")["sendPreview"]
                self.assertEqual(self.says_to("sent %d" % sent), "OK d1 is sent")
                self.assertEqual(self.row("d1")["sendPreview"] == card, sent == 2)  # its own card stays as it is
                self.assertTrue(self.row("d1")["sendPreview"]["at"])
                self.assertEqual(self.says_to("not sent %d" % other), "OK draft %d d1: not sent. The hold on its text is over; "
                                 "nothing else changed, because another try of it is recorded as sent" % other)
                self.is_sent_by(tries[sent - 1], sent)
                self.nothing_recorded("not sent %d" % other)
                self.is_sent_by(tries[sent - 1], sent)

    def test_the_letter_of_a_card_stays_with_its_number(self):
        tries = self.tries(2, reply=True)
        self.assertEqual(self.label, "2b")
        self.says_to("sent 1b")
        self.is_sent_by(tries[0], 1)
        self.says_to("not sent 2b")
        self.is_sent_by(tries[0], 1)
        self.assertIn("the send recorded on human's word is undone", self.says_to("not sent 1b"))  # its own card still answers it

    def test_the_same_with_not_sent_typed_first(self):
        for sent, other in ((1, 2), (2, 1)):
            with self.subTest(sent=sent):
                self.doCleanups()
                self.setUp()
                tries = self.tries(2)
                self.assertIn("another try of it is still unclear, so it stays held", self.says_to("not sent %d" % other))
                self.assertEqual(self.row("d1")["state"], "delivery-unclear")
                self.not_sendable("d1")
                self.card("d1")
                self.assertEqual(self.label, str(sent))
                self.assertEqual(self.says_to("sent %d" % sent), "OK d1 is sent")
                self.nothing_recorded("not sent %d" % other)
                self.is_sent_by(tries[sent - 1], sent)

    def test_a_slip_takes_back_that_answer_only(self):
        first, second = self.tries(2)
        self.says_to("sent 1")
        self.assertIn("the send recorded on human's word is undone; another try of it is still unclear", self.says_to("not sent 1"))
        self.assertEqual((self.row("d1")["state"], self.row("d1")["approval"]), ("delivery-unclear", second))
        self.assertEqual([r["approval"] for r in living.unsettled(self.journal())], [second])
        self.assertEqual(self.held_as(), [["2"]])
        self.new_one_is_held("new")
        self.not_sendable("d1")
        self.card("d1")
        self.assertEqual(self.label, "2")
        self.says_to("sent 2")
        self.is_sent_by(second, 2)

    def test_not_sent_about_one_try_ends_that_hold_only(self):
        tries = self.tries(3)
        self.says_to("sent 3")
        self.assertEqual(self.says_to("not sent 1"), "OK draft 1 d1: not sent. Another send of it is still unclear, so its text "
                         "stays held; nothing else changed, because another try of it is recorded as sent")
        self.assertEqual(self.held_as(), [["2"]])
        self.new_one_is_held("new")
        self.add("same", "The report is done.\n", "--separate")
        self.fleet("verify", "same")
        self.assertIn("type sent 2 or not sent 2 in DECIDE", self.fleet("preview", "same", desk="decide", rc=1))
        self.assertIn("The hold on its text is over", self.says_to("not sent 2"))  # and its number answers it
        self.assertEqual(self.held_as(), [])
        self.is_sent_by(tries[2], 3)

    def test_sent_about_another_try_ends_every_hold_on_the_text(self):
        tries = self.tries(3)
        self.says_to("sent 3")
        self.assertEqual(self.held_as(), [["1"], ["2"]])
        self.says_to("sent 1")
        self.assertEqual(self.held_as(), [])
        self.is_sent_by(tries[2], 3)

    def test_with_one_try_a_draft_without_a_card_gets_none(self):
        this, = self.tries(1)
        d = self.ledger()
        del d["d1"]["sendPreview"]
        (self.odir / "ledger.json").write_text(json.dumps(d))
        self.fleet("answer", "d1", "sent", "--attempt", this, desk="decide")
        self.assertEqual(self.row("d1")["state"], "sent")
        self.assertNotIn("sendPreview", self.row("d1"))

    def test_an_approval_from_before_cards_had_versions_leaves_the_card_alone(self):
        tries = self.tries(2)
        rows = [{k: v for k, v in r.items() if r["approval"] != tries[1] or k not in ("version", "number", "label")}
                for r in self.journal()]
        (self.odir / "approvals.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        card = self.row("d1")["sendPreview"]
        self.fleet("answer", "d1", "sent", "--attempt", tries[1], desk="decide")
        self.assertEqual((self.row("d1")["approval"], self.row("d1")["sendPreview"]), (tries[1], card))
        self.not_sendable("d1")

    def test_a_refusal_names_a_number_that_answers_the_hold(self):
        for order in (("approvals", "holds"), ("holds", "approvals")):
            with self.subTest(order=order):
                self.doCleanups()
                self.setUp()
                self.tries(2, order)
                self.add("same", "The report is done.\n", "--separate")
                self.fleet("verify", "same")
                for left in (1, 0):
                    said = self.fleet("preview", "same", desk="decide", rc=1)
                    number = re.search(r"type sent (\d) or not sent \1 in DECIDE", said).group(1)
                    self.card("d1")
                    self.says_to("not sent " + number)
                    self.assertEqual(len(living.unsettled(self.journal())), left)
                self.fleet("preview", "same", desk="decide")

    def test_with_one_try_the_answers_read_as_before(self):
        self.tries(1)
        card = self.row("d1")["sendPreview"]
        self.assertEqual(self.says_to("sent 1"), "OK d1 is sent")
        self.assertEqual(self.row("d1")["sendPreview"], card)
        self.assertEqual(self.says_to("not sent 1"), "OK d1 verified (the send recorded on human's word is undone; the earlier "
                         "approval is void, so it needs a new card and send N)")
        self.assertEqual(self.held_as(), [])
        self.doCleanups()
        self.setUp()
        self.tries(1)
        self.assertEqual(self.says_to("not sent 1"), "OK d1 wasn't sent and nothing goes out by itself; it needs a new preview and a "
                         "new send")
        self.assertEqual(self.says_to("sent 1"), "OK draft 1 d1: recorded as sent. The hold on its text is over")
        self.assertEqual(self.held_as(), [])

    # ---- a crash between the writes

    def test_no_crash_point_leaves_anything_sendable_and_a_second_run_finishes(self):
        points = [w + x for x in ("preview-sequence", "ledger.json", "approvals.jsonl") for w in ("before:", "after:")]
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
                self.assertEqual(there, n > 2)  # control: it died where it should
                self.restore(name, "--apply")
                self.assertEqual(self.row(mid)["state"], "dropped")
                self.assertFalse([r for r in self.journal() if not r["used"] and not r.get("voided")])
                self.not_sendable(mid)

    def test_a_crash_while_approvals_or_holds_come_back(self):
        self.approved()
        approvals, holds = self.plant("approvals"), None
        self.unclear("h", thread="t-h", text="Held.\n")
        holds = self.plant("holds")
        (self.odir / "approvals.jsonl").write_text("")
        (self.odir / "holds.json").write_text("[]")
        for name, file in ((approvals, "ledger.json"), (approvals, "approvals.jsonl"), (holds, "ledger.json"),
                           (holds, "holds.json")):
            for when in ("before:", "after:"):
                with self.subTest(when + file):
                    self.restore(name, "--apply", rc=None, CRASH=when + file, **self.site)
                    self.not_sendable()
                    self.not_sendable("h")
        self.assertTrue(json.loads((self.odir / "holds.json").read_text()))
        self.assertTrue(all(r["voided"] for r in self.journal()))


if __name__ == "__main__":
    unittest.main()
