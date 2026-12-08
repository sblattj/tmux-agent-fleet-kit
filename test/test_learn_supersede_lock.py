"""A card change made while `fleet learn sync` replaces an answer survives (issue #502)."""
import datetime
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))

import fleet_learn as fl  # noqa: E402

T0 = datetime.datetime(2026, 1, 5, 12, tzinfo=datetime.timezone.utc)


class SupersedeLock(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="learn-supersede-")
        self.addCleanup(tmp.cleanup)
        self.state = pathlib.Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "CLAUDE"))}
        env.update(FLEET_STATE=tmp.name, FLEET_CONFIG_DIR=str(self.state / "config"), HOME=tmp.name)
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        (self.state / "learn").mkdir()
        (self.state / "learn" / "learn.json").write_text(json.dumps({"firstDueHours": 0, "cardLevel": "detail"}))

    def answer(self, words):
        with open(str(self.state / "decisions-log.jsonl"), "a") as f:
            f.write(json.dumps({"id": "Q7001", "asker": "parser", "verbatim": words}) + "\n")

    def test_a_review_made_while_sync_replaces_an_answer_survives(self):
        self.answer("keep the retry in acme/widget#5, the form times out without it")
        old = fl.sync(now=T0)["added"][0]
        fl.curate(old, teach="decide", now=T0)
        other = fl.add_item("decision", "outside", "Use the red paint for the boat.", {"type": "manual", "ref": "boat"},
                            title="Which paint for the boat?", teach="decide", now=T0)["lid"]
        fl.make_cards(T0)
        cid = next(c["cid"] for c in fl._cards() if c["lid"] == other)
        self.assertTrue([c for c in fl._cards() if c["lid"] == old], "the old answer needs a card to retire")
        self.answer("drop the retry from acme/widget#5, the server has its own now")

        failed, threads, synced, real = [], [], [], fl._cards

        def review():
            try:
                fl.review(cid, "the red one", rating="good", now=T0)
            except Exception as e:  # shown by the assertion below
                failed.append(repr(e))

        def cards_then_review():
            rows = real()
            if not threads:  # sync has just read the cards it is about to save
                threads.append(threading.Thread(target=review, daemon=True))
                threads[0].start()
                threads[0].join(3)  # without the lock the review is done by now; with it, it waits for sync
            return rows

        with mock.patch.object(fl, "_cards", cards_then_review):
            runner = threading.Thread(target=lambda: synced.append(fl.sync(now=T0)), daemon=True)
            runner.start()
            runner.join(60)
            self.assertFalse(runner.is_alive(), "sync waits for its own lock")
            threads[0].join(60)
            self.assertFalse(threads[0].is_alive(), "the review never got the lock")
        self.assertEqual(failed, [])
        self.assertEqual([x[0] for x in synced[0]["superseded"]], [old])
        self.assertEqual(len(fl.reviews()), 1)
        cards = fl._cards()
        self.assertEqual([c["sched"].get("reps") for c in cards if c["cid"] == cid], [1], "the review was lost")
        self.assertTrue(all(c.get("retired") for c in cards if c["lid"] == old))


if __name__ == "__main__":
    unittest.main()
