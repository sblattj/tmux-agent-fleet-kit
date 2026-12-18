"""Issue #855: 24-bit color for xterm-256color viewers (mosh, Blink).

Two parts: `fleet remote`'s attach command runs tmux under `env COLORTERM=truecolor` (tmux 3.6+ reads it as RGB), and
roles.toml tmux_rgb = "on" (opt-in, lib/fleet_tmux_rgb.py, fleet desks up) appends xterm-256color:RGB to the fleet
server's terminal-features.

Every tmux server here is a private one: its own -L socket, or (for the shared-server case, no FLEET_TMUX_SOCKET) the
default socket under a mktemp TMUX_TMPDIR with TMUX unset, so the caller's own tmux server is never reached. Servers
start with -f /dev/null. The client tests attach a real tmux client in a pty with TERM=xterm-256color and no COLORTERM
(what mosh-server gives the command), then read that client's #{client_termfeatures} and count the 24-bit SGR
escapes tmux sends it.

Run: python3 -m unittest test/test_tmux_rgb.py
"""
import os
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
HELPER = os.path.join(LIB, "fleet_tmux_rgb.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

REAL_TMUX = shutil.which("tmux") or "tmux"
ENTRY = "xterm-256color:RGB"
# a pane that prints one 24-bit orange and one 24-bit mint, then waits
PAINT = "sh -c 'printf \"\\033[38;2;255;100;0mORANGE\\033[0m \\033[38;2;17;200;140mMINT\\033[0m\\n\"; exec sleep 600'"
RGB_SGR = re.compile(rb"\x1b\[[0-9;:]*38[;:]2[;:]")


def tmux_version():
    try:
        out = subprocess.run([REAL_TMUX, "-V"], capture_output=True, text=True).stdout
    except OSError:
        return (0, 0)
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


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
        # #913: what an earlier run killed with KILL left behind (its scratch dir and its /tmp TMUX_TMPDIR)
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tafk-rgb-*"), "tafk-rgb")
        reap_dead_owners("/tmp/rgb-*", "tafk-rgb")  # #913
        self.tmp = tempfile.mkdtemp(prefix="tafk-rgb-")
        self.sock = "tafk-rgb-%d" % os.getpid()
        self.config = os.path.join(self.tmp, "config")
        os.makedirs(self.config)
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "TMUX_PANE", "CODEX_HOME", "COLORTERM") and not k.startswith("FLEET_")}
        self.tmuxdir = tempfile.mkdtemp(prefix="rgb-", dir="/tmp")
        os.makedirs(os.path.join(self.tmp, "home"))
        env.update(HOME=os.path.join(self.tmp, "home"), TMUX_TMPDIR=self.tmuxdir, FLEET_CONFIG_DIR=self.config,
                   FLEET_STATE=os.path.join(self.tmp, "state"),
                   FLEET_TMUX_SESSION="rgbfleet", PYTHONDONTWRITEBYTECODE="1")
        self.env = env
        guard_own_tmux(self.sock, self.tmuxdir, [self.tmp, self.tmuxdir])  # #913: TERM, HUP, INT or exit
        guard_own_tmux("default", self.tmuxdir)  # #913: the shared-server case
        self.servers = []
        self.clients = []

    def tearDown(self):
        for pid, fd in self.clients:
            os.close(fd)  # first: on macOS a client with output nobody read never finishes exiting while the pty is open
            try:
                os.kill(pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            if not wait_for(lambda: os.waitpid(pid, os.WNOHANG)[0]):
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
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

    def start(self, sock="", session="rgbfleet", cmd="cat"):
        sock = self.sock if sock == "" else sock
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

    def features(self, sock=""):
        """terminal-features exactly as tmux lists it."""
        return self.tm("show-options", "-s", "terminal-features", sock=sock)

    def entries(self, sock=""):
        return [line for line in self.features(sock).splitlines() if line.split(" ", 1)[-1] == ENTRY]

    def attach(self, argv, extra_env=None):
        """A tmux client in a pty, TERM=xterm-256color and no COLORTERM unless extra_env sets it, as mosh-server
        runs the attach command. Returns (pid, fd)."""
        env = dict(self.env, TERM="xterm-256color")
        env.pop("COLORTERM", None)
        env.update(extra_env or {})
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        import fcntl
        import struct
        import termios
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 20, 80, 0, 0))
        self.clients.append((pid, fd))
        return pid, fd

    def read_client(self, fd, until, secs=8.0):
        """Bytes tmux sent the client, read until UNTIL(bytes) holds or SECS pass."""
        buf = b""
        end = time.time() + secs
        while time.time() < end and not until(buf):
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                try:
                    d = os.read(fd, 65536)
                except OSError:
                    break
                if not d:
                    break
                buf += d
        return buf

    def client_features(self):
        """#{client_termfeatures} of the one attached client, once tmux lists it."""
        got = wait_for(lambda: self.tm("list-clients", "-F", "#{client_termfeatures}", check=False))
        return got.split(",") if got else []


