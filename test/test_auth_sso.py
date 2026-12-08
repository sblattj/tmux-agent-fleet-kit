"""Tests for the AWS SSO session watch (#385, lib/fleet_auth_sso.py via bin/fleet-auth): which cache files are sessions,
the lead time, one ask per expiry and stage, a renewal that hardly moves the expiry, and that no token is ever shown.

Every run uses a temp HOME with fixture cache files, a temp FLEET_STATE, a private tmux socket, an empty git-hosts.json
and a fake gh, so the real AWS cache, the live fleet and the real gh store are never touched."""
import datetime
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
FIX = os.path.join(ROOT, "test", "fixtures", "githost")
SECRET = "fixture-" + "value-never-shown"
NAME = "0a1b2c3d"
SESSION = NAME + "4e5f60718293a4b5c6d7e8f901234567"
URL = "https://sso.example.com/start"


def iso_in(hours, fmt="%Y-%m-%dT%H:%M:%SZ"):
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=hours)).strftime(fmt)


class SsoCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="ssotest.")
        self.cache = os.path.join(self.st, "home", ".aws", "sso", "cache")
        self.auth = os.path.join(self.st, "state", "auth")
        for d in (self.cache, self.auth, os.path.join(self.st, "gh", "tokens"), os.path.join(self.st, "gh", "active")):
            os.makedirs(d)
        with open(os.path.join(self.auth, "git-hosts.json"), "w") as f:
            f.write("[]")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "GH_", "GITHUB_", "AWS_")) and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(HOME=os.path.join(self.st, "home"), FLEET_STATE=os.path.join(self.st, "state"),
                        FLEET_TMUX_SOCKET="ssotest-%d" % os.getpid(), FLEET_AUTH_GH=os.path.join(FIX, "fake_gh"),
                        FAKE_GH_DIR=os.path.join(self.st, "gh"), FLEET_AUTH_GIT_API="http://127.0.0.1:9")

    def tearDown(self):
        for d, _, files in os.walk(os.path.join(self.st, "state")):  # no token or start URL in any state file
            for n in files:
                with open(os.path.join(d, n), errors="replace") as f:
                    text = f.read()
                self.assertNotIn(SECRET, text, n)
                self.assertNotIn("sso.example.com", text, n)
        shutil.rmtree(self.st, ignore_errors=True)

    def run_fa(self, *args, role="watch", **extra):
        env = dict(self.env, FLEET_ROLE=role, FLEET_NAME=role.upper(), **extra)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=60)
        out = p.stdout + p.stderr
        for bad in ("Traceback", SECRET, "sso.example.com"):
            self.assertNotIn(bad, out)
        self.assertEqual(p.returncode, 0, out)
        return out

    def put(self, name, age_hours=6, **fields):
        p = os.path.join(self.cache, name + ".json")
        with open(p, "w") as f:
            json.dump(fields, f)
        t = time.time() - age_hours * 3600
        os.utime(p, (t, t))

    def session(self, hours, age_hours=6, name=SESSION, expires=None, **more):
        self.put(name, age_hours, startUrl=URL, region="us-east-1", accessToken=SECRET, clientId="c", clientSecret=SECRET,
                 expiresAt=expires or iso_in(hours), registrationExpiresAt=iso_in(2000), **more)

    def asks(self):
        p = os.path.join(self.auth, "auth-log.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [r for r in map(json.loads, f) if r["event"] == "requested"]

    def flags(self, **extra):
        return {s["name"]: s["flag"] for s in json.loads(self.run_fa("doctor", "--no-keys", "--json", **extra))["awsSso"]}

    # ------------------------------------------------------------ which files are sessions

    def test_registrations_other_tokens_and_broken_files_are_not_sessions(self):
        self.session(5)
        self.put("registration-a", clientId="c", clientSecret=SECRET, expiresAt=iso_in(-5))
        self.put("registration-b", clientId="c", clientSecret=SECRET, expiresAt=iso_in(1, "%Y-%m-%dT%H:%M:%S.000Z"),
                 grantTypes=["x"], scopes=["y"])
        self.put("other-tool", accessToken=SECRET, refreshToken=SECRET, expiresAt=iso_in(-5), region="us-east-1")
        for name, text in (("half", '{"accessToken": "' + SECRET), ("list", "[1]"), ("empty", "")):
            with open(os.path.join(self.cache, name + ".json"), "w") as f:
                f.write(text)
        self.assertEqual(self.flags(), {NAME: "OK"})
        out = self.run_fa("renew")
        self.assertEqual([ln.split(":")[0] for ln in out.splitlines() if ln.startswith("aws-sso/")], ["aws-sso/" + NAME])
        self.assertEqual(self.asks(), [])

    def test_no_cache_dir_and_the_off_switch(self):
        self.session(1)
        self.assertEqual(self.flags(FLEET_AUTH_SSO="0"), {})
        self.assertNotIn("aws-sso/", self.run_fa("renew", FLEET_AUTH_SSO="0"))
        shutil.rmtree(self.cache)
        self.assertNotIn("aws-sso/", self.run_fa("renew"))
        self.assertEqual(self.asks(), [])

    def test_expiry_formats(self):
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%SUTC", "%Y-%m-%dT%H:%M:%S.123Z", "%Y-%m-%dT%H:%M:%S+00:00"):
            self.session(0, expires=iso_in(1, fmt))
            self.assertEqual(self.flags(), {NAME: "SOON"}, fmt)
        for bad in ("soon", 12, None, SECRET):
            self.session(0)
            with open(os.path.join(self.cache, SESSION + ".json"), "w") as f:
                json.dump({"accessToken": SECRET, "startUrl": URL, "expiresAt": bad}, f)
            self.assertEqual(self.flags(), {NAME: "UNKNOWN"})
            self.run_fa("renew")
        self.assertEqual(self.asks(), [])

    def test_a_session_the_cli_refreshes_and_an_old_one_are_not_due(self):
        self.session(-1, refreshToken=SECRET)
        self.session(-24 * 8, name="ffff0000old")
        self.assertEqual(self.flags(), {NAME: "AUTO", "ffff0000": "OLD"})
        self.assertIn("not watched, the AWS CLI refreshes it", self.run_fa("renew"))
        self.assertEqual(self.run_fa("renew", "--events"), "")
        self.assertEqual(self.asks(), [])

    # ------------------------------------------------------------ lead time, asks

    def test_lead_time(self):
        self.session(3)
        self.assertEqual(self.flags(), {NAME: "OK"})
        self.assertEqual(self.flags(FLEET_AUTH_SSO_LEAD_HOURS="4"), {NAME: "SOON"})
        self.session(1.5)
        self.assertEqual(self.flags(), {NAME: "SOON"})

    def test_auth_gets_a_due_line_and_no_ask_is_filed(self):
        self.session(1)
        self.assertRegex(self.run_fa("renew", role="auth"), r"aws-sso/%s: expires \S+ \(1\.0h, lead 2\.0h\): due, " % NAME)
        self.assertEqual(self.asks(), [])
        self.assertFalse(os.path.exists(os.path.join(self.auth, "slot.json")))  # no sign-in was begun

    def test_one_ask_per_expiry_and_stage_even_after_it_is_resolved(self):
        self.session(1)
        self.assertIn("asked AUTH A1", self.run_fa("renew"))
        self.assertIn("ask already open", self.run_fa("renew"))
        self.run_fa("resolve", "A1", "--note", "not needed today", role="auth")
        self.assertIn("already asked for this expiry (A1)", self.run_fa("renew"))
        gone = iso_in(-0.1)
        self.session(0, expires=gone)
        self.assertIn("asked AUTH A2", self.run_fa("renew"))
        self.run_fa("resolve", "A2", "--note", "not needed today", role="auth")
        self.assertIn("already asked for this expiry (A2)", self.run_fa("renew"))
        self.assertEqual(len(self.asks()), 2)
        self.assertTrue(self.asks()[1]["what"].startswith("renew AWS SSO session '%s' (expired at %s)" % (NAME, gone)))

    def test_runs_at_the_same_time_file_one_ask(self):
        self.session(1)
        env = dict(self.env, FLEET_ROLE="watch", FLEET_NAME="WATCH")
        ps = [subprocess.Popen([FA, "renew"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
              for _ in range(8)]
        outs = [p.communicate(timeout=60)[0] for p in ps]
        self.assertEqual([p.returncode for p in ps], [0] * 8, outs)
        self.assertEqual(len(self.asks()), 1, outs)
        self.assertEqual(sum("asked AUTH A1" in o for o in outs), 1, outs)
        self.assertEqual(sum("ask already open" in o for o in outs), 7, outs)

    def test_a_renewal_that_hardly_moves_the_expiry_is_not_asked_again_until_it_expires(self):
        self.session(1)
        self.assertIn("asked AUTH A1", self.run_fa("renew"))
        self.run_fa("resolve", "A1", "--note", "signed in", role="auth")
        self.session(1.2, age_hours=0)  # the portal session was live: the new token ends with it
        for role in ("watch", "auth"):
            out = self.run_fa("renew", role=role)
            self.assertIn("renewed already", out)
            self.assertNotIn("due", out)
        self.assertEqual(self.run_fa("renew", "--events"), "")
        self.assertEqual(len(self.asks()), 1)
        self.session(-0.1, age_hours=1.3)
        self.assertIn("asked AUTH A2", self.run_fa("renew"))
        self.run_fa("resolve", "A2", "--note", "signed in", role="auth")
        self.session(8, age_hours=0)  # after the portal session ended: a full new session
        self.assertIn(": ok", self.run_fa("renew"))
        self.session(1.5, age_hours=7)  # and that one is watched like the first (another expiry than the first)
        self.assertIn("asked AUTH A3", self.run_fa("renew"))

    # ------------------------------------------------------------ events, doctor

    def test_events_are_watch_events_with_a_stable_id(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_watch_contract as C
        from watch_sources import command
        when = iso_in(1)
        self.session(0, expires=when)
        one, two = (json.loads(self.run_fa("renew", "--events")) for _ in range(2))
        self.assertEqual((one["type"], one["ref"]), ("auth.sso-expiring", "aws-sso:" + NAME))
        self.assertEqual(one["eid"], two["eid"])
        src = command.CommandSource.__new__(command.CommandSource)
        src.cfg = {"name": "renew"}
        self.assertEqual(C.validate_event(vars(src.to_event(one))), [])
        self.assertEqual(src.to_event(one).eid, one["eid"])  # WATCH keeps the kit's id, so it dedupes on it
        self.session(-0.5)
        ev = json.loads(self.run_fa("renew", "--events"))
        self.assertEqual(ev["type"], "auth.sso-expired")
        self.assertNotEqual(ev["eid"], one["eid"])
        self.assertEqual(self.asks(), [])

    def test_doctor_lists_sessions(self):
        self.session(1)
        self.assertRegex(self.run_fa("doctor", "--no-keys"), r"SOON  %s  expires " % NAME)


if __name__ == "__main__":
    unittest.main()
