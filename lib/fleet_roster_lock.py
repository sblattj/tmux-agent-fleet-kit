#!/usr/bin/env python3
"""The lock around every write of $FLEET_STATE/roster.json, for lib/fleet_roster.py and lib/fleet_roster.sh (issue #1114).

A writer takes two system locks, flock(2) on the state folder and on roster.lock in it, in that order. The system drops
them when the last process that has them open ends, so a dead writer never leaves one behind and nobody takes one over.
roster.lock is the lock older kits take on Linux. The folder is locked too because it can't be removed while it is in
use: with roster.lock alone, removing that file during a write would let a second writer in.

Older kits on macOS take a folder, roster.lock.d, as their lock instead. To keep them out, a writer that has the system
locks makes a plain FILE of that name, writes, and removes it before it lets go. So at that path:
  a file    only a writer with the system locks makes one, so one that is there already is from a writer that was
            killed: it is used as it is. `fleet tick` removes it too (clear)
  a folder  an older kit's writer has it: we wait, or take it over the older kits' way when that writer is gone, remove
            it and then make our file. The takeover code here is only for that; no writer of this kit makes the folder
TERM, INT, HUP and QUIT wait until the file is gone, so it takes kill -9, a power cut or a rarer signal to leave it (or
one that ends a program with more threads at once). Local disks only: a network folder may not have these locks.

bash opens the two and passes the open files: `fleet_roster_lock.py take STATE SECS FD FD PIPE` locks them and prints
`locked`, or why not. The locks belong to the open files, so they stay with the shell when this ends. PIPE is where the
command that wants the write reads its result: once nobody reads there, that command was killed and nothing is written
for it any more. This starts on every bash write: keep the imports few.
Python 3.9+ stdlib only.
"""
import errno
import fcntl
import os
import select
import signal
import stat
import sys
import time
if not globals().get("__file__", "<stdin>").startswith("<"):  # as text, the shell that runs it has asked (fleet_roster.sh)
    sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
    import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

STOPS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)


def pause(began):
    """Between two looks. Who has waited for 2 s looks more often, so that newer writers don't keep getting in first."""
    time.sleep(0.01 if time.monotonic() - began < 2 else 0.001)


class RosterLockTimeout(Exception):
    """No lock, so nothing may be written: the wait ran out, or the lock can't be had at all."""


class Unavailable(RosterLockTimeout):
    pass


class CallerGone(Exception):
    """The command that wanted this write was killed."""


def fence_path(state):
    return os.path.join(state, "roster.lock.d")


def seconds(text, default=30.0):
    try:
        got = float(text)
    except (TypeError, ValueError):
        return default
    return got if 0 <= got < float("inf") else default


def failed(state, e):
    return Unavailable("could not lock %s: %s" % (os.path.join(state, "roster.json"), e))


def caller_check(pipe):
    """A function that raises CallerGone once nobody reads the pipe any more."""
    if pipe is None or not stat.S_ISFIFO(os.fstat(pipe).st_mode):
        return lambda: None
    poll = select.poll()
    poll.register(pipe, select.POLLHUP)  # macOS says nothing when no event is asked for

    def check():
        if any(got & (select.POLLERR | select.POLLHUP) for _, got in poll.poll(0)):
            raise CallerGone
    return check


def _flock(fd, began, deadline, check):
    while True:
        check()
        try:
            return fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EINTR):
                raise
        if time.monotonic() >= deadline:
            raise TimeoutError
        pause(began)


def take(state, fds, secs, check=lambda: None):
    """Lock the open files, then make the file. Returns the signal mask to put back once the file is gone."""
    began, old = time.monotonic(), None
    deadline = began + secs
    try:
        for fd in fds:
            _flock(fd, began, deadline, check)
        old = OldFolder(fence_path(state))
        while True:
            check()
            mask, made = signal.pthread_sigmask(signal.SIG_BLOCK, []), False
            try:
                signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)  # a signal from just before can still raise in here
                made = _make_file(old.path)
            finally:
                if not made:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if made:
                return mask
            if old.take_over_if_dead():
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError
            pause(began)
    except TimeoutError:
        pid = old.pid() if old else ""
        raise RosterLockTimeout("could not lock %s within %gs%s" % (
            os.path.join(state, "roster.json"), secs, " (held by pid %s)" % pid if pid else "")) from None
    except OSError as e:
        raise failed(state, e) from e