class Helper(Base):
    """lib/fleet_tmux_rgb.py on a fleet server of its own."""

    def test_fresh_server_has_no_rgb_for_xterm_256color(self):
        """The red case of #855: a stock server gives an xterm-256color client no RGB."""
        self.start()
        self.assertEqual(self.entries(), [])

    def test_default_off_changes_nothing(self):
        self.start()
        before = self.features()
        self.assertEqual(self.helper("apply"), "")  # default off with nothing of the kit's says nothing
        self.assertEqual(self.features(), before)
        self.assertEqual(self.tm("show-options", "-gqv", "@fleet-rgb"), "")

    def test_on_adds_one_entry_and_marks_it(self):
        self.start()
        out = self.helper("apply", roles='tmux_rgb = "on"\n')
        self.assertIn("OK tmux RGB on the fleet server", out)
        self.assertEqual(len(self.entries()), 1, self.features())
        self.assertEqual(self.tm("show-options", "-gqv", "@fleet-rgb"), ENTRY)

    def test_on_is_idempotent(self):
        self.start()
        self.helper("apply", "--want", "on")
        once = self.features()
        self.helper("apply", "--want", "on")
        self.assertEqual(self.features(), once)
        self.assertEqual(len(self.entries()), 1)

    def test_dry_run_changes_nothing(self):
        self.start()
        before = self.features()
        out = self.helper("apply", "--dry-run", "--want", "on")
        self.assertIn("would run: tmux set-option -sa terminal-features xterm-256color:RGB", out)
        self.assertEqual(self.features(), before)

    def test_off_takes_out_only_the_kits_entry(self):
        self.start()
        before = self.features()
        self.helper("apply", "--want", "on")
        out = self.helper("apply", "--want", "off")
        self.assertIn("OK tmux RGB off", out)
        self.assertEqual(self.features(), before)
        self.assertEqual(self.tm("show-options", "-gqv", "@fleet-rgb"), "")

    def test_off_keeps_other_entries_added_after(self):
        self.start()
        self.helper("apply", "--want", "on")
        self.tm("set-option", "-sa", "terminal-features", "screen*:title")
        self.helper("apply", "--want", "off")
        self.assertEqual(self.entries(), [])
        self.assertIn("screen*:title", self.features())

    def test_human_entry_is_kept(self):
        self.start()
        self.tm("set-option", "-sa", "terminal-features", ENTRY)
        self.assertIn("(yours)", self.helper("apply", "--want", "on"))
        self.assertEqual(len(self.entries()), 1)
        self.assertIn("the kit set none", self.helper("apply", "--want", "off"))
        self.assertEqual(len(self.entries()), 1)

    def test_status(self):
        self.start()
        self.assertIn(": none", self.helper("status"))
        self.helper("apply", "--want", "on")
        self.assertIn(": the kit's", self.helper("status"))

    def test_no_server_is_a_no_op(self):
        self.assertIn("no fleet tmux server", self.helper("apply", "--want", "on"))

    def test_bad_roles_file_is_the_kit_default_without_a_warning(self):
        self.start()
        self.write_roles("tmux_rgb = [\n")
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock)
        p = subprocess.run([sys.executable, HELPER, "apply"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertEqual(self.entries(), [])


class Client(Base):
    """A real tmux client attached as a mosh viewer: TERM=xterm-256color, and COLORTERM only as the attach line sets it."""

    def test_opt_in_gives_an_xterm_256color_client_rgb(self):
        self.start(cmd=PAINT)
        self.helper("apply", "--want", "on")
        self.attach(self.tmux_argv(self.sock) + ["attach", "-t", "rgbfleet"])
        self.assertIn("RGB", self.client_features())

    def test_without_opt_in_or_colorterm_the_client_has_no_rgb(self):
        """The control: what a mosh viewer got before #855."""
        self.start(cmd=PAINT)
        _, fd = self.attach(self.tmux_argv(self.sock) + ["attach", "-t", "rgbfleet"])
        self.assertNotIn("RGB", self.client_features())
        buf = self.read_client(fd, lambda b: b"MINT" in b)
        self.assertIn(b"MINT", buf)
        self.assertEqual(len(RGB_SGR.findall(buf)), 0, buf[-400:])

    @unittest.skipIf(tmux_version() < (3, 6), "tmux reads COLORTERM as an RGB hint from 3.6 on")
    def test_printed_attach_command_gives_rgb_and_24_bit_escapes(self):
        """Run the exact command `fleet remote attach-line` prints after its --, as mosh-server would: no shell."""
        self.start(cmd=PAINT)
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="rgbfleet",
                   FLEET_REMOTE_IP="192.0.2.10")
        p = subprocess.run([FLEET, "remote", "attach-line", "--ip", "192.0.2.10"], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        line = p.stdout.strip().splitlines()[0]
        cmd = shlex.split(line.split(" -- ", 1)[1])
        self.assertEqual(cmd[:2], ["env", "COLORTERM=truecolor"])
        cmd = [cmd[0], cmd[1], REAL_TMUX, "-f", "/dev/null"] + cmd[3:]  # this test's tmux, its own -L from the line
        self.assertIn("-L", cmd)
        _, fd = self.attach(cmd)
        self.assertIn("RGB", self.client_features())
        buf = self.read_client(fd, lambda b: b"MINT" in b)
        self.assertGreaterEqual(len(RGB_SGR.findall(buf)), 2, buf[-400:])


class Shared(Base):
    """No FLEET_TMUX_SOCKET: terminal-features is server-wide, so the kit sets nothing on the human's default server."""

    def test_shared_server_is_left_alone(self):
        self.start(sock=None)
        before = self.features(sock=None)
        out = self.helper("apply", "--want", "on", shared=True)
        self.assertIn("not set: the fleet shares your default tmux server", out)
        self.assertEqual(self.features(sock=None), before)
        self.assertIn("sets none on a shared tmux server", self.helper("apply", "--want", "off", shared=True))


class Roles(Base):
    def test_default_off(self):
        sys.path.insert(0, LIB)
        import fleet_roles
        self.assertEqual(fleet_roles.resolve("tmux_rgb", settings={})[0], "off")
        self.assertEqual(fleet_roles.KIT_TOP["tmux_rgb"], "off")
        self.assertIn("tmux_rgb", fleet_roles.TOP)

    def test_bad_value_refused(self):
        sys.path.insert(0, LIB)
        import fleet_roles
        settings, findings, _ = fleet_roles.read('tmux_rgb = "maybe"\n')
        self.assertNotIn("tmux_rgb", settings)
        self.assertTrue(any("tmux_rgb" in str(x) for x in findings), findings)
        settings, findings, _ = fleet_roles.read('tmux_rgb = "on"\n')
        self.assertEqual((settings.get("tmux_rgb"), findings), ("on", []))


class DesksUp(Base):
    """fleet desks up calls the helper."""

    def desks_up_dry(self, roles=None):
        if roles is not None:
            self.write_roles(roles)
        env = dict(self.env, FLEET_TMUX_SOCKET=self.sock)
        p = subprocess.run([FLEET, "desks", "up", "--dry-run"], env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def test_default_run_says_and_sets_nothing(self):
        self.start()
        before = self.features()
        out = self.desks_up_dry()
        self.assertNotIn("terminal-features", out)
        self.assertNotIn("tmux RGB", out)
        self.assertEqual(self.features(), before)

    def test_opt_in_dry_run_lists_the_step(self):
        self.start()
        before = self.features()
        out = self.desks_up_dry(roles='tmux_rgb = "on"\n')
        self.assertIn("would run: tmux set-option -sa terminal-features xterm-256color:RGB", out)
        self.assertEqual(self.features(), before)


if __name__ == "__main__":
    unittest.main()
