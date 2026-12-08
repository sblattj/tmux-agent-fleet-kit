"""Part of #505: the shared part of the test_migration_desks_inbox*.py files; it has no tests of its own.

The scratch fleet is in migration_desks_base.py."""
import json
import shlex
import shutil

from migration_desks_base import Case


class InboxCase(Case):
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

    def finishes(self, *mode):
        self.ok(*mode)
        if mode:
            self.assertEqual((self.phase(), self.inbox_panes(), sorted(self.roster())),
                             ("rolled-back", [], ["DECIDE", "ROUTE", "WATCH"]))
        else:
            self.one_inbox()
