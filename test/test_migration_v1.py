#!/usr/bin/env python3
"""Isolated release-update and crash recovery fixtures for the 1.0 migration.

This release refuses to move a 0.x fleet (#645). A tree that plays the release that moved it plans that move with the
fixture units of test/migration_fixture_units.py; a tree that plays a later release keeps the refusal on.
"""
import ast

from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "test"))  # test/run_all.py runs this file without its directory on the path
from own_tmux import kill_own_tmux  # noqa: E402
from migration_desks_base import end_all  # noqa: E402
sys.path.insert(0, str(ROOT / "lib"))
import migration_fixture_units  # noqa: E402

HOOK = ROOT / "lib/fleet_update_migration.py"
BURN = '''deska_burn_pane = "on"  # issue #644: the burn pane in ROUTE's deskA spot, ROUTE in window hidden-route\n'''
TREE = ("bin", "bootstrap.sh", "install", "lib", "roles", "rules")


def write_json(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc) + "\n", encoding="utf-8")


def copy_tree(target):
    for name in TREE:
        if (ROOT / name).is_file():
            target.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, target / name)
            continue
        shutil.rmtree(target / name, ignore_errors=True)
        shutil.copytree(ROOT / name, target / name, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))


def without_desks(hook, first=True):
    """These desks are only a `sleep` in a pane, which can't be restarted, so the desk modules are left out. FIRST: the
    tree moves a 0.x fleet, with the fixture units in front."""
    source = Path(hook).read_text()
    entries = ast.literal_eval(re.search(r"(?ms)^UNIT_MODULES = (\(.*?\))$", source).group(1))
    kept = tuple(name for name in entries if not name.startswith("fleet_migration_desks"))
    assert len(entries) - len(kept) in (0, 1), entries  # 0: a hook that hook_tree() wrote
    if first:
        kept = (migration_fixture_units.NAME, *kept)
        source, count = re.subn(r"(?m)^FIRST_MOVE = False$", "FIRST_MOVE = True", source)
        assert count == 1
    return migration_fixture_units.with_modules(source, kept)


def snapshot(root):
    return {p.relative_to(root): (p.read_bytes(), p.stat().st_mode & 0o777)
            for p in root.rglob("*") if p.is_file()}


