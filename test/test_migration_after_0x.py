#!/usr/bin/env python3
"""#645: this release has no units for the move from 0.x. A 0.x fleet, or a journal of that move that is not finished,
is refused before any write, with the text that names the last release that still moves one (core.LAST_MOVE). A fleet
that finished the move on an earlier 1.x goes on: its journal (from test/fixtures/migration_journals, written by a
real move on 1.0.5 or 1.0.6, or an rc.4 one) loads, a queued restart is done again, and a release's later entries
are added to it (1.0.7 adds #647's prefix2 entry, so even the 1.0.6 journal gets one).

In this process, on a scratch fleet. The text is read from the module, so a new LAST_MOVE needs no change here."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test/fixtures/migration_journals"
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import fleet_update_migration as core  # noqa: E402
from fleet_migration_settings import BURN_LINE  # noqa: E402

AFTER_1_0_6 = ["fleet_migration_settings:prefix2_units"]  # the entries this release added after 1.0.6's (#647)


class Case(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-after-0x-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.state, self.config, self.kit = self.tmp / "state", self.tmp / "config", self.tmp / "kit"
        for path in (self.state, self.config, self.kit, self.tmp / "home"):
            path.mkdir()
        shutil.copy(ROOT / "VERSION", self.kit / "VERSION")  # the installed release; no git, no earlier tree
        env = {"HOME": str(self.tmp / "home"), "PATH": os.environ["PATH"], "FLEET_STATE": str(self.state),
               "FLEET_CONFIG_DIR": str(self.config), "FLEET_PREFIX": str(self.tmp / "prefix"),
               "FLEET_LOGIN_HOME": str(self.tmp / "home"), "TMUX_TMPDIR": str(self.tmp),
               "FLEET_TMUX_SOCKET": "after-0x-" + uuid.uuid4().hex[:10], "FLEET_TMUX_SESSION": "after-0x"}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.layout = []
        layout = mock.patch.object(core, "layout_on", lambda ctx, first: self.layout.append(first))
        layout.start()
        self.addCleanup(layout.stop)

    def put(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def old_fleet(self):
        """A 0.x fleet: a roster with a retired desk, and nothing that says it started on 1.x."""
        self.put(self.state / "roster.json", {"WATCH": {"role": "watch", "cli": "claude", "status": "live"}})

    def journal(self, name, **progress):
        """The fixture NAME as this fleet's journal, with PROGRESS put in journal.json."""
        work = self.state / "migration-1.0"
        work.mkdir(mode=0o700)
        work.chmod(0o700)
        texts = {}
        for part in ("backup.json", "journal.json"):
            text = (FIXTURES / name / part).read_text()
            for mark, real in (("@STATE@", self.state), ("@CONFIG@", self.config), ("@TMP@", self.tmp)):
                text = text.replace(mark, str(real))
            texts[part] = text
        (work / "backup.json").write_text(texts["backup.json"])
        doc = {**json.loads(texts["journal.json"]), **progress,
               "backupSha256": hashlib.sha256((work / "backup.json").read_bytes()).hexdigest()}
        (work / "journal.json").write_text(json.dumps(doc))
        for path in (work / "backup.json", work / "journal.json", work / "lock"):
            path.touch()
            path.chmod(0o600)
        return doc

    def files(self):
        return {str(path.relative_to(self.tmp)): (path.stat().st_mode, None if path.is_dir() else path.read_bytes())
                for top in (self.state, self.config) for path in sorted(top.rglob("*"))}

    def run_it(self, *mode):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            # --worker: the writer itself, in this process (an apply would start it as a child)
            code = core.main(["--from", "v1.0.5", "--to", core.LAST_MOVE, "--install-root", str(self.kit), *mode, "--worker"])
        return code, out.getvalue(), err.getvalue()

    def refused_everywhere(self):
        """Apply and dry run refuse with the text, and change nothing; a check exits 0 and prints it."""
        before = self.files()
        for mode in ((), ("--dry-run",)):
            with self.subTest(mode=mode):
                code, out, err = self.run_it(*mode)
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"fleet migration: {core.MOVE_GONE}", err)
                self.assertNotIn("migration: ", out)
                self.assertEqual(self.files(), before)
        code, out, err = self.run_it("--check")
        self.assertEqual((code, out.strip(), err), (0, core.MOVE_GONE, ""))
        self.assertEqual(self.files(), before)
        self.assertEqual(self.layout, [])


