#!/usr/bin/env python3
"""Only the installed kit uses the fleet's real records (lib/fleet_state_guard.py and .sh).

Everything is made up: a login home with a state folder full of canary words, an installed copy of the kit that home's
.local/bin/fleet points to, and work copies next to it. FLEET_LOGIN_HOME names the made-up home, so the folder counts as
real. FLEET_TEST_ROOT=<an older kit tree> runs the same checks on that tree (the red half of red/green)."""
import ast
import concurrent.futures
import glob
import importlib.util
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402
ROOT = os.path.realpath(os.environ.get("FLEET_TEST_ROOT") or os.path.dirname(HERE))
CANARY = "canary-only-the-installed-kit-reads"
NOT_INSTALLED, UNSURE = "is not the installed one", "can't tell whether this copy"
PARTS = ("bin", "lib", "install", "skills", "hooks", "roles", "rules", ".claude-plugin", "bootstrap.sh", "VERSION")


def copy_kit(dest):
    for part in PARTS:
        src, to = os.path.join(ROOT, part), os.path.join(dest, part)
        if os.path.isdir(src):
            shutil.copytree(src, to, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
        elif os.path.exists(src):
            os.makedirs(dest, exist_ok=True)
            shutil.copy2(src, to)
    return dest


def git_file(root):
    """What `git worktree add` leaves in a linked worktree."""
    with open(os.path.join(root, ".git"), "w") as f:
        f.write("gitdir: /made-up/.git/worktrees/work\n")


def snapshot(folder):
    seen = {}
    for base, dirs, files in os.walk(folder):
        for name in dirs + files:
            p = os.path.join(base, name)
            st = os.lstat(p)
            body = open(p, "rb").read() if os.path.isfile(p) else None
            seen[os.path.relpath(p, folder)] = (st.st_mode, st.st_mtime_ns, body)
    return seen


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "fleet-test-state-guard.*"))  # what a killed run left
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="fleet-test-state-guard."))
        guard_own_tmux(None, None, [cls.tmp])  # a run that is cut off removes it too
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.home = os.path.join(cls.tmp, "home")
        cls.state = os.path.join(cls.home, ".local", "state", "fleet")
        os.makedirs(os.path.join(cls.home, ".local", "bin"))
        cls.installed = copy_kit(os.path.join(cls.tmp, "installed"))
        cls.work = copy_kit(os.path.join(cls.tmp, "work"))
        git_file(cls.work)
        cls.second = os.path.join(cls.tmp, "second")  # a second plain copy, no .git at all
        os.symlink(os.path.join(cls.installed, "bin", "fleet"), os.path.join(cls.home, ".local", "bin", "fleet"))

    def setUp(self):
        shutil.rmtree(self.state, ignore_errors=True)
        os.makedirs(os.path.join(self.state, "outbox"))
        self.put("roster.json", {CANARY: {"cli": "claude", "role": "worker"}})
        self.put("desk.goal.json", {"goal": CANARY, "openCalls": [{"id": "Q1", "question": CANARY, "status": "open"}]})
        self.put("lane.goal.json", {"goal": CANARY, "phases": [{"id": "P1", "title": CANARY}]})
        self.put("outbox/ledger.json", {CANARY: {"id": CANARY}})
        os.makedirs(os.path.join(self.state, "handoff", "peers"))
        with open(os.path.join(self.state, "handoff", "peers", CANARY + ".md"), "w") as f:
            f.write("Was: " + CANARY + "\n")

    def put(self, name, value):
        with open(os.path.join(self.state, name), "w") as f:
            json.dump(value, f)

    def env(self, **more):
        keep = {k: v for k, v in os.environ.items()
                if k in ("PATH", "LANG", "LC_ALL", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "FLEET_ROLES_FILE")}
        no_host_tick(keep, self.tmp)  # the tick here is refused; if it ever were not, it reads nothing of the host
        keep.update(HOME=self.home, FLEET_LOGIN_HOME=self.home, FLEET_SCHEDULE_SPAWN="0", FLEET_UI_PAGES="off", FLEET_TEST_BOX_CHECK="off",
                    FLEET_TMUX_SOCKET="fleet-state-guard-none", TMUX_TMPDIR=self.tmp, PYTHONDONTWRITEBYTECODE="1")
        keep.update(more)
        return {k: v for k, v in keep.items() if v is not None}

    def run_in(self, root, argv, cwd=None, **env):
        argv = [a.replace("@", root, 1) if a.startswith("@") else a for a in argv]
        return subprocess.run(argv, cwd=cwd or self.tmp, env=self.env(**env), stdin=subprocess.DEVNULL, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def refused(self, p, what):
        self.assertEqual(p.returncode, 3, "%s: %s%s" % (what, p.stdout, p.stderr))
        self.assertIn(NOT_INSTALLED, p.stderr, what)
        self.assertIn("export FLEET_STATE=", p.stderr, what)
        self.assertEqual(len([x for x in p.stderr.splitlines() if x.strip()]), 2, "%s says it in two lines: %s" % (what, p.stderr))
        self.assertNotIn(CANARY, p.stdout, what)

    def allowed(self, p, what):
        self.assertNotIn(NOT_INSTALLED, p.stdout + p.stderr, what)
        self.assertNotEqual(p.returncode, 3, "%s: %s%s" % (what, p.stdout, p.stderr))


def py(body):
    return ["python3", "-c", "import sys; sys.path.insert(0, sys.argv[1]); " + body, "@/lib"]


class Refused(Base):
    def commands(self):
        s = self.state
        return {
            "fleet ls": ["@/bin/fleet", "ls"],
            "tafk ls": ["@/bin/tafk", "ls"],
            "fleet outbox ll": ["@/bin/fleet", "outbox", "ll", "--all"],
            "fleet-goal check": ["@/bin/fleet-goal", "check", s + "/lane.goal.json"],
            "fleet-goal reads the state folder it picks": ["@/bin/fleet-goal", "check", "home/.local/state/fleet/lane.goal.json"],
            "fleet-desks status": ["@/bin/fleet-desks", "status"],
            "fleet-desks-restart": ["@/bin/fleet-desks-restart", "ROUTE", "--dry-run"],
            "fleet-lifecycle tick": ["@/bin/fleet-lifecycle", "tick", "--dry-run"],
            "fleet-remote verify": ["@/bin/fleet-remote", "verify"],
            "fleet-start at sign-in": ["@/bin/fleet-start", "--at-sign-in"],
            "fleet-release-gate": ["@/bin/fleet-release-gate", "status", "a" * 40],
            "tmux socket move": ["bash", "@/lib/fleet_tmux_socket_move.sh", "--restart", "--dry-run"],
            "rules refresh": ["bash", "@/install/rules.sh", "refresh"],
            "desk.sh": ["bash", "@/skills/running-the-decisions-desk/desk.sh", "open"],
            "roster.sh": ["bash", "@/skills/retiring-the-fleet-into-handoffs/roster.sh", s + "/handoff/peers"],
            "the outbox module": ["python3", "@/lib/fleet_outbox.py", "ll", "--all"],
            "the mesh module": ["python3", "@/lib/fleet_mesh.py", "roster"],
            "the inbox list": ["python3", "@/lib/fleet_mesh.py", "inbox", "ROUTE"],
        }

    def test_every_entry_stops_before_it_reads_or_writes(self):
        for state in (None, self.state):  # the default folder, and the live FLEET_STATE a lane inherits
            before = snapshot(self.state)
            for what, argv in self.commands().items():
                with self.subTest(what, state=state):
                    self.refused(self.run_in(self.work, argv, FLEET_STATE=state), what)
                    self.assertEqual(snapshot(self.state), before, what + " left the folder alone")

    def test_a_second_plain_copy_is_refused_too(self):
        if not os.path.isdir(self.second):
            copy_kit(self.second)
        for what in ("fleet ls", "the outbox module"):
            self.refused(self.run_in(self.second, self.commands()[what]), what)

    def test_other_spellings_of_the_folder(self):
        link = os.path.join(self.tmp, "link-to-state")
        if not os.path.islink(link):
            os.symlink(self.state, link)
        up = os.path.join(self.tmp, "home", "..", "home", ".local", "state", "fleet")
        for what, env in {"a symlink": dict(FLEET_STATE=link), "dots": dict(FLEET_STATE=up), "a relative path": dict(FLEET_STATE="home/.local/state/fleet"),
                          "a folder inside it": dict(FLEET_STATE=self.state + "/outbox"),
                          "XDG_STATE_HOME": dict(XDG_STATE_HOME=self.home + "/.local/state"),
                          "another HOME": dict(HOME=self.tmp, FLEET_STATE=self.state)}.items():
            with self.subTest(what):
                self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], **env), what)
                self.refused(self.run_in(self.work, ["python3", "@/lib/fleet_outbox.py", "ll", "--all"], **env), what)

    def test_no_variable_opens_it(self):
        for env in (dict(FLEET_REAL_RECORDS="write"), dict(FLEET_REAL_RECORDS="1"), dict(CLAUDE_PLUGIN_ROOT=self.work),
                    dict(FLEET_PREFIX=self.tmp), dict(FLEET_INSTALL_ALLOW_INHERITED="1")):
            with self.subTest(env):
                self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], **env), "fleet ls")

    def test_every_path_in_python_is_checked(self):
        s = self.state
        for what, body in {
            "open to read": "import fleet_rows; print(open(%r).read())" % (s + "/roster.json"),
            "open to write": "import fleet_rows; open(%r, 'w')" % (s + "/new"),
            "os.open": "import fleet_rows, os; os.open(%r, os.O_CREAT | os.O_WRONLY)" % (s + "/new"),
            "a list of the folder": "import fleet_rows, os; print(os.listdir(%r))" % s,
            "a rename into it": "import fleet_rows, os; open(%r, 'w').close(); os.replace(%r, %r)" % (self.tmp + "/a", self.tmp + "/a", s + "/roster.json"),
            "a rename out of it": "import fleet_rows, os; os.rename(%r, %r)" % (s + "/roster.json", self.tmp + "/b"),
            "a delete": "import fleet_rows, os; os.unlink(%r)" % (s + "/roster.json"),
            "a delete by folder handle": "import fleet_rows, shutil; shutil.rmtree(%r)" % (s + "/outbox"),
            "a new folder": "import fleet_rows, os; os.makedirs(%r)" % (s + "/new"),
            "new rights": "import fleet_rows, os; os.chmod(%r, 0o600)" % (s + "/roster.json"),
            "a link into it": "import fleet_rows, os; os.symlink('x', %r)" % (s + "/new"),
            "a database": "import fleet_rows, sqlite3; sqlite3.connect(%r)" % (s + "/new.db"),
            "a socket": "import fleet_rows, os, socket; os.chdir(%r); socket.socket(socket.AF_UNIX).bind('home/.local/state/fleet/s')" % self.tmp,
            "a copy": "import fleet_rows, shutil; shutil.copy(%r, %r)" % (__file__, s + "/new"),
            "a thread's own open": "import fleet_rows, threading; t = threading.Thread(target=open, args=(%r, 'w')); t.start(); t.join(); sys.exit(3)" % (s + "/new"),
            "the installed kit as a helper": "import fleet_rows, subprocess; subprocess.run([%r, 'ls'])" % (self.home + "/.local/bin/fleet"),
        }.items():
            with self.subTest(what):
                before = snapshot(s)
                self.refused(self.run_in(self.work, py(body)), what)
                self.assertEqual(snapshot(s), before, what)

    def test_the_lane_shims_leave_it_alone(self):
        fake = os.path.join(self.tmp, "fake-bin")
        os.makedirs(fake, exist_ok=True)
        for name in ("gh", "tmux"):
            with open(os.path.join(fake, name), "w") as f:
                f.write("#!/bin/sh\necho real-%s\n" % name)
            os.chmod(os.path.join(fake, name), 0o755)
        self.put("watch.json", {"lanes": {}})
        before = snapshot(self.state)
        env = dict(FLEET_STATE=self.state, FLEET_NAME="made-up", PATH=fake + ":" + os.environ["PATH"])
        self.refused(self.run_in(self.work, ["@/lib/pr-shim/gh", "pr", "merge", "1"], **env), "gh")
        p = self.run_in(self.work, ["@/lib/pr-shim/tmux", "kill-server"], TMUX="/made-up/socket,1,0", **env)
        self.assertEqual(p.returncode, 1, "the tmux guard still refuses: " + p.stderr)
        self.assertEqual(snapshot(self.state), before)

    def test_the_folder_an_installed_kit_marked(self):
        other = os.path.join(self.tmp, "other-state")
        os.makedirs(other, exist_ok=True)
        marker = os.path.join(other, ".fleet-install.json")
        for body in (json.dumps({"roots": [self.installed]}), "{broken", '{"roots": 7}', "[]"):
            with open(marker, "w") as f:
                f.write(body)
            with self.subTest(body[:12]):
                self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], FLEET_STATE=other), "fleet ls")
                self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], FLEET_STATE=other, FLEET_LOGIN_HOME=None, HOME=self.tmp), "with no login home named")
                self.allowed(self.run_in(self.installed, ["@/bin/fleet", "ls"], FLEET_STATE=other), "the installed kit")

    def test_a_test_folder_works(self):
        for env in (dict(FLEET_LOGIN_HOME=self.home), dict(FLEET_LOGIN_HOME=None)):
            d = tempfile.mkdtemp(dir=self.tmp)
            for argv in (["@/bin/fleet", "ls"], ["@/bin/fleet", "outbox", "ll", "--all"], ["@/bin/fleet-test-slot", "status"]):
                p = self.run_in(self.work, argv, FLEET_STATE=d, **env)
                self.allowed(p, argv)
                self.assertNotIn("fleet: ", p.stderr)

    def test_help_and_version_work_and_read_nothing(self):
        for argv in (["@/bin/fleet", a] for a in ("version", "--version", "help", "-h", "--help", "outbox")):
            before = snapshot(self.state)
            p = self.run_in(self.work, argv)
            self.assertNotIn(CANARY, p.stdout + p.stderr)
            self.assertEqual(snapshot(self.state), before)
            if argv[1] != "outbox":
                self.allowed(p, argv)
                want = 0 if argv[1] in ("version", "--version") else 2  # usage exits 2, asked for or not
                self.assertEqual(p.returncode, want, "%s: %s%s" % (argv, p.stdout, p.stderr))
                self.assertTrue(p.stdout.strip(), argv)


