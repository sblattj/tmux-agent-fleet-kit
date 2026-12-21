#!/usr/bin/env python3
"""Issue #952: `fleet outbox ll` gives every draft a one-line rec, in the table (a REC column) and in --json (`rec`).

The rec comes from the same facts as `fleet outbox status` (card number, approval, delivery unclear) and the ll flags
(dup-chat, changed-since-staged), plus the draft's own state. It is text only: the send is still the human's typed
`send N` in DECIDE, so the rec names DECIDE and never asks for a word in OUTBOX's pane (#590). The lane view carries the
rec too (it names no recipient and no text). No tmux: every caller runs under a detached fleet_as.py parent.
OUTBOX_TEST_FLEET: run against an older tree for a red run.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
FLEET = os.environ.get("OUTBOX_TEST_FLEET") or str(HERE.parent / "bin" / "fleet")
AS = str(HERE / "fleet_as.py")
sys.path.insert(0, str(HERE))
from lane_env import LANE_ENV  # noqa: E402

# what a send card keeps of the chat it read (#890); approve refuses a send card without one
READ = {"source": "command", "chat": "thread-llrec-ready", "since": 1767225600, "asOf": "2026-01-02T04:00:00Z",
        "at": "2026-01-02T04:00:00Z", "ids": [["m1", "h1", 1767323000, False]], "all": [1, "h"]}

# id: (chat, ledger fields set after add, the rec it should get)
DRAFTS = {
    "llrec-drafted": ("chat-a", {}, "hold: not verified yet"),
    "llrec-ready": ("chat-b", {"state": "verified", "sendPreview": {"version": "v-1", "number": 7, "way": "send",
                                                                    "replies": READ}},
                    "ready: the human's send 7 in DECIDE"),
    "llrec-unread": ("chat-h", {"state": "verified", "sendPreview": {"version": "v-2", "number": 8, "way": "send"}},
                     "hold: chat not read; needs a new card"),
    "llrec-nocard": ("chat-c", {"state": "verified"}, "hold: waits on DECIDE's card number"),
    "llrec-stale": ("chat-d", {"state": "stale"}, "hold: stale; its owner re-checks it"),
    "llrec-unclear": ("chat-e", {"state": "delivery-unclear"},
                      "hold: delivery unclear; check the chat, then sent N or not sent N in DECIDE"),
    "llrec-restage": ("chat-f", {"state": "staged", "stagedSha": "0" * 64}, "hold: changed since staged; stage it again"),
    "llrec-sent": ("chat-g", {"state": "sent", "sentAt": "2026-01-02T04:00:00Z"}, "none: sent"),
}


# what the two send-way drafts get when sending is off on the machine (no outbox.json): the card is a copy
COPY = {"llrec-ready": "copy: the human pastes it, then sent 7 in DECIDE",
        "llrec-unread": "copy: the human pastes it, then sent 8 in DECIDE", "llrec-nocard": "copy: waits on DECIDE's card"}


class LlRec(unittest.TestCase):
    SEND = True  # an outbox.json that turns sending on, so a numbered verified draft is ready for its send N

    @classmethod
    def want(cls, mid):
        return DRAFTS[mid][2] if cls.SEND else COPY.get(mid, DRAFTS[mid][2])

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ll-rec-")
        t = Path(cls.tmp.name)
        cls.env = {k: v for k, v in os.environ.items() if k not in LANE_ENV and k not in ("TMUX", "TMUX_PANE")}
        cls.env.update(FLEET_STATE=str(t / "state"), FLEET_CONFIG_DIR=str(t / "config"), FLEET_SIDE_WATCH_SPAWN="0",
                       FLEET_TMUX_SOCKET="ll-rec-%d" % os.getpid())
        for k in ("FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "FLEET_BIN"):
            cls.env.pop(k, None)
        (t / "state").mkdir()
        (t / "config").mkdir()
        if cls.SEND:
            (t / "config" / "outbox.json").write_text(json.dumps({"switches": {"teams": True}, "replies": {"teams": {
                "command": [sys.executable, str(HERE / "outbox_reader.py"), "{thread}"]}}, "send": {
                "enabled": True, "snapshot": True, "command": [str(t / "no-such-send"), "{id}", "{approval_file}"]}}))
        for mid, (chat, _, _) in DRAFTS.items():
            body = t / (mid + ".md")
            body.write_text("text of %s\n" % mid)
            cls.fleet("outbox", "add", mid, "--app", "teams", "--thread", "thread-" + mid, "--chat", chat, "--topic", "llrec topic", "--text-file", str(body),
                      "--from", "LLR1")
        led = t / "state" / "outbox" / "ledger.json"
        d = json.loads(led.read_text())
        for mid, (_, fields, _) in DRAFTS.items():
            d[mid].update(fields)
        led.write_text(json.dumps(d))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def fleet(cls, *argv, mode=None):
        cmd = [FLEET, *argv] if mode is None else [sys.executable, AS, mode, "--", FLEET, *argv]
        p = subprocess.run(cmd, env=cls.env, capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise AssertionError("%s exited %d: %s%s" % (" ".join(argv), p.returncode, p.stdout, p.stderr))
        return p.stdout

    def ll_json(self, mode):
        return {m["id"]: m for m in json.loads(self.fleet("outbox", "ll", "--all", "--json", mode=mode))}

    def test_control_every_draft_is_listed(self):
        # passes on the old tree too: the fixture is sound, so a red run fails only on the missing rec
        self.assertEqual(set(self.ll_json("human")), set(DRAFTS))

    def test_json_rec_per_draft(self):
        rows = self.ll_json("human")
        for mid in DRAFTS:
            with self.subTest(mid=mid):
                self.assertEqual(rows[mid].get("rec"), self.want(mid))

    def test_lane_view_carries_the_rec(self):
        rows = self.ll_json("lane:worker:LLR2")
        for mid in DRAFTS:
            with self.subTest(mid=mid):
                self.assertEqual(rows[mid].get("rec"), self.want(mid))
                self.assertEqual(rows[mid]["line"], "")

    def test_table_has_a_rec_column(self):
        out = self.fleet("outbox", "ll", "--all", mode="human")
        lines = out.splitlines()
        self.assertIn("REC", lines[0].split())
        for mid in DRAFTS:
            with self.subTest(mid=mid):
                row = [x for x in lines if x.startswith(mid + " ")]
                self.assertEqual(len(row), 1, out)
                self.assertIn(self.want(mid)[:30], row[0])

    def test_rec_agrees_with_outbox_status(self):
        # the rec is derived from the status entry, so status must say the same about the send-way drafts
        entries = {e["id"]: e for e in json.loads(self.fleet("outbox", "status", "--json", mode="human"))["drafts"]}
        self.assertEqual(entries["llrec-ready"]["state"], "waiting" if self.SEND else "copy")
        self.assertEqual(entries["llrec-ready"]["number"], 7)
        self.assertEqual(entries["llrec-unclear"]["state"], "unclear")

    def test_rec_never_asks_for_a_word_in_this_pane(self):
        # issue #590: ll prints in OUTBOX's pane; a send word is only ever named with DECIDE
        for m in self.ll_json("human").values():
            rec = m.get("rec") or ""
            self.assertNotIn("$", rec)
            if "send " in rec or "sent " in rec:
                self.assertIn("in DECIDE", rec)


class LlRecCopy(LlRec):
    SEND = False


if __name__ == "__main__":
    unittest.main(verbosity=2)
