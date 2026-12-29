#!/usr/bin/env python3
"""The roster lock (issue #1114): one system lock that a dead holder can't leave behind, bash and Python writers alike,
and a plain file at roster.lock.d, only while a write runs, that keeps writers of an older kit waiting.

The old writers here are the real code of two older releases, read from git. Temp state only: no tmux, no live fleet.
"""
import fcntl
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
OLD = ("v1.0.49", "v1.0.20")
HOLD_JQ = """#!/bin/sh
# test shim: a bash writer stops here, inside its write, until $HOLD.go is there
if [ -n "${HOLD:-}" ]; then echo $$ > "$HOLD.tmp"; mv "$HOLD.tmp" "$HOLD"; while [ ! -e "$HOLD.go" ]; do sleep 0.05; done; fi
exec "$REAL_JQ" "$@"
"""
HOLD_PY = """
import json, os, sys, time
sys.path.insert(0, sys.argv[1]); import fleet_roster as r
def hold(d):
    h = os.environ.get("HOLD")
    if h:
        open(h + ".tmp", "w").write(str(os.getpid())); os.rename(h + ".tmp", h)
        while not os.path.exists(h + ".go"): time.sleep(0.05)
    d[sys.argv[2]] = json.loads(sys.argv[3]); return d
try: r.update(hold)
except (r.RosterLockTimeout, r.RosterUnreadable) as e: sys.exit("FAIL %s; not written" % e)
"""
BASH = 'die() { printf "FAIL %s\\n" "$*" >&2; exit 1; }; . "$1/fleet_roster.sh"; roster_merge "$2" "$3"'


