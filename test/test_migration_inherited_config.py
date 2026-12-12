#!/usr/bin/env python3
"""Issue #616: the 1.0 migration run with a changed HOME does not write the live fleet state and config.

A fleet lane exports FLEET_STATE and FLEET_CONFIG_DIR (pointing at the login home), and the migration resolves those
before HOME. #615 guarded the installers, but the migration wrote its backup, journal and lock into the live state first
and stopped half way when the installer it runs refused. Every case uses decoys only: a decoy login home
(FLEET_LOGIN_HOME, the guard's stand-in for the passwd home) holding a 0.x fleet state, a scratch HOME beside it, and a
copy of the kit tree, run through the module's own entry point.

- red/green: an apply, a --dry-run and a --rollback with a scratch HOME and the overrides pointing into the decoy
  refuse, name each variable, and leave the decoy byte for byte and mtime for mtime unchanged. Before the fix the apply
  wrote migration-1.0/backup.json, journal.json and lock there.
- opt-in: FLEET_INSTALL_ALLOW_INHERITED=1 migrates the decoy.
- controls: HOME equal to the login home (an update in your own shell) migrates; a scratch HOME inside the login home
  with its roots inside that HOME migrates there and leaves the rest of the login home alone; --check reports as before.
- parity: the variable list is install/common.sh FC_INHERIT_VARS.

This release refuses to move a 0.x fleet (#645), so the kit copy plans that move with the fixture units of
test/migration_fixture_units.py.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "lib"), os.path.join(ROOT, "test")]
import migration_fixture_units  # noqa: E402
TREE = ("VERSION", "bin", "bootstrap.sh", "install", "lib", "roles", "rules")
MARK = "issue #616"


def tree(root):
    """{relative path: (size, mtime_ns, sha256)} of every file and dir under root."""
    out = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            h = ""
            if n in files and os.path.isfile(p):
                with open(p, "rb") as f:
                    h = hashlib.sha256(f.read()).hexdigest()
            out[os.path.relpath(p, root)] = (st.st_size, st.st_mtime_ns, h)
    return out


class MigrationInherited(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = os.path.realpath(tempfile.mkdtemp(prefix="miginh."))
        cls.kit = os.path.join(cls.base, "kit")  # a copy: the migration's installers must not touch this checkout
        os.makedirs(cls.kit)
        for name in TREE:
            src = os.path.join(ROOT, name)
            if os.path.isdir(src):
                shutil.copytree(src, os.path.join(cls.kit, name), symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy(src, os.path.join(cls.kit, name))
        migration_fixture_units.first_move_tree(os.path.join(cls.kit, "lib"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, True)

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="case.", dir=self.base)
        self.login = os.path.join(self.t, "login")      # the decoy login home: its fleet is the "live" one
        self.scratch = os.path.join(self.t, "scratch")  # the sandbox HOME a hand check sets
        self.state = self.fleet(self.login)
        os.makedirs(self.scratch)
        self.tmux = tempfile.mkdtemp(prefix="mi616.", dir="/tmp")  # a socket path must stay short
        self.addCleanup(shutil.rmtree, self.tmux, True)
        os.makedirs(os.path.join(self.t, "tmp"))

    def fleet(self, home):
        """A 0.x fleet under HOME: one worker lane in the roster, so the migration is pending. Returns its state dir."""
        state = os.path.join(home, ".local", "state", "fleet")
        os.makedirs(state)
        os.makedirs(os.path.join(home, ".config", "fleet"))
        with open(os.path.join(state, "roster.json"), "w") as f:
            json.dump({"w616": {"cli": "claude", "role": "worker", "pane": "%999"}}, f)
        return state

    def overrides(self, home):
        return {"FLEET_STATE": os.path.join(home, ".local", "state", "fleet"),
                "FLEET_CONFIG_DIR": os.path.join(home, ".config", "fleet")}

    def run_it(self, home, *mode, **extra):
        # Only what the case sets: no TMUX or TMUX_PANE (the run must not find the fleet it runs in), a tmux and temp
        # dir of its own, and no FLEET_* or config override from the environment that started the test.
        env = {"PATH": os.environ["PATH"], "HOME": home, "FLEET_LOGIN_HOME": self.login, "LANG": "C.UTF-8",
               "TMUX_TMPDIR": self.tmux, "TMPDIR": os.path.join(self.t, "tmp") + "/",
               "FLEET_MIGRATION_NO_PROOF": "1", "FLEET_MIGRATION_IDLE_WAIT": "5", "FLEET_MIGRATION_LANE_WAIT": "5"}
        env.update(extra)
        argv = [sys.executable, "-B", os.path.join(self.kit, "lib", "fleet_update_migration.py"), "--from", "0.74.0",
                "--to", "1.0.0", "--install-root", self.kit, *mode]
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)

    def refused(self, *mode):
        before = tree(self.login)
        done = self.run_it(self.scratch, *mode, **self.overrides(self.login))
        out = done.stdout + done.stderr
        self.assertEqual(sorted(set(tree(self.login)) - set(before)), [], "new files in the decoy login home")
        self.assertEqual(tree(self.login), before, "the decoy login home was written")
        self.assertEqual(done.returncode, 1, out)
        self.assertIn(MARK, out)
        for name in ("FLEET_STATE", "FLEET_CONFIG_DIR"):
            self.assertIn(f"  {name}={self.overrides(self.login)[name]}", out)
        self.assertIn("FLEET_INSTALL_ALLOW_INHERITED=1", out)

    def migrated(self, state, done):
        """Past the guard: the whole migration ran, with its workspace and backup in STATE."""
        out = done.stdout + done.stderr
        self.assertNotIn(MARK, out)
        self.assertEqual(done.returncode, 0, out)
        self.assertIn("migration: finished", done.stdout)
        self.assertTrue(os.path.isfile(os.path.join(state, "migration-1.0", "backup.json")), out)

    def test_apply_with_inherited_overrides_refuses_and_writes_nothing(self):
        self.refused()

    def test_dry_run_refuses_too_before_the_tree_moves(self):
        self.refused("--dry-run")

    def test_rollback_refuses(self):
        self.refused("--rollback")

    def test_check_only_reads_and_still_reports(self):
        before = tree(self.login)
        done = self.run_it(self.scratch, "--check", **self.overrides(self.login))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(MARK, done.stdout + done.stderr)
        self.assertIn("migration pending", done.stdout)
        self.assertEqual(tree(self.login), before)

    def test_one_inherited_variable_is_enough(self):
        before = tree(self.login)
        done = self.run_it(self.scratch, FLEET_STATE=os.path.join(self.scratch, "state"),
                           CODEX_HOME=os.path.join(self.login, ".codex"))
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn(f"  CODEX_HOME={os.path.join(self.login, '.codex')}", done.stderr)
        self.assertNotIn("  FLEET_STATE=", done.stderr)
        self.assertEqual(tree(self.login), before)
        self.assertFalse(os.path.exists(os.path.join(self.scratch, "state")))

    def test_opt_in_migrates_the_decoy(self):
        done = self.run_it(self.scratch, FLEET_INSTALL_ALLOW_INHERITED="1", **self.overrides(self.login))
        self.migrated(self.state, done)

    def test_control_home_is_the_login_home(self):
        done = self.run_it(self.login, **self.overrides(self.login))
        self.migrated(self.state, done)

    def test_control_no_overrides_resolves_under_home(self):
        done = self.run_it(self.login)
        self.migrated(self.state, done)

    def test_control_sandbox_home_inside_the_login_home(self):
        sandbox = os.path.join(self.login, "sandbox")
        state = self.fleet(sandbox)
        before = {k: v for k, v in tree(self.login).items() if not k.startswith("sandbox")}
        done = self.run_it(sandbox, **self.overrides(sandbox))
        self.migrated(state, done)
        after = {k: v for k, v in tree(self.login).items() if not k.startswith("sandbox")}
        self.assertEqual(after, before, "a write outside the sandbox HOME")

    def test_the_variable_list_is_the_installers_list(self):
        with open(os.path.join(ROOT, "install", "common.sh")) as f:
            shell = re.search(r'^FC_INHERIT_VARS="([^"]*)"', f.read(), re.M).group(1).split()
        import fleet_update_migration as core
        self.assertEqual(list(core.INHERIT_VARS), shell)


if __name__ == "__main__":
    unittest.main()
