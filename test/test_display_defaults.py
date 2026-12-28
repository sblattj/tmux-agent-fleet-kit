"""Issue #1071: the fleet's display defaults.

  fullscreen  every Claude lane's own --settings file carries the env block that puts Claude Code in fullscreen, over
              anything the user's settings or shell say (roles.toml claude_fullscreen, bin/fleet)
  mouse       tmux's `mouse` option is off on the fleet's own server, when the kit starts it and on every
              `fleet desks up` (roles.toml tmux_mouse, lib/fleet_tmux_mouse.py)

Every tmux server here is a private one on its own -L socket, or the default socket under a mktemp TMUX_TMPDIR (the
shared-server case). They start with no -f, so they read this test's own ~/.tmux.conf, which says `mouse on`.
Lanes run stub claudes that end with their terminal. Run: python3 -m unittest test/test_display_defaults.py
"""
import json
import os
import pathlib
import re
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
HELPER = os.path.join(LIB, "fleet_tmux_mouse.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

BLOCK = {"CLAUDE_CODE_NO_FLICKER": "1", "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN": "0", "CLAUDE_CODE_DISABLE_MOUSE": "0"}
TMUX = shutil.which("tmux") or "tmux"


class Base(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tafk-dd-*"), "tafk-dd")
        reap_dead_owners("/tmp/dd-*", "tafk-dd")
        self.tmp = tempfile.mkdtemp(prefix="tafk-dd-")
        self.tmuxdir = tempfile.mkdtemp(prefix="dd-", dir="/tmp")  # short: a socket path over 104 bytes fails on macOS
        self.sock = "tafk-dd-%d" % os.getpid()
        env = {k: v for k, v in os.environ.items()
               if k not in ("TMUX", "TMUX_PANE") and not k.startswith(("FLEET_", "CLAUDE"))}
        for d in ("home", "config", "state", "work", "claude"):
            os.makedirs(os.path.join(self.tmp, d))
        with open(os.path.join(self.tmp, "home", ".tmux.conf"), "w") as f:
            f.write("set -g mouse on\n")
        stub = os.path.join(self.tmp, "claude-stub")  # test/stubs/claude sleeps 300 s after its terminal is gone
        with open(stub, "w") as f:
            f.write('#!/bin/sh\n[ "$1" != --version ] || { echo "2.1.358 (Claude Code)"; exit; }\nexec cat\n')
        os.chmod(stub, 0o755)
        env.update(HOME=os.path.join(self.tmp, "home"), TMUX_TMPDIR=self.tmuxdir,
                   FLEET_CONFIG_DIR=os.path.join(self.tmp, "config"), FLEET_STATE=os.path.join(self.tmp, "state"),
                   FLEET_CLAUDE_HOME=os.path.join(self.tmp, "claude"), FLEET_DIR=os.path.join(self.tmp, "work"),
                   FLEET_CLAUDE_MANAGED_DIRS=os.path.join(self.tmp, "managed"), FLEET_UI_PAGES="off",
                   FLEET_CLAUDE_BIN=stub, FLEET_NO_DESKS="1",
                   FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="ddfleet", PYTHONDONTWRITEBYTECODE="1")
        self.env = env
        self.prompt = os.path.join(self.tmp, "prompt.txt")
        with open(self.prompt, "w") as f:
            f.write("Do the thing.\n")
        guard_own_tmux(self.sock, self.tmuxdir, [self.tmp, self.tmuxdir])
        guard_own_tmux("default", self.tmuxdir)

    def tearDown(self):
        try:
            with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.tmuxdir}):
                os.environ.pop("TMUX", None)
                kill_own_tmux(self.sock, "default")
            end = time.time() + 5  # the lanes' stubs end with their terminal: none outlives its test
            while (left := self.running()) and time.time() < end:
                time.sleep(0.1)
            self.assertEqual(left, [], "left running")
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)
            shutil.rmtree(self.tmuxdir, ignore_errors=True)

    def running(self):
        """The processes whose command line names this test's own temp dir."""
        rows = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True).stdout.splitlines()
        return [r.strip()[:300] for r in rows if os.path.basename(self.tmp) in r]

    def roles(self, text):
        with open(os.path.join(self.tmp, "config", "roles.toml"), "w") as f:
            f.write(text)

    def run_ok(self, argv, **env):
        p = subprocess.run(argv, env=dict(self.env, **env), capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def tm(self, *args, sock=None):
        p = subprocess.run([TMUX, "-L", sock or self.sock, *args], env=self.env, capture_output=True, text=True)
        return p.stdout.strip()

    def mouse(self, sock=None):
        return self.tm("show-options", "-gv", "mouse", sock=sock)

    def helper(self, *args, socket=True):
        env = {} if socket else {"FLEET_TMUX_SOCKET": ""}
        return self.run_ok([sys.executable, HELPER, *args], **env).strip()


class Fullscreen(Base):
    def lane_env(self, *flags, name="dd-lane", mode=("prompt",)):
        """The env block of the settings a dry run prints for this lane."""
        args = [self.prompt] if mode == ("prompt",) else []
        out = self.run_ok([FLEET, "launch", "--dry-run", "--dir", os.path.join(self.tmp, "work"), *flags, name, *mode,
                           *args])
        text = out.split("## settings ", 1)[1].split("\n", 1)[1]
        return json.JSONDecoder().raw_decode(text)[0]

    def test_every_role_gets_the_block(self):
        for role in ("worker", "route", "decide", "auth", "outbox", "inbox"):
            env = self.lane_env("--role", role)["env"]
            self.assertEqual({k: env.get(k) for k in BLOCK}, BLOCK, role)

    def test_a_resume_gets_the_block(self):
        env = self.lane_env(mode=("resume", "11111111-1111-4111-8111-111111111111"))["env"]
        self.assertEqual({k: env.get(k) for k in BLOCK}, BLOCK)

    def test_no_new_settings_key(self):
        """An older Claude Code gets nothing it doesn't know: env names only."""
        self.assertNotIn("tui", self.lane_env())

    def test_env_flag_wins(self):
        env = self.lane_env("--env", "CLAUDE_CODE_NO_FLICKER=0", "--env", "CLAUDE_CODE_DISABLE_MOUSE=1")["env"]
        self.assertEqual({k: env.get(k) for k in BLOCK}, dict(BLOCK, CLAUDE_CODE_NO_FLICKER="0",
                                                              CLAUDE_CODE_DISABLE_MOUSE="1"))

    def test_off_leaves_it_to_the_user(self):
        self.roles('claude_fullscreen = "off"\n')
        env = self.lane_env()["env"]
        self.assertEqual([k for k in BLOCK if k in env], [])
        self.assertIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)

    def test_a_broken_roles_file_keeps_the_default(self):
        self.roles("claude_fullscreen = [\n")
        env = self.lane_env("--role", "route")["env"]  # a desk: no worker starts from a file that can't be read (#1135)
        self.assertEqual({k: env.get(k) for k in BLOCK}, BLOCK)