class After0x(Case):
    def test_the_text_names_the_last_release_that_moves(self):
        self.assertTrue(core.MOVE_GONE.startswith(
            f"this release can't move a 0.x fleet; go back to {core.LAST_0X} and run fleet update --to {core.LAST_MOVE}"))
        self.assertRegex(core.LAST_MOVE, r"^v1\.\d+\.\d+$")

    def test_a_0x_fleet_is_refused_before_any_write(self):  # a
        self.old_fleet()
        self.refused_everywhere()

    def test_a_1x_fleet_with_no_journal_goes_on(self):  # the control for a
        code, out, err = self.run_it("--check")
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.files(), {})

    def test_a_move_rolled_back_or_half_applied_is_refused(self):  # b
        units = self.journal_units()
        for name, progress in (("rolled back", {"phase": "rolled-back", "units": {k: {**v, "state": "undone"}
                                                                                for k, v in units.items()}}),
                               ("half applied", {"phase": "applying", "settled": 0,
                                                 "units": dict(list(units.items())[:5])}),
                               ("half rolled back", {"phase": "rolling-back", "settled": 0,
                                                     "units": {k: {**v, "state": "undone" if n < 5 else v["state"]}
                                                               for n, (k, v) in enumerate(units.items())}})):
            with self.subTest(name):
                self.journal("v1.0.6", **progress)
                try:
                    self.refused_everywhere()
                    if name != "rolled back":  # its rollback is done: that one says what it always said
                        before = self.files()
                        code, out, err = self.run_it("--rollback")
                        self.assertEqual(code, 1, out + err)
                        self.assertIn(f"fleet migration: {core.MOVE_GONE}", err)
                        self.assertEqual(self.files(), before)
                finally:
                    shutil.rmtree(self.state / "migration-1.0")

    def journal_units(self):
        return json.loads((FIXTURES / "v1.0.6/journal.json").read_text())["units"]

    def current(self):
        """The v1.0.6 journal, brought up to this release by one update: the entries added after 1.0.6 (#647's prefix2,
        with no fleet tmux server here, so it changes nothing there) are in its backup."""
        self.journal("v1.0.6")
        code, out, err = self.run_it()
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(json.loads((self.state / "migration-1.0/backup.json").read_text())["entries"][-len(AFTER_1_0_6):],
                         AFTER_1_0_6)
        self.layout.clear()

    def test_a_move_finished_on_1_0_6_gets_the_prefix2_entry(self):  # d
        self.journal("v1.0.6")
        before = json.loads((self.state / "migration-1.0/backup.json").read_text())
        self.assertNotIn("fleet_migration_settings:prefix2_units", before["entries"])
        self.assertEqual(self.run_it("--check")[1].strip(), core.PENDING)
        code, out, err = self.run_it()
        self.assertEqual((code, err), (0, ""), out)
        after = json.loads((self.state / "migration-1.0/backup.json").read_text())
        self.assertEqual(after["entries"], before["entries"] + AFTER_1_0_6)
        self.assertEqual([row["key"] for row in after["units"][len(before["units"]):]], ["tmux-prefix2"])
        self.assertEqual(self.run_it("--check"), (0, "", ""))

    def test_a_finished_move_has_nothing_to_do(self):  # c
        self.current()
        before = self.files()
        self.assertEqual(self.run_it("--check"), (0, "", ""))
        code, out, err = self.run_it()
        self.assertEqual((code, err), (0, ""), out)
        self.assertNotIn("migration: ", out)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.layout, [False])  # the end of every applied update

    def test_a_lost_queued_restart_is_pending(self):  # c
        self.current()
        self.put(self.state / "roster.json", {"ROUTE": {"role": "route", "cli": "claude", "pane": "%0", "status": "live",
                                                        "session_id": "session-0"}})
        self.assertEqual(self.run_it("--check"), (0, "", ""))  # the control: no queued restart
        self.put(self.state / "migration-1.0/restart-queued-ROUTE", "")
        code, out, err = self.run_it("--check")
        self.assertEqual((code, out.strip(), err), (0, core.PENDING, ""))

    def test_a_move_from_rc4_gets_the_later_entries(self):  # d
        doc = self.journal("rc.4")
        self.put(self.config / "roles.toml", 'desks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LISTEN"]\n')
        before = json.loads((self.state / "migration-1.0/backup.json").read_text())
        code, out, err = self.run_it()
        self.assertEqual((code, err), (0, ""), out)
        after = json.loads((self.state / "migration-1.0/backup.json").read_text())
        late = ["fleet_migration_settings:inbox_units", "fleet_migration_settings:roles_units",
                "fleet_migration_settings:burn_units", *AFTER_1_0_6]
        self.assertEqual(after["entries"], before["entries"] + late)
        self.assertEqual(after["units"][:len(before["units"])], before["units"])
        self.assertEqual([row["key"] for row in after["units"][len(before["units"]):]],
                         ["inbox-accepted", "roles-desks", "roles-burn-pane", "tmux-prefix2"])
        progress = json.loads((self.state / "migration-1.0/journal.json").read_text())
        self.assertEqual((progress["phase"], progress["settled"]), ("complete", len(after["units"])))
        self.assertEqual({k: v["state"] for k, v in progress["units"].items()},
                         {**{k: v["state"] for k, v in doc["units"].items()}, "inbox-accepted": "finished",
                          "roles-desks": "finished", "roles-burn-pane": "finished", "tmux-prefix2": "finished"})
        self.assertEqual((self.config / "roles.toml").read_text(),
                         'desks = ["ROUTE", "DECIDE", "AUTH", "INBOX"]\n' + BURN_LINE + "\n")
        self.assertEqual(self.run_it("--check"), (0, "", ""))

    def test_a_move_finished_on_1_0_5_gets_the_burn_pane_entry(self):  # d
        self.journal("v1.0.5")
        self.put(self.config / "roles.toml", '[cli]\ndesks = "claude"\n')
        before = json.loads((self.state / "migration-1.0/backup.json").read_text())
        self.assertNotIn("fleet_migration_settings:burn_units", before["entries"])
        code, out, err = self.run_it()
        self.assertEqual((code, err), (0, ""), out)
        after = json.loads((self.state / "migration-1.0/backup.json").read_text())
        self.assertEqual(after["entries"], before["entries"] + ["fleet_migration_settings:burn_units", *AFTER_1_0_6])
        self.assertEqual([row["key"] for row in after["units"][len(before["units"]):]], ["roles-burn-pane", "tmux-prefix2"])
        self.assertEqual((self.config / "roles.toml").read_text(), BURN_LINE + '\n[cli]\ndesks = "claude"\n')
        self.assertEqual(self.run_it("--check"), (0, "", ""))

    def test_a_finished_move_is_not_rolled_back_here(self):  # e
        self.journal("v1.0.6")
        before = self.files()
        code, out, err = self.run_it("--rollback")
        self.assertEqual(code, 1, out + err)
        self.assertIn("this release can't undo this step; roll back with the release that made it", err)
        self.assertNotIn(core.MOVE_GONE, err)
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
