#!/usr/bin/env python3
"""Issue #753: `sent N` finds the human's own pasted Teams post and records it; it asks only when the post is missing.

The failure it replays: the human runs `fleet outbox copy ID`, pastes the card into a Teams chat, sends it and types
`sent N`. `fleet outbox mark-sent ID --version V` exits 3 with the ASK although the post is in the chat. Causes found:

- Rich text: whosaid's `drafts posted` strips every `_` and `*` from the body before it compares, but not from the post,
  so a faithful paste of a draft with `fleet_outbox.py` or `ls *.py` in it never matches. The kit now also compares
  the posts whosaid returns with the text the copy put on the clipboard, as the chat renders it (a link shows its
  label, code and bold lose their marks), and with the draft as written (a plain-text paste).
- One look: the kit looked once, right as the human typed `sent N`; a post the Teams cache shows a moment later was
  missed. `sent N` now looks again a few times, bounded, while nothing is found.
- A whosaid draft copied by hand was never looked at: only the kit's own files counted as copied.
- Group and meeting threads were not a cause: the kit passes any thread id to the adapter unchanged.

What never changes: nothing is recorded without exactly one matching post of the human's own since the copy, or the
human's `confirm sent N`. A different message, two copies, an older post or someone else's post still asks."""
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402
import test_outbox_sent_needs_proof as proof  # noqa: E402  (a module, so its tests don't run here)

NOW = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # noqa: E731
LATER = lambda s=60: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + s))  # noqa: E731
OLD = "2020-01-01T00:00:00Z"

# A fake adapter.posted (and arrived): each call answers the next entry of looks.json (the last one repeats) and logs
# its argv and the body it was given. Answers have the shape of whosaid's: posts with their rendered text.
LOOKS = r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["FIXTURE"])
args = sys.argv[1:]
body = Path(args[args.index("--body-file") + 1]).read_text()
calls = root / "look-calls"
with calls.open("a") as f:
    f.write(json.dumps({"argv": args, "body": body}) + "\n")
