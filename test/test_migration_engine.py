#!/usr/bin/env python3
"""The 1.0 migration's journal and settings, in this process. A stop at every single write has to be recoverable."""

import fcntl
import importlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import pty
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.dont_write_bytecode = True
import fleet_browser_job  # noqa: E402
import fleet_call_probes  # noqa: E402
import fleet_desk_tabs  # noqa: E402
import fleet_inbox  # noqa: E402
import fleet_live_nudge  # noqa: E402
import fleet_migration_install  # noqa: E402
import fleet_migration_panes  # noqa: E402
import fleet_migration_settings as settings  # noqa: E402
import fleet_pr_lanes  # noqa: E402
import fleet_update_migration as core  # noqa: E402
LAYOUT_ON, LAYOUT_OFF = core.layout_on, core.layout_off  # Case stubs them; LayoutGuard runs the real ones
sys.path.insert(0, str(ROOT / "test"))
from own_tmux import kill_own_tmux  # noqa: E402
WAY_BACK = core.way_back  # Case replaces it


class Killed(BaseException):
    pass


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class Case(unittest.TestCase):
    modules = ("fleet_migration_settings",)

    def setUp(self):
        self.fresh()
        patches = [mock.patch.object(core, "UNIT_MODULES", self.modules),
                   mock.patch.object(core, "pending_line", lambda root: core.PENDING),  # this checkout may have a tag
                   mock.patch.object(core, "validate_environment", lambda ctx, moved: None),
                   mock.patch.object(core, "layout_on", lambda ctx, moved: None),  # test_migration_v1.py runs it
                   mock.patch.object(core, "layout_off", lambda ctx: None),
                   mock.patch.object(core, "way_back", lambda *args, **kw: [])]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def fresh(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-engine-")
        self.addCleanup(scratch.cleanup)
        tmp = Path(scratch.name).resolve()
        self.state, self.config = tmp / "state", tmp / "config"
        self.state.mkdir()
        self.config.mkdir()
        sockets = tempfile.TemporaryDirectory(prefix="fe-", dir="/tmp")  # short: a socket path has ~104 bytes
        self.addCleanup(sockets.cleanup)
        self.tmux_dir = sockets.name  # the default socket is the test's own, never the fleet's (#446)
        env = mock.patch.dict(os.environ, {"HOME": str(tmp), "PATH": os.environ["PATH"], "FLEET_STATE": str(self.state),
                                           "FLEET_CONFIG_DIR": str(self.config), "TMUX_TMPDIR": sockets.name},
                              clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.put("state/roster.json", {"ROUTE": {}, "LISTEN": {}, "INBOX": {}})

    def path(self, name):
        path = self.state.parent / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def put(self, name, value):
        self.path(name).write_text(value if isinstance(value, str) else json.dumps(value, indent=2) + "\n")

    def get(self, name):
        return json.loads(self.path(name).read_text())

    def run_it(self, source="v0.74.0", **mode):
        args = SimpleNamespace(**{"source": source, "to": "v1.0.0", "install_root": ROOT, "check": False,
                                  "dry_run": False, "rollback": False, **mode})
        out = io.StringIO()
        with redirect_stdout(out):
            core.operate(core.Roots(), args)
        return out.getvalue()

    def files(self):
        """Everything but the migration's own directory, the lock file and the parent directories."""
        return {k: v for k, v in {**snapshot(self.config), **snapshot(self.state)}.items()
                if not k.startswith("migration-1.0/") and not k.endswith(".lock")}

    def phase(self):
        return self.get("state/migration-1.0/journal.json")["phase"]

    def fixture_module(self, name, **functions):
        module = ModuleType(name)
        vars(module).update(functions)
        patch = mock.patch.dict(sys.modules, {name: module})
        patch.start()
        self.addCleanup(patch.stop)
        return module


class LayoutGuard(Case):
    """#446: the layout step at the end of an update writes to tmux. It must reach only this fleet's own session."""

    def test_layout_talks_only_to_its_own_fleet(self):
        if shutil.which("tmux") is None:
            self.skipTest("tmux is required")
        # A session named like the fleet's, on the test's own default socket, whose ROUTE runs from another state.
        other = self.state.parent / "other" / "launch"
        other.mkdir(parents=True)
        (other / "ROUTE.sh").write_text("exec sleep 600\n")
        self.addCleanup(kill_own_tmux, "default")
        subprocess.run(["tmux", "-f", "/dev/null", "new-session", "-d", "-s", "fleet", f"bash {other / 'ROUTE.sh'}"],
                       check=True, timeout=10)
        pane = subprocess.run(["tmux", "display-message", "-p", "-t", "fleet", "#{pane_id}"], check=True, text=True,
                              capture_output=True, timeout=10).stdout.strip()
        (self.state / "roster.json").write_text(json.dumps({"ROUTE": {"pane": pane, "role": "route", "cli": "claude"}}))
        ctx = core.Ctx(core.Roots(), ROOT, "apply")
        socket = ctx.tmux("display-message", "-p", "-t", "fleet", "#{socket_path}")
        self.assertTrue(socket.startswith(os.path.realpath(self.tmux_dir)) or socket.startswith(self.tmux_dir),
                        f"the test's tmux answers from {socket}, not its own {self.tmux_dir}")
        calls, run = [], ctx.run

        def record(argv, timeout, fds=()):
            calls.append([str(arg) for arg in argv])
            return run(argv, timeout, fds)
        reads = {"has-session", "list-panes", "show-options", "display-message"}
        with mock.patch.object(ctx, "run", record), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            LAYOUT_ON(ctx, True)
            LAYOUT_OFF(ctx)  # the rollback's step
        self.assertTrue(calls, "layout_on asked tmux nothing")
        for argv in calls:
            self.assertEqual(argv[0], "tmux", f"layout_on ran {argv} for a session that is not this fleet's")
            self.assertIn(next(arg for arg in argv[1:] if not arg.startswith("-")), reads, argv)
        self.assertEqual((out.getvalue().split(":")[:2], err.getvalue()),
                         (["migration", " adaptive desk layout not turned on"], ""), out.getvalue())
        self.assertEqual(subprocess.run(["tmux", "show-options", "-qv", "-t", "fleet:", "@fleet-desk-layout"], text=True,
                                        capture_output=True, timeout=10).stdout.strip(), "")


    def own_session(self, value=None):
        """This fleet's session on the test's own socket: ROUTE runs from this state's launch script."""
        if shutil.which("tmux") is None:
            self.skipTest("tmux is required")
        launch = self.state / "launch"
        launch.mkdir(exist_ok=True)
        (launch / "ROUTE.sh").write_text("exec sleep 600\n")
        (self.state / "migration-1.0").mkdir(exist_ok=True)
        self.addCleanup(kill_own_tmux, "default")
        subprocess.run(["tmux", "-f", "/dev/null", "new-session", "-d", "-s", "fleet", f"bash {launch / 'ROUTE.sh'}"],
                       check=True, timeout=10)
        if value is not None:
            subprocess.run(["tmux", "set-option", "-t", "fleet:", "@fleet-desk-layout", value], check=True, timeout=10)
        return core.Ctx(core.Roots(), ROOT, "apply")

    def layout(self, ctx, first, answer):
        """Run the real layout step with `fleet desks layout enable` answered by ANSWER (a result or an exception)."""
        asked = []

        def fleet(*argv, timeout):
            asked.append(argv)
            if isinstance(answer, BaseException):
                raise answer
            return answer
        with mock.patch.object(ctx, "fleet", fleet), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            LAYOUT_ON(ctx, first)
        return asked, out.getvalue() + err.getvalue()

    def test_a_disable_or_a_cut_off_disable_stays_off_on_a_later_update(self):
        for value in ("0", "disabling"):
            with self.subTest(value=value):
                ctx = self.own_session(value)
                asked, said = self.layout(ctx, False, (0, "", ""))
                self.assertEqual(asked, [])
                self.assertIn("adaptive desk layout left off", said)
                asked, said = self.layout(ctx, True, (0, "", ""))  # the 1.0 move turns it on regardless
                self.assertEqual(asked, [("desks", "layout", "enable")])
                self.assertIn("adaptive desk layout on", said)
                kill_own_tmux("default")

    def test_a_first_move_that_did_not_turn_it_on_is_tried_again(self):
        ctx = self.own_session("0")
        pending = self.state / "migration-1.0" / core.LAYOUT_PENDING
        _, said = self.layout(ctx, True, (3, "", "FAIL desk layout: no room"))
        self.assertIn("WARN migration: the adaptive desk layout is not on (FAIL desk layout: no room)", said)
        self.assertTrue(pending.exists())
        asked, said = self.layout(ctx, False, (0, "", ""))  # the next update, with the option still the move's 0
        self.assertEqual((asked, pending.exists()), ([("desks", "layout", "enable")], False))
        self.assertIn("adaptive desk layout on", said)
        asked, said = self.layout(ctx, False, (0, "", ""))  # once it worked, a 0 is the human's again
        self.assertEqual(asked, [])
        self.assertIn("left off", said)

    def test_a_rollback_turns_the_layout_off_again(self):
        ctx = self.own_session("1")
        asked = []

        def fleet(*argv, timeout):
            asked.append(argv)
            return answers.pop(0)
        answers = [(0, "", ""), (3, "", "FAIL no lock")]
        with mock.patch.object(ctx, "fleet", fleet), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            LAYOUT_OFF(ctx)
            LAYOUT_OFF(ctx)  # the option is still 1 here, the fake did not turn it off: this one fails
            subprocess.run(["tmux", "set-option", "-t", "fleet:", "@fleet-desk-layout", "0"], check=True, timeout=10)
            LAYOUT_OFF(ctx)  # off already: nothing to do
        self.assertEqual(asked, [("desks", "layout", "disable")] * 2)
        self.assertIn("migration: adaptive desk layout off again", out.getvalue())
        self.assertIn("WARN migration: the adaptive desk layout is still on (FAIL no lock); the rollback is done",
                      err.getvalue())

    def test_a_queued_restart_again_needs_no_layout_off(self):
        def unit(kind):
            return type(kind, (), {"__module__": "fleet_migration_desks", "key": kind, "label": kind, "plan": None})()
        done = SimpleNamespace(settled=5, phase="complete")
        self.assertEqual([core.first_move(done, [unit(kind)]) for kind in ("RestartLast", "Close", "StartInbox")],
                         [False, True, True])

    def test_turning_it_on_by_hand_ends_the_retry(self):
        """After a failed move the WARN says to enable by hand; a disable after that is the human's own (Q788 a)."""
        ctx = self.own_session("0")
        pending = self.state / "migration-1.0" / core.LAYOUT_PENDING
        self.layout(ctx, True, (3, "", "FAIL desk layout: no room"))
        self.assertTrue(pending.exists())
        sys.path.insert(0, str(ROOT / "lib"))
        self.addCleanup(sys.path.remove, str(ROOT / "lib"))
        importlib.import_module("fleet_desk_layout").install("=fleet:")  # what fleet desks layout enable does first
        self.assertFalse(pending.exists())
        subprocess.run(["tmux", "set-option", "-t", "fleet:", "@fleet-desk-layout", "0"], check=True, timeout=10)
        asked, said = self.layout(ctx, False, (0, "", ""))
        self.assertEqual(asked, [])
        self.assertIn("adaptive desk layout left off", said)

    def test_a_timeout_or_a_stop_only_warns_in_plain_words(self):
        ctx = self.own_session()
        timeout = core.Refusal("fleet desks did not finish in 90 seconds; run the update again")
        for answer, why in ((timeout, "fleet desks layout enable did not finish in time"),
                            (core.Interrupted(15), "stopped by signal 15")):
            with self.subTest(why=why):
                _, said = self.layout(ctx, False, answer)
                self.assertIn(f"WARN migration: the adaptive desk layout is not on ({why}); the update is done", said)
                self.assertNotIn("run the update again", said)

class Run(Case):
    def test_a_command_keeps_a_lock_it_was_given(self):
        path = self.state / "lock"

        def held_after(given):
            """Is the lock still held by what the command left running, once this process has let go of it?"""
            with open(path, "w") as lock, open(path) as other:
                fcntl.flock(lock, fcntl.LOCK_EX)
                argv = ["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"]
                _, pid, _ = core.Ctx(core.Roots(), ROOT, "apply").run(argv, 10, **({"fds": (lock.fileno(),)} if given else {}))
                lock.close()
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return False
                except BlockingIOError:
                    return True
                finally:
                    os.kill(int(pid), signal.SIGKILL)

        self.assertEqual((held_after(True), held_after(False)), (True, False))

    def test_a_stop_while_the_command_starts_leaves_nothing_running(self):
        """The time limit of fleet ls can come between the start of a command and the code that would kill it."""
        real, started = subprocess.Popen, []

        def popen(*args, **kw):
            started.append(real(*args, **kw))
            os.kill(os.getpid(), signal.SIGALRM)  # the alarm, just as the command has started
            return started[-1]

        def expired(number, _frame):
            raise core.Interrupted(number)
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, expired))
        self.addCleanup(lambda: started and started[0].poll() is None and started[0].kill())
        with mock.patch.object(core.subprocess, "Popen", popen), self.assertRaises(core.Interrupted):
            core.Ctx(core.Roots(), ROOT, "apply").run(["sleep", "30"], 10)
        self.assertEqual(started[0].poll(), -signal.SIGKILL)
        self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, []) & core.STOPS, set())
        code, _, _ = core.Ctx(core.Roots(), ROOT, "apply").run(["sh", "-c", "kill -TERM $$; echo alive"], 10)
        self.assertEqual(code, -signal.SIGTERM)  # the command gets the signals again

    def test_a_check_stopped_by_the_updater_leaves_nothing_running(self):
        """The updater ends a check or preview that takes too long with TERM, and a closed terminal with HUP; the command
        it runs must end too."""
        mark = f"31.{os.getpid()}"
        driver = f"""
import os, sys
sys.path.insert(0, {str(ROOT / 'lib')!r})
import fleet_update_migration as core
core.version = lambda root: (1, 0, 0)
def operate(roots, args):
    command = "kill -%s %d; exec sleep {mark}" % (sys.argv[2], os.getpid())
    core.Ctx(roots, args.install_root, "preview").run(["sh", "-c", command], 60)
core.operate = operate
sys.exit(core.main(["--from", "v1.0.0", "--to", "v1.0.0", "--install-root", {str(ROOT)!r}, sys.argv[1]]))
"""
        # #646: the whole command line, dot escaped, so the cleanup never reaches a foreign `sleep 31.<pid><more>`
        self.addCleanup(subprocess.run, ["pkill", "-f", "^sleep " + re.escape(mark) + "$"], check=False)
        for mode in ("--check", "--dry-run"):
            for sig in (signal.SIGTERM, signal.SIGHUP):
                with self.subTest(mode=mode, signal=sig.name):
                    result = subprocess.run([sys.executable, "-B", "-c", driver, mode, sig.name[3:]], capture_output=True,
                                            text=True, timeout=30)
                    self.assertEqual(result.returncode, 128 + sig, result.stderr)
                    left = subprocess.run(["pgrep", "-f", f"sleep {mark}"], capture_output=True, text=True).stdout
                    self.assertEqual(left, "")


