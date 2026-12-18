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
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
sys.path.insert(0, LIB)
from fleet_tmux_keys import table_key  # noqa: E402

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
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tafk-p2-*"), "tafk-p2")  # #913
        reap_dead_owners("/tmp/p2-*", "tafk-p2")  # #913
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
        guard_own_tmux(self.sock, self.tmuxdir, [self.tmp, self.tmuxdir])  # #913: TERM, HUP, INT or exit stops it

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
        if sock != self.sock:  # the outer pane's server or the default one: self.sock is guarded in setUp
            guard_own_tmux(sock or "default", self.tmuxdir)  # #913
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
        # the whole listing: tmux 3.7c prints nothing for any filtered `list-keys -T prefix <key>` (#810)
        p = subprocess.run(self.tmux_argv(self.sock if sock == "" else sock) + ["list-keys"],
                           env=self.env, capture_output=True, text=True)
        return table_key(p.stdout, "prefix", "`") if p.returncode == 0 else ""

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


class Tmux37c(Dedicated):
    """Issue #810: tmux 3.7c prints nothing for any filtered `list-keys -T prefix <key>` and exits 0 although the key is
    bound. Every Dedicated case again with test/stubs/tmux-listkeys-37c first on PATH as tmux, which gives that output
    shape on any tmux: a backtick the human bound stays theirs, and the kit still sees its own send-prefix -2."""

    def setUp(self):
        super().setUp()
        bindir = os.path.join(self.tmp, "shim")
        os.makedirs(bindir)
        os.symlink(os.path.join(ROOT, "test", "stubs", "tmux-listkeys-37c"), os.path.join(bindir, "tmux"))
        # the real tmux past every pr-shim dir: in a lane the first tmux is the kit's tmux guard, which drops itself
        # from PATH, so inside the outer pane it would fall back to this stub and the two exec each other (#825)
        real = os.pathsep.join(d for d in self.env.get("PATH", "").split(os.pathsep)
                               if os.path.basename(d.rstrip("/")) != "pr-shim")
        self.env.update(PATH=bindir + os.pathsep + self.env.get("PATH", ""),
                        CZ_REAL_TMUX=shutil.which("tmux", path=real) or "tmux")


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


