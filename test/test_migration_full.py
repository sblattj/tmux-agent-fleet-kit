#!/usr/bin/env python3
"""Part of #505: the whole move to 1.0 and back on a scratch fleet that 0.74.0 started, with the updater of 0.74.0, every
unit of the real list and the commands that the rollback prints."""
import json
import shutil
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))
import test_migration_desks as desks  # noqa: E402

V0_74_0 = "ae4dd94edf4931ee4379717cc2329f2fbfc04c9d"
TREE = ("bin", "bootstrap.sh", "install", "lib", "roles", "rules")


class Full(desks.Case):
    desks = None  # started below, by the 0.x kit

    def git(self, where, *args):
        code, out = self.sh("git", "-C", where, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args)
        self.assertEqual(code, 0, out)
        return out.strip()

    def setUp(self):
        super().setUp()
        shutil.rmtree(self.kit)
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", FLEET_PREFIX=str(self.tmp / "prefix"),
                        FLEET_RULES_SCOPE="lanes", FLEET_MIGRATION_IDLE_WAIT="60")
        source = self.tmp / "origin"
        self.git(self.tmp, "clone", "-q", "--shared", "--no-tags", "--no-checkout", ROOT, source)
        self.git(source, "checkout", "-q", "-B", "fixture", V0_74_0)
        self.git(source, "tag", "v0.74.0")
        self.git(self.tmp, "clone", "-q", "-b", "fixture", f"file://{source}", self.kit)
        for name in TREE:
            if (ROOT / name).is_file():
                shutil.copy(ROOT / name, source / name)
            else:
                shutil.rmtree(source / name)
                shutil.copytree(ROOT / name, source / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        (source / "VERSION").write_text("1.0.0\n")
        self.git(source, "add", "VERSION", *TREE)
        self.git(source, "commit", "-qm", "fixture 1.0")
        self.git(source, "tag", "v1.0.0")
        code, out = self.fleet("desks", "up", "--no-proof", "--dir", self.tmp / "work", "--only",
                               "route,decide,watch,browse")
        self.assertEqual(code, 0, out)
        self.transcripts()
        self.save()

    def test_update_and_the_printed_way_back(self):
        before, panes = self.sessions(), {desk: row["pane"] for desk, row in self.roster().items()}
        kept, old = ("ROUTE", "DECIDE"), ("WATCH", "BROWSE")
        code, out = self.fleet("update", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("close WATCH", out)
        self.assertIn("migration: at the end: turn on the adaptive desk layout", out)  # #626: the step apply ends with
        self.assertEqual({desk: row["pane"] for desk, row in self.roster().items()}, panes)

        code, out = self.fleet("update")
        self.assertEqual(code, 0, out)
        self.assertIn("migration: finished", out)
        self.assertEqual(self.phase(), "complete")
        self.assertEqual([d for d in old if self.live(d)], [])
        self.assertEqual([d for d in kept if not self.live(d) or self.roster()[d]["pane"] == panes[d]], [])
        self.assertEqual({d: s for d, s in self.sessions().items() if d in before}, before)
        self.assertTrue(json.loads((self.tmp / "config/browser-jobs.json").read_text())["enabled"])
        self.assertTrue(self.schedule_runs() and self.live("INBOX"))

        code, out = self.sh(sys.executable, "-B", self.kit / "lib/fleet_update_migration.py", "--from", "v0.74.0", "--to",
                            "v1.0.0", "--install-root", self.kit, "--rollback")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.phase(), self.schedule_runs()), ("rolled-back", False))
        self.assertEqual([d for d in old if not self.live(d)], [])
        self.assertNotIn("INBOX", self.roster())
        self.assertFalse((self.tmp / "config/browser-jobs.json").exists())
        commands = [line.strip() for line in out.splitlines() if line.startswith("  ")]
        restarts = [line.split()[-1] for line in commands if " desks restart " in line]
        self.assertEqual(sorted(restarts), sorted((*kept, *old)), out)
        panes = {desk: row["pane"] for desk, row in self.roster().items()}
        for line in commands:
            more = " --no-proof --wait --timeout 60" if " desks restart " in line else ""  # a stub has no proof to give
            code, said = self.sh("sh", "-c", line + more)
            self.assertEqual(code, 0, line + "\n" + said)
        self.assertEqual((self.kit / "VERSION").read_text().strip(), "0.74.0")
        self.assertEqual([d for d in before if not self.live(d) or self.roster()[d]["pane"] == panes[d]], [])
        self.assertEqual({d: s for d, s in self.sessions().items() if d in before}, before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
