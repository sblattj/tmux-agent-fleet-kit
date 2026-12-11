#!/usr/bin/env python3
"""Issue #615: an install or rules refresh run in a lane with a changed HOME does not write the live config.

A fleet lane exports FLEET_CONFIG_DIR and CODEX_HOME (pointing at the login home), and the installers resolve those
before HOME, so a sandbox check with a scratch HOME still rewrote the live rules and codex config. Every case here
uses decoys only: a decoy login home (FLEET_LOGIN_HOME, the guard's stand-in for the passwd home) holding a real-looking
"live" config, and a scratch HOME beside it.

- red/green: `rules.sh refresh` and `install/codex.sh` with a scratch HOME and the overrides pointing into the decoy
  login home refuse, name each variable, and leave the decoy byte for byte and mtime for mtime unchanged (no
  .fleet-bak either). Before the fix the decoy's codex AGENTS.md was rewritten.
- opt-in: FLEET_INSTALL_ALLOW_INHERITED=1 writes the decoy.
- controls: HOME equal to the login home (a normal install in your own shell) writes as before; a scratch HOME inside
  the login home with its overrides inside that HOME writes; --dry-run warns and writes nothing.
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import run_all  # noqa: E402

BEGIN, END = "<!-- fleet-rules:begin -->", "<!-- fleet-rules:end -->"
STALE = "rules text from an older kit, test_install_inherited_config sentinel 615"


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


class Inherited(unittest.TestCase):
    def setUp(self):
        self.t = os.path.realpath(tempfile.mkdtemp(prefix="inhcfg."))
        self.addCleanup(shutil.rmtree, self.t, True)
        self.login = os.path.join(self.t, "login")      # the decoy login home: its config is the "live" one
        self.scratch = os.path.join(self.t, "scratch")  # the sandbox HOME a hand check sets
        self.codex_home(os.path.join(self.login, ".codex"))
        os.makedirs(os.path.join(self.login, ".config", "fleet"))
        self.codex_home(os.path.join(self.scratch, ".codex"))

    def codex_home(self, d):
        """A codex home that looks installed: a rules block a refresh rewrites, and one role profile."""
        os.makedirs(d)
        with open(os.path.join(d, "AGENTS.md"), "w") as f:
            f.write("# my own codex notes\n\n%s\n%s\n%s\n" % (BEGIN, STALE, END))
        with open(os.path.join(d, "fleet-worker.config.toml"), "w") as f:
            f.write('model_reasoning_effort = "medium"\n')

    def env(self, home, **extra):
        """The runner's clean env (no inherited FLEET_* or config overrides), then this case's HOME and overrides."""
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in list(os.environ):
                if k in run_all.USER_CONFIG_VARS or k.startswith("FLEET_"):
                    del os.environ[k]
            env = run_all.clean_env()
        env.pop("FLEET_INSTALL_ALLOW_INHERITED", None)
        env["HOME"] = home
        env["FLEET_LOGIN_HOME"] = self.login
        env["FLEET_STATE"] = os.path.join(self.t, "state")
        env["TMPDIR"] = os.path.join(self.t, "tmp") + "/"
        os.makedirs(env["TMPDIR"], exist_ok=True)
        env.update(extra)
        return env

    def lane_env(self, **extra):
        """A scratch HOME with the overrides a lane exports, pointing into the decoy login home."""
        return self.env(self.scratch, FLEET_CONFIG_DIR=os.path.join(self.login, ".config", "fleet"),
                        CODEX_HOME=os.path.join(self.login, ".codex"), **extra)

    def run_kit(self, args, env):
        p = subprocess.run(["bash"] + args, cwd=self.t, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=120)
        return p.returncode, p.stdout.decode("utf-8", "replace")

    def refresh(self, env, *flags):
        return self.run_kit([os.path.join(ROOT, "install", "rules.sh"), "refresh", "--cli", "codex"] + list(flags), env)

    def live_agents(self):
        with open(os.path.join(self.login, ".codex", "AGENTS.md")) as f:
            return f.read()

    def assert_refused(self, rc, out, before):
        changed = sorted(k for k in set(before) | set(tree(self.login)) if before.get(k) != tree(self.login).get(k))
        self.assertEqual(changed, [], "the decoy live config was written (red, #615):\n" + out)
        self.assertNotEqual(rc, 0, "not refused:\n" + out)
        for k in ("FLEET_CONFIG_DIR=" + os.path.join(self.login, ".config", "fleet"),
                  "CODEX_HOME=" + os.path.join(self.login, ".codex"), "FLEET_INSTALL_ALLOW_INHERITED=1"):
            self.assertIn(k, out)
        self.assertIn("Nothing was written", out)

    def test_refresh_with_inherited_overrides_is_refused(self):
        before = tree(self.login)
        rc, out = self.refresh(self.lane_env())
        self.assert_refused(rc, out, before)

    def test_codex_install_with_inherited_overrides_is_refused(self):
        before = tree(self.login)
        rc, out = self.run_kit([os.path.join(ROOT, "install", "codex.sh"), "--no-desks",
                                "--prefix", os.path.join(self.scratch, ".local")], self.lane_env())
        self.assert_refused(rc, out, before)

    def test_allow_inherited_writes_there(self):
        rc, out = self.refresh(self.lane_env(FLEET_INSTALL_ALLOW_INHERITED="1"))
        self.assertEqual(rc, 0, out)
        self.assertNotIn(STALE, self.live_agents(), "the opt-in did not refresh the named codex home:\n" + out)
        self.assertIn("# my own codex notes", self.live_agents())

    def test_home_equal_to_login_home_writes_as_before(self):
        rc, out = self.refresh(self.env(self.login, FLEET_CONFIG_DIR=os.path.join(self.login, ".config", "fleet"),
                                        CODEX_HOME=os.path.join(self.login, ".codex")))
        self.assertEqual(rc, 0, out)
        self.assertNotIn(STALE, self.live_agents(), "a normal refresh no longer writes:\n" + out)

    def test_scratch_home_inside_login_home_with_its_own_overrides_writes(self):
        sbx = os.path.join(self.login, "sbx")
        self.codex_home(os.path.join(sbx, ".codex"))
        rc, out = self.refresh(self.env(sbx, CODEX_HOME=os.path.join(sbx, ".codex"),
                                        FLEET_CONFIG_DIR=os.path.join(sbx, ".config", "fleet")))
        self.assertEqual(rc, 0, out)
        with open(os.path.join(sbx, ".codex", "AGENTS.md")) as f:
            self.assertNotIn(STALE, f.read(), out)
        self.assertIn(STALE, self.live_agents())

    def test_dry_run_warns_and_writes_nothing(self):
        before = tree(self.login)
        rc, out = self.refresh(self.lane_env(), "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("issue #615", out)
        self.assertEqual(tree(self.login), before, out)

    def test_passwd_login_home_is_what_the_guard_protects(self):
        """No FLEET_LOGIN_HOME: the guard reads the passwd home, the path a real lane takes. A dry run only, with the
        override at a path under the real login home that never exists, so nothing real can be written or read."""
        import pwd
        login = pwd.getpwuid(os.getuid()).pw_dir
        never = os.path.join(login, ".tafk-test-615-never-created", os.path.basename(self.t))
        env = self.env(self.scratch, CODEX_HOME=never)
        del env["FLEET_LOGIN_HOME"]
        rc, out = self.refresh(env, "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("CODEX_HOME", out)
        self.assertIn("issue #615", out)
        self.assertFalse(os.path.exists(never), out)
        self.assertFalse(os.path.exists(os.path.dirname(never)), out)


if __name__ == "__main__":
    unittest.main()
