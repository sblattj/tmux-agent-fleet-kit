"""kill_own_tmux (#305): kill a test's OWN private tmux server and prove it is gone.

The Python twin of kill_own_tmux in test/reap_run_procs.sh. It runs `tmux -L SOCKET kill-server` through the `tmux`
on PATH (so the fleet's tmux guard still has its say), then polls for up to `wait` seconds until the server's pid has
exited and no server answers on SOCKET. A server that is still there raises AssertionError with a LEAK line, so a
tearDown or addCleanup that calls it fails the test instead of leaking the server silently. No server on SOCKET is
fine. Never falls back to a pid kill, a full-path tmux or FLEET_TMUX_GUARD=0: a refusal must fail the test, not be
bypassed.

#640: a process of the test that is still running after the kill (anything that runs `new-session` on SOCKET) can
start a new server on the same private socket. SOCKET is the test's own, so a server that answers there with another
pid is killed the same way, by socket, once per new pid, inside the same wait. The LEAK line says which case it was:
the old pid did not exit, or a new server answers on the socket.

    self.addCleanup(kill_own_tmux, self.sock)

#913: guard_own_tmux and reap_dead_owners (below) cover what a cleanup cannot: a test killed by TERM, HUP or INT,
or one that exits past its cleanups, stops its own server and removes its own dirs; one killed by KILL is reaped by
the next run. Only reap_dead_owners kills by pid, and only a dead owner's server, whose socket may be gone.

    reap_dead_owners("/tmp/ips.*", "ipsend")        # first, before the test makes its own
    T = tempfile.mkdtemp(prefix="ips.", dir="/tmp")
    guard_own_tmux(sock, T + "/tmx", [T])           # before it starts the server
"""
import atexit
import glob as _glob
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _answering(tmux, sock):
    """The pid of the server that answers on SOCK now, 0 when one answers without saying, None when none does."""
    ls = subprocess.run([tmux, "-L", sock, "list-sessions", "-F", "#{pid}"], capture_output=True, text=True)
    if ls.returncode != 0:
        return None
    first = (ls.stdout.split() or [""])[0]
    return int(first) if first.isdigit() else 0


def kill_own_tmux(*socks, wait=None, tmux="tmux"):
    wait = float(os.environ.get("OWN_TMUX_WAIT", "5")) if wait is None else wait
    leaks = []
    for s in socks:
        if not s:
            continue
        pid = _answering(tmux, s)
        kill = subprocess.run([tmux, "-L", s, "kill-server"], capture_output=True, text=True)
        killed = [pid] if pid is not None else []
        errors = [kill.stderr.strip()] if kill.stderr.strip() else []
        end = time.monotonic() + wait
        while True:
            old = bool(pid) and _alive(pid)
            now = _answering(tmux, s)
            if not old and now is None or time.monotonic() >= end:
                break
            if now is not None and now not in killed:  # a new server on our own socket: kill it by socket too
                again = subprocess.run([tmux, "-L", s, "kill-server"], capture_output=True, text=True)
                killed.append(now)
                if again.stderr.strip():
                    errors.append(again.stderr.strip())
                continue
            time.sleep(0.1)
        old = bool(pid) and _alive(pid)
        now = _answering(tmux, s)
        why = "; ".join(errors) or "no error"
        if not old and now is None:
            unguard_own_tmux(s)  # #913: its server is gone, so exit and a signal have nothing to stop for it
        if old:
            leaks.append("LEAK tmux -L %s (pid %s) is still running after kill-server: %s" % (s, pid, why))
        elif now is not None:
            leaks.append("LEAK tmux -L %s: a new server (pid %s) answers on the socket after kill-server of pid %s"
                         " (%d kill(s) sent): %s" % (s, now or "?", pid or "?", len(killed), why))
    if leaks:
        raise AssertionError("\n".join(leaks))


# ---- #913: a test that is killed (TERM, HUP, INT) or that exits without its unittest cleanups still stops its own
# server and removes its own dir; a server left by a SIGKILL (nothing can catch it) is reaped by the next run.
#
#   guard_own_tmux(sock, tmux_tmpdir, dirs)   right after the test makes its dir and before it starts the server
#   reap_dead_owners(glob, sock_prefix)       at the start of a run: a dead owner's server and dir, never a live one's
#
# A tmux server daemonizes, so it leaves the test's process group, and run_all's reap_tmp only reaches it when the test
# runs under run_all (its env names the file's private TMPDIR). Run directly, a killed test left its server running for
# days, with the info pane inside it.


