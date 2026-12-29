"""Tests for `fleet auth claude-login` (#77, lib/fleet_auth_claude.py via bin/fleet-auth): the account guard before
Authorize, the organization check after, the code never leaving the kit, and cleanup on every exit path.

Every run has a temp HOME, FLEET_STATE, TMPDIR and Claude config (FLEET_AUTH_CLAUDE_JSON), a fake `claude`
(FLEET_AUTH_CLAUDE) and a fake browser step (FLEET_AUTH_CLAUDE_DRIVER), so the real claude, the real ~/.claude.json
and the real browser are never reached. The wrong-account abort is tested only with fixture pages.

CdpFixtureCase drives the real default step (bin/fleet-auth-claude-cdp) against the fixture pages in a real browser,
only when FLEET_TEST_CDP_BASE names a CDP port; the pages are served from 127.0.0.1 and nothing leaves the machine."""
import glob
import http.server
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loopback_httpd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FA = os.path.join(ROOT, "bin", "fleet-auth")
FIX = os.path.join(ROOT, "test", "fixtures", "claude")
CODE = "FAKECODE0123456789abcdefXYZ#fakestate123"
EMAIL, ORG = "alice@example.com", "0000aaaa-1111-2222-3333-444455556666"
WRONG = "WRONGCODE9876543210zyxwvu#otherstate456"  # a code the fake claude refuses
DROPPED = "its last line was dropped: it could hold a secret"


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


def load_kit():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fa_claude_mod", os.path.join(ROOT, "lib", "fleet_auth.py"))
    fa = importlib.util.module_from_spec(spec)
    sys.modules["fa_claude_mod"] = fa
    spec.loader.exec_module(fa)
    return fa


def desk_line(rid, service, lane):
    return ("AUTH %s wrong account: the %s sign-in for %s did not land on the expected account "
            "(details: fleet auth log)" % (rid, service, lane))


