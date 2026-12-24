"""A batch of stale calls reaches its asker as one message and one wake, and a batch of returned calls reaches DECIDE as
one line. Every lane here is made up, on a temp FLEET_STATE; wakes are counted by a stub codex, never typed."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "lib"), str(ROOT / "test")]
from no_host_tick import no_host_tick  # noqa: E402

ASKER, OTHER, DESK = "rb-asker", "rb-other", "DECIDE"


def iso(when):
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(**kw):
    return iso(dt.datetime.now(dt.timezone.utc) - dt.timedelta(**kw))


class Batch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="recheck-batch.")
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(env)))
        for key in [k for k in os.environ if k.startswith(("FLEET_", "TMUX"))]:
            del os.environ[key]
        no_host_tick(os.environ, temp.name)
        self.wakes_log = self.state / "wakes.log"
        stub = self.state / "codex"
        stub.write_text('#!/bin/sh\nprintf "%%s\\n" "$3" >> "%s"\n' % self.wakes_log)  # queue --thread NAME ...
        stub.chmod(0o700)
        os.environ.update(FLEET_STATE=temp.name, FLEET_CODEX_BIN=str(stub),
                          FLEET_TMUX_SOCKET="recheck-batch-" + uuid.uuid4().hex)
        self.roster(**{name: "live" for name in (ASKER, OTHER, DESK)})
        import fleet_decisions
        import fleet_mesh
        import fleet_stale
        import fleet_table
        import fleet_watch
        self.dec, self.mesh, self.stale = fleet_decisions, fleet_mesh, fleet_stale
        self.table, self.watch = fleet_table, fleet_watch

    def roster(self, **lanes):
        (self.state / "roster.json").write_text(json.dumps(
            {n.replace("_", "-"): {"status": s, "cli": "codex", "session_id": n.replace("_", "-")}
             for n, s in lanes.items()}))

    def calls(self, n, frm=ASKER, start=1, **kw):
        ids = ["Q%d" % i for i in range(start, start + n)]
        for cid in ids:
            self.mesh._append_line(self.mesh._decisions_path(), json.dumps(dict(
                {"id": cid, "status": "open", "at": ago(days=3), "from": frm, "question": "Made-up question %s?" % cid,
                 "options": ["yes", "no"]}, **kw)))
        return ids

    def lines(self, ids, note=None):
        return "\n".join(self.stale.recheck_line(self.mesh.get_decision(c), note) for c in ids)

    def inbox(self, name):
        path = self.state / "inbox" / (name + ".jsonl")
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def wakes(self, name):
        return self.wakes_log.read_text().split().count(name) if self.wakes_log.exists() else 0

    def reached(self, name):
        return len(self.inbox(name)), self.wakes(name)

    def named(self, text):
        return set(self.dec.re.findall(r"\bQ\d+\b", text))

    def pinged(self):
        return self.stale.read_jsonl(str(self.state / "decide" / "recheck-pinged.jsonl"))

    def shift_asks(self, **kw):
        """Every ask made so far happened that much earlier: the inbox rows and the ledger."""
        back = dt.timedelta(**kw)
        for path in [*(self.state / "inbox").glob("*.jsonl"), self.state / "decide" / "recheck-pinged.jsonl"]:
            if path.exists():
                rows = [json.loads(x) for x in path.read_text().splitlines()]
                for row in rows:
                    for key in ("at", "again"):
                        if row.get(key):
                            row[key] = iso(self.stale.parse_iso(row[key]) - back)
                path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def watch_pass(self):
        """WATCH's own stale pass; returns the RECHECK lines it sent DECIDE."""
        before = len(self.inbox(DESK))
        self.watch.Engine(str(self.state), {})._stale([], self.stale.utcnow(), {}, hits=[])
        return [ln for m in self.inbox(DESK)[before:] for ln in m["text"].splitlines() if ln.startswith("RECHECK")]

    # ------------------------------------------------------------ intake

    def test_twenty_lines_for_one_asker_are_one_message_and_one_wake(self):
        ids = self.calls(20)
        out = self.dec.intake(self.lines(ids))
        self.assertEqual(self.reached(ASKER), (1, 1))
        text = self.inbox(ASKER)[0]["text"]
        self.assertEqual(self.named(text), set(ids))
        for part in ("20 of your calls", "decision_refresh", "decision_revise", "recheck time"):
            self.assertIn(part, text)
        self.assertEqual([r["id"] for r in out["recheck"]], ids)
        self.assertEqual({r["to"] for r in out["recheck"]}, {ASKER})

    def test_two_askers_get_one_message_each(self):
        mine, theirs = self.calls(3), self.calls(2, OTHER, start=11)
        mixed = [mine[0], theirs[0], mine[1], theirs[1], mine[2]]
        self.dec.intake(self.lines(mixed))
        self.assertEqual((self.reached(ASKER), self.reached(OTHER)), ((1, 1), (1, 1)))
        self.assertEqual(self.named(self.inbox(ASKER)[0]["text"]), set(mine))
        self.assertEqual(self.named(self.inbox(OTHER)[0]["text"]), set(theirs))

    def test_a_single_call_reads_as_before(self):
        cid, = self.calls(1)
        row = self.mesh.get_decision(cid)
        self.dec.intake(self.lines([cid], "moved: state open -> merged"))
        self.assertEqual(self.reached(ASKER), (1, 1))
        self.assertEqual(self.inbox(ASKER)[0]["text"], self.stale.recheck_text(row, "moved: state open -> merged"))

    def test_each_note_from_watch_stays_with_its_call(self):
        a, b = self.calls(2)
        self.dec.intake(self.lines([a], "moved: head abc1234 -> def5678") + "\n" + self.lines([b]))
        noted = [ln for ln in self.inbox(ASKER)[0]["text"].splitlines() if "abc1234 -> def5678" in ln]
        self.assertEqual([self.named(ln) for ln in noted], [{a}])

    def test_a_desk_message_that_just_asked_is_not_repeated_and_the_calls_come_back_later(self):
        ids = self.calls(20)  # the seen case: the desk asked in its own words, minutes before the lines came
        lines = self.watch_pass()
        self.assertEqual(len(lines), 20)
        self.mesh.deliver(DESK, ASKER, "These are open again, please refresh each one: " + ", ".join(ids))
        self.assertEqual(self.reached(ASKER), (1, 1))
        out = self.dec.intake("\n".join(lines))
        self.assertEqual(self.reached(ASKER), (1, 1))
        self.assertNotIn("recheck", out)
        self.assertEqual([h["why"].startswith("already asked") for h in out["why"]], [True] * 20)
        self.assertEqual(self.watch_pass(), [])  # still recent
        self.shift_asks(hours=2)
        again = self.watch_pass()
        self.assertEqual(again, lines)
        self.assertEqual(self.watch_pass(), [])  # said once
        self.dec.intake("\n".join(again))
        self.assertEqual(self.reached(ASKER), (2, 2))
        self.assertEqual(self.named(self.inbox(ASKER)[1]["text"]), set(ids))
        self.assertEqual(self.watch_pass(), [])

    def test_a_left_out_call_that_was_refreshed_does_not_come_back(self):
        cid, = self.calls(1)
        line, = self.watch_pass()
        self.mesh.deliver(DESK, ASKER, "please refresh " + cid)
        self.dec.intake(line)
        self.mesh.update_decision(cid, lambda r: self.stale.record_refresh(r, self.mesh.now(), ASKER))
        self.shift_asks(hours=2)
        self.assertEqual(self.watch_pass(), [])

    def test_what_does_not_count_as_a_recent_ask(self):
        cid, longer = "Q1", "Q12"
        cases = {
            "another call whose id starts the same": lambda: self.mesh.deliver(DESK, ASKER, "refresh " + longer),
            "a message about something else": lambda: self.mesh.deliver(DESK, ASKER, cid + " was shown"),
            "a quiet note that woke nobody": lambda: self.mesh.deliver(DESK, ASKER, "refresh " + cid, record_only=True),
            "another lane's message": lambda: self.mesh.deliver(OTHER, ASKER, "refresh " + cid),
            "an old ask": lambda: (self.mesh.deliver(DESK, ASKER, "refresh " + cid), self.shift_asks(days=1)),
            "an ask sent to somebody else": lambda: self.mesh.deliver(DESK, OTHER, "refresh " + cid),
        }
        self.calls(1)
        for name, do in cases.items():
            with self.subTest(name):
                for path in [*(self.state / "inbox").glob("*.jsonl"), *(self.state / "decide").glob("*.jsonl")]:
                    path.unlink()
                do()
                out = self.dec.intake(self.lines([cid]))
                self.assertEqual([r["id"] for r in out.get("recheck", [])], [cid], out)

    def test_an_ask_that_was_answered_by_a_refresh_does_not_count(self):
        cid, = self.calls(1, ttl="10m")
        self.mesh.deliver(DESK, ASKER, "refresh " + cid)
        self.shift_asks(minutes=40)
        self.mesh.update_decision(cid, lambda r: self.stale.record_refresh(r, ago(minutes=30), ASKER))
        out = self.dec.intake(self.lines([cid]))
        self.assertEqual([r["id"] for r in out.get("recheck", [])], [cid], out)

    def test_an_ask_older_than_a_short_ttl_does_not_count(self):
        cid, = self.calls(1, ttl="10m")
        self.mesh.deliver(DESK, ASKER, "refresh " + cid)
        self.shift_asks(minutes=15)
        out = self.dec.intake(self.lines([cid]))
        self.assertEqual([r["id"] for r in out.get("recheck", [])], [cid], out)

    def test_a_partly_refreshed_batch_asks_only_for_the_rest(self):
        ids = self.calls(6)
        text = self.lines(ids)
        self.mesh.update_decision(ids[0], lambda r: self.stale.record_refresh(r, self.mesh.now(), ASKER))
        self.mesh.update_decision(ids[1], lambda r: r.update(
            rev=2, revisions=[{"rev": 2, "at": self.mesh.now(), "by": ASKER}]))  # revised, its facts not re-read
        self.mesh.update_decision(ids[2], lambda r: r.update(status="answered"))
        out = self.dec.intake(text)
        self.assertEqual(self.reached(ASKER), (1, 1))
        self.assertEqual(self.named(self.inbox(ASKER)[0]["text"]), set(ids[3:]))
        why = {self.named(h["line"]).pop(): h["why"] for h in out["why"]}
        self.assertIn("refreshed", why[ids[0]])
        self.assertIn("revised", why[ids[1]])
        self.assertIn("no longer open", why[ids[2]])

    def test_a_call_revised_before_its_line_was_written_is_still_asked(self):
        cid, = self.calls(1)
        self.mesh.update_decision(cid, lambda r: r.update(rev=2, revisions=[{"rev": 2, "at": ago(minutes=5), "by": ASKER}]))
        self.dec.intake("\n".join(self.watch_pass()))
        self.assertEqual(self.reached(ASKER), (1, 1))

    def test_the_same_batch_twice_asks_once_and_new_calls_in_it_still_go_out(self):
        ids = self.calls(5)
        self.dec.intake(self.lines(ids))
        out = self.dec.intake(self.lines(ids))
        self.assertEqual(self.reached(ASKER), (1, 1))
        self.assertTrue(all("already pinged" in s for s in out["skipped"]), out)
        self.assertEqual(len(out["skipped"]), 5)
        new = self.calls(2, start=6)
        self.dec.intake(self.lines(ids + new))
        self.assertEqual(self.reached(ASKER), (2, 2))
        self.assertEqual(self.named(self.inbox(ASKER)[1]["text"]), set(new))

    def test_a_line_twice_in_one_batch_counts_once(self):
        ids = self.calls(2)
        self.dec.intake(self.lines(ids + ids))
        self.assertEqual(self.reached(ASKER), (1, 1))
        self.assertIn("2 of your calls", self.inbox(ASKER)[0]["text"])

    def test_a_batch_too_long_for_one_message_still_names_every_call_in_one(self):
        ids = self.calls(300)
        self.dec.intake(self.lines(ids[:299]) + "\n" + self.lines(ids[299:], "moved: state open -> merged"))
        self.assertEqual(self.reached(ASKER), (1, 1))
        text = self.inbox(ASKER)[0]["text"]
        self.assertEqual(self.named(text), set(ids))
        self.assertLess(len(text), self.mesh.REWAKE_CARRY_MAX)
        self.assertIn("decision_refresh", text)
        self.assertIn("WATCH saw a change on Q300", text)

    def test_a_parked_asker_is_reopened_once(self):
        self.roster(**{ASKER: "parked", DESK: "live"})
        seen = []
        real = self.mesh.deliver

        def deliver(frm, to, text, **kw):
            seen.append(to)
            return real(frm, to, text, reopen=False, **kw)  # no real reopen in a test: count the one that would run
        self.mesh.deliver = deliver
        self.addCleanup(setattr, self.mesh, "deliver", real)
        ids = self.calls(20, urgent=True)  # time alone reopens nothing (#1073)
        self.dec.intake(self.lines(ids))
        self.assertEqual(seen, [ASKER])
        self.assertEqual(len(self.inbox(ASKER)), 1)
        self.assertEqual(self.named(self.inbox(ASKER)[0]["text"]), set(ids))

    def test_an_asker_that_no_longer_exists_is_named_in_the_output(self):
        gone, none, good = self.calls(2, "rb-gone"), self.calls(1, None, start=3), self.calls(1, start=4)
        out = self.dec.intake(self.lines(gone + none + good))
        self.assertEqual(len(self.inbox("rb-gone")), 1)
        self.assertEqual(self.reached(ASKER), (1, 1))
        self.assertEqual([(u["to"], u["ids"]) for u in out["unreached"]], [("rb-gone", gone), (None, none)])

    def test_one_asker_that_fails_does_not_stop_the_next_and_comes_back(self):
        bad, good = self.calls(2), self.calls(2, OTHER, start=3)
        real = self.mesh.deliver

        def deliver(frm, to, text, **kw):
            if to == ASKER:
                raise OSError("made-up failure")
            return real(frm, to, text, **kw)
        self.mesh.deliver = deliver
        self.addCleanup(setattr, self.mesh, "deliver", real)
        self.watch_pass()
        out = self.dec.intake(self.lines(bad + good))
        self.assertEqual(self.reached(OTHER), (1, 1))
        self.assertEqual([r["id"] for r in out["recheck"]], good)
        self.assertEqual([self.named(h["line"]).pop() for h in out["why"]], bad)
        self.mesh.deliver = real
        self.shift_asks(hours=2)
        again = self.watch_pass()
        self.assertEqual(set().union(*map(self.named, again)), set(bad))
        self.dec.intake("\n".join(again))
        self.assertEqual(self.reached(ASKER), (1, 1))

    def test_lines_before_one_that_raises_are_still_asked(self):
        ids = self.calls(3)
        real = self.dec._fyi_text

        def boom(*a, **kw):
            raise ValueError("made-up failure")
        self.dec._fyi_text = boom
        self.addCleanup(setattr, self.dec, "_fyi_text", real)
        with self.assertRaises(ValueError):
            self.dec.intake(self.lines(ids) + "\nFYI something happened")
        self.assertEqual(self.reached(ASKER), (1, 1))

    def test_the_command_says_what_it_left_out(self):
        a, b = self.calls(2)
        self.mesh.deliver(DESK, ASKER, "please refresh " + a)
        r = subprocess.run([str(ROOT / "bin/fleet"), "decisions", "intake"], input=self.lines([a, b]), text=True,
                           capture_output=True, timeout=60, env=dict(os.environ))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([x["id"] for x in json.loads(r.stdout)["recheck"]], [b])
        self.assertIn("already asked", r.stderr)
        self.assertIn(a, r.stderr)

    # ------------------------------------------------------------ table

    def tabled(self, n, start=1, until=None):
        ids = self.calls(n, start=start)
        for cid in ids:
            self.assertEqual(self.table.main(
                ["call", cid, "--until", (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat(),
                 "--reason", "Made-up reason", "--note", "note of %s" % cid]), 0)
            if until:
                self.mesh.update_decision(cid, lambda r: r["table"]["trigger"].update(ref=until))
        return ids

    def no_watcher(self):
        import fleet_account_dialog
        self.addCleanup(setattr, fleet_account_dialog, "ensure", fleet_account_dialog.ensure)
        fleet_account_dialog.ensure = lambda *a, **kw: "OK"

    def test_resume_of_many_calls_sends_decide_one_line(self):
        self.no_watcher()
        ids = self.tabled(20)
        self.assertEqual(self.table.main(["resume", *ids]), 0)
        self.assertEqual(self.reached(DESK), (1, 1))
        text = self.inbox(DESK)[0]["text"]
        self.assertEqual((len(text.splitlines()), self.named(text)), (1, set(ids)))
        self.assertEqual({self.mesh.get_decision(c)["status"] for c in ids}, {"open"})
        self.assertIn("note of Q1", subprocess.run(
            [str(ROOT / "bin/fleet"), "decisions", "ll"], text=True, capture_output=True, timeout=60,
            env=dict(os.environ)).stdout)

    def test_calls_due_at_the_same_time_come_back_in_one_line(self):
        self.no_watcher()
        ids = self.tabled(4, until=ago(minutes=1).replace("Z", "+00:00"))
        self.table.sweep(self.table.pending())
        self.assertEqual(self.reached(DESK), (1, 1))
        self.assertEqual(self.named(self.inbox(DESK)[0]["text"]), set(ids))
        self.table.sweep(self.table.pending())
        self.assertEqual(self.reached(DESK), (1, 1))

    def test_resume_of_one_call_reads_as_before(self):
        self.no_watcher()
        cid, = self.tabled(1)
        self.assertEqual(self.table.main(["resume", cid]), 0)
        self.assertEqual(self.reached(DESK), (1, 1))
        self.assertEqual(self.inbox(DESK)[0]["text"],
                         "[table Q1 returned] Made-up question Q1?\nReason: Made-up reason\nSaved note: note of Q1")

    def test_resume_brings_back_the_good_ids_and_names_the_bad_one(self):
        self.no_watcher()
        ids = self.tabled(2)
        self.assertEqual(self.table.main(["resume", ids[0], "Q99", ids[1], ids[0]]), 1)
        self.assertEqual({self.mesh.get_decision(c)["status"] for c in ids}, {"open"})
        self.assertEqual(self.reached(DESK), (1, 1))
        self.assertEqual(self.named(self.inbox(DESK)[0]["text"]), set(ids))

    def test_a_lane_that_may_not_resume_calls_is_refused_and_nothing_returns(self):
        self.no_watcher()
        ids = self.tabled(2)
        os.environ["FLEET_NAME"] = OTHER
        self.assertEqual(self.table.main(["resume", *ids]), 4)
        self.assertEqual({self.mesh.get_decision(c)["status"] for c in ids}, {self.mesh.TABLED})
        self.assertEqual(self.reached(DESK), (0, 0))

    def test_a_return_cut_off_after_its_notice_is_not_said_twice(self):
        self.no_watcher()
        ids = self.tabled(3, until=ago(minutes=1).replace("Z", "+00:00"))
        real, done = self.mesh.update_decision, []

        def update(cid, fn, **kw):
            if done:
                raise OSError("made-up crash")
            done.append(cid)
            return real(cid, fn, **kw)
        self.mesh.update_decision = update
        try:
            self.table.sweep(self.table.pending())
        finally:
            self.mesh.update_decision = real
        self.assertEqual(len(self.table.pending()), 2)
        self.table.sweep(self.table.pending())
        self.assertEqual(self.table.pending(), [])
        self.assertEqual(len(self.inbox(DESK)), 1)
        self.assertEqual(self.named(self.inbox(DESK)[0]["text"]), set(ids))


if __name__ == "__main__":
    unittest.main()
