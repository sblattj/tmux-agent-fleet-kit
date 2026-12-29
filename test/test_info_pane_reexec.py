#!/usr/bin/env python3
"""Issue #813: the info pane picks up a new kit instead of drawing with the lib/ it imported at start.

- Watcher (lib/fleet_info_pane_reexec.py): no try while the kit is unchanged or unreadable; a new kit read the same on
  two ticks is tried once; a passing import check plans an exec with the same python and argv and the view and
  selection in the env; a failing one leaves one note line and is never tried again for that kit; busy() defers.
- the real pane under a pty (no tmux), from a scratch copy of the kit: it writes info-pane.json; with VERSION bumped
  it execs itself (same pid, same argv, the new version in the file) and comes back on view 5; with VERSION unchanged
  it never execs; with a new tree that fails to import it keeps running on the old kit and shows the note.
- fleet doctor's info-pane item: stale with its fix when a live pane runs an older version, ok on this one, nothing
  without a file or with a dead pid.
- `fleet info-pane --after-update` against a stand-in tmux: a pane from before #813 is respawned with its own command
  and the layout's env, one that restarts itself is left alone, another kit's pane is not touched, a failed respawn
  prints "runs ..., restart it", --restart respawns every pane.
- the migration hook runs it for an older updater and not when FLEET_UPDATE_PANES=1 says the updater did.
- `fleet update` (v0.8.1 -> v0.9.0, local bare origin) runs it after the update, and --dry-run says it would.

INFO_PANE_TEST_KIT=<tree> runs the cases against another tree (the red run against the release before the fix).
Nothing here talks to a real tmux server: every tmux is the stand-in, first on PATH.
"""
import json
import os
import fcntl
import pty
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(os.environ.get("INFO_PANE_TEST_KIT") or Path(__file__).resolve().parent.parent).resolve()
sys.path.insert(0, str(KIT / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
try:
    import fleet_info_pane_reexec as reexec  # noqa: E402
except ImportError:
    reexec = None


def need_module(test):
    if reexec is None:
        test.fail("lib/fleet_info_pane_reexec.py is missing: the pane has no way to pick up a new kit")


def wait_for(cond, timeout=30.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = cond()
        if got:
            return got
        time.sleep(step)
    return cond()


def write_exec(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def copy_kit(dst):
    """The kit's tree without .git (so its kit is VERSION alone) and without caches."""
    shutil.copytree(KIT, dst, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    return Path(dst)


def decoy_env(tmp, extra=None):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp / "home"), "TERM": "xterm-256color",
           "LANG": "C.UTF-8", "FLEET_STATE": str(tmp / "state"), "FLEET_CONFIG_DIR": str(tmp / "config"),
           "XDG_STATE_HOME": str(tmp / "xdg-state"), "XDG_CONFIG_HOME": str(tmp / "xdg-config"), "NO_COLOR": "1",
           "FLEET_TMUX_SOCKET": "reexec-test-none", "TMPDIR": str(tmp / "t"), "FLEET_UI_PAGES": "off",
           "FLEET_INFO_PIECES_OFF": "oneglance"}  # #856: these drive the five views, so dev mode
    for d in ("home", "state", "config", "xdg-state", "xdg-config", "t"):
        (tmp / d).mkdir(parents=True, exist_ok=True)
    env.update(extra or {})
    return env


# ---------------------------------------------------------------- the watcher

class WatcherUnit(unittest.TestCase):
    def setUp(self):
        need_module(self)
        self.tmp = Path(tempfile.mkdtemp(prefix="reexec-unit."))
        self.root = self.tmp / "kit"
        self.root.mkdir()
        self.version("1.0.27")
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def version(self, v):
        (self.root / "VERSION").write_text(v + "\n")

    def watcher(self, why=None, carry=None):
        def check(root):
            self.calls.append(root)
            return why
        return reexec.Watcher(["--watch", "30"], root=str(self.root), script="/kit/lib/fleet_burn_pane.py",
                              check=check, carry=carry or {})

    def test_no_try_while_the_kit_is_unchanged(self):
        w = self.watcher()
        self.assertEqual([w.tick() for _ in range(5)], [False] * 5)
        self.assertEqual(self.calls, [])
        self.assertIsNone(w.plan)

    def test_a_bump_is_tried_once_it_reads_the_same_twice(self):
        w = self.watcher()
        self.version("1.0.28")
        self.assertFalse(w.tick(), "first sight of a new kit: wait a tick")
        self.assertTrue(w.tick(), "the same new kit on the next tick: ready")
        st = {"view": "usage", "sel": {"lanes": None, "usage": "sub:kiro"}, "top": {"usage": 3}}
        self.assertTrue(w.attempt(st))
        exe, argv, env = w.plan
        self.assertEqual(exe, sys.executable)
        self.assertEqual(argv, [sys.executable, "/kit/lib/fleet_burn_pane.py", "--watch", "30"])
        carried = json.loads(env[reexec.CARRY])
        self.assertEqual(carried["state"]["view"], "usage")
        self.assertEqual(carried["state"]["sel"]["usage"], "sub:kiro")
        self.assertEqual(carried["tried"], ["1.0.28@"])
        self.assertEqual(len(self.calls), 1)

    def test_a_kit_that_changes_between_ticks_waits(self):
        w = self.watcher()
        self.version("1.0.28")
        self.assertFalse(w.tick())
        self.version("1.0.29")
        self.assertFalse(w.tick(), "1.0.28 then 1.0.29: not read the same twice")
        self.assertTrue(w.tick())

    def test_an_unreadable_version_is_unknown_never_a_change(self):
        w = self.watcher()
        (self.root / "VERSION").unlink()  # a copied tree mid swap
        self.assertEqual([w.tick() for _ in range(3)], [False] * 3)
        self.version("1.0.27")
        self.assertFalse(w.tick())
        self.assertEqual(self.calls, [])

    def test_a_failed_import_leaves_a_note_and_is_never_tried_again(self):
        w = self.watcher(why="SyntaxError: invalid syntax")
        self.version("1.0.28")
        w.tick()
        self.assertTrue(w.tick())
        self.assertFalse(w.attempt({"view": "lanes"}))
        self.assertIsNone(w.plan)
        self.assertEqual(w.note, "kit updated to v1.0.28, pane still on v1.0.27 (restart failed: SyntaxError: "
                                 "invalid syntax)")
        self.assertEqual([w.tick() for _ in range(5)], [False] * 5)
        self.assertEqual(len(self.calls), 1, "one try per kit")
        self.version("1.0.29")  # a later kit gets its own try
        w.tick()
        self.assertTrue(w.tick())

    def test_tried_kits_survive_an_exec(self):
        self.version("1.0.28")
        w = self.watcher(carry={"tried": ["1.0.28@"], "state": {"view": "usage"}})
        self.assertEqual(w.start, ("1.0.28", None))
        self.assertEqual(w.carried, {"view": "usage"})

    def test_take_carry_drops_it_from_the_env(self):
        os.environ[reexec.CARRY] = json.dumps({"tried": ["x@"], "state": {"view": "desks"}})
        try:
            self.assertEqual(reexec.take_carry()["state"]["view"], "desks")
            self.assertNotIn(reexec.CARRY, os.environ)
        finally:
            os.environ.pop(reexec.CARRY, None)

    def test_apply_carry_restores_view_and_selection(self):
        st = {"view": "lanes", "sel": {"lanes": None, "usage": None}, "top": {"lanes": 0, "usage": 0}}
        reexec.apply_carry(st, {"view": "usage", "sel": {"usage": "sub:kiro", "gone": "x"}, "top": {"usage": 2}})
        self.assertEqual((st["view"], st["sel"]["usage"], st["top"]["usage"]), ("usage", "sub:kiro", 2))
        self.assertNotIn("gone", st["sel"])
        reexec.apply_carry(st, {"view": "no-such-view"})
        self.assertEqual(st["view"], "usage")

    def test_busy_defers(self):
        self.assertIsNone(reexec.busy({"prompt": None}, b"", None))
        self.assertIsNotNone(reexec.busy({}, b"\x1b[", None))
        self.assertIsNotNone(reexec.busy({}, b"", {}))
        self.assertIsNotNone(reexec.busy({"prompt": "quit"}, b"", None))
        self.assertIsNotNone(reexec.busy({"ob": {"prompt": "sen", "card": None}}, b"", None))
        self.assertIsNotNone(reexec.busy({"ob": {"prompt": None, "card": {"id": "x"}}}, b"", None))
        stop = threading.Event()
        t = threading.Thread(target=stop.wait)
        t.start()
        try:
            self.assertIsNotNone(reexec.busy({}, b"", None), "a running thread (an approve's notify) defers")
        finally:
            stop.set()
            t.join()


# ---------------------------------------------------------------- the real pane under a pty

class Pane:
    """python3 <kit>/lib/fleet_burn_pane.py --watch 1 on a pty, its output collected."""

    def __init__(self, kit, env):
        self.out, self.lock = bytearray(), threading.Lock()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 200, 0, 0))  # room for the note line
            os.chdir(str(kit))
            os.execve(sys.executable, [sys.executable, str(kit / "lib" / "fleet_burn_pane.py"), "--watch", "1"], env)
        threading.Thread(target=self.pump, daemon=True).start()

    def pump(self):
        while True:
            try:
                r, _, _ = select.select([self.fd], [], [], 0.5)
                if r:
                    b = os.read(self.fd, 65536)
                    if not b:
                        return
                    with self.lock:
                        self.out += b
            except OSError:
                return

    def text(self, since=0):
        with self.lock:
            return bytes(self.out[since:]).decode("utf-8", "replace")

    def mark(self):
        with self.lock:
            return len(self.out)

    def type(self, s):
        os.write(self.fd, s.encode())

    def alive(self):
        try:
            return os.waitpid(self.pid, os.WNOHANG) == (0, 0)
        except ChildProcessError:
            return False

    def stop(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(self.pid, sig)
            except OSError:
                return
            if wait_for(lambda: not self.alive(), 5):
                return


def cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return [w.decode() for w in f.read().split(b"\0") if w]
    except OSError:
        return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], stdout=subprocess.PIPE,
                              universal_newlines=True).stdout.split()