class TestSlots(Base):
    """The locks that keep test runs of every copy apart are in the real folder, and they are no records."""

    def test_the_test_runner_works_from_a_work_copy(self):
        tests = os.path.join(self.work, "test")
        os.makedirs(tests, exist_ok=True)
        shutil.copy(os.path.join(ROOT, "test", "run_all.py"), tests)
        for name in ("test_made_up_a.sh", "test_made_up_b.sh"):
            with open(os.path.join(tests, name), "w") as f:
                f.write("echo PASS\n")
        before = {k: v for k, v in snapshot(self.state).items() if not k.startswith("test-slots")}
        p = self.run_in(self.work, ["python3", "@/test/run_all.py", "-j", "2", "test_made_up_a.sh", "test_made_up_b.sh"], FLEET_STATE=self.state)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn(NOT_INSTALLED, p.stdout + p.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.state, "test-slots")), "control: it did take a slot there")
        self.assertEqual({k: v for k, v in snapshot(self.state).items() if not k.startswith("test-slots")}, before)

    def test_nothing_else_opens_through_it(self):
        slots = os.path.join(self.state, "test-slots")
        os.makedirs(slots)
        os.symlink(os.path.join(self.state, "roster.json"), os.path.join(slots, "link"))
        self.allowed(self.run_in(self.work, py("import fleet_rows; open(%r, 'w').close()" % os.path.join(slots, "slot-1.json"))), "a slot")
        for path in ("test-slots/../roster.json", "test-slots/link", "test-slots-2", "outbox/test-slots"):
            self.refused(self.run_in(self.work, py("import fleet_rows; open(%r, 'a').close()" % os.path.join(self.state, path))), path)
        self.refused(self.run_in(self.work, py("import fleet_rows, os; os.rename(%r, %r)" % (
            os.path.join(slots, "slot-1.json"), os.path.join(self.state, "roster.json")))), "a slot moved over a record")


