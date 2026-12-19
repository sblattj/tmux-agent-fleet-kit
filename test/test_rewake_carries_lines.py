#!/usr/bin/env python3
"""Issue #971 (part of #920): a Claude desk's inbox doorbell (`fleet_mesh.py rewake`) carries the unread lines in its
wake text, so one request handles them instead of a first request that only calls peer_inbox.

Pins in lib/fleet_mesh.py:
- the wake text holds every unread line as peer_inbox prints it and says not to call peer_inbox for them;
- the read cursor moves only once the session's transcript shows the carried wake (two-step), so a lost wake never
  loses lines; a wake lost twice falls back to the plain pointer;
- all or nothing: over FLEET_REWAKE_CARRY_MAX characters (or 0) the plain pointer, cursor untouched;
- payment card numbers and secret-looking spans are masked in the wake and kept in the inbox file;
- the carried text never goes into fleet.log.
Each positive check has a control. No tmux, no Claude.
"""
import datetime
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")

spec = importlib.util.spec_from_file_location("fleet_mesh", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)

CARD = "4111 1111 1111 1111"  # Luhn-valid test number
NOT_CARD = "1234 5678 9012 3456"  # 16 digits, fails the Luhn check
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"


def ts(ago=0):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Carry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rewake-carry-")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(os.path.join(self.state, "inbox"))
        env = {"FLEET_STATE": self.state, "FLEET_WAKE_SPAWN": "0", "FLEET_REWAKE_POLL": "0.05",
               "FLEET_REWAKE_MAX": "0.3", "FLEET_NATIVE_GRACE": "120", "FLEET_ROUTE": "ROUTE",
               "FLEET_TMUX_SOCKET": "rewake-carry-none-%d" % os.getpid(), "CLAUDECODE": "",
               "CLAUDE_CODE_ENTRYPOINT": "cli"}
        self._saved = {k: os.environ.get(k) for k in list(env) + ["FLEET_REWAKE_CARRY_MAX", "FLEET_NAME"]}
        os.environ.update(env)
        os.environ.pop("FLEET_REWAKE_CARRY_MAX", None)
        os.environ.pop("FLEET_NAME", None)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"CARRYDESK": {"name": "CARRYDESK", "cli": "claude", "role": "decide", "status": "live"}}, f)
        self.n = 0
        self.transcript = os.path.join(self.tmp, "session.jsonl")

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, frm, text, **extra):
        self.n += 1
        rec = {"id": "c%d" % self.n, "at": ts(), "from": frm, "to": "CARRYDESK", "text": text}
        rec.update(extra)
        with open(os.path.join(self.state, "inbox", "CARRYDESK.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")

    def saw(self, text):
        """What Claude Code writes when the wake reaches the model: the hook text inside a user message."""
        with open(self.transcript, "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")

    def hook(self, **payload):
        payload.setdefault("transcript_path", self.transcript)
        return mesh.rewake("CARRYDESK", payload)

    def test_the_wake_carries_every_unread_line_and_says_not_to_read_again(self):
        self.put("ROUTE", "For LEARN: lesson one")
        self.put("lane-a", "[decision Q9 from lane-a] pick a or b")
        code, text = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("For LEARN: lesson one", text)
        self.assertIn("] from lane-a: [decision Q9 from lane-a] pick a or b", text)  # peer_inbox's own line form
        self.assertIn("do not call peer_inbox", text)
        self.assertIn("peer messages", text)  # framed as data, not the human's words
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 0, "control: nothing is read until the wake is seen")
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("[carry-"), "the proof token ends the wake")
        self.assertIn("has 2 unread inbox message(s), latest from lane-a", text)

    def test_a_cut_wake_or_no_transcript_is_a_miss_not_a_read(self):
        self.put("ROUTE", "FYI cut")
        _code, text = self.hook()
        self.saw(text.rsplit("\n", 1)[0])  # Claude Code cut the end off: the lines may be gone, so is the token
        self.hook()
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 0)
        _code, text = mesh.rewake("CARRYDESK", {})  # no transcript_path at all: no proof either
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 0)

    def test_a_damaged_carry_record_never_stops_the_doorbell(self):
        os.makedirs(os.path.join(self.state, "wake"), exist_ok=True)
        with open(os.path.join(self.state, "wake", "CARRYDESK.carry"), "w") as f:
            f.write('{"token": "carry-x", "upto": "lots", "from": "?"}\n')
        self.put("ROUTE", "FYI after damage")
        code, text = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("FYI after damage", text)

    def test_a_carry_that_fails_still_wakes_with_the_pointer(self):
        real = mesh.mask_for_wake
        mesh.mask_for_wake = lambda t: 1 / 0
        try:
            self.put("ROUTE", "FYI masker down")
            code, text = self.hook()
        finally:
            mesh.mask_for_wake = real
        self.assertEqual(code, 2)
        self.assertIn("Run peer_inbox", text)
        self.assertNotIn("FYI masker down", text)

    def test_the_cursor_moves_once_the_transcript_shows_the_wake(self):
        self.put("ROUTE", "FYI one")
        self.put("ROUTE", "FYI two")
        _code, text = self.hook()
        self.saw(text)
        self.put("lane-b", "FYI three, after the carry")
        code, text2 = self.hook()  # the Stop hook at the end of the woken turn
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 2)  # past the two carried lines, not the new one
        self.assertEqual(code, 2)
        self.assertIn("FYI three", text2)
        self.assertNotIn("FYI one", text2, "a carried line is never carried twice once seen")

    def test_peer_inbox_after_a_seen_carry_has_nothing(self):
        self.put("ROUTE", "FYI only")
        _code, text = self.hook()
        self.saw(text)
        self.assertEqual(self.hook()[0], 2)  # settles the carry, then the quiet re-arm
        self.assertEqual(mesh.t_peer_inbox({"name": "CARRYDESK"}), "no unread messages")

    def test_a_lost_wake_keeps_the_lines_and_carries_them_again_then_falls_back(self):
        self.put("ROUTE", "FYI lost")
        _code, text = self.hook()  # never written to the transcript: the wake was lost
        open(self.transcript, "w").close()
        code, text = self.hook()
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 0)
        self.assertEqual(code, 2)
        self.assertIn("FYI lost", text)  # rung again with the same line
        code, text = self.hook()  # lost a second time: the plain pointer, peer_inbox reads them
        self.assertEqual(code, 2)
        self.assertIn("Run peer_inbox", text)
        self.assertNotIn("FYI lost", text)
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 0)
        self.assertIn("FYI lost", mesh.t_peer_inbox({"name": "CARRYDESK"}))

    def test_over_the_bound_is_the_plain_pointer_and_moves_nothing(self):
        os.environ["FLEET_REWAKE_CARRY_MAX"] = "200"
        self.put("ROUTE", "x" * 300)
        code, text = self.hook()
        self.assertEqual(code, 2)
        self.assertIn("Run peer_inbox", text)
        self.assertNotIn("x" * 300, text)
        self.saw(text)
        self.hook()
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 0)
        os.environ["FLEET_REWAKE_CARRY_MAX"] = "4000"  # control: under the bound it is carried
        self.put("ROUTE", "short one")
        self.assertIn("short one", self.hook()[1])

    def test_carry_off_is_the_old_pointer(self):
        os.environ["FLEET_REWAKE_CARRY_MAX"] = "0"
        self.put("ROUTE", "FYI off")
        code, text = self.hook()
        self.assertIn("Run peer_inbox and handle them", text)
        self.assertNotIn("FYI off", text)

    def test_card_numbers_and_secrets_are_masked_in_the_wake_only(self):
        self.put("lane-c", "card %s and token %s and order %s" % (CARD, TOKEN, NOT_CARD))
        _code, text = self.hook()
        self.assertNotIn(CARD, text)
        self.assertNotIn(TOKEN, text)
        self.assertIn("(card number masked)", text)
        self.assertIn("(secret masked)", text)
        self.assertIn(NOT_CARD, text, "control: a number that fails the Luhn check stays")
        self.assertIn("card ", text)  # the span is masked, not the whole line
        with open(os.path.join(self.state, "inbox", "CARRYDESK.jsonl")) as f:
            raw = f.read()
        self.assertIn(CARD, raw)  # the inbox keeps the original for peer_inbox all=true

    def test_the_log_never_holds_the_carried_text(self):
        self.put("ROUTE", "FYI private words")
        self.hook()
        with open(os.path.join(self.state, "log", "fleet.log")) as f:
            log = f.read()
        self.assertIn("carried 1", log)
        self.assertNotIn("private words", log)
        self.assertNotIn("carry-", log)  # log() also writes to stderr, ahead of the wake: no token there

    def test_through_the_cli_with_the_hook_payload(self):
        self.put("ROUTE", "FYI cli")
        p = subprocess.run([sys.executable, MESH, "rewake", "CARRYDESK"], capture_output=True, text=True,
                           input=json.dumps({"transcript_path": self.transcript}), env=dict(os.environ), timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("FYI cli", p.stderr)
        self.saw(p.stderr)
        p = subprocess.run([sys.executable, MESH, "rewake", "CARRYDESK"], capture_output=True, text=True,
                           input=json.dumps({"transcript_path": self.transcript}), env=dict(os.environ), timeout=30)
        self.assertEqual(mesh.read_cursor("CARRYDESK"), 1)
        self.assertIn("re-arm", p.stderr)


if __name__ == "__main__":
    unittest.main()
