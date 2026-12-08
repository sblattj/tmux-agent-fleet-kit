#!/usr/bin/env python3
"""Run the second review's regressions via fleet and local fake adapters."""
import importlib.util
import json
import os
from pathlib import Path
from functools import lru_cache
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest

FLEET = Path(sys.argv.pop(1)).resolve()
FLEET_AS = Path(__file__).with_name("fleet_as.py").resolve()
SPEC = importlib.util.spec_from_file_location("outbox", FLEET.parent.parent / "lib/fleet_outbox.py")
OUTBOX = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(OUTBOX)

ADAPTER = """
import json
import os
from pathlib import Path
import sys
import time

root = Path(os.environ["FIXTURE"])
mode, draft = sys.argv[1:3]
if mode == "send":
    receipt = json.loads(Path(sys.argv[3]).read_text())
    assert receipt["id"] == draft
    with (root / "dispatches").open("a") as log:
        log.write(draft + "\\n")
    if draft.startswith("paused"):
        (root / "sending").touch()
        deadline = time.monotonic() + 8
        while not (root / "send-release").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (root / "send-release").exists()
    print((root / "receipt-output").read_text(), end="")
elif mode == "show":
    if (root / "slow-show").exists():
        (root / "reading").touch()
        deadline = time.monotonic() + 8
        while not (root / "show-release").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert (root / "show-release").exists()
    print((root / (draft + ".json")).read_text())
else:
    print((root / "list.json").read_text())
"""

# third column is the kind of a masked value; None means the original text is shown.
MASK_CASES = [
    ("The code is garbage and so is your team", None, None),
    ("The code is ready for review, please merge and deploy it tonight", None, None),
    ("Budget is 1500000 dollars. Call 5551234.", None, None),
    ("Delivery on 2026-12-07 costs $1,500.00. Phone +1-555-234-5678.", None, None),
    ('I changed the password "because I do not trust you, and I quit, effective today"', None, None),
    ('password: "because I do not trust you, and I quit"', None, None),
    ("Passphrase: 'a phrase with spaces'", None, None),
    ("Passphrase: a phrase with spaces", None, None),
    ("Did you reset the password yesterday?", None, None),
    ("Reset the password yesterday!", None, None),
    ("The password is wrong", None, None),
    ("We will pay token 1500000 dollars", None, None),
    ("The code. 482913 remains available.", None, None),
    ("Call 555-482913 or dial 555 482913. Code is ready.", None, None),
    ("Wifi password hunter2", "hunter2", "password"),
    ("passcode: 4821", "4821", "passcode"),
    ("Your code 4821", "4821", "code"),
    ("token: ghp_abcd1234EFGH", "ghp_abcd1234EFGH", "token"),
    ("api key: sk-example9876543", "sk-example9876543", "api key"),
    ("Password:\n\n    hello123", "hello123", "password"),
    ("The code is 482913", "482913", "code"),
    ("code: 482913", "482913", "code"),
    ("Login code: 482913", "482913", "code"),
    ("482913 is your code", "482913", "code"),
    ("482913 is your OTP", "482913", "otp"),
    ("For the code, use 482913.", "482913", "code"),
    ("Use 482913 for your OTP", "482913", "otp"),
    ("PIN = 4829", "4829", "pin"),
    ("password: Tr0ub4dor&3", "Tr0ub4dor&3", "password"),
    ("password: p#ss%w^rd", "p#ss%w^rd", "password"),
    ("password: abc.def.ghi1", "abc.def.ghi1", "password"),
    ("token: sample.dotted.value1", "sample.dotted.value1", "token"),
    ("pwd: monkey&moon", "monkey&moon", "password"),
    ("passwd=simplevalue", "simplevalue", "password"),
    ("secret: simplevalue", "simplevalue", "secret"),
    ("DB_PASSWORD=the%whole#value", "the%whole#value", "password"),
    ("apikey: simplevalue", "simplevalue", "api key"),
    ("Password is `fake&value`.", "fake&value", "password"),
    ('Password is "n0spaces!", please use it', "n0spaces!", "password"),
    ("Visit https://sample:bad%24idea@example.invalid/path.", "sample:bad%24idea", "URL credentials"),
    ("Use ghp_abcd1234EFGH.", "ghp_abcd1234EFGH", "token"),
]


def expected_mask(value, kind):
    return "[masked %s, %d characters]" % (kind, len(value))