class LiveTmux(Base):
    """A test state folder does not keep a work copy off the live fleet's tmux server; the check does. The live one here
    is a throwaway server in its own socket folder."""

    @classmethod
    def setUpClass(cls):
        reap_dead_owners("/tmp/fsg.*")
        super().setUpClass()

    def setUp(self):
        super().setUp()
        self.sock = tempfile.mkdtemp(prefix="fsg.", dir="/tmp")  # a socket path has room for about 100 characters
        self.addCleanup(shutil.rmtree, self.sock, True)
        guard_own_tmux("fleet", self.sock, [self.sock])
        self.live = os.path.join(self.sock, "tmux-%d" % os.getuid(), "fleet")
        self.t = dict(TMUX_TMPDIR=self.sock, FLEET_TMUX_SOCKET=None, FLEET_LIVE_TMUX_SOCKET=self.live,
                      FLEET_STATE=tempfile.mkdtemp(dir=self.tmp), FLEET_SCHEDULE_SPAWN=None)
        self.addCleanup(self.stop)
        self.assertEqual(self.tmux("new-session", "-d", "-s", "fleet", "sleep 300").returncode, 0)

    def tmux(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        return subprocess.run(["tmux", "-L", "fleet"] + list(args), env=dict(env, TMUX_TMPDIR=self.sock), capture_output=True, text=True, timeout=20)

    def stop(self):
        self.assertTrue(os.path.isdir(self.sock))  # without its folder tmux would go to /tmp, where the live one is
        with mock.patch.dict(os.environ, TMUX_TMPDIR=self.sock):
            os.environ.pop("TMUX", None)
            kill_own_tmux("fleet")

    def panes(self):
        return self.tmux("list-panes", "-a", "-F", "#{session_name} #{pane_id} #{pane_start_command}").stdout

    def test_a_work_copy_never_reaches_it(self):
        before, log = self.panes(), os.path.join(self.sock, "calls")
        fake = os.path.join(self.sock, "bin")
        os.mkdir(fake)
        with open(os.path.join(fake, "tmux"), "w") as f:
            f.write("#!/bin/sh\necho \"$@\" >> %s\nexit 1\n" % log)
        os.chmod(os.path.join(fake, "tmux"), 0o755)
        for what, argv, more in (
                ("fleet ls", ["@/bin/fleet", "ls"], {}),
                ("fleet ls, the name given", ["@/bin/fleet", "ls"], dict(FLEET_TMUX_SOCKET="fleet")),
                ("tick", ["@/bin/fleet-lifecycle", "tick"], {}),
                ("desks", ["@/bin/fleet-desks", "status"], {}),
                ("remote", ["@/bin/fleet-remote", "verify"], {}),
                ("the scheduler", ["python3", "@/lib/fleet_schedule.py", "ensure"], {}),
                ("the scheduler, the name given", ["python3", "@/lib/fleet_schedule.py", "ensure"], dict(FLEET_TMUX_SOCKET="fleet")),
                ("the restart script", ["bash", "@/lib/fleet_tmux_socket_move.sh", "--restart", "--dry-run"], dict(FLEET_TMUX_SOCKET="fleet")),
                ("the move off tmux's default server", ["bash", "@/lib/fleet_tmux_socket_move.sh", "--yes"], {}),
                ("a message's wake", py("import fleet_mesh; fleet_mesh._run(fleet_mesh._tmux_argv('list-panes', '-a'))"), {}),
                ("-S", py("import fleet_rows, subprocess; subprocess.run(['tmux', '-S', %r, 'kill-server'])" % self.live), {}),
                ("-uL", py("import fleet_rows, subprocess; subprocess.run(['env', '-u', 'TMUX', 'tmux', '-uL', 'fleet', 'kill-server'])"), {}),
                ("$TMUX", py("import fleet_rows, subprocess; subprocess.run(['tmux', 'kill-server'])"), dict(TMUX=self.live + ",1,0"))):
            with self.subTest(what):
                p = self.run_in(self.work, argv, **dict(self.t, PATH=fake + ":" + os.environ["PATH"], **more))
                self.refused(p, what)
                self.assertIn("live tmux server", p.stderr)
                self.assertFalse(os.path.exists(log), what + ": no tmux call at all")
        self.assertEqual(self.panes(), before)

    def test_a_command_without_tmux_still_runs(self):
        """bin/fleet settles the server before every command. One that needs none runs from a work copy on a test folder."""
        log, fake = os.path.join(self.sock, "calls"), os.path.join(self.sock, "bin")
        os.mkdir(fake)
        with open(os.path.join(fake, "tmux"), "w") as f:
            f.write("#!/bin/sh\necho \"$@\" >> %s\nexit 1\n" % log)
        os.chmod(os.path.join(fake, "tmux"), 0o755)
        for argv in (["skills", "show", "running-the-decisions-desk"], ["release-gate", "status", "0" * 40], ["test-slot", "status"],
                     ["watch", "check"], ["outbox", "ll", "--all"], ["decisions", "ll"], ["roles", "path"], ["who-opened", "a/b#1"],
                     ["cost-mode", "status"], ["rules", "path"], ["pr-ledger", "ls"], ["mcp", "ls"]):
            for name in (None, "fleet"):
                with self.subTest(argv, name=name):
                    p = self.run_in(self.work, ["@/bin/fleet"] + argv, **dict(self.t, FLEET_TMUX_SOCKET=name, PATH=fake + ":" + os.environ["PATH"]))
                    self.assertNotIn(NOT_INSTALLED, p.stdout + p.stderr)
                    self.assertFalse(os.path.exists(log), "no tmux call at all")

    def test_the_one_question_a_work_copy_may_ask(self):
        ask = "import fleet_rows, subprocess; print(subprocess.run(['tmux', '-S', %r] + %r, capture_output=True, text=True).stdout)"
        who = ["list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"]
        p = self.run_in(self.work, py(ask % (self.live, who)), **self.t)
        self.assertRegex(p.stdout, r"^\d+ %\d+\n", p.stderr)
        for more in ([";", "kill-server"], ["-t", "x"]):
            self.refused(self.run_in(self.work, py(ask % (self.live, who + more)), **self.t), more)
        with open(os.path.join(ROOT, "lib", "fleet_caller.py")) as f:
            self.assertIn('"-S", sock, "list-panes", "-a", "-F", "#{pane_pid} #{pane_id}"]', f.read())

    def test_the_installed_kit_and_a_test_server_work(self):
        p = self.run_in(self.installed, ["@/bin/fleet", "ls"], **self.t)
        self.allowed(p, "the installed kit")
        q = self.run_in(self.installed, py("import fleet_mesh; print(fleet_mesh._run(fleet_mesh._tmux_argv('list-sessions')))"), **self.t)
        self.assertIn("(True", q.stdout, q.stderr)
        for argv in (["@/bin/fleet", "ls"], ["@/bin/fleet-desks", "status"]):
            self.allowed(self.run_in(self.work, argv, **dict(self.t, FLEET_TMUX_SOCKET="made-up")), argv)
            self.allowed(self.run_in(self.work, argv, **dict(self.t, TMUX_TMPDIR=self.tmp)), argv)


class ReadMode(Base):
    def test_it_reads_says_so_and_never_writes(self):
        before = snapshot(self.state)
        p = self.run_in(self.work, py("import fleet_rows; print(open(%r).read())" % (self.state + "/roster.json")), FLEET_REAL_RECORDS="read")
        self.assertEqual((p.returncode, CANARY in p.stdout), (0, True), p.stderr)
        self.assertIn("reads the fleet's real records", p.stderr)
        self.assertIn("writes nothing", p.stderr)
        p = self.run_in(self.work, ["@/bin/fleet-goal", "check", self.state + "/lane.goal.json"], FLEET_REAL_RECORDS="read")
        self.assertIn("reads the fleet's real records", p.stderr)
        self.assertNotIn(NOT_INSTALLED, p.stderr)
        for body in ("open(%r, 'a')" % (self.state + "/roster.json"), "open(%r, 'r+')" % (self.state + "/roster.json"),
                     "import os; os.unlink(%r)" % (self.state + "/roster.json"),
                     "import os; d = os.open(%r, os.O_RDONLY); os.open('new', os.O_CREAT | os.O_WRONLY, dir_fd=d)" % self.state,
                     "import os; d = os.open(%r, os.O_RDONLY); os.unlink('roster.json', dir_fd=d)" % self.state,
                     "import subprocess; subprocess.run([%r, 'ls'])" % (self.home + "/.local/bin/fleet")):
            with self.subTest(body):
                p = self.run_in(self.work, py("import fleet_rows; " + body), FLEET_REAL_RECORDS="read")
                self.assertEqual(p.returncode, 3, p.stderr)
                self.assertIn(NOT_INSTALLED, p.stderr)
        self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], FLEET_REAL_RECORDS="read"), "a shell command can write, so it stays refused")
        self.assertEqual(snapshot(self.state), before)