DYING = """#!/usr/bin/env python3
# registers like Claude Code; with fullscreen forced it dies on its first frame ($DD_DIE all: on the normal screen too)
import json, os, signal, sys
a = sys.argv[1:]
if "--version" in a:
    print("2.1.358 (Claude Code)"); sys.exit(0)
env = json.load(open(a[a.index("--settings") + 1]))["env"]
full = env.get("CLAUDE_CODE_NO_FLICKER") == "1" and env.get("CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN") != "1"
sid = a[a.index("--resume" if "--resume" in a else "--session-id") + 1]
home = os.environ["FLEET_CLAUDE_HOME"]
logs = os.path.join(os.environ["HOME"], ".claude", "projects", "slug")
os.makedirs(home + "/sessions", exist_ok=True); os.makedirs(logs, exist_ok=True)
with open(os.environ["FLEET_STATE"] + "/dd-starts", "a") as f:
    f.write("%s:%s\\n" % ("fullscreen" if full else "normal", "resume" if "--resume" in a else "new"))
if "--resume" not in a and os.path.exists("%s/%s.jsonl" % (logs, sid)):
    sys.exit("Error: Session ID %s is already in use." % sid)
if "--resume" in a and os.path.exists("%s/%s.jsonl" % (logs, sid)) and '"user"' not in open("%s/%s.jsonl" % (logs, sid)).read():
    sys.exit("No conversation found with session ID: %s" % sid)
if full:
    sys.stdout.write("\\x1b[?1049h"); sys.stdout.flush()
with open("%s/%s.jsonl" % (logs, sid), "a") as f:
    f.write(json.dumps({"type": "user", "sessionId": sid, "message": {"role": "user", "content": a[-1]}}) + "\\n")
with open("%s/sessions/%d.json" % (home, os.getpid()), "w") as f:
    json.dump({"pid": os.getpid(), "sessionId": sid, "name": a[a.index("-n") + 1] if "-n" in a else ""}, f)
die = os.environ.get("DD_DIE", "")
if full and die == "early":
    os.remove("%s/%s.jsonl" % (logs, sid))
if full and die == "titled":
    open("%s/%s.jsonl" % (logs, sid), "w").write('{"type":"custom-title"}\\n')
if die == "all" or (full and die):
    os.kill(os.getpid(), signal.SIGKILL)
sys.stdout.write("\\u276f \\n"); sys.stdout.flush()
while sys.stdin.readline():  # ends when the tmux server is killed: no stub outlives its test
    pass
"""


