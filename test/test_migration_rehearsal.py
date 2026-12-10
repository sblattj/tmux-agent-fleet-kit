#!/usr/bin/env python3
"""The update to 1.0, its refusals and a fresh install. See migration_rehearsal/cases.py."""
import copy
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from migration_rehearsal import cases, checks, seed  # noqa: E402
from migration_rehearsal.fleet import Fleet  # noqa: E402


class Update(cases.Rehearsal):
    def test_a_update_with_a_save_file(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        seed.save(f, self.items)
        roster, panes, saved = f.roster(), f.panes(), seed.save_path(f).read_bytes()
        f.fleet("update", timeout=600)
        self.assertEqual(f.git(f.kit, "rev-parse", "HEAD"), self.target)
        self.after(f, roster, panes, "1.0")
        self.check("1.0: the save file is the same", [] if seed.save_path(f).read_bytes() == saved else ["it changed"])
        before = checks.everything(f)
        f.fleet("update", timeout=300)
        # state/schedule/*.json is rewritten on the schedule's own timer once the migration has started it
        self.check("a second update does nothing", [c for c in checks.untouched(before, f) if not checks.schedule_runtime(c)])
        self.check("1.0: desks answer a message", checks.answers(f, seed.DESKS_10))
        self.verdict()

    def test_a_refused_without_a_complete_save_file(self):
        f = self.claude_fleet("A", "v0.73.1")
        self.to_bridge(f)
        before = checks.everything(f)
        time.sleep(3)
        self.check("control: an idle fleet doesn't change by itself", checks.untouched(before, f))
        self.refused(f, "no save file", str(seed.save_path(f)))
        for desk, rows in self.items.items():
            for i, row in enumerate(rows):
                if row["source"] != "session":
                    less = copy.deepcopy(self.items)
                    del less[desk][i]
                    seed.save(f, less)
                    self.refused(f, "%s %s not saved" % (desk, row["kind"]), row["source"])
        seed.save(f, self.items, age_min=125)
        self.refused(f, "save file too old", str(seed.save_path(f)))
        seed.save(f, self.items)
        self.refused(f, "a message after the save", seed.message(f, "WATCH", "seed-late"))
        self.verdict()

    def test_b_codex_desks_are_refused(self):
        self.refused_for_cli(self.other_cli("B", "v0.71.0", "codex", roles='[cli]\ndesks = "codex"\n'), "codex")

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
        self.check("fresh 1.0: an update changes nothing but the layout",
                   [c for c in checks.untouched(before, f) if "FETCH_HEAD" not in c and not checks.schedule_runtime(c)
                    and not c.startswith("changed pane ") and "state/desk-layout." not in c])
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
