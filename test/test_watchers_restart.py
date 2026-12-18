#!/usr/bin/env python3
"""Issue #923: `fleet watchers status|restart [--dry-run] [account-dialog|desk-layout]` replaces the account-dialog and
desk-layout watchers with fresh ones, and neither spawn path hands a watcher CLAUDE_CODE_OAUTH_TOKEN from the tmux
server's env.

A private tmux server (own -L socket, own FLEET_STATE, own session name) holds a fake token in its global env. The test
starts each watcher the way a kit from before #923 did, with the token in its env, then:
  - status names both watchers and says their env carries the token (name only);
  - restart --dry-run prints the plan and leaves both pids as they were;
  - restart puts a new pid on each lock, the old ones are gone, and the new ones' env has FLEET_STATE (the control:
    ps shows their env) and no CLAUDE_CODE_OAUTH_TOKEN, though the server env still holds it;
  - the tmux server, the fleet session and its window are the same before and after.
"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
FLEET = os.path.join(ROOT, "bin", "fleet")
sys.path.insert(0, HERE)
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
FAKE = "fake-watchers-test-value"


def until(fn, bound=20.0):
    end = time.time() + bound
    while time.time() < end:
        got = fn()
        if got:
            return got
        time.sleep(0.1)
    return fn()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def env_names(pid):
    """The env var names ps shows for PID (never values), or None when the process is gone."""
    r = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return {w.split("=", 1)[0] for w in r.stdout.split() if "=" in w and w.split("=", 1)[0].isupper()}


def watcher_pids(script, *words, state=None):
    """Pids whose argv runs lib/SCRIPT with WORDS, from ps; with STATE, only those whose env has FLEET_STATE=STATE
    (other test files run watchers from this lib side by side, and every server's first session is $0)."""
    r = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True)
    out = []
    path = os.path.join(LIB, script)
    for line in r.stdout.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        argv = cmd.split()
        if path in argv and all(w in argv for w in words) and not argv[0].endswith("sh") and (
                state is None or "FLEET_STATE=%s " % state in subprocess.run(
                    ["ps", "eww", "-o", "command=", "-p", pid], capture_output=True, text=True).stdout + " "):
            out.append(int(pid))
    return out


