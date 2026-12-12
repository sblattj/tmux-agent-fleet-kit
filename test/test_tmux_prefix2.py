"""Issue #647: backtick as the fleet tmux server's second prefix (lib/fleet_tmux_prefix2.py, roles.toml tmux_prefix2).

Every tmux server here is a private one: its own -L socket, or (for the shared-server case, no FLEET_TMUX_SOCKET) the
default socket under a mktemp TMUX_TMPDIR with TMUX unset, so the caller's own tmux server is never reached. Servers
start with -f /dev/null. The literal-backtick test types through a real attached client: an outer private server's
pane runs `tmux attach` to the fleet server, and send-keys goes to the outer pane, so the keys pass tmux's prefix
handling the way a human's keystrokes do.

Run: python3 -m unittest test/test_tmux_prefix2.py
"""
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
HELPER = os.path.join(LIB, "fleet_tmux_prefix2.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import kill_own_tmux  # noqa: E402

NOTE = "fleet: backtick twice types a literal backtick (#647)"


def wait_for(cond, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        got = cond()
        if got:
            return got
        time.sleep(0.05)
    return cond()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tafk-p2-")
        self.sock = "tafk-p2-%d" % os.getpid()
        self.config = os.path.join(self.tmp, "config")
        os.makedirs(self.config)
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "TMUX_PANE", "CODEX_HOME") and not k.startswith("FLEET_")}
        # a short TMUX_TMPDIR of its own: run_all's TMPDIR is too long for a tmux socket path
        self.tmuxdir = tempfile.mkdtemp(prefix="p2-", dir="/tmp")
        os.makedirs(os.path.join(self.tmp, "home"))
        env.update(HOME=os.path.join(self.tmp, "home"), TMUX_TMPDIR=self.tmuxdir, FLEET_CONFIG_DIR=self.config,
                   FLEET_STATE=os.path.join(self.tmp, "state"),
                   FLEET_TMUX_SESSION="p2fleet", PYTHONDONTWRITEBYTECODE="1")
        self.env = env
        self.servers = []

    def tearDown(self):
        # kill_own_tmux (#305) kills by -L name under os.environ's TMUX_TMPDIR, so point it at this test's own dir;
        # the shared-server case's server is the default socket there, `-L default`. A server left behind fails here.
        try:
            with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.tmuxdir}):
                os.environ.pop("TMUX", None)
                kill_own_tmux(*[sock or "default" for sock in self.servers])
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)
            shutil.rmtree(self.tmuxdir, ignore_errors=True)

    def tmux_argv(self, sock):
        return ["tmux", "-f", "/dev/null"] + (["-L", sock] if sock else [])

    def tm(self, *args, sock="", check=True):
        sock = self.sock if sock == "" else sock
        p = subprocess.run(self.tmux_argv(sock) + list(args), env=self.env, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError("tmux %s: %s" % (args, p.stderr))
        return p.stdout.rstrip("\n")

    def start(self, sock="", session="p2fleet", cmd="cat"):
        sock = self.sock if sock == "" else sock
        self.tm("new-session", "-d", "-s", session, "-x", "80", "-y", "20", cmd, sock=sock)
        if sock not in self.servers:
            self.servers.append(sock)

    def helper(self, *args, shared=False, roles=None):
        env = dict(self.env)
        if not shared:
            env["FLEET_TMUX_SOCKET"] = self.sock
        if roles is not None:
            with open(os.path.join(self.config, "roles.toml"), "w") as f:
                f.write(roles)
        p = subprocess.run([sys.executable, HELPER, *args], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout.strip()

    def keys(self, sock=""):
        p = subprocess.run(self.tmux_argv(self.sock if sock == "" else sock) + ["list-keys", "-T", "prefix", "`"],
                           env=self.env, capture_output=True, text=True)
        return " ".join(p.stdout.split()) if p.returncode == 0 else ""

    def opt(self, *scope, name="prefix2", sock=""):
        return self.tm("show-options", *scope, "-qv", name, sock=sock)


class Dedicated(Base):
    """A fleet on a socket of its own (FLEET_TMUX_SOCKET): the option is global."""

    def test_sets_prefix2_and_binding(self):
        self.start()
        self.assertEqual(self.opt("-g"), "None")
        out = self.helper("apply")
        self.assertIn("OK tmux prefix2 backtick on the fleet server", out)
        self.assertEqual(self.opt("-g"), "`")
        self.assertEqual(self.tm("show-options", "-gv", "prefix"), "C-b")  # C-b stays the main prefix
        self.assertEqual(self.opt("-g", name="@fleet-prefix2"), "`")
        self.assertEqual(self.keys(), "bind-key -T prefix ` send-prefix -2")
        self.assertIn(NOTE, self.tm("list-keys", "-N", "-T", "prefix"))  # the key help (prefix ?) lists it

    def test_double_backtick_types_one_literal_backtick(self):
        self.start()
        self.helper("apply")
        outer = self.sock + "-outer"
        attach = "sh -c 'env -u TMUX tmux -f /dev/null -L %s attach -t p2fleet'" % self.sock
        self.start(sock=outer, session="outer", cmd=attach)
        self.assertTrue(wait_for(lambda: self.tm("list-clients").strip()), "the outer pane never attached")
        self.tm("send-keys", "-t", "outer", "`", "`", "x", "Enter", sock=outer)
        line = wait_for(lambda: next((ln for ln in self.tm("capture-pane", "-p", "-t", "=p2fleet:").splitlines()
                                      if "x" in ln), ""))
        self.assertEqual(line.strip(), "`x", "two backticks after the kit's prefix2 must type exactly one")

    def test_idempotent(self):
        self.start()
        self.helper("apply")
        before = (self.opt("-g"), self.keys(), self.tm("list-keys", "-N", "-T", "prefix"))
        out = self.helper("apply")
        self.assertIn("OK tmux prefix2 backtick", out)
        self.assertEqual((self.opt("-g"), self.keys(), self.tm("list-keys", "-N", "-T", "prefix")), before)
        self.assertIn("already on", self.helper("apply", "--dry-run"))

    def test_off_restores(self):
        self.start()
        self.helper("apply")
        out = self.helper("apply", roles='tmux_prefix2 = "off"\n')
        self.assertIn("OK tmux prefix2 off", out)
        self.assertEqual(self.opt("-g"), "None")
        self.assertEqual(self.keys(), "")
        self.assertEqual(self.opt("-g", name="@fleet-prefix2"), "")
        self.assertIn("the kit set none", self.helper("apply", roles='tmux_prefix2 = "off"\n'))  # again: nothing

    def test_human_prefix2_is_kept(self):
        self.start()
        self.tm("set-option", "-g", "prefix2", "C-a")
        out = self.helper("apply")
        self.assertIn("kept", out)
        self.assertEqual(self.opt("-g"), "C-a")
        self.assertEqual(self.keys(), "")
        self.assertEqual(self.opt("-g", name="@fleet-prefix2"), "")
        self.helper("apply", roles='tmux_prefix2 = "off"\n')  # off leaves the human's own alone
        self.assertEqual(self.opt("-g"), "C-a")

    def test_human_backtick_prefix2_and_binding_stay_theirs(self):
        self.start()
        self.tm("set-option", "-g", "prefix2", "`")
        self.tm("bind-key", "-T", "prefix", "`", "send-prefix", "-2")
        self.assertIn("kept", self.helper("apply"))
        self.helper("apply", roles='tmux_prefix2 = "off"\n')
        self.assertEqual(self.opt("-g"), "`")
        self.assertEqual(self.keys(), "bind-key -T prefix ` send-prefix -2")

    def test_human_backtick_binding_is_kept(self):
        self.start()
        self.tm("bind-key", "-T", "prefix", "`", "last-window")
        out = self.helper("apply")
        self.assertIn("bound to something else", out)
        self.assertEqual(self.opt("-g"), "None")  # no prefix2 whose literal backtick can't be typed
        self.assertEqual(self.opt("-g", name="@fleet-prefix2"), "")
        self.assertEqual(self.keys(), "bind-key -T prefix ` last-window")
        self.helper("apply", roles='tmux_prefix2 = "off"\n')
        self.assertEqual(self.opt("-g"), "None")
        self.assertEqual(self.keys(), "bind-key -T prefix ` last-window")

    def test_bad_roles_file_is_the_kit_default_without_a_warning(self):
        self.start()
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock)
        with open(os.path.join(self.config, "roles.toml"), "w") as f:
            f.write('tmux_prefix2 = "nope"\n')
        p = subprocess.run([sys.executable, HELPER, "apply"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stderr), (0, ""))  # fleet desks up already warns once for a bad file
        self.assertIn("OK tmux prefix2 backtick", p.stdout)

    def test_no_server_is_a_no_op(self):
        self.assertIn("no fleet tmux server running", self.helper("apply"))


class Shared(Base):
    """No FLEET_TMUX_SOCKET: the fleet shares the default server (here under a mktemp TMUX_TMPDIR), so only the fleet
    session gets prefix2 and the human's other sessions keep theirs."""

    def test_session_only(self):
        self.start(sock=None)
        self.start(sock=None, session="mine")
        out = self.helper("apply", shared=True)
        self.assertIn("fleet session p2fleet", out)
        self.assertEqual(self.opt("-t", "=p2fleet:", sock=None), "`")
        self.assertEqual(self.opt("-g", sock=None), "None")
        self.assertEqual(self.opt("-t", "=mine:", sock=None), "")
        self.assertEqual(self.keys(sock=None), "bind-key -T prefix ` send-prefix -2")
        self.helper("apply", shared=True, roles='tmux_prefix2 = "off"\n')
        self.assertEqual(self.opt("-t", "=p2fleet:", sock=None), "")
        self.assertEqual(self.keys(sock=None), "")

    def test_human_global_prefix2_is_kept(self):
        self.start(sock=None)
        self.tm("set-option", "-g", "prefix2", "C-a", sock=None)
        self.assertIn("kept", self.helper("apply", shared=True))
        self.assertEqual(self.opt("-t", "=p2fleet:", sock=None), "")
        self.assertEqual(self.keys(sock=None), "")


class Roles(Base):
    def roles(self, *args, text=None):
        env = dict(self.env)
        if text is not None:
            with open(os.path.join(self.config, "roles.toml"), "w") as f:
                f.write(text)
        return subprocess.run([FLEET, "roles", *args], env=env, capture_output=True, text=True, timeout=60)

    def test_default_backtick_and_off(self):
        self.assertEqual(self.roles("get", "tmux_prefix2", "route").stdout, "`\n")
        self.assertEqual(self.roles("get", "tmux_prefix2", "route", text='tmux_prefix2 = "off"\n').stdout, "off\n")

    def test_bad_value_refused(self):
        p = self.roles("check", text='tmux_prefix2 = "C-a"\n')
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("tmux_prefix2", p.stdout + p.stderr)


class DesksUp(Base):
    """fleet desks up calls the helper (dry run: it prints the tmux steps and changes nothing)."""

    def desks_up_dry(self, roles=None):
        if roles is not None:
            with open(os.path.join(self.config, "roles.toml"), "w") as f:
                f.write(roles)
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock)
        p = subprocess.run([FLEET, "desks", "up", "--dry-run"], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def test_dry_run_lists_the_step(self):
        self.start()
        out = self.desks_up_dry()
        self.assertIn("would run: tmux bind-key -N %s -T prefix ` send-prefix -2; tmux set-option -g prefix2 `; "
                      "tmux set-option -g @fleet-prefix2 `" % NOTE, out)
        self.assertEqual(self.opt("-g"), "None")
        self.assertIn("the kit set none", self.desks_up_dry(roles='tmux_prefix2 = "off"\n'))


class FakeCtx:
    def __init__(self, test, socket):
        self.test, self.socket, self.session = test, socket, "p2fleet"

    def run(self, argv, timeout):
        p = subprocess.run(list(map(str, argv)), env=self.test.env, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    def roles(self):
        return {}


class UpdateStep(Base):
    """fleet update's unit (lib/fleet_migration_settings.py TmuxPrefix2): applies once, idempotent, undo takes out what
    it set, nothing without a server."""

    def unit(self, want="`"):
        sys.path.insert(0, LIB)
        settings = importlib.import_module("fleet_migration_settings")
        core = importlib.import_module("fleet_update_migration")
        self.assertIn("fleet_migration_settings:prefix2_units", core.UNIT_MODULES)
        self.assertLess(core.UNIT_MODULES.index("fleet_migration_settings:prefix2_units"),
                        core.UNIT_MODULES.index("fleet_migration_desks:late_units"))
        ctx = FakeCtx(self, self.sock)
        units = settings.prefix2_units(ctx)
        self.assertEqual([u.key for u in units], ["tmux-prefix2"])
        unit = units[0]
        unit.plan = {"want": want}
        return unit

    def test_apply_twice_then_undo(self):
        self.start()
        unit = self.unit()
        self.assertFalse(unit.done())
        unit.apply()
        self.assertTrue(unit.done())
        self.assertIn("OK tmux prefix2 backtick", unit.note())
        state = (self.opt("-g"), self.keys())
        unit.apply()  # a retry after a kill: the same end state
        self.assertTrue(unit.done())
        self.assertEqual((self.opt("-g"), self.keys()), state)
        self.assertEqual(state, ("`", "bind-key -T prefix ` send-prefix -2"))
        unit.undo()
        self.assertTrue(unit.undone())
        self.assertEqual((self.opt("-g"), self.keys()), ("None", ""))

    def test_human_prefix2_kept_and_undo_leaves_it(self):
        self.start()
        self.tm("set-option", "-g", "prefix2", "C-a")
        unit = self.unit()
        unit.apply()
        self.assertTrue(unit.done())
        unit.undo()
        self.assertEqual(self.opt("-g"), "C-a")

    def test_tmux_that_keeps_nothing_warns_not_refuses(self):
        self.start()
        unit = self.unit()
        unit.server = lambda: __import__("fleet_tmux_prefix2").Server(
            self.sock, "p2fleet", run=lambda argv: (0, "", "") if "set-option" in argv or "bind-key" in argv
            else FakeCtx(self, self.sock).run(argv, 10))
        unit.apply()
        self.assertTrue(unit.done())
        self.assertIn("WARN tmux prefix2 not confirmed", unit.note())

    def test_no_server(self):
        unit = self.unit()
        unit.apply()
        self.assertTrue(unit.done())


if __name__ == "__main__":
    unittest.main()
