#!/usr/bin/env python3
"""A fresh install. See migration_rehearsal/cases.py."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import cases, checks, seed  # noqa: E402
from migration_rehearsal.fleet import Fleet  # noqa: E402


class Update(cases.Rehearsal):
    def test_g_fresh_install(self):
        """Nothing to move: no migration files, no message, and an update changes nothing."""
        f = Fleet("G", "v0.73.1")
        self.addCleanup(f.close)
        f.build_origin()
        f.publish_bridge()
        f.publish_candidate()
        f.tag = "v1.0.0"
        f.checkout()
        f.run("bash", f.kit / "install/claude.sh", "--prefix", f.tmp / "prefix", "--no-desks")
        f.fleet("desks", "up", "--no-proof", "--dir", f.work, "--cli", "claude", timeout=300)
        self.check("fresh 1.0: no old desk", checks.desks(f, seed.KEPT, gone=seed.RETIRED))
        before, panes = checks.everything(f), f.panes()
        f.fleet("update", timeout=300)
        # The schedule's jobs (state/schedule/, new files in learn/, pr-sweep/, watch/) run on the supervisor's own timer, which desks up
        # started, not on the update; their first run can land in this window on a slow runner.
        # #446: the update ends by turning the adaptive desk layout on: desk panes change window, keeping id and process.
        # #1053: whoever takes the desks lock, the update too, leaves its pid and boot id beside it.
        self.check("fresh 1.0: an update changes nothing but the layout",
                   [c for c in checks.untouched(before, f) if "FETCH_HEAD" not in c and not checks.schedule_runtime(c)
                    and not c.startswith("changed pane ") and "state/desk-layout." not in c
                    and c != "changed state/locks/desks-layout.boot"])
        layout = f.tmux("show-options", "-qv", "-t", "fleet:", "@fleet-desk-layout", code=None).stdout.strip()
        self.check("fresh 1.0: the update turned the adaptive desk layout on", [] if layout == "1" else [f"option is {layout!r}"])
        self.check("fresh 1.0: the layout kept every pane and process",
                   [f"pane {k}: {v[:2]} -> {f.panes().get(k, ('gone',))[:2]}" for k, v in panes.items()
                    if f.panes().get(k, ("gone",))[:2] != v[:2]])
        self.check("fresh 1.0: no migration files", ["migration-1.0 is there"] if seed.save_path(f).parent.exists() else [])
        self.check("fresh 1.0: no read-back message", checks.read_back(f, {}))
        self.verdict()


if __name__ == "__main__":
    unittest.main(verbosity=2)
