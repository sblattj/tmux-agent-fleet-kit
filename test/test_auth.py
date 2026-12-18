"""Tests for the AUTH desk verbs (lib/fleet_auth.py via bin/fleet-auth): role guards, one sign-in at a time, the
heads-up to DECIDE before `started`, the number to match shown big and logged, unexpected pushes routed to DECIDE,
freeze/thaw, verdicts (a clean end is assumed-expected with no ask, anomalies flagged after the fact), secret refusal, append-only log, trace. Every run
uses a temp FLEET_STATE and a private tmux socket; the calling lane's FLEET_* vars are dropped so the live fleet is
never touched."""
import time
import signal
import shlex
import select
import pty
import datetime
import json
import os
import shutil
import zlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FA = os.path.join(ROOT, "bin", "fleet-auth")
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # fake, shaped like a GitHub PAT


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(ln) for ln in f if ln.strip()]


def read_text(p):
    with open(p) as f:
        return f.read()


class AuthCase(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="authtest.")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(FLEET_STATE=self.st, FLEET_TMUX_SOCKET="authtest-%d" % os.getpid())

    def tearDown(self):
        shutil.rmtree(self.st, ignore_errors=True)

    def run_fa(self, *args, role="", name="", **extra):
        env = dict(self.env)
        if role:
            env["FLEET_ROLE"] = role
        if name:
            env["FLEET_NAME"] = name
        env.update(extra)
        p = subprocess.run([FA] + list(args), env=env, capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def ok(self, *args, **kw):
        rc, out = self.run_fa(*args, **kw)
        self.assertEqual(rc, 0, out)
        return out

    def refused(self, *args, **kw):
        rc, out = self.run_fa(*args, **kw)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("FAIL", out)
        self.assertNotIn("Traceback", out)
        return out

    def log(self):
        return read_jsonl(os.path.join(self.st, "auth", "auth-log.jsonl"))

    def inbox(self, name):
        return read_jsonl(os.path.join(self.st, "inbox", name + ".jsonl"))

    def status(self):
        return json.loads(self.ok("status", "--json"))


class TestEnvIsolation(AuthCase):
    def test_writes_only_under_temp_state(self):
        self.ok("ask", "--what", "cli token expired", role="worker", name="W1")
        self.assertTrue(os.path.exists(os.path.join(self.st, "auth", "auth-log.jsonl")))
        self.assertEqual(self.status()["log"], os.path.join(self.st, "auth", "auth-log.jsonl"))


class TestAsk(AuthCase):
    def test_worker_ask_lands_in_auth_inbox_and_log(self):
        out = self.ok("ask", "--what", "tracker token expired", "--why", "cannot read issues", role="worker", name="W1")
        self.assertIn("OK A1 asked AUTH", out)
        msgs = self.inbox("AUTH")
        self.assertEqual(len(msgs), 1)
        self.assertIn("AUTH-ASK A1 from W1: tracker token expired", json.dumps(msgs[0]))
        r = self.log()[0]
        self.assertEqual((r["id"], r["event"], r["by"]), ("A1", "requested", "W1"))
        self.assertEqual([a["id"] for a in self.status()["openAsks"]], ["A1"])

    def test_fleet_auth_name_override(self):
        self.ok("ask", "--what", "sso expired", role="worker", name="W1", FLEET_AUTH="AUTH2")
        self.assertEqual(len(self.inbox("AUTH2")), 1)
        self.assertEqual(self.inbox("AUTH"), [])

    def test_empty_what_refused(self):
        self.refused("ask", "--what", "  ", role="worker")


class TestRoleGuards(AuthCase):
    def test_only_auth_or_human_begins(self):
        for r in ("worker", "route", "decide", "watch", "learn"):
            out = self.refused("begin", "--what", "sso", role=r)
            self.assertIn("only AUTH runs sign-ins", out)
            self.assertIn("fleet auth ask", out)
        self.assertEqual([x for x in self.log() if x["event"] == "started"], [])
        self.assertEqual(self.inbox("DECIDE"), [])
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")  # control

    def test_only_auth_or_human_ends_and_shows_numbers(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.refused("number", "42", role="worker")
        self.refused("end", "A1", "--result", "ok", role="worker")
        self.ok("number", "42", role="auth", name="AUTH")
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")

    def test_freeze_thaw_roles(self):
        for r in ("auth", "worker", "watch", "learn"):
            self.refused("freeze", "--reason", "x", role=r)
        self.ok("freeze", "--reason", "hold", role="route", name="ROUTE")
        self.refused("thaw", role="auth")
        self.ok("thaw", role="decide", name="DECIDE")
        self.ok("freeze", "--reason", "hold", role="decide", name="DECIDE")
        self.ok("thaw")  # the human


class TestNoMfaDefaultGate(AuthCase):
    def test_begin_needs_no_recorded_default(self):
        """Pushes are allowed now: a sign-in starts with nothing recorded about the MFA method."""
        out = self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.assertIn("OK A1 started", out)
        rc, out = self.run_fa("mfa-default", "code")
        self.assertNotEqual(rc, 0, "the mfa-default verb is gone")


class TestSlot(AuthCase):
    def test_one_at_a_time(self):
        self.ok("begin", "--what", "sso one", role="auth", name="AUTH")
        out = self.refused("begin", "--what", "sso two", role="auth", name="AUTH")
        self.assertIn("one at a time", out)
        self.assertEqual(len([x for x in self.log() if x["event"] == "started"]), 1)
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")
        self.assertIsNone(self.status()["slot"])
        self.ok("begin", "--what", "sso two", role="auth", name="AUTH")  # control: freed slot

    def test_stale_slot_broken_with_warn(self):
        self.ok("begin", "--what", "sso one", role="auth", name="AUTH")
        sp = os.path.join(self.st, "auth", "slot.json")
        s = json.loads(read_text(sp))
        s["at"] = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=120)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        with open(sp, "w") as f:
            json.dump(s, f)
        self.refused("begin", "--what", "sso two", role="auth", name="AUTH")  # 120 s < 900 s default
        out = self.ok("begin", "--what", "sso two", role="auth", name="AUTH", FLEET_AUTH_SLOT_SECS="60")
        self.assertIn("WARN broke stale sign-in slot A1", out)
        self.assertIn("slot-broken", [x["event"] for x in self.log()])
        v = self.status()["verdicts"]
        self.assertEqual(v["A1"], "broken")
        self.assertEqual(v["A2"], "open")


class TestHeadsUp(AuthCase):
    def test_heads_up_in_decide_before_started(self):
        self.ok("ask", "--what", "cloud sso expired", role="worker", name="W1")
        out = self.ok("begin", "--what", "cloud sso", "--ask", "A1", "--match", "42", role="auth", name="AUTH")
        self.assertIn("OK A2 started: cloud sso for W1 (password) match 42", out)
        msgs = self.inbox("DECIDE")
        self.assertEqual(len(msgs), 1)
        text = json.dumps(msgs[0])
        self.assertIn("AUTH heads-up: sign-in A2, cloud sso for W1, starting now (fresh password sign-in); "
                      "match 42 on the prompt", text)
        started = [x for x in self.log() if x["event"] == "started"][0]
        self.assertLessEqual(msgs[0].get("ts") or msgs[0].get("at") or "", started["at"])
        self.assertEqual(started["ask"], "A1")
        self.assertEqual(self.status()["openAsks"], [], "the served ask is no longer open")

    def test_session_flow_named_in_heads_up_and_row(self):
        self.ok("begin", "--what", "cloud sso device code", "--flow", "session", role="auth", name="AUTH")
        self.assertIn("reuses a signed-in browser session", json.dumps(self.inbox("DECIDE")))
        self.assertEqual(self.log()[-1]["flow"], "session")
        rc, out = self.run_fa("begin", "--what", "x", "--flow", "magic", role="auth")
        self.assertNotEqual(rc, 0)
        self.assertIn("invalid choice", out)

    def test_heads_up_failure_starts_nothing(self):
        inbox = os.path.join(self.st, "inbox")
        os.makedirs(os.path.join(inbox, "DECIDE.jsonl"))  # a directory: the heads-up can't be written
        self.refused("begin", "--what", "sso", role="auth", name="AUTH")
        self.assertEqual([x for x in self.log() if x["event"] == "started"], [])
        self.assertIsNone(self.status()["slot"])

    def test_bad_match_and_unknown_ask_refused(self):
        self.refused("begin", "--what", "sso", "--match", "4 2;rm", role="auth")
        self.refused("begin", "--what", "sso", "--ask", "A99", role="auth")


class TestNumber(AuthCase):
    def test_number_printed_big_logged_and_sent_to_decide(self):
        self.ok("ask", "--what", "cloud sso expired", role="worker", name="W3")
        self.ok("begin", "--what", "cloud sso", "--ask", "A1", role="auth", name="AUTH")
        out = self.ok("number", "47", role="auth", name="AUTH")
        self.assertIn("MATCH THIS NUMBER (A2, cloud sso for W3", out)
        banner = out.split("MATCH THIS NUMBER", 1)[1]
        self.assertGreaterEqual(sum(1 for ln in banner.splitlines() if "##" in ln), 5, "a 5-row block banner")
        row = [x for x in self.log() if x["event"] == "number-shown"][-1]
        self.assertEqual((row["id"], row["match"], row["for"]), ("A2", "47", "W3"))
        self.assertTrue(row["at"])
        self.assertIn("AUTH A2: match 47 now", json.dumps(self.inbox("DECIDE")))
        self.assertEqual([n["match"] for n in self.status()["numbers"]], ["47"])

    def test_every_number_logged(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.ok("number", "12", role="auth", name="AUTH")
        self.ok("number", "98", "A1", role="auth", name="AUTH")
        self.assertEqual([x["match"] for x in self.log() if x["event"] == "number-shown"], ["12", "98"])

    def test_begin_with_match_prints_banner(self):
        out = self.ok("begin", "--what", "sso", "--match", "35", role="auth", name="AUTH")
        self.assertIn("MATCH THIS NUMBER", out)

    def test_number_without_signin_refused(self):
        out = self.refused("number", "42", role="auth", name="AUTH")
        self.assertIn("unexpected-push", out)
        self.refused("number", "4;2", role="auth", name="AUTH")


class TestUnexpectedPush(AuthCase):
    def test_announced_push_is_not_an_anomaly(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.ok("number", "42", role="auth", name="AUTH")
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")
        self.assertEqual(self.status()["anomalies"], [])
        self.assertNotIn("ANOMALY", json.dumps(self.inbox("DECIDE")))

    def test_unannounced_push_logged_and_routed_to_decide(self):
        self.ok("ask", "--what", "sso", role="worker", name="W1")
        out = self.ok("unexpected-push", "--note", "phone buzzed, nothing announced", role="worker", name="W9")
        self.assertIn("push-unexpected logged", out)
        row = self.log()[-1]
        self.assertEqual(row["event"], "push-unexpected")
        self.assertIn("A1 requested by W1", row["near"])
        msg = json.dumps(self.inbox("DECIDE"))
        self.assertIn("AUTH ANOMALY", msg)
        self.assertIn("no sign-in covers that time", msg)
        self.assertEqual(len(self.status()["anomalies"]), 1)

    def test_decide_needs_quote(self):
        self.refused("unexpected-push", role="decide", name="DECIDE")
        self.ok("unexpected-push", "--quote", "got a push I did not ask for", role="decide", name="DECIDE")

    def test_far_time_has_no_near_rows(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        far = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.ok("unexpected-push", "--at", far)
        self.assertEqual(self.log()[-1]["near"], [])


class TestFreeze(AuthCase):
    def test_freeze_blocks_begin_thaw_lifts(self):
        self.ok("freeze", "--reason", "sign-in freeze until re-test", role="route", name="ROUTE")
        out = self.refused("begin", "--what", "sso", role="auth", name="AUTH")
        self.assertIn("frozen", out)
        self.assertIn("sign-in freeze until re-test", out)
        self.ok("ask", "--what", "sso expired", role="worker", name="W1")  # asks still land while frozen
        self.ok("thaw", role="route", name="ROUTE")
        self.refused("thaw", role="route")  # not frozen any more
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")


class TestVerdicts(AuthCase):
    def signin(self, result="ok"):
        self.ok("begin", "--what", "sso", "--for", "W1", role="auth", name="AUTH")
        rid = [x for x in self.log() if x["event"] == "started"][-1]["id"]
        self.ok("end", rid, "--result", result, role="auth", name="AUTH")
        return rid

    def test_end_ok_is_assumed_expected_with_no_ask(self):
        """#74: a clean end needs no confirmation; nothing asks DECIDE or opens a decision."""
        self.ok("begin", "--what", "sso", "--for", "W1", role="auth", name="AUTH")
        decide_before = len(self.inbox("DECIDE"))
        self.assertEqual(decide_before, 1, "the heads-up before the sign-in stays")
        rid = [x for x in self.log() if x["event"] == "started"][-1]["id"]
        out = self.ok("end", rid, "--result", "ok", role="auth", name="AUTH")
        self.assertEqual(self.status()["verdicts"][rid], "assumed-expected")
        self.assertEqual(len(self.inbox("DECIDE")), decide_before, "end sends DECIDE nothing")
        self.assertFalse(os.path.exists(os.path.join(self.st, "decisions.jsonl")), "no decision is opened")
        lane = json.dumps(self.inbox("W1"))
        self.assertIn("AUTH %s ok-unverified: sso" % rid, lane)  # no identities.json here (#714)
        self.assertNotIn("unconfirmed", lane + out)
        self.assertNotIn("confirm", lane + out)
        st = self.ok("status")
        self.assertIn("sign-ins: none pending", st)

    def test_pass_on_human_as_expected_still_works(self):
        rid = self.signin()
        self.refused("confirm", rid, "--as-expected", role="auth")  # AUTH can't confirm its own run
        self.refused("confirm", rid, "--as-expected", role="decide")  # DECIDE needs the human's words
        self.assertEqual(self.status()["verdicts"][rid], "assumed-expected")
        self.ok("confirm", rid, "--as-expected", "--quote", "only the one I approved", role="decide", name="DECIDE")
        self.assertEqual(self.status()["verdicts"][rid], "pass")

    def test_failed_signin_never_passes(self):
        rid = self.signin("failed")
        self.ok("confirm", rid, "--as-expected")
        self.assertEqual(self.status()["verdicts"][rid], "fail")

    def test_confirm_before_end_refused(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.refused("confirm", "A1", "--as-expected")

    def test_confirm_unexpected_fails_and_routes(self):
        rid = self.signin()
        self.ok("confirm", rid, "--unexpected")
        s = self.status()
        self.assertEqual(s["verdicts"][rid], "fail")
        self.assertEqual(len(s["anomalies"]), 1)
        self.assertIn("AUTH ANOMALY %s" % rid, json.dumps(self.inbox("DECIDE")))
        self.assertIsNone(s["freeze"], "an anomaly is routed, not an automatic freeze")


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestAnomalyAfterTheFact(AuthCase):
    """#74: with no confirmation asked, `unexpected-push --at T` is how a sign-in is called out later. It marks the
    earlier sign-ins whose window covers T, assumed-expected and pass ones included; others keep their verdict."""

    def seed_earlier(self):
        """Two sign-ins hours ago, written as rows the engine wrote then: A1 at -3h (assumed-expected), A2 at -1h
        (pass, confirmed by the human). Rows are appended in time order, like the engine's own."""
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        t1, t2 = now - datetime.timedelta(hours=3), now - datetime.timedelta(hours=1)
        rows = [
            {"id": "A1", "at": _iso(t1), "event": "started", "by": "AUTH", "for": "W1", "what": "sso", "flow": "password"},
            {"id": "A1", "at": _iso(t1 + datetime.timedelta(minutes=2)), "event": "ended", "by": "AUTH", "for": "W1",
             "what": "sso", "result": "ok"},
            {"id": "A2", "at": _iso(t2), "event": "started", "by": "AUTH", "for": "W2", "what": "git host",
             "flow": "session"},
            {"id": "A2", "at": _iso(t2 + datetime.timedelta(minutes=1)), "event": "ended", "by": "AUTH", "for": "W2",
             "what": "git host", "result": "ok"},
            {"id": "A2", "at": _iso(t2 + datetime.timedelta(minutes=3)), "event": "confirmed", "by": "human",
             "for": "W2", "what": "git host", "result": "as-expected"},
        ]
        os.makedirs(os.path.join(self.st, "auth"), exist_ok=True)
        with open(os.path.join(self.st, "auth", "auth-log.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        return t1, t2

    def test_earlier_assumed_expected_signin_marked_by_time(self):
        t1, _ = self.seed_earlier()
        self.assertEqual(self.status()["verdicts"], {"A1": "assumed-expected", "A2": "pass"})
        before = self.log()
        out = self.ok("unexpected-push", "--at", _iso(t1 + datetime.timedelta(minutes=1)), "--note", "that was weird")
        self.assertIn("anomaly: A1", out)
        v = self.status()["verdicts"]
        self.assertEqual(v["A1"], "anomaly")
        self.assertEqual(v["A2"], "pass", "a sign-in far from the reported time keeps its verdict")
        self.assertEqual(self.log()[:len(before)], before, "every earlier row is kept as it was")
        self.assertEqual(self.log()[-1]["signins"], ["A1"])
        msg = json.dumps(self.inbox("DECIDE"))
        self.assertIn("AUTH ANOMALY", msg)
        self.assertIn("marked as anomaly: A1 (sso for W1)", msg)
        self.assertIn("sign-ins marked: A1", self.ok("status"))

    def test_earlier_passed_signin_marked_and_slack_window(self):
        _, t2 = self.seed_earlier()
        # 4 min after A2 ended: inside the 5 min slack
        self.ok("unexpected-push", "--at", _iso(t2 + datetime.timedelta(minutes=5)))
        self.assertEqual(self.status()["verdicts"], {"A1": "assumed-expected", "A2": "anomaly"})

    def test_time_outside_every_window_marks_nothing(self):
        _, t2 = self.seed_earlier()
        out = self.ok("unexpected-push", "--at", _iso(t2 + datetime.timedelta(minutes=20)))
        self.assertNotIn("anomaly:", out)
        self.assertEqual(self.status()["verdicts"], {"A1": "assumed-expected", "A2": "pass"})
        self.assertNotIn("signins", self.log()[-1])
        self.assertIn("no sign-in covers that time", json.dumps(self.inbox("DECIDE")))

    def test_signin_named_directly(self):
        self.seed_earlier()
        out = self.ok("unexpected-push", "--signin", "A1", "--quote", "A1 was not me", role="decide", name="DECIDE")
        self.assertIn("anomaly: A1", out)
        self.assertEqual(self.status()["verdicts"]["A1"], "anomaly")
        self.refused("unexpected-push", "--signin", "A9")

    def test_engine_written_signin_marked_later_by_its_started_time(self):
        """Rows the engine itself wrote: begin, end ok, then unexpected-push --at that started row's time."""
        self.ok("begin", "--what", "sso", "--for", "W1", role="auth", name="AUTH")
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")
        self.assertEqual(self.status()["verdicts"]["A1"], "assumed-expected")
        at = [r for r in self.log() if r["event"] == "started"][0]["at"]
        out = self.ok("unexpected-push", "--at", at, role="worker", name="W9")
        self.assertIn("anomaly: A1", out)
        self.assertEqual(self.status()["verdicts"]["A1"], "anomaly")

    def test_bare_hhmm_marks_under_the_utc_and_the_local_reading(self):
        """A bare HH:MM is matched as UTC and as local (the human may read it off their phone), like trace."""
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")
        t = datetime.datetime.strptime(self.log()[0]["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        la = datetime.timezone(datetime.timedelta(hours=-8))  # America/Los_Angeles in November
        for label, hhmm in (("utc", t.strftime("%H:%M")), ("local", t.astimezone(la).strftime("%H:%M"))):
            out = self.ok("unexpected-push", "--at", hhmm, TZ="America/Los_Angeles")
            self.assertIn("anomaly: A1", out, label)
        # control: a clock time 3 h away from the sign-in under both readings (UTC-8: 8 h apart) marks nothing
        far = (t + datetime.timedelta(hours=3)).strftime("%H:%M")
        out = self.ok("unexpected-push", "--at", far, TZ="America/Los_Angeles")
        self.assertNotIn("anomaly:", out)
        self.assertNotIn("signins", self.log()[-1])

    def test_flag_while_open_survives_the_end(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.ok("unexpected-push", "--signin", "A1")
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")
        self.assertEqual(self.status()["verdicts"]["A1"], "anomaly")


class TestSecrets(AuthCase):
    def test_secret_text_refused_everywhere(self):
        self.ok("ask", "--what", "first", role="worker")
        before = len(self.log())
        self.refused("ask", "--what", "use " + TOKEN, role="worker")
        self.refused("ask", "--what", "sso", "--why", TOKEN, role="worker")
        self.refused("begin", "--what", TOKEN, role="auth")
        self.refused("freeze", "--reason", TOKEN)
        self.refused("unexpected-push", "--note", TOKEN)
        self.assertEqual(len(self.log()), before)
        self.assertEqual(len(self.inbox("AUTH")), 1)
        self.assertNotIn(TOKEN, read_text(os.path.join(self.st, "auth", "auth-log.jsonl")))
        self.ok("ask", "--what", "gh token for one owner expired", role="worker")  # control


class TestAppendOnly(AuthCase):
    def test_log_only_grows(self):
        p = os.path.join(self.st, "auth", "auth-log.jsonl")
        prev = ""
        for args, kw in ((("ask", "--what", "sso"), {"role": "worker"}),
                         (("begin", "--what", "sso"), {"role": "auth"}),
                         (("number", "42"), {"role": "auth"}),
                         (("end", "A2", "--result", "ok"), {"role": "auth"}),
                         (("confirm", "A2", "--as-expected"), {}),
                         (("unexpected-push",), {}),
                         (("freeze", "--reason", "r"), {}),
                         (("thaw",), {})):
            self.ok(*args, **kw)
            cur = read_text(p)
            self.assertTrue(cur.startswith(prev) and len(cur) > len(prev), args)
            prev = cur
        self.assertEqual([r["id"] for r in self.log()][:2], ["A1", "A2"])


class TestTraceAndHelpers(AuthCase):
    def test_trace_finds_who_asked(self):
        self.ok("ask", "--what", "sso expired", role="worker", name="W7")
        self.ok("begin", "--what", "sso", "--ask", "A1", role="auth", name="AUTH")
        t = self.log()[-1]["at"]
        rows = json.loads(self.ok("trace", t, "--json"))
        self.assertIn("W7", [r["by"] for r in rows if r["event"] == "requested"])
        far = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(json.loads(self.ok("trace", far, "--json")), [])

    def test_helpers_by_reference(self):
        out = self.ok("helpers")
        self.assertIn("no helpers file", out)
        hp = os.path.join(self.st, "my-helpers.json")
        with open(hp, "w") as f:
            json.dump([{"name": "sso-login", "ref": "~/bin/sso-login-with-code", "use": "expired sso"}], f)
        out = self.ok("helpers", FLEET_AUTH_HELPERS=hp)
        self.assertIn("sso-login\t~/bin/sso-login-with-code\texpired sso", out)

    def test_example_helpers_file_parses(self):
        out = self.ok("helpers", FLEET_AUTH_HELPERS=os.path.join(ROOT, "docs", "auth-helpers.example.json"))
        self.assertIn("cloud-sso-device-login", out)


def _utc(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestWakeDecide(AuthCase):
    """#71: begin and number wake DECIDE (native route, like peer_send) before they return; DECIDE never gets keys."""

    def live_roster(self):
        with open(os.path.join(self.st, "roster.json"), "w") as f:
            json.dump({"AUTH": {"cli": "claude", "role": "auth", "pane": "%901", "status": "running"},
                       "DECIDE": {"cli": "claude", "role": "decide", "pane": "%902", "status": "running"}}, f)

    def test_begin_from_auth_claude_session_wakes_decide_before_started(self):
        self.live_roster()
        out = self.ok("begin", "--what", "sso", "--flow", "session", role="auth", name="AUTH", CLAUDECODE="1",
                      FLEET_WAKE_SPAWN="0")
        lines = out.splitlines()
        wl = [i for i, ln in enumerate(lines) if ln.startswith("WAKE-DECIDE before you start: SendMessage to=\"DECIDE\"")]
        st = [i for i, ln in enumerate(lines) if ln.startswith("OK A1 started")]
        self.assertTrue(wl and st and wl[0] < st[0], out)
        self.assertIn("AUTH heads-up: sign-in A1", lines[wl[0]])
        ib = self.inbox("DECIDE")
        self.assertEqual(ib[-1].get("native"), "pending")
        self.assertIn("AUTH heads-up: sign-in A1", ib[-1]["text"])

    def test_number_wakes_decide_too(self):
        self.live_roster()
        self.ok("begin", "--what", "sso", role="auth", name="AUTH", CLAUDECODE="1", FLEET_WAKE_SPAWN="0")
        out = self.ok("number", "42", role="auth", name="AUTH", CLAUDECODE="1", FLEET_WAKE_SPAWN="0")
        self.assertIn("WAKE-DECIDE before you start: SendMessage to=\"DECIDE\" with exactly this text, now: AUTH A1: "
                      "match 42 now", out)
        self.assertEqual(self.inbox("DECIDE")[-1].get("native"), "pending")

    def test_control_not_a_claude_session_no_hint(self):
        self.live_roster()
        out = self.ok("begin", "--what", "sso", role="auth", name="AUTH", CLAUDECODE="", FLEET_WAKE_SPAWN="0",
                      FLEET_TMUX_SOCKET="authtest-none-%d" % os.getpid())
        self.assertNotIn("WAKE-DECIDE", out)
        self.assertNotIn("native", self.inbox("DECIDE")[-1])


class TestTraceTimes(AuthCase):
    """A bare HH:MM is UTC (the log's zone), whatever zone the host is in; the local reading is searched too."""

    def started_at(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        return datetime.datetime.strptime(self.log()[-1]["at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc)

    def test_bare_hhmm_matches_utc_rows_on_a_host_west_and_east_of_utc(self):
        t = self.started_at()
        for tz in ("America/Los_Angeles", "Asia/Tokyo", "UTC"):
            rows = json.loads(self.ok("trace", t.strftime("%H:%M"), "--json", TZ=tz))
            self.assertIn("started", [r["event"] for r in rows], tz)
            out = self.ok("trace", t.strftime("%H:%M"), TZ=tz)
            self.assertNotIn("did not come from AUTH", out, tz)
            self.assertIn("UTC reading: ", out)
            self.assertIn(" UTC = ", out)
            self.assertIn(" local (", out)

    def test_full_iso_and_local_offset_time_match(self):
        t = self.started_at()
        self.assertEqual(len(json.loads(self.ok("trace", _utc(t), "--json", TZ="America/Los_Angeles"))), 1)
        off = t.astimezone(datetime.timezone(datetime.timedelta(hours=-8))).strftime("%Y-%m-%dT%H:%M:%S-08:00")
        self.assertEqual(len(json.loads(self.ok("trace", off, "--json", TZ="Asia/Tokyo"))), 1)
        far = t - datetime.timedelta(hours=3)
        self.assertEqual(json.loads(self.ok("trace", _utc(far), "--json")), [])

    def test_bare_local_clock_time_found_too_and_both_windows_printed(self):
        t = self.started_at()
        la = t.astimezone(datetime.timezone(datetime.timedelta(hours=-8)))  # LA in winter; the test pins TZ
        out = self.ok("trace", la.strftime("%H:%M"), TZ="America/Los_Angeles")
        self.assertIn("started", out)
        self.assertIn("local reading: ", out)


class TestBreachAndExpected(AuthCase):
    def test_breach_row_tells_auth_and_keeps_only_the_host(self):
        out = self.ok("breach", "--url", "https://device.example.com/activate?user_code=ABCD-EFGH", "--note",
                      "cli sign-in", role="worker", name="W3")
        self.assertIn("breach logged for lane W3", out)
        r = self.log()[-1]
        self.assertEqual((r["event"], r["for"], r["url"]), ("breach", "W3", "https://device.example.com"))
        self.assertNotIn("ABCD", read_text(os.path.join(self.st, "auth", "auth-log.jsonl")))
        self.assertIn("AUTH BREACH %s: lane W3" % r["id"], json.dumps(self.inbox("AUTH")))
        s = self.status()
        self.assertEqual(len(s["breaches"]), 1)
        self.assertEqual(s["anomalies"], [])

    def test_breach_for_another_lane_at_an_earlier_time_is_traced_at_that_time(self):
        then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=3)
        self.ok("breach", "--lane", "W9", "--at", _utc(then), role="route", name="ROUTE")
        rows = json.loads(self.ok("trace", _utc(then), "--json"))
        self.assertEqual([(r["event"], r["for"]) for r in rows], [("breach", "W9")])
        rows = json.loads(self.ok("trace", then.strftime("%H:%M"), "--json", TZ="America/Los_Angeles"))
        self.assertEqual([r["event"] for r in rows], ["breach"])

    def test_breach_secret_note_dropped_row_kept(self):
        self.ok("breach", "--note", "pasted " + TOKEN, role="worker", name="W3")
        r = self.log()[-1]
        self.assertEqual(r["event"], "breach")
        self.assertIn("dropped", r)
        self.assertNotIn(TOKEN, read_text(os.path.join(self.st, "auth", "auth-log.jsonl")))

    def test_expected_prompt_is_traced_and_not_an_anomaly(self):
        then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)
        self.ok("expected", "--at", then.strftime("%H:%M"), "--note", "the human signed in to a settings page",
                role="auth", name="AUTH")
        r = self.log()[-1]
        self.assertEqual(r["event"], "expected")
        out = self.ok("trace", _utc(then))
        self.assertIn("expected", out)
        self.assertNotIn("did not come from AUTH", out)
        s = self.status()
        self.assertEqual((len(s["expected"]), s["anomalies"]), (1, []))

    def test_expected_from_decide_needs_quote_and_secrets_refused(self):
        self.refused("expected", role="decide")
        self.ok("expected", "--quote", "yes that was me", role="decide")
        self.refused("expected", "--note", TOKEN)
GUARD = os.path.join(ROOT, "bin", "fleet-browser-guard")


class TestBreach(AuthCase):
    """Issue #71 (folded from #73): a sign-in a lane starts outside AUTH is logged, shown in trace and status, and told to AUTH."""

    def test_breach_row_trace_status_and_auth_inbox(self):
        out = self.ok("breach", "--lane", "W3", "--note", "cli opened a login page",
                      "--url", "https://login.example.com/device?user_code=ABCD-EFGH", role="worker", name="W3")
        self.assertIn("breach logged for lane W3", out)
        r = self.log()[-1]
        self.assertEqual((r["event"], r["lane"], r["for"], r["by"]), ("breach", "W3", "W3", "W3"))
        self.assertEqual(r["url"], "https://login.example.com")
        self.assertNotIn("ABCD", json.dumps(self.log()))
        tr = self.ok("trace", r["at"])
        self.assertIn("breach", tr)
        self.assertIn("url=https://login.example.com", tr)
        st = self.status()
        self.assertEqual([b["id"] for b in st["breaches"]], [r["id"]])
        self.assertIn("breaches: 1", self.ok("status"))
        msgs = self.inbox("AUTH")
        self.assertTrue(msgs and msgs[-1]["text"].startswith("AUTH BREACH %s: lane W3" % r["id"]), msgs)
        self.assertNotIn("ABCD", msgs[-1]["text"])

    def test_breach_lane_defaults_to_fleet_name_and_is_required(self):
        self.ok("breach", role="worker", name="W4")
        self.assertEqual(self.log()[-1]["lane"], "W4")
        self.refused("breach")

    def test_breach_keeps_the_row_but_drops_a_secret_note(self):
        self.ok("breach", "--lane", "W5", "--note", TOKEN, role="worker", name="W5")
        r = self.log()[-1]
        self.assertEqual((r["event"], r["lane"]), ("breach", "W5"))
        self.assertIn("dropped", r)
        self.assertNotIn(TOKEN, json.dumps(self.log()))

    def test_breach_row_survives_an_unwritable_auth_inbox(self):
        os.makedirs(os.path.join(self.st, "inbox"), exist_ok=True)
        os.makedirs(os.path.join(self.st, "inbox", "AUTH.jsonl"))  # a directory: the inbox write fails
        out = self.ok("breach", "--lane", "W6", role="worker", name="W6")
        self.assertIn("not delivered", out)
        self.assertEqual(self.log()[-1]["event"], "breach")

    def run_guard_via_webbrowser(self, url):
        env = dict(self.env, FLEET_NAME="W8", FLEET_ROLE="worker", BROWSER=GUARD)
        # webbrowser.get().open, never webbrowser.open: a regression must not fall through to a real browser
        code = "import sys, webbrowser; print(webbrowser.get().open(sys.argv[1]))"
        return subprocess.run([sys.executable, "-c", code, url], env=env, capture_output=True, text=True, timeout=60)

    def test_guard_logs_a_breach_and_opens_nothing(self):
        p = self.run_guard_via_webbrowser("https://login.example.com/device?code=WXYZ-1234")
        self.assertEqual(p.stdout.strip(), "True", p.stdout + p.stderr)  # True from the guard: no fallthrough
        self.assertIn("sign-ins go to AUTH", p.stderr)
        r = self.log()[-1]
        self.assertEqual((r["event"], r["lane"], r["url"]), ("breach", "W8", "https://login.example.com"))
        self.assertNotIn("WXYZ", json.dumps(self.log()))

    def test_guard_exits_zero_so_launchers_never_fall_through(self):
        # a launcher that sees a failed BROWSER tries the next one, and Python's webbrowser then opens the OS default
        p = subprocess.run([GUARD, "https://login.example.com/"], env=dict(self.env, FLEET_NAME="W9"),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.log()[-1]["lane"], "W9")


FAKE_CLI = r'''
import os, subprocess, sys
guard, url, done = sys.argv[1:4]
def run(how):
    if how == "open":
        subprocess.run([guard, url])
    else:  # "tool": a CLI under a tool shell, its own session; "child": a CLI's child on the same terminal
        subprocess.run([sys.executable, __file__, guard, url, done, "once"], start_new_session=how == "tool")
if sys.argv[4:] == ["once"]:
    run("open")
else:
    open(done + ".ready", "w").close()
    for line in sys.stdin:
        run(line.strip())
        open(done, "a").write("x")
'''

# what `/login` opens: only the shape matters
AUTHORIZE = "https://claude.com/cai/oauth/authorize?code=true&state=WXYZ"


@unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
class TestHumanStarted(AuthCase):
    """Issue #287: the human's own sign-in in a lane pane is not a breach; anything an agent can do still is."""

    SECS = 4

    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "authtest.*"), "bg287")  # #913
        super().setUp()
        # a short name: under run_all TMUX_TMPDIR is a private /tmp dir (#673), and a socket path past 103 bytes
        # fails on macOS, as the full test id did
        self.sock = "bg287-%d-%08x" % (os.getpid(), zlib.crc32(self.id().encode()))
        guard_own_tmux(self.sock, None, [self.st])  # #913
        self.done = os.path.join(self.st, "done")
        self.client = None
        self.addCleanup(self.shutdown)

    def tm(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        return subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null"] + list(args), env=env,
                              capture_output=True, text=True, timeout=30, check=True).stdout.strip()

    def shutdown(self):
        try:
            if self.client:
                pid, fd = self.client
                self.client = None
                os.kill(pid, signal.SIGKILL)
                # A killed client can sit in exit (ps state E) while its pty output waits to drain: a blocking
                # waitpid with the master still open hung a run for minutes. Close the master, then reap with a bound.
                os.close(fd)
                end = time.time() + 15
                while os.waitpid(pid, os.WNOHANG)[0] == 0:
                    if time.time() > end:
                        raise AssertionError("tmux client %d not reaped 15 s after SIGKILL" % pid)
                    time.sleep(0.05)
        finally:
            kill_own_tmux(self.sock)  # #305: a refused kill fails the test, never leaks silently

    def wait(self, cond):
        end = time.time() + 30
        while not cond():
            self.assertLess(time.time(), end, "timed out")
            if self.client:
                if select.select([self.client[1]], [], [], 0.05)[0]:
                    os.read(self.client[1], 65536)
            else:
                time.sleep(0.05)

    def start(self, url=AUTHORIZE):
        cli, script = os.path.join(self.st, "cli.py"), os.path.join(self.st, "launch.sh")
        with open(cli, "w") as f:
            f.write(FAKE_CLI)
        env = dict(self.env, FLEET_NAME="W8", FLEET_ROLE="worker", FLEET_BROWSER_HUMAN_SECS=str(self.SECS))
        with open(script, "w") as f:
            for k, v in env.items():
                if k.startswith("FLEET_"):
                    f.write("export %s=%s\n" % (k, shlex.quote(v)))
            f.write(" ".join(map(shlex.quote, [sys.executable, cli, GUARD, url, self.done])) + "\ntrue\n")
        self.tm("new-session", "-d", "-s", "lane", "bash " + shlex.quote(script))
        self.wait(lambda: os.path.exists(self.done + ".ready"))

    def attach(self):
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.pop("TMUX", None)
            os.environ["TERM"] = "xterm"
            os.execvp("tmux", ["tmux", "-L", self.sock, "attach", "-t", "lane"])
        self.client = (pid, fd)
        self.wait(lambda: self.tm("list-clients"))

    def type(self, word):
        os.write(self.client[1], word.encode() + b"\r")
        self.wait(lambda: os.path.exists(self.done))
        return self.log()[-1]

    def assert_breach(self, row):
        self.assertEqual((row["event"], row["lane"]), ("breach", "W8"))
        self.assertTrue(self.inbox("AUTH")[-1]["text"].startswith("AUTH BREACH %s" % row["id"]))

    def test_typed_login_is_human_started_not_a_breach(self):
        self.start()
        self.attach()
        row = self.type("open")
        self.assertEqual((row["event"], row["url"]), ("human-started", "https://claude.com"))
        self.assertEqual([r["event"] for r in self.log()], ["human-started"])
        self.assertFalse(os.path.exists(os.path.join(self.st, "inbox", "AUTH.jsonl")))
        self.assertNotIn("WXYZ", json.dumps(self.log()))

    def test_tool_shell_cli_is_a_breach_even_while_the_human_types(self):
        self.start()
        self.attach()
        self.assert_breach(self.type("tool"))

    def test_child_of_the_cli_is_a_breach(self):
        self.start()
        self.attach()
        self.assert_breach(self.type("child"))

    def test_send_keys_with_an_idle_client_is_a_breach(self):
        self.SECS = 1  # only this test waits the window out (client idle > SECS + 1); the typed tests keep 4 s
        self.start()
        self.attach()
        self.wait(lambda: time.time() - int(self.tm("list-clients", "-F", "#{client_activity}")) > self.SECS + 1)
        self.tm("send-keys", "-t", "lane", "open", "Enter")
        self.wait(lambda: os.path.exists(self.done))
        self.assert_breach(self.log()[-1])

    def test_no_client_attached_is_a_breach(self):
        self.start()
        self.tm("send-keys", "-t", "lane", "open", "Enter")
        self.wait(lambda: os.path.exists(self.done))
        self.assert_breach(self.log()[-1])

    def test_bare_home_page_is_blocked_open(self):
        self.start("https://claude.com")
        self.tm("send-keys", "-t", "lane", "open", "Enter")
        self.wait(lambda: os.path.exists(self.done))
        self.assertEqual([r["event"] for r in self.log()], ["blocked-open"])
        self.assertFalse(os.path.exists(os.path.join(self.st, "inbox", "AUTH.jsonl")))


class TestResolveAsk(AuthCase):
    """An ask fixed without a sign-in (a cached token came back, a helper got repaired) closes with resolve, not end."""

    def ask_w1(self):
        self.ok("ask", "--what", "git host token broken", role="worker", name="W1")
        return "A1"

    def test_end_refuses_an_ask_but_resolve_closes_it(self):
        rid = self.ask_w1()
        self.assertIn("no started sign-in", self.refused("end", rid, "--result", "ok", role="auth", name="AUTH"))
        out = self.ok("resolve", rid, "--note", "cached token restored by a helper", role="auth", name="AUTH")
        self.assertIn("OK %s resolved without a sign-in: git host token broken" % rid, out)
        r = self.log()[-1]
        self.assertEqual((r["id"], r["event"], r["by"], r["for"]), (rid, "resolved", "AUTH", "W1"))
        self.assertEqual(r["note"], "cached token restored by a helper")
        self.assertEqual(self.status()["openAsks"], [])
        self.assertIn("open asks: 0", self.ok("status"))

    def test_resolve_tells_the_asking_lane_and_not_decide(self):
        rid = self.ask_w1()
        self.ok("resolve", rid, "--note", "fixed", role="auth", name="AUTH")
        self.assertIn("AUTH %s resolved: git host token broken (fixed)" % rid, json.dumps(self.inbox("W1")))
        self.assertEqual(self.inbox("DECIDE"), [], "no sign-in ran, so DECIDE gets no line")
        self.assertNotIn(rid, self.status()["verdicts"], "an ask is not a sign-in and gets no verdict")

    def test_resolve_needs_a_note_and_an_open_ask(self):
        rid = self.ask_w1()
        rc, out = self.run_fa("resolve", rid, role="auth", name="AUTH")
        self.assertNotEqual(rc, 0, out)
        self.refused("resolve", rid, "--note", "  ", role="auth", name="AUTH")
        self.assertIn("no ask A9", self.refused("resolve", "A9", "--note", "x", role="auth", name="AUTH"))
        self.ok("resolve", rid, "--note", "fixed", role="auth", name="AUTH")
        self.assertIn("already resolved", self.refused("resolve", rid, "--note", "again", role="auth", name="AUTH"))

    def test_resolve_refused_for_an_ask_a_sign_in_served(self):
        rid = self.ask_w1()
        self.ok("begin", "--what", "token", "--ask", rid, role="auth", name="AUTH")
        out = self.refused("resolve", rid, "--note", "x", role="auth", name="AUTH")
        self.assertIn("fleet auth end", out)

    def test_resolve_of_an_ask_an_ended_sign_in_served_says_already_closed(self):
        # the live case: ask A1 served by sign-in A2 (begin --ask A1), A2 ended ok, then resolve A1
        rid = self.ask_w1()
        self.ok("begin", "--what", "token", "--ask", rid, role="auth", name="AUTH")
        self.ok("end", "A2", "--result", "ok", role="auth", name="AUTH")
        ended = self.log()[-1]
        self.assertEqual((ended["id"], ended["event"], ended.get("ask")), ("A2", "ended", rid))
        n = len(self.log())
        inbox = len(self.inbox("W1"))
        out = self.ok("resolve", rid, "--note", "x", role="auth", name="AUTH")
        self.assertIn("OK %s already closed by A2 ended ok" % rid, out)
        self.assertIn("--note logged as a note row", out)
        self.assertEqual(len(self.log()), n + 1, "one row: the --note, never dropped")
        r = self.log()[-1]
        self.assertEqual((r["id"], r["event"], r["note"], r["closedBy"], r["by"]), (rid, "note", "x", "A2", "AUTH"))
        self.assertEqual(len(self.inbox("W1")), inbox, "the asking lane was told once, by end")
        self.assertEqual(self.status()["openAsks"], [])

    def test_end_names_the_served_ask_only_when_there_is_one(self):
        rid = self.ask_w1()
        self.ok("begin", "--what", "token", "--ask", rid, role="auth", name="AUTH")
        self.ok("end", "A2", "--result", "cancelled", "--note", "user stopped", role="auth", name="AUTH")
        self.assertIn("AUTH A2 cancelled (ask %s): token (user stopped)" % rid, [r.get("text") for r in self.inbox("W1")])
        self.ok("begin", "--what", "chat app", "--for", "W1", role="auth", name="AUTH")
        self.ok("end", "A3", "--result", "ok", role="auth", name="AUTH")
        # no identities.json: the identity check could not run, so the lane hears ok-unverified (#714)
        self.assertTrue(self.inbox("W1")[-1].get("text").startswith("AUTH A3 ok-unverified: chat app (no site named"),
                        "no ask, no ask id")

    def test_only_auth_or_human_resolves_and_secrets_refused(self):
        rid = self.ask_w1()
        self.assertIn("fleet auth ask", self.refused("resolve", rid, "--note", "x", role="worker", name="W2"))
        self.refused("resolve", rid, "--note", "token " + TOKEN, role="auth", name="AUTH")
        self.assertNotIn(TOKEN, json.dumps(self.log()))
        self.ok("resolve", rid, "--note", "the human fixed it", name="")


class TestNote(AuthCase):
    """A correction to a closed ask or sign-in: `fleet auth note A<n> --note N`, an append-only row with that id.
    Before, `resolve` on an ask a sign-in had closed printed "already closed" and dropped its --note."""

    def closed_ask(self):
        self.ok("ask", "--what", "git host token broken", role="worker", name="W1")
        self.ok("begin", "--what", "token", "--ask", "A1", role="auth", name="AUTH")
        self.ok("end", "A2", "--result", "ok", role="auth", name="AUTH")

    def test_note_on_a_closed_ask_and_on_a_sign_in(self):
        self.closed_ask()
        before = self.log()
        v = self.status()["verdicts"]
        out = self.ok("note", "A1", "--note", "the token was for the wrong owner; redone in A3", role="auth",
                      name="AUTH")
        self.assertIn("OK A1 note logged on requested", out)
        self.ok("note", "A2", "--note", "landed on the second account", role="auth", name="AUTH")
        rows = self.log()
        self.assertEqual(rows[:len(before)], before, "earlier rows untouched")
        a, b = rows[-2:]
        self.assertEqual((a["id"], a["event"], a["on"], a["for"], a["what"]),
                         ("A1", "note", "requested", "W1", "git host token broken"))
        self.assertEqual((b["id"], b["event"], b["on"], b["note"]), ("A2", "note", "started", "landed on the second account"))
        self.assertEqual(self.status()["verdicts"], v, "a note changes no verdict")
        self.assertEqual(self.status()["openAsks"], [])
        self.assertIn('note="landed on the second account"', self.ok("log", "--last", "1"))
        self.ok("ask", "--what", "next", role="worker", name="W1")
        self.assertEqual(self.log()[-1]["id"], "A3", "a note takes no new id")

    def test_note_needs_a_known_id_and_a_note_and_refuses_secrets(self):
        self.closed_ask()
        n = len(self.log())
        self.assertIn("no row A9", self.refused("note", "A9", "--note", "x", role="auth", name="AUTH"))
        self.refused("note", "A1", "--note", "  ", role="auth", name="AUTH")
        out = self.refused("note", "A1", "--note", "new token " + TOKEN, role="auth", name="AUTH")
        self.assertIn("looks like a secret", out)
        self.refused("note", "A1", "--note", "x", role="decide", name="DECIDE")
        self.assertEqual(len(self.log()), n, "nothing written")
        self.assertNotIn(TOKEN, json.dumps(self.log()))
        self.ok("note", "A1", "--note", "x", "--quote", "that one was mine", role="decide", name="DECIDE")

    def test_resolve_on_a_closed_ask_refuses_a_secret_note(self):
        self.closed_ask()
        n = len(self.log())
        self.refused("resolve", "A1", "--note", "token " + TOKEN, role="auth", name="AUTH")
        self.assertEqual(len(self.log()), n)


class TestSigninScopedPush(AuthCase):
    """`unexpected-push --signin A<n>` with no --at marks only A<n>. Before, the default --at (now) also marked any
    sign-in that ended within the slack window, so a clean one minutes earlier became an anomaly too."""

    def test_named_signin_only_even_when_another_ended_minutes_ago(self):
        now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        t1, t2 = now - datetime.timedelta(hours=3), now - datetime.timedelta(minutes=3)
        rows = [
            {"id": "A1", "at": _iso(t1), "event": "started", "by": "AUTH", "for": "W1", "what": "sso", "flow": "password"},
            {"id": "A1", "at": _iso(t1 + datetime.timedelta(minutes=2)), "event": "ended", "by": "AUTH", "for": "W1",
             "what": "sso", "result": "ok"},
            {"id": "A2", "at": _iso(t2), "event": "started", "by": "AUTH", "for": "W2", "what": "git host",
             "flow": "session"},
            {"id": "A2", "at": _iso(t2 + datetime.timedelta(minutes=1)), "event": "ended", "by": "AUTH", "for": "W2",
             "what": "git host", "result": "ok"},
        ]
        os.makedirs(os.path.join(self.st, "auth"), exist_ok=True)
        with open(os.path.join(self.st, "auth", "auth-log.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        out = self.ok("unexpected-push", "--signin", "A1", "--note", "that prompt was A1's")
        self.assertIn("anomaly: A1;", out)
        self.assertNotIn("A2", out.split("anomaly:")[1].split(";")[0])
        self.assertEqual(self.status()["verdicts"], {"A1": "anomaly", "A2": "assumed-expected"})
        self.assertEqual(self.log()[-1]["signins"], ["A1"])
        # control: with no --signin, the default --at (now) still finds the sign-in that just ended
        out = self.ok("unexpected-push")
        self.assertIn("anomaly: A2", out)


class TestWrongAccount(AuthCase):
    """A sign-in found later to have landed on the wrong account: `fleet auth wrong-account A<n> --note N`."""

    def test_wrong_account_row_verdict_and_lane_told(self):
        self.ok("begin", "--what", "git host token", "--for", "W1", role="auth", name="AUTH")
        self.ok("end", "A1", "--result", "ok", role="auth", name="AUTH")
        d = len(self.inbox("DECIDE"))
        out = self.ok("wrong-account", "A1", "--note", "OAuth landed on the second login", role="auth", name="AUTH")
        self.assertIn("OK A1 wrong-account: git host token for W1", out)
        r = self.log()[-1]
        self.assertEqual((r["id"], r["event"], r["for"], r["note"]),
                         ("A1", "wrong-account", "W1", "OAuth landed on the second login"))
        self.assertEqual(self.status()["verdicts"]["A1"], "wrong-account")
        self.assertIn("wrong account: A1", self.ok("status"))
        self.assertIn("AUTH A1 wrong-account", json.dumps(self.inbox("W1")))
        self.assertEqual(len(self.inbox("DECIDE")), d, "no phone prompt was involved, so no ANOMALY line")
        self.assertNotIn("push-unexpected", [x["event"] for x in self.log()])
        self.ok("confirm", "A1", "--as-expected")
        self.assertEqual(self.status()["verdicts"]["A1"], "wrong-account", "a later confirm can't clear it")
        self.ok("unexpected-push", "--signin", "A1")
        self.assertEqual(self.status()["verdicts"]["A1"], "anomaly", "an anomaly still wins")

    def test_wrong_account_guards(self):
        self.ok("begin", "--what", "sso", role="auth", name="AUTH")
        self.assertIn("fleet auth ask", self.refused("wrong-account", "A1", "--note", "x", role="worker", name="W1"))
        self.assertIn("no started sign-in A9", self.refused("wrong-account", "A9", "--note", "x", role="auth",
                                                             name="AUTH"))
        self.refused("wrong-account", "A1", "--note", " ", role="auth", name="AUTH")
        self.refused("wrong-account", "A1", "--note", TOKEN, role="auth", name="AUTH")
        self.assertNotIn("wrong-account", [x["event"] for x in self.log()])


if __name__ == "__main__":
    unittest.main()
