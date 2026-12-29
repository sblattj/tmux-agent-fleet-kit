#!/usr/bin/env python3
"""Issue #697: after an update, a fleet still on tmux's default socket hears the one command that moves it.

The note lives in the destination's migration hook (lib/fleet_update_migration.py socket_note), not in bin/fleet-update:
the updater that runs an update is the old tree's, already in memory, and the hook is the only code of the new tree it
runs. So the update that ships the note prints it.

- hook run: the hook's own entry point, run the way bin/fleet-update run_migration runs it after the tree move
  (--from the old release, --to this one, --install-root this tree), with a decoy HOME and FLEET_STATE, a private
  TMUX_TMPDIR and a stub tmux. With the fleet session on the stub's default socket the note names
  `fleet tmux-socket move --apply` once; with it on tmux -L fleet, or with no server at all, there is no note.
  The env an older updater exports (FLEET_TMUX_SOCKET empty, FLEET_TMUX_SOCKET_LEGACY=1) changes nothing.
- unit: socket_note reads `fleet tmux-socket` of the install root it is given, drops an empty or legacy pick before
  it asks, stays quiet when that command fails or is missing, and never raises; main() prints it only after a
  migration that exited 0, and never after a --rollback run.

NOTE_TEST_KIT=<tree> runs the cases against another tree (the red run against the release before the fix).
Tmux socket tests skip on a developer Mac (#681): they run on Linux and in CI.
"""
import contextlib
import io
import os
import platform
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(os.environ.get("NOTE_TEST_KIT") or Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, str(KIT / "lib"))
import fleet_update_migration as hook  # noqa: E402

COMMAND = "fleet tmux-socket move --apply"
NOTE = "note: this fleet still runs on tmux's default socket"
DEV_MAC = platform.system() == "Darwin" and os.environ.get("GITHUB_ACTIONS") != "true"

# A server is a file $SRV/<socket>; has-session -t =fleet succeeds when that file exists. Anything else exits 1.
STUB_TMUX = """#!/bin/sh
sock=default
while [ $# -gt 0 ]; do
  case $1 in
    -L) sock=$2; shift 2 ;;
    -S) echo "stub tmux: -S is not used here" >&2; exit 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
case $1 in
  has-session) [ -f "$SRV/$sock" ] ;;
  *) exit 1 ;;
esac
"""


def write_exec(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipIf(DEV_MAC, "tmux socket test: Linux and CI only (#681)")
class HookRun(unittest.TestCase):
    """The hook's own entry point, as the old updater runs it once the new tree is in place."""

    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="fleet-test-socket-note."))
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", str(self.t)], check=False)
        self.srv = self.t / "srv"
        self.srv.mkdir()
        write_exec(self.t / "stubbin" / "tmux", STUB_TMUX)
        for d in ("home", "state", "config", "tmux", "tmp"):
            (self.t / d).mkdir()

    def run_hook(self, servers, **extra):
        for s in servers:
            (self.srv / s).touch()
        version = (KIT / "VERSION").read_text().strip()
        env = {"PATH": f"{self.t / 'stubbin'}:{os.environ['PATH']}", "HOME": str(self.t / "home"),
               "FLEET_LOGIN_HOME": str(self.t / "home"), "FLEET_STATE": str(self.t / "state"),
               "FLEET_CONFIG_DIR": str(self.t / "config"), "TMUX_TMPDIR": str(self.t / "tmux"),
               "TMPDIR": str(self.t / "tmp") + "/", "SRV": str(self.srv), "LANG": "C.UTF-8",
               "FLEET_MIGRATION_NO_PROOF": "1", "FLEET_MIGRATION_IDLE_WAIT": "5", "FLEET_MIGRATION_LANE_WAIT": "5"}
        env.update(extra)
        argv = [sys.executable, "-B", str(KIT / "lib" / "fleet_update_migration.py"), "--from", "1.0.13", "--to",
                version, "--install-root", str(KIT)]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        return done, done.stdout + done.stderr

    def test_default_socket_names_the_command(self):
        done, out = self.run_hook(["default"])
        self.assertEqual(done.returncode, 0, out)
        self.assertEqual(done.stdout.count(NOTE), 1, out)
        self.assertIn(COMMAND, done.stdout, out)
        self.assertIn("tmux -L fleet", done.stdout, out)

    def test_inherited_legacy_pick_still_notes(self):
        # What a 1.0.13 updater exports for an old fleet: an empty pick and the legacy flag.
        done, out = self.run_hook(["default"], FLEET_TMUX_SOCKET="", FLEET_TMUX_SOCKET_LEGACY="1")
        self.assertEqual(done.returncode, 0, out)
        self.assertEqual(done.stdout.count(NOTE), 1, out)

    def test_own_socket_no_note(self):
        done, out = self.run_hook(["fleet"])
        self.assertEqual(done.returncode, 0, out)
        self.assertNotIn(NOTE, out)

    def test_no_server_no_note(self):
        done, out = self.run_hook([])
        self.assertEqual(done.returncode, 0, out)
        self.assertNotIn(NOTE, out)

    def test_name_override_in_note(self):
        done, out = self.run_hook(["default"], FLEET_TMUX_SOCKET_NAME="fl2")
        self.assertEqual(done.returncode, 0, out)
        self.assertIn("(tmux -L fl2)", done.stdout, out)


