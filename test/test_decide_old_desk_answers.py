"""Issue #1044: a task call answered long ago in the old desk pane is settled once by intake, with nothing sent or
started. The old pane's answers-log line has no `by`, so intake refused it on every run and said to ask again. An
answer in free words is settled the same way, as not acted on; one newer than the move, from someone else or not in
the log keeps showing. Every test runs on a temp
FLEET_STATE with stub binaries (the test_decisions harness). Run: python3 -m unittest test/test_decide_old_desk_answers.py
"""
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_decisions import FLEET, DeskBase, mesh, scrubbed_env  # noqa: E402

LONG_AGO = "2026-09-01T10:00:00Z"
MOVED = "2026-10-01T10:00:00Z"  # this box's move to 1.0
SINCE = "2026-11-01T10:00:00Z"  # weeks old, but after the move
YES = "a: yes: start a writing lane"


class OldDeskAnswers(DeskBase):
    def setUp(self):
        super().setUp()
        self.moved(MOVED)

    def moved(self, at):
        d = os.path.join(self.state, "migration-1.0")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "saved-work.json"), "w") as f:
            json.dump({"savedAt": at}, f)

    def open_call(self, n):
        line = 'TASK-CANDIDATE mail:thread-%d:msg-%d acme/widget#%d "add widget number %d" -' % (n, n, n, n)
        p = self.intake(line)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)["calls"][0]

    def answer(self, cid, verbatim, at=LONG_AGO, log=True, logged=None, **extra):
        """Mark `cid` answered the way the old desk pane did: the store row, then a log line with no `by`."""
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            rows = [json.loads(x) for x in f if x.strip()]
        row = next(r for r in rows if r["id"] == cid)
        row.update(status="answered", answer=verbatim, answeredAt=at)
        with open(path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
        if log:
            line = {"id": cid, "at": at, "asker": row.get("from"), "verbatim": logged or verbatim,
                    "relayedTo": ["DECIDE"]}
            line.update(extra)
            with open(os.path.join(self.state, "decisions-log.jsonl"), "a") as f:
                f.write(json.dumps(line) + "\n")

    def run_intake(self):
        p = self.intake("")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return {r["id"]: r for r in json.loads(p.stdout)["settled"]}

    def outside(self):
        """Everything settling an answer could send or start."""
        def lines(*parts):
            path = os.path.join(self.state, *parts)
            if not os.path.exists(path):
                return []
            with open(path) as f:
                return f.read().splitlines()
        return (self.inbox("ORCHESTRATOR"), lines("probes.jsonl"), lines("learn", "ledger.jsonl"),
                lines("decisions-log.jsonl"))

    def test_an_old_answer_is_settled_once_and_starts_nothing(self):
        picks = {"yes": YES, "hold": "b", "probe": "d"}
        # every call is opened before any answer: opening one runs intake, which would settle an earlier answer
        ids = [self.open_call(n) for n in (1, 2, 3, 4)]
        calls = {}
        for cid, (choice, verbatim) in zip(ids, sorted(picks.items())):
            self.answer(cid, verbatim)
            calls[cid] = choice
        page = ids[3]  # the old page added how the answer came in, but still no sender
        self.answer(page, YES, via="ui", kind="pick")
        calls[page] = "yes"
        before = self.outside()
        first = self.run_intake()
        self.assertEqual(set(first), set(calls))
        for cid, choice in calls.items():
            note = " ".join(first[cid]["notes"])
            self.assertIn("marked settled", note)
            self.assertIn("nothing was sent or started", note)
            self.assertNotIn("ask again", note)
            self.assertFalse(first[cid]["forwarded"])
            meta = self.meta()[cid]
            self.assertEqual(meta["choice"], choice)
            self.assertTrue(meta["settledAt"])
            self.assertNotIn("forwardedAt", meta)
        self.assertEqual(self.run_intake(), {}, "the second run says nothing")
        self.assertEqual(self.outside(), before)
        self.assertEqual(self.task_msgs(), [])

    def test_the_reported_shape_is_settled_once(self):
        """The reported rows: the store row says via=desk with no answerKind, the log line has five keys and no more,
        the call's metadata only its kind, task and watch, and the move's time is written with +00:00."""
        self.moved("2026-10-02T14:48:06+00:00")
        long = "well " + "we could look at this once the other thing is finished and then see " * 4
        for n, (verbatim, choice) in enumerate(((YES, "yes"), (long, "own")), 1):
            with self.subTest(choice=choice):
                self.check_reported_shape(n, verbatim, choice)

    def check_reported_shape(self, n, verbatim, choice):
        cid = self.open_call(n)
        self.answer(cid, verbatim, at="2026-10-01T20:42:48Z")
        path = os.path.join(self.state, "decisions.jsonl")
        with open(path) as f:
            rows = [json.loads(x) for x in f if x.strip()]
        for r in rows:
            if r["id"] == cid:
                r["via"] = "desk"
                self.assertNotIn("answerKind", r)
        with open(path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
        meta_path = os.path.join(self.state, "decide", "calls.json")
        meta = self.meta()
        meta[cid] = {k: v for k, v in meta[cid].items() if k in ("kind", "task", "watch")}
        with open(meta_path, "w") as f:
            json.dump(meta, f)
        before = self.outside()
        first = self.run_intake()
        self.assertIn("marked settled", " ".join(first[cid]["notes"]))
        self.assertEqual(self.meta()[cid]["choice"], choice)
        self.assertEqual(self.run_intake(), {}, "the second run says nothing")
        self.assertEqual(self.outside(), before)

    def test_an_old_answer_in_free_words_is_settled_once_without_guessing(self):
        long = "well " + "we could look at this once the other thing is finished and then see " * 4
        calls = [self.open_call(n) for n in (1, 2, 3)]
        self.answer(calls[0], long)
        self.answer(calls[1], "yes but not this week", via="ui", kind="own")
        self.answer(calls[2], "not doing that", via="ui", kind="refuse")
        before = self.outside()
        first = self.run_intake()
        self.assertEqual(set(first), set(calls))
        for cid, choice in zip(calls, ("own", "own", "refuse")):
            note = " ".join(first[cid]["notes"])
            self.assertIn(cid, note)
            self.assertIn("free words", note)
            self.assertIn("nothing was sent or started", note)
            self.assertNotIn("other thing", note)
            meta = self.meta()[cid]
            self.assertEqual((meta["choice"], meta["settledHow"]), (choice, "old-desk-own-words-not-acted"))
            self.assertTrue(meta["settledAt"])
        self.assertEqual(self.run_intake(), {}, "the second run says nothing")
        self.assertEqual(self.outside(), before)
        self.assertEqual(self.task_msgs(), [])
        line = " ".join(first[calls[0]]["notes"]).split("run: ", 1)[1]  # the printed line, run as is
        read = self.sh(["/bin/sh", "-c", line], env={"FLEET_STATE": os.path.join(self.state, "elsewhere")})
        self.assertEqual(read.returncode, 0, read.stderr)
        shown = json.loads(read.stdout)  # one row, not a list
        self.assertEqual((shown["id"], shown["answer"]), (calls[0], long))
        self.assertIn("add widget number 1", shown["question"])
        for other in ("add widget number 2", "add widget number 3"):
            self.assertNotIn(other, read.stdout)

    def test_a_note_that_never_got_printed_is_shown_again(self):
        clear, free = self.open_call(1), self.open_call(2)
        self.answer(clear, YES)
        self.answer(free, "maybe, after the release")
        for verb in ("intake", "forward"):
            r, w = os.pipe()
            os.close(r)  # nobody reads: the print fails
            try:
                p = subprocess.run([FLEET, "decisions", verb], env=scrubbed_env(self.env), stdin=subprocess.DEVNULL,
                                   stdout=w, stderr=subprocess.PIPE, timeout=60)
            finally:
                os.close(w)
            self.assertNotEqual(p.returncode, 0, verb)
            for cid in (clear, free):
                self.assertNotIn("settledAt", self.meta()[cid], verb)
        self.assertEqual(set(self.run_intake()), {clear, free})
        self.assertEqual(self.run_intake(), {})

    def test_an_unproven_answer_keeps_showing(self):
        cases = {
            "new, no sender": dict(verbatim=YES, at=mesh.now()),
            "no sender, after the move": dict(verbatim=YES, at=SINCE),
            "no sender from the page, after the move": dict(verbatim=YES, at=SINCE, via="ui", kind="pick"),
            "a named lane": dict(verbatim=YES, by="other-lane"),
            "not in the log": dict(verbatim=YES, log=False),
            "the log says something else": dict(verbatim=YES, logged="c: no: drop"),
        }
        calls = {}
        for n, (name, how) in enumerate(cases.items(), 1):
            calls[name] = self.open_call(n)
            self.answer(calls[name], **how)
        for run in (1, 2):
            shown = self.run_intake()
            for name, cid in calls.items():
                with self.subTest(run=run, case=name):
                    self.assertIn(cid, shown)
                    self.assertTrue(shown[cid]["notes"])
                    self.assertFalse(shown[cid]["forwarded"])
                    self.assertNotIn("settledAt", self.meta()[cid])
        self.assertEqual(self.task_msgs(), [])

    def test_only_spaces_and_line_breaks_may_differ_from_the_log(self):
        spaced, other = self.open_call(1), self.open_call(2)
        self.answer(spaced, "maybe,  after the\nrelease", logged="maybe, after the release ")
        self.answer(other, "maybe, after the release", logged="maybe, before the release")
        first = self.run_intake()
        self.assertEqual(self.meta()[spaced]["choice"], "own")
        self.assertIn("different words", " ".join(first[other]["notes"]))
        self.assertEqual(set(self.run_intake()), {other})
        self.assertNotIn("settledAt", self.meta()[other])

    def test_new_or_named_free_words_keep_showing(self):
        cases = [dict(verbatim="maybe later", at=SINCE), dict(verbatim="maybe later", by="other-lane")]
        calls = []
        for n, how in enumerate(cases, 1):
            calls.append(self.open_call(n))
            self.answer(calls[-1], **how)
        for _ in (1, 2):
            self.assertEqual(set(self.run_intake()), set(calls))
        for cid in calls:
            self.assertNotIn("settledAt", self.meta()[cid])

    def test_without_a_recorded_move_nothing_counts_as_old(self):
        os.remove(os.path.join(self.state, "migration-1.0", "saved-work.json"))
        cid = self.open_call(1)
        self.answer(cid, YES)
        for _ in (1, 2):
            self.assertTrue(self.run_intake()[cid]["notes"])
            self.assertNotIn("settledAt", self.meta()[cid])

    def test_a_call_never_answered_stays_open(self):
        cid = self.open_call(1)
        self.assertEqual(self.run_intake(), {})
        self.assertEqual(self.run_intake(), {})
        self.assertIsNotNone(self.card(cid))
        self.assertNotIn("settledAt", self.meta()[cid])


if __name__ == "__main__":
    unittest.main()