def _make_file(path):
    """True when our file is at path, new or a killed writer's; False when a folder is there."""
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return True
        except FileExistsError:
            try:
                return not stat.S_ISDIR(os.lstat(path).st_mode)
            except FileNotFoundError:
                pass  # an older writer let go just now


def drop_file(state):
    """Remove our file. Never a folder: unlink refuses one."""
    try:
        os.unlink(fence_path(state))
    except OSError:
        pass


def open_locks(state):
    fds = [os.open(state, os.O_RDONLY)]
    try:
        fds.append(os.open(os.path.join(state, "roster.lock"), os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o666))
    except OSError:
        os.close(fds[0])
        raise
    return fds


class Held:
    """with Held(state, secs): the roster lock is ours. RosterLockTimeout when it can't be had."""

    def __init__(self, state, secs):
        self.state, self.secs = state, secs

    def __enter__(self):
        try:
            os.makedirs(self.state, exist_ok=True)
            self.fds = open_locks(self.state)
        except OSError as e:
            raise failed(self.state, e) from e
        try:
            self.mask = take(self.state, self.fds, self.secs)
        except BaseException:
            self._close()
            raise
        return self

    def __exit__(self, *exc):
        drop_file(self.state)
        self._close()
        signal.pthread_sigmask(signal.SIG_SETMASK, self.mask)

    def _close(self):
        for fd in reversed(self.fds):
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)


def clear(state):
    """Remove the file a killed writer left. True when there was one. A write in progress keeps its file."""
    path = fence_path(state)
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        fds = open_locks(state)
    except OSError:
        return False
    try:
        for fd in fds:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.unlink(path)
        return True
    except OSError:
        return False
    finally:
        for fd in fds:
            os.close(fd)


# ---- an older kit's lock: the folder roster.lock.d with its owner's pid in it ----------------------------------------

def nopid_secs():
    """FLEET_ROSTER_LOCK_NOPID_SECS: whole seconds a folder without a pid waits before a takeover (default 5)."""
    v = os.environ.get("FLEET_ROSTER_LOCK_NOPID_SECS", "")
    return float(int(v)) if v.isdigit() else 5.0


def _name():
    return "%d.%s" % (os.getpid(), os.urandom(6).hex())


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except (OSError, ValueError):
        return ""


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (ValueError, OverflowError, OSError):
        return False
    return True


def _is_boot(text):
    return len(text) == 36 and not text.strip("0123456789ABCDEFabcdef-")


_boot = None


def boot_id():
    """This boot of the computer, or "" when it can't be told. The text older kits put in their notes."""
    global _boot
    if _boot is None:
        got = _read("/proc/sys/kernel/random/boot_id")
        if not got:
            try:  # macOS, no program started under the lock
                import ctypes
                buf, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
                if ctypes.CDLL(None).sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0:
                    got = buf.value.decode("ascii", "replace")
            except (ImportError, OSError, AttributeError, ValueError):
                pass
        _boot = got if _is_boot(got) else ""
    return _boot