class WatchersRestart(unittest.TestCase):
    def setUp(self):
        reap_dead_owners("/tmp/fwr.*", "fwr")
        self.tmp = tempfile.mkdtemp(prefix="fwr.", dir="/tmp")
        # issue #928: one server per test (a shared fwr<pid> socket let the next setUp meet the last one's session)
        self.sock = "fwr%d-%s" % (os.getpid(), self._testMethodName[-24:])
        guard_own_tmux(self.sock, None, [self.tmp])
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        roles = os.path.join(self.tmp, "roles.toml")
        with open(roles, "w") as f:
            f.write('account_dialog = "copy"\n')
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FLEET_", "TMUX", "CLAUDE_CODE_OAUTH"))}
        env.update(FLEET_STATE=self.state, FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="fwr",
                   FLEET_ROLES_FILE=roles, FLEET_CONFIG_DIR=os.path.join(self.tmp, "config"),
                   MACSUB_HOME=os.path.join(self.tmp, "macsub"), FLEET_ACCOUNT_DIALOG_POLL="0.5",
                   FLEET_WATCHER_RESTART_WAIT="15")
        self.env = env
        conf = os.path.join(self.tmp, "tmux.conf")
        with open(conf, "w") as f:
            f.write("set -s exit-empty off\n")
        self.tm("-f", conf, "new-session", "-d", "-s", "fwr", "-n", "main", "sleep 600", extra={TOKEN: FAKE})
        # cleanups run last-in first-out: the watchers stop first, then their tmux server goes
        self.addCleanup(kill_own_tmux, self.sock)
        self.addCleanup(self.stop_watchers)
        self.tm("set-environment", "-g", TOKEN, FAKE)
        self.server = int(self.tm("display-message", "-p", "-t", "=fwr:", "#{pid}"))
        self.target = self.tm("display-message", "-p", "-t", "=fwr:", "#{session_id}")
        self.tm("set-option", "-t", self.target, "@fleet-desk-layout", "1")

    def tm(self, *args, extra=None):
        env = dict(self.env, **(extra or {}))
        r = subprocess.run(["tmux", "-L", self.sock, *args], capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(r.returncode, 0, "tmux %s: %s" % (args[0], r.stderr))
        return r.stdout.strip()

    def fleet(self, *args):
        return subprocess.run([FLEET, "watchers", *args], capture_output=True, text=True, env=self.env, timeout=120)

    def stop_watchers(self):
        """Only this test's own watchers (FLEET_STATE is its temp dir)."""
        for pid in (watcher_pids("fleet_account_dialog.py", "run", state=self.state) +
                    watcher_pids("fleet_desk_layout.py", "watch", state=self.state)):
            os.kill(pid, 15)

    def ad_cmd(self):
        return ("env -u FLEET_ROLE -u FLEET_NAME FLEET_STATE=%s FLEET_TMUX_SOCKET=%s FLEET_TMUX_SESSION=fwr "
                "FLEET_ROLES_FILE=%s FLEET_ACCOUNT_DIALOG_POLL=0.5 MACSUB_HOME=%s %s %s run" % (
                    self.state, self.sock, self.env["FLEET_ROLES_FILE"], self.env["MACSUB_HOME"], sys.executable,
                    os.path.join(LIB, "fleet_account_dialog.py")))

    def old_style_watchers(self):
        """Both watchers as a pre-#923 kit started them: the token from the server env stays in theirs."""
        py = sys.executable
        ad = "until %s; do sleep 2; done" % self.ad_cmd()
        self.tm("new-session", "-d", "-s", "fwr-bg", "-n", "account-dialog", "sh -c '%s'" % ad)
        dl = shlex.join(["env", "FLEET_STATE=" + self.state, "FLEET_TMUX_SOCKET=" + self.sock,
                         "FLEET_TMUX_SESSION=fwr", py, os.path.join(LIB, "fleet_desk_layout.py"), "watch",
                         self.target, str(self.server)]) + " >/dev/null 2>&1"
        self.tm("run-shell", "-b", dl.replace("#", "##"))
        a = until(lambda: [p for p in watcher_pids("fleet_account_dialog.py", "run", state=self.state)
                           if TOKEN in (env_names(p) or ())])
        d = until(lambda: [p for p in watcher_pids("fleet_desk_layout.py", "watch", self.target, state=self.state)
                           if TOKEN in (env_names(p) or ())])
        self.assertTrue(a and d, "control: both old-style watchers run with the token in their env (%s, %s)" % (a, d))
        return a[0], d[0]

    def test_restart_replaces_both_and_drops_the_token(self):
        old_ad, old_dl = self.old_style_watchers()
        st = self.fleet("status")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        self.assertIn("account-dialog running pid %d" % old_ad, st.stdout)
        self.assertIn("desk-layout running pid %d" % old_dl, st.stdout)
        self.assertIn("env carries %s" % TOKEN, st.stdout)
        self.assertNotIn(FAKE, st.stdout + st.stderr)

        dry = self.fleet("restart", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("would restart account-dialog pid %d" % old_ad, dry.stdout)
        self.assertIn("would restart desk-layout pid %d" % old_dl, dry.stdout)
        again = self.fleet("status")
        self.assertIn("account-dialog running pid %d" % old_ad, again.stdout, "the dry run left it running")
        self.assertIn("desk-layout running pid %d" % old_dl, again.stdout, "the dry run left it running")

        pane = self.tm("list-panes", "-t", "=fwr-bg:account-dialog", "-F", "#{pane_id}")
        self.assertIn("respawn pane %s in fwr-bg" % pane, dry.stdout)
        run = self.fleet("restart")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn(FAKE, run.stdout + run.stderr)
        for name, old, script, words in (("account-dialog", old_ad, "fleet_account_dialog.py", ("run",)),
                                         ("desk-layout", old_dl, "fleet_desk_layout.py", ("watch", self.target))):
            self.assertIn("%s restarted: pid %d -> pid " % (name, old), run.stdout)
            self.assertTrue(until(lambda: not alive(old), 10), "%s: old pid %d is gone" % (name, old))
            new = until(lambda: [p for p in watcher_pids(script, *words, state=self.state) if p != old])
            self.assertEqual(len(new), 1, "%s: one new watcher (%s)" % (name, new))
            names = env_names(new[0])
            self.assertIn("FLEET_STATE", names, "control: ps shows the new %s watcher's env" % name)
            self.assertNotIn(TOKEN, names, "the new %s watcher's env has no %s" % (name, TOKEN))
            self.assertIn("pid %d" % new[0], run.stdout)
        self.assertEqual(self.tm("show-environment", "-g", TOKEN).split("=", 1)[0], TOKEN,
                         "control: the server env still holds the token, so the strip did it")
        self.assertEqual(int(self.tm("display-message", "-p", "-t", "=fwr:", "#{pid}")), self.server)
        self.assertEqual(self.tm("list-windows", "-t", "=fwr", "-F", "#{window_name}"), "main")
        self.assertIn("pane %s respawned" % pane, run.stdout)
        self.assertEqual(self.tm("list-panes", "-t", "=fwr-bg:account-dialog", "-F", "#{pane_id}"), pane,
                         "the watcher's own pane was respawned in place, no new window")

        st = self.fleet("status")
        self.assertNotIn("env carries", st.stdout)
        self.assertEqual(st.stdout.count("env clean"), 2, st.stdout)

    def test_account_dialog_outside_its_window_is_signalled_then_started(self):
        """A watcher with no account-dialog pane (here under run-shell): its pid alone gets SIGTERM, then ensure starts
        a clean one in the <session>-bg window."""
        self.tm("run-shell", "-b", self.ad_cmd() + " >/dev/null 2>&1")
        old = until(lambda: [p for p in watcher_pids("fleet_account_dialog.py", "run", state=self.state)
                             if TOKEN in (env_names(p) or ())])
        self.assertTrue(old, "control: the watcher runs with the token in its env")
        old = old[0]
        dry = self.fleet("restart", "--dry-run", "account-dialog")
        self.assertIn("would restart account-dialog pid %d: signal it, then start it" % old, dry.stdout)
        run = self.fleet("restart", "account-dialog")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("account-dialog restarted: pid %d -> pid " % old, run.stdout)
        self.assertNotIn("respawned", run.stdout)
        self.assertNotIn("desk-layout", run.stdout, "only the watcher named")
        self.assertTrue(until(lambda: not alive(old), 10), "the old pid is gone")
        new = until(lambda: [p for p in watcher_pids("fleet_account_dialog.py", "run", state=self.state) if p != old])
        self.assertEqual(len(new), 1, new)
        names = env_names(new[0])
        self.assertIn("FLEET_STATE", names, "control: ps shows its env")
        self.assertNotIn(TOKEN, names, "ensure started it without the token")
        self.assertEqual(self.tm("list-windows", "-t", "=fwr-bg", "-F", "#{window_name}"), "account-dialog")

    def test_unknown_watcher_is_refused(self):
        r = self.fleet("restart", "nope")
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