class CrashOnStart(Base):
    """Claude's own fallback is off while fullscreen is forced, so the kit has one."""

    def go(self, die, *flags, name="dd-crash", mode="prompt"):
        stub = os.path.join(self.tmp, "claude-dying")
        with open(stub, "w") as f:
            f.write(DYING)
        os.chmod(stub, 0o755)
        arg = self.prompt if mode == "prompt" else "11111111-1111-4111-8111-111111111111"
        p = subprocess.run([FLEET, "launch", "--dir", os.path.join(self.tmp, "work"), "--env", "DD_DIE=" + die, *flags,
                            name, mode, arg], capture_output=True, text=True, timeout=120,
                           env=dict(self.env, FLEET_CLAUDE_BIN=stub, FLEET_PROOF_TIMEOUT="10"))
        with open(os.path.join(self.tmp, "state", "dd-starts")) as f:
            starts = f.read().split()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "launch", name + ".fs-start")))
        return p.returncode, p.stdout + p.stderr, starts

    def test_a_good_start_is_left_alone(self):
        rc, out, starts = self.go("")
        self.assertEqual((rc, starts), (0, ["fullscreen:new"]), out)
        self.assertNotIn("normal screen", out)

    def test_a_fullscreen_crash_starts_on_the_normal_screen(self):
        """The same session: resumed once its first prompt is in the transcript, else started new."""
        for name, die, mode, want in (("a", "fullscreen", "prompt", ["fullscreen:new", "normal:resume"]),
                                      ("b", "early", "prompt", ["fullscreen:new", "normal:new"]),
                                      ("d", "titled", "prompt", ["fullscreen:new", "normal:new"]),
                                      ("c", "fullscreen", "resume", ["fullscreen:resume", "normal:resume"])):
            rc, out, starts = self.go(die, name="dd-crash-" + name, mode=mode)
            self.assertEqual((rc, starts[-2:]), (0, want), out)
            self.assertIn("WARN dd-crash-%s: Claude died while starting in fullscreen" % name, out)
            self.assertIn("OK dd-crash-" + name, out)
            with open(os.path.join(self.tmp, "state", "roster.json")) as f:
                row = json.load(f)["dd-crash-" + name]
            live = subprocess.run(["pgrep", "-lf", os.path.basename(self.tmp) + "/claude-dying .*" + row["session_id"]], capture_output=True, text=True).stdout.strip().split("\n")
            self.assertEqual([p.split()[0] for p in live], [str(row["pid"])], "\n".join(p[-400:] for p in live))

    def test_dying_both_times_is_a_failure(self):
        rc, out, starts = self.go("all")
        self.assertNotEqual(rc, 0, out)
        self.assertEqual(starts, ["fullscreen:new", "normal:resume"], out)
        self.assertNotIn("OK dd-crash", out)
        self.assertIn("died twice", out)

    def test_a_marker_left_by_a_killed_launcher_starts_nothing(self):
        """The first prompt must not be sent again when that Claude dies hours later."""
        gone = subprocess.Popen(["true"]); gone.wait()
        for name, pid, age in (("dd-crash-gone", gone.pid, 0), ("dd-crash-old", os.getpid(), 3600)):
            rc, out, starts = self.go("", name=name)
            self.assertEqual(rc, 0, out)
            mark = os.path.join(self.tmp, "state", "launch", name + ".fs-start")
            with open(mark, "w") as f:
                f.write("%d\n" % pid)
            os.utime(mark, (time.time() - age,) * 2)
            with open(os.path.join(self.tmp, "state", "roster.json")) as f:
                os.kill(json.load(f)[name]["pid"], signal.SIGKILL)
            log = os.path.join(self.tmp, "state", "log", "fleet.log")
            end = time.time() + 20
            while time.time() < end and not re.search(name + " (exited|fullscreen)", pathlib.Path(log).read_text()):
                time.sleep(0.1)
            self.assertRegex(pathlib.Path(log).read_text(), name + " exited")
            with open(os.path.join(self.tmp, "state", "dd-starts")) as f:
                self.assertEqual(f.read().split(), starts, name)

    def test_no_second_start_when_fullscreen_is_off(self):
        rc, out, starts = self.go("all", "--env", "CLAUDE_CODE_NO_FLICKER=0")
        self.assertNotEqual(rc, 0, out)
        self.assertEqual(starts, ["normal:new"], out)