def last_view(text):
    tabs = re.findall(r"\[(\d) (\w+)\]", text)
    return tabs[-1] if tabs else None


class PaneUnderPty(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reexec-pty."))
        self.kit = copy_kit(self.tmp / "kit")
        self.env = decoy_env(self.tmp)
        self.state = Path(self.env["FLEET_STATE"]) / "info-pane.json"
        self.start = (self.kit / "VERSION").read_text().strip()
        self.pane = Pane(self.kit, self.env)
        self.addCleanup(self.pane.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def info(self):
        try:
            return json.loads(self.state.read_text())
        except (OSError, ValueError):
            return None

    def frames(self, n, since=0, timeout=40):
        """Wait until the pane drew N more frames (each data tick redraws: a cursor home)."""
        return wait_for(lambda: self.pane.text(since).count("\x1b[H") >= n, timeout)

    def started(self):
        got = wait_for(lambda: self.info() if (self.info() or {}).get("version") == self.start else None, 40)
        self.assertTrue(got, "the pane writes info-pane.json {pid, version} at start (got %r; output tail %r)"
                        % (self.info(), self.pane.text()[-300:]))
        self.assertEqual(got["pid"], self.pane.pid)
        return got

    def test_it_execs_itself_on_a_new_kit_and_keeps_view_5(self):
        first = self.started()
        self.pane.type("5")
        self.assertTrue(wait_for(lambda: last_view(self.pane.text()) == ("5", "usage"), 20), "view 5 on its key")
        (self.kit / "VERSION").write_text("9.9.9\n")
        got = wait_for(lambda: self.info() if (self.info() or {}).get("version") == "9.9.9" else None, 40)
        self.assertTrue(got, "the pane re-execs itself and records the new kit (got %r; tail %r)"
                        % (self.info(), self.pane.text()[-400:]))
        self.assertEqual(got["pid"], self.pane.pid, "an exec, not a new process")
        self.assertTrue(self.pane.alive())
        words = cmdline(self.pane.pid)
        self.assertEqual(words[1:], [str(self.kit / "lib" / "fleet_burn_pane.py"), "--watch", "1"], words)
        at = self.pane.mark()
        self.assertTrue(self.frames(2, at), "the new pane draws")
        self.assertEqual(last_view(self.pane.text(at)), ("5", "usage"), "view 5 carried across the exec")

    def test_no_exec_while_the_kit_is_unchanged(self):
        first = self.started()
        at = self.pane.mark()
        self.assertTrue(self.frames(5, at), "five data ticks")
        self.assertEqual(self.info(), first, "same pid, same startedAt: no exec")

    def test_a_new_tree_that_does_not_import_keeps_the_old_pane_with_a_note(self):
        first = self.started()  # written before the pane imports its views; a drawn tab bar means that import is done
        self.assertTrue(wait_for(lambda: last_view(self.pane.text()), 40), "a frame (tail %r)" % self.pane.text()[-400:])
        with open(self.kit / "lib" / "fleet_info_views.py", "a") as f:
            f.write("\n)  # a broken release\n")
        (self.kit / "VERSION").write_text("9.9.9\n")
        note = "kit updated to v9.9.9, pane still on v%s (restart failed: SyntaxError" % self.start
        self.assertTrue(wait_for(lambda: note in self.pane.text(), 40),
                        "the note line (tail %r)" % self.pane.text()[-400:])
        at = self.pane.mark()
        self.assertTrue(self.frames(3, at))
        self.assertTrue(self.pane.alive())
        self.assertEqual(self.info(), first, "still the old pane, never exec'd")


# ---------------------------------------------------------------- fleet doctor

class Doctor(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reexec-doc."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.old = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = str(self.tmp)
        self.addCleanup(self.restore)
        import fleet_doctor
        self.doc = fleet_doctor

    def restore(self):
        if self.old is None:
            os.environ.pop("FLEET_STATE", None)
        else:
            os.environ["FLEET_STATE"] = self.old

    def items(self):
        check = getattr(self.doc, "check_info_pane", None)
        return check() if check else []

    def put(self, **d):
        (self.tmp / "info-pane.json").write_text(json.dumps(d))

    def test_stale_when_a_live_pane_runs_an_older_version(self):
        self.put(pid=os.getpid(), version="1.0.1", pane="%3", reexec=True)
        got = self.items()
        self.assertEqual([(i["kind"], i["verdict"], i["fix"]) for i in got],
                         [("info-pane", "stale", "fleet info-pane --restart")], got)
        self.assertIn("runs v1.0.1, the kit is v%s" % self.doc.kit_version(), got[0]["detail"])
        self.assertTrue(got[0]["finding"])

    def test_ok_on_this_version(self):
        self.put(pid=os.getpid(), version=self.doc.kit_version(), pane="%3", reexec=True)
        self.assertEqual([(i["kind"], i["verdict"]) for i in self.items()], [("info-pane", "ok")])

    def test_nothing_without_a_live_pane(self):
        if getattr(self.doc, "check_info_pane", None) is None:
            self.fail("fleet doctor has no info-pane item")
        self.assertEqual(self.items(), [], "no file")
        p = subprocess.Popen(["true"])
        p.wait()
        self.put(pid=p.pid, version="1.0.1")
        self.assertEqual(self.items(), [], "a dead pid")
        (self.tmp / "info-pane.json").write_text("{not json")
        self.assertEqual(self.items(), [], "an unreadable file")


# ---------------------------------------------------------------- fleet info-pane --after-update, stand-in tmux

STUB_TMUX = r"""#!/bin/sh
# stand-in tmux: logs every call, answers the three reads, and respawn-pane per $STUB_RESPAWN_RC
printf '%s\n' "$*" >> "$STUB_LOG"
while [ $# -gt 0 ]; do
  case $1 in
    -L|-S|-uL|-uS) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
case $1 in
  has-session) exit 0 ;;
  list-sessions) echo fleet ;;
  show-options) echo "$STUB_PANE" ;;
  # like tmux 3.6: a start command given as one argument reads back in double quotes
  display-message) printf '%s\t0\t4242\t"%s"\n' "$STUB_PANE" "$STUB_COMMAND" ;;
  respawn-pane) exit "${STUB_RESPAWN_RC:-0}" ;;
  *) exit 1 ;;
esac
"""


class AfterUpdate(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reexec-upd."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        write_exec(self.tmp / "stub" / "tmux", STUB_TMUX)
        self.log = self.tmp / "tmux.log"
        self.env = decoy_env(self.tmp, {
            "PATH": "%s:%s" % (self.tmp / "stub", os.environ.get("PATH", "/usr/bin:/bin")),
            "STUB_LOG": str(self.log), "STUB_PANE": "%7", "FLEET_TMUX_SOCKET": "reexec-stub",
            "STUB_COMMAND": "%s info-pane --watch 30" % (KIT / "bin" / "fleet"), "FLEET_ROLE": "worker",
            "FLEET_NAME": "some-lane"})

    def run_it(self, *args, **extra):
        env = dict(self.env, **extra)
        p = subprocess.run([sys.executable, str(KIT / "lib" / "fleet_burn_pane.py"), *args], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=60)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return p.returncode, p.stdout, calls

    def respawns(self, calls):
        return [c for c in calls if " respawn-pane " in " %s " % c]

    def state(self, **d):
        Path(self.env["FLEET_STATE"], "info-pane.json").write_text(json.dumps(d))

    def test_a_pane_from_before_the_fix_is_respawned_with_its_own_command_and_env(self):
        rc, out, calls = self.run_it("--after-update")
        r = self.respawns(calls)
        self.assertEqual(len(r), 1, (rc, out, calls))
        self.assertIn("-k -t %7", r[0])
        self.assertTrue(r[0].endswith(self.env["STUB_COMMAND"]), r[0])
        for e in ("-e FLEET_ROLE= ", "-e FLEET_NAME= ", "-e FLEET_STATE=%s" % self.env["FLEET_STATE"]):
            self.assertIn(e, r[0] + " ")
        self.assertIn("info pane %7 restarted on v", out)
        self.assertEqual(rc, 0)

    def test_a_pane_that_restarts_itself_is_left_alone(self):
        self.state(pid=os.getpid(), version="0.0.1", pane="%7", reexec=True)
        rc, out, calls = self.run_it("--after-update")
        self.assertEqual(self.respawns(calls), [], out)
        self.assertIn("info pane %7 runs v0.0.1; it restarts itself", out)
        self.assertEqual(rc, 0)

    def test_restart_respawns_it_anyway(self):
        self.state(pid=os.getpid(), version="0.0.1", pane="%7", reexec=True)
        rc, out, calls = self.run_it("--restart")
        self.assertEqual(len(self.respawns(calls)), 1, (rc, out, calls))

    def test_another_kits_pane_is_not_touched(self):
        rc, out, calls = self.run_it("--after-update", STUB_COMMAND="/elsewhere/kit/bin/fleet info-pane --watch 30")
        self.assertEqual(self.respawns(calls), [], (rc, out, calls))
        self.assertTrue(any("list-sessions" in c for c in calls), "it did look (%r)" % calls)
        self.assertEqual(out.strip(), "")

    def test_start_command_reads_tmux_quoting(self):
        need_module(self)
        sc = reexec.start_command
        self.assertEqual(sc('"/k/bin/fleet info-pane --watch 30"'), "/k/bin/fleet info-pane --watch 30")
        self.assertEqual(sc('/k/bin/fleet info-pane --watch 30'), "/k/bin/fleet info-pane --watch 30")
        self.assertEqual(sc('"sh -c \\"echo a; sleep 3\\""'), 'sh -c "echo a; sleep 3"')
        self.assertEqual(sc('"/k/my kit/bin/fleet" info-pane'), '"/k/my kit/bin/fleet" info-pane')
        self.assertTrue(reexec.runs_this_kit(sc('"%s info-pane --watch 30"' % (KIT / "bin" / "fleet")), str(KIT)))

    def test_a_failed_respawn_says_restart_it(self):
        rc, out, calls = self.run_it("--after-update", STUB_RESPAWN_RC="1")
        self.assertEqual(len(self.respawns(calls)), 1, (rc, out, calls))
        self.assertIn("info pane %7 runs a kit from before #813, restart it: fleet info-pane --restart", out)
        self.assertEqual(rc, 1)

    def test_the_migration_hook_runs_it_for_an_older_updater(self):
        import fleet_update_migration as hook
        fn = getattr(hook, "info_panes", None)
        if fn is None:
            self.fail("the migration hook does not look at the info panes")
        root = self.tmp / "inst"
        write_exec(root / "bin" / "fleet", '#!/bin/sh\nprintf "%%s\\n" "$*" >> %s\necho "info pane %%7 restarted"\n'
                   % (self.tmp / "hook.log"))
        old = os.environ.pop("FLEET_UPDATE_PANES", None)
        try:
            self.assertTrue(fn(root))
            self.assertEqual((self.tmp / "hook.log").read_text(), "info-pane --after-update\n")
            os.environ["FLEET_UPDATE_PANES"] = "1"
            self.assertFalse(fn(root), "an updater that does it itself")
            self.assertEqual((self.tmp / "hook.log").read_text(), "info-pane --after-update\n")
        finally:
            os.environ.pop("FLEET_UPDATE_PANES", None)
            if old is not None:
                os.environ["FLEET_UPDATE_PANES"] = old


DEV_MAC = sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") != "true"


@unittest.skipIf(DEV_MAC or not shutil.which("tmux"), "real tmux test: Linux and CI only, on its own socket (#681)")
class RealTmux(unittest.TestCase):
    """--after-update against a real tmux server of its own: the pane made the way the layout makes it (new-window with
    burn_command() as one argument, tagged @fleet-desk-burn-pane) is respawned, then left to restart itself."""

    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "reexec-tmux.*"), "reexec")  # #913: after a KILL
        reap_dead_owners("/tmp/rxt.*")  # #913: the socket dir of a run killed with KILL
        self.tmp = Path(tempfile.mkdtemp(prefix="reexec-tmux."))
        self.sock = "reexec-%d" % os.getpid()
        # under /tmp: a socket path over 104 bytes fails on macOS, and run_all's TMPDIR there is long
        tdir = tempfile.mkdtemp(prefix="rxt.", dir="/tmp")
        guard_own_tmux(self.sock, tdir, [tdir, str(self.tmp)])  # #913: TERM, HUP, INT or an exit stops both
        self.addCleanup(shutil.rmtree, tdir, True)
        self.env = decoy_env(self.tmp, {"TMUX_TMPDIR": tdir, "FLEET_TMUX_SOCKET": self.sock,
                                        "FLEET_TMUX_SESSION": "fleet"})
        self.env.pop("TMUX", None)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.kill_tmux)  # this test's own -L socket only
        self.tmux("new-session", "-d", "-s", "fleet", "-x", "120", "-y", "40")
        other = self.tmp / "other-state"
        other.mkdir()
        command = "%s info-pane --watch 30" % (KIT / "bin" / "fleet")
        self.pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "fleet", "-n", "info",
                              "-e", "FLEET_STATE=%s" % other, "-e", "FLEET_TMUX_SOCKET=%s" % self.sock,
                              command).strip()
        self.tmux("set-option", "-t", "fleet", "@fleet-desk-burn-pane", self.pane)
        self.command = command

    def kill_tmux(self):
        """kill_own_tmux on this test's own -L server, under this test's TMUX_TMPDIR (it reads os.environ)."""
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.env["TMUX_TMPDIR"]}):
            os.environ.pop("TMUX", None)
            kill_own_tmux(self.sock)

    def tmux(self, *args):
        p = subprocess.run(["tmux", "-L", self.sock, *args], env=self.env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=20)
        return p.stdout

    def pane_pid(self):
        return self.tmux("display-message", "-p", "-t", self.pane, "#{pane_pid}").strip()

    def after_update(self):
        p = subprocess.run([str(KIT / "bin" / "fleet"), "info-pane", "--after-update"], env=self.env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=60)
        return p.returncode, p.stdout

    def test_respawned_with_its_own_command_then_left_to_itself(self):
        state = Path(self.env["FLEET_STATE"]) / "info-pane.json"
        before = self.pane_pid()
        self.assertTrue(before, "the tagged pane runs")
        rc, out = self.after_update()
        self.assertEqual(rc, 0, out)
        self.assertIn("info pane %s restarted on v" % self.pane, out)
        self.assertTrue(wait_for(lambda: self.pane_pid() not in ("", before), 20), "a new process in the pane")
        self.assertIn(self.command, self.tmux("display-message", "-p", "-t", self.pane, "#{pane_start_command}"))
        got = wait_for(lambda: (lambda d: d if d and d.get("pane") == self.pane else None)(
            reexec.read_state(str(state)) if reexec else None), 40)
        self.assertTrue(got, "the respawned pane writes info-pane.json in the updater's FLEET_STATE (%r)"
                        % self.tmux("capture-pane", "-p", "-t", self.pane)[-600:])
        self.assertTrue(reexec.pid_alive(got["pid"]), got)  # the pane's python (sh may or may not exec into it)
        now = self.pane_pid()
        rc, out = self.after_update()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("restarted", out)
        self.assertEqual(self.pane_pid(), now, "a pane that restarts itself is left alone")