class MaskTests(unittest.TestCase):
    def test_review_table(self):
        for body, secret, kind in MASK_CASES:
            with self.subTest(body=body):
                wanted = (body.replace(secret, expected_mask(secret, kind), 1), 1) if secret else (body, 0)
                self.assertEqual(OUTBOX.mask_preview(body), wanted)

    def test_masks_preserve_every_other_character_in_order(self):
        rng = random.Random(670)
        placeholder = re.compile(r"\[masked [^,]+, ([0-9]+) characters\]")
        alphabet = 'ab2!?#&.\n\t \u2003\u200d[]"' + "⚙"
        texts = [row[0] for row in MASK_CASES]
        for _ in range(600):
            noise = lambda: "".join(rng.choices(alphabet, k=rng.randrange(30)))
            texts.append(noise() + rng.choice(texts[:len(MASK_CASES)]) + noise())
        texts += ["[masked password, 11 characters]", "password: swordfish9 [masked code, 4 characters]",
                  "[masked code, 4 characters] code: 4829"]
        for body in texts:
            card, count = OUTBOX.mask_preview(body)

            @lru_cache(maxsize=None)
            def matches(original, visible, remaining):
                marker = placeholder.search(card, visible)
                if not marker:
                    return remaining == 0 and card[visible:] == body[original:]
                prefix = card[visible:marker.start()]
                if not body.startswith(prefix, original):
                    return False
                start = original + len(prefix)
                if body.startswith(marker[0], start) and matches(start + len(marker[0]), marker.end(), remaining):
                    return True
                end = start + int(marker[1])
                return (remaining > 0 and start < end <= len(body)
                        and not any(c.isspace() for c in body[start:end])
                        and matches(end, marker.end(), remaining - 1))

            self.assertTrue(matches(0, 0, count), (body, card, count))


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="outbox-review-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = self.root / "outbox.json"
        self.state = self.root / "state"
        self.odir = self.state / "outbox"
        self.ledger = self.odir / "ledger.json"
        self.history = self.odir / "approvals.jsonl"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text(ADAPTER)
        self.env = {key: value for key, value in os.environ.items() if key not in (
            "FLEET_ROLE", "FLEET_NAME", "FLEET_BIN", "FLEET_NOW", "TMUX", "TMUX_PANE")}
        self.env.update(FLEET_STATE=str(self.state), FLEET_OUTBOX_CONFIG=str(self.config),
                        FLEET_OUTBOX_TIMEOUT="10", FIXTURE=str(self.root))
        self.mode()
        (self.root / "receipt-output").write_text('{"mid":"fixture-mid"}')

    def mode(self, adapter_format="fleet"):
        adapter = [sys.executable, str(self.adapter)]
        self.config.write_text(json.dumps({
            "adapter": {"format": adapter_format, "list": adapter + ["list", "{id}"],
                        "show": adapter + ["show", "{id}"]},
            "send": {"enabled": True, "snapshot": True,
                     "command": adapter + ["send", "{id}", "{approval_file}"]}}))

    def argv(self, *args, desk=None):
        command = [str(FLEET), "outbox", *args]
        return [sys.executable, str(FLEET_AS), "lane:" + desk, "--", *command] if desk else command

    def run_fleet(self, *args, desk=None, rc=0, timeout=15):
        result = subprocess.run(self.argv(*args, desk=desk), env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding="utf-8", timeout=timeout)
        self.assertEqual(result.returncode, rc, result.stdout)
        return result.stdout

    def draft(self, draft, chat=None, *args):
        body = self.root / "body"
        body.write_text("Preview a fixture.\n")
        self.run_fleet("add", draft, "--chat", chat or draft, "--app", "teams", "--text-file", str(body), *args)
        self.run_fleet("verify", draft)

    def approve(self, draft):
        card = json.loads(self.run_fleet("preview", draft, desk="decide"))
        self.run_fleet("approve", draft, "--version", card["version"], "--words",
                       "send %s" % card["number"], desk="decide")
        return card

    def row(self, draft):
        return json.loads(self.ledger.read_text())[draft]

    def log_has(self, event, draft, mid):
        rows = map(json.loads, (self.odir / "log.jsonl").read_text().splitlines())
        return any(r["event"] == event and r["id"] == draft and r.get("messageId") == mid for r in rows)

    def list_rows(self, *rows):
        (self.root / "list.json").write_text(json.dumps(rows))
        self.run_fleet("sync")

    def start(self, *args, desk, signal):
        process = subprocess.Popen(self.argv(*args, desk=desk), env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8")
        self.addCleanup(process.communicate, timeout=15)
        due = time.monotonic() + 4
        while not (self.root / signal).exists() and process.poll() is None and time.monotonic() < due:
            time.sleep(.02)
        self.assertTrue((self.root / signal).exists(), "fake adapter never reached its checkpoint")
        return process

    def test_confirmed_delivery_wins_over_drop(self):
        for draft in ("paused-drop", "paused-late"):
            with self.subTest(draft=draft):
                self.draft(draft)
                self.approve(draft)
                for name in ("sending", "send-release"):
                    (self.root / name).unlink(missing_ok=True)
                process = self.start("send", draft, desk="outbox", signal="sending")
                try:
                    if draft == "paused-drop":
                        result = self.run_fleet("drop", draft, rc=1, timeout=3)
                        self.assertIn("being sent", result)
                    else:
                        # Simulate a dropped row left by an older fleet process.
                        ledger = json.loads(self.ledger.read_text())
                        ledger[draft]["state"] = "dropped"
                        self.ledger.write_text(json.dumps(ledger))
                finally:
                    (self.root / "send-release").touch()
                    output, _ = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, output)
                self.assertEqual(self.row(draft)["state"], "sent")
                self.assertEqual(self.row(draft)["messageId"], "fixture-mid")
                self.assertTrue(self.log_has("sent", draft, "fixture-mid"))

    def test_sync_proof_wins_after_drop_with_send_off_or_malformed(self):
        for draft in ("manual-drop", "not-sent"):
            with self.subTest(draft=draft):
                self.draft(draft)
                if draft == "not-sent":
                    self.approve(draft)
                    (self.root / "receipt-output").write_text("{malformed")
                    self.run_fleet("send", draft, desk="outbox", rc=1)
                self.run_fleet("drop", draft)
                config = json.loads(self.config.read_text())
                config["send"]["enabled"] = False
                self.config.write_text(json.dumps(config))
                self.list_rows({"id": draft, "chat": draft, "state": "verified"})
                self.assertEqual(self.row(draft)["state"], "dropped")
                self.list_rows({"id": draft, "chat": draft, "state": "sent", "messageId": "sync-123"})
                self.assertEqual(self.row(draft)["state"], "sent")
                self.assertTrue(self.log_has("sync-sent", draft, "sync-123"))
                self.mode()

    def whosaid(self, draft, thread="19:fake@thread.v2"):
        self.mode("whosaid")
        row = {"id": draft, "to": "chat", "state": "staged", "thread_id": thread,
               "content_hash": "abcdef", "text": "Whosaid fixture"}
        (self.root / (draft + ".json")).write_text(json.dumps(row))
        return row

    def test_show_releases_lock_and_rechecks_version_for_all_authority_verbs(self):
        for verb in ("preview", "approve", "send"):
            with self.subTest(verb=verb):
                draft = "slow-" + verb
                row = self.whosaid(draft)
                self.list_rows(row)
                args = []
                if verb != "preview":
                    card = json.loads(self.run_fleet("preview", draft, desk="decide"))
                    if verb == "send":
                        self.approve(draft)
                    else:
                        args = ["--version", card["version"], "--words", "send %s" % card["number"]]
                for name in ("reading", "show-release"):
                    (self.root / name).unlink(missing_ok=True)
                (self.root / "slow-show").touch()
                process = self.start(verb, draft, *args, desk="outbox" if verb == "send" else "decide", signal="reading")
                try:
                    try:
                        self.run_fleet("ll", timeout=2)
                    except subprocess.TimeoutExpired:
                        self.fail("ll was blocked by adapter.show while the fake was waiting")
                    self.list_rows({**row, "thread_id": "19:changed@thread.v2"})
                finally:
                    (self.root / "show-release").touch()
                    output, _ = process.communicate(timeout=10)
                    (self.root / "slow-show").unlink()
                self.assertEqual(process.returncode, 1, output)
                self.assertIn("draft changed while reading", output)
                self.assertFalse((self.root / "dispatches").exists())

    def test_nonregular_attachment_does_not_wait_on_fifo(self):
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        body = self.root / "body"
        body.write_text("body")
        result = self.run_fleet("add", "fifo", "--chat", "x", "--app", "teams", "--text-file", str(body),
                                "--attachment", str(fifo), rc=1, timeout=3)
        self.assertIn("regular files", result)
        attachment = self.root / "swapped"
        attachment.write_text("before")
        self.draft("legacy", "chat", "--attachment", str(attachment))
        attachment.unlink()
        attachment.symlink_to(fifo)
        result = self.run_fleet("preview", "legacy", desk="decide", rc=1, timeout=3)
        self.assertIn("regular files", result)

    def test_unclear_chat_asks_before_second_draft(self):
        self.draft("first", "shared")
        self.approve("first")
        (self.root / "receipt-output").write_text("{malformed")
        self.run_fleet("send", "first", desk="outbox", rc=1)
        self.assertIn("ASK chat shared has delivery unclear for first",
                      self.run_fleet("add", "second", "--chat", "shared", rc=3))
        self.run_fleet("add", "second", "--chat", "shared", "--join", "first", rc=1)
        self.run_fleet("add", "second", "--chat", "shared", "--separate")
        self.assertEqual(self.row("first")["state"], "delivery-unclear")

    def test_numeric_message_ids_and_bare_words(self):
        for draft, output, expected in (
            ("numeric-plain", "1733600000000", "1733600000000"),
            ("numeric-json", '{"mid":1733600000000}', "1733600000000"),
            ("numeric-zero", '{"messageId":0}', "0"),
            ("bare-error", "error", None),
        ):
            with self.subTest(output=output):
                self.draft(draft)
                self.approve(draft)
                (self.root / "receipt-output").write_text(output)
                self.run_fleet("send", draft, desk="outbox", rc=0 if expected is not None else 1)
                self.assertEqual(self.row(draft).get("messageId"), expected)
                self.assertEqual(self.row(draft)["state"], "sent" if expected is not None else "delivery-unclear")

    def damage(self, raw):
        number = len(self.history.read_bytes().splitlines()) + 1
        with self.history.open("ab") as f:
            f.write(raw)
        return number

    def test_known_torn_tail_is_local_and_repair_does_not_restore_it(self):
        for draft in ("damaged", "unrelated", "spared"):
            self.draft(draft)
            self.approve(draft)
        # A syntactically intact but unterminated would-be spend is still torn.
        row = json.loads(self.history.read_text().splitlines()[0])
        line = self.damage(json.dumps({**row, "used": True}).encode())
        self.run_fleet("send", "unrelated", desk="outbox")
        result = self.run_fleet("send", "damaged", desk="outbox", rc=1)
        self.assertIn("approvals.jsonl line %s" % line, result)
        self.run_fleet("repair-approvals")
        self.assertEqual(self.row("damaged")["state"], "delivery-unclear")
        self.run_fleet("send", "damaged", desk="outbox", rc=1)
        self.run_fleet("send", "spared", desk="outbox")
        self.assertEqual((self.root / "dispatches").read_text().splitlines(), ["unrelated", "spared"])
        self.assertTrue(any(r["id"] == "damaged" and r.get("voided")
                            for r in map(json.loads, self.history.read_text().splitlines())))
        self.assertFalse(any(r["id"] == "damaged" and r["used"]
                             for r in map(json.loads, self.history.read_text().splitlines())))

    def test_unknown_torn_line_blocks_every_send_and_repair_revokes_pending(self):
        for draft in ("a", "b"):
            self.draft(draft)
            self.approve(draft)
        line = self.damage(b'{"nested":{"id":"a"},"field":"\xff')
        for draft in ("a", "b"):
            with self.subTest(draft=draft):
                self.assertIn("approvals.jsonl line %s" % line, self.run_fleet("send", draft, desk="outbox", rc=1))
        self.run_fleet("repair-approvals")
        for draft in ("a", "b"):
            self.run_fleet("send", draft, desk="outbox", rc=1)
            self.assertEqual(self.row(draft)["state"], "delivery-unclear")
        self.assertFalse((self.root / "dispatches").exists())
        self.draft("new")
        self.approve("new")
        self.run_fleet("send", "new", desk="outbox")

    def test_whosaid_removed_thread_reports_how_to_recover(self):
        row = self.whosaid("removed")
        self.list_rows(row)
        self.run_fleet("preview", "removed", desk="decide")
        row = self.whosaid("removed", None)
        self.list_rows(row)
        reason = self.run_fleet("preview", "removed", desk="decide", rc=1)
        self.assertIn("set it to the intended chat in whosaid", reason)
        self.assertIsNone(self.row("removed").get("threadId"))

    def test_whosaid_local_id_collision_reports_how_to_recover(self):
        self.draft("duplicate")
        row = self.whosaid("duplicate")
        self.list_rows(row)
        reason = self.run_fleet("preview", "duplicate", desk="decide", rc=1)
        self.assertIn("use a new ID in whosaid, then sync", reason)
        self.assertEqual(self.row("duplicate")["chat"], "duplicate")


if __name__ == "__main__":
    unittest.main(verbosity=2)
