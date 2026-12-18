"""Issue #143: roles.toml hooks that ride on `fleet tick` (lib/fleet_tick_hooks.py): wake cron:D, wake expiry (auth),
register_renew. Every test runs on a temp FLEET_STATE and a temp roles.toml; the mesh send and `fleet auth renew
--events` are replaced by fake scripts (FLEET_TICK_HOOKS_SEND, FLEET_TICK_HOOKS_RENEW), so nothing reaches a live
fleet. Run: python3 -m unittest test/test_roles_tick_hooks.py
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

NOW = 1800000000  # FLEET_NOW for every test


def mk(role, last_ago=None, name=None, status="live", alive=True, cli="claude", sid=None):
    n = name or role.upper()
    return {"name": n, "role": role, "cli": cli, "status": status, "paneAlive": alive,
            "lastActive": 0 if last_ago is None else NOW - last_ago, "session_id": sid or "sid-" + n}


class HookBase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="tick-hooks-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        os.makedirs(os.path.join(self.state, "logs"))
        self.roles = os.path.join(self.td, "roles.toml")
        self.sendlog = os.path.join(self.td, "send.log")
        self.send = self.script("send", 'printf "%s|%s|%s\\n" "$1" "$2" "$3" >> ' + self.sendlog + "\n")
        self.renew_out = os.path.join(self.td, "renew.out")
        self.renew_n = os.path.join(self.td, "renew.n")
        self.renew = self.script("renew", 'echo x >> ' + self.renew_n + '\ncat ' + self.renew_out + " 2>/dev/null\n")
        self.env = {"FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_NOW": str(NOW),
                    "FLEET_TICK_HOOKS_SEND": self.send, "FLEET_TICK_HOOKS_RENEW": self.renew}
        for k, v in self.env.items():
            old = os.environ.get(k)
            os.environ[k] = v
            self.addCleanup(self._restore, k, old)
        os.environ.pop("FLEET_NAME", None)
        import fleet_tick_hooks
        self.hooks = fleet_tick_hooks

    def _restore(self, k, old):
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old

    def script(self, name, body):
        p = os.path.join(self.td, name + ".sh")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)
        return p

    def write_roles(self, text):
        with open(self.roles, "w") as f:
            f.write(text)

    def run_hooks(self, lanes, now=None):
        if now is not None:
            os.environ["FLEET_NOW"] = str(now)
        out = []
        self.hooks.run(lambda: lanes, out.append)
        return out

    def sent(self):
        try:
            with open(self.sendlog) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def wake_json(self):
        with open(os.path.join(self.state, "wake.json")) as f:
            return json.load(f)


class TestCron(HookBase):
    def test_due_fires_once_not_twice_within_d(self):
        self.write_roles('[wake]\nwatch = "cron:30m"\n')
        lanes = [mk("watch", last_ago=41 * 60)]
        out = self.run_hooks(lanes)
        self.assertEqual(out, ["WAKE WATCH (cron:30m, idle 41m)"])
        self.assertEqual(self.sent(), ["fleet-tick|WATCH|WAKE (roles.toml wake cron:30m): run your standing duties "
                                       "now, then go back to waiting for messages."])
        self.assertEqual(self.wake_json()["WATCH"], "2027-01-15T08:00:00Z")
        # 10 minutes later: still idle, but the last wake is under D old
        out = self.run_hooks([mk("watch", last_ago=51 * 60)], now=NOW + 600)
        self.assertEqual(out, [])
        self.assertEqual(len(self.sent()), 1)
        # 30 minutes after the first wake: due again
        out = self.run_hooks([mk("watch", last_ago=71 * 60)], now=NOW + 1800)
        self.assertEqual(out, ["WAKE WATCH (cron:30m, idle 101m)"])
        self.assertEqual(len(self.sent()), 2)

    def test_not_due_when_active_recently(self):
        self.write_roles('[wake]\nwatch = "cron:30m"\n')
        self.assertEqual(self.run_hooks([mk("watch", last_ago=5 * 60)]), [])
        self.assertEqual(self.sent(), [])

    def test_event_and_unset_never_fire(self):
        self.write_roles('[wake]\nwatch = "event"\nlearn = "cron:1h"\n')
        lanes = [mk("watch", last_ago=99999), mk("route", last_ago=99999), mk("worker", last_ago=99999, name="w1")]
        self.assertEqual(self.run_hooks(lanes), [])
        self.assertEqual(self.sent(), [])

    def test_only_live_desk_lanes(self):
        self.write_roles('[wake]\ndefault = "cron:30m"\n')
        lanes = [mk("watch", last_ago=7200, status="parked"), mk("learn", last_ago=7200, alive=False),
                 mk("worker", last_ago=7200, name="w1"), mk("browse", last_ago=7200)]
        self.assertEqual(self.run_hooks(lanes), ["WAKE BROWSE (cron:30m, idle 2h)"])
        self.assertEqual([s.split("|")[1] for s in self.sent()], ["BROWSE"])

    def test_sender_is_fleet_name_when_set(self):
        self.write_roles('[wake]\nwatch = "cron:30m"\n')
        os.environ["FLEET_NAME"] = "ROUTE"
        self.addCleanup(os.environ.pop, "FLEET_NAME", None)
        self.run_hooks([mk("watch", last_ago=3600)])
        self.assertTrue(self.sent()[0].startswith("ROUTE|WATCH|"))

    def test_failed_send_is_not_recorded(self):
        self.write_roles('[wake]\nwatch = "cron:30m"\n')
        os.environ["FLEET_TICK_HOOKS_SEND"] = self.script("badsend", "echo nope >&2\nexit 3\n")
        out = self.run_hooks([mk("watch", last_ago=3600)])
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("WAKE WATCH failed"), out)
        self.assertFalse(os.path.exists(os.path.join(self.state, "wake.json")))


class TestExpiry(HookBase):
    EV = json.dumps({"at": "2027-01-15T08:00:00Z", "type": "auth.token-expiring", "ref": "githost:github.com/acme",
                     "kind": "ask", "title": "git-host token for acme on github.com is expiring in 2d"})

    def setUp(self):
        HookBase.setUp(self)
        self.write_roles('[wake]\nauth = "expiry"\n')
        with open(self.renew_out, "w") as f:
            f.write(self.EV + "\n")

    def renew_calls(self):
        try:
            with open(self.renew_n) as f:
                return len(f.read().split())
        except OSError:
            return 0

    def test_wakes_auth_when_event_line_printed_once_per_set(self):
        out = self.run_hooks([mk("auth", last_ago=60)])
        self.assertEqual(out, ["WAKE AUTH (expiry, 1 git-host token(s))"])
        self.assertEqual(self.sent(), ["fleet-tick|AUTH|WAKE (roles.toml wake expiry): 1 git-host token(s) near "
                                       "their renew window; run fleet auth renew."])
        # two hours later, the same set is still due: no second wake
        out = self.run_hooks([mk("auth", last_ago=60)], now=NOW + 7200)
        self.assertEqual(out, [])
        self.assertEqual(self.renew_calls(), 2)
        self.assertEqual(len(self.sent()), 1)

    def test_no_event_line_means_no_wake(self):
        os.remove(self.renew_out)
        self.assertEqual(self.run_hooks([mk("auth", last_ago=60)]), [])
        self.assertEqual(self.sent(), [])

    def test_at_most_once_an_hour(self):
        self.run_hooks([mk("auth", last_ago=60)])
        self.assertEqual(self.renew_calls(), 1)
        self.run_hooks([mk("auth", last_ago=60)], now=NOW + 1800)
        self.assertEqual(self.renew_calls(), 1)
        self.assertIn("_expiry_checked", self.wake_json())
        self.run_hooks([mk("auth", last_ago=60)], now=NOW + 3600)
        self.assertEqual(self.renew_calls(), 2)

    def test_new_set_wakes_again(self):
        self.run_hooks([mk("auth", last_ago=60)])
        with open(self.renew_out, "a") as f:
            f.write(self.EV.replace("acme", "widget") + "\n")
        out = self.run_hooks([mk("auth", last_ago=60)], now=NOW + 3600)
        self.assertEqual(out, ["WAKE AUTH (expiry, 2 git-host token(s))"])

    def test_keys_are_counted_apart_from_tokens(self):
        with open(self.renew_out, "a") as f:
            f.write(json.dumps({"at": "2027-01-15T08:00:00Z", "type": "auth.key-expiring", "ref": "key:speech-api",
                                "kind": "ask", "title": "API key 'speech-api' is expiring in 5d"}) + "\n")
        out = self.run_hooks([mk("auth", last_ago=60)])
        self.assertEqual(out, ["WAKE AUTH (expiry, 1 git-host token(s) and 1 key(s))"])
        self.assertEqual(self.sent(), ["fleet-tick|AUTH|WAKE (roles.toml wake expiry): 1 git-host token(s) and 1 "
                                       "key(s) near their renew window; run fleet auth renew."])

    def sso(self, typ, expires="2027-01-15T10:00:00Z"):
        ref = "aws-sso:0a1b2c3d"
        return json.dumps({"at": "2027-01-15T08:00:00Z", "type": typ, "ref": ref, "eid": "%s:%s:%s" % (ref, expires, typ),
                           "kind": "ask", "title": "AWS SSO session '0a1b2c3d' " + typ}) + "\n"

    def test_an_sso_session_wakes_once_per_stage_and_expiry(self):
        steps = [(self.sso("auth.sso-expiring"), 1), (self.sso("auth.sso-expiring"), 1),  # still due: no second wake
                 (self.sso("auth.sso-expired"), 2), (self.sso("auth.sso-expired"), 2),
                 (self.sso("auth.sso-expiring", "2027-01-16T10:00:00Z"), 3)]  # the next session, never seen OK between
        for i, (text, wakes) in enumerate(steps):
            with open(self.renew_out, "w") as f:
                f.write(text)
            self.run_hooks([mk("auth", last_ago=60)], now=NOW + 3600 * i)
            self.assertEqual(len(self.sent()), wakes, "step %d" % i)
        self.assertIn("1 AWS SSO session(s) near their renew window", self.sent()[0])

    def test_a_smaller_due_set_is_no_wake(self):
        with open(self.renew_out, "a") as f:
            f.write(self.sso("auth.sso-expiring"))
        self.assertEqual(self.run_hooks([mk("auth", last_ago=60)]),
                         ["WAKE AUTH (expiry, 1 git-host token(s) and 1 AWS SSO session(s))"])
        with open(self.renew_out, "w") as f:  # the session was renewed, the token is still due
            f.write(self.EV + "\n")
        self.assertEqual(self.run_hooks([mk("auth", last_ago=60)], now=NOW + 3600), [])
        self.assertEqual(self.wake_json()["_expiry_set"], ["githost:github.com/acme"])

    def test_only_when_wake_is_expiry(self):
        self.write_roles('[wake]\nauth = "event"\n')
        self.assertEqual(self.run_hooks([mk("auth", last_ago=60)]), [])
        self.assertEqual(self.renew_calls(), 0)

    def test_renew_timeout_is_bounded(self):
        os.environ["FLEET_TICK_HOOKS_RENEW"] = self.script("hang", "sleep 30\n")
        os.environ["FLEET_TICK_HOOKS_EXPIRY_TIMEOUT"] = "1"
        self.addCleanup(os.environ.pop, "FLEET_TICK_HOOKS_EXPIRY_TIMEOUT", None)
        t0 = time.time()
        out = self.run_hooks([mk("auth", last_ago=60)])
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(out, [])
        self.assertEqual(self.sent(), [])


    def test_parked_auth_gets_the_expiry_wake(self):
        # roles.toml's own example pairs idle_park.auth with wake.auth = "expiry": a parked AUTH must still hear it
        self.write_roles('[wake]\nauth = "expiry"\n[idle_park]\nauth = "15m"\n')
        out = self.run_hooks([mk("auth", last_ago=7200, status="parked", alive=False)])
        self.assertEqual(out, ["WAKE AUTH (expiry, 1 git-host token(s))"])
        self.assertEqual([s.split("|")[1] for s in self.sent()], ["AUTH"])

    def test_live_auth_is_preferred_over_a_parked_one(self):
        lanes = [mk("auth", status="parked", alive=False, name="AUTH-OLD"), mk("auth", last_ago=60)]
        self.run_hooks(lanes)
        self.assertEqual([s.split("|")[1] for s in self.sent()], ["AUTH"])

    def test_stopped_auth_is_still_skipped(self):
        self.assertEqual(self.run_hooks([mk("auth", last_ago=60, alive=False)]), [])
        self.assertEqual(self.renew_calls(), 0)


class TestLock(HookBase):
    """Two concurrent ticks must not double-send a wake or double-run register_renew."""

    def test_held_lock_skips_the_hooks_quietly_then_runs_once_released(self):
        import fcntl
        self.write_roles('[wake]\nwatch = "cron:30m"\n')
        lanes = [mk("watch", last_ago=3600)]
        lk = open(os.path.join(self.state, "tick-hooks.lock"), "a")
        self.addCleanup(lk.close)
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.run_hooks(lanes), [])
        self.assertEqual(self.sent(), [])
        self.assertFalse(os.path.exists(os.path.join(self.state, "wake.json")))
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
        self.assertEqual(self.run_hooks(lanes), ["WAKE WATCH (cron:30m, idle 60m)"])
        self.assertEqual(len(self.sent()), 1)

    def test_held_lock_skips_register_renew(self):
        import fcntl
        mark = os.path.join(self.td, "ran")
        self.write_roles('[register_renew]\nevery = "30m"\nrun = "touch %s"\n' % mark)
        lk = open(os.path.join(self.state, "tick-hooks.lock"), "a")
        self.addCleanup(lk.close)
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.run_hooks([]), [])
        self.assertFalse(os.path.exists(mark))
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
        self.run_hooks([])
        self.assertTrue(os.path.exists(mark))


class TestProbeTickIsReadOnly(unittest.TestCase):
    """lib/fleet_probe.py lane_activity reads `fleet tick --json`; it must never run the hooks (--no-hooks)."""

    def test_lane_activity_passes_no_hooks(self):
        td = tempfile.mkdtemp(prefix="tick-hooks-probe-")
        self.addCleanup(shutil.rmtree, td, True)
        argv = os.path.join(td, "argv")
        fb = os.path.join(td, "fleet")
        with open(fb, "w") as f:
            f.write('#!/bin/sh\nprintf "%%s\\n" "$@" > %s\necho "[]"\n' % argv)
        os.chmod(fb, 0o755)
        old = {k: os.environ.get(k) for k in ("FLEET_BIN", "FLEET_STATE")}
        os.environ["FLEET_BIN"] = fb
        os.environ["FLEET_STATE"] = td
        try:
            import fleet_probe
            self.assertEqual(fleet_probe.lane_activity(), {})
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        with open(argv) as f:
            self.assertEqual(f.read().split(), ["tick", "--json", "--no-hooks"])


class TestRegisterRenew(HookBase):
    def setUp(self):
        HookBase.setUp(self)
        self.log = os.path.join(self.state, "logs", "register-renew.log")
        self.stdin_copy = os.path.join(self.td, "stdin.json")
        self.cmd = self.script("reg", "cat > " + self.stdin_copy + '\necho "state=$FLEET_STATE"\necho oops >&2\n')

    def conf(self, run=None, extra=""):
        self.write_roles('[register_renew]\nevery = "30m"\nrun = "%s"\n%s' % (run or self.cmd, extra))

    def rec(self):
        with open(os.path.join(self.state, "register-renew.json")) as f:
            return json.load(f)

    def test_runs_records_and_honors_every(self):
        self.conf()
        lanes = [mk("route", name="ROUTE", sid="s1"), mk("worker", name="w1", sid="s2", cli="codex"),
                 mk("watch", status="parked")]
        out = self.run_hooks(lanes)
        self.assertEqual(out, ["RENEW ran (rc=0, next in 30m)"])
        self.assertEqual(self.rec(), {"at": "2027-01-15T08:00:00Z", "rc": 0})
        with open(self.stdin_copy) as f:
            self.assertEqual(json.load(f), [{"name": "ROUTE", "role": "route", "cli": "claude", "session_id": "s1"},
                                            {"name": "w1", "role": "worker", "cli": "codex", "session_id": "s2"}])
        with open(self.log) as f:
            txt = f.read()
        self.assertIn("state=" + self.state, txt)
        self.assertIn("oops", txt)
        # under every: nothing
        self.assertEqual(self.run_hooks(lanes, now=NOW + 1799), [])
        # at every: runs again, log appended
        self.assertEqual(self.run_hooks(lanes, now=NOW + 1800), ["RENEW ran (rc=0, next in 30m)"])
        with open(self.log) as f:
            self.assertEqual(f.read().count("state="), 2)

    def test_failing_command_records_rc_and_never_raises(self):
        self.conf(run=self.script("fail", "echo boom\nexit 7\n"))
        out = self.run_hooks([])
        self.assertEqual(out, ["RENEW failed (rc=7, see %s)" % self.log])
        self.assertEqual(self.rec()["rc"], 7)
        # a failed run is still a run: not retried inside every
        self.assertEqual(self.run_hooks([], now=NOW + 60), [])

    def test_timeout_kills_a_hung_command(self):
        self.conf(run="sleep 30 & sleep 30; wait")
        os.environ["FLEET_REGISTER_RENEW_TIMEOUT"] = "1"
        self.addCleanup(os.environ.pop, "FLEET_REGISTER_RENEW_TIMEOUT", None)
        t0 = time.time()
        out = self.run_hooks([])
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("RENEW failed (rc=124, see "), out)
        self.assertEqual(self.rec()["rc"], 124)

    def test_timeout_key_from_the_file_is_used(self):
        self.assertEqual(self.hooks.register_timeout({"timeout": "2m"}), 120)
        self.assertEqual(self.hooks.register_timeout({}), 60)


class TestNoFile(HookBase):
    def test_no_file_no_output_no_state(self):
        # no roles.toml at all: the hooks never even read the lanes
        def boom():
            raise AssertionError("facts read with no roles.toml")
        out = []
        self.hooks.run(boom, out.append)
        self.assertEqual(out, [])
        self.assertEqual(self.sent(), [])
        self.assertEqual(os.listdir(self.state), ["logs"])

    def test_file_with_nothing_configured_is_silent(self):
        self.write_roles('cost_tag = "acme-ops"\n[model]\ndefault = "sonnet"\n')
        self.assertEqual(self.run_hooks([mk("watch", last_ago=99999)]), [])
        self.assertEqual(os.listdir(self.state), ["logs"])

    def test_invalid_file_is_ignored(self):
        self.write_roles("[wake]\nwatch = nope\n")
        self.assertEqual(self.run_hooks([mk("watch", last_ago=99999)]), [])


class TestTickEndToEnd(unittest.TestCase):
    """bin/fleet tick on a temp state and a private tmux server."""

    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "tick-hooks-e2e-*"), "tickhooks")  # #913
        self.td = tempfile.mkdtemp(prefix="tick-hooks-e2e-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        os.makedirs(os.path.join(self.state, "inbox"))
        self.sock = "tickhooks%d" % os.getpid()
        # #308: drop TMUX and TMUX_PANE only. TMUX_TMPDIR stays, so `fleet tick` finds this test's -L server in the same
        # socket dir the test started it in, never in the default /tmp/tmux-UID one.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE")}
        no_host_tick(self.env, self.td)  # #383
        self.env.update({"FLEET_STATE": self.state, "FLEET_TMUX_SOCKET": self.sock, "FLEET_TMUX_SESSION": "fleet",
                         "FLEET_CLAUDE_HOME": os.path.join(self.td, "claude"), "CODEX_HOME": os.path.join(self.td, "codex"),
                         "FLEET_NOW": str(int(time.time()) + 7200), "FLEET_TICK_NO_MESH_SCAN": "1",
                         "FLEET_CDP_URL": "http://127.0.0.1:1", "HOME": self.td,
                         "FLEET_ROLES_FILE": os.path.join(self.td, "roles.toml")})
        script = os.path.join(self.state, "launch", "WATCH.sh")  # #388: the kit knows a lane's pane by its launch script
        os.makedirs(os.path.dirname(script))
        with open(script, "w") as f:
            f.write("exec sleep 300\n")
        guard_own_tmux(self.sock, None, [self.td])  # #913
        subprocess.check_call(["tmux", "-L", self.sock, "new-session", "-d", "-s", "fleet", "bash '%s'" % script])
        self.addCleanup(kill_own_tmux, self.sock)  # #305: a surviving server raises, so the test errors instead of leaking
        pane = subprocess.check_output(["tmux", "-L", self.sock, "list-panes", "-a", "-F", "#{pane_id}"]).decode().split()[0]
        roster = {"WATCH": {"name": "WATCH", "cli": "claude", "role": "watch", "pane": pane, "status": "live",
                            "mode": "goal", "session_id": None, "dir": self.td, "model": "opus", "pid": None,
                            "at": "2026-01-01T00:00:00Z", "lastActive": "2026-01-01T00:00:00Z"}}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        self.sendlog = os.path.join(self.td, "send.log")
        send = os.path.join(self.td, "send.sh")
        with open(send, "w") as f:
            f.write('#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> ' + self.sendlog + "\n")
        os.chmod(send, 0o755)
        self.env["FLEET_TICK_HOOKS_SEND"] = send

    def tick(self, *args):
        p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "tick"] + list(args), env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        return p.returncode, p.stdout, p.stderr

    def test_no_file_output_unchanged_and_hooks_wake_when_configured(self):
        rc, base, err = self.tick()
        self.assertEqual(rc, 0, err)
        self.assertNotIn("WAKE", base)
        # a file with nothing hook-shaped: byte for byte the same
        with open(self.env["FLEET_ROLES_FILE"], "w") as f:
            f.write('[model]\ndefault = "sonnet"\n')
        rc, same, err = self.tick()
        self.assertEqual(same, base)
        # cron wake: printed on stdout after the table; --no-hooks skips; --json stays valid JSON
        with open(self.env["FLEET_ROLES_FILE"], "w") as f:
            f.write('[wake]\nwatch = "cron:30m"\n')
        rc, out, err = self.tick("--no-hooks")
        self.assertEqual(out, base)
        self.assertFalse(os.path.exists(self.sendlog))
        rc, out, err = self.tick("--json")
        self.assertEqual(rc, 0, err)
        json.loads(out)
        self.assertIn("WAKE WATCH (cron:30m, idle ", err)
        self.assertNotIn("WAKE", out)
        os.remove(os.path.join(self.state, "wake.json"))
        rc, out, err = self.tick()
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith(base.splitlines()[0]), out)
        self.assertIn("WAKE WATCH (cron:30m, idle ", out)
        with open(self.sendlog) as f:
            self.assertEqual(f.read().count("fleet-tick|WATCH"), 2)  # the --json run and this one
        rc, again, err = self.tick()
        self.assertNotIn("WAKE", again)  # inside D: nothing more


    def test_expiry_wake_reaches_a_parked_auth_through_the_real_mesh_send(self):
        """No FLEET_TICK_HOOKS_SEND: the real `fleet_mesh.py send` runs, finds AUTH parked and runs
        `<FLEET_BIN> reopen AUTH --for-message` (lib/fleet_mesh.py reopen); FLEET_BIN is a fake that records argv."""
        self.env.pop("FLEET_TICK_HOOKS_SEND")
        with open(os.path.join(self.state, "roster.json")) as f:
            roster = json.load(f)
        roster["AUTH"] = {"name": "AUTH", "cli": "claude", "role": "auth", "pane": None, "status": "parked",
                          "mode": "prompt", "session_id": None, "dir": self.td, "model": "opus", "pid": None,
                          "at": "2026-01-01T00:00:00Z", "lastActive": "2026-01-01T00:00:00Z",
                          "parkedAt": "2026-01-01T00:00:00Z"}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(roster, f)
        with open(self.env["FLEET_ROLES_FILE"], "w") as f:
            f.write('[wake]\nauth = "expiry"\n[idle_park]\nauth = "15m"\n')
        ev = json.dumps({"type": "auth.token-expiring", "ref": "githost:github.com/acme", "title": "acme token"})
        renew = os.path.join(self.td, "renew.sh")
        with open(renew, "w") as f:
            f.write("#!/bin/sh\necho '%s'\n" % ev)
        os.chmod(renew, 0o755)
        self.env["FLEET_TICK_HOOKS_RENEW"] = renew
        reopened = os.path.join(self.td, "fake-fleet.argv")
        fb = os.path.join(self.td, "fake-fleet")
        with open(fb, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> %s\n' % reopened)
        os.chmod(fb, 0o755)
        self.env["FLEET_BIN"] = fb
        rc, out, err = self.tick()
        self.assertEqual(rc, 0, err)
        self.assertIn("WAKE AUTH (expiry, 1 git-host token(s))", out)
        with open(reopened) as f:
            self.assertIn("reopen AUTH --for-message", f.read().splitlines())
        with open(os.path.join(self.state, "inbox", "AUTH.jsonl")) as f:
            lines = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["from"], "fleet-tick")
        self.assertTrue(lines[0]["text"].startswith("WAKE (roles.toml wake expiry): 1 git-host token(s)"), lines)


if __name__ == "__main__":
    unittest.main()
