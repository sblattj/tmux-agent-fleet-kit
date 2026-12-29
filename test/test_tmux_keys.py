#!/usr/bin/env python3
"""Issue #810: lib/fleet_tmux_keys.py, the one reader of a single tmux key binding.

tmux 3.7c prints nothing for any filtered `list-keys -T <table> <key>` and exits 0, even while the key is bound, so the
kit reads the whole `list-keys` listing and picks the line itself. Unit cases for the reader and its CLI, then the desk
layout's prefix R (bind_swap, unbind_swap, reapply_snapshot) on a real tmux server of the test's own with
test/stubs/tmux-listkeys-37c first on PATH as tmux, which gives the 3.7c output shape on any tmux; NoShim runs the
same cases on the plain tmux as the control.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
READER = os.path.join(LIB, "fleet_tmux_keys.py")
SHIM = os.path.join(HERE, "stubs", "tmux-listkeys-37c")
REAL_TMUX = shutil.which("tmux") or "tmux"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, HERE)
sys.path.insert(0, LIB)
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
from fleet_tmux_keys import table_key  # noqa: E402

LISTING = """bind-key    -T copy-mode    R                 send-keys -X rectangle-toggle
bind-key    -T prefix       R                 display-message mine
bind-key -r -T prefix       Up                select-pane -U
bind-key    -T prefix       `                 send-prefix -2
bind-key    -T root         WheelUpPane       if-shell -F "#{||:#{alternate_on},#{pane_in_mode}}" { send-keys -M }
"""


class Reader(unittest.TestCase):
    def test_picks_the_table_and_key_and_folds_the_padding(self):
        self.assertEqual(table_key(LISTING, "prefix", "R"), "bind-key -T prefix R display-message mine")
        self.assertEqual(table_key(LISTING, "copy-mode", "R"), "bind-key -T copy-mode R send-keys -X rectangle-toggle")
        self.assertEqual(table_key(LISTING, "prefix", "`"), "bind-key -T prefix ` send-prefix -2")

    def test_a_flag_before_the_table(self):
        self.assertEqual(table_key(LISTING, "prefix", "Up"), "bind-key -r -T prefix Up select-pane -U")

    def test_unbound_is_empty(self):
        self.assertEqual(table_key(LISTING, "prefix", "Z"), "")
        self.assertEqual(table_key(LISTING, "root", "R"), "")
        self.assertEqual(table_key("", "prefix", "R"), "")

    def test_cli_prints_the_line_or_nothing(self):
        def run(*args):
            return subprocess.run([sys.executable, READER, *args], input=LISTING, capture_output=True, text=True)
        p = run("prefix", "R")
        self.assertEqual((p.returncode, p.stdout), (0, "bind-key -T prefix R display-message mine\n"))
        p = run("prefix", "Z")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.assertEqual(run("prefix").returncode, 2)


class Tmux37c(unittest.TestCase):
    shim = True

    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tafk-keys-*"), "tafk-keys")  # #913
        reap_dead_owners("/tmp/keys-*", "tafk-keys")  # #913
        self.tmp = tempfile.mkdtemp(prefix="tafk-keys-")
        self.tmuxdir = tempfile.mkdtemp(prefix="keys-", dir="/tmp")  # a short socket path of its own
        self.sock = "tafk-keys-%d-%s" % (os.getpid(), type(self).__name__.lower())
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "TMUX_PANE", "CODEX_HOME") and not k.startswith("FLEET_")}
        os.makedirs(os.path.join(self.tmp, "home"))
        env.update(HOME=os.path.join(self.tmp, "home"), TMUX_TMPDIR=self.tmuxdir,
                   FLEET_CONFIG_DIR=os.path.join(self.tmp, "config"), FLEET_STATE=os.path.join(self.tmp, "state"),
                   FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="keysfleet", PYTHONDONTWRITEBYTECODE="1")
        if self.shim:
            bindir = os.path.join(self.tmp, "shim")
            os.makedirs(bindir)
            os.symlink(SHIM, os.path.join(bindir, "tmux"))
            env.update(PATH=bindir + os.pathsep + env.get("PATH", ""), CZ_REAL_TMUX=REAL_TMUX)
        self.env = env
        guard_own_tmux(self.sock, self.tmuxdir, [self.tmp, self.tmuxdir])  # #913: TERM, HUP, INT or exit stops it
        self.tm("-f", "/dev/null", "new-session", "-d", "-s", "keysfleet", "-x", "80", "-y", "20", "cat")
        self.addCleanup(self.cleanup)

    def cleanup(self):
        try:
            with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.tmuxdir}):
                os.environ.pop("TMUX", None)
                kill_own_tmux(self.sock)
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)
            shutil.rmtree(self.tmuxdir, ignore_errors=True)

    def tm(self, *args):
        """The test's own reads and writes go to the real tmux by absolute path."""
        p = subprocess.run([REAL_TMUX, "-L", self.sock, *args], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, "tmux %s: %s" % (args, p.stderr))
        return p.stdout.rstrip("\n")

    def key(self):
        return table_key(self.tm("list-keys"), "prefix", "R")

    def layout(self, code):
        """Run CODE in lib/fleet_desk_layout.py's namespace, with t the fleet session's id; prints what CODE prints."""
        script = ("import fleet_desk_layout as d\nt = d.fmt('=keysfleet:', '#{session_id}')\n" + code)
        p = subprocess.run([sys.executable, "-c", script], cwd=LIB, env=self.env, capture_output=True, text=True,
                           timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout.strip()

    def opt(self, name):
        return self.tm("show-options", "-qv", "-t", "keysfleet", name)

    def test_a_prefix_r_the_human_bound_stays_theirs(self):
        self.tm("bind-key", "-T", "prefix", "R", "display-message", "mine")
        self.layout("d.bind_swap(t)")
        self.assertEqual(self.key(), "bind-key -T prefix R display-message mine")
        self.assertEqual(self.opt("@fleet-desk-burn-key"), "taken")
        self.assertEqual(self.layout("print(d.reapply_snapshot(t)['prefix R'])"), "False")

    def test_the_kits_prefix_r_is_seen_and_taken_out(self):
        self.layout("d.bind_swap(t)")
        self.assertIn("swap-route", self.key())
        self.assertEqual(self.opt("@fleet-desk-burn-key"), "1")
        self.assertEqual(self.layout("print(d.reapply_snapshot(t)['prefix R'])"), "True")
        self.layout("d.bind_swap(t)")  # again: still the kit's, not 'taken'
        self.assertEqual(self.opt("@fleet-desk-burn-key"), "1")
        self.layout("d.unbind_swap(t)")
        self.assertEqual(self.key(), "")
        self.assertEqual(self.opt("@fleet-desk-burn-key"), "")


class NoShim(Tmux37c):
    """The control: the same cases on the plain tmux (3.6 answers a filtered read, 3.7c doesn't)."""
    shim = False


if __name__ == "__main__":
    unittest.main()
