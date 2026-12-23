#!/usr/bin/env python3
"""Issue #777: `fleet outbox ll --json` from a lane prints a redacted, read-only view of each draft.

A lane gets an allowlist per draft (full id, state, app, recipient chat, topic, owner, created/updated/staged/sent and return times,
message id, age, flags, mine) and the text (`line`, `text`) only of drafts it owns. Ownership is read from the roster
lane above the caller (test/fleet_as.py), never from FLEET_NAME. The lane view writes nothing under the outbox dir. The
human's own shell keeps today's full rows. No tmux: every caller runs under a detached fleet_as.py parent.
OUTBOX_TEST_FLEET: run against an older tree for a red run.
"""
import hashlib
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

ALLOWED = {"id", "state", "app", "chat", "topic", "owner", "createdAt", "updatedAt", "stagedAt", "sentAt", "messageId",
           "age", "flags", "mine", "line", "text", "rec", "snoozedUntil", "held"}  # rec: #952, return time: #1054, true or false: #1041
SECRET = ("sendPreview", "sendSnapshot", "approval", "attachments", "threadId", "sendRevision", "verifiedSha", "stagedSha")
LONG_ID = "ll-lane-view-a-draft-id-longer-than-twenty-two-characters"


def tree(path):
    out = {}
    for p in sorted(Path(path).rglob("*")):
        st = p.lstat()
        out[str(p.relative_to(path))] = (st.st_mode, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
    return out


class LaneView(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ll-lane-view-")
        t = Path(cls.tmp.name)
        cls.env = {k: v for k, v in os.environ.items() if k not in LANE_ENV and k not in ("TMUX", "TMUX_PANE")}
        cls.env.update(FLEET_STATE=str(t / "state"), FLEET_CONFIG_DIR=str(t / "config"), FLEET_SIDE_WATCH_SPAWN="0",
                       FLEET_TMUX_SOCKET="ll-lane-view-%d" % os.getpid())
        for k in ("FLEET_OUTBOX_CONFIG", "FLEET_ROLES_FILE", "FLEET_BIN"):
            cls.env.pop(k, None)
        (t / "state").mkdir()
        (t / "config").mkdir()
        att = t / "page.html"
        att.write_text("<p>page</p>")
        cls.ids = {"mine": LONG_ID, "other": "ll-lane-view-other"}
        for key, owner in (("mine", "LLW1"), ("other", "LLW2")):
            body = t / (key + ".md")
            body.write_text("%s first line of text\nsecond line of %s\n" % (key, key))
            cls.fleet("outbox", "add", cls.ids[key], "--app", "teams", "--chat", "chat-" + key, "--topic", "t-" + key,
                      "--thread", "thread-" + key, "--attachment", str(att), "--text-file", str(body), "--from", owner)
        # the fields a send leaves on a row, which a lane must never see
        led = t / "state" / "outbox" / "ledger.json"
        d = json.loads(led.read_text())
        for m in d.values():
            m.update(state="staged", stagedAt="2026-01-02T03:04:05Z", stagedSha=m["sha"], sendPreview={"version": "v-1", "number": 4},
                     sendSnapshot="send-snap", approval="ap-1", sendRevision=3)
        d[cls.ids["other"]].update(state="sent", sentAt="2026-01-02T04:00:00Z", messageId="mid-9")
        led.write_text(json.dumps(d))
        cls.state = t / "state"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def fleet(cls, *argv, mode=None, env=None):
        cmd = [FLEET, *argv] if mode is None else [sys.executable, AS, mode, "--", FLEET, *argv]
        p = subprocess.run(cmd, env=dict(cls.env, **(env or {})), capture_output=True, text=True, timeout=60)
        if p.returncode:
            raise AssertionError("%s exited %d: %s%s" % (" ".join(argv), p.returncode, p.stdout, p.stderr))
        return p.stdout

    def ll(self, mode, env=None):
        return {m["id"]: m for m in json.loads(self.fleet("outbox", "ll", "--all", "--json", mode=mode, env=env))}

    def test_control_human_gets_full_rows(self):
        rows = self.ll("human")
        self.assertEqual(rows[LONG_ID].get("approval"), "ap-1")
        self.assertIn("sendPreview", rows[LONG_ID])

    def test_lane_sees_every_draft_through_the_allowlist(self):
        rows = self.ll("lane:worker:LLW1")
        self.assertEqual(set(rows), set(self.ids.values()))
        for m in rows.values():
            self.assertLessEqual(set(m), ALLOWED, m)
            for k in SECRET:
                self.assertNotIn(k, m)
        mine, other = rows[LONG_ID], rows[self.ids["other"]]
        self.assertEqual((mine["chat"], mine["state"], mine["owner"], mine["stagedAt"], mine["app"], mine["topic"]),
                         ("chat-mine", "staged", "LLW1", "2026-01-02T03:04:05Z", "teams", "t-mine"))
        self.assertEqual((other["state"], other["owner"], other["sentAt"], other["messageId"]),
                         ("sent", "LLW2", "2026-01-02T04:00:00Z", "mid-9"))
        self.assertNotIn("attachments", json.dumps(rows))

    def test_lane_gets_only_its_own_text(self):
        rows = self.ll("lane:worker:LLW1")
        mine, other = rows[LONG_ID], rows[self.ids["other"]]
        self.assertTrue(mine["mine"])
        self.assertEqual(mine["line"], "mine first line of text")
        self.assertEqual(mine["text"], "mine first line of text\nsecond line of mine")
        self.assertFalse(other["mine"])
        self.assertEqual((other["line"], other["text"]), ("", None))
        self.assertNotIn("other first line", json.dumps(rows))

    def test_forged_fleet_name_unlocks_nothing(self):
        rows = self.ll("lane:worker:LLW1", env={"FLEET_NAME": "LLW2"})
        self.assertFalse(rows[self.ids["other"]]["mine"])
        self.assertNotIn("other first line", json.dumps(rows))

    def test_env_only_lane_is_redacted_too(self):
        rows = self.ll("env:worker", env={"FLEET_NAME": "LLW1"})
        self.assertTrue(all(not m["mine"] and m["text"] is None for m in rows.values()))
        self.assertNotIn("approval", json.dumps(rows))

    def test_lane_view_writes_nothing(self):
        lock = self.state / "outbox" / ".lock"
        lock.unlink(missing_ok=True)  # the full view takes the lock and so would make it again
        before = tree(self.state / "outbox")
        self.ll("lane:worker:LLW1")
        self.assertEqual(tree(self.state / "outbox"), before)

    def test_unsent_only_without_all(self):
        rows = json.loads(self.fleet("outbox", "ll", "--json", mode="lane:worker:LLW1"))
        self.assertEqual([m["id"] for m in rows], [LONG_ID])


if __name__ == "__main__":
    unittest.main(verbosity=2)