class Grouped(Base):
    """#684: on a shared server, sessions grouped with the fleet session (a second client's `new-session -t fleet`)
    get the backtick too, made before or after the apply; ungrouped sessions never do; off takes out only the kit's."""

    OFF = 'tmux_prefix2 = "off"\n'

    def group(self, name, fleet="p2fleet"):
        self.tm("new-session", "-d", "-s", name, "-t", fleet, sock=None)

    def hooks(self):
        return self.tm("show-hooks", "-g", "session-created", sock=None, check=False)

    def test_grouped_before_apply(self):
        self.start(sock=None)
        self.group("phone")
        self.start(sock=None, session="mine")  # ungrouped control
        out = self.helper("apply", shared=True)
        self.assertEqual(self.opt("-t", "=p2fleet:", sock=None), "`")
        self.assertEqual(self.opt("-t", "=phone:", sock=None), "`", "a session grouped before the apply has no prefix2")
        self.assertEqual(self.opt("-t", "=phone:", name="@fleet-prefix2", sock=None), "`")
        self.assertEqual(self.opt("-t", "=mine:", sock=None), "")
        self.assertEqual(self.opt("-g", sock=None), "None")
        self.assertIn("1 grouped session (phone)", out)

    def test_grouped_after_apply_gets_it_from_the_hook(self):
        self.start(sock=None)
        self.helper("apply", shared=True)
        self.group("tablet")  # a later attach: the hook, not a second apply
        self.start(sock=None, session="later")  # ungrouped, also after: the hook leaves it alone
        self.assertEqual(wait_for(lambda: self.opt("-t", "=tablet:", sock=None) == "`"), True,
                         "a session grouped after the apply never got the backtick prefix2")
        self.assertEqual(self.opt("-t", "=tablet:", name="@fleet-prefix2", sock=None), "`")
        self.assertEqual(self.opt("-t", "=later:", sock=None), "")
        self.assertEqual(self.opt("-t", "=later:", name="@fleet-prefix2", sock=None), "")
        self.assertIn("@fleet-prefix2", self.hooks())
        self.assertIn("tablet ` (the kit's)", self.helper("status", shared=True))
        self.helper("apply", shared=True)  # idempotent: still one kit hook entry
        self.assertEqual(self.hooks().count("@fleet-prefix2"), 1)

    def test_an_attached_grouped_client_types_with_the_backtick_prefix(self):
        """The reported path: after the apply, a second client attaches with `new-session -t fleet` (the outer pane is
        that client), and backtick twice then x types exactly one backtick before the x in the shared window."""
        self.start(sock=None)
        self.helper("apply", shared=True)
        outer = self.sock + "-outer"
        attach = "sh -c 'env -u TMUX tmux -f /dev/null new-session -s tablet -t p2fleet'"
        self.start(sock=outer, session="outer", cmd=attach)
        self.assertTrue(wait_for(lambda: "tablet" in self.tm("list-clients", "-F", "#{client_session}", sock=None)),
                        "the outer pane never attached a grouped session")
        self.assertEqual(wait_for(lambda: self.opt("-t", "=tablet:", sock=None) == "`"), True)
        self.tm("send-keys", "-t", "outer", "`", "`", "x", "Enter", sock=outer)
        line = wait_for(lambda: next((ln for ln in self.tm("capture-pane", "-p", "-t", "=p2fleet:", sock=None)
                                      .splitlines() if "x" in ln), ""))
        self.assertEqual(line.strip(), "`x", "two backticks in a grouped session must type exactly one")

    def test_a_kit_hook_for_another_group_is_replaced(self):
        self.start(sock=None, session="oldname")
        self.env["FLEET_TMUX_SESSION"] = "oldname"
        self.helper("apply", shared=True)
        self.assertIn("==:#{session_group},oldname}", self.hooks())
        self.env["FLEET_TMUX_SESSION"] = "p2fleet"
        self.start(sock=None)
        self.helper("apply", shared=True)
        hooks = self.hooks()
        self.assertEqual(hooks.count("@fleet-prefix2"), 1, hooks)
        self.assertIn("==:#{session_group},p2fleet}", hooks)
        self.assertEqual(self.opt("-g", name="@fleet-prefix2-hook", sock=None), "p2fleet")

    def test_human_prefix2_in_a_grouped_session_is_kept(self):
        self.start(sock=None)
        self.group("phone")
        self.tm("set-option", "-t", "=phone:", "prefix2", "C-a", sock=None)
        out = self.helper("apply", shared=True)
        self.assertEqual(self.opt("-t", "=phone:", sock=None), "C-a")
        self.assertEqual(self.opt("-t", "=phone:", name="@fleet-prefix2", sock=None), "")
        self.assertEqual(self.opt("-t", "=p2fleet:", sock=None), "`")
        self.helper("apply", shared=True, roles=self.OFF)
        self.assertEqual(self.opt("-t", "=phone:", sock=None), "C-a")
        self.assertEqual(self.opt("-t", "=p2fleet:", sock=None), "")
        self.assertIn("kept yours: phone has C-a", out)

    def test_human_hook_kept_and_off_cleans_up(self):
        self.start(sock=None)
        self.tm("set-hook", "-g", "session-created", "set-option @mine yes", sock=None)
        self.group("phone")
        self.helper("apply", shared=True)
        self.group("tablet")
        wait_for(lambda: self.opt("-t", "=tablet:", sock=None) == "`")
        hooks = self.hooks()
        self.assertIn("set-option @mine yes", hooks)
        self.assertIn("@fleet-prefix2", hooks)
        out = self.helper("apply", shared=True, roles=self.OFF)
        self.assertIn("OK tmux prefix2 off", out)
        for name in ("p2fleet", "phone", "tablet"):
            self.assertEqual(self.opt("-t", "=%s:" % name, sock=None), "", name)
            self.assertEqual(self.opt("-t", "=%s:" % name, name="@fleet-prefix2", sock=None), "", name)
        hooks = self.hooks()
        self.assertIn("set-option @mine yes", hooks)  # the human's hook entry stays
        self.assertNotIn("@fleet-prefix2", hooks)
        self.assertEqual(self.opt("-g", name="@fleet-prefix2-hook", sock=None), "")
        self.assertEqual(self.keys(sock=None), "")
        self.group("watch")  # after off: no backtick for a new grouped session
        self.assertEqual(wait_for(lambda: self.opt("-t", "=watch:", name="@mine", sock=None) == "yes"), True)
        self.assertEqual(self.opt("-t", "=watch:", sock=None), "")
        self.assertIn("the kit set none", self.helper("apply", shared=True, roles=self.OFF))

    def test_a_group_name_a_format_cannot_take_gets_no_hook(self):
        self.env["FLEET_TMUX_SESSION"] = "p2,f}"
        self.start(sock=None, session="p2,f}")
        out = self.helper("apply", shared=True)
        self.assertEqual(self.opt("-t", "=p2,f}:", sock=None), "`")
        self.assertNotIn("@fleet-prefix2", self.hooks())
        self.assertIn("no hook for sessions grouped later", out)
        self.helper("apply", shared=True, roles=self.OFF)
        self.assertEqual(self.opt("-t", "=p2,f}:", sock=None), "")

    def test_human_global_prefix2_after_apply_wins_for_later_sessions(self):
        self.start(sock=None)
        self.helper("apply", shared=True)
        self.tm("set-option", "-g", "prefix2", "C-a", sock=None)
        self.group("phone")
        self.tm("set-option", "-t", "=phone:", "@probe", "1", sock=None)  # a command after the hook ran
        self.assertEqual(self.opt("-t", "=phone:", sock=None), "")
        self.assertEqual(self.opt("-t", "=phone:", name="@fleet-prefix2", sock=None), "")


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