class Stop(Case):
    def old_fleet(self):
        self.put("state/watch.json", '{\n  // my repos\n  "prSweep": {"everyMin": 15}\n}\n')
        self.put("state/pr-loops.json", {"version": 1, "loops": {"org/project#1": {"lane": "worker"}}})
        self.put("config/inbox.toml", "# mine\n[switches]\nmail = false\n")

    def stopping(self, number, after):
        """Stop at write `number`, just before it or just after it."""
        count = [0]
        real_file, real_image = core.atomic_file, core.put_image

        def stop(write, *args):
            count[0] += 1
            if count[0] == number and not after:
                raise Killed
            write(*args)
            if count[0] == number:
                raise Killed

        def image(path, value):  # with contents it goes through atomic_file
            stop(real_image, path, value) if value is None else real_image(path, value)
        return mock.patch.multiple(core, atomic_file=lambda *args: stop(real_file, *args), put_image=image)

    def every_stop(self, prepare, action, check):
        for after in (False, True):
            number = 0
            while True:
                number += 1
                with self.subTest(number=number, after=after):
                    self.fresh()
                    self.old_fleet()
                    prepare()
                    try:
                        with self.stopping(number, after):
                            action()
                    except Killed:
                        check()
                        continue
                    self.assertGreater(number, 10)  # or the loop has proved nothing
                    break

    def test_apply_resumes_and_rolls_back_from_every_write(self):
        self.old_fleet()
        before = self.files()
        self.run_it()
        wanted = self.files()
        self.assertNotEqual(wanted, before)

        def resumed():
            journal = self.path("state/migration-1.0/journal.json")
            finished = journal.exists() and self.phase() == "complete"  # stopped right after the last write
            self.assertEqual(self.run_it(check=True), "" if finished else core.PENDING + "\n")
            self.run_it(source="legacy" if self.path("state/migration-1.0/backup.json").exists() else "v0.74.0")
            self.assertEqual((self.files(), self.phase()), (wanted, "complete"))

        def undone():
            if self.path("state/migration-1.0/backup.json").exists():
                self.run_it(rollback=True)
                self.assertEqual(self.phase(), "rolled-back")
            self.assertEqual(self.files(), before)
        self.every_stop(lambda: None, self.run_it, resumed)
        self.every_stop(lambda: None, self.run_it, undone)

    def test_rollback_resumes_from_every_write(self):
        self.old_fleet()
        before = self.files()

        def resumed():
            if self.phase() == "rolling-back":
                with self.assertRaisesRegex(core.Refusal, "run it again first: python3 .* --rollback"):
                    self.run_it()
            self.run_it(rollback=True)
            self.assertEqual((self.files(), self.phase()), (before, "rolled-back"))
        self.every_stop(self.run_it, lambda: self.run_it(rollback=True), resumed)

    def test_second_plan_after_a_rollback_stops_anywhere(self):
        self.old_fleet()
        self.run_it()
        wanted = self.files()

        def back():
            self.run_it()
            self.run_it(rollback=True)

        def resumed():
            self.run_it()
            self.assertEqual((self.files(), self.phase()), (wanted, "complete"))
            kept = list((self.state / "migration-1.0").glob("earlier-*/journal.json"))
            self.assertTrue(kept)  # a stop can leave an earlier one that is not complete
            self.assertEqual(json.loads(kept[-1].read_text())["phase"], "rolled-back")
        self.every_stop(back, self.run_it, resumed)


