"""A command that rewrites cards.jsonl or reviews.jsonl keeps the lines it can't read, byte for byte (issue #502)."""
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FLEARN = str(ROOT / "bin" / "fleet-learn")
TORN = b'{"cid": "C90", "lid": "L90",  "prompt": "cut o'
LIST = b'[1,  "C91", {"b": 1, "a": 2}]'
NOT_UTF8 = b'{"cid": "C92", "prompt": "\xff\xfe"}'
SEPARATORS = b'{"cid": "C93" "\xe2\x80\xa8 \x0c \x1c \r end"}\r'
DEEP = b"[" * 100000 + b"]" * 100000  # a list on Python 3.14, too deep to parse before it


class KeepRows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="learn-keep-")
        self.addCleanup(tmp.cleanup)
        self.state = pathlib.Path(tmp.name) / "state"
        self.learn = self.state / "learn"
        self.learn.mkdir(parents=True)
        (self.learn / "learn.json").write_text(json.dumps({"firstDueHours": 0, "cardLevel": "detail"}))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CLAUDE"))}
        self.env.update(FLEET_STATE=str(self.state), FLEET_CONFIG_DIR=str(self.state / "config"),
                        FLEET_LEARN_NOW="2026-01-05T12:00:00Z", HOME=tmp.name)
        self.cards = self.learn / "cards.jsonl"

    def run_(self, *args, rc=0):
        done = subprocess.run([FLEARN] + list(args), env=self.env, capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, rc, (args, done.stdout, done.stderr[-1500:]))
        return done.stdout

    def add(self, name, *more):
        self.run_("add", "--kind", "decision", "--origin", "outside", "--source", "manual:" + name, "--topic", name,
                  "--title", "Why use %s?" % name, "--quote", "Use %s for the red batch." % name, "--teach", "decide", *more)

    def objects(self):
        out = []
        for line in self.cards.read_bytes().split(b"\n"):
            try:
                row = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                out.append(row)
        return out

    def keeps(self, damage, *args):
        """Put the damaged lines between the cards, the last one cut off, and run a command that saves cards."""
        first, *rest = [json.dumps(c, sort_keys=True).encode() for c in self.objects()]
        self.cards.write_bytes(b"\n".join([first] + damage[:-1] + rest + damage[-1:]))
        before = self.objects()
        self.run_(*args)
        self.assertNotEqual(self.objects(), before, "%s saved no card, so it shows nothing" % (args,))
        lines = self.cards.read_bytes().split(b"\n")
        self.assertEqual([lines.count(x) for x in damage], [1] * len(damage), args)
        self.assertEqual(len(lines), len(self.objects()) + len(damage) + 1, args)
        self.assertEqual(lines[-1], b"")

    def every_command(self, damage):
        for name in ("Alpha", "Beta", "Gamma"):
            self.add(name)
        self.add("Delta", "--status", "heard")
        add = ("add", "--kind", "decision", "--origin", "outside", "--source", "manual:Omega", "--title", "Why use Omega?",
               "--quote", "Use Omega for the blue batch.", "--teach", "decide")
        cid = next(c["cid"] for c in self.objects() if c["lid"] == "L1" and c["format"] == "recall")
        for args in (add, ("confirm", "L4", "--source", "manual:plan", "--quote", "Delta it is"),
                     ("curate", "L1", "--answer", "red batch"), ("curate", "L1", "--title", "Why take Alpha?"),
                     ("review", cid, "--answer", "red batch", "--grade", "pass"),
                     ("replace", "L2", "--with", "L3"), ("replace", "L2", "--undo"), ("drop", "L3", "--reason", "wrong")):
            with self.subTest(command=args[:2]):
                self.keeps(damage, *args)

    def test_every_command_that_saves_cards_keeps_damaged_and_non_object_lines(self):
        self.every_command([LIST, b"null", b"5", TORN])

    def test_lines_that_are_not_utf8_or_hold_other_line_breaks(self):
        self.every_command([NOT_UTF8, SEPARATORS, DEEP, TORN])

    def test_rebuild_leaves_the_old_file_whole_and_undo_after_it_keeps_lines(self):
        for name in ("Alpha", "Beta"):
            self.add(name)
        self.run_("replace", "L1", "--with", "L2")
        old = self.cards.read_bytes() + LIST + b"\n" + NOT_UTF8 + b"\n" + TORN
        self.cards.write_bytes(old)
        self.run_("rebuild")
        self.assertEqual((self.learn / "rebuild-prev/cards.jsonl").read_bytes(), old)
        self.keeps([LIST, NOT_UTF8, TORN], "replace", "L1", "--undo")  # makes new cards and replays their reviews

    def test_reattach_review_keeps_every_other_line(self):
        self.add("Alpha")
        at = "2026-01-02T08:00:00Z"
        row = json.dumps({"cid": "C1", "lid": "L1", "at": at, "format": "recall", "answer": "x", "grade": "pass",
                          "gradedBy": "self", "rating": "good", "origin": "outside"}).encode()
        reviews = self.learn / "reviews.jsonl"
        for damage in ([LIST, b"null", TORN], [NOT_UTF8, SEPARATORS, DEEP, TORN]):
            with self.subTest(first=damage[0]):
                old = b"\n".join(damage[:-1] + [row] + damage[-1:])
                reviews.write_bytes(old)
                for saved in self.learn.glob("reviews.jsonl.pre-reattach-*"):
                    saved.unlink()
                self.run_("reattach-review", "--cid", "C1", "--at", at, "--unrecoverable", "--reason", "no copy")
                lines = reviews.read_bytes().split(b"\n")
                new = lines.pop(len(damage) - 1)
                self.assertTrue(json.loads(new.decode())["unrecoverable"])
                self.assertEqual(lines, damage + [b""])
                self.assertEqual([p.read_bytes() for p in self.learn.glob("reviews.jsonl.pre-reattach-*")], [old])


if __name__ == "__main__":
    unittest.main()
