#!/usr/bin/env python3
"""A send adapter that fails shows why: its exit code and a short stderr tail, in the error and in the outbox log (#600).

Never the message text: a stderr line that echoes it is masked, and stdout (which can hold the body) is never shown. Runs
through bin/fleet with scratch state and a stub send adapter. usage: test_outbox_send_adapter_error_text.py [unittest args]
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from outbox_living_base import LivingBase  # noqa: E402

TEXT = "Quarterly numbers look fine @Robin\nPlease keep this between us: https://example.test/q3/plan\n"
# Pieces of TEXT a chat app's refusal can quote: a cut run of the draft, a link, a mention (whosaid 1.66.0 does all three).
PIECES = ("Quarterly numbers look fine", "rterly numbers lo", "keep this between us", "https://example.test/q3/plan",
          "@Robin")
# Prints the files the test leaves for it, then exits with the code in "stub-rc".
STUB = ('[ -f "$FIXTURE/stub-out" ] && cat "$FIXTURE/stub-out"\n'
        '[ -f "$FIXTURE/stub-err" ] && cat "$FIXTURE/stub-err" >&2\n'
        'exit "$(cat "$FIXTURE/stub-rc")"\n')


class AdapterErrorText(LivingBase):
    def setUp(self):
        super().setUp()
        stub = self.script("stub-send", STUB)
        self.configure(send={"command": [stub, "{id}", "{approval_file}"]})

    def fail_with(self, rc, err="", out="", mid="d1"):
        (self.root / "stub-rc").write_text(str(rc))
        (self.root / "stub-err").write_text(err)
        (self.root / "stub-out").write_text(out)
        self.ready(mid, text=TEXT)
        self.approve(mid)
        shown = self.send(mid, rc=1)
        rows = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines() if x.startswith("{")]
        failed = [r for r in rows if r["event"] == "send-failed" and r["id"] == mid]
        self.assertEqual(len(failed), 1, rows)
        return shown, failed[0]

    def no_body(self, *texts):
        for t in texts:
            for piece in PIECES:
                self.assertNotIn(piece, t)

    def test_a_nonzero_exit_shows_its_code_and_stderr_in_the_error_and_the_log(self):
        shown, row = self.fail_with(9, err="warming up\ntoken expired: sign in again\n")
        self.assertIn("approval is spent", shown)
        self.assertIn("exit 9", shown)
        self.assertIn("token expired: sign in again", shown)
        self.assertEqual(row.get("exit"), 9)
        self.assertIn("token expired: sign in again", row.get("stderr", ""))
        self.assertNotIn("\n", row["stderr"])

    def test_a_long_multiline_stderr_comes_out_bounded_on_one_line(self):
        err = "".join("noise line %d %s\n" % (i, "x" * 50) for i in range(200)) + "the real reason\n"
        shown, row = self.fail_with(5, err=err)
        fail_line = [x for x in shown.splitlines() if x.startswith("FAIL")]
        self.assertEqual(len(fail_line), 1, shown)
        self.assertIn("the real reason", fail_line[0])
        self.assertNotIn("noise line 0 ", shown)
        self.assertLessEqual(len(row["stderr"]), 300)
        self.assertIn("the real reason", row["stderr"])

    def test_a_stderr_that_echoes_the_message_text_is_masked(self):
        err = "could not post: Quarterly numbers look fine\nPlease keep this between us\nchat closed\n"
        shown, row = self.fail_with(4, err=err)
        self.no_body(shown, json.dumps(row))
        self.assertIn("chat closed", shown)
        self.assertIn("chat closed", row["stderr"])

    def test_a_refusal_that_quotes_a_cut_piece_a_link_and_a_name_is_masked(self):
        err = ("send: the compose box is not the staged draft: expected 'rterly numbers lo', links differ "
               "(https://example.test/q3/plan), mentions differ (@Robin)\n")
        shown, row = self.fail_with(1, err=err)
        self.no_body(shown, json.dumps(row))
        self.assertIn("the compose box is not the staged draft", shown)
        self.assertIn("[message text]", row["stderr"])

    def test_a_token_in_stderr_is_redacted(self):
        token = "ghp_" + "a1B2c3D4" * 5
        shown, row = self.fail_with(7, err="auth failed for token %s\n" % token)
        self.assertNotIn(token, shown + json.dumps(row))
        self.assertIn("auth failed for token [redacted]", shown)

    def test_stdout_is_never_shown_even_when_stderr_is_empty(self):
        shown, row = self.fail_with(6, out=TEXT)
        self.no_body(shown, json.dumps(row))
        self.assertIn("exit 6", shown)
        self.assertEqual(row.get("exit"), 6)

    def test_exit_zero_with_stderr_shows_the_stderr(self):
        shown, row = self.fail_with(0, err="partial failure upstream\n", out='{"sent":true,"mid":"m-9"}')
        self.assertIn("exit 0", shown)
        self.assertIn("partial failure upstream", shown)
        self.assertEqual(row.get("exit"), 0)


ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ("docs/outbox.example.json", "docs/outbox.whosaid-ledger.example.json")
# whosaid 1.66.0 `drafts send` refusing before the press: exit 1 (a refusal) or 2 (usage), "send: <reason>" on stderr,
# this JSON last on stdout. Both come only before the press: after it every error is exit 3 (whosaid lib/drafts_sender.py main).
WHOSAID_REFUSAL = json.dumps({"ok": False, "sent": False, "result": "not_sent",
                              "error": "the compose box is not the staged draft", "exit": 1, "id": "d1"})


class ShippedExamplesKeepARefusedApproval(LivingBase):
    """The shipped whosaid examples count whosaid's exit 1 as not delivered, so a clean refusal spends no approval."""

    def setUp(self):
        super().setUp()
        self.stub = self.script("stub-send", STUB)

    def use_example(self, name):
        send = json.loads((ROOT / name).read_text())["send"]
        self.assertEqual(send["not_delivered_exit"], [1, 2], name)
        self.configure(send={**send, "enabled": True, "command": [self.stub, "{id}", "{approval_file}"]})

    def test_each_example_keeps_the_approval_after_a_whosaid_refusal(self):
        cases = [(name, rc) for name in EXAMPLES for rc in (1, 2)]
        for n, (name, rc) in enumerate(cases):
            with self.subTest(example=name, exit=rc):
                mid = "d%d" % n
                self.use_example(name)
                (self.root / "stub-rc").write_text(str(rc))
                (self.root / "stub-err").write_text("send: the compose box is not the staged draft\n")
                (self.root / "stub-out").write_text(
                    WHOSAID_REFUSAL.replace('"d1"', '"%s"' % mid).replace('"exit": 1', '"exit": %d' % rc) + "\n")
                self.ready(mid, text=TEXT)
                self.approve(mid)
                out = self.send(mid, rc=1)
                self.assertIn("send it again", out)
                self.assertNotIn("approval is spent", out)
                self.assertNotEqual(self.row(mid)["state"], "delivery-unclear")
                # the same card sends it on the retry, with no new approve
                (self.root / "stub-rc").write_text("0")
                (self.root / "stub-err").write_text("")
                (self.root / "stub-out").write_text('{"sent":true,"mid":"m-%d"}\n' % n)
                self.assertIn("OK sent %s" % mid, self.send(mid))

    def test_an_empty_not_delivered_list_still_trusts_whosaids_own_receipt(self):
        # issue #630: with no list, whosaid's receipt (result not_sent, its own exit) is the proof; the
        # unclear controls are in test_outbox_refused_retry_once.py
        self.use_example(EXAMPLES[0])
        self.configure(send={**json.loads(self.config.read_text())["send"], "not_delivered_exit": []})
        (self.root / "stub-rc").write_text("1")
        (self.root / "stub-err").write_text("send: the compose box is not the staged draft\n")
        (self.root / "stub-out").write_text(WHOSAID_REFUSAL + "\n")
        self.ready("d1", text=TEXT)
        self.approve("d1")
        out = self.send("d1", rc=1)
        self.assertIn("not sent, nothing typed", out)
        self.assertNotEqual(self.row("d1")["state"], "delivery-unclear")
        # issue #766: the receipt's own reason, in the output and in the not-sent row
        self.assertIn("(the compose box is not the staged draft)", out)
        rows = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines() if x.startswith("{")]
        self.assertEqual([r.get("reason") for r in rows if r["event"] == "not-sent"],
                         ["the compose box is not the staged draft"])

    def test_a_receipt_with_no_error_shows_the_masked_stderr_tail(self):
        # issue #766: an adapter whose receipt names no reason still has its stderr, as a failed send shows (#600)
        self.use_example(EXAMPLES[0])
        self.configure(send={**json.loads(self.config.read_text())["send"], "not_delivered_exit": []})
        (self.root / "stub-rc").write_text("1")
        (self.root / "stub-err").write_text("warming up\nsend: box holds 'Quarterly numbers look fine', refused\n")
        receipt = json.loads(WHOSAID_REFUSAL)
        receipt.pop("error")
        (self.root / "stub-out").write_text(json.dumps(receipt) + "\n")
        self.ready("d1", text=TEXT)
        self.approve("d1")
        out = self.send("d1", rc=1)
        self.assertIn("not sent, nothing typed", out)
        self.assertIn("refused", out)
        self.assertNotIn("the adapter proved that nothing went out", out)
        rows = [json.loads(x) for x in (self.odir / "log.jsonl").read_text().splitlines() if x.startswith("{")]
        reason = [r for r in rows if r["event"] == "not-sent"][-1]["reason"]
        self.assertIn("refused", reason)
        for piece in PIECES:
            self.assertNotIn(piece, out + reason)


if __name__ == "__main__":
    unittest.main()