class Installed(Base):
    """Every way an installed kit runs. One test each; none may be refused or say anything."""

    def works(self, root, quiet=True, **env):
        p = self.run_in(root, ["@/bin/fleet", "ls"], **env)
        self.allowed(p, "fleet ls")
        self.assertIn(CANARY, p.stdout, p.stderr)
        q = self.run_in(root, ["python3", "@/lib/fleet_outbox.py", "ll", "--all"], **env)
        self.allowed(q, "the outbox")
        w = self.run_in(root, py("import fleet_rows; open(%r, 'w').write('x'); print('wrote')" % (self.state + "/new")), **env)
        self.assertEqual(w.stdout.strip(), "wrote", w.stderr)
        if quiet:
            self.assertNotIn(UNSURE, p.stderr + q.stderr + w.stderr)
        return p.stderr + q.stderr + w.stderr

    def test_the_link_in_the_login_home(self):
        self.works(self.installed)
        p = self.run_in(self.installed, [self.home + "/.local/bin/fleet", "ls"], FLEET_STATE=self.state)
        self.assertIn(CANARY, p.stdout, p.stderr)

    def test_a_lane_whose_HOME_differs(self):
        os.makedirs(self.tmp + "/lane-home", exist_ok=True)
        self.works(self.installed, HOME=self.tmp + "/lane-home", FLEET_STATE=self.state)

    def test_the_link_goes_through_other_links(self):
        alias = os.path.join(self.tmp, "alias")
        if not os.path.islink(alias):
            os.symlink(self.installed, alias)
        self.works(alias)

    def test_an_installed_checkout_that_is_a_git_worktree(self):
        git_file(self.installed)
        try:
            self.works(self.installed)
        finally:
            os.unlink(os.path.join(self.installed, ".git"))

    def test_the_plugin_copies_claude_runs(self):
        for place in ("cache/market/fleet/1.0.0", "marketplaces/market"):
            root = os.path.join(self.home, ".claude", "plugins", place)
            if not os.path.isdir(root):
                copy_kit(root)
            for git in (False, True):
                if git:
                    git_file(root)
                with self.subTest(place, git=git):
                    self.works(root)
        other = os.path.join(self.home, ".claude-work", "plugins", "cache", "market", "fleet", "1.0.0")
        copy_kit(other)
        self.addCleanup(shutil.rmtree, os.path.join(self.home, ".claude-work"), True)
        self.works(other)  # CLAUDE_CONFIG_DIR is not set, as under a timer

    def test_the_hooks_and_the_message_server(self):
        first = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}\n'
        for root, ok in ((self.installed, True), (self.work, False)):
            p = subprocess.run(["python3", root + "/lib/fleet_mesh.py", "serve"], input=first, text=True, capture_output=True,
                               env=self.env(FLEET_NAME="made-up"), cwd=self.tmp, timeout=60)
            self.assertEqual(NOT_INSTALLED not in p.stderr, ok, p.stderr)
            if ok:
                self.assertIn('"serverInfo"', p.stdout)
        with open(os.path.join(ROOT, "hooks", "hooks.json")) as f:
            for cmd in sorted(set(re.findall(r'"command":\s*"((?:[^"\\]|\\.)*)"', f.read()))):
                p = subprocess.run(["bash", "-c", json.loads('"%s"' % cmd)], input="{}", text=True, capture_output=True, cwd=self.tmp,
                                   env=self.env(CLAUDE_PLUGIN_ROOT=self.installed, FLEET_NAME="made-up"), timeout=60)
                self.assertNotIn(NOT_INSTALLED, p.stderr, cmd)
                self.assertNotIn("Traceback", p.stderr, cmd)

    def test_the_tree_an_update_tries_first_and_the_one_it_puts_aside(self):
        for name in (".fleet-update.Ab12Cd/tree", "installed.prev-v1.0.0"):
            root = os.path.join(self.tmp, name)
            if not os.path.isdir(root):
                copy_kit(root)
            with self.subTest(name):
                self.works(root)

    def test_an_install_the_marker_lists(self):
        root = os.path.join(self.tmp, "elsewhere")
        if not os.path.isdir(root):
            copy_kit(root)
        self.refused(self.run_in(root, ["@/bin/fleet", "ls"]), "before its installer ran")
        p = self.run_in(root, ["bash", "-c", '. "$1/lib/fleet_state_guard.sh"; fleet_state_adopt "$1" "$2" 1', "_", "@", self.state])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.refused(self.run_in(root, ["@/bin/fleet", "ls"]), "a dry run changes nothing")
        p = self.run_in(root, ["bash", "-c", '. "$1/lib/fleet_state_guard.sh"; fleet_state_adopt "$1" "$2" 0', "_", "@", self.state])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.works(root)
        self.works(self.installed)

    def test_an_installer_run_from_a_worktree_is_refused(self):
        before = snapshot(self.state)
        p = self.run_in(self.work, ["bash", "-c", '. "$1/lib/fleet_state_guard.sh"; fleet_state_adopt "$1" "$2" 0; echo went-on', "_", "@", self.state])
        self.refused(p, "adopt")
        self.assertNotIn("went-on", p.stdout)
        self.assertEqual(snapshot(self.state), before)

    def test_a_test_folder_does_not_open_the_real_home_to_a_worktrees_installer(self):
        """What the refusal advises, followed to the letter, must not end in a worktree taking the install over."""
        test = {"FLEET_STATE": tempfile.mkdtemp(dir=self.tmp), "FLEET_TMUX_SOCKET": "fleet-state-guard-none"}
        os.makedirs(self.home + "/.codex", exist_ok=True)
        with open(self.home + "/.codex/AGENTS.md", "w") as f:
            f.write("mine\n<!-- fleet-rules:begin -->\nrules\n<!-- fleet-rules:end -->\n")
        before = snapshot(self.home)
        calls = [["install/%s.sh" % c, "--no-desks"] for c in ("codex", "claude", "opencode", "kiro", "agy")]
        calls += [["install/claude.sh", "--plugin-only", "--no-desks"], ["install/codex.sh", "--uninstall"],
                  ["install/rules.sh", "refresh"], ["install/rules.sh", "uninstall"]]
        for call in calls:
            with self.subTest(call):
                self.refused(self.run_in(self.work, ["bash", "@/" + call[0]] + call[1:], **test), " ".join(call))
                self.assertEqual(snapshot(self.home), before)
        self.refused(self.run_in(self.work, ["@/bin/fleet", "uninstall"], **test), "fleet uninstall")
        if not os.path.isdir(self.second):
            copy_kit(self.second)
        self.refused(self.run_in(self.second, ["bash", "@/install/rules.sh", "uninstall"], **test), "a second copy's uninstall")
        self.assertEqual(snapshot(self.home), before)
        own = tempfile.mkdtemp(dir=self.tmp)
        self.allowed(self.run_in(self.work, ["bash", "@/install/codex.sh", "--no-desks"], HOME=own, **test), "a test home")
        self.assertTrue(os.path.islink(own + "/.local/bin/fleet"))

    def test_an_installer_is_asked_about_the_home_also_with_a_temp_folder(self):
        """Without FLEET_LOGIN_HOME a temp folder skips the Python check. An installer must not take that short cut."""
        fake = tempfile.mkdtemp(dir=self.tmp)
        with open(os.path.join(fake, "python3"), "w") as f:
            f.write("#!/bin/sh\nexit 3\n")
        os.chmod(os.path.join(fake, "python3"), 0o755)
        folder = tempfile.mkdtemp(prefix="fleet-test-guard-cut.", dir="/tmp")
        self.addCleanup(shutil.rmtree, folder, True)
        for call, rc in (('fleet_state_guard "$1" "$2"', 0), ('fleet_state_adopt "$1" "$2" 0', 3), ('fleet_state_home "$1" "$2" home', 3)):
            p = self.run_in(self.work, ["bash", "-c", '. "$1/lib/fleet_state_guard.sh"; ' + call, "_", "@", folder],
                            PATH=fake + ":" + os.environ["PATH"], FLEET_LOGIN_HOME=None)
            self.assertEqual(p.returncode, rc, call + p.stderr)

    def test_an_install_with_its_own_prefix(self):
        """The old ~/.local/bin link still points to another copy on disk."""
        root = copy_kit(os.path.join(self.tmp, "with-prefix"))
        prefix = os.path.join(self.tmp, "opt")
        os.makedirs(prefix + "/bin")
        os.symlink(root + "/bin/fleet", prefix + "/bin/fleet")
        self.works(root, FLEET_PREFIX=prefix)
        p = self.run_in(root, ["@/bin/fleet", "ls"])
        self.refused(p, "without the prefix it looks like a second copy")
        self.assertIn("run its installer once", p.stderr)
        self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], FLEET_PREFIX=prefix), "a worktree with that prefix set")
        # what fleet update runs marks the copy it updated, so nobody has to set the prefix afterwards
        update = dict(FLEET_UPDATE_MIGRATION_HANDLED="1")
        refresh = ["bash", "@/install/rules.sh", "refresh"]
        self.refused(self.run_in(root, refresh, **update), "an update's refresh does not make a second copy the installed one")
        self.allowed(self.run_in(root, refresh, FLEET_PREFIX=prefix, **update), "the refresh in an update")
        self.works(root)
        # the other install updates: both stay installed
        self.allowed(self.run_in(self.installed, refresh, **update), "the other install's update")
        self.works(self.installed)
        self.works(root)
        self.refused(self.run_in(self.work, ["bash", "@/install/rules.sh", "refresh"], FLEET_UPDATE_MIGRATION_HANDLED="1"), "a worktree's")

    def test_an_install_with_its_own_prefix_before_there_are_any_records(self):
        home = os.path.join(self.tmp, "new-home")
        os.makedirs(home + "/.local/bin")
        os.symlink(self.installed + "/bin/fleet", home + "/.local/bin/fleet")
        root, state = copy_kit(os.path.join(self.tmp, "no-records-yet")), home + "/.local/state/fleet"
        env = dict(HOME=home, FLEET_LOGIN_HOME=home, FLEET_STATE=None)
        self.refused(self.run_in(root, ["@/bin/fleet", "ls"], **env), "before its installer ran")
        self.assertFalse(os.path.exists(state))
        p = self.run_in(root, ["bash", "@/install/codex.sh", "--no-desks", "--prefix", self.tmp + "/opt2"], **env)
        self.allowed(p, "its installer")
        self.assertEqual(os.stat(state).st_mode & 0o777, 0o700)
        self.allowed(self.run_in(root, ["@/bin/fleet", "ls"], **env), "without the prefix, once its installer has run")

    def test_a_worktree_behind_the_prefix_link_is_still_a_work_copy(self):
        prefix = tempfile.mkdtemp(dir=self.tmp)
        os.makedirs(prefix + "/bin")
        os.symlink(self.installed + "/bin/fleet", prefix + "/bin/fleet")
        test = dict(HOME=tempfile.mkdtemp(dir=self.tmp), FLEET_STATE=tempfile.mkdtemp(dir=self.tmp), FLEET_PREFIX=prefix)
        p = self.run_in(self.work, ["bash", "@/install/codex.sh", "--no-desks"], **test)
        self.refused(p, "a test HOME, with the prefix of the real install")
        self.assertIn("unset FLEET_PREFIX", p.stderr)
        named = ["bash", "@/install/codex.sh", "--no-desks", "--prefix", prefix]
        self.refused(self.run_in(self.work, named, **dict(test, FLEET_PREFIX=None)), "the same with --prefix")
        named[-1] = os.path.basename(prefix)
        self.refused(self.run_in(self.work, named, cwd=self.tmp, **dict(test, FLEET_PREFIX=None)), "a relative --prefix")
        os.makedirs(self.tmp + "/deep/er")
        os.symlink(self.tmp + "/deep/er", self.tmp + "/lnk")
        os.symlink(prefix, self.tmp + "/deep/opt")
        for form in ("lnk/../opt", self.tmp + "/lnk/../opt"):
            named[-1] = form
            self.refused(self.run_in(self.work, named, cwd=self.tmp, **dict(test, FLEET_PREFIX=None)), form)
        self.assertEqual(os.path.realpath(prefix + "/bin/fleet"), self.installed + "/bin/fleet")
        os.unlink(prefix + "/bin/fleet")
        os.symlink(self.work + "/bin/fleet", prefix + "/bin/fleet")
        self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"], FLEET_PREFIX=prefix), "a worktree the prefix link names")

    def test_a_worktree_behind_its_own_prefix_needs_its_installer_once(self):
        home, prefix = tempfile.mkdtemp(dir=self.tmp), tempfile.mkdtemp(dir=self.tmp)
        os.makedirs(prefix + "/bin")
        os.makedirs(home + "/.local/state/fleet")
        os.symlink(self.work + "/bin/fleet", prefix + "/bin/fleet")
        own = dict(HOME=home, FLEET_LOGIN_HOME=home, FLEET_PREFIX=prefix)
        ls = ["@/bin/fleet", "ls"]
        plugin = copy_kit(os.path.join(home, ".claude", "plugins", "cache", "kit"))
        self.refused(self.run_in(self.work, ls, **own), "next to a plugin copy, which no link names")
        self.allowed(self.run_in(plugin, ls, **own), "the plugin copy")
        os.makedirs(home + "/.local/bin")
        os.symlink(self.tmp + "/away/bin/fleet", home + "/.local/bin/fleet")
        self.refused(self.run_in(self.work, ls, **own), "while an update has the installed kit away")
        os.unlink(home + "/.local/bin/fleet")
        shutil.rmtree(plugin)
        self.refused(self.run_in(self.work, ls, **own), "alone, before its installer ran")
        self.allowed(self.run_in(self.work, ["bash", "@/install/codex.sh", "--no-desks"], **own), "its installer")
        self.allowed(self.run_in(self.work, ls, **own), "after it")
        self.allowed(self.run_in(self.work, ls, **dict(own, FLEET_PREFIX=None)), "after it, without the prefix")

    def test_an_install_with_its_own_records_folder_can_be_uninstalled(self):
        root, prefix = copy_kit(os.path.join(self.tmp, "own-records")), tempfile.mkdtemp(dir=self.tmp)
        folder = tempfile.mkdtemp(dir=self.home)
        with open(folder + "/.fleet-install.json", "w") as f:
            json.dump({"roots": [root], "home": self.home}, f)
        self.allowed(self.run_in(root, ["bash", "@/install/rules.sh", "uninstall"], FLEET_STATE=folder, FLEET_PREFIX=prefix), "it")
        self.allowed(self.run_in(root, ["bash", "@/install/rules.sh", "uninstall"], FLEET_STATE=folder), "without the prefix")
        with open(folder + "/.fleet-install.json", "w") as f:
            json.dump({"roots": [root], "home": self.tmp + "/test-home"}, f)
        self.refused(self.run_in(root, ["bash", "@/install/rules.sh", "uninstall"], FLEET_STATE=folder), "a test home's install")
        with open(folder + "/.fleet-install.json", "w") as f:
            json.dump({"roots": [self.work]}, f)
        self.refused(self.run_in(self.work, ["bash", "@/install/rules.sh", "uninstall"], FLEET_STATE=folder), "a worktree")
        shutil.rmtree(folder)

    def test_a_worktrees_bootstrap_asks_before_there_are_any_records(self):
        before = snapshot(self.home)
        p = self.run_in(self.work, ["bash", "@/bootstrap.sh", "--yes", "--no-tools", "--no-desks"], FLEET_STATE=self.tmp + "/not-there")
        self.refused(p, "bootstrap")
        self.assertEqual(snapshot(self.home), before)

    def test_a_work_copy_builds_no_lane_home_in_the_real_records(self):
        lane = os.path.join(self.state, "kiro", "lane")
        self.refused(self.run_in(self.work, ["bash", "@/install/kiro-lane-home.sh", lane, "worker"]), "a kiro lane home")
        self.assertFalse(os.path.exists(lane))

    def test_a_worktree_may_install_under_a_prefix_of_its_own(self):
        prefix = tempfile.mkdtemp(dir=self.tmp)
        test = dict(HOME=tempfile.mkdtemp(dir=self.tmp), FLEET_STATE=tempfile.mkdtemp(dir=self.tmp))
        for _ in range(2):  # the second run finds its own link there
            p = self.run_in(self.work, ["bash", "@/install/codex.sh", "--no-desks", "--prefix", prefix], **test)
            self.allowed(p, "a test home and a test prefix")
        self.assertEqual(os.path.realpath(prefix + "/bin/fleet"), self.work + "/bin/fleet")

    def test_when_the_check_cannot_tell_the_kit_goes_on_and_says_so_once(self):
        link = os.path.join(self.home, ".local", "bin", "fleet")
        target = os.readlink(link)
        os.unlink(link)
        try:
            said = self.works(self.installed, quiet=False)
            self.assertEqual(said.count(UNSURE), 1, said)
            self.assertNotIn(UNSURE, self.works(self.installed, quiet=False))
            self.refused(self.run_in(self.work, ["@/bin/fleet", "ls"]), "a git worktree is a work copy even then")
        finally:
            os.symlink(target, link)

    def test_when_the_check_does_not_run_the_installed_kit_goes_on(self):
        fake = os.path.join(self.tmp, "no-python")
        os.makedirs(fake, exist_ok=True)
        with open(os.path.join(fake, "python3"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(fake, "python3"), 0o755)
        ask = ["bash", "-c", '. "$1/lib/fleet_state_guard.sh"; fleet_state_guard "$1" "$2"; echo went-on', "_", "@", self.state]
        path = fake + ":" + os.environ["PATH"]
        p = self.run_in(self.installed, ask, PATH=path)
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "went-on"), p.stderr)
        self.assertIn("did not run", p.stderr)
        p = self.run_in(self.work, ask, PATH=path)
        self.assertEqual((p.returncode, p.stdout.strip()), (3, ""), p.stderr)


