"""WATCH call source dir mode (issue #107): follow the newest transcript, flag a stalled one. Temp dirs only."""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_watch import StateCase, C  # noqa: E402


def utt(clock, who, text):
    return "[%s] %s: %s\n" % (clock, who, text)


class TestCallDir(StateCase):
    def setUp(self):
        super().setUp()
        self.d = self.p("calls")
        os.mkdir(self.d)

    def write(self, name, text, mode="w", age=0):
        path = os.path.join(self.d, name)
        with open(path, mode) as f:
            f.write(text)
        t = time.time() - age
        os.utime(path, (t, t))
        return path

    def src(self, **kw):
        cfg = {"name": "call", "kind": "call", "dir": self.d}
        cfg.update(kw)
        return C.load_source("call")(cfg, {}, {})

    def test_follows_newest_without_replay(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one") + utt("00:02", "Bob_Example", "two"), age=100)
        src = self.src()
        evs, cur, _ = src.poll(None)
        self.assertEqual([e.quote for e in evs], ["one", "two"])
        self.assertEqual({e.ref for e in evs}, {"a.md"})
        self.write("b.md", utt("00:01", "Carol_Example", "three"), age=50)
        evs, cur, _ = src.poll(cur)
        self.assertEqual([(e.ref, e.quote) for e in evs], [("b.md", "three")])
        evs, cur2, _ = src.poll(cur)
        self.assertEqual((evs, cur2), ([], cur))
        # a resumes advancing (now newest): only its new lines, none of b's or a's old ones
        self.write("a.md", utt("00:03", "Alice_Example", "four"), mode="a")
        evs, cur, _ = src.poll(cur)
        self.assertEqual([(e.ref, e.quote) for e in evs], [("a.md", "four")])
        evs, _, _ = src.poll(cur)
        self.assertEqual(evs, [])

    def test_unread_lines_of_old_file_not_lost_at_switch(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"), age=100)
        src = self.src()
        _, cur, _ = src.poll(None)
        self.write("a.md", utt("00:02", "Alice_Example", "late"), mode="a", age=90)
        self.write("b.md", utt("00:01", "Carol_Example", "new"), age=10)
        evs, _, _ = src.poll(cur)
        self.assertEqual([e.quote for e in evs], ["late", "new"])

    def test_glob_and_cursor_survives_json_roundtrip(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"), age=100)
        self.write("z.txt", utt("00:01", "Bob_Example", "ignored"))
        src = self.src()
        evs, cur, _ = src.poll(None)
        self.assertEqual([e.quote for e in evs], ["one"])
        evs, _, _ = self.src().poll(json.loads(json.dumps(cur)))
        self.assertEqual(evs, [])
        evs, _, _ = self.src(glob="*.txt").poll(None)
        self.assertEqual([e.quote for e in evs], ["ignored"])

    def test_stalled_emits_once_until_it_grows(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"), age=500)
        src = self.src(staleSecs=60)
        evs, cur, _ = src.poll(None)  # reads the line, then it is already stale
        stalled = [e for e in evs if e.type == "capture_stalled"]
        self.assertEqual(([e.type for e in evs if e.type == "utterance"], len(stalled)), (["utterance"], 0))
        evs, cur, _ = src.poll(cur)
        self.assertEqual([(e.type, e.ref, e.origin) for e in evs], [("capture_stalled", "a.md", "call")])
        self.assertTrue(src.health()["stalled"])
        self.assertIn("a.md", src.health()["lastError"])
        evs, cur, _ = src.poll(cur)
        self.assertEqual(evs, [])
        # a restart keeps the armed state
        evs, cur, _ = self.src(staleSecs=60).poll(json.loads(json.dumps(cur)))
        self.assertEqual(evs, [])
        # grows, then stalls again: one more
        self.write("a.md", utt("00:02", "Alice_Example", "two"), mode="a", age=0)
        evs, cur, _ = src.poll(cur)
        self.assertEqual([e.type for e in evs], ["utterance"])
        self.assertFalse(src.health()["stalled"])
        src._now = lambda: time.time() + 1000
        evs, cur, _ = src.poll(cur)
        self.assertEqual([e.type for e in evs], ["capture_stalled"])
        evs, cur, _ = src.poll(cur)
        self.assertEqual(evs, [])

    def test_stall_rearms_on_newer_file(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"), age=500)
        src = self.src(staleSecs=60)
        _, cur, _ = src.poll(None)
        evs, cur, _ = src.poll(cur)
        self.assertEqual([e.type for e in evs], ["capture_stalled"])
        self.write("b.md", utt("00:01", "Bob_Example", "two"), age=400)
        evs, cur, _ = src.poll(cur)
        self.assertEqual([e.type for e in evs], ["utterance"])
        evs, cur, _ = src.poll(cur)
        self.assertEqual([(e.type, e.ref) for e in evs], [("capture_stalled", "b.md")])

    def test_stale_secs_unset_never_stalls(self):
        self.write("a.md", utt("00:01", "Alice_Example", "one"), age=100000)
        src = self.src()
        _, cur, _ = src.poll(None)
        evs, cur, _ = src.poll(cur)
        self.assertEqual(evs, [])
        self.assertFalse(src.health().get("stalled"))

    def test_missing_dir_fails_and_empty_dir_is_fine(self):
        evs, cur, _ = self.src().poll(None)
        self.assertEqual(evs, [])
        with self.assertRaises(C.SourceError):
            self.src(dir=self.p("nope")).poll(None)

    def test_file_config_and_old_integer_cursor(self):
        t = self.p("call.txt")
        with open(t, "w") as f:
            f.write(utt("00:01", "Alice_Example", "one") + utt("00:02", "Bob_Example", "two"))
        first = len(utt("00:01", "Alice_Example", "one"))
        src = C.load_source("call")({"name": "call", "kind": "call", "file": t, "staleSecs": 1}, {}, {})
        for cur in (first, str(first)):
            evs, new, _ = src.poll(cur)
            self.assertEqual(([e.quote for e in evs], new), (["two"], first + len(utt("00:02", "Bob_Example", "two"))))
        # old integer cursor on a dir config: no crash, starts the newest file at 0
        self.write("a.md", utt("00:01", "Alice_Example", "x"))
        evs, _, _ = self.src().poll(1234)
        self.assertEqual([e.quote for e in evs], ["x"])


if __name__ == "__main__":
    unittest.main()
