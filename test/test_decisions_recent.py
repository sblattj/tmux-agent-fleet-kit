"""`fleet decisions recent`: answered calls, newest answer first, with id, date, pick and the question on one line,
as text or --json (issue #953).

Builds on test_decisions.Base (a decoy FLEET_STATE with two open calls, Q1 and Q2, and stub binaries).
Run: python3 -m unittest test/test_decisions_recent.py
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_decisions import Base, Q1, Q2  # noqa: E402


def snapshot(root):
    out = {}
    for d, _, names in os.walk(root):
        for n in names:
            with open(os.path.join(d, n), "rb") as f:
                out[os.path.relpath(os.path.join(d, n), root)] = f.read()
    return out


class TestRecent(Base):
    def set_answer_time(self, cid, at):
        """Move one call's answer time in both the log and the store, so the order does not hang on the clock."""
        for name in ("decisions-log.jsonl", "decisions.jsonl"):
            path = os.path.join(self.state, name)
            with open(path) as f:
                lines = [json.loads(x) for x in f if x.strip()]
            for d in lines:
                if d.get("id") != cid:
                    continue
                if name == "decisions-log.jsonl":
                    d["at"] = at
                elif d.get("answeredAt"):
                    d["answeredAt"] = at
            with open(path, "w") as f:
                f.write("".join(json.dumps(d) + "\n" for d in lines))

    def answer_both(self):
        p = self.fleet("pick", "Q1", "--text", "retry once, then quarantine if it flakes again")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.fleet("pick", "Q2", "a")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.set_answer_time("Q1", "2026-01-01T09:00:00Z")
        self.set_answer_time("Q2", "2026-01-02T10:30:00Z")

    def recent_json(self, *args):
        p = self.fleet("recent", "--json", *args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def test_json_newest_first_with_pick_letter_and_own_words(self):
        self.answer_both()
        rows = self.recent_json()
        self.assertEqual([r["id"] for r in rows], ["Q2", "Q1"], "newest answer first")
        q2, q1 = rows
        self.assertEqual(q2["pick"], "a", "a clean pick shows its option letter")
        self.assertEqual(q2["kind"], "pick")
        self.assertEqual(q1["pick"], "own", "own words show the answer kind, not a letter")
        self.assertEqual(q1["kind"], "own")
        self.assertEqual(q1["at"], "2026-01-01T09:00:00Z")
        self.assertEqual(q1["date"], "2026-01-01")
        self.assertEqual(q1["question"], Q1)
        self.assertEqual(q2["question"], Q2)
        self.assertEqual(q1["answer"], "retry once, then quarantine if it flakes again")
        self.assertEqual(q2["answer"], "a: alone")
        self.assertEqual(q1["asker"], "lane-b")
        self.assertEqual(set(q1), {"id", "at", "date", "pick", "kind", "question", "answer", "asker",
                                   "summary", "options"})

    def test_text_one_line_per_call(self):
        self.answer_both()
        p = self.fleet("recent", "--width", "200")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(len(lines), 2, p.stdout)
        self.assertEqual(lines[0].split()[:4], ["Q2", "2026-01-02", "10:30Z", "a"])
        self.assertEqual(lines[1].split()[:4], ["Q1", "2026-01-01", "09:00Z", "own"])
        self.assertTrue(lines[1].endswith(Q1), lines[1])

    def test_width_clips_the_question(self):
        self.answer_both()
        p = self.fleet("recent", "--width", "40")
        self.assertEqual(p.returncode, 0, p.stderr)
        for ln in p.stdout.splitlines():
            self.assertLessEqual(len(ln), 40, ln)
            self.assertTrue(ln.endswith("..."), ln)

    def test_limit(self):
        self.answer_both()
        self.assertEqual([r["id"] for r in self.recent_json("--limit", "1")], ["Q2"])

    def test_open_calls_are_not_listed_and_empty_is_exit_0(self):
        self.assertEqual(self.recent_json(), [])
        p = self.fleet("recent")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), "no answered decisions")

    def test_a_refusal_shows_its_kind(self):
        p = self.fleet("pick", "Q2", "--refuse", "not this week")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rows = self.recent_json()
        self.assertEqual([r["id"] for r in rows], ["Q2"])
        self.assertNotIn(rows[0]["pick"], ("a", "b"), "a refusal is never shown as an option letter")
        self.assertEqual(rows[0]["pick"], rows[0]["kind"])
        self.assertEqual(self.log_lines()[-1].get("kind"), "refuse")
        self.assertEqual(rows[0]["kind"], "refuse", "the kind the log records")
        self.assertEqual(rows[0]["answer"], "not this week")

    def test_reading_changes_nothing(self):
        self.answer_both()
        before = snapshot(self.state)
        for args in (["--json"], [], ["--limit", "1", "--width", "50"]):
            self.assertEqual(self.fleet("recent", *args).returncode, 0, args)
        self.assertEqual(snapshot(self.state), before, "recent is read-only")

    def test_help_and_bad_flags(self):
        p = self.fleet("recent", "-h")
        self.assertEqual(p.returncode, 0)
        self.assertIn("fleet decisions recent", p.stdout)
        for bad in (["--bogus"], ["--limit", "x"], ["--limit", "0"], ["--width", "x"], ["stray"]):
            p = self.fleet("recent", *bad)
            self.assertNotEqual(p.returncode, 0, bad)


if __name__ == "__main__":
    unittest.main()