class Unit(unittest.TestCase):
    """socket_note against a stub `fleet` in a scratch install root, and main()'s call site."""

    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="fleet-test-socket-note-unit."))
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", str(self.t)], check=False)
        self.envlog = self.t / "env.txt"

    def stub_fleet(self, status, rc=0):
        write_exec(self.t / "bin" / "fleet", "#!/bin/sh\n"
                   f"env | grep '^FLEET_TMUX_SOCKET' > '{self.envlog}'\n"
                   f"[ \"$1\" = tmux-socket ] || exit 9\nprintf '%s\\n' '{status}'\nexit {rc}\n")

    def note(self, **env):
        out = io.StringIO()
        saved = dict(os.environ)
        for k in ("FLEET_TMUX_SOCKET", "FLEET_TMUX_SOCKET_LEGACY", "FLEET_TMUX_SOCKET_SPLIT", "FLEET_TMUX_SOCKET_NAME"):
            os.environ.pop(k, None)
        os.environ.update(env)
        try:
            with contextlib.redirect_stdout(out):
                shown = hook.socket_note(self.t)
        finally:
            os.environ.clear()
            os.environ.update(saved)
        return shown, out.getvalue()

    def test_default_socket(self):
        self.stub_fleet("tmux socket: the default socket (an older fleet)")
        shown, out = self.note()
        self.assertTrue(shown)
        self.assertIn(NOTE, out)
        self.assertIn(COMMAND, out)

    def test_own_socket_quiet(self):
        self.stub_fleet("tmux socket: tmux -L fleet (session fleet, its own socket)")
        self.assertEqual(self.note(), (False, ""))

    def test_failing_status_quiet(self):
        self.stub_fleet("", rc=3)
        self.assertEqual(self.note(), (False, ""))

    def test_missing_fleet_quiet(self):
        self.assertEqual(self.note(), (False, ""))

    def test_inherited_pick_dropped(self):
        self.stub_fleet("tmux socket: the default socket")
        self.note(FLEET_TMUX_SOCKET="", FLEET_TMUX_SOCKET_LEGACY="1", FLEET_TMUX_SOCKET_SPLIT="1")
        self.assertEqual(self.envlog.read_text(), "")

    def test_explicit_pick_kept(self):
        self.stub_fleet("tmux socket: tmux -L fleet")
        self.note(FLEET_TMUX_SOCKET="fleet")
        self.assertEqual(self.envlog.read_text().strip(), "FLEET_TMUX_SOCKET=fleet")

    def test_main_notes_after_a_clean_migration_only(self):
        version = (KIT / "VERSION").read_text().strip()
        argv = ["--from", "1.0.13", "--to", version, "--install-root", str(KIT)]
        # A --rollback run puts the old release back: the note names a command of the release being left, so a clean
        # rollback stays quiet too.
        for extra, status, want in (([], 0, [str(KIT)]), ([], 1, []), (["--rollback"], 0, []), (["--rollback"], 1, [])):
            calls = []
            saved = (hook.detached, hook.socket_note, hook.guard_inherited)
            hook.detached = lambda _argv, s=status: s
            hook.socket_note = lambda root: calls.append(str(root))
            hook.guard_inherited = lambda _preview: None
            try:
                self.assertEqual(hook.main(argv + extra), status)
            finally:
                hook.detached, hook.socket_note, hook.guard_inherited = saved
            self.assertEqual(calls, want, f"migration {extra} exit {status}")


if __name__ == "__main__":
    unittest.main()
