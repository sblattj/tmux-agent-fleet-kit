#!/usr/bin/env python3
"""The save file of the 1.0 migration as fleet saved-work reads it back: every refusal next to a control that passes.

The check of the file against the old desks' own files went with the 0.x move (#645); test_migration_panes.py has the
tests of which desks run.
"""

import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import fleet_migration_save as save  # noqa: E402
import fleet_update_migration as core  # noqa: E402

SECRET = "SENTINEL-private-text"


def stamp(**ago):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Case(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-save-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.state = self.tmp / "state"
        self.env = {"HOME": str(self.tmp), "PATH": os.environ["PATH"], "FLEET_STATE": str(self.state),
                    "FLEET_CONFIG_DIR": str(self.tmp / "config"), "TMUX_TMPDIR": str(self.tmp),
                    "FLEET_TMUX_SOCKET": "save-" + uuid.uuid4().hex[:10]}
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.tmp / "config").mkdir()
        self.put("roster.json", {})

    def put(self, name, value):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return path

    def item(self, ident, source, kind="message", to="ROUTE", **more):
        return {"id": ident, "kind": kind, "source": source, "what": SECRET, "next": SECRET, "to": to, **more}

    def document(self, *items, desk="WATCH", at=None):
        desks = {name: {"items": []} for name in save.DESKS}
        desks[desk]["items"] = list(items)
        return {"schema": 1, "savedAt": at or stamp(), "desks": desks, "settings": []}

    def saved(self, *items, **more):
        return self.write(self.document(*items, **more))

    def write(self, doc, mode=0o600):
        (self.state / "migration-1.0").mkdir(mode=0o700, exist_ok=True)
        path = self.put(save.SAVE, doc)
        path.chmod(mode)
        return path

    def accepted(self):
        """The file reads back: what list, done and receipt load."""
        save.load(self.state)

    def refused(self, *parts):
        with self.assertRaises(core.Refusal) as caught:
            self.accepted()
        text = str(caught.exception)
        for part in parts:
            self.assertIn(part, text)
        self.assertNotIn(SECRET, text)
        return text

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = save.main(list(args))
        return code, out.getvalue(), err.getvalue()


class SaveFile(Case):
    def test_time_formats(self):
        for text in ("2030-01-05T17:00:00Z", "2030-01-05T17:00:00.123456Z", "2030-01-05T17:00:00+02:00"):
            self.assertIsNotNone(save.parse_time(text).tzinfo)
        for text in ("2030-01-05T17:00:00", "2030-13-05T17:00:00Z", "", None, 5):
            self.write(dict(self.document(), savedAt=text))
            self.refused("savedAt must be a time with a zone")

    def test_file_itself(self):
        path = self.saved()
        self.accepted()
        path.chmod(0o644)
        self.refused("must be private", str(path))
        path.unlink()
        path.symlink_to("/dev/null")
        self.refused("must be a regular file")
        path.unlink()
        for data, reason in ((b"\xff", "not valid UTF-8 JSON"), (b"[]", "schema"), (b" " * (save.MAX_BYTES + 1), "4 MiB")):
            self.write(data)
            self.refused(reason, str(path))

    def test_document_faults(self):
        good = self.document()
        for change, reason in (({"schema": 2}, "schema"), ({"schema": True}, "schema"), ({"settings": {}}, "settings"),
                               ({"desks": {"WATCH": {"items": []}}}, "desks must have exactly"),
                               ({"desks": dict(good["desks"], LEARN={})}, "LEARN needs a list")):
            self.write({**good, **change})
            self.refused(reason)
        self.write({**good, "extra": 1})
        self.accepted()

    def test_item_faults_name_the_item_and_not_its_text(self):
        good = self.item("a", "session", "task")
        feed = self.item("f", "session", "feed", script=SECRET, lastEvent=None)
        self.saved(good, feed)
        self.accepted()
        for change, reason in (({"id": "a b"}, "id"), ({"id": None}, "id"), ({"kind": SECRET}, "kind"), ({"to": "WATCH"}, "to"),
                               ({"source": []}, "source"), ({"source": [1]}, "source"), ({"what": " "}, "what"),
                               ({"next": "x" * 1001}, "next"), ({"id": "f"}, "repeats an id")):
            with self.subTest(change):
                self.saved(feed, {**good, **change})
                self.refused("WATCH item 2 ", reason)
        for field in ("script", "lastEvent"):
            self.saved({key: value for key, value in feed.items() if key != field})
            self.refused(f"WATCH item 1 needs {field}")