class Journal(Case):
    def test_finished_on_a_release_candidate(self):
        """The next release does nothing, whatever the updater says it comes from."""
        self.run_it()
        before = snapshot(self.state.parent)
        for source in ("v0.74.1", "v1.0.0", "legacy"):
            self.assertEqual(self.run_it(source, check=True), "")
            self.assertEqual(self.run_it(source, dry_run=True), "")
            self.assertEqual(self.run_it(source), "")
        self.assertEqual(snapshot(self.state.parent), before)

    def test_later_release_adds_a_unit(self):
        self.run_it()
        self.put("config/browser-jobs.json", {"enabled": False})  # a choice made since; not ours to check again
        calls = []

        def second(ctx):
            calls.append(ctx.mode)
            return [core.FileUnit.change(ctx, "second", "second", "state", "second.json", core.json_snapshot({}))]
        self.fixture_module("fleet_migration_later", second_units=second)
        with mock.patch.object(core, "UNIT_MODULES", (*self.modules, "fleet_migration_later:second_units")):
            self.assertEqual(self.run_it("v0.74.1", check=True), core.PENDING + "\n")
            self.assertEqual(self.run_it("v0.74.1", dry_run=True).count("\n"), 2)
            self.assertFalse(self.path("state/second.json").exists())
            self.run_it("v0.74.1")
            self.assertTrue(self.path("state/second.json").exists())
            self.assertEqual(self.run_it("v0.74.1", check=True), "")
            self.run_it()
            self.assertEqual(calls, ["preview", "apply"])
            self.assertEqual(self.get("config/browser-jobs.json"), {"enabled": False})
            self.run_it(rollback=True)
            self.assertFalse(self.path("state/second.json").exists())
            self.assertFalse(self.path("state/pr-poller/schedule.json").exists())

    def test_every_preflight_comes_before_the_first_change(self):
        class No(core.Unit):
            def preflight(self):
                raise core.Refusal("not like this")
        self.fixture_module("fleet_migration_no", units=lambda ctx: [No(ctx, "no", "no")])
        before = self.files()
        with mock.patch.object(core, "UNIT_MODULES", (*self.modules, "fleet_migration_no")):
            for mode in ({"dry_run": True}, {}):
                with self.assertRaisesRegex(core.Refusal, "not like this"):
                    self.run_it(**mode)
        self.assertEqual(self.files(), before)
        self.assertFalse(self.path("state/migration-1.0/backup.json").exists())

    def test_unit_without_its_result_refuses_and_is_tried_again(self):
        good = []
        kind = type("Later", (core.Unit,), {"done": lambda unit: bool(good), "__module__": "fleet_migration_odd"})
        self.fixture_module("fleet_migration_odd", Later=kind, units=lambda ctx: [kind(ctx, "odd", "odd")])
        with mock.patch.object(core, "UNIT_MODULES", (*self.modules, "fleet_migration_odd")):
            with self.assertRaisesRegex(core.Refusal, "odd: the result is not there"):
                self.run_it()
            self.assertEqual(self.phase(), "applying")
            good.append(1)
            self.run_it()
            self.assertEqual(self.phase(), "complete")

    def lost_unit(self):
        """A finished migration with a unit whose work can be lost afterwards. Returns what that unit sees and does."""
        seen = SimpleNamespace(lost=False, refuse=None, no=None, kill=False, applied=0, undone=0)

        class Late(core.Unit):
            __module__ = "fleet_migration_late"

            def preflight(self):
                if seen.no:
                    raise core.Refusal(seen.no)

            def apply(self):
                seen.applied += 1
                if seen.kill:
                    raise Killed
                seen.lost = False
                self.remember(times=self.record.get("times", 0) + 1)

            def unfinished(self):
                if seen.refuse:
                    raise core.Refusal(seen.refuse)
                return seen.lost

            def undo(self):
                seen.undone += 1
        self.fixture_module("fleet_migration_late", Late=Late, units=lambda ctx: [Late(ctx, "late", "late step")])
        patch = mock.patch.object(core, "UNIT_MODULES", (*self.modules, "fleet_migration_late"))
        patch.start()
        self.addCleanup(patch.stop)
        self.run_it()
        self.put("config/browser-jobs.json", {"enabled": False})  # a choice made since: the other units stay finished
        return seen

    def test_only_the_first_move_overrides_a_disable(self):
        """Q788 a: a later run that applies desk steps needs the layout off, but does not turn a disable into an on."""
        seen = {"first": [], "moved": []}
        with mock.patch.object(core, "layout_on", lambda ctx, first: seen["first"].append(first)), \
                mock.patch.object(core, "validate_environment", lambda ctx, moved: seen["moved"].append(moved)):
            work = self.lost_unit()  # runs the 1.0 move
            work.lost = True
            with mock.patch.object(core, "first_move", lambda journal, units=(): True):  # as if its steps were desk steps
                self.assertIn("finished", self.run_it())
        self.assertEqual((seen["first"], seen["moved"][-1], work.applied), ([True, False], True, 2))
        journal = core.Journal(core.Roots())
        self.assertFalse(core.is_first_move(journal))
        journal.phase = "rolled-back"
        self.assertTrue(core.is_first_move(journal))

    def test_work_lost_after_the_end_is_done_again(self):
        seen = self.lost_unit()
        before = snapshot(self.state.parent)
        for mode in ({"check": True}, {"dry_run": True}, {}):
            self.assertEqual(self.run_it(**mode), "")
        seen.lost = True
        self.assertEqual(self.run_it(check=True), core.PENDING + "\n")
        self.assertEqual(self.run_it(dry_run=True).splitlines()[1:], ["migration: late step"])
        self.assertEqual((snapshot(self.state.parent), seen.applied), (before, 1))
        self.assertIn("finished", self.run_it())
        journal = self.get("state/migration-1.0/journal.json")
        self.assertEqual((journal["phase"], journal["units"]["late"]), ("complete", {"state": "finished", "record": {"times": 2}}))
        self.assertEqual((seen.applied, self.run_it(check=True), self.run_it()), (2, "", ""))
        self.assertEqual(self.get("config/browser-jobs.json"), {"enabled": False})

    def test_a_kill_while_it_is_done_again(self):
        seen = self.lost_unit()
        seen.lost = seen.kill = True
        with self.assertRaises(Killed):
            self.run_it()
        self.assertEqual(self.phase(), "applying")
        seen.lost = seen.kill = False  # from here on the journal says it, not the unit
        self.assertEqual(self.run_it(check=True), core.PENDING + "\n")
        self.run_it()
        self.assertEqual((self.phase(), seen.applied), ("complete", 3))
        self.assertEqual(self.get("config/browser-jobs.json"), {"enabled": False})

    def test_a_refusal_there_changes_nothing_and_allows_a_rollback(self):
        seen = self.lost_unit()
        before = snapshot(self.state.parent)
        for facts in ({"lost": True, "no": "not now"}, {"refuse": "cannot tell"}):
            vars(seen).update(facts)
            for mode in ({"dry_run": True}, {}):
                with self.assertRaisesRegex(core.Refusal, "not now|cannot tell"):
                    self.run_it(**mode)
        self.assertEqual((snapshot(self.state.parent), seen.applied), (before, 1))
        self.put("config/browser-jobs.json", before["config/browser-jobs.json"].decode())
        self.run_it(rollback=True)
        self.assertEqual((self.phase(), seen.undone), ("rolled-back", 1))

    def test_a_later_release_without_the_module_does_not_ask(self):
        self.lost_unit().lost = True
        with mock.patch.object(core, "UNIT_MODULES", self.modules), mock.patch.dict(sys.modules, {"fleet_migration_late": None}):
            self.assertEqual((self.run_it(check=True), self.run_it()), ("", ""))

    def pair(self):
        """A finished migration with two units in one module: keep can lose its work, moves is renamed later."""
        seen = SimpleNamespace(lost=False, applied=0)

        class Keep(core.Unit):
            __module__ = "fleet_migration_pair"

            def apply(self):
                seen.applied += 1
                seen.lost = False

            def unfinished(self):
                return seen.lost

        class Moves(core.Unit):
            __module__ = "fleet_migration_pair"
        module = self.fixture_module("fleet_migration_pair", Keep=Keep, Moves=Moves,
                                     units=lambda ctx: [Keep(ctx, "keep", "keep step"), Moves(ctx, "moves", "moves step")])
        patch = mock.patch.object(core, "UNIT_MODULES", (*self.modules, "fleet_migration_pair"))
        patch.start()
        self.addCleanup(patch.stop)
        self.run_it()
        self.assertEqual((self.phase(), seen.applied), ("complete", 1))
        return seen, module

    def test_a_later_release_that_renamed_or_rebuilt_a_finished_unit(self):
        """A finished unit did its work. A later release that renames its class, makes it differently or drops it
        doesn't stop updates, also when another unit has to run again or a new unit comes; only a rollback refuses."""
        class Rebuilt(core.Unit):
            __module__ = "fleet_migration_pair"

            def __init__(self, ctx, key, label, plan, more):
                raise AssertionError("never called with four arguments")
        for change in ({"Moved": "rename"}, {"Moves": Rebuilt}):
            with self.subTest(change=sorted(change)):
                self.fresh()
                seen, module = self.pair()
                vars(module).update(change)
                if "Moved" in change:
                    vars(module)["Moved"] = vars(module).pop("Moves")
                self.assertEqual((self.run_it(check=True), self.run_it(dry_run=True), self.run_it()), ("", "", ""))
                seen.lost = True  # another unit lost its work: the update goes back to applying
                self.assertEqual(self.run_it(check=True), core.PENDING + "\n")
                self.assertIn("finished", self.run_it())
                self.assertEqual((self.phase(), seen.applied, self.run_it(check=True)), ("complete", 2, ""))
                self.fixture_module("fleet_migration_new", units=lambda ctx: [core.Unit(ctx, "new", "new step")])
                with mock.patch.object(core, "UNIT_MODULES", (*core.UNIT_MODULES, "fleet_migration_new")):
                    self.assertEqual(self.run_it(dry_run=True).splitlines()[1:], ["migration: new step"])
                    self.assertIn("finished", self.run_it())
                    journal = self.get("state/migration-1.0/journal.json")
                    self.assertEqual((journal["phase"], journal["units"]["moves"]["state"], journal["units"]["new"]["state"]),
                                     ("complete", "finished", "finished"))
                    before = snapshot(self.state.parent)
                    with self.assertRaisesRegex(core.Refusal, "moves: this release can't undo this step"):
                        self.run_it(rollback=True)
                    self.assertEqual(snapshot(self.state.parent), before)

    def test_a_dropped_unit_module_or_a_broken_one(self):
        """A module this release dropped is Gone; one it still lists but can't load is a broken file and refuses."""
        self.pair()
        with mock.patch.object(core, "UNIT_MODULES", self.modules):
            self.assertEqual((self.run_it(check=True), self.run_it()), ("", ""))
        with mock.patch.dict(sys.modules, {"fleet_migration_pair": None}):
            for mode in ({"dry_run": True}, {}):
                with self.assertRaisesRegex(core.Refusal, "cannot load .*fleet_migration_pair.py"):
                    self.run_it(**mode)
        self.assertEqual(self.phase(), "complete")

    def test_an_unfinished_unit_that_this_release_makes_differently(self):
        """Only a finished unit may be Gone: one that still has to run refuses with the release to use."""
        seen, module = self.pair()
        journal = self.get("state/migration-1.0/journal.json")
        journal["phase"], journal["units"]["moves"]["state"] = "applying", "started"
        self.put("state/migration-1.0/journal.json", journal)
        vars(module)["Moves"] = type("Moves", (core.Unit,), {"__module__": "fleet_migration_pair",
                                                           "__init__": lambda self, ctx, key, label, plan, more: None})
        with self.assertRaisesRegex(core.Refusal, "makes fleet_migration_pair.Moves differently"):
            self.run_it()
        del vars(module)["Moves"]
        with self.assertRaisesRegex(core.Refusal, "unknown unit fleet_migration_pair.Moves"):
            self.run_it()

    def test_space(self):
        with mock.patch.object(core.shutil, "disk_usage", return_value=SimpleNamespace(free=5 * 2**20)):
            for mode in ({"dry_run": True}, {}):
                with self.assertRaisesRegex(core.Refusal, r"needs 6\d MB free in .*, and there are 5 MB"):
                    self.run_it(**mode)
        self.assertFalse(self.path("state/migration-1.0/backup.json").exists())

    def test_unknown_and_damaged_files_name_their_path(self):
        self.run_it()
        for name in ("backup.json", "journal.json"):
            path = self.path("state/migration-1.0/" + name)
            good = path.read_text()
            for doc in ({"schema": 1}, {"schema": 3}, {}):
                path.write_text(json.dumps(doc))
                with self.assertRaisesRegex(core.Refusal, name):
                    self.run_it()
            path.write_text("{")
            with self.assertRaisesRegex(core.Refusal, name):
                self.run_it()
            path.write_text(good)
        self.path("state/migration-1.0/backup.json").unlink()
        with self.assertRaisesRegex(core.Refusal, "has no backup next to it"):
            self.run_it()

    def test_which_fleets_need_it(self):
        self.put("state/roster.json", {"ROUTE": {}})
        for source in ("v0.70.1", "v0.74.1", "legacy", "v1.0.0"):  # the last two: 1.x files came without the migration
            self.assertEqual(self.run_it(source, check=True), core.PENDING + "\n")
        self.put("state/roster.json", {})
        self.assertEqual(self.run_it("v0.74.0", check=True), "")  # a fresh install
        self.put("state/roster.json", {"WATCH": {}})
        self.assertEqual(self.run_it("legacy", check=True), core.PENDING + "\n")

    def test_0_x_to_2_x_still_migrates(self):
        real = core.version
        with mock.patch.object(core, "version", lambda root: (2, 1, 0) if root == ROOT else real(root)):
            self.assertIn("finished", self.run_it("v0.74.0"))

    def test_backup_with_a_missing_part_is_a_plain_message(self):
        self.run_it()
        backup = self.get("state/migration-1.0/backup.json")
        del backup["units"]
        self.put("state/migration-1.0/backup.json", backup)
        before, err, real = self.files(), io.StringIO(), core.version
        with mock.patch.object(core, "version", lambda root: (1, 0, 0) if root == ROOT else real(root)):
            with redirect_stderr(err):
                code = core.main(["--from", "v0.74.0", "--to", "v1.0.0", "--install-root", str(ROOT), "--worker"])
        self.assertEqual((code, self.files()), (1, before))
        self.assertIn("backup.json", err.getvalue())

    def test_check_never_fails(self):
        self.put("state/roster.json", "{")
        out, err = io.StringIO(), io.StringIO()
        real = core.version
        with mock.patch.object(core, "version", lambda root: (1, 0, 0) if root == ROOT else real(root)):
            with redirect_stdout(out), redirect_stderr(err):
                code = core.main(["--from", "legacy", "--to", "v1.0.0", "--install-root", str(ROOT), "--check"])
        self.assertEqual((code, out.getvalue()), (0, core.PENDING + "\n"))
        self.assertIn(str(self.state / "roster.json"), err.getvalue())

    def test_a_time_limit_while_a_unit_module_loads_is_not_a_broken_file(self):
        """A time limit (fleet ls) that fires while a unit module loads ends the check; it is not a broken file."""
        def slow(name):
            raise core.Interrupted(signal.SIGALRM)
        with mock.patch.object(core, "UNIT_MODULES", ("fleet_migration_slow",)), \
                mock.patch.object(core.importlib, "import_module", slow):
            with self.assertRaises(core.Interrupted):
                core.unit_module("fleet_migration_slow")

    def test_limit_goes_only_with_check(self):
        """--limit is for --check only: on a plain run its alarm would stop the update half way."""
        for mode in ([], ["--dry-run"], ["--rollback"], ["--worker"]):
            with self.subTest(mode=mode), redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
                core.main(["--from", "v0.74.0", "--to", "v1.0.0", "--install-root", str(ROOT), "--limit", "2", *mode])
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--limit only goes with --check", err.getvalue())
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))


