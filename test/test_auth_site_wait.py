"""#755 item 3: `fleet auth ask --site S` stores the site on the ask and shows it to AUTH, and `fleet auth wait --site S
--timeout N` (or --ask A<n>) blocks until AUTH reports the ask fixed: exit 0 fixed, 1 no such ask, 3 ended failed or
cancelled with no retry open, 124 timed out. Runs lib/fleet_auth.py through bin/fleet-auth with a temp FLEET_STATE,
the calling lane's FLEET_* vars dropped, and a stub `tmux` first on PATH that fails and records any call, so the live
fleet and every tmux server are untouched."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FA = os.path.join(ROOT, "bin", "fleet-auth")
FLEET = os.path.join(ROOT, "bin", "fleet")
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # fake, shaped like a GitHub PAT


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


class SiteWaitCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="authsitewait.")
        self.stub = os.path.join(self.st, "stubbin")
        os.makedirs(self.stub)
        self.tmux_calls = os.path.join(self.st, "tmux-calls")
        with open(os.path.join(self.stub, "tmux"), "w") as f:
            f.write("#!/bin/sh\necho \"$*\" >> '%s'\nexit 1\n" % self.tmux_calls)
        os.chmod(os.path.join(self.stub, "tmux"), 0o755)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE", "TMUX_TMPDIR")}
        self.env.update(FLEET_STATE=self.st, FLEET_TMUX_SOCKET="authsitewait-%d" % os.getpid(),
                        FLEET_CONFIG_DIR=os.path.join(self.st, "config"), FLEET_AUTH_WAIT_POLL="0.1",
                        PATH=self.stub + os.pathsep + self.env.get("PATH", "/usr/bin:/bin"))

    def tearDown(self):
        shutil.rmtree(self.st, ignore_errors=True)

    def _env(self, role, name):
        env = dict(self.env)
        if role:
            env["FLEET_ROLE"] = role
        if name:
            env["FLEET_NAME"] = name
        return env

    def run_fa(self, *args, role="worker", name="W1"):
        p = subprocess.run([FA] + list(args), env=self._env(role, name), capture_output=True, text=True, timeout=60)
        self.assertNotIn("Traceback", p.stdout + p.stderr)
        return p.returncode, p.stdout + p.stderr

    def ok(self, *args, **kw):
        rc, out = self.run_fa(*args, **kw)
        self.assertEqual(rc, 0, out)
        return out

    def auth(self, *args):
        return self.ok(*args, role="auth", name="AUTH")

    def log(self):
        return read_jsonl(os.path.join(self.st, "auth", "auth-log.jsonl"))

    def inbox(self, name):
        return read_jsonl(os.path.join(self.st, "inbox", name + ".jsonl"))

    def started_id(self):
        return [r for r in self.log() if r["event"] == "started"][-1]["id"]

    def spawn_wait(self, *args, role="worker", name="W2"):
        return subprocess.Popen([FA, "wait"] + list(args), env=self._env(role, name), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

    def finish(self, p, bound=20):
        out, _ = p.communicate(timeout=bound)
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    def assert_still_waiting(self, p, secs=0.6):
        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            if p.poll() is not None:  # read the output only once it has exited: a read on a live wait blocks
                self.fail("wait exited early, rc %s: %s" % (p.returncode, p.stdout.read()))
            time.sleep(0.05)


class TestAskSite(SiteWaitCase):
    def test_control_plain_ask_unchanged(self):
        """passes on base and branch: an ask with no --site keeps its old row and AUTH-ASK text."""
        out = self.ok("ask", "--what", "tracker token expired", "--why", "cannot read issues")
        self.assertIn("OK A1 asked AUTH: tracker token expired", out)
        self.assertIn("AUTH-ASK A1 from W1: tracker token expired (why: cannot read issues)",
                      json.dumps(self.inbox("AUTH")))
        self.assertNotIn("site", self.log()[0])

    def test_site_stored_on_ask_and_shown_to_auth(self):
        out = self.ok("ask", "--what", "SSO session expired", "--why", "build needs a registry token",
                      "--site", "sso-example")
        self.assertIn("OK A1 asked AUTH: SSO session expired (site sso-example)", out)
        r = self.log()[0]
        self.assertEqual((r["id"], r["event"], r["site"]), ("A1", "requested", "sso-example"))
        self.assertIn("AUTH-ASK A1 from W1: SSO session expired (site: sso-example) (why: build needs a "
                      "registry token)", json.dumps(self.inbox("AUTH")))
        st = self.ok("status", role="auth", name="AUTH")
        self.assertIn("site=sso-example", st)
        js = json.loads(self.ok("status", "--json", role="auth", name="AUTH"))
        self.assertEqual([a.get("site") for a in js["openAsks"]], ["sso-example"])

    def test_free_text_site_refused(self):
        rc, out = self.run_fa("ask", "--what", "x", "--site", "the sso thing")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FAIL", out)
        self.assertEqual(self.log(), [])

    def test_secret_shaped_site_refused_and_nothing_logged(self):
        rc, out = self.run_fa("ask", "--what", "x", "--site", TOKEN)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FAIL", out)
        self.assertNotIn(TOKEN, out)
        self.assertEqual(self.log(), [])
        self.assertEqual(self.inbox("AUTH"), [])


class TestWait(SiteWaitCase):
    def test_wait_needs_site_or_ask(self):
        rc, out = self.run_fa("wait", "--timeout", "1")
        self.assertEqual(rc, 1, out)
        self.assertIn("--site S or --ask", out)

    def test_wait_through_bin_fleet(self):
        """the user-facing entry point: bin/fleet dispatches `fleet auth wait` to bin/fleet-auth."""
        p = subprocess.run([FLEET, "auth", "wait", "--site", "nope", "--timeout", "0"], env=self._env("worker", "W1"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("no ask for site nope", p.stdout + p.stderr)
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        self.auth("resolve", "A1", "--note", "fixed")
        p = subprocess.run([FLEET, "auth", "wait", "--site", "sso-example", "--timeout", "0"],
                           env=self._env("worker", "W1"), capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("OK A1 fixed", p.stdout)

    def test_site_and_ask_together_or_bad_timeout_refused(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        for args in (("--site", "sso-example", "--ask", "A1", "--timeout", "1"),
                     ("--site", "sso-example", "--timeout", "nan"),
                     ("--site", "sso-example", "--timeout", "-1")):
            rc, out = self.run_fa("wait", *args)
            self.assertEqual(rc, 1, (args, out))
            self.assertIn("FAIL", out)

    def test_wait_with_no_ask_for_site_exits_1_at_once(self):
        t = time.monotonic()
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "30")
        self.assertEqual(rc, 1, out)
        self.assertIn("no ask for site sso-example", out)
        self.assertLess(time.monotonic() - t, 10)

    def test_wait_times_out_124(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        t = time.monotonic()
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "0.5", name="W2")
        self.assertEqual(rc, 124, out)
        self.assertIn("A1 still open", out)
        self.assertGreaterEqual(time.monotonic() - t, 0.5)

    def test_wait_exits_0_when_auth_signs_in_for_the_ask(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        p = self.spawn_wait("--site", "sso-example", "--timeout", "30")
        self.assert_still_waiting(p)
        self.auth("begin", "--what", "SSO sign-in", "--ask", "A1", "--site", "sso-example", "--flow", "session")
        self.assert_still_waiting(p, 0.4)  # a sign-in in progress is not fixed yet
        self.auth("end", self.started_id(), "--result", "ok")
        rc, out = self.finish(p)
        self.assertEqual(rc, 0, out)
        self.assertIn("OK A1 fixed", out)

    def test_wait_exits_0_on_resolve(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        p = self.spawn_wait("--site", "sso-example", "--timeout", "30")
        self.assert_still_waiting(p)
        self.auth("resolve", "A1", "--note", "session was live again")
        rc, out = self.finish(p)
        self.assertEqual(rc, 0, out)
        self.assertIn("A1 resolved", out)

    def test_wait_by_ask_id(self):
        self.ok("ask", "--what", "SSO expired")
        p = self.spawn_wait("--ask", "A1", "--timeout", "30")
        self.assert_still_waiting(p)
        self.auth("resolve", "A1", "--note", "fixed")
        rc, out = self.finish(p)
        self.assertEqual(rc, 0, out)

    def test_signin_for_site_without_the_ask_counts_only_after_the_ask(self):
        # an older ok sign-in for the same site does not fix a newer ask
        self.auth("begin", "--what", "SSO sign-in", "--site", "sso-example", "--flow", "session")
        self.auth("end", self.started_id(), "--result", "ok")
        self.ok("ask", "--what", "SSO expired again", "--site", "sso-example")  # same second: log order decides
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "0.5", name="W2")
        self.assertEqual(rc, 124, out)
        # a sign-in for the site begun after the ask, with no --ask, fixes it
        p = self.spawn_wait("--site", "sso-example", "--timeout", "30")
        self.assert_still_waiting(p)
        self.auth("begin", "--what", "SSO sign-in", "--site", "sso-example", "--flow", "session")
        self.auth("end", self.started_id(), "--result", "ok")
        rc, out = self.finish(p)
        self.assertEqual(rc, 0, out)

    def test_already_fixed_ask_exits_0_at_once(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        self.auth("resolve", "A1", "--note", "fixed")
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "0")
        self.assertEqual(rc, 0, out)

    def test_failed_signin_exits_3(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        p = self.spawn_wait("--site", "sso-example", "--timeout", "30")
        self.assert_still_waiting(p)
        self.auth("begin", "--what", "SSO sign-in", "--ask", "A1", "--site", "sso-example", "--flow", "session")
        self.auth("end", self.started_id(), "--result", "failed", "--note", "helper broke")
        rc, out = self.finish(p)
        self.assertEqual(rc, 3, out)
        self.assertIn("ended failed", out)

    def test_cancelled_signin_exits_3(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        self.auth("begin", "--what", "SSO sign-in", "--ask", "A1", "--site", "sso-example", "--flow", "session")
        self.auth("end", self.started_id(), "--result", "cancelled")
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "5")
        self.assertEqual(rc, 3, out)
        self.assertIn("ended cancelled", out)

    def test_wrong_account_end_keeps_waiting(self):
        """end logs wrong-account only through a configured identity check; the rows it writes are appended here."""
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        with open(os.path.join(self.st, "auth", "auth-log.jsonl"), "a") as f:
            for r in ({"id": "A2", "at": "2026-01-01T00:00:00Z", "event": "started", "by": "AUTH", "for": "W1",
                       "what": "SSO sign-in", "flow": "session", "ask": "A1", "site": "sso-example"},
                      {"id": "A2", "at": "2026-01-01T00:00:01Z", "event": "ended", "by": "AUTH", "for": "W1",
                       "what": "SSO sign-in", "result": "wrong-account", "ask": "A1"}):
                f.write(json.dumps(r) + "\n")
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "0.5")
        self.assertEqual(rc, 124, out)
        p = self.spawn_wait("--ask", "A1", "--timeout", "30")
        self.assert_still_waiting(p)
        self.auth("begin", "--what", "SSO sign-in again", "--ask", "A1", "--site", "sso-example", "--flow", "session")
        self.auth("end", self.started_id(), "--result", "ok")
        rc, out = self.finish(p)
        self.assertEqual(rc, 0, out)

    def test_newest_ask_for_the_site_is_the_one_waited_on(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        self.auth("resolve", "A1", "--note", "fixed")
        self.ok("ask", "--what", "SSO expired again", "--site", "sso-example", name="W3")
        rc, out = self.run_fa("wait", "--site", "sso-example", "--timeout", "0.3")
        self.assertEqual(rc, 124, out)
        self.assertIn("A2 still open", out)

    def test_wait_is_read_only_and_touches_no_tmux(self):
        self.ok("ask", "--what", "SSO expired", "--site", "sso-example")
        before = self.log()
        self.run_fa("wait", "--site", "sso-example", "--timeout", "0.3", name="W2")
        self.assertEqual(self.log(), before)
        self.assertFalse(os.path.exists(self.tmux_calls),
                         "tmux was called: %s" % (open(self.tmux_calls).read() if os.path.exists(self.tmux_calls)
                                                  else ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
