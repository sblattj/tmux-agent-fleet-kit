"""Issue #1002: the info pane read every transcript whole again on each refresh. The figures of a file are now kept in
the process and only new lines are parsed. Whatever happens to a file between two reads, the kept read must give what a
fresh process gives. Made-up transcripts only, in a mktemp home.

Run: python3 -m unittest test/test_burn_tail.py
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_burn as burn  # noqa: E402
import fleet_burn_tail as tail  # noqa: E402

NOW = 1796126400  # 2026-12-01T12:00:00Z


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def line(r):
    return json.dumps(r, separators=(",", ":")) + "\n"


def use(mid, ago, out, **kw):
    return line(dict({"type": "assistant", "timestamp": iso(NOW - ago), "requestId": "r" + mid, "message": {
        "id": mid, "model": "claude-x", "usage": {"input_tokens": 1, "output_tokens": out}}}, **kw))


def said(uid, ago, text="hello"):
    return line({"type": "user", "uuid": uid, "timestamp": iso(NOW - ago), "origin": {"kind": "human"},
                 "message": {"role": "user", "content": text}})


def name(n):
    return line({"type": "agent-name", "agentName": n})


def compact(ago):
    return line({"type": "system", "subtype": "compact_boundary", "timestamp": iso(NOW - ago)})


def total(ago, i, o, used=None):
    p = {"type": "token_count", "info": {"total_token_usage": {"input_tokens": i, "output_tokens": o}}}
    if used is not None:
        p["rate_limits"] = {"primary": {"window_minutes": 10080, "used_percent": used, "resets_at": NOW + 90000}}
    return line({"type": "event_msg", "timestamp": iso(NOW - ago), "payload": p})


def task(kind, ago):
    return line({"type": "event_msg", "timestamp": iso(NOW - ago), "payload": {"type": kind}})


class Kept(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-burn-tail-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        old = {k: os.environ.get(k) for k in ("FLEET_CLAUDE_HOME", "CODEX_HOME", "FLEET_STATE")}

        def back():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(back)
        self.claude, self.codex = os.path.join(self.dir, "claude"), os.path.join(self.dir, "codex")
        os.environ.update(FLEET_CLAUDE_HOME=self.claude, CODEX_HOME=self.codex, FLEET_STATE=self.dir)
        self.projects = os.path.join(self.claude, "projects", "-w")
        self.rollouts = os.path.join(self.codex, "sessions", "2026", "12", "01")
        for d in (self.projects, self.rollouts):
            os.makedirs(d)
        tail._kept.clear()
        self.addCleanup(tail._kept.clear)

    def put(self, path, text, mode="a"):
        with open(path, mode) as f:
            f.write(text)
        os.utime(path, (NOW - 60, NOW - 60))
        return path

    def t(self, sid):
        return os.path.join(self.projects, sid + ".jsonl")

    def claude_now(self, now=NOW):
        cl = burn.Claude(now)
        cl.scan(lambda *a: True)
        return {"msgs": {str(k): [getattr(e, a) for a in ("ts", "v", "sid", "helper", "w5", "w1h", "stream", "model")]
                         for k, e in cl.msgs.items()},
                "names": cl.names, "wakes": cl.wakes, "compacts": cl.compacts,
                "heads": [cl.head_name(f[0]) for f in cl.files]}

    def same(self, read):
        """The kept read and a fresh one agree; returns it."""
        kept = read()
        saved = dict(tail._kept)
        tail._kept.clear()
        fresh = read()
        tail._kept.clear()
        tail._kept.update(saved)
        self.assertEqual(kept, fresh)
        return kept

    def parsed(self, read):
        """How many lines read() parses."""
        n, rec = [0], burn.Claude._rec

        def counted(ln):
            n[0] += 1
            return rec(ln)
        burn.Claude._rec = staticmethod(counted)
        try:
            read()
        finally:
            burn.Claude._rec = staticmethod(rec)
        return n[0]

    def test_grown_file_parses_only_its_new_lines(self):
        p = self.put(self.t("s1"), name("acme-one") + "".join(use("m%d" % i, 900 - i, i + 1) for i in range(50)))
        self.assertGreaterEqual(self.parsed(self.claude_now), 51)  # the control: a first read parses them all
        self.assertEqual(self.parsed(self.claude_now), 0)
        self.put(p, use("m50", 100, 7))
        self.assertLessEqual(self.parsed(self.claude_now), 3)  # the new line, and the name again from the file's head
        self.assertEqual(sum(m[1][3] for m in self.same(self.claude_now)["msgs"].values()), sum(range(1, 51)) + 7)

    def test_every_kind_of_row_survives_growth(self):
        p = self.put(self.t("s1"), name("acme-one") + said("u1", 800) + use("m1", 790, 5))
        self.same(self.claude_now)
        # the same message again with more out, a rename, a compaction, a side chain, a second turn
        self.put(p, use("m1", 789, 9) + name("acme-two") + compact(700) + use("m2", 600, 3, isSidechain=True)
                 + said("u2", 500))
        got = self.same(self.claude_now)
        self.assertEqual(sorted(m[1][3] for m in got["msgs"].values()), [3, 9])
        self.assertEqual((got["names"], set(got["wakes"]["s1"])), ({"s1": "acme-two"}, {"u1", "u2"}))
        self.assertEqual(sum(map(len, got["compacts"].values())), 1)

    def test_merging_never_changes_what_is_kept(self):
        """A message copied into a resumed session is merged into the first one's event, not into the kept rows."""
        self.put(self.t("s1"), use("m1", 800, 5))
        self.put(self.t("s2"), use("m1", 790, 11) + use("m2", 700, 2))
        first = self.claude_now()
        for _ in range(3):
            self.assertEqual(self.same(self.claude_now), first)
        os.unlink(self.t("s2"))
        self.assertEqual([m[1][3] for m in self.same(self.claude_now)["msgs"].values()], [5])

    def test_half_written_line_is_read_again_when_whole(self):
        whole = use("m2", 600, 8)
        p = self.put(self.t("s1"), use("m1", 700, 4) + whole[:40])
        self.assertEqual(len(self.same(self.claude_now)["msgs"]), 1)
        self.put(p, whole[40:-1])  # whole, its newline still missing: counted, as a fresh read counts it
        self.assertEqual(len(self.same(self.claude_now)["msgs"]), 2)
        self.put(p, "\n" + use("m3", 500, 1))
        self.assertEqual(sorted(m[1][3] for m in self.same(self.claude_now)["msgs"].values()), [1, 4, 8])

    def test_file_that_did_not_just_grow_is_read_whole(self):
        p = self.t("s1")
        self.put(p, use("m1", 700, 4) + use("m2", 690, 5))
        self.same(self.claude_now)
        for what, text in (("shorter", use("m3", 600, 6)),
                           ("same size", use("m4", 600, 7)),
                           ("longer, other text", use("m5", 600, 8) + use("m6", 590, 9) + use("m7", 580, 1))):
            with self.subTest(what):
                self.put(p, text, "w")
                os.utime(p, (NOW - 50, NOW - 50))
                self.assertEqual(len(self.same(self.claude_now)["msgs"]), text.count("\n"))
        with self.subTest("another file in its place"):
            self.put(p + ".new", use("m8", 400, 2) * 9)
            os.replace(p + ".new", p)
            self.assertEqual(len(self.same(self.claude_now)["msgs"]), 1)

    def test_wakes_still_age_out(self):
        self.put(self.t("s1"), said("u1", 3600) + said("u2", 60))
        self.assertEqual(set(self.same(self.claude_now)["wakes"]["s1"]), {"u1", "u2"})
        later = NOW + burn.DAY - 1800
        self.assertEqual(set(self.same(lambda: self.claude_now(later))["wakes"]["s1"]), {"u2"})

    def test_helper_and_session_reads_of_one_file_stay_apart(self):
        p = self.put(self.t("s1"), name("acme-one") + use("m1", 700, 4))
        cl = burn.Claude(NOW)
        cl._file(p, "s1", True)
        self.assertEqual(cl.names, {})
        cl._file(p, "s1", False)
        self.assertEqual(cl.names, {"s1": "acme-one"})

    def test_codex_totals_carry_over_the_kept_offset(self):
        sid = "019a0000-0000-7000-8000-000000000001"
        p = os.path.join(self.rollouts, "rollout-2026-12-01T10-00-00-%s.jsonl" % sid)
        self.put(p, line({"type": "session_meta", "payload": {"id": sid}}) + task("task_started", 900)
                 + total(890, 100, 10, 20.0))

        def read():
            ev, states, limits = burn.codex_read({sid}, NOW)
            return [(e.ts, e.v, e.sid, e.helper) for e in ev], states, limits
        first = self.same(read)
        self.assertEqual(([e[1][3] for e in first[0]], first[1], len(first[2])), ([10], {sid: "working"}, 1))
        self.put(p, total(800, 150, 25) + total(700, 5, 2, 21.0) + task("task_complete", 690))  # 2: it started over
        got = self.same(read)
        self.assertEqual(([e[1][3] for e in got[0]], got[1], len(got[2])), ([10, 15, 2], {sid: "idle"}, 2))
        self.assertEqual(burn.codex_read({sid}, NOW, usage=False)[0], [])  # limits only, from the same kept rows
        self.assertEqual(self.same(read), got)

    def test_unused_entries_are_dropped(self):
        p, q = self.put(self.t("s1"), use("m1", 700, 4)), self.put(self.t("s2"), use("m2", 700, 4))
        self.claude_now()
        for k, e in tail._kept.items():
            if k[1] == p:
                e[6] -= tail.KEEP_SECS + 1
        self.put(q, use("m3", 600, 1))
        tail.rows(q, "session", burn.Claude._rows)
        self.assertEqual({k[1] for k in tail._kept}, {q})

    def test_no_message_text_is_kept(self):
        self.put(self.t("s1"), said("u1", 700, "PURPLE-WALRUS-TEXT") + use("m1", 690, 4) + said("u2", 600, "x" * 400))
        self.claude_now()
        rows = [(e[3], e[4], e[5]) for e in tail._kept.values()]
        self.assertTrue(rows)
        self.assertNotIn("WALRUS", repr(rows))


if __name__ == "__main__":
    unittest.main()
