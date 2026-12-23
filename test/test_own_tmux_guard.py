#!/usr/bin/env python3
"""#913: a test that starts its own tmux server leaves nothing behind when it is killed.

A tmux server daemonizes, so it leaves the test's process group, and a test's unittest cleanups never run when the
test process gets TERM, HUP, INT or KILL. Run directly (not under run_all, whose reap_tmp sweeps by TMPDIR), a killed
test_info_pane_send.py left `tmux -L ipsend-<pid>` running for days, `fleet info-pane --watch 1` inside it, and its
/tmp/ips.* dir behind.

  GuardSignals      own_tmux.guard_own_tmux in a small child: TERM, HUP and INT stop its server and remove its dir,
                    and the child still ends by that signal; a plain exit does the same through atexit
  ReapDeadOwners    own_tmux.reap_dead_owners removes a dead owner's server and dir (also a server whose dir is gone)
                    and never touches a live owner's (the control)
  ProcessListBytes  a process with a byte that is not UTF-8 in its arguments does not break the ps read (#1017)
  InfoPaneSendKill  the real test_info_pane_send.py, started directly, killed mid-run with TERM: no server, no dir;
                    killed with KILL: its next run reaps both before it starts its own server

Every server here is this file's own: its own socket names under its own TMUX_TMPDIR dirs.
"""
import glob
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import own_tmux  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402


def wait(fn, secs=20.0, step=0.1):
    """fn's first truthy value within secs, else its last value."""
    end = time.monotonic() + secs
    while True:
        got = fn()
        if got or time.monotonic() >= end:
            return got
        time.sleep(step)


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env.update(extra)
    return env


def answers(sock, tmux_tmpdir):
    p = subprocess.run(["tmux", "-L", sock, "list-sessions"], env=clean_env(TMUX_TMPDIR=tmux_tmpdir),
                       capture_output=True, timeout=10)
    return p.returncode == 0


def servers_named(sock):
    """Pids of this user's tmux processes whose argv (macOS) or title (Linux: the socket path) names SOCK."""
    pat = re.compile(r"(?:-L\s*|/)%s(?![\w-])" % re.escape(sock))
    return [pid for pid, cmd in own_tmux._tmux_servers() if pat.search(cmd)]


def start_server(sock, tmux_tmpdir):
    os.makedirs(tmux_tmpdir, exist_ok=True)
    subprocess.run(["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "g", "sleep 600"],
                   env=clean_env(TMUX_TMPDIR=tmux_tmpdir), check=True, capture_output=True, timeout=20)


def dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class ProcessListBytes(unittest.TestCase):
    def test_an_argument_that_is_not_utf8_does_not_stop_the_read(self):
        """#1017: any process of this user with such a byte in its arguments made _tmux_servers() raise. A stub ps prints
        the byte: Linux's own ps never shows it."""
        d = tempfile.mkdtemp(prefix="ogs-ps.")
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "ps"), "w") as f:
            f.write("#!/bin/sh\nprintf '  41 python3 -c x caf\\351\\n  42 tmux -L own new-session\\n'\n")
        os.chmod(os.path.join(d, "ps"), 0o755)
        with unittest.mock.patch.dict(os.environ, PATH=d + os.pathsep + os.environ["PATH"]):
            self.assertIn(b"caf\xe9", subprocess.run(["ps"], capture_output=True, timeout=30).stdout, "the raw byte is there")
            self.assertEqual(own_tmux._tmux_servers(), [(42, "tmux -L own new-session")])


