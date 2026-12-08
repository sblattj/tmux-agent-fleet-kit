#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: a rollback brings a kept desk back on its own session, or says that it didn't.

The scratch fleet is in migration_desks_base.py."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import RestartCase  # noqa: E402


class Session(RestartCase):
    desks = "route,decide"
    OTHER = "00000000-0000-4000-8000-000000000000"

    def put(self, desk, session):
        rows = self.roster()
        rows[desk]["session_id"] = session
        (self.state / "roster.json").write_text(json.dumps(rows))

    def test_a_kept_desk_on_another_session(self):
        before = self.sessions()
        self.assertEqual(self.run_it(hook='at("desks restart DECIDE", die, after=True)')[0], 9)
        self.put("DECIDE", self.OTHER)
        panes = self.panes_of()
        self.refused("DECIDE is on another session than its own, " + before["DECIDE"], "rollback")
        self.assertEqual((self.phase(), self.panes_of()), ("applying", panes))
        self.damaged_off_file_refuses("rollback")
        self.assertEqual(self.fleet("stop", "DECIDE")[0], 0)  # what the refusal says, in two steps
        self.refused("DECIDE is on another session than its own, " + before["DECIDE"], "rollback")
        self.assertEqual((self.phase(), self.live("DECIDE")), ("applying", False))
        self.put("DECIDE", before["DECIDE"])
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions(), self.live("DECIDE")), ("rolled-back", before, True))

    def test_a_restart_that_fails_with_an_open_pane(self):
        before = self.sessions()
        self.ok()
        self.damaged_off_file_refuses("rollback")
        self.assertEqual(self.fleet("stop", "DECIDE")[0], 0)
        self.refused("DECIDE has a pane again, but its restart failed: FAIL no proof", "rollback", hook="""
real = core.Ctx.run
def run(self, argv, timeout, **more):
    result = real(self, argv, timeout, **more)
    return (1, "", "FAIL no proof") if "restart DECIDE" in " ".join(map(str, argv)) else result
core.Ctx.run = run""")
        self.assertEqual(self.phase(), "rolling-back")
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions(), self.live("DECIDE")), ("rolled-back", before, True))

    def test_a_transcript_that_is_gone(self):
        """The desk can't come back on its session. The command in the refusal starts it on a new one, and that will do."""
        before = self.sessions()
        self.ok()
        self.assertEqual(self.fleet("stop", "DECIDE")[0], 0)
        (self.tmp / "claude/projects/slug" / (before["DECIDE"] + ".jsonl")).unlink()
        self.refused("DECIDE is down and did not come back: .*fleet desks up --only DECIDE --resume", "rollback")
        code, out = self.fleet("desks", "up", "--only", "DECIDE", "--resume", "--no-proof", "--dir", self.tmp / "work")
        self.assertEqual(code, 0, out)
        self.ok("rollback")
        self.assertEqual((self.phase(), self.live("DECIDE")), ("rolled-back", True))
        self.assertNotEqual(self.sessions()["DECIDE"], before["DECIDE"])

    def test_a_new_session_after_the_update(self):
        """The human's choice: the rollback leaves the desk on it."""
        self.ok()
        self.put("DECIDE", self.OTHER)
        self.ok("rollback")
        self.assertEqual((self.phase(), self.sessions()["DECIDE"], self.live("DECIDE")), ("rolled-back", self.OTHER, True))


class KeptInbox(RestartCase):
    desks = "route,decide,inbox"

    def inbox_panes(self):
        out = self.sh("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_id} #{pane_start_command}")[1]
        return [ln.split()[0] for ln in out.splitlines() if "launch/INBOX.sh" in ln]

    def wrong_row(self):
        """As after a restart that was killed when the pane was open and the row not written yet."""
        rows = self.roster()
        rows["INBOX"]["pane"] = "%999"
        (self.state / "roster.json").write_text(json.dumps(rows))

    def test_it_never_runs_twice(self):
        Path(self.env.get("FLEET_ROLES_FILE") or self.tmp / "config/roles.toml").write_text('desks = ["ROUTE", "DECIDE"]\n')  # so only its restart looks at INBOX
        before = self.sessions(), self.roster()["INBOX"]["session_id"]
        self.assertEqual(self.run_it(hook='at("desks restart INBOX", die, after=True)')[0], 9)
        self.wrong_row()
        [pane] = self.inbox_panes()
        text = f"INBOX runs, but not in the pane its roster row names; close pane {pane}, then run the "
        self.refused(text + "update again")
        self.assertEqual((self.inbox_panes(), self.phase()), ([pane], "applying"))
        self.refused(text + "rollback again", "rollback")
        self.assertEqual((self.inbox_panes(), self.phase()), ([pane], "applying"))
        self.assertEqual(self.sh("tmux", "-L", self.sock, "kill-pane", "-t", pane)[0], 0)  # what the refusal says
        self.ok("rollback")
        self.assertEqual((self.phase(), self.inbox_panes()), ("rolled-back", [self.roster()["INBOX"]["pane"]]))
        self.assertEqual((self.sessions(), self.roster()["INBOX"]["session_id"]), before)

    def test_a_wrong_row_after_the_update(self):
        self.ok()
        self.wrong_row()
        panes = self.inbox_panes()
        self.refused("INBOX runs, but not in the pane its roster row names", "rollback")
        self.assertEqual((self.inbox_panes(), len(panes), self.phase()), (panes, 1, "complete"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
