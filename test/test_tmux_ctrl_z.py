"""Issue #796: Ctrl+Z off in fleet panes on the fleet's own tmux server, prefix + Ctrl+Z still sends one
(lib/fleet_tmux_ctrl_z.py, roles.toml tmux_ctrl_z, fleet desks up).

Every tmux server here is a private one: its own -L socket, or (for the shared-server case, no FLEET_TMUX_SOCKET) the
default socket under a mktemp TMUX_TMPDIR with TMUX unset, so the caller's own tmux server is never reached. Servers
start with -f /dev/null. The key tests type through a real attached client: an outer private server's pane runs
`tmux attach` to the fleet server, and send-keys goes to the outer pane, so the keys pass tmux's key tables the way a
human's keystrokes do. The fleet pane runs `stty -isig; cat -v`, so a Ctrl+Z that reaches it shows as ^Z.

Run: python3 -m unittest test/test_tmux_ctrl_z.py
"""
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
HELPER = os.path.join(LIB, "fleet_tmux_ctrl_z.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
from fleet_tmux_keys import table_key  # noqa: E402

ROOT_LINE = "bind-key -T root C-z display-message \"Ctrl+Z is off (prefix + Ctrl+Z sends it)\""
PREFIX_LINE = "bind-key -T prefix C-z send-keys C-z"
CATV = "sh -c 'stty -isig; exec cat -v'"
# the test's own reads go to the real tmux by absolute path, so the 3.7c stand-in below reaches only the helper
REAL_TMUX = shutil.which("tmux") or "tmux"
SHIM = os.path.join(ROOT, "test", "stubs", "tmux-listkeys-37c")


def table_line(listing, table, key="C-z"):
    """The line of a whole `list-keys` listing that binds KEY in TABLE, whitespace folded, or "". tmux 3.7c prints
    nothing for any filtered `list-keys -T <table> <key>` even while the key is bound (#809, #810), so no read here
    asks tmux for one key; the kit's own reader picks the line."""
    return table_key(listing, table, key)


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
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tafk-cz-*"), "tafk-cz")  # #913
        reap_dead_owners("/tmp/cz-*", "tafk-cz")  # #913
        self.tmp = tempfile.mkdtemp(prefix="tafk-cz-")
        self.sock = "tafk-cz-%d" % os.getpid()
        self.config = os.path.join(self.tmp, "config")
        os.makedirs(self.config)
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "TMUX_PANE", "CODEX_HOME") and not k.startswith("FLEET_")}
        # a short TMUX_TMPDIR of its own: run_all's TMPDIR is too long for a tmux socket path
        self.tmuxdir = tempfile.mkdtemp(prefix="cz-", dir="/tmp")
        os.makedirs(os.path.join(self.tmp, "home"))
        env.update(HOME=os.path.join(self.tmp, "home"), TMUX_TMPDIR=self.tmuxdir, FLEET_CONFIG_DIR=self.config,
                   FLEET_STATE=os.path.join(self.tmp, "state"),
                   FLEET_TMUX_SESSION="czfleet", PYTHONDONTWRITEBYTECODE="1")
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
        return [REAL_TMUX, "-f", "/dev/null"] + (["-L", sock] if sock else [])

    def tm(self, *args, sock="", check=True):
        sock = self.sock if sock == "" else sock
        p = subprocess.run(self.tmux_argv(sock) + list(args), env=self.env, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AssertionError("tmux %s: %s" % (args, p.stderr))
        return p.stdout.rstrip("\n")

    def start(self, sock="", session="czfleet", cmd="cat"):
        sock = self.sock if sock == "" else sock
        if sock != self.sock:  # the outer pane's server or the default one: self.sock is guarded in setUp
            guard_own_tmux(sock or "default", self.tmuxdir)  # #913
        self.tm("new-session", "-d", "-s", session, "-x", "80", "-y", "20", cmd, sock=sock)
        if sock not in self.servers:
            self.servers.append(sock)

    def write_roles(self, roles):
        with open(os.path.join(self.config, "roles.toml"), "w") as f:
            f.write(roles)

    def helper(self, *args, shared=False, roles=None):
        env = dict(self.env)
        if not shared:
            env["FLEET_TMUX_SOCKET"] = self.sock
        if roles is not None:
            self.write_roles(roles)
        p = subprocess.run([sys.executable, HELPER, *args], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout.strip()

    def key(self, table, sock=""):
        p = subprocess.run(self.tmux_argv(self.sock if sock == "" else sock) + ["list-keys"],
                           env=self.env, capture_output=True, text=True)
        return table_line(p.stdout, table) if p.returncode == 0 else ""

    def opt(self, name, sock=""):
        return self.tm("show-options", "-gqv", name, sock=sock)


class Dedicated(Base):
    """A fleet on a socket of its own (FLEET_TMUX_SOCKET): the bindings go in."""

    def test_fresh_server_has_stock_bindings(self):
        """The red case of #796: a fresh fleet server lets Ctrl+Z through and has suspend-client on prefix C-z."""
        self.start()
        self.assertEqual(self.key("root"), "")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")

    def test_binds_root_and_prefix(self):
        self.start()
        out = self.helper("apply")
        self.assertIn("OK tmux Ctrl+Z block on the fleet server", out)
        self.assertEqual(self.key("root"), ROOT_LINE)
        self.assertEqual(self.key("prefix"), PREFIX_LINE)
        self.assertEqual((self.opt("@fleet-ctrl-z"), self.opt("@fleet-ctrl-z-prefix")), (ROOT_LINE, PREFIX_LINE))
        self.assertEqual(self.opt("@fleet-ctrl-z-prefix-was"), "suspend-client")
        notes = self.tm("list-keys", "-N")  # the key help (prefix ?) lists both
        self.assertIn("Ctrl+Z is off in fleet panes (#796)", notes)
        self.assertIn("send a real Ctrl+Z to the pane (#796)", notes)

    def attached(self):
        """Start the fleet pane on cat -v and an outer client attached to it; returns the outer server's name."""
        self.start(cmd=CATV)
        outer = self.sock + "-o"
        attach = "sh -c 'env -u TMUX tmux -f /dev/null -L %s attach -t czfleet'" % self.sock
        self.start(sock=outer, session="outer", cmd=attach)
        self.assertTrue(wait_for(lambda: self.tm("list-clients").strip()), "the outer pane never attached")
        return outer

    def pane_line(self, marker):
        return wait_for(lambda: next((ln for ln in self.tm("capture-pane", "-p", "-t", "=czfleet:").splitlines()
                                      if marker in ln), ""))

    def test_plain_ctrl_z_is_off_through_a_real_client(self):
        outer = self.attached()
        self.helper("apply")
        self.tm("send-keys", "-t", "outer", "a", "C-z", "b", "Enter", sock=outer)
        line = self.pane_line("b")
        self.assertEqual(line.strip(), "ab", "a plain Ctrl+Z must not reach the pane")

    def test_prefix_ctrl_z_sends_one_through_a_real_client(self):
        outer = self.attached()
        self.helper("apply")
        self.tm("send-keys", "-t", "outer", "a", "C-b", "C-z", "b", "Enter", sock=outer)
        line = self.pane_line("b")
        self.assertEqual(line.strip(), "a^Zb", "prefix + Ctrl+Z must send exactly one Ctrl+Z to the pane")

    def test_control_without_the_block_ctrl_z_reaches_the_pane(self):
        """The control: with no kit binding the same keys put a Ctrl+Z in the pane, so the test above can fail."""
        outer = self.attached()
        self.tm("send-keys", "-t", "outer", "a", "C-z", "b", "Enter", sock=outer)
        self.assertEqual(self.pane_line("b").strip(), "a^Zb")

    def test_idempotent(self):
        self.start()
        self.helper("apply")
        before = (self.key("root"), self.key("prefix"), self.opt("@fleet-ctrl-z"), self.opt("@fleet-ctrl-z-prefix"),
                  self.opt("@fleet-ctrl-z-prefix-was"))
        self.assertIn("OK tmux Ctrl+Z block", self.helper("apply"))
        self.assertEqual((self.key("root"), self.key("prefix"), self.opt("@fleet-ctrl-z"),
                          self.opt("@fleet-ctrl-z-prefix"), self.opt("@fleet-ctrl-z-prefix-was")), before)
        self.assertIn("already on", self.helper("apply", "--dry-run"))

    def test_dry_run_changes_nothing(self):
        self.start()
        out = self.helper("apply", "--dry-run")
        self.assertIn("would run: tmux bind-key -N 'fleet: send a real Ctrl+Z to the pane (#796)' -T prefix C-z "
                      "send-keys C-z", out)
        self.assertIn("display-message 'Ctrl+Z is off (prefix + Ctrl+Z sends it)'", out)
        self.assertEqual(self.key("root"), "")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")

    def test_off_restores_stock(self):
        self.start()
        self.helper("apply")
        out = self.helper("apply", roles='tmux_ctrl_z = "off"\n')
        self.assertIn("OK tmux Ctrl+Z block off", out)
        self.assertEqual(self.key("root"), "")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")
        self.assertEqual((self.opt("@fleet-ctrl-z"), self.opt("@fleet-ctrl-z-prefix")), ("", ""))
        self.assertIn("the kit set none", self.helper("apply", roles='tmux_ctrl_z = "off"\n'))  # again: nothing

    def test_off_restores_an_unbound_prefix(self):
        self.start()
        self.tm("unbind-key", "-T", "prefix", "C-z")
        self.helper("apply")
        self.assertEqual(self.key("prefix"), PREFIX_LINE)
        self.helper("apply", "--want", "off")
        self.assertEqual((self.key("root"), self.key("prefix")), ("", ""))

    def test_human_root_binding_is_kept(self):
        self.start()
        self.tm("bind-key", "-n", "C-z", "send-keys", "C-z")
        out = self.helper("apply")
        self.assertIn("kept", out)
        self.assertEqual(self.key("root"), "bind-key -T root C-z send-keys C-z")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")  # neither key touched
        self.assertEqual(self.opt("@fleet-ctrl-z"), "")
        self.assertIn("the kit set none", self.helper("apply", roles='tmux_ctrl_z = "off"\n'))
        self.assertEqual(self.key("root"), "bind-key -T root C-z send-keys C-z")

    def test_human_prefix_binding_is_kept(self):
        self.start()
        self.tm("bind-key", "-T", "prefix", "C-z", "last-window")
        out = self.helper("apply")
        self.assertIn("prefix + Ctrl+Z is already bound", out)
        self.assertEqual(self.key("root"), "")  # no block without the kit's way to send a real Ctrl+Z
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z last-window")

    def test_human_rebind_after_the_kit_is_theirs(self):
        self.start()
        self.helper("apply")
        self.tm("bind-key", "-n", "C-z", "display-message", "mine")
        self.assertIn("kept", self.helper("apply"))
        self.assertEqual(self.key("root"), "bind-key -T root C-z display-message mine")
        self.helper("apply", roles='tmux_ctrl_z = "off"\n')  # off takes out only what is still the kit's
        self.assertEqual(self.key("root"), "bind-key -T root C-z display-message mine")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")

    def test_status(self):
        self.start()
        self.assertIn("tmux Ctrl+Z: unbound (none); prefix + Ctrl+Z: bind-key -T prefix C-z suspend-client (stock)",
                      self.helper("status"))
        self.helper("apply")
        st = self.helper("status")
        self.assertIn("(the kit's); prefix + Ctrl+Z: %s (the kit's)" % PREFIX_LINE, st)

    def test_bad_roles_file_is_the_kit_default_without_a_warning(self):
        self.start()
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock)
        self.write_roles('tmux_ctrl_z = "nope"\n')
        p = subprocess.run([sys.executable, HELPER, "apply"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stderr), (0, ""))  # fleet desks up already warns once for a bad file
        self.assertIn("OK tmux Ctrl+Z block", p.stdout)

    def test_no_server_is_a_no_op(self):
        self.assertIn("no fleet tmux server running", self.helper("apply"))


class Tmux37c(Base):
    """Issue #809: tmux 3.7c prints nothing for `list-keys -T root C-z` and exits 0 although C-z is bound. The helper
    runs under test/stubs/tmux-listkeys-37c (first on PATH as tmux), which gives that output shape on any tmux; the
    test's own reads go to the real tmux. NoShim below runs the same cases on the real tmux as the control."""
    shim = True

    def setUp(self):
        super().setUp()
        if self.shim:
            bindir = os.path.join(self.tmp, "shim")
            os.makedirs(bindir)
            os.symlink(SHIM, os.path.join(bindir, "tmux"))
            self.env.update(PATH=bindir + os.pathsep + self.env.get("PATH", ""), CZ_REAL_TMUX=REAL_TMUX)

    def start_with_conf(self, conf):
        path = os.path.join(self.tmp, "tmux.conf")
        with open(path, "w") as f:
            f.write(conf)
        subprocess.run([REAL_TMUX, "-f", path, "-L", self.sock, "new-session", "-d", "-s", "czfleet", "cat"],
                       env=self.env, check=True)
        self.servers.append(self.sock)

    def test_a_user_c_z_from_tmux_conf_is_kept(self):
        self.start_with_conf("bind-key -n C-z display-message mine\n")
        out = self.helper("apply")
        self.assertIn("kept off: Ctrl+Z is already bound", out)
        self.assertNotIn("WARN", out)
        self.assertEqual(self.key("root"), "bind-key -T root C-z display-message mine")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")

    def test_block_is_confirmed_and_marked_then_off_takes_it_out(self):
        self.start()
        out = self.helper("apply")
        self.assertIn("OK tmux Ctrl+Z block on the fleet server", out)
        self.assertNotIn("not confirmed", out)
        self.assertEqual((self.opt("@fleet-ctrl-z"), self.opt("@fleet-ctrl-z-prefix")), (ROOT_LINE, PREFIX_LINE))
        self.assertIn("already on", self.helper("apply", "--dry-run"))
        self.assertIn("(the kit's); prefix + Ctrl+Z: %s (the kit's)" % PREFIX_LINE, self.helper("status"))
        self.assertIn("OK tmux Ctrl+Z block off", self.helper("apply", roles='tmux_ctrl_z = "off"\n'))
        self.assertEqual(self.key("root"), "")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")

    def bitten(self, root=("display-message", "Ctrl+Z is off (prefix + Ctrl+Z sends it)")):
        """What v1.0.27 left on a 3.7c server: both kit bindings, @fleet-ctrl-z-prefix-was set but empty (that run read
        the stock prefix suspend-client as unbound too), no line markers."""
        self.start()
        self.tm("bind-key", "-N", "fleet: send a real Ctrl+Z to the pane (#796)", "-T", "prefix", "C-z", "send-keys",
                "C-z")
        self.tm("set-option", "-g", "@fleet-ctrl-z-prefix-was", "")
        self.tm("bind-key", "-N", "fleet: Ctrl+Z is off in fleet panes (#796)", "-T", "root", "C-z", *root)

    def test_a_server_bound_before_the_fix_is_adopted_and_off_takes_it_out(self):
        self.bitten()
        out = self.helper("apply")
        self.assertIn("OK tmux Ctrl+Z block on the fleet server", out)
        marks = [self.opt(m) for m in ("@fleet-ctrl-z", "@fleet-ctrl-z-prefix", "@fleet-ctrl-z-prefix-was")]
        self.assertEqual(marks, [ROOT_LINE, PREFIX_LINE, "suspend-client"])
        self.assertIn("OK tmux Ctrl+Z block off", self.helper("apply", roles='tmux_ctrl_z = "off"\n'))
        self.assertEqual(self.key("root"), "")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")

    def test_off_straight_on_a_server_bound_before_the_fix(self):
        self.bitten()
        self.assertIn("OK tmux Ctrl+Z block off", self.helper("apply", roles='tmux_ctrl_z = "off"\n'))
        self.assertEqual(self.key("root"), "")
        self.assertEqual(self.key("prefix"), "bind-key -T prefix C-z suspend-client")
        self.assertEqual(self.tm("show-options", "-gq", "@fleet-ctrl-z-prefix-was"), "")  # every marker gone

    def test_a_user_root_c_z_is_never_adopted(self):
        self.bitten(root=("display-message", "mine"))
        self.assertIn("kept off: Ctrl+Z is already bound", self.helper("apply"))
        self.helper("apply", roles='tmux_ctrl_z = "off"\n')
        self.assertEqual(self.key("root"), "bind-key -T root C-z display-message mine")


class NoShim(Tmux37c):
    """The control: the same cases on the real tmux, so the shim is the one factor that differs."""
    shim = False


class Shared(Base):
    """No FLEET_TMUX_SOCKET: key tables are server-wide, so the kit binds nothing on the human's default server."""

    def test_shared_server_is_left_alone(self):
        self.start(sock=None)
        out = self.helper("apply", shared=True)
        self.assertIn("not set: the fleet shares your default tmux server", out)
        self.assertEqual(self.key("root", sock=None), "")
        self.assertEqual(self.key("prefix", sock=None), "bind-key -T prefix C-z suspend-client")
        self.assertIn("sets none on a shared tmux server", self.helper("apply", "--want", "off", shared=True))


class Roles(Base):
    def test_default_block_and_off(self):
        sys.path.insert(0, LIB)
        import fleet_roles
        self.assertEqual(fleet_roles.resolve("tmux_ctrl_z", settings={})[0], "block")
        self.assertEqual(fleet_roles.KIT_TOP["tmux_ctrl_z"], "block")
        self.assertIn("tmux_ctrl_z", fleet_roles.TOP)

    def test_bad_value_refused(self):
        sys.path.insert(0, LIB)
        import fleet_roles
        settings, findings, _ = fleet_roles.read('tmux_ctrl_z = "nope"\n')
        self.assertNotIn("tmux_ctrl_z", settings)
        self.assertTrue(any("tmux_ctrl_z" in str(x) for x in findings), findings)
        settings, findings, _ = fleet_roles.read('tmux_ctrl_z = "off"\n')
        self.assertEqual((settings.get("tmux_ctrl_z"), findings), ("off", []))


class DesksUp(Base):
    """fleet desks up calls the helper (dry run: it prints the tmux steps and changes nothing)."""

    def desks_up_dry(self, roles=None):
        if roles is not None:
            self.write_roles(roles)
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock)
        p = subprocess.run([FLEET, "desks", "up", "--dry-run"], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def test_dry_run_lists_the_step(self):
        self.start()
        out = self.desks_up_dry()
        self.assertIn("would run: tmux bind-key -N 'fleet: send a real Ctrl+Z to the pane (#796)' -T prefix C-z "
                      "send-keys C-z", out)
        self.assertEqual(self.key("root"), "")
        self.assertIn("the kit set none", self.desks_up_dry(roles='tmux_ctrl_z = "off"\n'))


if __name__ == "__main__":
    unittest.main()