class Unit(Base):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("guard_under_test", os.path.join(self.work, "lib", "fleet_state_guard.py"))
        self.g = importlib.util.module_from_spec(spec)
        armed = getattr(sys, "_fleet_state_guard", None)
        sys._fleet_state_guard = "test"  # this process gets no hook
        spec.loader.exec_module(self.g)
        sys._fleet_state_guard = armed

    def test_the_real_login_home_stays_protected(self):
        os.environ["FLEET_LOGIN_HOME"] = self.home
        self.addCleanup(os.environ.pop, "FLEET_LOGIN_HOME", None)
        real = pwd.getpwuid(os.getuid()).pw_dir
        self.assertEqual(self.g.login_homes(), [real, self.home])
        found = self.g.real_folder(os.path.join(real, ".local", "state", "fleet", "x"))
        self.assertIsNotNone(found)
        self.assertEqual(self.g.live_servers()[0], (real, "/tmp/tmux-%d/fleet" % os.getuid()))
        self.assertNotEqual(self.g.verdict(self.installed, found), self.g.INSTALLED, "the made-up link says nothing about the real folder")

    def test_an_installed_kit_marks_its_own_folder_and_no_temp_folder(self):
        self.g.login_homes = lambda: [self.home]
        folder = tempfile.mkdtemp(dir=self.tmp)
        self.assertFalse(self.g.mark(folder, self.installed), "a folder under the temp dirs")
        self.g._temp = lambda p: False
        self.assertFalse(self.g.mark(folder, self.work), "a work copy marks nothing")
        self.assertFalse(self.g.mark(self.state, self.installed), "the default folder needs no marker")
        self.assertTrue(self.g.mark(folder, self.installed))
        self.assertEqual(self.g._marker_roots(folder), [self.installed])
        self.assertEqual(self.g.verdict(self.work, self.g.real_folder(folder)), self.g.WORK_COPY)
        os.chmod(folder, 0o500)
        self.addCleanup(os.chmod, folder, 0o700)
        os.makedirs(self.tmp + "/x", exist_ok=True)
        self.assertIn(self.g._write_marker(folder, ["/x"]), (False, True) if os.getuid() == 0 else (False,), "a folder it can't write is no error")

    def test_a_prefix_needs_no_temp_folder_that_can_be_written(self):
        """A read-only sandbox or a full disk: tempfile finds no folder, and a command that only reads must still work."""
        body = ("import tempfile\ndef none(): raise FileNotFoundError(2, 'No usable temporary directory found')\n"
                "tempfile.gettempdir = none\nimport fleet_state_guard as g; print(g.check(%r, write=False))" % self.state)
        p = self.run_in(self.installed, ["python3", "-c", "import sys; sys.path.insert(0, sys.argv[1])\n" + body, "@/lib"],
                        FLEET_PREFIX=self.home + "/opt")
        self.assertEqual((p.returncode, p.stdout.strip()), (0, "True"), p.stderr)

    def test_a_folder_inside_the_records_gets_no_marker(self):
        """A marker in a lane's folder would shut a second install on the same records out of that lane."""
        lane = os.path.join(self.state, "kiro", "lane")
        os.makedirs(lane)
        with mock.patch.object(self.g, "_temp", return_value=False):
            self.assertFalse(self.g.mark(lane, self.installed))
        self.assertEqual(os.listdir(lane), [])

    def test_a_marker_a_plain_command_wrote_names_the_home(self):
        """Without it, an install with its own records folder could not be uninstalled once another copy took the link."""
        own = tempfile.mkdtemp(dir=self.tmp)
        with mock.patch.object(self.g, "_temp", return_value=False), mock.patch.object(self.g, "login_homes", return_value=[self.home]):
            self.assertTrue(self.g.mark(own, self.installed))
        self.assertEqual((self.g._marker_roots(own), self.g._marker_home(own)), ([self.installed], os.path.realpath(self.home)))

    def test_an_installed_kit_gets_no_hook(self):
        for homes, wants in (([self.home], 0), ([self.home, self.tmp], 1)):
            hooks = []
            self.g.login_homes, self.g.ROOT = (lambda h=homes: h), self.installed
            armed, sys._fleet_state_guard = getattr(sys, "_fleet_state_guard", None), None
            add, sys.addaudithook = sys.addaudithook, hooks.append
            try:
                self.g.arm()
            finally:
                sys.addaudithook, sys._fleet_state_guard = add, armed
            self.assertEqual(len(hooks), wants, homes)