class ClaudeLoginCase(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="cltest.")
        self.d = os.path.join(self.t, "fake")
        self.tmp = os.path.join(self.t, "tmp")
        os.makedirs(self.d)
        os.makedirs(self.tmp)
        self.cfg = os.path.join(self.t, "home", ".claude.json")
        os.makedirs(os.path.dirname(self.cfg))
        self.write_cfg(EMAIL, ORG)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FLEET_", "CLAUDE_", "CDP_")) and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(HOME=os.path.join(self.t, "home"), TMPDIR=self.tmp,
                        FLEET_STATE=os.path.join(self.t, "state"), FLEET_TMUX_SOCKET="cltest-%d" % os.getpid(),
                        FLEET_AUTH_CLAUDE=os.path.join(FIX, "fake_claude"), FLEET_AUTH_CLAUDE_JSON=self.cfg,
                        FLEET_AUTH_CLAUDE_DRIVER=json.dumps([os.path.join(FIX, "fake_driver")]),
                        FAKE_CLAUDE_DIR=self.d, FAKE_CLAUDE_CODE=CODE,
                        FAKE_PAGE="Logged in as ali***@example.com Organization: Example Org",
                        ANTHROPIC_API_KEY="sk-ant-api03-" + "x" * 40)  # must never reach the login
        self.outs = []

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def write_cfg(self, email, org):
        with open(self.cfg, "w") as f:
            json.dump({"oauthAccount": {"emailAddress": email, "organizationUuid": org}, "other": 1}, f)

    def run_fa(self, *args, role="auth", name="AUTH", **extra):
        env = dict(self.env, FLEET_ROLE=role, FLEET_NAME=name)
        env.update(extra)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=120)
        out = p.stdout + p.stderr
        self.outs.append(out)
        self.assertNotIn("Traceback", out)
        return p.returncode, out

    def log(self):
        return read_jsonl(os.path.join(self.t, "state", "auth", "auth-log.jsonl"))

    def rows(self, event):
        return [r for r in self.log() if r.get("event") == event]

    def driver_calls(self):
        return [r["action"] for r in read_jsonl(os.path.join(self.d, "driver.log"))]

    def claude_runs(self):
        return read_jsonl(os.path.join(self.d, "claude.log"))

    def assert_clean(self):
        """The code is in no output, log or state file; no code file or step dir is left; no login child runs."""
        blobs = list(self.outs)
        for dp, _, fs in os.walk(os.path.join(self.t, "state")):
            for fn in fs:
                with open(os.path.join(dp, fn), errors="replace") as f:
                    blobs.append(f.read())
        for b in blobs:
            self.assertNotIn(CODE.split("#")[0], b)
            self.assertNotIn(EMAIL, b)  # only the masked form is ever logged
        self.assertEqual(glob.glob(os.path.join(self.tmp, "fleet-claude-login.*")), [])
        # Only this test's own login children (pids fake_claude logged in this test's FAKE_CLAUDE_DIR): shards of
        # this file run at once, so a machine-wide `ps` name match would see another shard's fake_claude.
        for run in self.claude_runs():
            ps = subprocess.run(["ps", "-p", str(run["pid"]), "-o", "command="], capture_output=True, text=True).stdout
            self.assertNotIn(os.path.join(FIX, "fake_claude"), ps, "login child %d still runs" % run["pid"])

    # ------------------------------------------------------------ the guard

    def test_signed_in_as_expected_account_logs_in_with_no_human_step(self):
        rc, out = self.run_fa("claude-login")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK claude login: signed in as ali***@example.com, organization as expected", out)
        self.assertEqual(self.driver_calls(), ["whoami", "authorize", "close"])
        run = self.claude_runs()[0]
        self.assertEqual(run["argv"], ["auth", "login", "--claudeai"])
        self.assertFalse(run["apiKey"])
        self.assertIn(run["browser"], ("/usr/bin/true", "true"))
        self.assertTrue(run["tty"])
        self.assertTrue(all(r["url"] and r["argv"] == [r["action"]] for r in
                            read_jsonl(os.path.join(self.d, "driver.log"))
                            if r["action"] != "close"))  # URL in env, never argv
        self.assertEqual([r["flow"] for r in self.rows("started")], ["session"])
        self.assertEqual([r["result"] for r in self.rows("ended")], ["ok"])
        self.assertEqual(self.rows("claude-login")[-1]["result"], "ok")
        self.assert_clean()

    def test_claude_on_another_machine_is_an_argv_list_and_its_own_config(self):
        os.unlink(self.cfg)  # a fresh machine: no config, so no account to expect but the one named
        with open(self.cfg, "w") as f:
            f.write("{}")
        far = json.dumps(["env", "FAR=1", os.path.join(FIX, "fake_claude")])
        rc, out = self.run_fa("claude-login", FLEET_AUTH_CLAUDE=far)
        self.assertEqual((rc, self.claude_runs()), (1, []), out)  # no account named: refused before anything starts
        rc, out = self.run_fa("claude-login", "--expect-account", EMAIL, "--expect-org", ORG, FLEET_AUTH_CLAUDE=far,
                              FAKE_CLAUDE_NEW_EMAIL=EMAIL, FAKE_CLAUDE_NEW_ORG=ORG)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.claude_runs()[0]["argv"], ["auth", "login", "--claudeai"])
        self.assert_clean()

    def test_a_malformed_claude_argv_is_refused_before_anything_starts(self):
        for bad in ("[", "[]", '["claude", 1]', '[""]'):
            rc, out = self.run_fa("claude-login", FLEET_AUTH_CLAUDE=bad)
            self.assertEqual((rc, self.claude_runs(), self.rows("started")), (1, [], []), out)
            self.assertIn("FLEET_AUTH_CLAUDE must be", out)

    def test_browser_signed_in_as_another_account_aborts_before_authorize(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE_FILE=os.path.join(FIX, "consent-other.html"))
        self.assertEqual(rc, 3, out)
        self.assertIn("browser is signed in as bob***@example.com, expected ali***@example.com; nothing authorized",
                      out)
        self.assertEqual(self.driver_calls(), ["whoami", "close"])  # Authorize never clicked
        with open(self.cfg) as f:
            self.assertEqual(json.load(f)["oauthAccount"], {"emailAddress": EMAIL, "organizationUuid": ORG})
        self.assertEqual(self.rows("claude-login")[-1]["result"], "mismatch")
        self.assertEqual([r["result"] for r in self.rows("ended")], ["failed"])
        self.assert_clean()

    def test_same_prefix_other_domain_is_a_mismatch(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE="Logged in as ali***@example.org")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.driver_calls(), ["whoami", "close"])

    # ------------------------------------------------------------ DECIDE hears of a wrong account (#1194)

    def desk(self):
        rows = read_jsonl(os.path.join(self.t, "state", "inbox", "DECIDE.jsonl"))
        return [r["text"] for r in rows if not r["text"].startswith("AUTH heads-up:")]

    def test_another_account_in_the_browser_is_told_to_the_desk_once_per_ask(self):
        rc, out = self.run_fa("ask", "--what", "claude login expired", role="worker", name="W1")
        self.assertEqual(rc, 0, out)
        for _ in range(2):
            rc, out = self.run_fa("claude-login", "--ask", "A1", FAKE_PAGE_FILE=os.path.join(FIX, "consent-other.html"))
            self.assertEqual(rc, 3, out)
        first = self.rows("started")[0]["id"]
        self.assertEqual(self.desk(), [desk_line(first, "claude", "W1")])
        self.assert_clean()

    def test_another_account_after_the_code_is_told_to_the_desk(self):
        rc, out = self.run_fa("claude-login", FAKE_CLAUDE_NEW_EMAIL="mallory@example.net")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line("A1", "claude", "human")])
        self.assert_clean()

    def test_a_login_that_then_lands_on_another_account_is_told_again(self):
        rc, out = self.run_fa("ask", "--what", "claude login expired", role="worker", name="W1")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_fa("claude-login", "--ask", "A1", FAKE_PAGE_FILE=os.path.join(FIX, "consent-other.html"))
        self.assertEqual(rc, 3, out)
        rc, out = self.run_fa("claude-login", "--ask", "A1", FAKE_CLAUDE_NEW_EMAIL="mallory@example.net")
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [desk_line(r["id"], "claude", "W1") for r in self.rows("started")])

    def test_a_short_whole_other_address_is_told_to_the_desk(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE="Logged in as bo@other.example")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.desk(), [desk_line("A1", "claude", "human")])

    def test_an_address_masked_with_dots_is_not_reported_as_another_account(self):
        for page in ("a...e", "al...e", "al\u2026e"):
            rc, out = self.run_fa("claude-login", FAKE_PAGE="Logged in as %s@example.com" % page)
            self.assertEqual(rc, 3, out)
        self.assertEqual(self.desk(), [])

    def test_another_account_whose_dots_start_after_three_characters_is_told(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE="Logged in as mal...y@other.example")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.desk(), [desk_line("A1", "claude", "human")])

    def test_no_account_readable_after_the_code_tells_the_desk_nothing(self):
        wrap = os.path.join(self.t, "torn_claude")
        with open(wrap, "w") as f:  # the config is torn once the login is over
            f.write('#!/bin/sh\n"%s" "$@"\nrc=$?\necho \'{"oauthAcc\' > "%s"\nexit $rc\n'
                    % (os.path.join(FIX, "fake_claude"), self.cfg))
        os.chmod(wrap, 0o755)
        rc, out = self.run_fa("claude-login", "--expect-account", EMAIL, "--expect-org", ORG,
                              FLEET_AUTH_CLAUDE=json.dumps([wrap]))
        self.assertEqual(rc, 4, out)
        self.assertEqual(self.desk(), [])

    def test_an_ordinary_failure_tells_the_desk_nothing(self):
        for env, want in (({"FAKE_PAGE_FILE": os.path.join(FIX, "signin.html")}, 3),  # no account was read
                          ({"FAKE_DRIVER_MODE": "fail"}, 1),
                          ({"FAKE_DRIVER_CODE": WRONG}, 1)):
            rc, out = self.run_fa("claude-login", **env)
            self.assertEqual(rc, want, out)
        self.assertEqual(self.desk(), [])

    def test_an_unwritable_desk_inbox_keeps_the_result_and_says_so(self):
        box = os.path.join(self.t, "state", "inbox", "DECIDE.jsonl")
        wrap = os.path.join(self.t, "breaking_driver")
        with open(wrap, "w") as f:  # begin's heads-up is written by now: break the inbox mid-run
            f.write('#!/bin/sh\n[ -d "%s" ] || { rm -f "%s"; mkdir "%s"; }\nexec "%s" "$@"\n'
                    % (box, box, box, os.path.join(FIX, "fake_driver")))
        os.chmod(wrap, 0o755)
        rc, out = self.run_fa("claude-login", FAKE_PAGE_FILE=os.path.join(FIX, "consent-other.html"),
                              FLEET_AUTH_CLAUDE_DRIVER=json.dumps([wrap]))
        self.assertEqual(rc, 3, out)
        self.assertIn("DECIDE was not told", out)
        self.assertEqual([r["result"] for r in self.rows("ended")], ["failed"])

    # ------------------------------------------------------------ waiting for a fresh sign-in (#897)

    def during_the_wait(self, act, secs="20", **env):
        """Run a login whose fresh sign-in takes `secs`; `act` runs once the kit has started waiting for it."""
        def later():
            end = time.time() + 20
            while "reauth" not in self.driver_calls() and time.time() < end:
                time.sleep(0.05)
            act()
        th = threading.Thread(target=later)
        th.start()
        t = time.time()
        rc, out = self.run_fa("claude-login", "--reauth-wait", "60", FAKE_REAUTH_SECS=secs, **env)
        th.join()
        self.assertEqual(rc, 1, out)
        self.assertLess(time.time() - t, 15, out)  # stopped, not waited out
        self.assertEqual(self.driver_calls(), ["whoami", "signin", "reauth", "close"])
        self.assert_clean()
        return out

    def side(self, *args, **kw):
        rc, out = self.run_fa(*args, **kw)
        self.assertEqual(rc, 0, out)

    def test_a_fresh_sign_in_done_by_the_step_needs_no_hand(self):
        rc, out = self.run_fa("claude-login", FAKE_REAUTH_SECS="0", FAKE_SIGNIN="ok")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("REAUTH NEEDED", out)
        self.assertEqual(self.driver_calls(), ["whoami", "signin", "reauth", "authorize", "close"])
        self.assert_clean()

    def test_a_picker_without_the_account_ends_the_login(self):
        rc, out = self.run_fa("claude-login", FAKE_REAUTH_SECS="0", FAKE_SIGNIN="stop")
        self.assertEqual(rc, 1, out)
        self.assertNotIn("REAUTH NEEDED", out)
        self.assertIn("fake signin says stop for ali***@example.com; nothing authorized", out)
        self.assertEqual(self.driver_calls(), ["whoami", "signin", "close"])
        self.assert_clean()

    def test_a_whole_other_address_that_starts_the_same_is_a_mismatch(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE="Logged in as alicia@example.com")
        self.assertEqual(rc, 3, out)
        self.assertIn("another account that starts like ali***@example.com; nothing authorized", out)
        self.assertNotIn("alicia", out)
        self.assertEqual(self.driver_calls(), ["whoami", "close"])

    def test_a_freeze_stops_the_wait(self):
        out = self.during_the_wait(lambda: self.side("freeze", "--reason", "stop", role="decide", name="DECIDE"))
        self.assertIn("sign-ins were frozen; nothing authorized", out)

    def test_ending_the_sign_in_stops_the_wait(self):
        out = self.during_the_wait(lambda: self.side("end", self.rows("started")[0]["id"], "--result", "failed"))
        self.assertIn("this sign-in was ended or its slot was taken over; nothing authorized", out)

    def test_the_cli_exiting_stops_the_wait(self):
        self.assertIn("claude auth login ended early", self.during_the_wait(lambda: None, FAKE_CLAUDE_EXIT_AFTER="3"))

    def test_the_wait_is_cut_to_what_the_slot_has_left(self):
        rc, out = self.run_fa("claude-login", "--reauth-wait", "60", FAKE_REAUTH_SECS="0", FLEET_AUTH_SLOT_SECS="260")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"waiting up to 1\d s|waiting up to 1\ds|waiting up to 20s")
        rc, out = self.run_fa("claude-login", "--reauth-wait", "60", FAKE_REAUTH_SECS="0", FLEET_AUTH_SLOT_SECS="200")
        self.assertEqual(rc, 1, out)
        self.assertIn("no time left to wait", out)
        self.assertNotIn("REAUTH NEEDED", out)

    def test_a_slot_gone_before_the_wait_is_named_not_a_crash(self):
        kit = load_kit()
        kit.read_slot = lambda: None  # never this box's real sign-in state
        why = "this sign-in was ended or its slot was taken over"
        for stop, want in ((lambda: why, why), (lambda: "", "no time left to wait")):  # gone before, gone in between
            res = kit.claude._fresh_sign_in(["false"], {"reason": "r"}, {}, 60, "x", "A1", stop)
            self.assertIn(want, res["reason"])

    def test_reauth_needed_reaches_a_file_while_the_login_waits(self):
        path = os.path.join(self.t, "out.txt")

        def read():
            with open(path) as g:
                return g.read()
        with open(path, "w") as f:
            p = subprocess.Popen([FA, "claude-login"], env=dict(self.env, FLEET_ROLE="auth", FLEET_NAME="AUTH",
                                                                FAKE_REAUTH_SECS="8"), stdout=f, stderr=f)
            end = time.time() + 7
            while "REAUTH NEEDED" not in read() and time.time() < end:
                time.sleep(0.1)
            self.assertIsNone(p.poll())
            self.assertIn("in tab " + "A" * 32, read())
            self.assertEqual(p.wait(30), 0)

    def test_an_account_line_with_anything_before_the_address_is_unreadable(self):
        parse = load_kit().claude.parse_logged_in
        for t in ("x\u25cf\u25cfali***@example.com", "b\u2026ali@example.com", "\u00e9ali@example.com",
                  "Carol Smith. Not you? Ask ali***@example.com"):
            self.assertIsNone(parse("Logged in as " + t), t)
        for t in ("ali***@example.com", ": ali***@example.com", "A. Person (ali***@example.com)"):
            self.assertEqual(parse("Logged in as" + (t if t[0] == ":" else " " + t)), ("ali", "example.com"), t)

    def test_signed_out_page_is_a_mismatch(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE_FILE=os.path.join(FIX, "signin.html"))
        self.assertEqual(rc, 3, out)
        self.assertIn("no readable 'Logged in as'", out)
        self.assertEqual(self.driver_calls(), ["whoami", "close"])
        self.assert_clean()

    def test_page_hiding_the_first_characters_is_a_mismatch(self):
        rc, out = self.run_fa("claude-login", FAKE_PAGE="Logged in as a***@example.com")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.driver_calls(), ["whoami", "close"])

    def test_organization_changed_after_login_fails(self):
        rc, out = self.run_fa("claude-login", FAKE_CLAUDE_NEW_ORG="9999ffff-0000-0000-0000-000000000000")
        self.assertEqual(rc, 4, out)
        self.assertIn("in another organization", out)
        self.assertEqual(self.rows("claude-login")[-1]["result"], "account-changed")
        self.assertEqual([r["result"] for r in self.rows("ended")], ["failed"])
        self.assert_clean()

    def test_email_changed_after_login_fails(self):
        rc, out = self.run_fa("claude-login", FAKE_CLAUDE_NEW_EMAIL="mallory@example.net")
        self.assertEqual(rc, 4, out)
        self.assertIn("as mal***@example.net", out)

    # ------------------------------------------------------------ --expect-account (the caller picks the account)

    BOB, BOB_ORG = "bob@example.com", "bbbb0000-1111-2222-3333-444455556666"

    def test_expected_account_other_than_the_config_logs_in_as_it(self):
        rc, out = self.run_fa("claude-login", "--expect-account", self.BOB, "--expect-org", self.BOB_ORG,
                              FAKE_PAGE_FILE=os.path.join(FIX, "consent-other.html"),
                              FAKE_CLAUDE_NEW_EMAIL=self.BOB, FAKE_CLAUDE_NEW_ORG=self.BOB_ORG)
        self.assertEqual(rc, 0, out)
        self.assertIn("signed in as bob***@example.com, organization as expected", out)
        self.assertEqual(self.driver_calls(), ["whoami", "authorize", "close"])

    def test_expected_account_but_browser_on_the_config_account_aborts(self):
        rc, out = self.run_fa("claude-login", "--expect-account", self.BOB, "--expect-org", self.BOB_ORG)
        self.assertEqual(rc, 3, out)
        self.assertIn("signed in as ali***@example.com, expected bob***@example.com", out)
        self.assertEqual(self.driver_calls(), ["whoami", "close"])
        self.assert_clean()

    def test_expected_account_lands_in_another_org_fails(self):
        rc, out = self.run_fa("claude-login", "--expect-account", self.BOB, "--expect-org", self.BOB_ORG,
                              FAKE_PAGE_FILE=os.path.join(FIX, "consent-other.html"),
                              FAKE_CLAUDE_NEW_EMAIL=self.BOB, FAKE_CLAUDE_NEW_ORG=ORG)
        self.assertEqual(rc, 4, out)
        self.assertIn("in another organization", out)

    def test_expected_account_with_no_org_refuses_before_anything_starts(self):
        rc, out = self.run_fa("claude-login", "--expect-account", self.BOB)
        self.assertEqual(rc, 1, out)
        self.assertIn("pass --expect-org", out)
        self.assertEqual(self.claude_runs(), [])
        self.assertEqual(self.rows("started"), [])

    def test_expected_account_that_is_the_config_one_uses_its_org(self):
        rc, out = self.run_fa("claude-login", "--expect-account", "Alice@Example.com")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_fa("claude-login", "--expect-account", "Alice@Example.com",
                              FAKE_CLAUDE_NEW_ORG="9999ffff-0000-0000-0000-000000000000")
        self.assertEqual(rc, 4, out)

    def test_expected_account_must_be_a_full_address(self):
        for bad in ("bob", "bob***@example.com", "b\u2022\u2022@example.com"):
            rc, out = self.run_fa("claude-login", "--expect-account", bad, "--expect-org", self.BOB_ORG)
            self.assertEqual(rc, 1, out)
            self.assertIn("must be a full email address", out)
        self.assertEqual(self.claude_runs(), [])

    def test_no_recorded_account_refuses_before_anything_starts(self):
        with open(self.cfg, "w") as f:
            json.dump({"oauthAccount": {"emailAddress": EMAIL}}, f)
        rc, out = self.run_fa("claude-login")
        self.assertEqual(rc, 1, out)
        self.assertIn("refusing", out)
        self.assertEqual(self.claude_runs(), [])
        self.assertEqual(self.rows("started"), [])

    def test_only_auth_or_the_human_logs_in(self):
        rc, out = self.run_fa("claude-login", role="worker", name="W1")
        self.assertEqual(rc, 1, out)
        self.assertIn("only AUTH runs sign-ins", out)
        self.assertEqual(self.claude_runs(), [])

    def test_frozen_sign_ins_stop_it(self):
        rc, out = self.run_fa("freeze", "--reason", "incident", role="route", name="ROUTE")
        self.assertEqual(rc, 0, out)
        rc, out = self.run_fa("claude-login")
        self.assertNotEqual(rc, 0, out)
        self.assertEqual(self.claude_runs(), [])

    def test_authorize_url_off_the_allowlist_is_refused(self):
        rc, out = self.run_fa("claude-login", FAKE_CLAUDE_URL="https://claude.ai.example.net/oauth/authorize?state=x")
        self.assertEqual(rc, 1, out)
        self.assertIn("not on the allowlist", out)
        self.assertEqual(self.driver_calls(), [])
        self.assert_clean()

    def test_step_that_prints_the_code_is_discarded(self):
        rc, out = self.run_fa("claude-login", FAKE_DRIVER_MODE="leak")
        self.assertEqual(rc, 1, out)
        self.assertIn("looked like a secret", out)
        self.assert_clean()

    def test_authorize_failure_cleans_up(self):
        rc, out = self.run_fa("claude-login", FAKE_DRIVER_MODE="fail")
        self.assertEqual(rc, 1, out)
        self.assertIn("authorize: no Authorize button", out)
        self.assert_clean()

    def failed_login(self, fail=None, *args):
        """A login whose typed code the CLI refuses, printing `fail`. Returns (output, the two failed rows' notes).
        Neither the code typed nor a half of it may be anywhere."""
        extra = {} if fail is None else {"FAKE_CLAUDE_FAIL": fail}
        rc, out = self.run_fa("claude-login", *args, FAKE_DRIVER_CODE=WRONG, **extra)
        self.assertEqual(rc, 1, out)
        notes = [self.rows("claude-login")[-1]["note"], self.rows("ended")[-1]["note"]]
        for text in [out] + notes:
            for part in [WRONG] + WRONG.split("#"):
                self.assertNotIn(part, text)
        self.assert_clean()
        return out, notes

    def test_wrong_code_fails(self):
        out, notes = self.failed_login()
        want = "claude auth login exited 1; it said: OAuth error: invalid code"
        self.assertIn(want, out)
        self.assertEqual(notes, [want, want])
        self.assertEqual(self.rows("ended")[-1]["result"], "failed")

    def test_the_echo_of_the_code_is_never_the_error_line(self):
        out, notes = self.failed_login("")  # nothing printed: only the terminal's echo of what was typed
        self.assertEqual(notes, ["claude auth login exited 1"] * 2)
        self.assertNotIn("it said", out)

    def test_the_line_has_the_code_its_halves_tokens_urls_and_emails_masked(self):
        fail = ("\x1b[31mLogin failed\x1b[0m\x07: bad {code} ({left} / {right}) for carol.d@example.net with "
                "sk-ant-oat01-AbCdEf0123456789 at https://example.com/cb?code=abc&state=def")
        out, notes = self.failed_login(fail, "--json")
        want = ("claude auth login exited 1; it said: Login failed: bad [code] ([code] / [code]) for [email] with "
                "[hidden] at [url]")
        reply = next(ln for ln in out.splitlines() if ln.startswith("{"))
        self.assertEqual(json.loads(reply)["reason"], want)
        self.assertEqual(notes, [want, want])

    def test_a_line_that_could_still_hold_a_secret_is_dropped_and_said(self):
        for fail in ("error: cut off code {left:.12}", "error: the password is hunter2!"):
            fail = fail.replace("{left:.12}", WRONG[:12])
            out, notes = self.failed_login(fail)
            self.assertEqual(notes, ["claude auth login exited 1; %s" % DROPPED] * 2)
            self.assertNotIn(WRONG[:12], out)
            self.assertNotIn("hunter2", out)

    def test_a_long_line_is_cut(self):
        _, notes = self.failed_login("error: " + "very long words " * 40)
        self.assertTrue(notes[0].endswith("..."), notes[0])
        self.assertLess(len(notes[0]), 220)

    def test_a_cli_that_ends_before_the_code_says_why(self):
        out = self.during_the_wait(lambda: None, FAKE_CLAUDE_EXIT_AFTER="3",
                                   FAKE_CLAUDE_FAIL="Error: connect ECONNREFUSED")
        self.assertIn("claude auth login ended early; nothing authorized; it said: Error: connect ECONNREFUSED", out)

    def test_what_it_said_right_before_it_ended_is_kept(self):
        """#1123: nobody reads for two seconds after it printed its error and ended; macOS drops unread output sooner."""
        c = load_kit().claude
        cli = c._Login(argv=[sys.executable, "-c", "print('\\nError: connect ECONNREFUSED', flush=True)"])
        try:
            time.sleep(2)
            cli.drain()
            end = time.time() + 20
            while not cli.done() and time.time() < end:
                time.sleep(0.05)
            self.assertTrue(cli.done(), "it never ended")
            self.assertEqual(c.last_error(cli.said()), ("Error: connect ECONNREFUSED", False))
        finally:
            cli.kill()

    def test_a_cli_with_unread_output_can_be_ended(self):
        c = load_kit().claude
        cli = c._Login(argv=[sys.executable, "-c", "print('x' * 9000, flush=True); import time; time.sleep(600)"])
        self.assertTrue(select.select([cli.fd], [], [], 20)[0], "it printed nothing")
        cli.kill()
        end = time.time() + 20
        while not cli.done() and time.time() < end:
            time.sleep(0.05)
        self.assertTrue(cli.done())

    def test_a_kit_started_without_stdin_and_stdout_still_hears_the_cli(self):
        code = ("import os, sys; sys.path.insert(0, %r); import fleet_auth_claude as c; "
                "cli = c._Login(argv=[sys.executable, '-c', 'print(\"heard\")'])\n"
                "while cli.read(5): pass\n"
                "cli.kill(); sys.stderr.write(cli.buf)" % os.path.join(ROOT, "lib"))
        r = subprocess.run(["bash", "-c", 'exec "$0" -c "$1" <&- >&-', sys.executable, code], stderr=subprocess.PIPE,
                           text=True, timeout=60)
        self.assertIn("heard", r.stderr)

    def test_the_line_picked_from_what_the_cli_printed(self):
        c = load_kit().claude
        pick = lambda text: c.last_error(text, WRONG)
        left, right = WRONG.split("#")
        self.assertEqual(pick(""), ("", False))
        for echo in (WRONG + "\r\n", "Paste code here if prompted > " + WRONG, left[:5], "*" * 30 + right[-4:]):
            self.assertEqual(pick(echo), ("", False), echo)
        self.assertEqual(pick("Error: bad request\r\n    at login (cli.js:1:2)\r\n}\r\n"), ("Error: bad request", False))
        self.assertEqual(pick("OAuth\x1b[1Cerror:\x1b[1Cstatus code 400"), ("OAuth error: status code 400", False))
        self.assertEqual(pick("Still waiting\r\n"), ("Still waiting", False))
        self.assertEqual(pick("error " + " ".join(left)), ("", True))  # spaced out: still the code
        for secret in ('{"error":"x","access_token":"abcdefgh"}', "failed: Bearer abcdefghij",
                       "failed: id 0000aaaa-1111-2222-3333-444455556666", "failed for carol%40example.net"):
            line, _ = pick(secret)
            for bad in ("abcdefgh", "444455556666", "carol"):
                self.assertNotIn(bad, line, secret)

    def test_no_shape_of_the_line_lets_a_secret_through(self):
        c = load_kit().claude
        left, right = WRONG.split("#")
        pieces = [left[i:i + 6] for i in range(len(left) - 5)] + [right[i:i + 6] for i in range(len(right) - 5)]
        for text in ("".join(ch + "\b*" for ch in WRONG),
                     "error: bad " + "-".join(left[i:i + 4] for i in range(0, len(left), 4)),
                     "error: bad " + ".".join(left[i:i + 3] for i in range(0, len(left), 3)),
                     "error: invalid code %s\u2026%s" % (left[:7], right[-7:]),
                     "\u2502 %s \u2502\r\n\u2502 %s \u2502" % (left, right[-7:])):
            line, _ = c.last_error(text, WRONG)
            self.assertEqual([p for p in pieces if p in line], [], (text, line))
        for text, bad in ((r'{"message":"{\"password\":\"hunter2xy\"}"}', "hunter2"),
                          (r'Error {\"refresh_token\":\"abCD1234efGH\"}', "abCD1234"),
                          ("Error: denied for carol.danvers@exam\u2026", "carol"),
                          ("Error: denied for carol.danvers@\r\nexample.com", "carol"),
                          ("Error: denied for carol@b\u00fccher.de", "carol"),
                          (r"Error: denied for carol\u0040example.net", "carol"),
                          ("Error: denied for carol@corp", "carol"),
                          ("Error: denied for miles.o'brien@example.com", "miles"),
                          ("Error: denied for carol=work@example.com", "carol"),
                          ("error at https://example.com/cb?code='abc123XY'", "abc123"),
                          ("Error: bad redirect /cb?code='abc123XY'", "abc123"),
                          ("Error: GET /magic?Ab12cd34ef failed", "Ab12cd"),
                          ("Error: rejected ab12CD34ef/GH56ij78KL/mn90OP12qr", "GH56ij"),
                          ("Error: invalid access token abCD1234efGH", "abCD1234")):
            line, _ = c.last_error(text, WRONG)
            self.assertNotIn(bad, line, (text, line))

    def test_the_line_still_says_why(self):
        c = load_kit().claude
        for text, want in (
                ("Login rejected by server (403)\r\nEnter code: " + WRONG, "Login rejected by server (403)"),
                ("AxiosError: Request failed with status code 403\r\n  isAxiosError: true,",
                 "AxiosError: Request failed with status code 403"),
                ("Error: connect ECONNRESET\r\n    at AxiosError.from (file.js:1:2)", "Error: connect ECONNRESET"),
                ('{\r\n "type": "permission_error",\r\n "message": "Organization disabled"\r\n}\r\n'
                 ' "type": "permission_error"', '"message": "Organization disabled"'),
                ("Error: UNABLE_TO_GET_ISSUER_CERT_LOCALLY", "Error: UNABLE_TO_GET_ISSUER_CERT_LOCALLY"),
                ("Error: ERR_SSL_TLSV1_ALERT_PROTOCOL_VERSION", "Error: ERR_SSL_TLSV1_ALERT_PROTOCOL_VERSION"),
                ("Failed to exchange token: ECONNREFUSED 127.0.0.1:443",
                 "Failed to exchange token: ECONNREFUSED 127.0.0.1:443"),
                ("OAuth error: invalid_grant", "OAuth error: invalid_grant"),
                ("Error fetching token: getaddrinfo ENOTFOUND", "Error fetching token: getaddrinfo ENOTFOUND"),
                ("OAuth error: status 400\x1b[12;1HPaste code here if prompted > ", "OAuth error: status 400")):
            self.assertEqual(c.last_error(text, WRONG), (want, False), text)

    def test_the_rest_of_the_url_line_is_no_reason(self):
        c = load_kit().claude
        cli = c._Login.__new__(c._Login)
        cli.drain = lambda quiet=0.0: None
        cli.mark(partial=True)
        cli.tail = "4wXy7z\r\n\r\nPaste code here if prompted > "
        self.assertEqual(c.last_error(cli.said(), ""), ("", False))

    # ------------------------------------------------------------ the kit's own parser on the fixture pages

    def test_parse_logged_in_on_fixture_pages(self):
        c = load_kit().claude

        def page(fn):
            with open(os.path.join(FIX, fn)) as f:
                return re.sub(r"<[^>]+>", " ", f.read())
        self.assertEqual(c.parse_logged_in(page("consent-match.html")), ("ali", "example.com"))
        self.assertTrue(c.matches(c.parse_logged_in(page("consent-match.html")), EMAIL))
        self.assertFalse(c.matches(c.parse_logged_in(page("consent-other.html")), EMAIL))
        self.assertIsNone(c.parse_logged_in(page("signin.html")))
        self.assertIsNone(c.parse_logged_in("Logged in as a•••@example.com"))
        self.assertEqual(c.parse_logged_in("Signed in as: Alice@Example.COM"), ("ali", "example.com"))
        self.assertFalse(c.matches(None, EMAIL))
        self.assertFalse(c.matches(("al", "example.com"), "al@example.com"))
        self.assertEqual(c.mask(EMAIL), "ali***@example.com")
        self.assertTrue(c.url_ok("https://claude.ai/oauth/authorize?x=1"))
        self.assertTrue(c.url_ok("https://platform.claude.com/oauth/authorize?x=1"))
        self.assertFalse(c.url_ok("https://claude.ai.evil.example/oauth/authorize"))
        self.assertFalse(c.url_ok("http://claude.ai/oauth/authorize"))
        self.assertFalse(c.url_ok("http://127.0.0.1:9/oauth/authorize"))