OWNER_FILE = ".own-tmux-owner"  # in a test's own dir: the pid of the test process that made it
GUARD_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
_GUARDED = []  # [sock, tmux_tmpdir, [dirs]] of every server a running test owns, in the order it guarded them
_PREV = {}  # signal -> the handler that was there before ours
_ATEXIT = []  # [True] once _cleanup_guarded is registered with atexit


def mark_owner(d, pid=None):
    """Write this process's pid (or PID) into D/OWNER_FILE, so reap_dead_owners can tell when its owner is gone."""
    with open(os.path.join(d, OWNER_FILE), "w") as f:
        f.write("%d\n" % (os.getpid() if pid is None else pid))


def _owner(d):
    try:
        with open(os.path.join(d, OWNER_FILE)) as f:
            txt = f.read().strip()
        return int(txt) if txt.isdigit() else None
    except OSError:
        return None


def _kill_by_socket(sock, tmux_tmpdir, wait):
    env = dict(os.environ)
    if tmux_tmpdir:
        env["TMUX_TMPDIR"] = tmux_tmpdir
    env.pop("TMUX", None)
    try:
        subprocess.run(["tmux", "-L", sock, "kill-server"], env=env, capture_output=True, timeout=10)
        end = time.monotonic() + wait
        while time.monotonic() < end:
            ls = subprocess.run(["tmux", "-L", sock, "list-sessions"], env=env, capture_output=True, timeout=10)
            if ls.returncode != 0:
                return
            time.sleep(0.1)
    except (OSError, subprocess.SubprocessError):
        pass


def _pids_naming(d):
    """Pids of this user's processes (never this one) whose argv or environment names dir D (D or D/...).

    A pane's CLI (`fleet info-pane`) and a test's helpers often name the dir only in their env (FLEET_STATE=D/state),
    and one still running after the dir is removed writes it again (an outbox lock). Linux: /proc; macOS: ps -E."""
    d = d.rstrip("/")
    pat = re.compile(re.escape(d) + r"(?=$|[/\s\x00'\":])")
    found = set()
    if os.path.isdir("/proc/self"):
        bpat = re.compile(pat.pattern.encode())
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            for part in ("cmdline", "environ"):
                try:
                    with open("/proc/%s/%s" % (pid, part), "rb") as f:
                        if bpat.search(f.read()):
                            found.add(int(pid))
                            break
                except OSError:
                    continue
    else:
        try:
            out = subprocess.run(["ps", "-U", str(os.getuid()), "-wwE", "-o", "pid=,command="], capture_output=True,
                                 timeout=30).stdout.decode(errors="replace")
        except (OSError, subprocess.SubprocessError):
            out = ""
        for line in out.splitlines():
            pid, _, rest = line.strip().partition(" ")
            if pid.isdigit() and pat.search(rest):
                found.add(int(pid))
    found.discard(os.getpid())
    return sorted(found)


def _remove_dir(d, wait=2.0):
    """Stop what still names D, then remove D; again if a process that was ending wrote it back."""
    for _ in range(3):
        _term(_pids_naming(d), wait)
        shutil.rmtree(d, ignore_errors=True)
        if not os.path.exists(d) and not _pids_naming(d):
            return
        time.sleep(0.2)


def _cleanup_guarded(wait=2.0):
    """Stop every guarded server (by its socket, newest first), what still names its dirs, and remove them."""
    while _GUARDED:
        sock, tmux_tmpdir, dirs = _GUARDED.pop()
        if sock:
            _kill_by_socket(sock, tmux_tmpdir, wait)
        for d in dirs:
            if os.path.exists(d):
                _remove_dir(d, wait)


def _on_signal(sig, frame):
    _cleanup_guarded()
    prev = _PREV.get(sig, signal.SIG_DFL)
    if callable(prev):  # INT's default raises KeyboardInterrupt; a handler someone else set runs as before
        prev(sig, frame)
        return
    if prev == signal.SIG_IGN:
        return
    signal.signal(sig, signal.SIG_DFL)  # end the way the signal ends a process, so a caller sees -SIG / 128+SIG
    os.kill(os.getpid(), sig)


def _install():
    """atexit once; the signal handlers from the main thread only, so a guard made in a worker thread first leaves
    them for the next call from the main thread (eval_route_lanes guards in its pool threads)."""
    if not _ATEXIT:
        atexit.register(_cleanup_guarded)
        _ATEXIT.append(True)
    if _PREV or threading.current_thread() is not threading.main_thread():
        return
    for s in GUARD_SIGNALS:
        try:
            cur = signal.getsignal(s)
            if cur is _on_signal:
                continue
            signal.signal(s, _on_signal)
            _PREV[s] = cur
        except (ValueError, OSError):
            pass