SHELL_PICK = re.compile(r"\$\{?FLEET_STATE\b|\.local/state")
PY_PICK = re.compile(r"""(environ|getenv|env)\b[^\n]*["']FLEET_STATE["']|\.local["', /]+state""")
# Shell files that use the state folder of a caller that already asked, or hand FLEET_STATE on without opening it.
SHELL_OK = {
    "lib/fleet_state_guard.sh": "the guard",
    "lib/fleet_tmux_socket.sh": "sourced by bin/fleet and its siblings after they asked",
    "install/common.sh": "fc_state_dir; every installer asks with fc_adopt_state, rules.sh with fleet_state_guard",
}


def tracked(*places):
    for place in places:
        for base, dirs, files in os.walk(os.path.join(ROOT, place)):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                yield os.path.relpath(os.path.join(base, name), ROOT)
    yield "bootstrap.sh"


class Lint(unittest.TestCase):
    """A new file that can be run or picks the state folder must ask first."""

    def test_every_python_file_loads_the_guard_first(self):
        text, imports = {}, {}
        for rel in tracked("lib", "bin", "skills", "hooks", "install"):
            path = os.path.join(ROOT, rel)
            if os.path.islink(path):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                body = f.read()
            if rel.endswith(".py") or re.match(r"#!.*python", body):
                name = os.path.basename(rel)[:-3] if rel.endswith(".py") else rel
                text[name] = (rel, body)
                top = ast.parse(body).body  # fleet_roster_lock.py also runs as text, so its import is under an if
                top += [x for n in top if isinstance(n, ast.If) and "'__file__'" in ast.unparse(n.test) for x in n.body]
                imports[name] = [m for n in top if isinstance(n, (ast.Import, ast.ImportFrom))
                                 for m in ([a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""])]
        self.assertGreater(len(text), 200)

        def loads(name, seen):
            return any(m == "fleet_state_guard" or (m in imports and m not in seen and loads(m, seen | {m})) for m in imports[name])
        missing = [rel for name, (rel, body) in sorted(text.items()) if name != "fleet_state_guard"
                   and ("__main__" in body or PY_PICK.search(body) or not rel.endswith(".py")) and not loads(name, {name})]
        self.assertEqual(missing, [], "add `import fleet_state_guard` below the other imports")

    def test_a_command_that_is_asked_later_hands_over_to_a_guarded_helper(self):
        """bin/fleet lets these run without the live server (socket_later). Then their helper must be the one that asks."""
        with open(os.path.join(ROOT, "bin", "fleet"), encoding="utf-8") as f:
            text = f.read()
        listed, rest = re.search(r"\n  ((?:1:[\w-]+\|?)+)\)\n    socket_later=1(.*)", text, re.S).groups()
        names = listed.replace("1:", "").split("|")
        self.assertGreater(len(names), 20)
        for name in names:
            with self.subTest(name):
                arm = re.search(r"\n  (?:[\w-]+\|)*%s(?:\|[\w-]+)*\)(.*?);;" % re.escape(name), rest, re.S).group(1)
                self.assertNotRegex(arm, r"\btm\b|\btmux\b|SOCKET", "it uses the server itself")
                helpers = re.findall(r'"\$(?:ROOT|BINDIR)/([\w./-]+(?:\$sub)?)"', arm)
                self.assertTrue(helpers, arm)
                for helper in {("bin/" + h if "/" not in h else h).replace("$sub", name) for h in helpers}:
                    path = os.path.join(ROOT, helper)
                    with open(path, encoding="utf-8") as f:
                        shell = "python" not in f.readline() and not helper.endswith(".py")
                        body = "".join(x for x in f if not x.lstrip().startswith("#"))
                    if shell:
                        self.assertNotRegex(body, r"(?i)tmux", helper + " has tmux in its code")
                        continue
                    p = subprocess.run([sys.executable, "-I", "-c", "import os, sys, importlib.machinery as m, importlib.util as u\n"
                                        "sys.path.insert(0, os.path.dirname(sys.argv[1]))\n"  # as when it is run
                                        "l = m.SourceFileLoader('x', sys.argv[1]); mod = u.module_from_spec(u.spec_from_loader('x', l))\n"
                                        "sys.modules['x'] = mod; l.exec_module(mod); print('fleet_state_guard' in sys.modules)", path],
                                       capture_output=True, text=True, timeout=60)
                    self.assertEqual(p.stdout.strip().splitlines()[-1:], ["True"], helper + p.stderr)

    def test_every_guarded_file_loads_on_its_own(self):
        """A file loaded by its path, or run with python -I, has no lib/ on sys.path and still finds the guard."""
        files = [rel for rel in tracked("lib") if rel.endswith(".py")
                 and re.search(r"^ *import fleet_state_guard", open(os.path.join(ROOT, rel), encoding="utf-8").read(), re.M)]
        self.assertGreater(len(files), 60)
        code = ("import sys, importlib.util as u\n"
                "s = u.spec_from_file_location('loaded_alone', sys.argv[1]); m = u.module_from_spec(s)\n"
                "sys.modules['loaded_alone'] = m; s.loader.exec_module(m)")
        with tempfile.TemporaryDirectory() as d, concurrent.futures.ThreadPoolExecutor(4) as pool:
            env = {"PATH": os.environ["PATH"], "HOME": d, "FLEET_STATE": d}
            runs = pool.map(lambda rel: subprocess.run([sys.executable, "-I", "-B", "-c", code, os.path.join(ROOT, rel)], cwd=d,
                                                       env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60), files)
            bad = [rel for rel, r in zip(files, runs) if "fleet_state_guard" in r.stderr]
        self.assertEqual(bad, [], "put the sys.path line above the import, as in lib/fleet_names.py")

    def test_every_shell_file_that_picks_the_folder_asks(self):
        missing = []
        for rel in tracked("bin", "lib", "install", "skills", "hooks"):
            path = os.path.join(ROOT, rel)
            if os.path.islink(path) or rel.endswith((".py", ".md", ".html", ".json")):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                body = f.read()
            if not re.match(r"#!.*\b(ba|z)?sh\b|# shellcheck", body) and not rel.endswith(".sh"):
                continue
            code = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
            if SHELL_PICK.search(code) and rel not in SHELL_OK and not re.search(r"fleet_state_(guard|may|adopt)|fc_adopt_state|import fleet_state_guard", code):
                missing.append(rel)
        self.assertEqual(missing, [], "ask fleet_state_guard ROOT STATE before the first use")

    def test_every_installer_asks(self):
        for path in glob.glob(os.path.join(ROOT, "install", "*.sh")):
            with open(path) as f:
                body = f.read()
            if "fc_link_bins\n" in body and "fc_link_bins()" not in body:
                self.assertLess(body.index("fc_adopt_state"), body.index("fc_link_bins\n"), path)


if __name__ == "__main__":
    unittest.main(verbosity=1)