class Pending(unittest.TestCase):
    def test_a_prerelease_names_its_own_tag(self):
        with tempfile.TemporaryDirectory(prefix="fleet-pending-") as scratch:
            root = Path(scratch)
            (root / "VERSION").write_text("1.0.0\n")
            env = {"PATH": os.environ["PATH"], "HOME": scratch, "GIT_CONFIG_NOSYSTEM": "1"}

            def git(*args):
                subprocess.run(["git", "-C", scratch, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                               env=env, check=True, capture_output=True, timeout=30)

            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(core.pending_line(root), core.PENDING)  # a copied tree
                git("init", "-q")
                git("commit", "-q", "--allow-empty", "-m", "one")
                self.assertEqual(core.pending_line(root), core.PENDING)
                for tag in ("v1.0.0-rc.9", "v1.0.0-rc.10", "v1.0.0-rc.x"):
                    git("tag", tag)
                self.assertEqual(core.pending_line(root), core.PENDING + " --to v1.0.0-rc.10")
                git("tag", "v1.0.0")  # the same commit became the release
                self.assertEqual(core.pending_line(root), core.PENDING)
                (root / "VERSION").unlink()
                self.assertEqual(core.pending_line(root), core.PENDING)


class WayBack(Case):
    """What a finished rollback prints, through main, with real panes on a tmux server of its own."""
    TABS = "look at the browser tabs it opened first"

    def setUp(self):
        super().setUp()
        self.kit, self.phase, self.tabs = self.state.parent / "kit", "complete", {}
        for tree, number in ((self.kit, "1.0.0"), (self.kit.with_name("kit.prev-v0.74.1"), "0.74.1")):
            tree.mkdir()
            (tree / "VERSION").write_text(number + "\n")
        (self.state / "launch").mkdir()
        self.bin = self.state.parent / "bin"
        self.bin.mkdir()
        self.socket = f"fleet-engine-{os.getpid()}"
        os.environ.update(FLEET_TMUX_SOCKET=self.socket, PATH=f"{self.bin}:{os.environ['PATH']}")
        self.addCleanup(kill_own_tmux, self.socket)
        self.rows = {name: self.desk(name) for name in ("ROUTE", "AUTH")}
        self.rows["DECIDE"] = {"pane": "%77"}  # stopped

        def roll_back(ctx):
            self.phase = "rolled-back"

        def refusal(desk, pid):
            found = self.tabs.get(desk)
            if callable(found):
                return found()
            return found if pid == self.pids[desk] else f"wrong process for {desk}"
        self.roll_back = roll_back
        for target, name, value in (
                (core, "Journal", lambda roots: SimpleNamespace(phase=self.phase, entries=["fleet_migration_desks"], missing=list,
                                                                roll_back=self.roll_back)),
                (core, "way_back", WAY_BACK), (core, "migration_lock", lambda roots: redirect_stderr(sys.stderr)),
                (fleet_migration_panes, "WAITS", (0,)), (fleet_desk_tabs, "refusal", refusal)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def desk(self, name):
        script = self.state / f"launch/{name}.sh"
        script.write_text("sleep 300\n:\n")
        start = ["new-window", "-d"] if hasattr(self, "pids") else ["-f", "/dev/null", "new-session", "-d", "-s", "desks"]
        pane, pid = subprocess.run(["tmux", "-L", self.socket, *start, "-P", "-F", "#{pane_id} #{pane_pid}", f"bash {script}"],
                                   capture_output=True, text=True, check=True, timeout=20).stdout.split()
        self.pids = {**getattr(self, "pids", {}), name: int(pid)}
        return {"pane": pane}

    def stub(self, name, text):
        (self.bin / name).write_text(f"#!/bin/sh\n{text}\n")
        (self.bin / name).chmod(0o755)

    def printed(self, roster=None, code=0, files=True):
        """{desk: the text before its restart or None}"""
        self.phase = "complete"
        self.put("state/roster.json", self.rows if roster is None else roster)
        out, err = io.StringIO(), io.StringIO()
        handlers = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
        try:
            with mock.patch.object(core, "version", lambda root: (1, 0, 0)), redirect_stdout(out), redirect_stderr(err):
                got = core.main(["--from", "v0.74.1", "--to", "v1.0.0", "--install-root", str(self.kit), "--rollback", "--worker"])
        finally:
            for number, handler in handlers.items():
                signal.signal(number, handler)
        self.out = out.getvalue()
        self.assertEqual(got, code, self.out + err.getvalue())
        self.assertEqual("  mv " in self.out, files and not code, self.out)
        self.assertEqual("rules refresh" in self.out, not code, self.out)
        before = dict(re.findall(r"^Before you restart (\w+): (.*)$", self.out, re.M))
        desks = re.findall(r" desks restart (\w+)$", self.out, re.M)
        self.assertLessEqual(set(before), set(desks))
        return {desk: before.get(desk) for desk in desks}

    def test_names_open_tabs_and_leaves_out_a_stopped_desk(self):
        self.tabs["AUTH"] = "AUTH has a tab"
        self.assertEqual(self.printed(), {"ROUTE": None, "AUTH": "AUTH has a tab"})
        self.assertLess(self.out.index("Before you restart AUTH"), self.out.index("  mv "))
        for row in ({"pane": self.rows["ROUTE"]["pane"]}, {"pane": ""}, {}, None, "text"):  # the desk's own pane counts
            with self.subTest(row=row):
                self.assertEqual(self.printed({**self.rows, "AUTH": row}), {"ROUTE": None, "AUTH": "AUTH has a tab"})

    def test_a_running_desk_without_its_row(self):
        """A desk that runs is restarted after a rollback, row or not."""
        self.desk("INBOX")
        self.tabs["INBOX"] = "INBOX has a tab"
        self.assertEqual(self.printed(), {"ROUTE": None, "AUTH": None, "INBOX": "INBOX has a tab"})

    def test_a_roster_that_cannot_be_read(self):
        for text in ("{", "[]"):
            found = self.printed(text)
            self.assertEqual(list(found), ["DESK"])
            self.assertRegex(found["DESK"], f"can't be read.*ROUTE, DECIDE and every other desk that runs.*{self.TABS}")

    def test_one_desk_that_cannot_be_checked(self):
        def fail(error):
            raise error
        for error in (OSError("too many open files"), ValueError("bad"), RuntimeError("new"), core.Refusal("no")):
            with self.subTest(error=error):
                self.tabs["ROUTE"] = lambda: fail(error)
                self.tabs["AUTH"] = "AUTH has a tab"
                found = self.printed()
                self.assertEqual((list(found), found["AUTH"]), (["ROUTE", "AUTH"], "AUTH has a tab"))
                self.assertIn(self.TABS, found["ROUTE"])

    def test_ps_fails_is_missing_or_hangs(self):
        with mock.patch.object(core, "DESK_CHECK", 6):
            for text in ("exit 1", "exec sleep 60"):
                with self.subTest(ps=text):
                    self.stub("ps", text)
                    start = time.monotonic()
                    found = self.printed()
                    self.assertLess(time.monotonic() - start, 30)
                    self.assertEqual((found["ROUTE"], found["AUTH"]), (None, None))  # tmux shows them
                    self.assertRegex(found["DECIDE"], f"can't tell whether it runs.*{self.TABS}")
            (self.bin / "ps").unlink()
            for name in ("tmux", "git", "bash"):
                (self.bin / name).symlink_to(shutil.which(name))
            with mock.patch.dict(os.environ, PATH=str(self.bin)):
                self.assertIn("can't tell whether it runs", self.printed()["DECIDE"])

    def test_the_desk_check_has_one_limit(self):
        def hang():
            end = time.monotonic() + 60
            while time.monotonic() < end:
                try:
                    time.sleep(60)
                except Exception:  # as the tab check does around the browser
                    pass
        self.tabs.update(ROUTE=hang, AUTH="AUTH has a tab")
        with mock.patch.object(core, "DESK_CHECK", 6):
            start = time.monotonic()
            found = self.printed()
            self.assertLess(time.monotonic() - start, 30)
            self.assertIn(self.TABS, found["ROUTE"])
            self.assertEqual(found["AUTH"], "AUTH has a tab")
            self.tabs["AUTH"] = hang
            start = time.monotonic()
            self.assertEqual(list(self.printed()), ["ROUTE", "AUTH"])
            self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_no_earlier_version_and_a_git_that_hangs(self):
        self.tabs["AUTH"] = "AUTH has a tab"
        shutil.rmtree(self.kit.with_name("kit.prev-v0.74.1"))
        self.assertEqual(self.printed(files=False), {"ROUTE": None, "AUTH": "AUTH has a tab"})
        self.assertIn("install it again to go back", self.out)
        (self.kit / ".git").mkdir()
        run = subprocess.run

        def slow(argv, **kw):
            if argv[0] == "git":
                raise subprocess.TimeoutExpired(argv, 10)
            return run(argv, **kw)
        with mock.patch.object(subprocess, "run", slow):
            self.assertEqual(self.printed(files=False), {"ROUTE": None, "AUTH": "AUTH has a tab"})

    def test_a_rollback_that_fails_or_is_stopped(self):
        def fail(ctx):
            raise core.Refusal("a step can't be undone")
        self.roll_back = fail
        self.assertEqual(self.printed(code=1), {})
        self.assertNotIn("rolled back", self.out)

        def stop(ctx):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        self.roll_back = stop
        self.assertEqual(self.printed(code=143), {})


class Started(Case):
    """A fleet that started on 1.x is never migrated, and one from 0.x always is."""
    sweep = {"prSweep": {"repos": ["acme/widget"]}, "sources": [{"name": "mine", "kind": "command", "argv": ["true"]}]}

    def setUp(self):
        super().setUp()
        self.path("state/roster.json").unlink()
        self.record = self.state / "started-on-1.json"

    def lane_tree(self, version):
        tree = self.state.parent / ("tree-" + version)
        if not tree.exists():
            shutil.copytree(ROOT / "lib", tree / "lib", ignore=shutil.ignore_patterns("__pycache__"))
            (tree / "VERSION").write_text(version + "\n")
        return tree

    def lane(self, name, version="1.0.0", shell=True):
        """Write a roster row with the kit's own writer."""
        tree = self.lane_tree(version)
        script = 'STATE=$FLEET_STATE ROSTER=$STATE/roster.json; die() { echo "$*" >&2; exit 1; }; . "$0"; roster_merge "$1" "{}"'
        command = ["bash", "-euc", script, str(tree / "lib/fleet_roster.sh"), name] if shell else [
            sys.executable, "-B", str(tree / "lib/fleet_roster.py"), "merge", name, "{}"]
        return subprocess.run(command, capture_output=True, text=True, timeout=60)

    def start(self, *names, **how):
        for name in names:
            result = self.lane(name, **how)
            self.assertEqual(result.returncode, 0, result.stderr)

    def migrates(self, wanted):
        for source in ("legacy", "v1.0.0", "v0.74.1"):
            self.assertEqual(self.run_it(source, check=True), core.PENDING + "\n" if wanted else "", source)

    def test_started_on_1(self):
        for shell in (True, False):
            for settings_first in (True, False):
                with self.subTest(shell=shell, settings_first=settings_first):
                    self.fresh()
                    self.path("state/roster.json").unlink()
                    if settings_first:
                        self.put("state/watch.json", self.sweep)
                        self.migrates(False)
                    self.start("ROUTE", "DECIDE", "INBOX", shell=shell)
                    self.put("state/watch.json", self.sweep)
                    self.migrates(False)
                    before = snapshot(self.state.parent)
                    self.assertEqual(self.run_it("v1.0.0"), "")
                    self.assertEqual(snapshot(self.state.parent), before)
                    self.start("WATCH", shell=shell)  # it went back to 0.x and ran there
                    self.migrates(True)

    def test_0_x_without_a_finished_migration(self):
        for extra in ({}, {"state/watch.json": self.sweep}):
            for names in (("ROUTE",), ("ROUTE", "WATCH")):
                with self.subTest(extra=extra, names=names):
                    self.fresh()
                    self.path("state/roster.json").unlink()
                    self.start(*names, version="0.74.1")
                    for name, value in extra.items():
                        self.put(name, value)
                    with mock.patch.object(core.Journal, "begin", side_effect=core.Interrupted(15)):
                        with self.assertRaises(core.Interrupted):  # the files have moved, and there is no journal yet
                            self.run_it("v0.74.1")
                    self.assertFalse(self.path("state/migration-1.0/journal.json").exists())
                    self.migrates(True)
                    self.start("INBOX")  # 1.x files are there, and a lane starts before the migration has run
                    self.assertFalse((self.state / "started-on-1.json").exists())
                    self.migrates(True)
                    self.assertIn("finished", self.run_it("v1.0.0"))
                    self.migrates(False)

    def test_lost_roster_of_0_x(self):
        for name, value in (("pr-loops.json", {"version": 1, "loops": {"org/project#1": {"lane": "WATCH"}}}),
                            ("watch/pr-sweep.json", {"sent": {}}), ("archive/roster-1.json", {"ROUTE": {}}),
                            *((f"inbox/{desk}.jsonl", {"id": "1", "text": "old work"}) for desk in core.RETIRED_DESKS)):
            with self.subTest(name):
                self.fresh()
                self.path("state/roster.json").unlink()
                self.put("state/" + name, value)
                self.start("ROUTE")
                self.migrates(True)

    def test_pr_sweep_before_the_first_lane(self):
        """It writes watch/pr-sweep.json, which WATCH on 0.x leaves too."""
        gh = self.state.parent / "bin/gh"
        gh.parent.mkdir()
        gh.write_text("#!/bin/sh\nexit 1\n")
        gh.chmod(0o755)
        for version, wanted in (("1.0.0", False), ("0.74.1", True)):
            with self.subTest(version):
                self.fresh()
                self.path("state/roster.json").unlink()
                self.put("state/watch.json", {"version": 1, "prSweep": {"hosts": [{"kind": "github", "name": "gh"}], "repos": ["acme/widget"]}, "sources": []})
                result = subprocess.run([sys.executable, "-B", str(self.lane_tree(version) / "lib/fleet_watch.py"), "run", "--once"],
                                        env={**os.environ, "PATH": f"{gh.parent}:{os.environ['PATH']}"},
                                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                self.assertTrue((self.state / "watch/pr-sweep.json").exists(), result.stdout + result.stderr)
                self.assertFalse((self.state / "roster.json").exists())
                self.migrates(wanted)
                self.start("ROUTE")
                self.migrates(wanted)

    def test_record_that_cannot_be_read_or_written(self):
        self.start("ROUTE")
        for text in ("", "{", "[]", "{}", '{"version": "0.74.1"}'):
            self.record.write_text(text)
            for mode in ({"dry_run": True}, {}):
                with self.assertRaisesRegex(core.Refusal, "started-on-1.json .*put .* in it, .* delete it"):
                    self.run_it("v1.0.0", **mode)
        self.path("state/roster.json").unlink()
        self.record.unlink()
        self.record.mkdir()
        for shell in (True, False):
            result = self.lane("ROUTE", shell=shell)
            self.assertNotEqual(result.returncode, 0)
            self.assertRegex(result.stderr, "started-on-1.json .*put .* in it, .* delete it")
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse((self.state / "roster.json").exists())
        self.record.rmdir()
        self.start("ROUTE")  # the lock is free again
        self.migrates(False)


class List(Case):
    """`fleet ls` says once that a migration is pending, and only to a person."""

    def ls(self, terminal):
        tree = self.state.parent / "tree"
        if not tree.exists():
            tree.mkdir()
            for name in ("bin", "lib"):
                shutil.copytree(ROOT / name, tree / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
            (tree / "VERSION").write_text("1.0.0\n")
            engine = tree / "lib/fleet_update_migration.py"  # with the same units as run_it
            source, count = re.subn(r"(?ms)^UNIT_MODULES = \(.*?\)$", f"UNIT_MODULES = {self.modules!r}", engine.read_text())
            self.assertEqual(count, 1)
            engine.write_text(source)
        command = [str(tree / "bin/fleet"), "ls"]
        env = {**os.environ, "FLEET_TMUX_SOCKET": "none-" + self.state.parent.name, "TMUX_TMPDIR": str(self.state.parent)}
        if not terminal:
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
            return result.stdout + result.stderr
        ours, theirs = pty.openpty()
        process = subprocess.Popen(command, env=env, stdin=theirs, stdout=theirs, stderr=theirs)
        os.close(theirs)
        data = b""
        while True:
            try:
                piece = os.read(ours, 4096)
            except OSError:  # Linux: the other end is closed
                break
            if not piece:
                break
            data += piece
        os.close(ours)
        process.wait(timeout=60)
        return data.decode()

    def test_line(self):
        self.put("state/roster.json", {"WATCH": {"pane": "%1", "cli": "claude", "role": "watch"}})
        self.assertEqual(self.ls(True).count(core.PENDING), 1)
        self.assertNotIn("migration", self.ls(False))
        self.run_it()
        self.assertNotIn("migration", self.ls(True))

    def test_a_unit_that_fails_or_hangs_does_not_keep_the_lanes(self):
        kind = type("Late", (core.Unit,), {"__module__": "fleet_migration_late"})
        self.fixture_module("fleet_migration_late", Late=kind, units=lambda ctx: [kind(ctx, "late", "late")])
        self.modules = (*self.modules, "fleet_migration_late")
        with mock.patch.object(core, "UNIT_MODULES", self.modules):
            self.run_it()
        self.ls(False)  # makes the tree
        for body, lines in (("raise ValueError", 1), ("self.ctx.run(['sleep', '40'], 60)", 0), ("return True", 1), ("return False", 0)):
            self.path("tree/lib/fleet_migration_late.py").write_text(
                f"import fleet_update_migration as core\n\n\nclass Late(core.Unit):\n    def unfinished(self):\n        {body}\n")
            with self.subTest(body):
                start = time.monotonic()
                text = self.ls(True)
                self.assertLess(time.monotonic() - start, 30)
                self.assertIn("ROUTE cli=", text)
                self.assertEqual((text.count(core.PENDING), "Traceback" in text), (lines, False))
                self.assertLess(text.index("ROUTE cli="), text.find(core.PENDING) if lines else len(text))


class Refresh(Case):
    modules = ("fleet_migration_install",)

    def test_outdated_rules_are_seen_and_refreshed(self):
        home = self.state.parent
        kit = home / "kit"
        shutil.copytree(ROOT, kit, symlinks=True, ignore=shutil.ignore_patterns(".git", "__pycache__", "test", "docs"))
        rules = self.config / "AGENTS.fleet.md"
        os.environ["FLEET_PREFIX"] = str(home / ".local")
        (home / ".local/bin").mkdir(parents=True)
        self.put("config/rules.env", "FLEET_HUMAN='A Person'\nFLEET_DECIDE='DECIDE'\nFLEET_ROUTE='ROUTE'\n")
        rules.write_text("outdated\n")
        unit, = fleet_migration_install.units(core.Ctx(core.Roots(), kit, "apply"))
        unit.preflight()
        self.assertFalse(unit.done())
        self.assertEqual(rules.read_text(), "outdated\n")
        unit.apply()
        self.assertTrue(unit.done())
        self.assertIn("A Person", rules.read_text())
        rules.write_text("outdated\n")
        self.assertFalse(unit.done())

    def test_unreadable_name_refuses_before_any_change(self):
        self.put("config/rules.env", "FLEET_HUMAN=$(touch ran)\n")
        (self.config / "AGENTS.fleet.md").write_text("outdated\n")
        before = self.files()
        with self.assertRaisesRegex(core.Refusal, "rules.env"):
            self.run_it()
        self.assertEqual(self.files(), before)
        self.assertFalse(self.path("state/migration-1.0/backup.json").exists())


class LiveDesks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve()
        (self.state / "launch").mkdir()
        waits = mock.patch.object(fleet_migration_panes, "WAITS", (0,))
        waits.start()
        self.addCleanup(waits.stop)

    def check(self, roster, old=None, server=True):
        """The server that answers has pane %0 of another lane of this fleet, and every pane up to %2 that a row names."""
        roster = {"lane": {"cli": "claude", "pane": "%0"}, **roster}
        lines = [f"{row['pane']}\t0\t1\t1\tbash {self.state}/launch/{name}.sh" for name, row in roster.items()
                 if isinstance(row, dict) and row.get("pane") in ("%0", "%1", "%2")]
        core.check_live_desks(SimpleNamespace(roster=lambda: roster, roots=SimpleNamespace(state=self.state), old=old,
                                              tmux=lambda *args: "\n".join(lines) if server else None))

    def test_only_live_desks_count(self):
        self.check({"ROUTE": {"cli": "claude", "pane": "%1"}, "DECIDE": {"pane": "%9"},
                    "WATCH": {"cli": "codex", "pane": "%8", "parked": True}, "LEARN": {"cli": "codex", "pane": "%9"},
                    "worker": {"cli": "kiro", "pane": "%1"}})
        with self.assertRaisesRegex(core.Refusal, "WATCH runs on codex"):  # its row is wrong: the pane is there
            self.check({"WATCH": {"cli": "codex", "pane": "%1", "parked": True}})
        roster = {"ROUTE": {"cli": "codex", "pane": "%1"}, "AUTH": {"cli": "codex", "transport": "acp"}}
        with mock.patch.object(fleet_migration_panes, "acp_runs", lambda name: True), \
                self.assertRaisesRegex(core.Refusal, "(?s)ROUTE runs on codex.*AUTH runs on codex"):
            self.check(roster)

    def test_a_desk_that_the_answering_server_does_not_show(self):
        """Another lane of the fleet is on that server, and the desk runs on a second one."""
        rows = [{"cli": "codex", "pane": "%9"}, {"cli": "codex", "pane": "%9", "parked": True},
                {"cli": "codex", "pane": "%9", "status": "parked"}]
        for row in rows:
            for server in (True, False):
                self.check({"ROUTE": row}, server=server)  # the control: its launch script doesn't run
        script = self.state / "launch/ROUTE.sh"
        script.write_text("read -r _\n:\n")
        with subprocess.Popen(["bash", str(script)], stdin=subprocess.PIPE) as desk:
            try:
                for row in rows:
                    for server in (True, False):
                        with self.subTest(row=row, server=server), self.assertRaisesRegex(
                                core.Refusal, "(?s)^ROUTE may be running .*FLEET_TMUX_SOCKET.*\ndesk ROUTE runs on codex"):
                            self.check({"ROUTE": row, "AUTH": {"cli": "codex", "pane": "%8"}}, server=server)
                with mock.patch.object(fleet_migration_panes, "desk_states", side_effect=AssertionError("not needed")):
                    self.check({"ROUTE": {"cli": "claude", "pane": "%9"}})
            finally:
                desk.kill()

    def test_a_running_desk_whose_row_does_not_name_its_cli(self):
        damaged = "text", None, [], {}, {"cli": None}, {"cli": ""}
        for row in damaged:
            self.check({"ROUTE": row})  # the control: it doesn't run
        script = self.state / "launch/ROUTE.sh"
        script.write_text("read -r _\n:\n")
        with subprocess.Popen(["bash", str(script)], stdin=subprocess.PIPE) as desk:
            try:
                for row in damaged:
                    with self.subTest(row=row), self.assertRaisesRegex(core.Refusal, "can't tell which CLI desk ROUTE runs on"):
                        self.check({"ROUTE": row})
            finally:
                desk.kill()
        with self.assertRaisesRegex(core.Refusal, "can't tell which CLI desk ROUTE runs on"):
            self.check({"ROUTE": {"pane": "%1"}})

    def test_a_desk_with_another_name_counts(self):
        for name, role in (("HUB", "route"), ("CALLS", "decide"), ("ORCHESTRATOR", None), ("DECISIONS", None)):
            with self.assertRaisesRegex(core.Refusal, f"{name} runs on codex"):
                self.check({name: {"cli": "codex", "pane": "%1", "role": role}})
        self.check({"HUB": {"cli": "codex", "pane": "%1", "role": "worker"}})

    def test_names_the_newer_0_x_release_only_where_to_exists(self):
        roster = {"ROUTE": {"cli": "codex", "pane": "%1"}}
        for old, named in ((None, False), ((0, 74, 0), False), ((0, 74, 1), True), ((1, 0, 0), False)):
            with self.assertRaises(core.Refusal) as caught:
                self.check(roster, old)
            self.assertEqual("fleet update --to TAG" in str(caught.exception), named, old)


class Settings(Case):
    def readers(self):
        switches = fleet_inbox.load_config(str(self.config / "inbox.toml"))
        live = switches["switches"]["live"] if isinstance(switches, dict) else switches[1]["live"]
        return {"browser": fleet_browser_job.enabled(), "lanes": fleet_pr_lanes.setup().state, "live": live,
                "intake": fleet_live_nudge._cfg().get("inbox") is True, "probes": fleet_call_probes.switched_on()}

    def test_the_1_0_readers_see_them_on_and_off_again(self):
        self.put("state/watch.json", {"prSweep": {"everyMin": 15}})
        self.put("config/inbox.toml", "[switches]\nmail = false\n")
        before = self.files()
        off = {"browser": False, "lanes": "off", "live": False, "intake": False, "probes": False}
        self.assertEqual(self.readers(), off)
        self.run_it()
        self.assertEqual(self.readers(), {"browser": True, "lanes": "on", "live": True, "intake": True, "probes": True})
        self.assertEqual(self.get("state/pr-poller/schedule.json"), {"intervalSec": 180})
        written = " ".join(self.files())
        for never in ("outbox", "account", "lessons", "teams", "messages"):
            self.assertNotIn(never, written)
        self.run_it(rollback=True)
        self.assertEqual((self.readers(), self.files()), (off, before))

    def test_a_choice_is_kept(self):
        self.put("state/watch.json", {"prSweep": {"lanes": {"state": "draining"}}})
        self.put("config/browser-jobs.json", {"enabled": False, "idle": "5m"})
        self.put("state/pr-poller/schedule.json", {"intervalSec": 600})
        self.put("config/inbox.toml", "[switches]\nlive = false\n")
        before = self.files()
        self.run_it()
        self.assertEqual(self.files(), before)

    def test_live_calls_follow_what_the_human_had(self):
        self.put("config/inbox.toml", "")
        for name, value in (("state/roster.json", {"ROUTE": {}}), ("state/desks-off.json", {"LISTEN": {}}),
                            ("state/desks-off.json", {"INBOX": {}}), ("state/auto.json", {"listen": {"on": False}}),
                            ("state/live-nudge.json", {"inbox": False})):
            with self.subTest(name=name, value=value):
                self.fresh()
                self.put(name, value)
                keys = [unit.key for unit in settings.units(core.Ctx(core.Roots(), ROOT, "preview"))]
                self.assertNotIn("inbox-live", keys)
                self.assertNotIn("live-calls", keys)
                self.assertIn("browser-jobs", keys)

    def test_live_calls_go_only_to_an_inbox_that_runs(self):
        for more, runs in (("", False), (', "LISTEN"', True), (', "WATCH"', True), (', "INBOX"', True)):
            with self.subTest(more=more):
                self.fresh()
                self.put("config/roles.toml", f'desks = ["ROUTE", "DECIDE", "AUTH"{more}]\n')
                keys = [unit.key for unit in settings.units(core.Ctx(core.Roots(), ROOT, "preview"))]
                self.assertEqual(("inbox-live" in keys, "live-calls" in keys), (runs, runs))

    def test_without_a_pr_sweep_nothing_is_turned_on(self):
        for text in (None, '{"sources": []}', '{"prSweep": null}'):
            with self.subTest(text=text):
                self.fresh()
                if text:
                    self.put("state/watch.json", text)
                self.run_it()
                self.assertEqual(fleet_pr_lanes.setup().state, "off")
                self.assertFalse(self.path("state/pr-loops.json").exists())

    def test_comments_order_and_strings_stay(self):
        text = ('{\n  // "prSweep": {"old": 1}\n  "note": "\\"prSweep\\": {",\n'
                '  "prSweep": {\n    // often\n    "everyMin": 15\n  }\n}\n')
        toml = "# top\n\n[ switches ] # mine\nchat = false"
        self.put("state/watch.json", text)
        self.put("config/inbox.toml", toml)
        self.run_it()
        new = self.path("state/watch.json").read_text()
        for line in text.split("\n"):
            self.assertIn(line.strip(), new)
        self.assertEqual(fleet_pr_lanes.setup().state, "on")
        self.assertIn("# top\n\n[ switches ] # mine\n", self.path("config/inbox.toml").read_text())
        self.run_it(rollback=True)
        self.assertEqual(self.path("state/watch.json").read_text(), text)
        self.assertEqual(self.path("config/inbox.toml").read_text(), toml)

    def test_rollback_keeps_what_came_later(self):
        self.put("state/watch.json", {"prSweep": {"everyMin": 15}})
        self.run_it()
        nudge = self.get("state/live-nudge.json")
        self.put("state/live-nudge.json", {**nudge, "glob": "~/calls/*"})
        self.put("config/browser-jobs.json", {"enabled": False})
        self.run_it(rollback=True)
        self.assertEqual(self.get("state/live-nudge.json"), {"glob": "~/calls/*"})
        self.assertEqual(self.get("config/browser-jobs.json"), {"enabled": False})

    def test_unreadable_settings_refuse_with_their_path(self):
        for name, text in (("config/browser-jobs.json", "{"), ("state/pr-poller/schedule.json", "[]"),
                           ("state/watch.json", "{"), ("config/inbox.toml", "[switches\n"),
                           ("state/live-nudge.json", "[]")):
            with self.subTest(name=name):
                self.fresh()
                self.put(name, text)
                before = self.files()
                with self.assertRaisesRegex(core.Refusal, os.path.basename(name)):
                    self.run_it()
                self.assertEqual(self.files(), before)


class RetiredDesksInRoles(Case):
    """Issue #620: the move takes the desks 1.0 retired out of roles.toml's desks line, and the same desks start."""
    modules = ("fleet_migration_settings:roles_units",)

    def roles(self):
        return self.path("config/roles.toml").read_text()

    def plan(self):
        return settings.roles_units(core.Ctx(core.Roots(), ROOT, "preview"))

    def test_retired_names_go_with_a_note_a_backup_and_a_rollback(self):
        text = ('# my fleet\ncost_tag = "x"\ndesks = ["ROUTE", "DECIDE", "AUTH", "WATCH", "LEARN", "BROWSE", "LISTEN"]'
                '  # the 0.x set\n\n[cli]\ndesks = "claude"  # not this desks\n')
        self.put("config/roles.toml", text)
        out = self.run_it()
        self.assertEqual(self.roles(), text.replace('"WATCH", "LEARN", "BROWSE", "LISTEN"', '"INBOX"'))
        saved = self.state / "migration-1.0/units/roles-desks/roles.toml"
        self.assertEqual(saved.read_text(), text)
        self.assertEqual(oct(saved.stat().st_mode & 0o777), "0o600")
        self.assertIn(f"migration: roles.toml desks: took out WATCH, LEARN, BROWSE, LISTEN, retired in 1.0; INBOX takes the "
                      f"place of WATCH and LISTEN, so the same desks start; the earlier file is {saved}\n", out)
        self.assertEqual(self.plan(), [])
        self.run_it(rollback=True)
        self.assertEqual(self.roles(), text)

    def test_only_live_desks_is_left_byte_for_byte(self):
        for text in (None, 'cost_tag = "x"\n', 'desks = ["ROUTE", "DECIDE", "AUTH", "OUTBOX", "INBOX"]  # mine\n',
                     "desks = [ 'route','decide' ,]\r\n[cli]\ndesks = \"claude\"\n"):
            with self.subTest(text=text):
                self.fresh()
                if text is not None:
                    self.put("config/roles.toml", text)
                self.assertEqual(self.plan(), [])
                before = self.files()
                out = self.run_it()
                self.assertEqual(self.files(), before)
                self.assertNotIn("roles.toml", out)

    def test_the_same_desks_start(self):
        retired = importlib.import_module("fleet_desks_retired")
        cases = (('["ROUTE", "DECIDE", "WATCH"]', '["ROUTE", "DECIDE", "INBOX"]'),
                 ('["ROUTE", "DECIDE", "LISTEN", "AUTH"]', '["ROUTE", "DECIDE", "INBOX", "AUTH"]'),
                 ('["ROUTE", "LEARN", "DECIDE", "BROWSE"]', '["ROUTE", "DECIDE"]'),
                 ('["INBOX", "ROUTE", "WATCH", "DECIDE", "LISTEN"]', '["INBOX", "ROUTE", "DECIDE"]'),
                 ("[ 'route', 'decide', 'learn', 'watch', ]", "[ 'route', 'decide', 'INBOX', ]"),
                 ('["ROUTE","DECIDE","BROWSE"]', '["ROUTE", "DECIDE"]'))
        for line, wanted in cases:
            for off in ({}, {"INBOX": {}}):
                with self.subTest(line=line, off=off):
                    self.fresh()
                    self.put("state/desks-off.json", off)
                    self.put("config/roles.toml", f"desks = {line}\n")
                    roles = importlib.import_module("fleet_roles")
                    before = roles.load(warn=False)[0]["desks"]
                    self.run_it()
                    self.assertEqual(self.roles(), f"desks = {wanted}\n")
                    after = roles.load(warn=False)[0]["desks"]
                    self.assertFalse(set(after) & set(retired.RETIRED))
                    self.assertEqual(retired.inbox_runs(after, off), retired.inbox_runs(before, off))
                    self.assertEqual(set(after) - {"INBOX"}, set(before) - set(retired.RETIRED) - {"INBOX"})

    def test_a_line_the_human_changed_since_is_theirs(self):
        text = 'desks = ["ROUTE", "DECIDE", "WATCH"]\n'
        self.put("config/roles.toml", text)
        self.run_it()
        self.put("config/roles.toml", 'desks = ["ROUTE", "DECIDE", "AUTH"]\n')
        self.run_it(rollback=True)  # not refused: the undo leaves their line
        self.assertEqual(self.roles(), 'desks = ["ROUTE", "DECIDE", "AUTH"]\n')

    def test_a_roles_file_elsewhere_is_left_alone(self):
        elsewhere = self.path("other/roles.toml")
        elsewhere.write_text('desks = ["ROUTE", "DECIDE", "WATCH"]\n')
        self.put("config/roles.toml", 'desks = ["ROUTE", "DECIDE", "WATCH"]\n')
        with mock.patch.dict(os.environ, {"FLEET_ROLES_FILE": str(elsewhere)}):
            self.assertEqual(self.plan(), [])

    def test_a_file_the_check_refuses_refuses_the_move(self):
        self.put("config/roles.toml", 'desks = ["ROUTE", "WATCH"]\n')  # DECIDE is required
        with self.assertRaisesRegex(core.Refusal, "fleet roles check"):
            self.plan()

    def test_roles_show_flags_what_is_left(self):
        roles = importlib.import_module("fleet_roles")
        for line, flagged, hint in (('["ROUTE", "DECIDE", "LEARN", "WATCH"]', ["WATCH", "LEARN"], True),
                                    ('["ROUTE", "DECIDE", "INBOX", "LISTEN"]', ["LISTEN"], False),
                                    ('["ROUTE", "DECIDE", "INBOX"]', [], False)):
            with self.subTest(line=line):
                self.put("config/roles.toml", f"desks = {line}\n")
                out = io.StringIO()
                with redirect_stdout(out):
                    roles.main(["show"])
                self.assertEqual(roles.show()["desksRetired"], flagged)
                text = out.getvalue()
                self.assertEqual("desks: RETIRED " + ", ".join(flagged) in text, bool(flagged))
                self.assertEqual("put INBOX in" in text, hint)
        self.path("config/roles.toml").unlink()
        self.assertEqual(roles.show()["desksRetired"], [])  # the kit default is not the human's line

    def test_night_desks_lose_the_retired_desks_and_get_no_inbox(self):
        """Issue #587's acceptance: night_desks = ["LISTEN", "OUTBOX"] lists only OUTBOX after the move."""
        text = 'cost_tag = "x"\nnight_desks = ["LISTEN", "OUTBOX"]  # quiet hours\n'
        self.put("config/roles.toml", text)
        self.assertEqual([u.label for u in self.plan()], ["take LISTEN out of roles.toml's night_desks line"])
        out = self.run_it()
        self.assertEqual(self.roles(), 'cost_tag = "x"\nnight_desks = ["OUTBOX"]  # quiet hours\n')
        saved = self.state / "migration-1.0/units/roles-night-desks/roles.toml"
        self.assertEqual(saved.read_text(), text)
        self.assertIn(f"migration: roles.toml night_desks: took out LISTEN, retired in 1.0; the earlier file is {saved}\n",
                      out)
        self.assertEqual(self.plan(), [])
        self.run_it(rollback=True)
        self.assertEqual(self.roles(), text)

    def test_both_lines_in_one_move_and_one_rollback(self):
        text = 'desks = ["ROUTE", "DECIDE", "WATCH"]\nnight_desks = ["WATCH", "LEARN"]\n'
        self.put("config/roles.toml", text)
        self.assertEqual([u.key for u in self.plan()], ["roles-desks", "roles-night-desks"])
        self.run_it()
        # an emptied night_desks line stays: [] is no night desks, as the retired names did nothing on 1.x
        self.assertEqual(self.roles(), 'desks = ["ROUTE", "DECIDE", "INBOX"]\nnight_desks = []\n')
        night = importlib.import_module("fleet_night")
        self.assertEqual(night.night_desks(), ([], "roles.toml night_desks"))
        self.run_it(rollback=True)
        self.assertEqual(self.roles(), text)

    def test_roles_check_warns_and_names_who_took_over(self):
        """Issue #587's acceptance: the check warns for each retired desk in either line, and the file stays valid."""
        roles = importlib.import_module("fleet_roles")
        self.put("config/roles.toml", 'desks = ["ROUTE", "DECIDE", "WATCH", "BROWSE", "LISTEN"]\n'
                                      'night_desks = ["LISTEN", "OUTBOX"]\n')
        ok, lines = roles.check()
        self.assertTrue(ok, lines)
        warns = [ln.split(": ", 1)[1] for ln in lines if "WARN" in ln]
        self.assertEqual([w.split(" is retired")[0] for w in warns],
                         ["key desks: WARN WATCH", "key desks: WARN BROWSE", "key desks: WARN LISTEN",
                          "key night_desks: WARN LISTEN"])
        for w, who in zip(warns, ("pr-loop lanes", "worker lanes", "INBOX", "INBOX")):
            self.assertIn("(" + who, w)
        self.put("config/roles.toml", 'desks = ["ROUTE", "DECIDE", "INBOX"]\nnight_desks = ["OUTBOX"]\n')
        self.assertEqual(roles.check(), (True, [f"{roles.path()}: valid"]))

    def test_the_kit_night_desks_keep_an_old_desk_the_fleet_still_runs(self):
        night = importlib.import_module("fleet_night")
        self.put("state/roster.json", {"ROUTE": {}, "INBOX": {}})  # a 1.x fleet
        self.assertEqual(night.night_desks(), (["OUTBOX"], "kit"))
        self.put("state/roster.json", {"ROUTE": {}, "WATCH": {"name": "WATCH", "role": "watch", "mode": "desk"}})
        self.assertEqual(night.night_desks(), (["OUTBOX", "WATCH"], "kit"))  # not moved yet: down at night, as on 0.x
        self.put("state/desks-off.json", {"WATCH": {"retired": True, "prior": None}})
        self.assertEqual(night.night_desks(), (["OUTBOX"], "kit"))


class CommandSourceNotice(Case):
    """1.x runs no WATCH command source: the move names each one it leaves behind, in the plan and at the end."""
    RENEW = {"name": "auth-expiry", "kind": "command", "argv": ["fleet", "auth", "renew", "--events"]}
    OTHER = {"name": "replay", "kind": "command", "argv": ["cat", "events.jsonl"]}
    FEED = {"name": "github", "kind": "github"}

    def notices(self, text):
        return [line for line in text.splitlines() if "NOTICE" in line]

    def test_each_command_source_gets_a_notice_before_and_after_the_move(self):
        self.put("state/watch.json", {"sources": [self.FEED, self.RENEW, self.OTHER]})
        for mode in ({"dry_run": True}, {}):
            with self.subTest(mode=mode):
                lines = self.notices(self.run_it(**mode))
                self.assertEqual(len(lines), 2, lines)
                renew, other = lines
                self.assertIn("watch.json source 'auth-expiry' (command: fleet)", renew)
                self.assertIn("1.x does not run WATCH command sources", renew)
                self.assertIn('[wake] auth = "expiry" in roles.toml', renew)
                self.assertIn("source 'replay' (command: cat)", other)
                self.assertNotIn("events.jsonl", other)
                self.assertNotIn("[wake]", other)
        self.assertEqual(self.run_it(dry_run=True), "")  # moved: nothing is planned, so nothing is said again

    def test_no_argument_of_a_command_source_is_printed(self):
        """An argument can be a secret: the notice names the program and nothing after it."""
        secrets = ("fake-bearer-4f1c9e", "fake-token-7d2a0b", "fake-env-91ce3d", "fake-env-list-5b7e2a")
        leaky = {"name": "api", "kind": "command",
                 "argv": ["/usr/bin/curl", "-H", f"Authorization: Bearer {secrets[0]}", f"--token={secrets[1]}"]}
        # A string argv the runner would refuse: its first word is an env assignment.
        stringy = {"name": "env", "kind": "command", "argv": f"GH_TOKEN={secrets[2]} fleet auth renew --events"}
        listy = {"name": "envlist", "kind": "command", "argv": [f"GH_TOKEN={secrets[3]}", "fleet", "auth", "renew"]}
        self.put("state/watch.json", {"sources": [leaky, stringy, listy]})
        for mode in ({"dry_run": True}, {}):
            with self.subTest(mode=mode):
                err = io.StringIO()
                with redirect_stderr(err):
                    out = self.run_it(**mode)
                for secret in secrets:  # first: on the old notice this is the line that fails
                    self.assertNotIn(secret, out + err.getvalue())
                self.assertNotIn("Bearer", out)
                self.assertIn("source 'api' (command: curl)", out)
                self.assertIn("source 'env' (command);", out)
                self.assertIn("source 'envlist' (command);", out)

    def test_a_box_without_command_sources_gets_none(self):
        self.put("state/watch.json", {"sources": [self.FEED]})
        for mode in ({"dry_run": True}, {}):
            with self.subTest(mode=mode):
                out = self.run_it(**mode)
                self.assertTrue(out, "the move must still run, or the test sees nothing")
                self.assertEqual(self.notices(out), [])


class OutboxSendNotice(Case):
    """Issue #593: a 0.x outbox.json that sends is copied by 1.x until it has the 1.x keys and a command that reads
    the send-time receipt. The move names what to set, in the plan and at the end, and leaves the file alone."""
    OLD_SCRIPT = ('import json, sys\nrow = json.load(open(sys.argv[2]))\n'
                  'if row["state"] != "staged":\n    sys.exit(1)\n')

    def notices(self, text):
        return [line for line in text.splitlines() if "NOTICE" in line and "outbox.json" in line]

    def example(self, name="outbox.example.json"):
        return json.loads((ROOT / "docs" / name).read_text())

    def check(self, cfg, *expected, absent=()):
        for mode in ({"dry_run": True}, {}):
            with self.subTest(mode=mode):
                self.fresh()  # a moved box plans nothing, so each mode starts from a 0.x box
                self.put("config/outbox.json", cfg)
                before = self.path("config/outbox.json").read_text()
                lines = self.notices(self.run_it(**mode))
                if not expected:
                    self.assertEqual(lines, [])
                    continue
                self.assertEqual(len(lines), 1, lines)
                for text in expected:
                    self.assertIn(text, lines[0])
                for text in absent:
                    self.assertNotIn(text, lines[0])
                self.assertEqual(self.path("config/outbox.json").read_text(), before)

    def test_the_0x_whosaid_example_with_sending_on_gets_the_keys_named(self):
        cfg = {"adapter": {"format": "whosaid", "list": ["whosaid", "drafts", "list", "--all", "--json"],
                           "stage": ["whosaid", "drafts", "stage", "{id}"]},
               "send": {"enabled": True, "command": ["whosaid", "drafts", "send", "{id}", "--approval-file",
                                                     "{approval_file}"], "unconfirmed_exit": [3]}}
        # The whosaid format reads `whosaid drafts show ID --json` when adapter.show is unset (#593).
        self.check(cfg, "1.x copies every draft by hand until you set send.snapshot to true",
                   "set switches.teams to true", "WHOSAID_DRAFTS_SEND=1", "docs/outbox.example.json",
                   absent=("adapter.show",))

    def test_a_0x_send_script_is_named_and_must_be_ported(self):
        scratch = tempfile.TemporaryDirectory(prefix="fleet-engine-script-")  # outlives fresh()
        self.addCleanup(scratch.cleanup)
        script = Path(scratch.name) / "send-0x.py"
        script.write_text(self.OLD_SCRIPT)
        cfg = {"send": {"enabled": True, "command": ["python3", str(script), "{id}", "{approval_file}"]}}
        self.check(cfg, "set send.snapshot to true", "(python3, send-0x.py)", "delivery-unclear, not staged",
                   "before you set send.snapshot", absent=(scratch.name,))
        cfg["send"]["snapshot"] = True
        cfg["switches"] = {"teams": True}
        self.check(cfg, "its send command still reads the 0.x approval file or wants the draft staged",
                   "refuses every send", absent=("until you set",))

    def test_a_secret_in_the_command_is_never_printed(self):
        cfg = {"send": {"enabled": True, "command": ["env", "TOKEN=fake-secret-6e1d", "/opt/bin/sender",
                                                     "--key=fake-secret-6e1d", "{id}"]}}
        self.check(cfg, "set send.snapshot to true", "(sender)", absent=("fake-secret-6e1d", "/opt/bin"))

    def test_1x_ready_or_sending_off_or_no_file_gets_none(self):
        on = self.example()
        on["send"]["enabled"], on["switches"]["teams"] = True, True
        ledger = self.example("outbox.whosaid-ledger.example.json")
        ledger["send"]["enabled"], ledger["switches"]["teams"] = True, True
        for cfg in (on, ledger, self.example(), {"send": {"enabled": False, "command": ["x"]}}, None):
            with self.subTest(cfg=cfg):
                if cfg is None:
                    self.path("config/outbox.json").unlink(missing_ok=True)
                    self.assertEqual(self.notices(self.run_it(dry_run=True)), [])
                else:
                    self.check(cfg)

    def test_an_unreadable_file_says_it_cannot_check(self):
        self.put("config/outbox.json", "{")
        self.assertIn("can't check outbox.json", "\n".join(self.notices(self.run_it(dry_run=True))))


if __name__ == "__main__":
    unittest.main(verbosity=2)