@unittest.skipUnless(os.environ.get("FLEET_TEST_CDP_BASE"), "set FLEET_TEST_CDP_BASE to a browser's CDP port")
class CdpFixtureCase(ClaudeLoginCase):
    """The real default step against fixture consent pages in a real browser."""

    def setUp(self):
        super().setUp()
        hits = self.hits = []

        class H(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path.split("?")[0])
                if self.path.startswith("/oauth/authorize"):
                    name = "consent-other.html" if "other=1" in self.path else "consent-match.html"
                elif self.path.startswith("/oauth/code/callback"):
                    name = None
                else:
                    self.send_error(404)
                    return
                body = b"<html><body>Authorization code copied</body></html>"
                if name:
                    with open(os.path.join(FIX, name), "rb") as f:
                        body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

        self.srv = loopback_httpd.ThreadingServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        self.env.update(CDP_BASE=os.environ["FLEET_TEST_CDP_BASE"], FLEET_AUTH_CLAUDE_HOSTS="127.0.0.1",
                        FLEET_AUTH_CLAUDE_DRIVER=json.dumps([os.path.join(ROOT, "bin", "fleet-auth-claude-cdp")]),
                        FAKE_CLAUDE_URL=base + "/oauth/authorize?code=true&state=fakestate123", FLEET_AUTH_CDP_WAIT="15")
        self.base = base
        self.before = {t["id"] for t in self.pages()}

    def pages(self):
        with urllib.request.urlopen(os.environ["FLEET_TEST_CDP_BASE"].rstrip("/") + "/json/list") as r:
            return [t for t in json.loads(r.read()) if t.get("type") == "page"]

    def fixture_tabs(self):
        """Tabs this test opened: new since setUp AND on this test's own server. Never any other tab."""
        return [t["id"] for t in self.pages() if t["id"] not in self.before and t.get("url", "").startswith(self.base)]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        try:
            for tid in self.fixture_tabs():
                urllib.request.urlopen(os.environ["FLEET_TEST_CDP_BASE"].rstrip("/") + "/json/close/" + tid)
        except OSError:
            pass
        super().tearDown()

    def test_real_step_matching_page_clicks_authorize_and_passes_the_code(self):
        rc, out = self.run_fa("claude-login")
        self.assertEqual(rc, 0, out)
        self.assertIn("/oauth/code/callback", self.hits)
        self.assertEqual(self.fixture_tabs(), [])
        self.assert_clean()

    def test_real_step_other_account_page_never_clicks_authorize(self):
        rc, out = self.run_fa("claude-login", FAKE_CLAUDE_URL=self.base + "/oauth/authorize?other=1&state=fakestate123")
        self.assertEqual(rc, 3, out)
        self.assertIn("bob***@example.com", out)
        self.assertNotIn("/oauth/code/callback", self.hits)
        self.assertEqual(self.fixture_tabs(), [])  # the aborted consent page was closed
        self.assert_clean()

    # the fake-driver cases above add nothing here
    for _n in [n for n in dir(ClaudeLoginCase) if n.startswith("test_")]:
        locals()[_n] = None
    del _n


if __name__ == "__main__":
    unittest.main()
