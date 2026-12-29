#!/usr/bin/env python3
"""Run the OUTBOX review regressions via fleet and local fake adapters."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pty
import random
import shlex
import subprocess
import sys
import tempfile
import time
import tty
import unittest

if len(sys.argv) < 2:
    print("usage: outbox_review_regressions.py path/to/bin/fleet [unittest arguments]", file=sys.stderr)
    raise SystemExit(2)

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
with (root / "modes").open("a") as log:
    log.write(mode + "\\n")
if mode == "posted":
    with (root / "posted-calls").open("a") as log:
        log.write(json.dumps(sys.argv[2:]) + "\\n")
    # the text file exists only while the check runs, so keep what it holds
    (root / "posted-body").write_text(Path(sys.argv[sys.argv.index("--body-file") + 1]).read_text())
    answer = json.loads((root / "posted-output").read_text())
    print(answer["print"], end="")
    sys.exit(answer["rc"])
elif mode == "copy":
    pass
elif mode == "send":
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
    (root / "last-body").write_bytes(Path(receipt["body_file"]).read_bytes())
    if (root / "receipt-stderr").is_file():
        print((root / "receipt-stderr").read_text(), file=sys.stderr, end="")
    output = (root / "receipt-output").read_text()
    print(output.replace('"fixture-approval-file"', json.dumps(os.path.abspath(sys.argv[3]))), end="")
    if (root / "send-rc").is_file():
        sys.exit(int((root / "send-rc").read_text()))
elif mode == "stage":
    (root / "stage-copy.json").write_text(Path(sys.argv[3]).read_text())
    print(draft + ": staged")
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
    ("For the code, use 482913.", None, None),
    ("Use 482913 for your OTP", "482913", "otp"),
    ("PIN = 4829", "4829", "pin"),
    ("Your one-time code is Bt58", "Bt58", "code"),
    ("password: do[not](hide)-this", None, None),
    ("password: Tr0ub4dor&3", "Tr0ub4dor&3", "password"),
    ("password: p#ss%w^rd", "p#ss%w^rd", "password"),
    ("password: abc.def.ghi1", "abc.def.ghi1", "password"),
    ("token: sample.dotted.value1", "sample.dotted.value1", "token"),
    ("pwd: monkey&moon", "monkey&moon", "password"),
    ("passwd=simplevalue", None, None),
    ("secret: simplevalue", None, None),
    ("DB_PASSWORD=the%whole#value", "the%whole#value", "password"),
    ("apikey: simplevalue", None, None),
    ("Password is `fake&value`.", "fake&value", "password"),
    ('Password is "n0spaces!", please use it', "n0spaces!", "password"),
    ("Visit https://sample:bad%24idea@example.invalid/path.", "sample:bad%24idea", "URL credentials"),
    ("Use ghp_abcd1234EFGH.", "ghp_abcd1234EFGH", "token"),
    ("Please reset your password: https://example.invalid/login", None, None),
    ("Reset your password: www.example.invalid/login", None, None),
    ("Your new password: alice@example.invalid", None, None),
    ("Password: //example.invalid/login", None, None),
    ("Password: example.invalid", None, None),
    ("Password: example.invalid/reset", None, None),
    ("Password: example.invalid:9443/reset?flow=2", None, None),
    ("DB_PASSWORD=example.invalid/reset#part", None, None),
    ('Password is "bob@example.invalid".', None, None),
    ("Password: name@handle9", None, None),
    ("password: www.", None, None),
    ("password: www./reset2", None, None),
    ("password: don't", None, None),
    ("password: ([keep-this])!", None, None),
    ("Good news, the password isn't compromised", None, None),
    ("We will pay 50000 for the code", None, None),
    ("$50000 for the code review", None, None),
    ("zip code 94105", None, None),
    ("Meeting in 2026 code freeze", None, None),
    ("password:I-quit-effective-today", None, None),
    ("password:I-quit-effective-today…", None, None),
    ("password: 不要隐藏这句话", None, None),
    ("password: visible2\u2800words3", None, None),
    ("password: visible2\u200bwords3", None, None),
    ("password: " + "word9" * 1000, None, None),
    ("Password: @operator99", None, None),
    ("Password: <@operator99>", None, None),
    ("code: (555) 234 5678", None, None),
    ("password: 13:45:01", None, None),
    ("PIN: 01/02/2026", None, None),
    ("code: 2026-12-07T13:45:00Z", None, None),
    ("code: +1-555-234-5678", None, None),
    ("token: USD 50000", None, None),
    ("pay: token 50000", None, None),
    ("$ code: 50000", None, None),
    ("₽ code: 50000", None, None),
    ("password: 2026-12-07T13:45:00.123Z", None, None),
    ("The password is (letters-only)", None, None),
    ("passphrase: example2 words with spaces", None, None),
    ('password: "option2 where we discuss the change"', None, None),
    ("password: fake2&https://example.invalid", None, None),
    ("https://example.invalid/ghp_abcd1234EFGH", None, None),
    ("See example.invalid/?token=ghp_fixtureabc123.", None, None),
    ("See example.invalid/path->ghp_fixtureabc123.", None, None),
    ("Your code is: 482913", "482913", "code"),
    ("The password is: hunter2", "hunter2", "password"),
    ("482913 is your Acme verification code", "482913", "code"),
    ("Your verification code for Acme is 482913", "482913", "code"),
    ("use 482913 for your code", "482913", "code"),
    ("password - hunter2", "hunter2", "password"),
    ("passwd=hunter2", "hunter2", "password"),
    ("secret: fake#value", "fake#value", "secret"),
    ("apikey: fake.example123", "fake.example123", "api key"),
    ("Standalone " + "github_pat_" + "a1" * 42, "github_pat_" + "a1" * 42, "token"),
]


LINK_CASES = [
    "See www.good.example/?token=1&next=evil.example/pay2 today",
    "See www.evil.example/reset?token=abc123 today",
    "Reset your password: [click](www.evil.example/login)",
    "Reset your password: **www.evil.example/login**",
    "See www.good.example/?code=1&next=evil.example/pay2 today",
    "See example.invalid/reset?code=abc123 today",
    "See //example.invalid/reset?link=abc123 today",
    "Reset your password: [click](example.invalid/reset?code=abc123)",
    "Reset your password: _www.evil.example/login_",
    "Reset your password: ~example.invalid/login2~",
    "Reset your password: |www.evil.example/login|",
    "Reset your password: link=www.evil.example/login",
    "Reset your password: link=www.evil.example/login?link=value2",
    "Reset your password: reset->www.evil.example/login",
    "Reset your password: (evil.example).",
    "Your new password: [evil.example:8443],",
    "Reset your password: <evil.example>!",
    "Reset your password: **evil.example**.",
    "Reset your password: [click](evil.example).",
    "Go to eyJx1.evil.example",
    "[Reset here](eyJoin.example.com)",
    "See **eyJoin.example.com**.",
]


def expected_mask(value, kind):
    return "[masked %s, %d characters]" % (kind, len(value))


class MaskTests(unittest.TestCase):
    def test_review_table(self):
        for body, secret, kind in MASK_CASES:
            with self.subTest(body=body):
                wanted = (body.replace(secret, expected_mask(secret, kind), 1), 1) if secret else (body, 0)
                self.assertEqual(OUTBOX.mask_preview(body), wanted)

    def test_link_edge_order(self):
        links = ("example.invalid", "example.invalid:8443", "example.invalid/login?token=abc123",
                 "//example.invalid", "www.example.invalid", "https://example.invalid",
                 "www.example.invalid/?code=1234&link=second.invalid",
                 "[click](example.invalid)", "link=example.invalid", "go->example.invalid")
        wrappers = (("", ""), ("(", ")"), ("[", "]"), ("<", ">"), ("{", "}"), ("'", "'"),
                    ('"', '"'), ("`", "`"), ("**", "**"), ("_", "_"), ("~", "~"), ("|", "|"))
        changed = []
        for link in links:
            for opening, closing in wrappers:
                for inner_open, inner_close in wrappers:
                    for punctuation in ("", ".", ",", "!", "?", "?!", ";", ":"):
                        for run in (opening + inner_open + link + inner_close + closing + punctuation,
                                    opening + inner_open + link + inner_close + punctuation + closing):
                            text = "Reset your password: " + run
                            if OUTBOX.mask_preview(text) != (text, 0):
                                changed.append(text)
        self.assertEqual(len(changed), 0, changed[:8])

    def test_wrapped_known_tokens_and_ordinary_words(self):
        tokens = ("ghp_fixtureabc123", "github_pat_fixturesample123__", "sk-fixture-sample123",
                  "AKIA" + "A" * 16, "eyJhbGciOiJIUzI1NiJ9.e30.Signature123__", "eyJabc.letters.________")
        wrappers = (("", ""), ("(", ")"), ("**", "**"), ("_", "_"), ("__", "__"), ("~", "~"),
                    ("|", "|"), ('"', '".'), ("[x](", ")."), ("link=", ""), ("a->", "!"),
                    ("[docs.example](", ")."), ("docs.example->", "."), ("[x](**", "**)."), ("token=", ""), ("[x](_", "_),"))
        for prefix in ("See ", "token: "):
            for left, right in wrappers:
                for token in tokens:
                    with self.subTest(prefix=prefix, left=left, right=right, token=token):
                        body = prefix + left + token + right
                        wanted = prefix + left + expected_mask(token, "token") + right
                        self.assertEqual(OUTBOX.mask_preview(body), (wanted, 1))
        for body in ("I joined sk-onboarding today", "token: sk-learning-session",
                     "See [x](sk-onboarding).", "token: **sk-learning-session**."):
            with self.subTest(body=body):
                self.assertEqual(OUTBOX.mask_preview(body), (body, 0))

    def test_signed_tokens_stay_masked(self):
        rng = random.Random(463)
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
        for index in range(20000):
            # Use a URL-safe signature, including a letters-only signature
            # short enough to resemble a DNS label.
            chars = alphabet if index % 5 else alphabet[:52]
            signature = "".join(rng.choices(chars, k=rng.randint(18, 48)))
            token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0." + signature
            prefix = "token=" if index % 2 else "token: "
            self.assertEqual(OUTBOX.mask_preview(prefix + token),
                             (prefix + expected_mask(token, "token"), 1))

    def test_mask_scan_limit_preserves_the_rest(self):
        prefix = "token: ghp_fixtureabc123\n"
        tail = "password_" * 2000 + "\nPassword: lastSecret1"
        expected = "token: " + expected_mask("ghp_fixtureabc123", "token") + "\n" + tail
        self.assertEqual(OUTBOX.mask_preview(prefix + tail), (expected, 1))

    def test_random_visible_and_secret_runs(self):
        rng = random.Random(670)
        for _ in range(400):
            suffix = str(rng.randrange(100000, 999999))
            known = "ghp_fixture" + suffix
            # Independent span oracle. Each tuple is a prefix, protected or
            # secret run, suffix and expected kind. Generated context makes
            # a wrongly classified run fail even if all the other bytes match.
            runs = [
                ("password: ", "run&" + suffix, " next", "password"),
                ("use ", suffix, " for your verification code", "code"),
                ("password: ", "https://example.invalid/" + known, "", None),
                ("password: ", "www.example.invalid/" + known, "", None),
                ("password: ", "person" + suffix + "@example.invalid", "", None),
                ("visit https://", "guest:p" + suffix, "@example.invalid/path", "URL credentials"),
                ("use ", known, ".", "token"),
                ("password: ", "(keep-it's-visible)", "", None),
                ("pin: ", "@operator" + suffix, "", None),
                ("we will pay ", suffix, " for the code", None),
                ("password: $ ", suffix, "", None),
                ("code: ", "$" + suffix + ".00", "", None),
                ("code: ", "2026-12-07T13:45:00Z", "", None),
                ("password: ", "part" + suffix + rng.choice(["\u2800", "\u200b", "\u00a0", "è", "\x07", "\x1c"]) + "two", "", None),
                ("password: ", "value" * rng.randint(13, 32) + suffix, "", None),
                ("code: ", "555-234-5678", "", None),
                ("Password: ", '"example2 some ordinary words"', "", None),
            ]
            rng.shuffle(runs)
            runs = runs[:rng.randint(5, len(runs))]
            original, wanted, count = [], [], 0
            for prefix, run, suffix, kind in runs:
                original.append(prefix + run + suffix)
                if kind:
                    self.assertFalse(any(char.isspace() for char in run))
                    count += 1
                wanted.append(prefix + (expected_mask(run, kind) if kind else run) + suffix)
            separator = rng.choice(["\n", "\n\n", ".\n", "\t;\t"])
            self.assertEqual(OUTBOX.mask_preview(separator.join(original)), (separator.join(wanted), count))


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
        (self.root / "receipt-output").write_text('{"sent":true,"mid":"fixture-mid"}')

    def mode(self, adapter_format="fleet"):
        adapter = [sys.executable, str(self.adapter)]
        self.config.write_text(json.dumps({
            "switches": {"teams": True},
            "replies": {"teams": {"command": [sys.executable, str(Path(__file__).resolve().parent / "outbox_reader.py"), "{thread}"]}},
            "adapter": {"format": adapter_format, "list": adapter + ["list", "{id}"],
                        "show": adapter + ["show", "{id}"]},
            "send": {"enabled": True, "snapshot": True,
                     "command": adapter + ["send", "{id}", "{approval_file}"]}}))

    def argv(self, *args, desk=None):
        command = [str(FLEET), "outbox", *args]
        if not desk:
            return command
        return [sys.executable, str(FLEET_AS), desk if desk == "human" else "lane:" + desk, "--", *command]

    def run_fleet(self, *args, desk=None, rc=0, timeout=15):
        result = subprocess.run(self.argv(*args, desk=desk), env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding="utf-8", timeout=timeout)
        self.assertEqual(result.returncode, rc, result.stdout)
        return result.stdout

    def draft(self, draft, chat=None, *args, text="Preview a fixture.\n", thread=True):
        body = self.root / "body"
        body.write_text(text)
        if thread and "--thread" not in args:  # a card whose chat can't be read takes no approval (#890)
            args = (*args, "--thread", "t-" + (chat or draft))
        self.run_fleet("add", draft, "--chat", chat or draft, "--app", "teams", "--text-file", str(body), *args)
        self.run_fleet("verify", draft)

    def approve(self, draft, *options):
        card = json.loads(self.run_fleet("preview", draft, desk="decide"))
        self.run_fleet("approve", draft, "--version", card["version"], "--words",
                       "send %s" % card["number"], *options, desk="decide")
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
                message_id = "sync-" + draft
                self.list_rows({"id": draft, "chat": draft, "state": "sent", "messageId": message_id})
                self.assertEqual(self.row(draft)["state"], "sent")
                self.assertTrue(self.log_has("sync-sent", draft, message_id))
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
                self.assertEqual(process.returncode, 4 if verb == "approve" else 1, output)
                # a card reads the draft once more, for its chat (#890), before the read that is checked again
                self.assertRegex(output, "draft changed while reading" if verb != "preview" else "draft changed")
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

    def test_structured_message_ids_require_explicit_success(self):
        for draft, output, expected in (
            ("numeric-json", '{"sent":true,"mid":1733600000000}', "1733600000000"),
            ("numeric-zero", '{"delivered":true,"messageId":0}', "0"),
            ("thread-id", '{"ok":true,"mid":"19:abc@thread.v2"}', "19:abc@thread.v2"),
            ("success-with-id", '{"status":"sent","state":"delivered","result":"success",'
             '"ok":true,"sent":true,"delivered":true,"mid":"message-1"}', "message-1"),
            ("pretty-json", '{\n"state":"succeeded",\n"message_id":"message-2"\n}', "message-2"),
            ("bare-error", "error", None),
            ("bare-number", "404", None),
            ("bare-message-id", "msg-123", None),
            ("bare-queue", "queued-1", None),
            ("bare-unsent", "unsent-1", None),
            ("bare-dry-run", "dry-run-1", None),
            ("bare-pending", "pending", None),
            ("no-proof", '{"mid":"fixture-mid"}', None),
            ("pending", '{"mid":"pending"}', None),
            ("unknown", '{"messageId":"unknown"}', None),
        ):
            with self.subTest(output=output):
                self.draft(draft)
                self.approve(draft)
                (self.root / "receipt-output").write_text(output)
                self.run_fleet("send", draft, desk="outbox", rc=0 if expected is not None else 1)
                self.assertEqual(self.row(draft).get("messageId"), expected)
                self.assertEqual(self.row(draft)["state"], "sent" if expected is not None else "delivery-unclear")
                if expected is None:
                    self.run_fleet("send", draft, desk="outbox", rc=1)
                    self.assertEqual((self.root / "dispatches").read_text().splitlines().count(draft), 1)

    def test_native_whosaid_receipts_match_the_approved_draft(self):
        # Compare against the CLI shapes captured with fake pages on v1.60.0
        # and c83748133a3e59f860722f079d1788cd774ad9d6, both using --approval-file.
        damaged = (
            ("tag", "box_emptied", False), ("tag", "id", "other-draft"),
            ("tag", "exit", False), ("tag", "error", "failed"),
            ("tag", "attempt_at", None), ("tag", "approval.file", "other-file"),
            ("tag", "approval.decision_id", "other-decision"),
            ("tag", "mid", "denied-403"), ("main", "mid", 1733600000000),
            ("main", "chat", "Other Chat"), ("main", "thread_id", "19:other@thread.v2"),
            ("main", "hash", "wrong-hash"), ("main", "ok", 1), ("main", "sent", False),
            ("main", "result", "dry-run"), ("main", "message_shown", False),
            ("main", "approval.bodyHash", "wrong-hash"), ("main", "approval.attachments", []),
            ("main", "approval.mentions", ["Other Person"]), ("main", "approval.error", "failed"),
            ("main", "approval.threadId", None), ("main", "approval.session", {}),
        )
        cases = (("tag", None, None), ("main", None, None), ("forwarded-tag", None, None), *damaged)
        for index, (variant, field, value) in enumerate(cases):
            with self.subTest(variant=variant, field=field, value=value):
                draft = "native-%d" % index
                row = self.whosaid(draft, thread="19:%s@thread.v2" % draft)
                page = self.root / "fixture.html"
                page.write_text("<p>Fixture</p>")
                row.update(to="Fixture Chat " + draft, mentions=["Fixture Person"], pages=[str(page)])
                (self.root / (draft + ".json")).write_text(json.dumps(row))
                self.list_rows(row)
                card = self.approve(draft, "--decision", "fixture-decision")
                approval = {
                    "id": draft, "hash": row["content_hash"], "by": "human",
                    "words": "send %d" % card["number"], "decision_id": "fixture-decision",
                    "file": "fixture-approval-file", "session": "fixture-session",
                }
                receipt = {
                    "id": draft, "chat": row["to"], "thread_id": row["thread_id"], "hash": row["content_hash"],
                    "target": "fake-target", "title": "Chat | Fixture Chat | Microsoft Teams",
                    "ok": True, "result": "sent", "sent": True, "box_emptied": True,
                    "message_shown": True, "mid": None, "attempt_at": "2026-01-01T00:00:00.000Z",
                    "approval": approval, "exit": 0,
                }
                if variant == "forwarded-tag":
                    receipt["approval"] = {key: approval[key] for key in ("by", "words", "decision_id")}
                if variant == "main":
                    approval.update(threadId=row["thread_id"], app="teams", destination=row["to"],
                                    bodyHash=hashlib.sha256(row["text"].encode()).hexdigest(),
                                    mentions=row["mentions"], attachments=[
                                        {"name": page.name, "hash": hashlib.sha256(page.read_bytes()).hexdigest()}])
                if field:
                    key = field.split(".")[-1]
                    record = approval if field.startswith("approval.") else receipt
                    record[key] = value
                (self.root / "receipt-output").write_text(json.dumps(receipt))
                self.run_fleet("send", draft, desk="outbox", rc=1 if field else 0)
                self.assertEqual(self.row(draft)["state"], "delivery-unclear" if field else "sent")
                self.assertIsNone(self.row(draft).get("messageId"))
                self.run_fleet("send", draft, desk="outbox", rc=1)
                self.assertEqual((self.root / "dispatches").read_text().splitlines().count(draft), 1)

    def test_ledger_only_draft_takes_the_whosaid_snapshot_receipt(self):
        # Issue #593: `whosaid drafts send ID --snapshot` sends a draft that lives only in this ledger (format fleet)
        # and confirms the press the way it does for its own drafts: emptied box, shown message, no message id.
        damaged = (("box_emptied", False), ("id", "other-draft"), ("hash", "wrong-hash"),
                   ("chat", "Other Chat"), ("thread_id", "19:other@thread.v2"), ("exit", 1),
                   ("approval.decision_id", "other-decision"), ("approval.file", "other-file"))
        for index, (field, value) in enumerate(((None, None), *damaged)):
            with self.subTest(field=field, value=value):
                draft = "ledger-only-%d" % index
                thread = "19:%032x@thread.v2" % (index + 0xabc)
                self.draft(draft, "Fixture Chat " + draft, "--thread", thread)
                card = self.approve(draft, "--decision", "fixture-decision")
                digest = hashlib.sha256(b"Preview a fixture.").hexdigest()
                receipt = {
                    "id": draft, "chat": "Fixture Chat " + draft, "thread_id": thread, "hash": digest,
                    "target": "fake-target", "title": "Chat | Fixture Chat | Microsoft Teams",
                    "ok": True, "result": "sent", "sent": True, "box_emptied": True, "message_shown": True,
                    "mid": None, "attempt_at": "2026-01-01T00:00:00.000Z", "exit": 0,
                    "approval": {"id": draft, "hash": digest, "by": "human", "words": "send %d" % card["number"],
                                 "decision_id": "fixture-decision", "file": "fixture-approval-file", "session": None},
                }
                if field:
                    key = field.split(".")[-1]
                    (receipt["approval"] if field.startswith("approval.") else receipt)[key] = value
                (self.root / "receipt-output").write_text(json.dumps(receipt))
                self.run_fleet("send", draft, desk="outbox", rc=1 if field else 0)
                self.assertEqual(self.row(draft)["state"], "delivery-unclear" if field else "sent")
                self.assertIsNone(self.row(draft).get("messageId"))
                self.run_fleet("send", draft, desk="outbox", rc=1)
                self.assertEqual((self.root / "dispatches").read_text().splitlines().count(draft), 1)

    def test_the_whosaid_receipt_takes_the_posted_message_id(self):
        # Issue #595: from whosaid 1.66.0 the native receipt names the posted copy in mid. A real id is the delivery
        # proof; an error-looking one or another type leaves the draft unclear.
        for index, (mid, state) in enumerate((("1765400000030", "sent"), ("denied-403", "delivery-unclear"),
                                              (False, "delivery-unclear"), ("", "delivery-unclear"))):
            with self.subTest(mid=mid):
                draft = "posted-receipt-%d" % index
                thread = "19:%032x@thread.v2" % (index + 0x5954)
                self.draft(draft, "Fixture Chat " + draft, "--thread", thread)
                card = self.approve(draft, "--decision", "fixture-decision")
                digest = hashlib.sha256(b"Preview a fixture.").hexdigest()
                (self.root / "receipt-output").write_text(json.dumps({
                    "id": draft, "chat": "Fixture Chat " + draft, "thread_id": thread, "hash": digest,
                    "target": "fake-target", "title": "Chat | Fixture Chat | Microsoft Teams",
                    "ok": True, "result": "sent", "sent": True, "box_emptied": True, "message_shown": True,
                    "mid": mid, "attempt_at": "2026-01-01T00:00:00.000Z", "exit": 0,
                    "approval": {"id": draft, "hash": digest, "by": "human", "words": "send %d" % card["number"],
                                 "decision_id": "fixture-decision", "file": "fixture-approval-file", "session": None}}))
                self.run_fleet("send", draft, desk="outbox", rc=0 if state == "sent" else 1)
                self.assertEqual(self.row(draft)["state"], state)
                self.assertEqual(self.row(draft).get("messageId"), mid if state == "sent" else None)

    def test_a_whosaid_adapter_with_no_show_reads_drafts_through_whosaid_drafts_show(self):
        # Issue #593, from a fleet on rc.5: format whosaid with sending on and no adapter.show. Preview failed with
        # "whosaid preview requires adapter.show", so DECIDE had no card, every draft counted as "to copy", and send N
        # failed with "that card was replaced or never shown". The whosaid format reads `whosaid drafts show ID --json`
        # by default; approve still takes only the card that was shown.
        thread = "19:%032x@thread.v2" % 0x5960
        row = self.whosaid("no-show", thread=thread)
        config = json.loads(self.config.read_text())
        del config["adapter"]["show"]
        self.config.write_text(json.dumps(config))
        fake = self.root / "fake-bin"
        fake.mkdir()
        (fake / "whosaid").write_text('#!/bin/sh\n[ "$1 $2 $4 $#" = "drafts show --json 4" ] || exit 9\n'
                                      'exec "%s" "%s" show "$3"\n' % (sys.executable, self.adapter))
        (fake / "whosaid").chmod(0o755)
        self.env["PATH"] = str(fake) + os.pathsep + self.env["PATH"]
        self.list_rows(row)
        teams = next(x for x in json.loads(self.run_fleet("switches", "--json")) if x["app"] == "teams")
        self.assertEqual(teams["way"], "send", teams)
        # The decisions queue counts these states ("Drafts: N to send" rather than "N to copy").
        states = {d["id"]: d["state"] for d in json.loads(self.run_fleet("status", "--json"))["drafts"]}
        self.assertEqual(states["no-show"], "waiting", states)
        out = self.run_fleet("approve", "no-show", "--version", "fixture-version", "--words", "send 1", desk="decide", rc=4)
        self.assertIn("no card was shown for this draft", out)
        card = json.loads(self.run_fleet("preview", "no-show", desk="decide"))
        self.assertEqual((card["threadId"], card["text"]), (thread, "Whosaid fixture"))
        out = self.run_fleet("approve", "no-show", "--version", card["version"] + "0", "--words",
                             "send %d" % card["number"], desk="decide", rc=4)
        self.assertIn("that card was replaced", out)
        self.run_fleet("approve", "no-show", "--version", card["version"], "--words", "send %d" % card["number"],
                       desk="decide")
        self.assertEqual(json.loads(self.history.read_text().splitlines()[-1])["id"], "no-show")

    def posted_config(self):
        config = json.loads(self.config.read_text())
        del config["adapter"]["list"]  # the check runs without a list command
        config["adapter"]["posted"] = [sys.executable, str(self.adapter), "posted", "{id}", "--thread", "{thread}",
                                       "--since", "{since}", "--body-file", "{body_file}", "--json"]
        config["copy"] = {"command": [sys.executable, str(self.adapter), "copy", "{body_file}"]}
        self.config.write_text(json.dumps(config))

    def unclear(self, draft, thread):
        self.draft(draft, "Fixture Chat", "--thread", thread)
        self.approve(draft)
        (self.root / "receipt-output").write_text('{"result":"unconfirmed"}')
        self.run_fleet("send", draft, desk="outbox", rc=1)
        self.assertEqual(self.row(draft)["state"], "delivery-unclear")

    def posts(self, *posts, rc=None, count=None, raw=None):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        posts = [{"mid": mid, "message_id": mid, "mine": mine, "epoch_ms": 0, "at": at or now,
                  "text": "Preview a fixture.", "matches": matches} for mid, mine, matches, at in posts]
        matched = [p["mid"] for p in posts if p["matches"]]
        count = len(matched) if count is None else count
        answer = {"thread_id": "fixture", "since": now, "self": {"name": "Fixture Person"}, "posts": posts,
                  "match": {"bodyHash": "fixture", "matched": matched, "count": count, "near": []}, "exit": 0}
        rc = (0 if count == 1 else 1 if count == 0 else 3) if rc is None else rc
        (self.root / "posted-output").write_text(json.dumps({"rc": rc, "print": raw if raw is not None else json.dumps(answer)}))

    def test_sync_settles_an_unclear_draft_from_the_humans_own_post(self):
        # Issue #595: a read-only look at the chat. Only one post of the human's that whosaid found equal to the body
        # settles the draft; a near-miss, another person's post, an older post or a bad answer changes nothing.
        self.posted_config()
        thread = "19:%032x@thread.v2" % 0x595
        self.unclear("posted-unclear", thread)
        (self.root / "modes").unlink()
        approved = json.loads(self.history.read_text().splitlines()[-1])["at"]
        cases = (
            ("near miss", dict(posts=[("1765400000001", True, False, None)])),
            ("someone else's identical post", dict(posts=[("1765400000002", False, True, None)])),
            ("a post from before the send", dict(posts=[("1765400000003", True, True, "2000-01-01T00:00:00Z")])),
            ("two matching posts", dict(posts=[("1765400000004", True, True, None), ("1765400000005", True, True, None)])),
            ("a count that isn't one", dict(posts=[("1765400000006", True, True, None)], count=2, rc=0)),
            ("an error-looking id", dict(posts=[("denied-403", True, True, None)])),
            ("not JSON", dict(posts=[], raw="posted: ok", rc=0)),
            ("a usage error", dict(posts=[], raw="", rc=2)),
        )
        for name, case in cases:
            with self.subTest(name):
                self.posts(*case["posts"], **{k: v for k, v in case.items() if k != "posts"})
                before = self.ledger.read_bytes()
                self.run_fleet("sync")
                self.assertEqual(self.ledger.read_bytes(), before)
        self.posts(("1765400000009", True, True, None))
        self.assertIn("delivery-unclear -> sent", self.run_fleet("sync"))
        row = self.row("posted-unclear")
        self.assertEqual((row["state"], row["sentBy"], row["messageId"]), ("sent", "sync", "1765400000009"))
        self.assertTrue(self.log_has("sent", "posted-unclear", "1765400000009"))
        self.assertNotIn("Preview a fixture", (self.odir / "log.jsonl").read_text())
        self.assertEqual(set((self.root / "modes").read_text().split()), {"posted"})
        call = json.loads((self.root / "posted-calls").read_text().splitlines()[-1])
        self.assertEqual(call[:6], ["posted-unclear", "--thread", thread, "--since", approved, "--body-file"])
        self.assertEqual((self.root / "posted-body").read_text(), "Preview a fixture.")
        calls = len((self.root / "posted-calls").read_text().splitlines())
        self.run_fleet("sync")  # a sent draft isn't looked at again
        self.assertEqual(len((self.root / "posted-calls").read_text().splitlines()), calls)
        self.run_fleet("send", "posted-unclear", desk="outbox", rc=1)

    def test_sync_settles_a_copied_draft_and_never_a_post_another_draft_holds(self):
        # Issue #595: a draft copied by hand is checked from when it was copied; a draft that wasn't copied isn't
        # checked at all, and a message id another draft already holds settles nothing.
        self.posted_config()
        self.draft("posted-copied", "Fixture Chat", "--thread", "19:%032x@thread.v2" % 0x5951)
        self.draft("posted-idle", "Other Chat", "--thread", "19:%032x@thread.v2" % 0x5952)
        self.approve("posted-copied")
        self.run_fleet("copy", "posted-copied", desk="human")
        copied = self.row("posted-copied")["copiedAt"]
        self.draft("posted-held", "Third Chat", "--thread", "19:%032x@thread.v2" % 0x5953)
        self.approve("posted-held")
        (self.root / "receipt-output").write_text('{"sent":true,"mid":"1765400000020"}')
        self.run_fleet("send", "posted-held", desk="outbox")
        self.posts(("1765400000020", True, True, None))
        self.run_fleet("sync")
        self.assertEqual(self.row("posted-copied")["state"], "verified")
        self.posts(("1765400000021", True, True, None))
        self.run_fleet("sync")
        row = self.row("posted-copied")
        self.assertEqual((row["state"], row["sentBy"], row["messageId"]), ("sent", "sync", "1765400000021"))
        calls = [json.loads(x) for x in (self.root / "posted-calls").read_text().splitlines()]
        self.assertEqual({c[0] for c in calls}, {"posted-copied"})
        self.assertEqual(calls[0][4], copied)

    def test_a_send_whosaid_posted_twice_counts_as_sent_and_is_never_sent_again(self):
        # Issue #593, whosaid 1.66.0: two or more copies posted is exit 3, result unconfirmed, sent true, mid null and
        # error "posted N copies". The message went out: the draft is sent, flagged, and never sent again. Any other
        # exit-3 receipt, or one for another draft, leaves the draft delivery-unclear.
        config = json.loads(self.config.read_text())
        config["send"]["unconfirmed_exit"] = [3]
        self.config.write_text(json.dumps(config))
        (self.root / "send-rc").write_text("3")
        cases = ((None, None, "sent"), ("sent", False, "delivery-unclear"), ("error", "posted 1 copies", "delivery-unclear"),
                 ("error", "box not emptied", "delivery-unclear"), ("id", "other-draft", "delivery-unclear"), ("exit", 0, "delivery-unclear"),
                 ("mid", "1765400000040", "delivery-unclear"), ("retry", False, "sent"), ("retry", True, "delivery-unclear"),
                 ("error", "Send posted 2 copies of the message. Check the chat before taking any further action", "sent"))
        for index, (field, value, state) in enumerate(cases):
            with self.subTest(field=field, value=value):
                draft = "copies-%d" % index
                thread = "19:%032x@thread.v2" % (index + 0x5970)
                self.draft(draft, "Fixture Chat " + draft, "--thread", thread)
                card = self.approve(draft, "--decision", "fixture-decision")
                digest = hashlib.sha256(b"Preview a fixture.").hexdigest()
                receipt = {
                    "id": draft, "chat": "Fixture Chat " + draft, "thread_id": thread, "hash": digest,
                    "target": "fake-target", "title": "Chat | Fixture Chat | Microsoft Teams",
                    "ok": False, "result": "unconfirmed", "sent": True, "box_emptied": True, "message_shown": True,
                    "mid": None, "attempt_at": "2026-01-01T00:00:00.000Z", "exit": 3, "error": "posted 2 copies",
                    "approval": {"id": draft, "hash": digest, "by": "human", "words": "send %d" % card["number"],
                                 "decision_id": "fixture-decision", "file": "fixture-approval-file", "session": None},
                }
                if field:
                    receipt[field] = value
                (self.root / "receipt-output").write_text(json.dumps(receipt))
                out = self.run_fleet("send", draft, desk="outbox")
                row = self.row(draft)
                self.assertEqual(row["state"], state, out)
                self.assertEqual(row.get("copiesPosted"), 2 if state == "sent" else None)
                if state == "sent":
                    self.assertIn("went out 2 times", out)
                    self.assertEqual(row["flag"], "posted 2 copies")
                    self.assertIn("sent 2 times: delete the extra copies", self.run_fleet("ll", "--all"))
                    self.assertIn("sent 2 times; delete the extra copies in the chat", self.run_fleet("status"))
                    self.assertIsNone(row.get("messageId"))
                self.run_fleet("send", draft, desk="outbox", rc=1)
                self.assertEqual((self.root / "dispatches").read_text().splitlines().count(draft), 1)

    def test_stage_file_stages_a_ledger_only_draft_before_its_send(self):
        # Issue #593: whosaid's --snapshot sender only presses send, so a ledger-only draft is staged first through
        # adapter.stage with {stage_file}; send refuses, before the approval is spent, until this exact text is staged.
        config = json.loads(self.config.read_text())
        config["adapter"]["stage"] = [sys.executable, str(self.adapter), "stage", "{id}", "{stage_file}"]
        self.config.write_text(json.dumps(config))
        page = self.root / "fixture-page.html"
        page.write_text("<p>Fixture</p>")
        thread = "19:%032x@thread.v2" % 0xfeed
        self.draft("staged-ledger", "Fixture Chat", "--thread", thread, "--attachment", str(page))
        self.approve("staged-ledger")
        before = self.ledger.read_bytes(), self.history.read_bytes()
        self.assertIn("fleet outbox stage staged-ledger", self.run_fleet("send", "staged-ledger", desk="outbox", rc=1))
        self.assertEqual((self.ledger.read_bytes(), self.history.read_bytes()), before)
        self.assertFalse((self.root / "dispatches").exists())

        self.run_fleet("stage", "staged-ledger")
        staged = json.loads((self.root / "stage-copy.json").read_text())
        digest = hashlib.sha256(b"Preview a fixture.").hexdigest()
        self.assertEqual(staged, {
            "id": "staged-ledger", "app": "teams", "destination": "Fixture Chat", "threadId": thread,
            "body_file": staged["body_file"], "bodyHash": digest, "attachments": [os.path.abspath(page)], "mentions": []})
        self.assertEqual(hashlib.sha256(Path(staged["body_file"]).read_bytes()).hexdigest(), digest)
        self.assertEqual(sorted(p.name for p in self.odir.iterdir() if p.name.startswith("stage-")), [])

        self.run_fleet("send", "staged-ledger", desk="outbox")  # the approval made before the stage still counts
        self.assertEqual((self.root / "dispatches").read_text(), "staged-ledger\n")
        self.assertEqual(self.row("staged-ledger")["state"], "sent")

    def test_whosaid_sync_requires_message_evidence_after_unconfirmed_press(self):
        # Fields consumed by Fleet from whosaid 634a153's real list row after
        # a fake-page send-unconfirmed press. Draft identity is synthetic.
        listed = {
            "id": "fixture-draft", "to": "Fixture Chat", "topic": "dns-records", "state": "sent",
            "sent_message": None, "content_hash": "c68103c179730955", "staged_hash": "c68103c179730955",
            "thread_id": "19:abc123def@thread.v2",
        }
        for confirmation in ("numeric", "human", "dropped"):
            with self.subTest(confirmation=confirmation):
                draft = listed["id"] + "-" + confirmation
                row = self.whosaid(draft, thread=listed["thread_id"])
                row.update(to=listed["to"], content_hash=listed["content_hash"])
                (self.root / (draft + ".json")).write_text(json.dumps(row))
                self.list_rows(row)
                self.approve(draft)
                (self.root / "receipt-output").write_text('{"result":"unconfirmed"}')
                self.run_fleet("send", draft, desk="outbox", rc=1)
                self.assertEqual(self.row(draft)["state"], "delivery-unclear")
                if confirmation == "dropped":
                    self.run_fleet("drop", draft)
                observed = {**listed, "id": draft}
                for sent_message in (None, None, {}, {"mid": "denied-403"}, {"mid": False}):
                    self.list_rows({**observed, "sent_message": sent_message})
                    self.assertEqual(self.row(draft)["state"],
                                     "dropped" if confirmation == "dropped" else "delivery-unclear")
                self.assertFalse(self.log_has("sync-sent", draft, None))
                if confirmation == "human":
                    self.run_fleet("mark-sent", draft, desk="human")
                    self.assertTrue(self.log_has("sent", draft, None))
                else:
                    mid = 0 if confirmation == "numeric" else "fixture-confirmed-1"
                    self.list_rows({**observed, "sent_message": {"mid": mid}})
                    self.assertEqual(self.row(draft)["messageId"], mid)
                    self.assertTrue(self.log_has("sync-sent", draft, mid))
                self.assertEqual(self.row(draft)["state"], "sent")
                self.run_fleet("send", draft, desk="outbox", rc=1)
                self.assertEqual((self.root / "dispatches").read_text().splitlines().count(draft), 1)

    def test_approval_trims_decision_before_dispatch(self):
        row = self.whosaid("trim-decision")
        draft = row["id"]
        self.list_rows(row)
        card = self.approve(draft, "--decision", "  fixture decision \t")
        receipt = {
            "id": draft, "chat": row["to"], "thread_id": row["thread_id"], "hash": row["content_hash"],
            "target": "fake-target", "title": "Fixture Chat",
            "ok": True, "result": "sent", "sent": True, "box_emptied": True, "message_shown": True,
            "mid": None, "attempt_at": "2026-01-01T00:00:00.000Z", "exit": 0,
            "approval": {"by": "human", "words": "send %d" % card["number"], "decision_id": "fixture decision"},
        }
        (self.root / "receipt-output").write_text(json.dumps(receipt))
        self.run_fleet("send", draft, desk="outbox")
        self.assertEqual(self.row(draft)["state"], "sent")
        self.assertEqual([json.loads(line)["decision_id"] for line in self.history.read_text().splitlines()],
                         ["fixture decision", "fixture decision"])

    def distinct_whosaid(self, draft):
        # These tests isolate a shared message ID. Identical texts would be held before the second send.
        row = self.whosaid(draft)
        row.update(text=draft, content_hash=hashlib.sha256(draft.encode()).hexdigest())
        (self.root / (draft + ".json")).write_text(json.dumps(row))
        return row

    def test_sync_cannot_confirm_two_unclear_drafts_with_one_message_id(self):
        first, second = self.distinct_whosaid("first-unclear"), self.distinct_whosaid("second-unclear")
        self.list_rows(first, second)
        (self.root / "receipt-output").write_text('{"result":"unconfirmed"}')
        for row in (first, second):
            self.approve(row["id"])
            self.run_fleet("send", row["id"], desk="outbox", rc=1)
            self.assertEqual(self.row(row["id"])["state"], "delivery-unclear")

        observed_first = {**first, "state": "sent", "sent_message": {"mid": 1234}}
        observed_second = {**second, "state": "sent", "sent_message": {"mid": "1234"}}
        for rows in ((observed_first, observed_second), (observed_second, observed_first)):
            self.list_rows(*rows)
            for row in (observed_first, observed_second):
                self.assertEqual(self.row(row["id"])["state"], "delivery-unclear")
                self.assertIsNone(self.row(row["id"]).get("messageId"))
                self.assertFalse(self.log_has("sync-sent", row["id"], row["sent_message"]["mid"]))

        self.list_rows(observed_first)
        self.assertEqual(self.row(first["id"])["state"], "sent")
        self.list_rows(observed_second)
        self.assertEqual(self.row(first["id"])["messageId"], 1234)
        self.assertEqual(self.row(second["id"])["state"], "delivery-unclear")
        self.assertIsNone(self.row(second["id"]).get("messageId"))
        self.assertFalse(self.log_has("sync-sent", second["id"], "1234"))

        self.list_rows(observed_first, {**observed_second, "sent_message": {"mid": "distinct-message-1"}})
        self.assertEqual(self.row(second["id"])["state"], "sent")
        self.assertTrue(self.log_has("sync-sent", second["id"], "distinct-message-1"))
        for row in (first, second):
            self.run_fleet("send", row["id"], desk="outbox", rc=1)
        self.assertEqual((self.root / "dispatches").read_text().splitlines(), [first["id"], second["id"]])

    def test_sync_shared_message_id_keeps_only_confirmed_replacement_sent(self):
        for adapter_format in ("fleet", "whosaid"):
            for reversed_order in (False, True):
                for manual in (False, True):
                    with self.subTest(adapter_format=adapter_format, reversed_order=reversed_order, manual=manual):
                        self.mode(adapter_format)
                        first = f"unclear-{adapter_format}-{reversed_order}-{manual}"
                        replacement = "replacement-" + first
                        mid = "shared-" + first
                        if adapter_format == "whosaid":
                            first_row = self.distinct_whosaid(first)
                            replacement_row = self.distinct_whosaid(replacement)
                            self.list_rows(first_row, replacement_row)
                            rows = [{**r, "state": "sent", "sent_message": {"mid": mid}}
                                    for r in (first_row, replacement_row)]
                        else:
                            for draft in (first, replacement):
                                self.draft(draft, "chat", "--separate", text=draft)
                            rows = [{"id": draft, "chat": "chat", "state": "sent", "messageId": mid}
                                    for draft in (first, replacement)]

                        self.approve(first)
                        receipt_file = self.root / "receipt-output"
                        receipt_file.write_text('{"result":"unconfirmed"}')
                        self.run_fleet("send", first, desk="outbox", rc=1)
                        self.assertEqual(self.row(first)["state"], "delivery-unclear")

                        if manual:
                            self.run_fleet("mark-sent", replacement, desk="human")
                        else:
                            card = self.approve(replacement, "--decision", "replacement")
                            receipt = {"sent": True, "mid": "receipt-" + first}
                            if adapter_format == "whosaid":
                                receipt.update(
                                    id=replacement, chat=replacement_row["to"], thread_id=replacement_row["thread_id"],
                                    hash=replacement_row["content_hash"], target="fake-target", title="Fixture Chat",
                                    ok=True, result="sent", box_emptied=True, message_shown=True, mid=None,
                                    attempt_at="2026-01-01T00:00:00.000Z", exit=0,
                                    approval={"by": "human", "words": f"send {card['number']}",
                                              "decision_id": "replacement"},
                                )
                            receipt_file.write_text(json.dumps(receipt))
                            self.run_fleet("send", replacement, desk="outbox")

                        self.assertEqual(self.row(replacement)["state"], "sent")
                        self.list_rows(*(reversed(rows) if reversed_order else rows))
                        self.assertEqual(self.row(replacement)["state"], "sent")
                        self.assertEqual(self.row(first)["state"], "delivery-unclear")
                        self.assertIsNone(self.row(first).get("messageId"))
                        self.assertFalse(self.log_has("sync-sent", first, mid))

    def test_whosaid_id_collision_cannot_confirm_unclear_local_draft(self):
        draft = "shared-unclear"
        self.draft(draft, "Approved Chat")
        self.approve(draft)
        (self.root / "receipt-output").write_text('{"result":"unconfirmed"}')
        self.run_fleet("send", draft, desk="outbox", rc=1)
        self.assertEqual(self.row(draft)["state"], "delivery-unclear")

        other = self.whosaid(draft, thread="19:other@thread.v2")
        self.list_rows({**other, "to": "Other Chat", "state": "sent", "sent_message": {"mid": "other-message-1"}})
        self.assertTrue(self.row(draft)["whosaidCollision"])
        self.assertEqual(self.row(draft)["state"], "delivery-unclear")
        self.assertEqual(self.row(draft)["chat"], "Approved Chat")
        self.assertIsNone(self.row(draft).get("messageId"))
        self.assertFalse(self.log_has("sync-sent", draft, "other-message-1"))
        self.run_fleet("send", draft, desk="outbox", rc=1)
        self.assertEqual((self.root / "dispatches").read_text().splitlines(), [draft])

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
        self.assertEqual(self.row("duplicate")["chat"], row["to"])

    def test_whosaid_collision_still_syncs_with_sending_off(self):
        self.draft("shared")
        row = self.whosaid("shared")
        config = json.loads(self.config.read_text())
        config["send"]["enabled"] = False
        self.config.write_text(json.dumps(config))
        for upstream, local, sha, extra in (
            ("verified", "verified", "hash1", {}),
            ("staged", "staged", "hash1", {"staged_hash": "hash1", "replied_since_staged": True}),
            ("verified, changed since staged", "stale", "hash2", {"staged_hash": "hash1", "replied_since_staged": True}),
            ("dropped", "dropped", "hash2", {}),
        ):
            with self.subTest(upstream=upstream):
                self.list_rows({**row, **extra, "state": upstream, "content_hash": sha})
                current = json.loads(self.run_fleet("show", "shared", "--json"))
                self.assertEqual((current["state"], current["sha"]), (local, sha))
                self.assertTrue(current["whosaidCollision"])
                if local in ("staged", "stale"):
                    self.assertIn("replied-since-staged", current["flags"])
                if local == "stale":
                    self.assertIn("changed-since-staged", current["flags"])

    def test_new_stray_compose_after_drop_is_flagged_without_empty_sync(self):
        def sync(sha):
            item = {"chat": "inbox", "sha": sha, "line": "Compose " + sha}
            (self.root / "list.json").write_text(json.dumps({"compose": [item]}))
            self.run_fleet("sync")
        sync("one")
        self.run_fleet("drop", "compose:inbox")
        sync("one")
        self.assertEqual(self.row("compose:inbox")["state"], "dropped")
        sync("two")
        self.assertEqual(self.row("compose:inbox")["sha"], "two")
        rows = json.loads(self.run_fleet("ll", "--json", desk="human"))  # whole rows, whoever runs it (#826)
        self.assertEqual(rows[0]["flags"], ["orphan-compose"])
        self.assertEqual(rows[0]["line"], "Compose two")

    def test_hashless_compose_is_flagged_again_after_drop(self):
        item = {"chat": "inbox", "line": "Stray compose text"}
        (self.root / "list.json").write_text(json.dumps({"compose": [item]}))
        self.run_fleet("sync")
        self.run_fleet("drop", "compose:inbox")
        self.assertEqual(self.row("compose:inbox")["state"], "dropped")
        changes = json.loads(self.run_fleet("sync", "--json"))["changes"]
        self.assertEqual(changes, [{"kind": "orphan", "id": "compose:inbox", "what": "inbox"}])
        rows = json.loads(self.run_fleet("ll", "--json", desk="human"))  # whole rows, whoever runs it (#826)
        self.assertEqual([(r["state"], r["flags"]) for r in rows], [("staged", ["orphan-compose"])])
        self.assertEqual(json.loads(self.run_fleet("sync", "--json"))["changes"], [])
        self.assertEqual(self.row("compose:inbox")["state"], "staged")

    def test_stray_compose_is_flagged_again_after_mark_sent(self):
        for sha in (None, "one"):
            with self.subTest(sha=sha):
                chat = "compose" if sha else "no-hash"
                row_id = "compose:" + chat
                compose = {"chat": chat, "line": "Stray compose text"}
                if sha:
                    compose["sha"] = sha
                (self.root / "list.json").write_text(json.dumps({"compose": [compose]}))
                self.run_fleet("sync")
                self.run_fleet("mark-sent", row_id, "--message", "confirmed-1", desk="human")
                self.assertEqual(self.row(row_id)["state"], "sent")
                changes = json.loads(self.run_fleet("sync", "--json"))["changes"]
                self.assertEqual(changes, [{"kind": "orphan", "id": row_id, "what": chat}])
                self.assertEqual(self.row(row_id)["state"], "staged")
                self.assertIsNone(self.row(row_id).get("messageId"))
                self.assertEqual(json.loads(self.run_fleet("sync", "--json"))["changes"], [])

    def test_links_on_card_match_the_fake_send(self):
        for index, text in enumerate(LINK_CASES):
            with self.subTest(text=text):
                body = text + "\n"
                draft = "link-%d" % index
                self.draft(draft, text=body)
                card = self.approve(draft)
                self.run_fleet("send", draft, desk="outbox")
                self.assertEqual(card["maskedCount"], 0, card["text"])
                self.assertEqual(card["text"], text)
                self.assertNotIn("maskNotice", card)
                self.assertNotIn("fullTextCommand", card)
                self.assertEqual((self.root / "last-body").read_bytes(), text.encode("utf-8"))
                self.assertEqual(self.row(draft)["state"], "sent")

    def test_masked_card_names_the_exact_full_body_command_and_records_the_count(self):
        for source in ("fleet", "whosaid"):
            with self.subTest(source=source):
                draft = "full-" + source
                first_secret, second_secret = "f1xture#password", "ghp_fixtureabc123"
                body = "See the exact café text.\r\nPassword: %s\nToken: %s" % (first_secret, second_secret)
                if source == "fleet":
                    body = body.replace("\r\n", "\n")
                    self.draft(draft, text=body)
                else:
                    row = self.whosaid(draft)
                    row["text"] = body
                    (self.root / (draft + ".json")).write_text(json.dumps(row))
                    self.list_rows(row)
                card = self.approve(draft)
                self.assertEqual(card["maskedCount"], 2)
                self.assertIn("2 pieces masked", card["maskNotice"])
                self.assertIn(card["fullTextCommand"], card["maskNotice"])
                command = shlex.split(card["fullTextCommand"])
                self.assertEqual(command, ["fleet", "outbox", "show", draft, "--body", "--version", card["version"]])
                shown = subprocess.check_output([str(FLEET), *command[1:]], env=self.env)
                self.assertEqual(shown, body.encode("utf-8"))
                approval = next(r for r in map(json.loads, self.history.read_text().splitlines()) if r["id"] == draft)
                self.assertEqual(approval["maskedCount"], 2)
                for secret in (first_secret, second_secret):
                    self.assertNotIn(secret, json.dumps(card))
                    self.assertNotIn(secret, self.history.read_text())
                    self.assertNotIn(secret, (self.odir / "log.jsonl").read_text())
                self.run_fleet("show", draft, "--body", "--version", "different-version", rc=1)
                if source == "fleet":
                    self.draft(draft, text="Password: changed#2")
                else:
                    row["text"] = "Password: changed#2"
                    (self.root / (draft + ".json")).write_text(json.dumps(row))
                self.run_fleet(*command[2:], rc=1)

    def test_deeply_nested_turn_journal_line_approves_nothing(self):
        self.draft("nested")
        card = json.loads(self.run_fleet("preview", "nested", desk="decide"))
        words = "send %d" % card["number"]
        turn = json.dumps({"id": "typed", "text": words, "human": True, "at": OUTBOX.iso()}) + "\n"
        journal = self.odir / "decide-turns.jsonl"
        command = ("approve", "nested", "--version", card["version"], "--words", words, "--turn", "typed")
        journal.write_text("[" * 200000 + "]" * 200000 + "\n" + turn)
        self.assertEqual(self.run_fleet(*command, desk="decide", rc=1),
                         "FAIL approve: cannot read the complete human DECIDE turn journal\n")
        self.assertFalse(self.history.exists())
        journal.write_text(turn)  # control: the same turn approves once the damaged line is gone
        self.run_fleet(*command, desk="decide")
        self.assertEqual(len(self.history.read_text().splitlines()), 1)

    def test_full_body_escapes_control_characters_only_on_a_terminal(self):
        draft = "terminal"
        body = "Token: ghp_fixtureabc123\nEsc \x1b[2J NUL \x00 TAB \t BIDI \u202e café"
        self.draft(draft, text=body)
        command = shlex.split(self.approve(draft)["fullTextCommand"])
        argv = [str(FLEET), *command[1:]]
        self.assertEqual(subprocess.check_output(argv, env=self.env, timeout=15), body.encode())
        master, slave = pty.openpty()
        try:
            tty.setraw(slave)
            result = subprocess.run(argv, env=self.env, stdout=slave, stderr=subprocess.PIPE, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(os.read(master, 8192),
                             b"Token: ghp_fixtureabc123\nEsc \\x1b[2J NUL \\x00 TAB \\t BIDI \\u202e caf\xc3\xa9")
        finally:
            os.close(slave)
            os.close(master)

    def test_exact_spent_version_body_remains_available_in_both_formats(self):
        for source, state in (("fleet", "sent"), ("whosaid", "sent"),
                              ("fleet", "delivery-unclear"), ("whosaid", "delivery-unclear")):
            with self.subTest(source=source, state=state):
                self.mode(source)
                draft = state + "-" + source
                text = "Fixture.\nToken: ghp_fixtureabc123"
                page = self.root / "sent-fixture.html"
                page.write_text("fixture")
                if source == "fleet":
                    self.draft(draft, draft, "--attachment", str(page), text=text)
                else:
                    row = self.whosaid(draft)
                    row.update(text=text, pages=[str(page)])
                    row_path = self.root / (draft + ".json")
                    row_path.write_text(json.dumps(row))
                    self.list_rows(row)
                command = shlex.split(self.approve(draft)["fullTextCommand"])
                (self.root / "receipt-output").write_text(
                    '{"sent":true,"mid":"fixture-mid"}' if state == "sent" else '{"result":"unconfirmed"}')
                self.run_fleet("send", draft, desk="outbox", rc=0 if state == "sent" else 1)
                self.assertEqual(self.row(draft)["state"], state)
                page.unlink()
                if source == "whosaid":
                    row.update(state="sent")
                    row_path.write_text(json.dumps(row))
                exact = subprocess.run([str(FLEET), *command[1:]], env=self.env, capture_output=True, timeout=15)
                self.assertEqual((exact.returncode, exact.stdout), (0, (self.root / "last-body").read_bytes()),
                                 exact.stderr)
                self.run_fleet("show", draft, "--body", "--version", "different-version", rc=1)
                if source == "fleet":
                    (self.odir / "bodies" / (draft + ".md")).write_text("changed")
                else:
                    row.update(text="changed")
                    row_path.write_text(json.dumps(row))
                self.assertIn("cannot verify the body", self.run_fleet(*command[2:], rc=1))

    def test_whosaid_can_reopen_its_own_dropped_draft(self):
        row = self.whosaid("reopened")
        config = json.loads(self.config.read_text())
        config["send"]["enabled"] = False
        self.config.write_text(json.dumps(config))
        self.list_rows({**row, "state": "dropped"})
        self.assertEqual(self.row("reopened")["state"], "dropped")
        self.list_rows(row)
        current = self.row("reopened")
        self.assertEqual((current["state"], current["sha"]), ("staged", row["content_hash"]))
        self.assertTrue(self.log_has("sync-staged", "reopened", None))
        self.run_fleet("drop", "reopened")
        self.list_rows(row)
        self.assertEqual(self.row("reopened")["state"], "dropped")

    def test_whosaid_send_requires_staging_before_spend(self):
        row = {**self.whosaid("verified"), "state": "verified"}
        draft = self.root / "verified.json"
        draft.write_text(json.dumps(row))
        self.list_rows(row)
        self.approve("verified")
        before = self.ledger.read_bytes(), self.history.read_bytes()
        reason = self.run_fleet("send", "verified", desk="outbox", rc=1)
        self.assertIn("stage", reason)
        self.assertEqual((self.ledger.read_bytes(), self.history.read_bytes()), before)
        self.assertFalse((self.root / "dispatches").exists())
        row["state"] = "staged"
        draft.write_text(json.dumps(row))
        self.list_rows(row)
        self.run_fleet("send", "verified", desk="outbox")
        self.assertEqual((self.root / "dispatches").read_text(), "verified\n")

    def test_local_preview_under_whosaid_requires_thread(self):
        self.mode("whosaid")
        self.draft("local", thread=False)
        before = self.ledger.read_bytes()
        reason = self.run_fleet("preview", "local", desk="decide", rc=1)
        self.assertIn("thread", reason)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse(self.history.exists())

    def test_environment_cannot_revive_expired_preview_or_approval(self):
        expired = time.time() - 3 * 3600
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expired))
        self.draft("expired-send")
        self.approve("expired-send")
        approvals = [json.loads(line) for line in self.history.read_text().splitlines()]
        self.history.write_text("".join(json.dumps({**row, "at": stamp}) + "\n" for row in approvals))
        self.draft("expired-preview")
        card = json.loads(self.run_fleet("preview", "expired-preview", desk="decide"))
        ledger = json.loads(self.ledger.read_text())
        ledger["expired-preview"]["sendPreview"]["at"] = stamp
        self.ledger.write_text(json.dumps(ledger))
        self.env["FLEET_NOW"] = str(expired + 1)
        with self.subTest(verb="send"):
            self.assertIn("approval expired", self.run_fleet("send", "expired-send", desk="outbox", rc=1))
            self.assertFalse((self.root / "dispatches").exists())
        with self.subTest(verb="approve"):
            self.assertIn("current preview", self.run_fleet("approve", "expired-preview", "--version",
                         card["version"], "--words", "send %s" % card["number"], desk="decide", rc=4))
        del self.env["FLEET_NOW"]

    def test_bad_timeout_does_not_spend(self):
        self.draft("timeout")
        self.approve("timeout")
        before = self.ledger.read_bytes(), self.history.read_bytes()
        for value in ("nonsense", "nan", "inf", "-1", "0", "1e300"):
            with self.subTest(value=value):
                self.env["FLEET_OUTBOX_TIMEOUT"] = value
                reason = self.run_fleet("send", "timeout", desk="outbox", rc=1)
                self.assertIn("FLEET_OUTBOX_TIMEOUT", reason)
                self.assertNotIn("Traceback", reason)
                self.assertEqual((self.ledger.read_bytes(), self.history.read_bytes()), before)
                self.assertFalse((self.root / "dispatches").exists())

    def test_error_shaped_message_ids_leave_delivery_unclear(self):
        outputs = (
            "ERR-500", "timeout_30s", '{"mid":"ERR-500"}', '{"ok":true,"sent":true,"mid":"timeout_30s"}',
            "HTTP-500", "status_500", "denied-403", "unauthorized-401", "not_sent_1", "cancelled-2", "exit-1",
            "timedout-5", "adapter-status-500", '{"error":"refused","mid":"m2"}',
            '{"ok":true,"sent":true,"error":null}', '{"message_id":"HTTP-500"}',
            '{"messageId":"message-1","mid":"denied-403"}',
            "refused-1", "rejected_403", "forbidden-403", "abort-9",
            '{"errorCode":5,"mid":"m1"}', '{"result":{"error":"failed"},"mid":"m1"}',
            '{"details":[{"error_code":5}],"mid":"m1"}',
            '{"errorMessage":"x","mid":"m1"}', '{"status":"failed","mid":"m1"}',
            '{"result":{"sent":false},"mid":"m1"}',
            '{"result":[{"ok":false}],"sent":true,"mid":"m1"}',
            '{"result":{"status":" NOT-SENT "},"mid":"m1"}',
            '{"result":{"messageId":"refused-1"},"mid":"m1"}',
            '{"state":"failed","mid":"m1"}', '{"delivered":false,"mid":"m1"}',
            '{"status":"failed: timeout","mid":"m1"}', '{"status":500,"mid":"m1"}',
            '{"sent":"false","mid":"m1"}', '{"result":"unconfirmed","mid":"m1"}',
            '{"err":null,"mid":"m1"}', '{"exception":"failed","mid":"m1"}',
            '{"failure":{},"mid":"m1"}', '{"statusCode":500,"mid":"m1"}',
            '{"failed":true,"mid":"m1"}', '{"sent":null,"mid":"m1"}',
            '{"status":"queued","mid":"m1"}', '{"ok":true,"sent":true}',
            '{"ok":false,"ok":true,"mid":"m1"}', '{"sent":true,"mid":"m1","mid":"m1"}',
            '{"detail":{"ok":false,"ok":true},"sent":true,"mid":"m1"}',
            'adapter failed\n{"mid":"m1"}', '{"error":"failed"}\nm1',
        )
        for index, output in enumerate(outputs):
            with self.subTest(output=output):
                draft = "bad-id-%s" % index
                self.draft(draft)
                self.approve(draft)
                (self.root / "receipt-output").write_text(output)
                self.run_fleet("send", draft, desk="outbox", rc=1)
                self.assertEqual(self.row(draft)["state"], "delivery-unclear")
                self.assertIsNone(self.row(draft).get("messageId"))
                self.run_fleet("send", draft, desk="outbox", rc=1)
                calls = (self.root / "dispatches").read_text().splitlines()
                self.assertEqual(calls.count(draft), 1)

    def test_error_on_stderr_overrides_a_success_receipt(self):
        draft = "stderr"
        self.draft(draft)
        self.approve(draft)
        (self.root / "receipt-stderr").write_text("delivery failed\n")
        self.run_fleet("send", draft, desk="outbox", rc=1)
        self.assertEqual(self.row(draft)["state"], "delivery-unclear")
        self.run_fleet("send", draft, desk="outbox", rc=1)
        self.assertEqual((self.root / "dispatches").read_text().splitlines(), [draft])

    def test_preview_number_survives_ledger_loss_without_an_approval(self):
        self.draft("first")
        first = json.loads(self.run_fleet("preview", "first", desk="decide"))
        same = json.loads(self.run_fleet("preview", "first", desk="decide"))
        self.assertEqual(same["number"], first["number"])
        # Model a pre-upgrade preview whose number lives only in the ledger.
        sequence = self.odir / "preview-sequence"
        sequence.unlink(missing_ok=True)
        migrated = json.loads(self.run_fleet("preview", "first", desk="decide"))
        self.assertEqual(migrated["number"], first["number"])
        self.ledger.unlink()
        self.draft("second")
        second = json.loads(self.run_fleet("preview", "second", desk="decide"))
        self.assertGreater(second["number"], first["number"])
        self.run_fleet("approve", "second", "--version", second["version"], "--words",
                       "send %s" % first["number"], desk="decide", rc=1)


def flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flat(item)
        else:
            yield item


# seconds per slow test on a laptop (--durations); any test not named counts as 1 s
SLOW = {"test_error_shaped_message_ids_leave_delivery_unclear": 36, "test_native_whosaid_receipts_match_the_approved_draft": 20,
        "test_links_on_card_match_the_fake_send": 13, "test_structured_message_ids_require_explicit_success": 11,
        "test_sync_shared_message_id_keeps_only_confirmed_replacement_sent": 9}


def load_tests(loader, tests, pattern):
    """OUTBOX_REVIEW_PART=I/N runs the I-th of N parts: each test goes to exactly one part (longest first, into the
    lightest part), so the N parts together run every test once, side by side."""
    part = os.environ.get("OUTBOX_REVIEW_PART")
    if not part:
        return tests
    i, n = (int(x) for x in part.split("/"))
    every = list(flat(tests))
    load, bins = [0] * n, [[] for _ in range(n)]
    for t in sorted(every, key=lambda t: (-SLOW.get(t._testMethodName, 1), t.id())):
        k = load.index(min(load))
        bins[k].append(t)
        load[k] += SLOW.get(t._testMethodName, 1)
    mine = sorted(bins[i - 1], key=every.index)
    print("part %s: %d of %d tests" % (part, len(mine), len(every)), file=sys.stderr)
    return unittest.TestSuite(mine)


if __name__ == "__main__":
    unittest.main(verbosity=2)