@unittest.skipUnless(shutil.which("tmux"), "no tmux")
class GuardSignals(unittest.TestCase):
    CHILD = r"""
import os, signal, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import own_tmux
d, sock, how = sys.argv[2], sys.argv[3], sys.argv[4]
os.makedirs(d + "/tmx")
own_tmux.guard_own_tmux(sock, d + "/tmx", [d])
env = {k: v for k, v in os.environ.items() if k != "TMUX"}
env["TMUX_TMPDIR"] = d + "/tmx"
subprocess.run(["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", "g", "sleep 600"], env=env,
               check=True)
open(d + "/ready", "w").close()
if how == "exit":
    sys.exit(3)
try:
    time.sleep(60)
except KeyboardInterrupt:
    sys.exit(130)
"""

    def run_child(self, how, sig):
        base = tempfile.mkdtemp(prefix="ogs.", dir="/tmp")
        self.addCleanup(shutil.rmtree, base, True)
        d = os.path.join(base, "run")
        sock = "ogs-%d-%s" % (os.getpid(), how)
        self.addCleanup(lambda: os.path.isdir(d + "/tmx") and kill_own_tmux_in(sock, d + "/tmx"))
        p = subprocess.Popen([sys.executable, "-c", self.CHILD, HERE, d, sock, how], env=clean_env())
        self.addCleanup(lambda: p.poll() is None and p.kill())
        self.assertTrue(wait(lambda: os.path.exists(d + "/ready") or p.poll() is not None), "child never started")
        if sig:
            self.assertTrue(answers(sock, d + "/tmx"), "the child's server is not up")
            pids = servers_named(sock)
            self.assertTrue(pids, "no tmux process names %s" % sock)
            os.kill(p.pid, sig)
        else:
            pids = None
        rc = p.wait(30)
        return rc, d, sock, pids

    def check(self, how, sig, want_rc):
        rc, d, sock, pids = self.run_child(how, sig)
        self.assertEqual(rc, want_rc)
        self.assertFalse(os.path.exists(d), "the guarded dir survived %s" % how)
        self.assertTrue(wait(lambda: not servers_named(sock), 5), "server %s survived %s" % (sock, how))
        print("PASS %s: the child ended with %s, its server and dir are gone" % (how, rc))

    def test_term(self):
        self.check("term", signal.SIGTERM, -signal.SIGTERM)

    def test_hup(self):
        self.check("hup", signal.SIGHUP, -signal.SIGHUP)

    def test_int(self):
        self.check("int", signal.SIGINT, 130)  # INT keeps its KeyboardInterrupt, so the child's own except runs

    def test_exit(self):
        self.check("exit", None, 3)  # a plain exit with no unittest cleanup: atexit


def kill_own_tmux_in(sock, tmux_tmpdir):
    prev = os.environ.get("TMUX_TMPDIR")
    os.environ["TMUX_TMPDIR"] = tmux_tmpdir
    try:
        kill_own_tmux(sock)
    finally:
        if prev is None:
            os.environ.pop("TMUX_TMPDIR", None)
        else:
            os.environ["TMUX_TMPDIR"] = prev


