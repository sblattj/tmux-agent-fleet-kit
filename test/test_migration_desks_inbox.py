#!/usr/bin/env python3
"""Part of #505: the desks in the move to 1.0: INBOX starts once and is told once.

The scratch fleet is in migration_desks_base.py."""
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from migration_desks_base import Case  # noqa: E402


class Inbox(Case):
    modules = "fleet_migration_save fleet_migration_desks:late_units fleet_migration_readback"
    desks = "route,decide,watch"

    def setUp(self):
        super().setUp()
        self.save({"desk": "WATCH", "id": "w1", "kind": "task", "source": "session", "what": "a feed", "next": "read it",
                   "to": "INBOX"})

    def told(self, desk):
        path = self.state / f"inbox/{desk}.jsonl"
        rows = map(json.loads, path.read_text().splitlines()) if path.exists() else ()
        return [row["id"] for row in rows if row["id"].startswith("saved-work-")]

    def inbox_starts(self):
        return [ln for ln in (self.tmp / "starts").read_text().splitlines() if ln.startswith("INBOX ")]

    def roles(self, text):
        Path(self.env.get("FLEET_ROLES_FILE") or self.tmp / "config/roles.toml").write_text(text)

    def test_started_once_and_told_once_and_gone_after_the_rollback(self):
        polled, accepted = self.tmp / "polled", self.state / "inbox-poll/accepted.json"
        (self.tmp / "config/inbox.toml").write_text(f'[sources.mail]\ncmd = ["/usr/bin/touch", "{polled}"]\nkind = "mail"\n')
        config = self.config()
        self.ok("dry_run")
        self.assertEqual(self.inbox_starts(), [])
        self.assertEqual(self.run_it(hook='at("desks up --only INBOX", die, after=True)')[0], 9)
        self.assertEqual((self.live("INBOX"), self.told("INBOX")), (True, []))
        self.ok()
        self.assertEqual((self.phase(), self.live("INBOX"), self.schedule_runs()), ("complete", True, True))
        self.assertEqual((len(self.inbox_starts()), len(self.told("INBOX")), self.told("DECIDE")), (1, 1, []))
        # no source turned on, accepted or read, and no draft
        self.assertEqual((self.config(), accepted.exists(), polled.exists()), (config, False, False))
        self.assertFalse((self.state / "outbox/ledger.json").exists())
        # work that begins after the rollback's first check
        self.refused("INBOX has open work, then run the rollback again", "rollback", hook="""
import fleet_migration_desks as desks
at("_idle INBOX", lambda: setattr(desks, "running_work", lambda *_: "INBOX has open work"))""")
        self.assertTrue(self.live("INBOX"))
        self.ok("rollback")
        self.assertEqual((sorted(self.roster()), len(self.told("INBOX"))), (["DECIDE", "ROUTE", "WATCH"], 1))
        self.assertEqual((len(self.panes()), self.live("WATCH"), self.schedule_runs()), (3 + self.status_panes(), True, False))
        out = self.fleet("inbox", "poll")  # the control: a poll leaves both marks
        self.assertEqual((accepted.exists(), polled.exists()), (True, True), out)

    def config(self):
        return {str(p): p.read_bytes() for p in (self.tmp / "config").rglob("*") if p.is_file()}

    def status_panes(self):
        return self.sh("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{@fleet-watch-status}")[1].split().count("1")

    def test_not_started_when_left_out(self):
        self.roles('[cli]\ndesks = "codex"\n')
        self.refused("desk INBOX runs on codex", "dry_run")
        self.roles('desks = ["ROUTE", "DECIDE"]\n')
        self.ok()
        self.assertEqual((self.inbox_starts(), "INBOX" in self.roster(), self.told("INBOX")), ([], False, []))
        self.assertEqual(len(self.told("DECIDE")), 1)

    def test_not_started_when_turned_off(self):
        self.roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        (self.state / "desks-off.json").write_text('{"INBOX": {"since": "2026-12-01T00:00:00Z", "by": "human"}}')
        self.ok()
        self.assertEqual((self.inbox_starts(), self.told("INBOX"), self.phase()), ([], [], "complete"))
        self.assertEqual(len(self.told("DECIDE")), 1)

    def at_the_pane(self, then):
        """The environment with a tmux that does THEN right after it opened INBOX's pane, before the roster row is written."""
        shim = self.tmp / "shim/tmux"
        shim.parent.mkdir(exist_ok=True)
        shim.write_text(f"""#!/bin/bash
{shlex.quote(shutil.which("tmux", path=self.env["PATH"]))} "$@"; rc=$?
case " $* " in *" new-window "*launch/INBOX.sh*|*" split-window "*launch/INBOX.sh*) {then} ;; esac
exit $rc
""")
        shim.chmod(0o755)
        return {"PATH": f"{shim.parent}:{self.env['PATH']}"}

    def killed_launch(self):
        return self.at_the_pane("kill -9 -- \"-$(ps -o pgid= -p $$ | tr -d ' ')\"")

    def inbox_panes(self):
        out = self.sh("tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_id} #{pane_start_command}")[1]
        return [ln.split()[0] for ln in out.splitlines() if "launch/INBOX.sh" in ln]

    def one_inbox(self):
        self.assertEqual((self.phase(), self.inbox_panes()), ("complete", [self.roster().get("INBOX", {}).get("pane")]))
        self.assertEqual((len(self.told("INBOX")), self.told("DECIDE")), (1, []))

    def test_launch_killed_between_the_pane_and_its_row(self):
        self.refused("INBOX did not start", **self.killed_launch())
        first = self.inbox_panes()
        self.assertEqual((len(first), "INBOX" in self.roster(), self.told("INBOX")), (1, False, []))
        # killed again, after that pane got a row and before it was closed
        self.assertEqual(self.run_it(hook='at("stop INBOX", die)')[0], 9)
        self.assertEqual((self.inbox_panes(), self.live("INBOX")), (first, True))
        self.ok()
        self.one_inbox()
        self.assertNotEqual(self.inbox_panes(), first)
        self.assertTrue(self.roster()["INBOX"]["session_id"])

    def test_rollback_after_a_launch_killed_before_the_row(self):
        self.refused("INBOX did not start", **self.killed_launch())
        self.assertEqual(len(self.inbox_panes()), 1)
        self.refused("INBOX was started with FLEET_TMUX_SOCKET=", "rollback", FLEET_TMUX_SOCKET=self.sock + "-other")
        self.assertEqual(len(self.inbox_panes()), 1)
        self.ok("rollback")
        self.assertEqual((self.inbox_panes(), sorted(self.roster())), ([], ["DECIDE", "ROUTE", "WATCH"]))

    def test_update_killed_while_the_launch_goes_on(self):
        pid = self.tmp / "update.pid"
        code, _ = self.run_it(hook=f"Path({str(pid)!r}).write_text(str(os.getpid()))",
                              **self.at_the_pane(f"kill -9 $(cat {pid}); sleep 8"))
        self.assertEqual((code, len(self.inbox_panes()), "INBOX" in self.roster()), (-9, 1, False))
        self.ok()
        self.one_inbox()
        self.assertEqual(len(self.inbox_starts()), 1)

    def test_rollback_waits_for_a_start_that_a_killed_update_left(self):
        """`fleet desks up` goes on and hasn't come to the launch yet, so nothing holds INBOX's own lock."""
        pid, armed = self.tmp / "update.pid", self.tmp / "armed"
        env = self.at_the_pane(":")
        shim = self.tmp / "shim/tmux"
        shim.write_text(shim.read_text().replace("#!/bin/bash\n", f"""#!/bin/bash
if [ -L {self.state}/locks/desks-layout ] && rm {armed} 2>/dev/null; then kill -9 $(cat {pid}); sleep 8; fi
""", 1))
        code, _ = self.run_it(hook=f"""
Path({str(pid)!r}).write_text(str(os.getpid()))
at("desks up --only INBOX", Path({str(armed)!r}).touch)""", **env)
        self.assertEqual((code, self.inbox_panes(), "INBOX" in self.roster()), (-9, [], False))
        self.ok("rollback")
        end = time.time() + 60  # without the wait, INBOX starts after the rollback
        while os.path.lexists(self.state / "locks/desks-layout") and time.time() < end:
            time.sleep(0.5)
        self.assertEqual((self.inbox_panes(), sorted(self.roster())), ([], ["DECIDE", "ROUTE", "WATCH"]))

    def test_a_stopped_one_comes_back_and_the_rollback_restores_its_row(self):
        for command in (("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", "inbox"), ("stop", "INBOX")):
            code, out = self.fleet(*command)
            self.assertEqual(code, 0, out)
        before = self.roster()["INBOX"]  # without a transcript: the update starts a new session
        self.ok()
        self.one_inbox()
        self.assertNotEqual(self.roster()["INBOX"]["session_id"], before["session_id"])
        self.ok("rollback")
        self.assertEqual((self.inbox_panes(), self.roster()["INBOX"]), ([], before))

    def test_one_that_already_runs_stays(self):
        code, out = self.fleet("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only", "inbox")
        self.assertEqual(code, 0, out)
        self.transcripts()
        session, path = self.roster()["INBOX"]["session_id"], self.state / "roster.json"
        whole = path.read_text()
        path.write_text(json.dumps({name: row for name, row in json.loads(whole).items() if name != "INBOX"}))
        self.refused("INBOX runs in pane %", "dry_run")  # not the update's: it is named, not closed
        path.write_text(whole)
        for mode in ((), ("rollback",)):
            self.ok(*mode)
            self.assertEqual((self.roster()["INBOX"]["session_id"], self.live("INBOX")), (session, True))
            self.assertEqual((len(self.inbox_starts()), len(self.told("INBOX"))), (2, 1))  # the second is its restart


if __name__ == "__main__":
    unittest.main(verbosity=2)
