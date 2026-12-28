#!/usr/bin/env python3
"""The unit contract of the 1.0 migration: what a unit module gets from core and what core expects back."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "test"))
sys.dont_write_bytecode = True
import fleet_update_migration as core  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reap_dead_owners("/tmp/fleet-units-*")  # #913: what a KILLed run left behind

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-units-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.env = {"HOME": str(self.tmp), "PATH": os.environ["PATH"], "FLEET_STATE": str(self.tmp / "state"),
                    "FLEET_CONFIG_DIR": str(self.tmp / "config"), "TMUX_TMPDIR": str(self.tmp)}
        before = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(before)))
        os.environ.clear()
        os.environ.update(self.env)
        (self.tmp / "state").mkdir()
        (self.tmp / "config").mkdir()

    def ctx(self, mode="apply", **env):
        return core.Ctx(core.Roots(), self.tmp / "kit", mode, env={**self.env, **env})

    def again(self, unit):
        """The unit as a retry in a new process gets it."""
        return core.unit_from_row(unit.ctx, json.loads(json.dumps(core.unit_row(unit))))

    def test_no_op_unit(self):
        unit = self.again(core.NoOp(self.ctx(), "nothing", "do nothing", {"kept": [1]}))
        self.assertEqual((type(unit), unit.key, unit.label, unit.plan),
                         (core.NoOp, "nothing", "do nothing", {"kept": [1]}))
        core.preflight_all([unit])
        core.unit_call(unit, "apply")
        self.assertTrue(core.unit_call(unit, "done"))

    def test_file_unit_applies_twice_and_goes_back(self):
        target = self.tmp / "config/one.json"
        target.write_text("{}\n")
        target.chmod(0o640)
        unit = core.FileUnit.change(self.ctx(), "one", "write one", "config", "one.json", core.json_snapshot({"a": 1}))
        self.assertFalse(unit.done())
        for _ in range(2):
            unit = self.again(unit)
            unit.started = True
            unit.preflight()
            unit.apply()
            self.assertTrue(unit.done())
        self.assertEqual(json.loads(target.read_text()), {"a": 1})
        for _ in range(2):
            unit.preflight_undo()
            unit.undo()
            self.assertTrue(unit.undone())
        self.assertEqual((target.read_text(), target.stat().st_mode & 0o777), ("{}\n", 0o640))
        target.write_text("mine\n")
        for action in ("preflight", "apply", "preflight_undo", "undo"):
            with self.assertRaisesRegex(core.Refusal, "one.json changed outside migration"):
                getattr(unit, action)()
        self.assertEqual(target.read_text(), "mine\n")

    def inbox_unit(self, record=None, sources=("mail-a",)):
        import fleet_migration_settings as settings
        unit = self.again(settings.InboxAccepted(self.ctx(), "inbox-accepted", "write", {"sources": list(sources)}))
        unit.record = dict(record or {})
        return unit

    def inbox_files(self):
        lists = self.tmp / "state/inbox-poll"
        accepted = json.loads((lists / "accepted.json").read_text()) if (lists / "accepted.json").exists() else None
        log = (lists / "sources-log.jsonl").read_text().splitlines() if (lists / "sources-log.jsonl").exists() else []
        return accepted, log

    def test_inbox_accepted_list_retries_after_a_kill_and_keeps_the_humans(self):
        at = "2026-12-01T00:00:00Z"
        mine = {"sources": {"mail-a": at}, "conversations": {}, "declined": {}, "at": at, "by": "upgrade"}
        row = {"at": at, "by": "upgrade", "how": "upgrade", "source": None, "added": ["mail-a"], "dropped": []}
        # Killed after remember(at=...), before the write: the retry writes the list and one log row, then no more.
        for _ in range(2):
            unit = self.inbox_unit({"at": at})
            unit.apply()
            self.assertTrue(unit.done())
        self.assertEqual(self.inbox_files(), (mine, [json.dumps(row, sort_keys=True)]))
        lists = self.tmp / "state/inbox-poll"
        self.assertEqual((lists / "accepted.json").stat().st_mode & 0o777, 0o600)
        # Killed after the write, before the log row, with a line a kill cut short: the row is added once.
        (lists / "sources-log.jsonl").write_text('{"at": "2026-')
        for _ in range(2):
            self.inbox_unit({"at": at}).apply()
        self.assertEqual(self.inbox_files(), (mine, ['{"at": "2026-', json.dumps(row, sort_keys=True)]))
        # The human changed the list after the write: a retry leaves it and adds no row.
        theirs = dict(mine, sources={}, by="human:me")
        (lists / "accepted.json").write_text(json.dumps(theirs))
        before = self.inbox_files()
        self.inbox_unit({"at": at}).apply()
        self.assertEqual(self.inbox_files(), before)
        # A first apply that finds a list (the poll wrote it after the plan) keeps it and says so.
        unit = self.inbox_unit()
        unit.apply()
        self.assertEqual((self.inbox_files(), unit.record), (before, {"kept": True}))

    def test_inbox_accepted_plan_knows_a_fleet_that_moved_before_it(self):
        import fleet_migration_settings as settings
        (self.tmp / "config/inbox.toml").write_text('[sources.mail-a]\ncmd = ["true"]\nkind = "mail"\n')
        cases = {(None, ()): False, ("rolled-back", ("fleet_migration_save",)): False,
                 ("applying", ("fleet_migration_save",)): True, ("complete", ("fleet_migration_save",)): True}
        for (phase, entries), late in cases.items():
            with self.subTest(phase=phase), mock.patch.object(core, "Journal") as journal:
                journal.return_value.phase, journal.return_value.entries = phase, list(entries)
                [unit] = settings.inbox_units(self.ctx())
                self.assertEqual(unit.plan, {"sources": [] if late else ["mail-a"], "late": late})
        (self.tmp / "state/inbox-poll").mkdir()
        (self.tmp / "state/inbox-poll/sources-log.jsonl").write_text("")
        self.assertEqual(settings.inbox_units(self.ctx()), [])  # a deleted list is the human's: not written again

    def test_all_refusals_are_reported_and_a_fault_names_its_unit(self):
        class Bad(core.Unit):
            def preflight(self):
                if self.plan:
                    raise core.Refusal(self.plan["why"])
                raise KeyError("private text")
        units = [Bad(self.ctx(), "a", "a", {"why": "first reason"}), core.NoOp(self.ctx(), "b", "b"),
                 Bad(self.ctx(), "c", "c")]
        with self.assertRaises(core.Refusal) as caught:
            core.preflight_all(units)
        self.assertEqual(str(caught.exception), "first reason\nc: preflight failed (KeyError); run the update again")

    def test_remember_is_saved_at_once(self):
        unit = core.NoOp(self.ctx(), "a", "a")
        saved = []
        unit.save = lambda: saved.append(dict(unit.record))
        unit.remember(session="one")
        unit.remember(moved=2)
        self.assertEqual(saved, [{"session": "one"}, {"session": "one", "moved": 2}])

    def test_private_directory(self):
        path = self.ctx().private(core.NoOp(self.ctx(), "one", "one"))
        self.assertEqual((path, path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777),
                         (self.tmp / "state/migration-1.0/units/one", 0o700, 0o700))
        for key in ("../up", "a/b"):
            with self.assertRaises(RuntimeError):
                self.ctx().private(core.NoOp(self.ctx(), key, "bad"))
        with self.assertRaises(RuntimeError):
            self.ctx("preview").private(core.NoOp(self.ctx(), "two", "two"))

    def test_only_tested_desk_clis(self):
        core.require_tested_cli("ROUTE", "claude")
        core.require_tested_cli("ROUTE", "agy")
        core.require_tested_cli("ROUTE", "opencode")
        core.require_tested_cli("ROUTE", "kiro")
        core.require_tested_cli("ROUTE", "codex")  # #668
        for cli in ("cursor", "aider"):
            with self.assertRaisesRegex(core.Refusal, f"desk ROUTE runs on {cli}"):
                core.require_tested_cli("ROUTE", cli)

    def test_real_kiro_screens_for_the_idle_check(self):
        """The rehearsal's stub kiro-cli draws a plain '> '; the restart and close idle check (restart_idle) reads a
        real Kiro screen too. Screens captured earlier from kiro-cli: the empty prompt reads idle, typed text (cursor at the
        end or at the start) and the /compact menu don't. No capture shows a real Kiro desk mid-turn with an empty box, so
        that case isn't covered here."""
        import fleet_mesh
        screens = json.loads((ROOT / "test/fixtures/wake_screens.json").read_text())
        empty, typed = screens["kiro_empty"], screens["kiro_typed"]
        self.assertIsNone(fleet_mesh.restart_reason(empty["screen"], empty["cx"], empty["cy"]))
        self.assertEqual(fleet_mesh.restart_reason(typed["screen"], typed["cx"], typed["cy"]), "typed text in the input")
        home = screens["kiro_abc_cursor_home"]
        self.assertEqual(fleet_mesh.restart_reason(home["screen"], home["cx"], home["cy"]), "typed text in the input")
        menu = screens["kiro_compact_menu"]
        self.assertRegex(fleet_mesh.restart_reason(menu["screen"], menu["cx"], menu["cy"]), "^no empty prompt at the cursor")

    def kit(self, text):
        (self.tmp / "kit/bin").mkdir(parents=True)
        fleet = self.tmp / "kit/bin/fleet"
        fleet.write_text("#!/bin/sh\n" + text)
        fleet.chmod(0o700)

    def test_fleet_runs_as_the_humans_shell(self):
        self.kit('echo "$1|${FLEET_ROLE-unset}|${FLEET_NAME-unset}|$FLEET_STATE"; echo no >&2; exit 3\n')
        ctx = self.ctx(FLEET_ROLE="decide", FLEET_NAME="DECIDE")
        self.assertEqual(ctx.fleet("ls"), (3, f"ls|unset|unset|{self.tmp / 'state'}\n", "no\n"))
        with self.assertRaises(RuntimeError):
            self.ctx("preview").fleet("ls")

    def test_fleet_time_limit_ends_the_children(self):
        self.kit(f"sleep 60 &\necho $! > {self.tmp}/pid\nwait\n")
        started = time.monotonic()
        with self.assertRaisesRegex(core.Refusal, "fleet hang did not finish in 1 seconds"):
            self.ctx().fleet("hang", timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        pid = int((self.tmp / "pid").read_text())
        deadline = time.monotonic() + 5
        while subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip(" \nZ"):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def test_tmux_without_utf8_and_without_a_server(self):
        socket = "units-" + uuid.uuid4().hex[:10]
        ctx = self.ctx(FLEET_TMUX_SOCKET=socket, LC_ALL="C")
        self.assertIsNone(ctx.tmux("list-sessions", "-F", "#{session_name}"))
        guard_own_tmux(socket, str(self.tmp), [str(self.tmp)])  # #913: TERM, HUP, INT or an exit past the cleanups
        self.addCleanup(kill_own_tmux, socket)
        ctx.tmux("-f", "/dev/null", "new-session", "-d", "-s", "fixture", "sleep 60")
        ctx.tmux("set-option", "-t", "=fixture:", "@text", "café")
        self.assertEqual(ctx.tmux("show-options", "-qv", "-t", "=fixture:", "@text"), "café")
        self.assertEqual(ctx.tmux("show-options", "-qv", "-t", "=fixture:", "@missing"), "")
        with self.assertRaises(core.Refusal):
            ctx.tmux("show-options", "-v", "-t", "=other:", "@text")

    def test_invoking_pane_only_on_the_fleets_server(self):
        inside = {"TMUX": "/tmp/tmux-1/work,1,0", "TMUX_PANE": "%7"}
        self.assertEqual(self.ctx(**inside).pane, "%7")
        self.assertEqual(self.ctx(FLEET_TMUX_SOCKET="work", **inside).pane, "%7")
        self.assertIsNone(self.ctx(FLEET_TMUX_SOCKET="other", **inside).pane)
        self.assertIsNone(self.ctx(TMUX_PANE="%7").pane)

    def script(self, unit_source):
        """Run a refusal from a separate unit module through the file as a script, as the updater does."""
        lib = self.tmp / "tree/lib"
        lib.mkdir(parents=True)
        source = (ROOT / "lib/fleet_update_migration.py").read_text()
        source, count = re.subn(r"(?ms)^UNIT_MODULES = \(.*?\)$", 'UNIT_MODULES = ("fleet_migration_fixture",)', source)
        self.assertEqual(count, 1)
        probe = "    operate = lambda roots, args: preflight_all(planned_units(Ctx(roots, args.install_root, 'preview')))\n"
        source = source.replace('if __name__ == "__main__":\n', 'if __name__ == "__main__":\n' + probe)
        (lib / "fleet_update_migration.py").write_text(source)
        (lib / "fleet_state_guard.py").write_text((ROOT / "lib/fleet_state_guard.py").read_text())
        if unit_source:
            (lib / "fleet_migration_fixture.py").write_text(unit_source)
        (self.tmp / "tree/VERSION").write_text("1.0.0\n")
        return subprocess.run([sys.executable, "-B", str(lib / "fleet_update_migration.py"), "--from", "v0.74.0",
                               "--to", "v1.0.0", "--install-root", str(self.tmp / "tree"), "--dry-run"],
                              env=self.env, capture_output=True, text=True, timeout=30)

    def test_refusal_from_another_module_is_a_plain_message(self):
        result = self.script("import fleet_update_migration as core\n"
                             "class Stop(core.Unit):\n"
                             "    def preflight(self):\n"
                             "        raise core.Refusal('move /some/file first')\n"
                             "def units(ctx):\n"
                             "    return [Stop(ctx, 'stop', 'stop')]\n")
        self.assertEqual((result.returncode, result.stderr.splitlines()[0]), (1, "fleet migration: move /some/file first"))
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_module_refuses(self):
        result = self.script(None)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fleet_migration_fixture.py (ModuleNotFoundError)", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
