"""Issue #353: fleet tick's heads-up for Claude's account dialog (lib/fleet_session_owner.py).

A parked Claude lane whose transcript's last session-owner row names another account than the signed-in one would
stop on Claude's 'This session belongs to another account' dialog when reopened; a live lane whose process runs another
session id than the roster's was carried to a new session by 'Copy to <account> and continue'.
Temp homes only: FLEET_CLAUDE_HOME and FLEET_CLAUDE_JSON point into a mktemp dir.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_session_owner as so  # noqa: E402

ME = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"


class SessionOwner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ownertest-")
        self.home = os.path.join(self.tmp, "claude")
        os.makedirs(os.path.join(self.home, "projects", "p"))
        self.cfg = os.path.join(self.tmp, "claude.json")
        self._saved = {k: os.environ.get(k) for k in ("FLEET_CLAUDE_HOME", "FLEET_CLAUDE_JSON")}
        os.environ["FLEET_CLAUDE_HOME"] = self.home
        os.environ["FLEET_CLAUDE_JSON"] = self.cfg
        self.signed_in(ME)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def signed_in(self, acct):
        with open(self.cfg, "w") as f:
            json.dump({"oauthAccount": {"accountUuid": acct, "emailAddress": "me@example.com"}} if acct else {}, f)

    def transcript(self, sid, *owners):
        with open(os.path.join(self.home, "projects", "p", sid + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "session-owner is only a word here"}}) + "\n")
            for o in owners:
                f.write(json.dumps({"type": "session-owner", "accountUuid": o, "sessionId": sid}) + "\n")

    def test_last_owner_row_wins(self):
        self.transcript("s1", ME, OTHER)
        self.assertEqual(so.session_owner("s1"), OTHER)
        self.transcript("s2", OTHER, ME)
        self.assertEqual(so.session_owner("s2"), ME)
        self.transcript("s3")
        self.assertIsNone(so.session_owner("s3"))
        self.assertIsNone(so.session_owner("missing"))

    def test_pending_lane_gets_its_own_line_others_one_summary(self):
        roster = {}
        for i in range(8):
            sid = "old-%d" % i
            self.transcript(sid, OTHER)
            roster["p%d" % i] = {"cli": "claude", "status": "parked", "session_id": sid}
        self.transcript("mine", OTHER, ME)
        roster["same"] = {"cli": "claude", "status": "parked", "session_id": "mine"}
        roster["cx"] = {"cli": "codex", "status": "parked", "session_id": "old-0"}  # not Claude: never flagged
        lines = so.tick_lines(roster, pending=lambda n: n == "p3")
        own = [ln for ln in lines if ln.startswith("WARN account p3:")]
        self.assertEqual(len(own), 1, lines)
        self.assertIn("fleet auth ask", own[0])
        summary = [ln for ln in lines if ln.startswith("WARN account: ")]
        self.assertEqual(len(summary), 1, lines)
        self.assertIn("7 parked Claude lane(s)", summary[0])
        self.assertIn("(+2 more)", summary[0])
        self.assertNotIn("same", summary[0])
        self.assertNotIn("cx", " ".join(lines))
        self.assertEqual(len(lines), 2, lines)

    def test_no_line_for_a_session_the_kit_gets_past_the_dialog(self):
        """Issue #374."""
        roster = {"p": {"cli": "claude", "status": "parked", "session_id": "old"}}
        with mock.patch.object(so, "signed_in_account", lambda: "acct-b"), \
                mock.patch.object(so, "session_owner", lambda sid: "acct-a"):
            self.assertEqual(len(so.tick_lines(roster, handled=lambda sid: False)), 1)
            self.assertEqual(so.tick_lines(roster, handled=lambda sid: sid == "old"), [])

    def test_no_line_when_signed_in_account_is_unknown(self):
        self.transcript("old", OTHER)
        self.signed_in(None)
        self.assertEqual(so.tick_lines({"p": {"cli": "claude", "status": "parked", "session_id": "old"}}), [])
        os.remove(self.cfg)
        self.assertEqual(so.tick_lines({"p": {"cli": "claude", "status": "parked", "session_id": "old"}}), [])

    def test_live_lane_is_checked_for_a_swapped_session_only(self):
        self.transcript("old", OTHER)
        roster = {"live": {"cli": "claude", "status": "live", "session_id": "old"}}
        self.assertEqual(so.tick_lines(roster, swapped=lambda e: None), [])
        lines = so.tick_lines(roster, swapped=lambda e: "new-id")
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("WARN session changed live:"), lines[0])
        self.assertIn("new-id", lines[0])
        self.assertIn("old", lines[0])

    def test_default_claude_home_reads_the_config_beside_it(self):
        """FLEET_CLAUDE_HOME is plain ~/.claude in every lane: the login is ~/.claude.json, not an old ~/.claude/.claude.json."""
        home = os.path.join(self.tmp, "user")
        os.makedirs(os.path.join(home, ".claude"))
        with open(os.path.join(home, ".claude", ".claude.json"), "w") as f:
            json.dump({"firstStartTime": "2026-01-01T00:00:00Z"}, f)  # no oauthAccount
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": {"accountUuid": ME, "organizationUuid": OTHER}}, f)
        link = os.path.join(self.tmp, "link")
        os.symlink(home, link)
        for moved in (os.path.join(home, ".claude"), os.path.join(home, ".claude") + "/", os.path.join(link, ".claude")):
            with mock.patch.dict(os.environ, {"HOME": home, "FLEET_CLAUDE_HOME": moved}):
                os.environ.pop("FLEET_CLAUDE_JSON")
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
                self.assertEqual(so.signed_in_ids(), (ME, OTHER), moved)

    def test_moved_claude_home_never_reads_the_real_config(self):
        home = os.path.join(self.tmp, "user")
        os.makedirs(home)
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"oauthAccount": {"accountUuid": ME, "organizationUuid": OTHER}}, f)
        with mock.patch.dict(os.environ, {"HOME": home}):
            os.environ.pop("FLEET_CLAUDE_JSON")
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertIsNone(so.signed_in_ids())  # FLEET_CLAUDE_HOME is self.home, which has no config
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home}):
                self.assertEqual(so.signed_in_ids(), (ME, OTHER))  # Claude's own setting wins


if __name__ == "__main__":
    unittest.main()