class Mouse(Base):
    def start(self, sock=None):
        self.tm("new-session", "-d", "-s", "ddfleet", "cat", sock=sock)

    def launch(self, name="dd-mouse"):
        self.run_ok([FLEET, "launch", "--no-proof", "--dir", os.path.join(self.tmp, "work"), name, "prompt", self.prompt])

    def test_control_tmux_conf_turns_it_on(self):
        self.start()
        self.assertEqual(self.mouse(), "on")

    def test_a_launch_that_starts_the_server_turns_it_off(self):
        self.launch()
        self.assertEqual(self.mouse(), "off")

    def test_keep_and_on_at_server_start(self):
        for want in ("keep", "on"):
            self.roles('tmux_mouse = "%s"\n' % want)
            self.launch("dd-mouse-" + want)
            self.assertEqual(self.mouse(), "on", want)

    def test_apply_over_a_live_server(self):
        self.start()
        self.assertEqual(self.helper("apply", "--dry-run"), "would run: tmux set-option -g mouse off")
        self.assertEqual(self.mouse(), "on")
        self.assertIn("OK tmux mouse off", self.helper("apply"))
        self.assertEqual(self.mouse(), "off")
        self.assertIn("OK tmux mouse off", self.helper("apply"))  # again: same answer, nothing breaks

    def test_roles_choose(self):
        self.start()
        self.roles('tmux_mouse = "keep"\n')
        self.assertIn("left alone", self.helper("apply"))
        self.assertEqual(self.mouse(), "on")
        self.tm("set-option", "-g", "mouse", "off")
        self.roles('tmux_mouse = "on"\n')
        self.assertIn("OK tmux mouse on", self.helper("apply"))
        self.assertEqual(self.mouse(), "on")

    def test_another_server_is_never_changed(self):
        """The default server of the same user, with the same session name on it, keeps its own value."""
        self.start()
        self.start(sock="default")
        self.helper("apply")
        self.assertEqual((self.mouse(), self.mouse(sock="default")), ("off", "on"))
        with mock.patch.dict(self.env, FLEET_TMUX_SOCKET="default"):
            self.assertIn("not set", self.helper("apply"))
        self.assertIn("not set", self.helper("apply", socket=False))  # a fleet on the shared default server
        self.assertEqual(self.mouse(sock="default"), "on")

    def test_no_server(self):
        self.assertIn("no fleet tmux server", self.helper("apply"))
        self.assertEqual(self.tm("list-sessions"), "")

    def test_desks_up_applies_it(self):
        self.start()
        out = self.run_ok([os.path.join(ROOT, "bin", "fleet-desks"), "up", "--dry-run"], FLEET_NO_DESKS="")
        self.assertIn("would run: tmux set-option -g mouse off", out)


class Roles(unittest.TestCase):
    def test_keys(self):
        sys.path.insert(0, LIB)
        import fleet_roles
        self.assertEqual(fleet_roles.KIT_TOP["claude_fullscreen"], "on")
        self.assertEqual(fleet_roles.KIT_TOP["tmux_mouse"], "off")
        for key, good, bad in (("claude_fullscreen", ("on", "off"), "keep"), ("tmux_mouse", ("on", "off", "keep"), "yes")):
            for v in good:
                self.assertEqual(fleet_roles.validate(fleet_roles.parse('%s = "%s"\n' % (key, v)))[key], v)
            with self.assertRaises(fleet_roles.RolesError):
                fleet_roles.validate(fleet_roles.parse('%s = "%s"\n' % (key, bad)))


if __name__ == "__main__":
    unittest.main()