looks = json.loads((root / "looks.json").read_text())
n = len(calls.read_text().splitlines())
answer = looks[min(n, len(looks)) - 1]
print(json.dumps(answer["out"]), end="")
sys.exit(answer["rc"])
'''

# The text whosaid reads back for a rich paste of the draft below (its cache shows a link as "label (url)"; checked
# with whosaid's own decode on the HTML the copy puts on the clipboard).
DRAFT = "Fixed in `fleet_outbox.py`, see [#12](https://example.test/i/12) and run `ls *.py`.\n\n**Ship** it.\n"
PASTED = "Fixed in fleet_outbox.py, see #12 (https://example.test/i/12) and run ls *.py. Ship it."
PASTED_PLAIN = "Fixed in `fleet_outbox.py`, see [#12](https://example.test/i/12) and run `ls *.py`. **Ship** it."
MEETING = "19:meeting_ZmFrZS1tZWV0aW5nLWlk@thread.v2"
GROUP = "19:0a1b2c3d4e5f60718293a4b5c6d7e8f9@thread.v2"


def post(mid, text, mine=True, at=None, matches=False):
    return {"mid": mid, "message_id": mid, "mine": mine, "matches": matches, "at": at or LATER(), "text": text}


def whosaid_says(*posts):
    """whosaid's answer: its own strict match decides rc, as `drafts posted` does."""
    matched = [p["mid"] for p in posts if p["matches"]]
    rc = 0 if len(matched) == 1 else 1 if not matched else 3
    return {"rc": rc, "out": {"posts": list(posts), "match": {"matched": matched, "count": len(matched), "near": []},
                              "exit": rc}}


class MarkSentOwnPost(LivingBase):
    copy_only, say, fleet = proof.SentNeedsProof.copy_only, proof.SentNeedsProof.say, proof.SentNeedsProof.fleet
    log_rows, events = proof.SentNeedsProof.log_rows, proof.SentNeedsProof.events

    def setUp(self):
        super().setUp()
        self.env["FLEET_OUTBOX_RELOOK"] = "0.2,0.2"  # sent N's bounded re-look, kept short here

    def looks(self, *answers, key="posted"):
        (self.root / "looks.py").write_text(LOOKS)
        (self.root / "looks.json").write_text(json.dumps(list(answers)))
        cfg = json.loads(self.config.read_text())
        cfg["adapter"][key] = [sys.executable, str(self.root / "looks.py"), "--thread", "{thread}", "--since",
                               "{since}", "--body-file", "{body_file}", "--json"]
        self.config.write_text(json.dumps(cfg))

    def look_calls(self):
        return [json.loads(x) for x in self.lines("look-calls")]

    def copied(self, mid, text=DRAFT, thread="19:aa11bb22@thread.v2", mentions=()):
        self.copy_only()
        self.add(mid, text, *[w for name in mentions for w in ("--mention", name)], thread=thread)
        self.fleet("verify", mid)
        self.assertIn("type sent", self.fleet("copy", mid))
        return (self.card(mid), self.label)[1]

    def asked(self, mid, n):
        _, rc, out = self.say("sent %s" % n)
        self.assertEqual(rc, 3, out)
        self.assertIn("confirm you pasted and sent it yourself", out)
        row = self.row(mid)
        self.assertEqual(row["state"], "verified", row)
        self.assertTrue(row.get("sentAsk"), row)
        self.assertNotIn("messageId", row)
        self.assertNotIn("sent", self.events(mid))

    def recorded(self, mid, n, message):
        _, rc, out = self.say("sent %s" % n)
        self.assertEqual(rc, 0, out)
        row = self.row(mid)
        self.assertEqual((row["state"], row["sentBy"], row["sentProof"], row["messageId"]),
                         ("sent", "decide", "chat", message), out)
        self.assertNotIn("sentAsk", row)

    # ---- rich text: a faithful paste matches --------------------------------------------------------------------

    def test_rich_paste_of_a_draft_with_underscores_and_stars_in_code_is_found(self):
        n = self.copied("rp")
        self.looks(whosaid_says(post("1765400000101", PASTED)))  # whosaid's own match missed it
        self.recorded("rp", n, "1765400000101")

    def test_plain_text_paste_of_the_draft_as_written_is_found(self):
        n = self.copied("pp")
        self.looks(whosaid_says(post("1765400000102", PASTED_PLAIN)))
        self.recorded("pp", n, "1765400000102")

    def test_the_open_chat_shows_a_link_as_its_label_only(self):
        n = self.copied("ar")
        self.looks(whosaid_says(post("1765400000103", PASTED.replace(" (https://example.test/i/12)", ""))),
                   key="arrived")
        self.recorded("ar", n, "1765400000103")

    # ---- what still asks and records nothing --------------------------------------------------------------------

    def test_a_different_message_still_asks_and_records_nothing(self):
        n = self.copied("df")
        self.looks(whosaid_says(post("1765400000104", PASTED.replace("Ship it", "Hold it"))))
        self.asked("df", n)

    def test_underscores_are_not_dropped_to_make_a_match(self):
        n = self.copied("us")
        self.looks(whosaid_says(post("1765400000105", PASTED.replace("fleet_outbox", "fleetoutbox"))))
        self.asked("us", n)

    def test_two_copies_an_older_post_or_someone_elses_post_still_ask(self):
        n = self.copied("tw")
        for posts in ([post("1765400000106", PASTED), post("1765400000107", PASTED)],
                      [post("1765400000108", PASTED, at=OLD)],
                      [post("1765400000109", PASTED, mine=False)],
                      [post("not-a-message-id", PASTED)]):
            self.looks(whosaid_says(*posts))
            self.asked("tw", n)

    def test_a_draft_with_mentions_is_left_to_whosaid(self):
        # whosaid knows how the stager types mentions; the kit doesn't guess that form
        n = self.copied("mn", "ping @Pat Doe about `fleet_outbox.py`\n", mentions=["Pat Doe"])
        self.looks(whosaid_says(post("1765400000110", "ping @Pat Doe about fleet_outbox.py")))
        self.asked("mn", n)

    # ---- one look: the post lands a moment later -----------------------------------------------------------------

    def test_a_post_the_cache_shows_a_moment_later_is_found(self):
        n = self.copied("lt")
        self.looks(whosaid_says(), whosaid_says(post("1765400000111", PASTED)))
        self.recorded("lt", n, "1765400000111")
        self.assertEqual(len(self.look_calls()), 2)

    def test_a_missing_post_asks_after_the_bounded_relook(self):
        n = self.copied("ms")
        self.looks(whosaid_says())
        t = time.monotonic()
        self.asked("ms", n)
        self.assertEqual(len(self.look_calls()), 3)  # the first look and two more
        self.assertLess(time.monotonic() - t, 30)

    def test_an_adapter_failure_is_not_looked_at_again(self):
        n = self.copied("fl")
        self.looks({"rc": 2, "out": {"error": "no cache"}})
        self.asked("fl", n)
        self.assertEqual(len(self.look_calls()), 1)

    # ---- group and meeting threads -------------------------------------------------------------------------------

    def test_group_and_meeting_threads_are_read(self):
        # not a cause (this passes before the fix too): whosaid's own match, in a group and a meeting thread
        for mid, thread in (("gp", GROUP), ("mt", MEETING)):
            n = self.copied(mid, "The report is done.\n", thread=thread)
            self.looks(whosaid_says(post("17654000002%s" % ("01" if mid == "gp" else "02"), "The report is done.",
                                         matches=True)))
            self.recorded(mid, n, "17654000002%s" % ("01" if mid == "gp" else "02"))
            argv = self.look_calls()[-1]["argv"]
            self.assertEqual(argv[argv.index("--thread") + 1], thread)

    # ---- a whosaid draft copied by hand ---------------------------------------------------------------------------

    def test_a_whosaid_draft_copied_by_hand_is_looked_at(self):
        self.whosaid({"id": "wc", "state": "verified", "thread_id": "19:wc11@thread.v2", "text": DRAFT})
        self.copy_only()
        self.assertIn("type sent", self.fleet("copy", "wc"))
        n = (self.card("wc"), self.label)[1]
        self.looks(whosaid_says(post("1765400000301", PASTED)))
        self.recorded("wc", n, "1765400000301")
        self.assertEqual(self.look_calls()[-1]["body"], DRAFT)  # compared with whosaid's own text of the draft

    def test_a_whosaid_draft_put_back_after_a_record_is_found_once_pasted(self):
        # The usual way a whosaid draft becomes a copy card: recorded sent (whosaid closes it), then put back with not
        # sent N. whosaid's copy stays closed, so it is copied and pasted by hand; sent N reads its text and finds it.
        self.whosaid({"id": "wu", "state": "verified", "thread_id": "19:wu11@thread.v2", "text": DRAFT})
        (self.root / "close.py").write_text(proof.CLOSE)
        cfg = json.loads(self.config.read_text())
        cfg["adapter"]["close"] = [sys.executable, str(self.root / "close.py"), "{id}"]
        self.config.write_text(json.dumps(cfg))
        card, _ = self.approve("wu")
        self.looks(whosaid_says())
        self.assertEqual(self.say("sent %s" % card.get("label", card["number"]))[1], 3)
        self.assertEqual(self.say("confirm sent %s" % card.get("label", card["number"]))[1], 0)
        rows = json.loads((self.root / "list.json").read_text())
        rows[0]["state"] = "sent"
        (self.root / "list.json").write_text(json.dumps(rows))
        self.assertEqual(self.say("not sent %s" % card.get("label", card["number"]))[1], 0)
        self.fleet("sync")
        self.assertIn("type sent", self.fleet("copy", "wu"))
        n = (self.card("wu"), self.label)[1]
        self.looks(whosaid_says(post("1765400000401", PASTED)))
        self.recorded("wu", n, "1765400000401")
        self.assertEqual(self.look_calls()[-1]["body"], DRAFT)

    # ---- the tick: the kit's own match is sent N's only ----------------------------------------------------------

    def test_the_tick_does_not_settle_a_copy_on_the_kits_own_match(self):
        # The tick reads the chat for a copied draft with no word from the human: only whosaid's match settles it there.
        self.copied("tk")
        self.looks(whosaid_says(post("1765400000501", PASTED)))
        self.tick()
        self.assertTrue(self.look_calls())  # it did look
        self.assertEqual(self.row("tk")["state"], "verified")
        self.assertNotIn("sent", self.events("tk"))
        self.looks(whosaid_says(post("1765400000501", PASTED, matches=True)))  # control: whosaid's match still settles it
        self.tick(int(time.time()) + 600)
        self.assertEqual((self.row("tk")["state"], self.row("tk")["messageId"]), ("sent", "1765400000501"))


if __name__ == "__main__":
    unittest.main()