def guard_own_tmux(sock, tmux_tmpdir=None, dirs=()):
    """On TERM, HUP or INT and at interpreter exit, kill SOCK's server (by socket, under TMUX_TMPDIR) and remove DIRS.

    TMUX_TMPDIR defaults to the one in os.environ now. Each dir in DIRS gets an owner mark (mark_owner) for the next
    run's reap_dead_owners. kill_own_tmux of SOCK drops the guard (its server is gone), so a clean run does nothing at
    exit. The signal handler then ends the process with the same signal (INT still raises KeyboardInterrupt)."""
    if tmux_tmpdir is None:
        tmux_tmpdir = os.environ.get("TMUX_TMPDIR")
    dirs = [d for d in dirs if d]
    for d in dirs:
        if os.path.isdir(d):
            mark_owner(d)
    _install()
    _GUARDED.append([sock, tmux_tmpdir, dirs])


def unguard_own_tmux(sock):
    """Forget SOCK's server: it is gone. Its dirs stay guarded, so a kill before the test removes them still does."""
    for e in _GUARDED:
        if e[0] == sock:
            e[0] = None


def _dead(pid):
    return pid is not None and pid > 0 and pid != os.getpid() and not _alive(pid)


def _tmux_servers():
    """[(pid, command line)] of this user's tmux processes (ps; on Linux a server's title names its socket path)."""
    try:
        out = subprocess.run(["ps", "-U", str(os.getuid()), "-ww", "-o", "pid=,command="], capture_output=True,
                             text=True, errors="replace", timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        first = cmd.split(" ", 1)[0]
        if pid.isdigit() and os.path.basename(first).rstrip(":") == "tmux":
            rows.append((int(pid), cmd))
    return rows


def _term(pids, wait=2.0):
    for sig, secs in ((signal.SIGTERM, wait), (signal.SIGKILL, 1.0)):
        left = [p for p in pids if _alive(p)]
        if not left:
            return
        for p in left:
            try:
                os.kill(p, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + secs
        while time.monotonic() < end and any(_alive(p) for p in left):
            time.sleep(0.05)


def reap_dead_owners(dir_glob=None, sock_prefix=None):
    """Remove what earlier runs of a test left behind when they were killed: -> the list of what it removed.

    DIR_GLOB (e.g. "/tmp/ips.*"): each matching dir whose owner mark (or, for a dir made before marks, a socket
    named SOCK_PREFIX-<pid>[-<suffix>] under it) names a pid that is gone: every tmux socket under it is killed by
    socket, every process that still names the dir is stopped, then the dir is removed. SOCK_PREFIX (e.g. "ipsend"):
    a tmux server whose argv or title names a socket SOCK_PREFIX-<pid>[-<suffix>], for a pid that is gone, is
    stopped with TERM (KILL after 2 s): its socket dir may be gone already, so no `tmux -L` can reach it. A live
    owner's dir and server, and this process's own, are never touched."""
    done = []
    pre = re.escape(sock_prefix) if sock_prefix else None
    for d in sorted(_glob.glob(dir_glob)) if dir_glob else []:
        if not os.path.isdir(d) or os.path.islink(d) or os.stat(d).st_uid != os.getuid():
            continue
        socks = []
        for root, _dirs, files in os.walk(d):
            for f in files:
                p = os.path.join(root, f)
                try:
                    if stat.S_ISSOCK(os.lstat(p).st_mode):
                        socks.append(p)
                except OSError:
                    pass
        owner = _owner(d)
        if owner is None and pre:
            names = (re.fullmatch(r"%s-(\d+)(?:-[\w.]+)?" % pre, os.path.basename(s)) for s in socks)
            pids = [int(m.group(1)) for m in names if m]
            owner = pids[0] if pids else None
        if not _dead(owner):
            continue
        for s in socks:
            try:
                subprocess.run(["tmux", "-S", s, "kill-server"], capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
        _remove_dir(d)  # its servers by pid too (a socket can be gone), and every process that names the dir
        done.append(d)
    if pre:
        pat = re.compile(r"(?:-L\s*|/)%s-(\d+)(?:-[\w.]+)?(?![\w.-])" % pre)
        hits = []
        for pid, cmd in _tmux_servers():
            m = pat.search(cmd)
            if m and _dead(int(m.group(1))):
                hits.append(pid)
                done.append("tmux pid %d (%s-%s)" % (pid, sock_prefix, m.group(1)))
        _term(hits)
    return done