class OldFolder:
    """Every rule here is an older kit's, kept so that its writers and ours agree on who has the folder (#237, #248,
    #1053). A takeover happens in place: the one writer whose rename of the dead owner's pid file succeeds links its own
    pid in, so the folder never disappears on the way and no older writer's mkdir slips in."""

    def __init__(self, path):
        self.path, self.pidfile, self.empty_since = path, os.path.join(path, "pid"), None

    def pid(self):
        return _read(self.pidfile)

    def names(self, prefix):
        try:
            return [n for n in os.listdir(self.path) if n.startswith(prefix)]
        except OSError:
            return []

    def holds(self, pid):
        """Does pid still hold it? Owners leave a note boot.<pid>.<boot id>. Notes for this pid that all name other
        boots mean the pid is a later program's, as after a power cut. No note, or one we can't judge, means it holds."""
        if not _pid_alive(pid):
            return False
        pre = "boot.%s." % pid
        notes = [n[len(pre):] for n in self.names(pre)]
        return not notes or not boot_id() or boot_id() in notes or not all(_is_boot(n) for n in notes)

    def install(self):
        """Link a complete pid file of ours to pid, in one step that fails when someone's is there. The boot note goes
        in first. A claim with our pid from an earlier boot goes out, or a waiter would put it back as ours."""
        me, pre = str(os.getpid()), "boot.%d." % os.getpid()
        if not self.holds(me):
            for n in self.names("claim."):
                if _read(os.path.join(self.path, n)) == me:
                    _unlink(os.path.join(self.path, n))
        for n in self.names(pre):
            _unlink(os.path.join(self.path, n))
        tmp = os.path.join(self.path, "own." + _name())
        try:
            if boot_id():
                open(os.path.join(self.path, pre + boot_id()), "w").close()
            with open(tmp, "x") as f:
                f.write(me + "\n")
            os.link(tmp, self.pidfile)
            return True
        except OSError:
            return False
        finally:
            _unlink(tmp)

    def live_claim(self):
        """True when a taker has renamed a live owner's pid file and not put it back yet (it may be frozen): we do."""
        for n in self.names("claim."):
            claim = os.path.join(self.path, n)
            if self.holds(_read(claim)):
                try:
                    os.link(claim, self.pidfile)
                except OSError:
                    pass
                return True
        return False

    def take_over_if_dead(self):
        """One look. True when the owner was gone and the folder is now removed."""
        pid = self.pid()
        if pid:
            self.empty_since = None
            if self.holds(pid):
                return False
            claim = os.path.join(self.path, "claim." + _name())
            try:
                os.rename(self.pidfile, claim)  # one taker wins
            except OSError:
                return False
            # asked again after the rename: a later program with this pid may have taken the lock since we judged it
            ours = _read(claim) == pid and not self.holds(pid) and self.install()
            if not ours:
                try:
                    os.link(claim, self.pidfile)  # not a dead owner's: back, never over anyone's
                except OSError:
                    pass
            _unlink(claim)
            what = "a stale roster lock (owner pid %s is gone)" % pid
        elif self.live_claim() or not os.path.isdir(self.path):
            self.empty_since = None
            return False
        else:
            now = time.monotonic()
            self.empty_since = self.empty_since or now
            if now - self.empty_since < nopid_secs():
                return False
            self.empty_since = None
            ours = not self.live_claim() and self.install()
            what = "a roster lock with no owner pid"
        if ours:
            sys.stderr.write("WARN took over %s\n" % what)
            self.remove()
        return ours

    def remove(self):
        """Rename it away first, so a late put-back never lands in a half-removed folder."""
        gone = "%s.free.%s" % (self.path, _name())
        try:
            os.rename(self.path, gone)
        except OSError:
            return
        for n in os.listdir(gone):
            _unlink(os.path.join(gone, n))
        try:
            os.rmdir(gone)
        except OSError:
            pass


def main(argv):
    if len(argv) == 6 and argv[0] == "take":
        signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl-C while we wait: no traceback
        check = caller_check(int(argv[5]))
        try:
            take(argv[1], [int(argv[3]), int(argv[4])], seconds(argv[2]), check)
        except RosterLockTimeout as e:
            print(e)
            return 1
        except CallerGone:
            return 1
        try:
            check()
            os.write(1, b"locked\n")
        except (CallerGone, OSError):  # killed just now: the lock is still ours, so its file can go
            drop_file(argv[1])
            return 1
        return 0  # the signals stay held to the end of this process: the shell has the lock now
    if len(argv) == 2 and argv[0] == "clear":
        if clear(argv[1]):
            print("cleared the roster lock file a killed writer left")
        return 0
    sys.stderr.write("usage: fleet_roster_lock.py take STATE SECS FD FD PIPE | clear STATE\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