class Command(Case):
    def test_list_done_receipt(self):
        path = self.saved(self.item("a", "session", "task"), self.item("b", "session", "task", to="DECIDE", what="x\x1b[2Jy"))
        before = path.read_bytes()
        code, out, _ = self.cli("list")
        self.assertEqual(code, 0)
        self.assertIn("x [2Jy", out)
        self.assertEqual([row["id"] for row in json.loads(self.cli("list", "--to", "DECIDE", "--json")[1])], ["b"])
        code, _, err = self.cli("done", "a", "nope")
        self.assertEqual((code, (self.state / save.DONE).exists()), (1, False))
        self.assertIn("nothing was marked", err)
        for _ in range(2):
            self.assertEqual(self.cli("done", "a")[0], 0)
        self.assertEqual([row["id"] for row in json.loads(self.cli("list", "--open", "--json")[1])], ["b"])
        counts = json.loads(self.cli("receipt", "--json")[1])
        self.assertEqual((counts["saved"], counts["done"], counts["open"]), (2, 1, 1))
        self.assertEqual(counts["kinds"], {"task": {"saved": 2, "done": 1, "open": 1}})
        self.assertNotIn(SECRET, "".join(self.cli("receipt")[1:]) + json.dumps(counts))
        self.assertEqual(path.read_bytes(), before)

    def test_a_mark_counts_only_for_the_item_it_was_made_for(self):
        old, new = self.item("w1", "inbox/WATCH.jsonl#m1"), self.item("w1", "inbox/WATCH.jsonl#m2")
        for item, marks in ((old, 0), (new, 0), (old, 1), (new, 1)):
            self.saved(item)
            self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["done"], marks)
            self.assertEqual(len(json.loads(self.cli("list", "--open", "--json")[1])), 1 - marks)
            self.assertEqual(self.cli("done", "w1")[0], 0)
            self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 0)

    def test_a_feed_is_done_only_after_inbox_read_it(self):
        self.saved(self.item("f", "session", "feed", "INBOX", script="/x", lastEvent="1"),
                   self.item("g", "session", "feed", "INBOX", script=None, lastEvent=None))
        self.assertEqual(self.cli("done", "g")[0], 0)
        self.assertIn("--polled", self.cli("done", "f")[2])
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 1)
        self.assertEqual(self.cli("done", "f", "--polled")[0], 0)
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 0)

    def test_assigned_tickets_are_done_only_after_inbox_read_them(self):
        """No script of their own, but nothing reports them once WATCH is closed until INBOX polls a tickets source."""
        self.saved(self.item("t", ["watch.json#prSweep.tickets/work@0"], "feed", "INBOX", script=None, lastEvent=None))
        code, _, err = self.cli("done", "t")
        self.assertEqual((code != 0, "--polled" in err, "tickets source" in err), (True, True, True))
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 1)
        self.assertEqual(self.cli("done", "t", "--polled")[0], 0)
        self.assertEqual(json.loads(self.cli("receipt", "--json")[1])["open"], 0)

    def test_without_a_file_and_with_damaged_marks(self):
        self.assertIn("no saved work", self.cli("list")[2])
        self.saved(self.item("a", "session", "task"))
        self.put(save.DONE, b"{")
        self.assertEqual(self.cli("done", "a")[0], 1)
        self.assertEqual((self.state / save.DONE).read_bytes(), b"{")


if __name__ == "__main__":
    unittest.main()