class FleetUpdate(unittest.TestCase):
    """bin/fleet-update runs the info pane check after an update, from the new tree."""

    def g(self, repo, *args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, env=self.env)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="reexec-fu."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        write_exec(self.tmp / "stub" / "tmux", STUB_TMUX)
        self.log = self.tmp / "tmux.log"
        self.env = decoy_env(self.tmp, {
            "PATH": "%s:%s" % (self.tmp / "stub", os.environ.get("PATH", "/usr/bin:/bin")),
            "STUB_LOG": str(self.log), "STUB_PANE": "%7", "FLEET_PREFIX": str(self.tmp / "prefix"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_NOSYSTEM": "1", "FLEET_UPDATE_TIMEOUT": "10",
            "CLAUDE_CONFIG_DIR": str(self.tmp / "claude")})
        src = copy_kit(self.tmp / "src")
        (src / "VERSION").write_text("0.8.1\n")
        self.g(src, "init", "-q", "-b", "main")
        self.g(src, "add", "-A")
        self.g(src, "commit", "-q", "-m", "c1")
        self.g(src, "tag", "-a", "v0.8.1", "-m", "v0.8.1")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.tmp / "origin.git")], check=True,
                       env=self.env, stdout=subprocess.DEVNULL)
        self.g(src, "remote", "add", "origin", str(self.tmp / "origin.git"))
        self.g(src, "push", "-q", "origin", "main", "v0.8.1")
        self.inst = self.tmp / "inst"
        subprocess.run(["git", "clone", "-q", str(self.tmp / "origin.git"), str(self.inst)], check=True,
                       env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (src / "VERSION").write_text("0.9.0\n")
        self.g(src, "commit", "-q", "-am", "c2")
        self.g(src, "tag", "-a", "v0.9.0", "-m", "v0.9.0")
        self.g(src, "push", "-q", "origin", "main", "v0.9.0")
        self.env["STUB_COMMAND"] = "%s info-pane --watch 30" % (self.inst / "bin" / "fleet")

    def update(self, *args):
        p = subprocess.run(["bash", str(self.inst / "bin" / "fleet-update"), *args], env=self.env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           universal_newlines=True, timeout=180)
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return p.returncode, p.stdout, calls

    def test_dry_run_says_it_would_check_the_panes(self):
        rc, out, calls = self.update("--dry-run")
        self.assertIn("would check: the info panes (fleet info-pane --after-update)", out)
        self.assertFalse([c for c in calls if "respawn-pane" in c], calls)

    def test_an_update_respawns_the_old_pane(self):
        rc, out, calls = self.update()
        self.assertEqual(rc, 0, out)
        self.assertIn("updated: v0.8.1 -> v0.9.0", out)
        self.assertEqual(len([c for c in calls if "respawn-pane" in c]), 1, (out, calls))
        self.assertIn("info pane %7 restarted on v0.9.0", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