def wait_for(what, secs=20):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError("waited %ss in vain" % secs)


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # a script's background job (`run_all.py ... &`) ignores INT and QUIT, and so would every command started here
        for sig, normal in ((signal.SIGINT, signal.default_int_handler), (signal.SIGQUIT, signal.SIG_DFL)):
            if signal.getsignal(sig) == signal.SIG_IGN:
                signal.signal(sig, normal)
                cls.addClassCleanup(signal.signal, sig, signal.SIG_IGN)
        cls.kits = pathlib.Path(tempfile.mkdtemp(prefix="fleet-test-one-lock-kits."))
        cls.addClassCleanup(shutil.rmtree, cls.kits, True)
        cls.libs = {"new": ROOT / "lib"}
        for tag in OLD:
            lib = cls.kits / tag / "lib"
            lib.mkdir(parents=True)
            for name in ("lib/fleet_roster.sh", "lib/fleet_roster.py", "lib/fleet_update_migration.py", "VERSION"):
                got = subprocess.run(["git", "-C", str(ROOT), "show", "%s:%s" % (tag, name)], capture_output=True)
                if got.returncode:
                    raise AssertionError("%s is not in this clone (fetch the tags): %s" % (tag, got.stderr.decode()))
                (cls.kits / tag / name).write_bytes(got.stdout)
            cls.libs[tag] = lib

    def setUp(self):
        self.t = pathlib.Path(tempfile.mkdtemp(prefix="fleet-test-one-lock."))
        self.addCleanup(shutil.rmtree, self.t, True)
        self.state = self.t / "state"
        self.state.mkdir()
        self.roster, self.fence, self.lock = (self.state / n for n in ("roster.json", "roster.lock.d", "roster.lock"))
        self.roster.write_text('{"SEED": {"n": 1}}')
        self.shim = self.t / "shim"
        self.shim.mkdir()
        (self.shim / "jq").write_text(HOLD_JQ)
        (self.shim / "jq").chmod(0o755)
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        for p in self.procs:
            for sig in (signal.SIGCONT, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
            p.communicate()

    def env(self, **more):
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX", "HOLD"))}
        keep.update(FLEET_STATE=str(self.state), STATE=str(self.state), ROSTER=str(self.roster), HOME=str(self.t),
                    REAL_JQ=shutil.which("jq"), PATH="%s:%s" % (self.shim, os.environ["PATH"]),
                    FLEET_ROSTER_LOCK_TIMEOUT="20", FLEET_ROSTER_LOCK_NOPID_SECS="1")
        keep.update({k: str(v) for k, v in more.items()})
        return keep

    def start(self, lang, row, kit="new", closed="", **env):
        if kit != "new":
            env.setdefault("FLEET_ROSTER_LOCK", "mkdir")  # what an older kit does on a Mac
        lib = str(self.libs[kit])
        cmd = ["bash", "-c", BASH, "_", lib, row, '{"n": 1}'] if lang == "bash" else [sys.executable, "-B", "-c", HOLD_PY, lib, row, '{"n": 1}']
        if closed:  # e.g. "<&- 2>&-": a command started without these streams
            cmd = ["bash", "-c", 'exec "$@" ' + closed, "_"] + cmd
        p = subprocess.Popen(cmd, env=self.env(**env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
        self.procs.append(p)
        return p

    def write(self, lang, row, kit="new", **env):
        p = self.start(lang, row, kit, **env)
        out, err = p.communicate(timeout=60)
        return p.returncode, out + err

    def holder(self, lang, row, kit="new", **env):
        """A writer stopped inside its write. (process, go)"""
        mark = self.t / ("hold-" + row)
        p = self.start(lang, row, kit, HOLD=mark, **env)
        wait_for(lambda: mark.exists() or p.poll() is not None)
        self.assertIsNone(p.poll(), "the holder ended early")
        return p, lambda: pathlib.Path(str(mark) + ".go").touch()

    def rows(self):
        return set(json.loads(self.roster.read_text()))

    def ok(self, got):
        self.assertEqual(got[0], 0, got[1])

    def busy(self, got):
        self.assertNotEqual(got[0], 0)
        self.assertRegex(got[1], r"could not lock .*roster\.json within 1s.*not written")


LANGS = ("bash", "python")


class OneHolder(Case):
    def test_killed_holder_leaves_nothing_to_wait_for(self):
        for lang in LANGS:
            with self.subTest(lang):
                p, _ = self.holder(lang, "dead-" + lang)
                self.assertTrue(self.fence.is_file(), "a write in progress shows as a file")
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                self.assertTrue(self.fence.is_file(), "control: kill -9 leaves the file")
                for nxt in LANGS:
                    began = time.monotonic()
                    self.ok(self.write(nxt, "after-%s-%s" % (lang, nxt)))
                    self.assertLess(time.monotonic() - began, 5)
                self.assertFalse(os.path.lexists(self.fence), "the next write cleared it")
                self.assertNotIn("dead-" + lang, self.rows())

    def test_frozen_holder_keeps_it_and_finishes(self):
        for lang in LANGS:
            with self.subTest(lang):
                p, go = self.holder(lang, "ice-" + lang)
                os.killpg(p.pid, signal.SIGSTOP)
                for other in LANGS:
                    self.busy(self.write(other, "early", FLEET_ROSTER_LOCK_TIMEOUT=1))
                go()
                os.killpg(p.pid, signal.SIGCONT)
                self.assertEqual(p.wait(30), 0)
                self.assertIn("ice-" + lang, self.rows())
                self.assertNotIn("early", self.rows())

    def test_lock_file_removed_while_held(self):
        for lang in LANGS:
            with self.subTest(lang):
                p, go = self.holder(lang, "h-" + lang)
                self.lock.unlink()
                for other in LANGS:
                    self.busy(self.write(other, "second", FLEET_ROSTER_LOCK_TIMEOUT=1))
                go()
                self.assertEqual(p.wait(30), 0)
                self.assertNotIn("second", self.rows())

    def test_child_of_a_killed_holder_keeps_the_lock_until_it_ends(self):
        p, go = self.holder("bash", "gone")
        child = int((self.t / "hold-gone").read_text())
        for pid in [int(x) for x in subprocess.run(["pgrep", "-g", str(p.pid)], capture_output=True, text=True).stdout.split()]:
            if pid != child:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:  # the shim's sleep had just ended
                    pass
        self.busy(self.write("python", "early", FLEET_ROSTER_LOCK_TIMEOUT=1))
        go()
        self.ok(self.write("python", "later"))
        self.assertEqual(self.rows(), {"SEED", "later"})

    def test_nothing_that_stays_up_holds_the_lock(self):
        (self.roster).unlink()  # the first write also starts the program that records the 1.x start
        for lang in LANGS:
            self.ok(self.write(lang, "first-" + lang))
            for path in (self.lock, self.state):
                fd = os.open(path, os.O_RDONLY)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises when anything still has it
                os.close(fd)

    def test_stop_signals_leave_no_file(self):
        for lang in LANGS:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
                with self.subTest(lang=lang, sig=sig.name):
                    p, go = self.holder(lang, "%s-%s" % (lang, sig.name))
                    os.killpg(p.pid, sig)
                    go()
                    self.assertNotEqual(p.wait(30), 0)
                    wait_for(lambda: not os.path.lexists(self.fence), 5)
                    json.loads(self.roster.read_text())

    def test_a_stop_signal_while_the_file_is_removed_leaves_no_file(self):
        """Ctrl-C goes to every program of the command, so to rm as well."""
        for sig in ("TERM", "INT", "HUP", "QUIT"):
            with self.subTest(sig):
                (self.shim / "rm").write_text('#!/bin/sh\ncase "$*" in *roster.lock.d) kill -%s 0; : > "%s" ;; esac\nexec /bin/rm "$@"\n'
                                              % (sig, self.t / ("sent-" + sig)))
                (self.shim / "rm").chmod(0o755)
                self.write("bash", "s-" + sig)
                wait_for(lambda: not os.path.lexists(self.fence), 5)
                self.assertTrue((self.t / ("sent-" + sig)).exists(), "control: the signal was sent")

    def test_a_command_killed_while_it_waits_writes_nothing_later(self):
        for sig in (signal.SIGKILL, signal.SIGTERM):
            with self.subTest(sig.name):
                p, go = self.holder("python", "first-" + sig.name)
                late = self.start("bash", "late-" + sig.name, FLEET_ROSTER_LOCK_TIMEOUT=30)
                time.sleep(0.5)  # a waiter shows nothing we could poll; too early only makes this pass more easily
                self.assertIsNone(late.poll(), "control: it waits")
                late.send_signal(sig)  # to that one process, not to its group
                late.wait(10)
                wait_for(lambda: not self.alive(late.pid), 5)
                go()
                self.assertEqual(p.wait(30), 0)
                self.ok(self.write("bash", "next-" + sig.name))
                self.assertNotIn("late-" + sig.name, self.rows())
                self.assertFalse(os.path.lexists(self.fence))

    def alive(self, pgid):
        """Is anything of this process group left?"""
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True

    def test_a_killed_write_does_not_keep_its_command_waiting(self):
        """kill -9 to the write's own shell while a slow jq runs: the command fails at once, the lock stays until jq ends."""
        p, go = self.holder("bash", "h")
        jq = int((self.t / "hold-h").read_text())
        shell = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(jq)], capture_output=True, text=True).stdout)
        self.assertNotEqual(shell, p.pid, "control: the write has a shell of its own")
        os.kill(shell, signal.SIGKILL)
        self.assertNotEqual(p.wait(10), 0)
        self.busy(self.write("python", "early", FLEET_ROSTER_LOCK_TIMEOUT=1))
        go()
        self.ok(self.write("python", "next"))

    def test_a_signal_just_before_the_file_is_made_leaves_no_signal_blocked(self):
        got = subprocess.run([sys.executable, "-B", "-c", """
import signal, sys
sys.path.insert(0, sys.argv[1]); import fleet_roster as r
real = signal.pthread_sigmask
def late(how, sigs):
    out = real(how, sigs)
    if how == signal.SIG_BLOCK and sigs: raise KeyboardInterrupt  # what Python does with a signal it had already seen
    return out
signal.pthread_sigmask = late
try: r.merge("X", {}); print("written")
except KeyboardInterrupt: print("stopped", sorted(real(signal.SIG_BLOCK, [])))
""", str(ROOT / "lib")], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(got.stdout, "stopped []\n", got.stderr)
        self.assertFalse(os.path.lexists(self.fence))

    def test_bash_command_started_with_closed_streams(self):
        """The shell gives a new pipe the lowest free number. That must not break a write, or hide that a command was killed."""
        for n in range(1, 8):
            closed = " ".join(c for i, c in enumerate(("<&-", ">&-", "2>&-")) if n >> i & 1)
            with self.subTest(closed, what="writes"):
                self.ok(self.write("bash", "plain-%d" % n, closed=closed))
                self.assertIn("plain-%d" % n, self.rows())
            with self.subTest(closed, what="killed while it waits: writes nothing later"):
                p, go = self.holder("python", "first-%d" % n)
                late = self.start("bash", "late-%d" % n, closed=closed)
                time.sleep(0.5)  # as above
                self.assertIsNone(late.poll(), "control: it waits")
                late.kill()
                late.wait(10)
                time.sleep(0.5)  # the helper looks for its command several times a second
                go()
                self.assertEqual(p.wait(30), 0)
                wait_for(lambda: not self.alive(late.pid), 30)
                self.assertNotIn("late-%d" % n, self.rows())
            with self.subTest(closed, what="its write killed during a slow jq: it ends at once"):
                p, go = self.holder("bash", "slow-%d" % n, closed=closed)
                try:
                    jq = (self.t / ("hold-slow-%d" % n)).read_text().strip()
                    os.kill(int(subprocess.run(["ps", "-o", "ppid=", "-p", jq], capture_output=True, text=True).stdout), signal.SIGKILL)
                    self.assertNotEqual(p.wait(5), 0)
                finally:
                    go()
                    self.ok(self.write("python", "next-%d" % n))

    def test_ctrl_c_while_it_waits_prints_no_traceback(self):
        p, go = self.holder("python", "h")
        q = self.start("bash", "no")
        time.sleep(0.5)
        os.killpg(q.pid, signal.SIGINT)
        out, err = q.communicate(timeout=20)
        self.assertNotEqual(q.returncode, 0)
        self.assertNotIn("Traceback", out + err)
        go()
        self.assertEqual(p.wait(30), 0)

    def test_no_lock_program_is_needed(self):
        for name in ("flock", "lockf", "perl"):
            (self.shim / name).write_text("#!/bin/sh\necho usage >&2\nexit 64\n")
            (self.shim / name).chmod(0o755)
        p, go = self.holder("bash", "h")
        self.busy(self.write("python", "early", FLEET_ROSTER_LOCK_TIMEOUT=1))
        self.busy(self.write("bash", "early", FLEET_ROSTER_LOCK_TIMEOUT=1))
        go()
        self.assertEqual(p.wait(30), 0)
        self.ok(self.write("bash", "later"))

    def test_bash_needs_the_helpers_own_word(self):
        """Going back to an older kit deletes the helper: a command that has loaded its code can still write. A helper
        that is missing, empty or cut off when the code loads means no lock, so no write."""
        lib = self.t / "kit" / "lib"
        shutil.copytree(ROOT / "lib", lib, ignore=shutil.ignore_patterns("__pycache__"))
        helper, whole = lib / "fleet_roster_lock.py", (ROOT / "lib/fleet_roster_lock.py").read_text()
        self.libs["copy"] = lib
        self.addCleanup(self.libs.pop, "copy")
        script = '. "$1/fleet_roster.sh"; rm "$1/fleet_roster_lock.py"; die() { echo "$*" >&2; exit 1; }; roster_merge gone "{}"'
        got = subprocess.run(["bash", "-c", script, "_", str(lib)], env=self.env(), capture_output=True, text=True, timeout=60)
        self.ok((got.returncode, got.stderr))
        self.assertIn("gone", self.rows())
        for what, text in (("missing", None), ("empty", ""), ("cut off", whole[:whole.index("def main(")])):
            with self.subTest(what):
                if text is not None:
                    helper.write_text(text)
                rc, said = self.write("bash", "no", "copy")
                self.assertNotEqual(rc, 0)
                self.assertRegex(said, "the lock helper did not run; not written")
                self.assertNotIn("no", self.rows())
        helper.write_text(whole)
        self.ok(self.write("bash", "yes", "copy"))  # control

    def test_a_shell_killed_as_it_gets_the_lock_leaves_no_file(self):
        fds = [os.open(self.state, os.O_RDONLY), os.open(self.lock, os.O_RDWR | os.O_CREAT)]
        (gone, out), (reads, caller) = os.pipe(), os.pipe()
        os.close(gone)  # nobody reads the helper's word
        for fd in (*fds, reads, caller):
            self.addCleanup(os.close, fd)
        got = subprocess.run([sys.executable, "-ISB", str(ROOT / "lib/fleet_roster_lock.py"), "take", str(self.state), "5", *map(str, fds), str(caller)],
                             env=self.env(), pass_fds=[*fds, caller], stdout=out, stderr=subprocess.PIPE, text=True, timeout=30)
        os.close(out)
        self.assertEqual((got.returncode, got.stderr), (1, ""))
        self.assertFalse(os.path.lexists(self.fence))

    def test_an_error_that_is_not_busy_is_said_at_once(self):
        self.lock.mkdir()
        before = self.roster.read_text()
        for lang in LANGS:
            began = time.monotonic()
            rc, said = self.write(lang, "x")
            self.assertNotEqual(rc, 0)
            self.assertLess(time.monotonic() - began, 10)
            self.assertRegex(said, r"could not lock .*roster\.json: .*(directory|opened).*not written")
            self.assertNotIn("Traceback", said)
        self.assertEqual(self.roster.read_text(), before)
        self.assertFalse(os.path.lexists(self.fence))


class SideBySide(Case):
    def test_the_file_as_a_leftover_and_as_nothing(self):
        for lang in LANGS:
            self.ok(self.write(lang, "none-" + lang))
            self.assertFalse(os.path.lexists(self.fence))
            self.fence.touch()
            os.utime(self.fence, (1, 1))
            began = time.monotonic()
            self.ok(self.write(lang, "left-" + lang))
            self.assertLess(time.monotonic() - began, 5)
            self.assertFalse(os.path.lexists(self.fence))

    def test_a_dead_old_writers_folder_is_taken_over(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        for lang in LANGS:
            for pid in (str(gone.pid), ""):
                with self.subTest(lang=lang, pid=bool(pid)):
                    self.fence.mkdir()
                    if pid:
                        (self.fence / "pid").write_text(pid + "\n")
                    row = "%s-%s" % (lang, bool(pid))
                    rc, said = self.write(lang, row)
                    self.assertEqual(rc, 0, said)
                    self.assertIn("WARN took over", said)
                    self.assertIn(row, self.rows())
                    self.assertFalse(os.path.lexists(self.fence))

    def test_whose_folder_it_is(self):
        """An older kit's rules for its folder (#237, #248, #1053): held means wait, whatever looks odd about it."""
        run = [sys.executable, "-ISB", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import fleet_roster_lock as r; print(r.boot_id())", str(ROOT / "lib")]
        boot = subprocess.run(run, capture_output=True, text=True).stdout.strip()
        self.assertEqual(len(boot), 36, "this boot has a name")
        live, other = str(os.getpid()), "11111111-2222-3333-4444-555555555555"
        gone = subprocess.Popen(["true"])
        gone.wait()
        dead = str(gone.pid)
        cases = [  # what is in the folder, and the live owner that still holds it
            ("a live pid, no note", {"pid": live}, live),
            ("a live pid, this boot", {"pid": live, "boot.%s.%s" % (live, boot): ""}, live),
            ("a live pid, both boots", {"pid": live, "boot.%s.%s" % (live, boot): "", "boot.%s.%s" % (live, other): ""}, live),
            ("a live pid, a note that is no boot", {"pid": live, "boot.%s.x" % live: ""}, live),
            ("a live owner's pid in a taker's claim", {"claim.1.1": live}, live),
            ("a later program has the pid", {"pid": live, "boot.%s.%s" % (live, other): ""}, None),
            ("a dead owner's pid in a claim", {"claim.1.1": dead}, None),
            ("a dead pid and a dead claim", {"pid": dead, "claim.1.1": dead}, None),
        ]
        for what, files, holder in cases:
            for lang in LANGS:
                with self.subTest(what, lang=lang):
                    self.fence.mkdir()
                    for name, text in files.items():
                        (self.fence / name).write_text(text)
                    row = "%s %s" % (what, lang)
                    if holder:
                        self.busy(self.write(lang, row, FLEET_ROSTER_LOCK_TIMEOUT=1))
                        self.assertEqual((self.fence / "pid").read_text(), holder)
                        shutil.rmtree(self.fence)
                    else:
                        self.ok(self.write(lang, row))
                        self.assertIn(row, self.rows())
                        self.assertFalse(os.path.lexists(self.fence))

    def in_process(self, code):
        """Run code with the new Python writer as r, its lock as k, and the old folder's path as d."""
        head = "import os, sys; sys.path.insert(0, %r); import fleet_roster as r, fleet_roster_lock as k; d = %r\n" % (str(ROOT / "lib"), str(self.fence))
        got = subprocess.run([sys.executable, "-B", "-c", head + code], env=self.env(FLEET_ROSTER_LOCK_TIMEOUT=2), capture_output=True, text=True, timeout=60)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout.strip()

    def test_an_owner_that_comes_in_after_we_judged_the_dead_one_keeps_it(self):
        """#248: we look again after the rename, and put a live owner's pid back."""
        self.fence.mkdir()
        (self.fence / "pid").write_text("999999")
        said = self.in_process("""
real, met = os.rename, []
def rename(a, b):
    if a == d + "/pid" and not met:
        met.append(1); open(a, "w").write(str(os.getppid()))
    return real(a, b)
os.rename = rename
try: r.merge("X", {}); print("in")
except r.RosterLockTimeout as e: print("waited", len(met), e)
""")
        self.assertRegex(said, r"^waited 1 .*held by pid %d" % os.getpid())
        self.assertEqual((self.fence / "pid").read_text(), str(os.getpid()))
        self.assertNotIn("X", self.rows())
        shutil.rmtree(self.fence)

    def test_an_old_claim_with_our_own_pid_goes(self):
        """#1053: a claim from before the last start of the computer that has the pid we have now is nobody's."""
        self.fence.mkdir()
        said = self.in_process("""
me = str(os.getpid())
open(d + "/claim.1.1", "w").write(me); open(d + "/boot." + me + ".11111111-2222-3333-4444-555555555555", "w").close()
print(k.OldFolder(d).install(), sorted(n.split(".")[0] for n in os.listdir(d)))
""")
        self.assertEqual(said, "True ['boot', 'pid']")
        shutil.rmtree(self.fence)

    def test_the_dialog_watcher_loads_the_older_kits_code_after_going_back(self):
        """The kit up to v1.0.49 has no lib/fleet_roster_lock.py. Gone for one look only: an update half way through."""
        lib = self.t / "kit" / "lib"
        shutil.copytree(ROOT / "lib", lib, ignore=shutil.ignore_patterns("__pycache__"))
        code = """
import os, sys, time
lib, back = sys.argv[1], sys.argv[2] == "back"; helper = lib + "/fleet_roster_lock.py"
sys.path.insert(0, lib); import fleet_account_dialog as a
class Reloaded(Exception): pass
def ex(*x): raise Reloaded
a.os.execve, a.watches_on, a.scan, a.fleet_table.pending = ex, lambda: True, lambda on: [], lambda: None
n = [0]
def sleep(s):
    n[0] += 1
    if n[0] == 2: os.rename(helper, helper + ".x")
    if n[0] == 3 and not back: os.rename(helper + ".x", helper)
    if n[0] > 20: raise SystemExit("no reload")
a.time.sleep = sleep
try: a.run(poll=0.01)
except Reloaded: print("reloaded at look", n[0])
"""
        for how, want in (("back", (0, "reloaded at look 3\n")), ("half", (1, ""))):
            with self.subTest(how):
                got = subprocess.run([sys.executable, "-B", "-c", code, str(lib), how], env=self.env(), capture_output=True, text=True, timeout=60)
                self.assertEqual((got.returncode, got.stdout), want, got.stderr)
                if how == "back":
                    os.rename(lib / "fleet_roster_lock.py.x", lib / "fleet_roster_lock.py")

    def test_a_dead_folder_met_by_old_and_new_writers_together(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        for n in range(3):
            self.fence.mkdir()
            (self.fence / "pid").write_text("%d\n" % gone.pid)
            ps = [(row, self.start(lang, row, kit)) for lang in LANGS for kit in ("new", "new", OLD[0])
                  for row in ["%d-%s-%s-%d" % (n, lang, kit, len(self.procs))]]
            for row, p in ps:
                self.assertEqual(p.wait(60), 0, p.stderr.read())
            self.assertLessEqual({row for row, _ in ps}, self.rows())
            self.assertFalse(os.path.lexists(self.fence))

    def test_a_live_old_writer_is_waited_for(self):
        for kit in OLD:
            for old in LANGS:
                for new in LANGS:
                    with self.subTest(kit=kit, old=old, new=new):
                        name = "%s-%s-%s" % (kit, old, new)
                        p, go = self.holder(old, "o" + name, kit)
                        was = os.stat(self.fence).st_ino
                        got = self.write(new, "early", FLEET_ROSTER_LOCK_TIMEOUT=1)
                        self.busy(got)
                        self.assertRegex(got[1], r"held by pid \d+")
                        self.assertEqual(os.stat(self.fence).st_ino, was, "its folder is left alone")
                        q = self.start(new, "n" + name)
                        go()
                        self.assertEqual(p.wait(30), 0)
                        self.assertEqual(q.wait(30), 0, q.stderr.read())
                        self.assertLessEqual({"o" + name, "n" + name}, self.rows())

    def test_an_old_writer_waits_for_a_new_one(self):
        for kit in OLD:
            for old in LANGS:
                for new in LANGS:
                    with self.subTest(kit=kit, old=old, new=new):
                        name = "%s-%s-%s" % (kit, old, new)
                        p, go = self.holder(new, "n" + name)
                        rc, _ = self.write(old, "early", kit, FLEET_ROSTER_LOCK_TIMEOUT=1)
                        self.assertNotEqual(rc, 0)
                        self.assertTrue(self.fence.is_file())
                        q = self.start(old, "o" + name, kit)
                        go()
                        self.assertEqual(p.wait(30), 0)
                        self.assertEqual(q.wait(30), 0, q.stderr.read())
                        self.assertLessEqual({"o" + name, "n" + name}, self.rows())
                        self.assertNotIn("early", self.rows())

    @unittest.skipUnless(shutil.which("flock"), "no flock(1) here")
    def test_an_old_writer_that_uses_flock(self):  # what an older kit does on Linux
        for old in LANGS:
            p, go = self.holder("bash", "n" + old)
            self.assertNotEqual(self.write(old, "early", OLD[0], FLEET_ROSTER_LOCK="flock", FLEET_ROSTER_LOCK_TIMEOUT=1)[0], 0)
            go()
            self.assertEqual(p.wait(30), 0)
            p, go = self.holder(old, "o" + old, OLD[0], FLEET_ROSTER_LOCK="flock")
            self.busy(self.write("python", "early", FLEET_ROSTER_LOCK_TIMEOUT=1))
            go()
            self.assertEqual(p.wait(30), 0)
            self.assertLessEqual({"n" + old, "o" + old}, self.rows())

    def test_all_at_once_no_write_is_lost(self):
        want, bad = {"SEED"}, []

        def run(lang, kit, i):
            for n in range(4):
                row = "%s-%s-%d-%d" % (kit, lang, i, n)
                rc, said = self.write(lang, row, kit, FLEET_ROSTER_LOCK_TIMEOUT=60)
                want.add(row) if rc == 0 else bad.append(said)
        ts = [threading.Thread(target=run, args=(lang, kit, i)) for lang in LANGS for kit in ("new",) + OLD for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(bad, [])
        self.assertEqual(self.rows(), want)
        self.assertEqual(sorted(p.name for p in self.state.iterdir() if p.name.startswith("roster.lock")), ["roster.lock"])


class Leftover(Case):
    def clear(self):
        return subprocess.run([sys.executable, "-ISB", str(ROOT / "lib" / "fleet_roster_lock.py"), "clear", str(self.state)],
                              capture_output=True, text=True, timeout=20)

    def test_clear_takes_only_a_leftover(self):
        self.assertEqual(self.clear().stdout, "")
        self.fence.touch()
        self.assertIn("cleared", self.clear().stdout)
        self.assertFalse(os.path.lexists(self.fence))
        self.fence.mkdir()
        self.assertEqual(self.clear().stdout, "")
        self.assertTrue(self.fence.is_dir(), "an old writer's folder is never the leftover")
        self.fence.rmdir()
        p, go = self.holder("bash", "h")
        got = self.clear()
        self.assertEqual((got.returncode, got.stdout), (0, ""))
        self.assertTrue(self.fence.is_file(), "a write in progress keeps its file")
        go()
        self.assertEqual(p.wait(30), 0)

    def test_the_tick_and_its_timer_run_it(self):
        text = (ROOT / "bin" / "fleet-lifecycle").read_text()
        tick = text[text.index("\ncmd_tick() {"):]
        body = tick[:tick.index("\n}\n")]
        self.assertLess(body.index("fleet_roster_lock.py"), body.index('if [ -n "$hooks_only" ]'), "both kinds of tick run it")


if __name__ == "__main__":
    unittest.main(verbosity=2)