class Migration(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-v1-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        # After stop_tmux, before the scratch goes: the layout watcher (`desks layout enable` starts it through tmux
        # run-shell) outlives kill-server and writes state/desk-layout.lock once more while rmtree empties state/.
        self.addCleanup(end_all, self.tmp)
        self.state = self.tmp / "state"
        self.config = self.tmp / "config"
        self.home = self.tmp / "home"
        self.home.mkdir()
        python_bin = self.tmp / "python-bin"
        python_bin.mkdir()
        (python_bin / "python3").symlink_to(Path(sys.executable).resolve())
        self.socket = "v1-fixture-" + uuid.uuid4().hex[:12]
        self.tmux = ["tmux", "-L", self.socket]
        self.env = {
            "HOME": str(self.home), "PATH": f"{python_bin}:{os.environ['PATH']}",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "FLEET_CONFIG_DIR": str(self.config), "FLEET_STATE": str(self.state),
            "FLEET_PREFIX": str(self.tmp / "prefix"), "FLEET_RULES_SCOPE": "lanes",
            "FLEET_TMUX_SOCKET": self.socket, "FLEET_TMUX_SESSION": "fixture",
            "TMUX_TMPDIR": "/tmp",
            "FLEET_UPDATE_TIMEOUT": "30", "PYTHONDONTWRITEBYTECODE": "1",
            # #644: an applied update writes roles.toml deska_burn_pane = "on", so the layout starts a burn pane. A stub
            # that stays up, so ROUTE really moves out (the real `fleet burn-pane --watch 30` would read this box).
            "FLEET_BURN_PANE_COMMAND": "sleep 600",
        }
        self.work = self.state / "migration-1.0"

    def command(self, *args, code=0):
        result = subprocess.run(list(map(str, args)), env=self.env, cwd=self.tmp, stdin=subprocess.DEVNULL,
                                text=True, capture_output=True, timeout=45)
        if code is not None:
            self.assertEqual(result.returncode, code, f"{args}\n{result.stdout}{result.stderr}")
        return result

    def run_hook(self, root, *mode, code=0, install=None):
        return self.command(sys.executable, "-B", root / "lib/fleet_update_migration.py",
                            "--from", "legacy", "--to", "v0.1.0", "--install-root", install or root,
                            *mode, code=code)

    def hook_tree(self, version="1.0.0", patch="", first=True):
        """FIRST: a release that moves a 0.x fleet. Without it, a later release, which refuses that move (#645)."""
        root = self.tmp / version
        copy_tree(root)
        (root / "VERSION").write_text(version + "\n")
        shutil.copy(ROOT / "test/migration_fixture_units.py", root / "lib")
        source = without_desks(HOOK, first).replace('if __name__ == "__main__":', patch + '\nif __name__ == "__main__":')
        (root / "lib/fleet_update_migration.py").write_text(source)
        return root

    def stop_tmux(self):
        # The socket is in the fixture's directory, which need not be the caller's.
        with mock.patch.dict(os.environ, {"TMUX_TMPDIR": self.env["TMUX_TMPDIR"]}):
            kill_own_tmux(self.socket)

    def start_tmux(self, clis):
        if shutil.which("tmux") is None:
            self.skipTest("tmux is required for the isolated pane fixture")
        self.addCleanup(self.stop_tmux)
        roles = {}
        for index, (name, cli) in enumerate(clis):
            stub = self.tmp / f"stub-{cli}"
            if not stub.exists():  # a pane that is just starting would read a file being written again as empty, and exit
                stub.write_text("#!/bin/sh\nexec sleep 600\n")
            stub.chmod(0o700)
            launch = self.state / "launch" / f"{name}.sh"  # as the launcher starts a lane, or the pane isn't the lane's
            launch.parent.mkdir(parents=True, exist_ok=True)
            launch.write_text(f"exec {shlex.quote(str(stub))}\n")
            action = ["-f", "/dev/null", "new-session", "-d", "-s", "fixture"] if index == 0 else [
                "new-window", "-d", "-t", "fixture:"]
            info = self.command(*self.tmux, *action, "-P", "-F", "#{pane_id} #{pane_pid}",
                                "-n", name, f"bash {shlex.quote(str(launch))}").stdout.split()
            roles[name] = {"role": "worker" if name.startswith("worker-") else name.lower(),
                           "cli": cli, "pane": info[0], "pid": int(info[1]), "session_id": f"session-{index}"}
        write_json(self.state / "roster.json", roles)
        return roles

    def state_fixture(self):
        write_json(self.state / "watch.json", {"prSweep": {"everyMin": 15}})
        write_json(self.state / "watch/pr-sweep.json", {"sent": {"org/project#1": "kept"}})
        write_json(self.state / "pr-loops.json", {"version": 1, "loops": {
            "org/project#1": {"lane": "worker-owned", "call": "Q1", "ackedChecks": {"check": "seen"}}}})
        write_json(self.state / "decisions.json", {"next": 2})
        (self.state / "goals").mkdir()
        write_json(self.state / "goals/worker-owned.json", {"goal": "keep running"})

    def test_version_noop_and_fresh(self):
        for v in ("0.73.1", "1.0.0"):
            root = self.hook_tree(v)
            for mode in ((), ("--check",), ("--dry-run",)):
                self.assertEqual(self.run_hook(root, *mode).stdout, "")
                self.assertFalse(self.state.exists())
        self.state_fixture()
        baseline = snapshot(self.state)
        for mode in ((), ("--check",), ("--dry-run",), ("--rollback",)):
            self.assertEqual(self.run_hook(self.tmp / "0.73.1", *mode).stdout, "")
        self.assertEqual(snapshot(self.state), baseline)
        check = self.run_hook(self.tmp / "1.0.0", "--check")
        self.assertEqual(check.stdout, "migration pending: run fleet update\n")
        self.assertEqual(snapshot(self.state), baseline)

    def test_staged_preview_matches_fresh_install(self):
        candidate = self.hook_tree()
        install = self.hook_tree("0.73.1")
        self.assertEqual(self.run_hook(candidate, "--dry-run", install=install).stdout, "")
        self.assertFalse(self.state.exists())
        self.state_fixture()
        before = snapshot(self.state)
        plan = self.run_hook(candidate, "--dry-run", install=install)
        self.assertIn("save a private backup", plan.stdout)
        self.assertEqual(snapshot(self.state), before)

    def inbox_toml(self, *names, list_cmd=()):
        """inbox.toml with these sources (none: no file); a name in list_cmd is accepted per conversation."""
        path = self.config / "inbox.toml"
        if not names:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f'[sources.{n}]\ncmd = ["true"]\nkind = "mail"\n' +
                                ('list_cmd = ["true"]\n' if n in list_cmd else "") + "\n" for n in names))

    def inbox_accepted(self, root):
        """INBOX's accepted list as the poll reads it (`fleet inbox sources accepted --json`)."""
        return json.loads(self.command(root / "bin/fleet", "inbox", "sources", "accepted", "--json").stdout)

    def test_fleet_moved_before_the_inbox_step_accepts_nothing_it_cannot_date(self):
        """A fleet that moved on rc.1 to rc.4 gets the step on its next update. A source in inbox.toml then may have
        been added after its move, so none is accepted: the poll asks the human about each."""
        old = self.hook_tree().rename(self.tmp / "rc4")  # rc.4's list of entries: without the inbox step
        source = (old / "lib/fleet_update_migration.py").read_text()
        source, count = re.subn(r'"fleet_migration_settings:inbox_units",\s*', "", source)
        self.assertEqual(count, 1)
        (old / "lib/fleet_update_migration.py").write_text(source)
        self.state_fixture()
        self.inbox_toml("mail-a")
        self.run_hook(old)
        self.assertFalse((self.state / "inbox-poll").exists())
        self.inbox_toml("mail-a", "mail-later")
        candidate = self.hook_tree(first=False)
        self.assertIn("none yet, the next poll asks about each", self.run_hook(candidate, "--dry-run").stdout)
        self.run_hook(candidate)
        self.assertEqual(self.inbox_accepted(candidate)["sources"], {})
        journal = json.loads((self.work / "backup.json").read_text())
        self.assertEqual(journal["entries"][-1], "fleet_migration_settings:inbox_units")
        self.command(candidate / "bin/fleet", "inbox", "sources", "accept", "mail-a")
        self.assertEqual(sorted(self.inbox_accepted(candidate)["sources"]), ["mail-a"])

    def test_fleet_already_on_1_0_takes_the_retired_desks_out_of_roles_toml(self):
        """Issue #620: a box that moved on 1.0.0 kept WATCH, LEARN, BROWSE and LISTEN in its roles.toml desks line. Its
        next update takes them out, puts INBOX in for WATCH and LISTEN, says so, keeps the earlier file, and a rerun
        changes nothing."""
        old = self.hook_tree().rename(self.tmp / "v1.0.0")  # 1.0.0's list of entries: without the roles step
        source = (old / "lib/fleet_update_migration.py").read_text()
        source, count = re.subn(r'"fleet_migration_settings:(roles|burn)_units",\s*', "", source)
        self.assertEqual(count, 2)
        (old / "lib/fleet_update_migration.py").write_text(source)
        self.state_fixture()
        text = '# mine\ndesks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN"]  # 0.x\n\n[cli]\ndesks = "claude"\n'
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "roles.toml").write_text(text)
        self.run_hook(old)
        self.assertEqual((self.config / "roles.toml").read_text(), text)  # 1.0.0 left it as it was
        candidate = self.hook_tree(first=False)
        self.assertIn("take WATCH, LEARN, BROWSE, LISTEN out of roles.toml's desks line, INBOX in their place",
                      self.run_hook(candidate, "--dry-run").stdout)
        self.assertEqual((self.config / "roles.toml").read_text(), text)  # a preview writes nothing
        out = self.run_hook(candidate).stdout
        self.assertIn("migration: roles.toml desks: took out WATCH, LEARN, BROWSE, LISTEN, retired in 1.0; INBOX takes "
                      "the place of WATCH and LISTEN", out)
        desks = '# mine\ndesks = ["ROUTE", "DECIDE", "AUTH", "INBOX"]  # 0.x\n\n'
        self.assertEqual((self.config / "roles.toml").read_text(), desks + BURN + '[cli]\ndesks = "claude"\n')
        self.assertEqual((self.work / "units/roles-desks/roles.toml").read_text(), text)
        self.assertEqual((self.work / "units/roles-burn-pane/roles.toml").read_text(), desks + '[cli]\ndesks = "claude"\n')
        self.assertEqual(json.loads((self.work / "backup.json").read_text())["entries"][-2:],
                         ["fleet_migration_settings:roles_units", "fleet_migration_settings:burn_units"])
        after = (self.config / "roles.toml").read_bytes()
        self.assertNotIn("roles.toml desks", self.run_hook(candidate).stdout)
        self.assertEqual((self.config / "roles.toml").read_bytes(), after)

    def test_fleet_on_1_0_5_gets_the_deska_burn_pane_switch(self):
        """Issue #644: a box that moved before 1.0.6 gets roles.toml deska_burn_pane = "on" on its next update, among the
        top-level keys (before the first table), with the earlier file kept; the dry run names the step, a rerun
        changes nothing, and a rollback puts the earlier file back. With no roles.toml the step writes one with only
        that line, and a rollback takes it out again."""
        old = self.hook_tree().rename(self.tmp / "v1.0.5")  # 1.0.5's list of entries: without the burn pane step
        source = (old / "lib/fleet_update_migration.py").read_text()
        source, count = re.subn(r'"fleet_migration_settings:burn_units",\s*', "", source)
        self.assertEqual(count, 1)
        (old / "lib/fleet_update_migration.py").write_text(source)
        self.state_fixture()
        text = '# mine\ncost_tag = "x"\n[model]\ndefault = "sonnet"\n'
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / "roles.toml").write_text(text)
        self.run_hook(old)
        self.assertEqual((self.config / "roles.toml").read_text(), text)  # 1.0.5 left it as it was
        candidate = self.hook_tree()
        self.assertIn("put the burn pane in ROUTE's deskA spot", self.run_hook(candidate, "--dry-run").stdout)
        self.assertEqual((self.config / "roles.toml").read_text(), text)  # a preview writes nothing
        out = self.run_hook(candidate).stdout
        self.assertIn('migration: roles.toml: deska_burn_pane = "on", so the burn pane sits in ROUTE\'s deskA spot', out)
        after = '# mine\ncost_tag = "x"\n' + BURN + '[model]\ndefault = "sonnet"\n'
        self.assertEqual((self.config / "roles.toml").read_text(), after)
        self.assertEqual((self.work / "units/roles-burn-pane/roles.toml").read_text(), text)
        self.assertEqual(self.command(candidate / "bin/fleet", "roles", "get", "deska_burn_pane", "route").stdout, "on\n")
        self.assertNotIn("deska_burn_pane", self.run_hook(candidate).stdout)
        self.assertEqual((self.config / "roles.toml").read_text(), after)
        self.run_hook(candidate, "--rollback")
        self.assertEqual((self.config / "roles.toml").read_text(), text)

        (self.config / "roles.toml").unlink()
        self.run_hook(candidate)
        self.assertEqual((self.config / "roles.toml").read_text(), BURN)
        self.run_hook(candidate, "--rollback")
        self.assertFalse((self.config / "roles.toml").exists())

    def waiting_hook(self):
        self.state_fixture()
        return self.hook_tree(patch="""
real_atomic_file, real_put_image = atomic_file, put_image
def atomic_file(path, *rest):
    real_atomic_file(path, *rest)
    wait_at(path)
def put_image(path, image):
    real_put_image(path, image)
    wait_at(path)
def wait_at(path):
    roots = Roots()
    if path.name == "browser-jobs.json" and (roots.state / "pause").exists():
        # Whole or not there: write_text creates the file before it writes the pid, and a reader in that gap gets ''.
        (roots.state / "writer-pid.tmp").write_text(str(os.getpid()))
        os.replace(roots.state / "writer-pid.tmp", roots.state / "writer-pid")
        while (roots.state / "pause").exists():
            __import__("time").sleep(0.02)
""")

    def await_file(self, path, expected=None):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with suppress(FileNotFoundError):
                text = path.read_text()  # one read: the text checked is the text returned
                if expected is None or expected in text:
                    return text
            time.sleep(0.02)
        self.fail(f"timed out waiting for {path}")

    def hook_argv(self, root):
        return [sys.executable, "-B", str(root / "lib/fleet_update_migration.py"),
                "--from", "legacy", "--to", "v1.0.0", "--install-root", str(root)]

    def clean_child(self, child):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)

    def clean_writer(self, pid):
        process = self.command("ps", "-p", pid, "-o", "command=", code=None)
        if str(self.tmp) in process.stdout and "fleet_update_migration.py" in process.stdout:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def test_writer_has_lock_after_parent_loss_and_retries_after_kill(self):
        tree = self.waiting_hook()
        pause = self.state / "pause"
        pause.touch()
        result = subprocess.Popen(self.hook_argv(tree), env=self.env)
        self.addCleanup(self.clean_child, result)
        pid = int(self.await_file(self.state / "writer-pid"))
        self.addCleanup(self.clean_writer, pid)
        result.kill()
        result.wait(timeout=5)
        busy = self.run_hook(tree, code=1)
        self.assertIn("another migration is running", busy.stderr)
        self.assertIn("migration pending", self.run_hook(tree, "--check").stdout)
        self.clean_writer(pid)
        pause.unlink()
        deadline = time.monotonic() + 10
        while True:
            retry = self.run_hook(tree, code=None)
            if retry.returncode == 0:
                break
            self.assertIn("another migration is running", retry.stderr)
            self.assertLess(time.monotonic(), deadline)
        self.assertIn('"phase": "complete"', (self.work / "journal.json").read_text())
        self.assertEqual(json.loads((self.config / "browser-jobs.json").read_text()), {"enabled": True})

    def layout(self, option, *value):
        self.command(*self.tmux, "set-option", *([] if value else ["-u"]), "-t", "fixture", option, *value)

    def test_unreadable_tmux_answer_refuses(self):
        tree = self.hook_tree()
        self.state_fixture()
        state = snapshot(self.state)
        fake = self.tmp / "python-bin/tmux"
        for call in ("has-session", "show-options"):
            fake.write_text(f'#!/bin/sh\ncase "$*" in *{call}*) echo "protocol mismatch" >&2; exit 1 ;; esac\n')
            fake.chmod(0o700)
            result = self.run_hook(tree, code=1)
            self.assertIn("cannot verify the existing desk layout: protocol mismatch", result.stderr)
            self.assertEqual({k: v for k, v in snapshot(self.state).items() if k.name != "lock"}, state)
        fake.write_text("#!/bin/sh\nexit 0\n")
        self.run_hook(tree)

    def test_backup_journal_and_settings_are_private(self):
        tree = self.hook_tree()
        self.state_fixture()
        self.work.mkdir()
        self.work.chmod(0o755)  # mkdir's own mode is cut by the umask, 077 in run_all.py
        self.assertIn("must be a private directory", self.run_hook(tree, code=1).stderr)
        self.assertEqual(list(self.work.iterdir()), [])
        self.work.rmdir()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        self.work.symlink_to(elsewhere)
        self.assertIn("unsafe migration workspace", self.run_hook(tree, code=1).stderr)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.work.unlink()
        self.run_hook(tree)
        self.assertEqual(self.work.stat().st_mode & 0o777, 0o700)
        for path in (self.work / "backup.json", self.work / "journal.json", self.config / "browser-jobs.json",
                     self.state / "pr-poller/schedule.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)

    def killed_after_first_change(self):
        """A migration killed right after it wrote browser-jobs.json."""
        tree = self.waiting_hook()
        pause = self.state / "pause"
        pause.touch()
        front = subprocess.Popen(self.hook_argv(tree), env=self.env)
        self.addCleanup(self.clean_child, front)
        pid = int(self.await_file(self.state / "writer-pid"))
        self.clean_writer(pid)
        self.assertNotEqual(front.wait(timeout=5), 0)
        pause.unlink()
        self.assertTrue((self.config / "browser-jobs.json").exists())
        self.assertFalse((self.state / "pr-poller/schedule.json").exists())
        return tree

    def test_backup_comes_first_and_a_retry_keeps_it(self):
        tree = self.killed_after_first_change()
        backup = (self.work / "backup.json").read_bytes()
        self.assertIn("browser-jobs", [row["key"] for row in json.loads(backup)["units"]])
        self.run_hook(tree)
        self.assertEqual((self.work / "backup.json").read_bytes(), backup)
        self.assertIn('"phase": "complete"', (self.work / "journal.json").read_text())

    def test_retry_and_rollback_keep_a_user_edit(self):
        tree = self.killed_after_first_change()
        browser = self.config / "browser-jobs.json"
        browser.write_text('{"enabled": false}\n')
        for mode in (("--dry-run",), (), ("--rollback",)):
            self.run_hook(tree, *mode)
            self.assertEqual(browser.read_text(), '{"enabled": false}\n')
        self.assertFalse((self.state / "pr-poller/schedule.json").exists())

    def test_retry_checks_the_layout_again(self):
        tree = self.killed_after_first_change()
        self.start_tmux([("ROUTE", "claude")])
        journal = (self.work / "journal.json").read_bytes()
        self.layout("@fleet-desk-layout", "1")
        for mode in (("--dry-run",), ()):
            self.assertIn("adaptive desk layout is active", self.run_hook(tree, *mode, code=1).stderr)
        self.layout("@fleet-desk-layout")
        self.assertEqual((self.work / "journal.json").read_bytes(), journal)
        self.assertFalse((self.state / "pr-poller/schedule.json").exists())
        self.run_hook(tree)
        self.assertIn('"phase": "complete"', (self.work / "journal.json").read_text())

    def option(self):
        return self.command(*self.tmux, "show-options", "-qv", "-t", "fixture:", "@fleet-desk-layout").stdout.strip()

    def assert_burn_pane_in_route_spot(self, rows, windows):
        """#644: after an applied update, the burn pane sits in DECIDE's window (ROUTE's deskA spot) and ROUTE's own
        pane, the same process, in window hidden-route."""
        burn = self.command(*self.tmux, "show-options", "-qv", "-t", "fixture:", "@fleet-desk-burn-pane").stdout.strip()
        self.assertIn(burn, windows)
        self.assertEqual(windows[burn], windows[rows["DECIDE"]["pane"]])
        self.assertNotEqual(windows[rows["ROUTE"]["pane"]], windows[rows["DECIDE"]["pane"]])
        name = self.command(*self.tmux, "display-message", "-p", "-t", rows["ROUTE"]["pane"], "#{window_name}")
        self.assertEqual(name.stdout.strip(), "hidden-route")
        return burn

    def desk_windows(self):
        out = self.command(*self.tmux, "list-panes", "-a", "-F", "#{pane_id} #{window_id}").stdout.split()
        return dict(zip(out[::2], out[1::2]))

    def later_tree(self, tree):
        """The same tree a release later, with one more unit to apply on top of the finished 1.0 plan (#446)."""
        (tree / "lib/fleet_migration_later.py").write_text(
            "import fleet_update_migration as core\n\n\ndef second_units(ctx):\n"
            "    return [core.FileUnit.change(ctx, 'second', 'second', 'state', 'second.json', core.json_snapshot({}))]\n")
        hook = tree / "lib/fleet_update_migration.py"
        hook.write_text(hook.read_text().replace('if __name__ == "__main__":',
                                                 'UNIT_MODULES = (*UNIT_MODULES, "fleet_migration_later:second_units")\n'
                                                 'if __name__ == "__main__":'))
        return tree

    def test_layout_turns_on_after_every_migration(self):
        tree = self.hook_tree()
        self.state_fixture()
        rows = self.start_tmux([("ROUTE", "claude"), ("DECIDE", "claude"), ("worker-owned", "claude")])
        pids = self.command(*self.tmux, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}").stdout
        self.layout("@fleet-desk-layout", "0")  # what the 1.0 move asks for first: it turns it on in any case
        result = self.run_hook(tree)
        self.assertIn("migration: adaptive desk layout on", result.stdout, result.stderr)
        self.assertEqual(self.option(), "1")
        # #647: the update put backtick on the live fixture server as its second prefix, with its literal binding
        self.assertIn("migration: OK tmux prefix2 backtick on the fleet server", result.stdout, result.stderr)
        self.assertEqual(self.command(*self.tmux, "show-options", "-gv", "prefix2").stdout.strip(), "`")
        self.assertEqual(" ".join(self.command(*self.tmux, "list-keys", "-T", "prefix", "`").stdout.split()),
                         "bind-key -T prefix ` send-prefix -2")
        windows = self.desk_windows()
        self.assert_burn_pane_in_route_spot(rows, windows)
        self.assertNotEqual(windows[rows["ROUTE"]["pane"]], windows[rows["worker-owned"]["pane"]])
        self.assertEqual(self.command(*self.tmux, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}").stdout
                         .split().__len__(), pids.split().__len__() + 2)  # one more pane (pane id, pid): the burn pane
        for pane in pids.split()[::2]:
            self.assertIn(pane, windows)  # moved, never restarted
        # Again with nothing to do: the same answer, the same panes.
        again = self.run_hook(tree)
        self.assertIn("migration: adaptive desk layout on", again.stdout)
        self.assertEqual((self.option(), self.desk_windows()), ("1", windows))
        # A later release adds a unit on top of the finished plan: the layout may stay on, and does.
        later = self.later_tree(tree)
        result = self.run_hook(later)
        self.assertNotIn("adaptive desk layout is active", result.stderr)
        self.assertTrue((self.state / "second.json").exists())
        self.assertIn("migration: adaptive desk layout on", result.stdout)
        self.assertEqual((self.option(), self.desk_windows()), ("1", windows))

    def test_every_update_applies_prefix2_again(self):
        """#684: a finished migration's prefix2 unit never runs again, so the end of every applied update applies
        roles.toml tmux_prefix2 itself: a server that lost it (restarted, or a release with a prefix2 fix) gets it."""
        tree = self.hook_tree()
        self.state_fixture()
        self.start_tmux([("ROUTE", "claude"), ("DECIDE", "claude")])
        self.run_hook(tree)
        self.assertEqual(self.command(*self.tmux, "show-options", "-gv", "prefix2").stdout.strip(), "`")
        for args in (("set-option", "-gu", "prefix2"), ("set-option", "-gu", "@fleet-prefix2"),
                     ("unbind-key", "-T", "prefix", "`")):
            self.command(*self.tmux, *args)
        self.assertEqual(self.command(*self.tmux, "show-options", "-gv", "prefix2").stdout.strip(), "None")
        again = self.run_hook(tree)  # nothing pending: only the steps at the end
        self.assertIn("migration: OK tmux prefix2 backtick on the fleet server", again.stdout, again.stderr)
        self.assertEqual(self.command(*self.tmux, "show-options", "-gv", "prefix2").stdout.strip(), "`")
        self.assertEqual(" ".join(self.command(*self.tmux, "list-keys", "-T", "prefix", "`").stdout.split()),
                         "bind-key -T prefix ` send-prefix -2")

    def test_every_update_blocks_ctrl_z(self):
        """#796: the end of every applied update applies roles.toml tmux_ctrl_z (default block) to the live fleet
        server: a plain Ctrl+Z shows a message, prefix + Ctrl+Z sends one; a server that lost it gets it again."""
        tree = self.hook_tree()
        self.state_fixture()
        self.start_tmux([("ROUTE", "claude"), ("DECIDE", "claude")])

        def keys(table):  # the whole listing: tmux 3.7c prints nothing for `list-keys -T root C-z` (#809)
            got = self.command(*self.tmux, "list-keys", code=None)
            for raw in got.stdout.splitlines():
                w = raw.split()
                if w[:1] == ["bind-key"] and "-T" in w and w[w.index("-T") + 1:w.index("-T") + 3] == [table, "C-z"]:
                    return " ".join(w)
            return ""
        self.assertEqual(keys("root"), "")  # a fresh server lets Ctrl+Z through to the pane
        result = self.run_hook(tree)
        self.assertIn("migration: OK tmux Ctrl+Z block on the fleet server", result.stdout, result.stderr)
        self.assertIn("Ctrl+Z is off (prefix + Ctrl+Z sends it)", keys("root"))
        self.assertEqual(keys("prefix"), "bind-key -T prefix C-z send-keys C-z")
        self.command(*self.tmux, "unbind-key", "-T", "root", "C-z")
        again = self.run_hook(tree)  # nothing pending: only the steps at the end
        self.assertIn("migration: OK tmux Ctrl+Z block on the fleet server", again.stdout, again.stderr)
        self.assertIn("Ctrl+Z is off (prefix + Ctrl+Z sends it)", keys("root"))

    def test_a_later_update_keeps_a_disable(self):
        tree = self.hook_tree()
        self.state_fixture()
        self.start_tmux([("ROUTE", "claude"), ("DECIDE", "claude")])
        self.run_hook(tree)
        self.assertEqual(self.option(), "1")
        self.command(tree / "bin/fleet", "desks", "layout", "disable")
        self.assertEqual(self.option(), "0")
        for hook in (tree, self.later_tree(tree)):  # nothing to do, then a later unit
            result = self.run_hook(hook)
            self.assertIn("adaptive desk layout left off", result.stdout)
            self.assertEqual(self.option(), "0")
        self.assertTrue((self.state / "second.json").exists())

    def test_layout_failure_only_warns(self):
        tree = self.hook_tree()
        self.state_fixture()
        self.start_tmux([("ROUTE", "claude")])
        desks = tree / "bin/fleet-desks"
        real = desks.read_text()
        desks.write_text('#!/bin/sh\n[ "$1 $2" = "layout enable" ] && { echo "FAIL fixture layout" >&2; exit 3; }\n'
                         + real.split("\n", 1)[1])
        self.layout("@fleet-desk-layout", "0")  # what the 1.0 move asks for first
        result = self.run_hook(tree)  # exit 0: the update is done
        self.assertIn("WARN migration: the adaptive desk layout is not on (FAIL fixture layout)", result.stderr)
        self.assertIn('"phase": "complete"', (self.work / "journal.json").read_text())
        self.assertEqual(self.option(), "0")
        desks.write_text(real)
        # the next update tries again: the 0 is still the move's, not the human's
        self.assertIn("migration: adaptive desk layout on", self.run_hook(tree).stdout)
        self.assertEqual(self.option(), "1")
        self.assertFalse((self.work / "layout-pending").exists())

    def test_layout_leaves_a_session_it_does_not_own(self):
        """Same socket and session name, but the desks run from another state's launch scripts: not this fleet's."""
        tree = self.hook_tree()
        own = self.state
        self.state = self.tmp / "other-fleet"
        try:
            rows = self.start_tmux([("ROUTE", "claude"), ("DECIDE", "claude")])
        finally:
            self.state = own
        write_json(own / "roster.json", rows)
        self.state_fixture()
        before = (self.option(), self.desk_windows())
        result = self.run_hook(tree)
        self.assertIn("migration: finished", result.stdout)
        said = [line for line in (result.stdout + result.stderr).splitlines() if "adaptive desk layout" in line]
        self.assertEqual(len(said), 1, said)
        self.assertIn("adaptive desk layout not turned on: no live ROUTE of this fleet", said[0])
        self.assertEqual((self.option(), self.desk_windows()), before)
        self.assertNotEqual(self.desk_windows()[rows["ROUTE"]["pane"]], self.desk_windows()[rows["DECIDE"]["pane"]])

    def test_layout_turns_on_from_inside_tmux(self):
        tree = self.hook_tree()
        self.state_fixture()
        rows = self.start_tmux([("ROUTE", "claude"), ("DECIDE", "claude")])
        socket, pid = self.command(*self.tmux, "display-message", "-p", "-t", rows["ROUTE"]["pane"],
                                   "#{socket_path} #{pid}").stdout.split()
        self.env.update(TMUX=f"{socket},{pid},0", TMUX_PANE=rows["ROUTE"]["pane"], FLEET_ROLE="route",
                        FLEET_NAME="ROUTE")  # an update typed in the ROUTE pane
        result = self.run_hook(tree)
        self.assertIn("migration: adaptive desk layout on", result.stdout, result.stderr)
        self.assertEqual(self.option(), "1")
        windows = self.desk_windows()
        self.assert_burn_pane_in_route_spot(rows, windows)

    def test_rollback_after_a_partial_apply(self):
        tree = self.killed_after_first_change()
        self.run_hook(tree, "--rollback")
        self.assertFalse((self.config / "browser-jobs.json").exists())
        self.assertFalse((self.state / "pr-poller/schedule.json").exists())
        self.assertIn('"phase": "rolled-back"', (self.work / "journal.json").read_text())

    def test_rollback_finds_a_conflict_before_it_changes_anything(self):
        tree = self.hook_tree()
        self.state_fixture()
        self.run_hook(tree)
        # the first unit's file, which a rollback undoes last: every other unit would be undone before it got there
        (self.config / "browser-jobs.json").write_text("{")
        before = snapshot(self.state), snapshot(self.config)
        self.assertIn(f"invalid JSON object in {self.config / 'browser-jobs.json'}",
                      self.run_hook(tree, "--rollback", code=1).stderr)
        self.assertEqual((snapshot(self.state), snapshot(self.config)), before)

    def test_rollback_retries_after_writer_kill(self):
        tree = self.waiting_hook()
        self.run_hook(tree)
        pause = self.state / "pause"
        pause.touch()
        result = subprocess.Popen([*self.hook_argv(tree), "--rollback"], env=self.env)
        self.addCleanup(self.clean_child, result)
        pid = int(self.await_file(self.state / "writer-pid"))
        self.addCleanup(self.clean_writer, pid)
        self.assertFalse((self.config / "browser-jobs.json").exists())
        self.clean_writer(pid)
        self.assertNotEqual(result.wait(timeout=5), 0)
        pause.unlink()
        refusal = self.run_hook(tree, code=1).stderr
        self.assertIn("the rollback is not finished", refusal)
        command = refusal.split("run it again first: ")[1].splitlines()[0]
        self.command("sh", "-c", command)
        self.assertIn('"phase": "rolled-back"', (self.work / "journal.json").read_text())
        self.assertFalse((self.state / "pr-poller/schedule.json").exists())

    def test_term_releases_lock_and_retry_finishes(self):
        tree = self.waiting_hook()
        pause = self.state / "pause"
        pause.touch()
        result = subprocess.Popen(self.hook_argv(tree), env=self.env)
        self.addCleanup(self.clean_child, result)
        self.await_file(self.state / "writer-pid")
        result.terminate()
        self.assertEqual(result.wait(timeout=5), 143)
        pause.unlink()
        self.assertIn("migration pending", self.run_hook(tree, "--check").stdout)
        self.run_hook(tree)
        self.assertIn('"phase": "complete"', (self.work / "journal.json").read_text())


    def test_reader_of_the_output_is_gone(self):
        tree = self.waiting_hook()
        pause = self.state / "pause"
        pause.touch()
        front = subprocess.Popen(self.hook_argv(tree), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(self.clean_child, front)
        self.await_file(self.state / "writer-pid")
        front.stdout.close()
        pause.unlink()
        self.assertEqual(front.wait(timeout=15), 0)
        self.assertIn('"phase": "complete"', (self.work / "journal.json").read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