@unittest.skipUnless(shutil.which("tmux"), "no tmux")
class ReapDeadOwners(unittest.TestCase):
    def test_dead_owner_reaped_live_owner_kept(self):
        prefix = "ogr%d" % os.getpid()  # this run's own: a concurrent run of this file never sees these dirs
        mk = lambda: tempfile.mkdtemp(prefix=prefix + ".", dir="/tmp")  # noqa: E731
        dead, gone = dead_pid(), dead_pid()
        live = subprocess.Popen(["sleep", "600"])
        self.addCleanup(lambda: (live.kill(), live.wait()))
        a, b, c = mk(), mk(), mk()  # a: dead owner; b: live owner (the control); c: dead owner, dir removed
        for d in (a, b, c):
            self.addCleanup(shutil.rmtree, d, True)
        own_tmux.mark_owner(a, dead)
        own_tmux.mark_owner(b, live.pid)
        sa, sb, sc = "%s-%d" % (prefix, dead), "%s-%d" % (prefix, live.pid), "%s-%d" % (prefix, gone)
        start_server(sa, a + "/tmx")
        start_server(sb, b + "/tmx")
        self.addCleanup(kill_own_tmux_in, sb, b + "/tmx")
        start_server(sc, c + "/tmx")
        c_pids = servers_named(sc)
        self.addCleanup(own_tmux._term, c_pids)
        shutil.rmtree(c, ignore_errors=True)  # its socket goes with it: no tmux -L reaches that server now
        self.assertFalse(answers(sc, c + "/tmx"))
        self.assertTrue(c_pids and all(own_tmux._alive(p) for p in c_pids), "c's server should still run")

        got = own_tmux.reap_dead_owners("/tmp/%s.*" % prefix, prefix)

        self.assertFalse(os.path.exists(a), got)
        self.assertTrue(wait(lambda: not servers_named(sa), 5), "a's server survived")
        self.assertTrue(wait(lambda: not any(own_tmux._alive(p) for p in c_pids), 5), "c's socket-less server survived")
        self.assertTrue(os.path.isdir(b), "the live owner's dir was removed")
        self.assertTrue(answers(sb, b + "/tmx"), "the live owner's server was stopped")
        self.assertIsNone(live.poll(), "the live owner was touched")
        print("PASS reap: a dead owner's server and dir, and a socket-less server of a dead owner, are gone; "
              "the live owner's server and dir are untouched (%d removed)" % len(got))

    def test_unmarked_dir_with_dead_socket_name_reaped(self):
        prefix = "ogu%d" % os.getpid()
        d = tempfile.mkdtemp(prefix=prefix + ".", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        sock = "%s-%d-x1" % (prefix, dead_pid())  # <prefix>-<pid>-<suffix>, as tests with several servers name them
        start_server(sock, d + "/tmx")  # a dir made before owner marks: only its socket's name says who owned it
        keep = tempfile.mkdtemp(prefix=prefix + ".", dir="/tmp")  # no mark, no socket: nothing says it is ours
        self.addCleanup(shutil.rmtree, keep, True)
        own_tmux.reap_dead_owners("/tmp/%s.*" % prefix, prefix)
        self.assertFalse(os.path.exists(d))
        self.assertFalse(answers(sock, d + "/tmx"))
        self.assertTrue(os.path.isdir(keep), "a dir with no owner evidence was removed")
        print("PASS reap: an unmarked dir whose socket names a dead pid is gone; one with no owner evidence stays")


@unittest.skipUnless(shutil.which("tmux"), "no tmux")
class InfoPaneSendKill(unittest.TestCase):
    """The real file, started directly as a person would run it, then killed mid-run."""
    TARGET = os.path.join(HERE, "test_info_pane_send.py")

    def start(self):
        self.log = tempfile.NamedTemporaryFile(prefix="ogk.", suffix=".log", delete=False)
        self.addCleanup(os.unlink, self.log.name)
        self.addCleanup(self.log.close)
        p = subprocess.Popen([sys.executable, self.TARGET], env=clean_env(), stdout=self.log,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, cwd=ROOT)
        sock = "ipsend-%d" % p.pid
        self.addCleanup(self.leftovers, p, sock)

        def sock_path():
            hits = glob.glob("/tmp/ips.*/tmx/tmux-*/" + sock)
            return hits[0] if hits else None
        path = wait(sock_path, 120)
        self.assertTrue(path, "no socket %s appeared: %s" % (sock, self.tail()))
        # mid-run: setUpClass is done and a test has started
        self.assertTrue(wait(lambda: " ... " in self.tail(), 120), self.tail())
        d = path.split("/tmx/")[0]
        self.assertTrue(servers_named(sock), "no tmux process names " + sock)
        return p, sock, d

    def tail(self):
        try:
            with open(self.log.name, errors="replace") as f:
                return f.read()[-2000:]
        except OSError:
            return ""

    def leftovers(self, p, sock):
        """Whatever a red run leaves: its server (by socket while one exists, else its pids) and dirs, its group."""
        for s in glob.glob("/tmp/ips.*/tmx/tmux-*/" + sock):
            subprocess.run(["tmux", "-S", s, "kill-server"], capture_output=True, timeout=10)
        own_tmux._term(servers_named(sock))
        for d in glob.glob("/tmp/ips.*"):
            if own_tmux._owner(d) == p.pid or glob.glob(d + "/tmx/tmux-*/" + sock):
                shutil.rmtree(d, ignore_errors=True)
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait(10)

    def gone(self, sock, d):
        return not servers_named(sock) and not os.path.exists(d)

    def test_term_mid_run_leaves_nothing(self):
        p, sock, d = self.start()
        os.kill(p.pid, signal.SIGTERM)  # the python process only, as `timeout` or a closed terminal does
        p.wait(30)
        ok = wait(lambda: self.gone(sock, d), 15)
        self.assertTrue(ok, "after TERM: server %s %s, dir %s %s" % (
            sock, "still runs" if servers_named(sock) else "gone", d,
            "still there" if os.path.exists(d) else "gone"))
        print("PASS TERM mid-run: no %s server and no %s left" % (sock, d))

    def test_kill_mid_run_is_reaped_by_the_next_run(self):
        p, sock, d = self.start()
        os.kill(p.pid, signal.SIGKILL)  # nothing can catch this one
        p.wait(30)
        self.assertTrue(servers_named(sock), "the server should outlive a KILL")
        p2, sock2, d2 = self.start()  # its start-of-run reaper runs before it starts its own server
        ok = wait(lambda: self.gone(sock, d), 15)
        self.assertTrue(ok, "the next run left the killed run's server or dir")
        os.kill(p2.pid, signal.SIGTERM)
        p2.wait(30)
        self.assertTrue(wait(lambda: self.gone(sock2, d2), 15), "the second run left its own")
        print("PASS KILL mid-run: the next run reaped %s and %s, then left nothing itself" % (sock, d))


if __name__ == "__main__":
    unittest.main(verbosity=2)
