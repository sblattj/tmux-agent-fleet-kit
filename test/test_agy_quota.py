#!/usr/bin/env python3
"""Issue #662: agy's account quota in fleet burn and fleet burn weekly, fleet doctor's line when agy shows none, and the
limit_resume watcher waking an agy lane whose turn ended on agy's quota error. The quota JSON has the shape agy 1.5.28's
`agy usage --json` prints; rows, ids and numbers are made up. A stub agy (test/stubs/agy), a mktemp home, no tmux (the
pane calls are mocked), no network.

Run: python3 -m unittest test/test_agy_quota.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

T = tempfile.TemporaryDirectory()
for k in [k for k in os.environ if k.startswith("FLEET_")]:
    del os.environ[k]
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
FLEET = os.path.join(ROOT, "bin", "fleet")
STUB = os.path.join(ROOT, "test", "stubs", "agy")
os.environ.update(FLEET_STATE=os.path.join(T.name, "state"), FLEET_ROLES_FILE=os.path.join(T.name, "roles.toml"),
                  FLEET_CLAUDE_HOME=os.path.join(T.name, "claude"), CODEX_HOME=os.path.join(T.name, "codex"),
                  FLEET_AGY_HOME=os.path.join(T.name, "gemini"), FLEET_AGY_BIN=STUB, HOME=T.name,
                  FLEET_AGY_USAGE_JSON=os.path.join(T.name, "usage.json"), FLEET_TMUX_SOCKET="agy-quota-test-none")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_account_dialog as ad  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

SID, SID2 = "0a1b2c3d-0000-4000-8000-00000000a001", "0a1b2c3d-0000-4000-8000-00000000a002"


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def usage(gemini_left=0.25, gemini_reset=None, five_left=0.5, third_left=None):
    """agy usage --json. third_left None: agy left remaining_fraction out (unknown, never 0)."""
    now = time.time()
    g = [{"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
          "reset_time": iso(gemini_reset or now + 2 * 86400)},
         {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": five_left,
          "reset_time": iso(now + 3600)}]
    if gemini_left is not None:
        g[0]["remaining_fraction"] = gemini_left
    third = [{"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly"},
             {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1}]
    if third_left is not None:
        third[0]["remaining_fraction"] = third_left
    return {"conversation_id": "", "status": "SUCCESS", "response": "...",
            "command": {"name": "usage", "data": {"groups": [
                {"name": "Gemini Models", "buckets": g}, {"name": "Claude and GPT models", "buckets": third}]}}}


def reset_state(roster=None, quota=None, roles='limit_resume = "on"\n'):
    st = os.environ["FLEET_STATE"]
    shutil.rmtree(st, ignore_errors=True)
    os.makedirs(st)
    with open(os.path.join(st, "roster.json"), "w") as f:
        json.dump(roster or {}, f)
    with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
        f.write(roles)
    q = os.environ["FLEET_AGY_USAGE_JSON"]
    if quota is None:
        if os.path.exists(q):
            os.unlink(q)
    else:
        with open(q, "w") as f:
            json.dump(quota, f)


def agy_lane(name="neon", sid=SID, role="worker", pane="%91"):
    return {name: {"cli": "agy", "session_id": sid, "pane": pane, "status": "live", "role": role}}


def transcript(sid, rows):
    d = os.path.join(os.environ["FLEET_AGY_HOME"], "antigravity-cli", "brain", sid, ".system_generated", "logs")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "transcript.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def step(i, **kw):
    return dict({"step_index": i, "status": "DONE", "created_at": iso(time.time() - 600 + i)}, **kw)


ASK = step(0, source="USER_EXPLICIT", type="USER_INPUT", content="<USER_REQUEST>\nwork the widget\n</USER_REQUEST>")
REPLY = step(1, source="MODEL", type="PLANNER_RESPONSE", model="gemini-4-carbon-high", content="working")
QUOTA = step(2, source="SYSTEM", type="ERROR_MESSAGE", content="Error: You have exhausted your quota on this model.")
OTHER = step(2, source="SYSTEM", type="ERROR_MESSAGE", content="Error: The stream was interrupted.")
STOPPED = [ASK, REPLY, QUOTA]


def run(*args, **env):
    e = dict(os.environ, **env)
    return subprocess.run([FLEET] + list(args), env=e, capture_output=True, text=True, timeout=60)


class Burn(unittest.TestCase):
    def test_burn_has_one_weekly_row_per_agy_group_and_unknown_stays_unknown(self):
        reset_state(agy_lane(), usage(gemini_left=0.25, third_left=None))
        p = run("burn", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        acct = json.loads(p.stdout)["account"]
        self.assertIn("agy-gemini", acct, "no agy row in fleet burn")
        self.assertEqual(acct["agy-gemini"]["usedPercent"], 75.0)
        self.assertEqual(acct["agy-gemini"]["fiveHourLeftPercent"], 50.0)
        self.assertIsNone(acct["agy-claude-and-gpt"]["usedPercent"], "a share agy left out must not read as 0")
        text = run("burn").stdout
        self.assertIn("agy-gemini weekly limit: 75% used", text)
        self.assertIn("5-hour limit: 50% left", text)
        self.assertIn("agy-claude-and-gpt weekly limit: unknown", text)

    def test_burn_weekly_keeps_a_reading_that_lands_in_a_later_second(self):
        # issue #808: the window ends at the second the command started; a fresh agy reading made during the command
        # (here 1.2 s later, as on a slow runner) is still the current reading, never dropped as after the window
        reset_state(agy_lane(), usage(gemini_left=0.25))
        p = run("burn", "weekly", "--json", FLEET_AGY_USAGE_DELAY="1.2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["accounts"]["agy-gemini"]["remainingPercent"], 25.0)

    def test_burn_says_why_when_agy_shows_no_quota(self):
        reset_state(agy_lane(), None)  # the stub exits 2, as agy does on an API-key login
        acct = json.loads(run("burn", "--json").stdout)["account"]
        self.assertIsNone(acct["agy"]["usedPercent"])
        self.assertIn("no account quota", acct["agy"]["why"])

    def test_no_agy_lane_no_agy_row_and_no_agy_run(self):
        reset_state({}, usage())
        acct = json.loads(run("burn", "--json").stdout)["account"]
        self.assertFalse([k for k in acct if k.startswith("agy")])
        self.assertFalse(os.path.exists(os.path.join(os.environ["FLEET_STATE"], "agy-usage")))

    def test_burn_weekly_lists_the_agy_accounts_and_keeps_history(self):
        reset_state(agy_lane(), usage(gemini_left=0.25))
        p = run("burn", "weekly", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        accts = json.loads(p.stdout)["accounts"]
        self.assertIn("agy-gemini", accts, "fleet burn weekly has no agy account")
        self.assertEqual(accts["agy-gemini"]["remainingPercent"], 25.0)
        with open(os.path.join(os.environ["FLEET_STATE"], "burn-weekly.jsonl")) as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual([r["account"] for r in rows], ["agy-gemini"], "one history row per changed weekly reading")


class Doctor(unittest.TestCase):
    def test_desks_up_warns_on_agy_desks_with_no_quota(self):
        reset_state(agy_lane("DECIDE", role="decide"), None)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_agy_quota.py"), "desks-warn", "agy"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("WARN agy shows no quota data", p.stdout)
        self.assertIn("WARN agy DECIDE", p.stdout)
        p = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_agy_quota.py"), "desks-warn", "claude"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.stdout, "")

    def test_doctor_says_plainly_when_agy_shows_no_quota(self):
        import fleet_doctor as doc
        reset_state(agy_lane(), None)
        with mock.patch.object(doc, "cli_in_use", lambda cli: (cli == "agy", "test")):
            items = [i for i in doc.doctor() if i["kind"] == "agy-quota"]
        self.assertEqual(len(items), 1, "fleet doctor has no agy quota line")
        self.assertEqual(items[0]["verdict"], "hint")
        self.assertIn("agy shows no quota data", items[0]["detail"])
        reset_state(agy_lane(), usage())
        with mock.patch.object(doc, "cli_in_use", lambda cli: (cli == "agy", "test")):
            items = [i for i in doc.doctor() if i["kind"] == "agy-quota"]
        self.assertEqual(items[0]["verdict"], "ok")


class LimitResume(unittest.TestCase):
    def setUp(self):
        self.typed, self.sent = [], []
        for p in (mock.patch.object(ad, "_pane_there", lambda pane: True),
                  mock.patch.object(mesh, "not_own_pane", lambda name, e: None),
                  mock.patch.object(mesh, "_pane_text", lambda pane: "\n  > \n"),
                  mock.patch.object(mesh, "lane_parking", lambda name: False),
                  mock.patch.object(mesh, "type_wake", lambda pane, text, cli, still=None, lane=None:
                                    self.typed.append((pane, text, cli, still())) or (True, "typed")),
                  mock.patch.object(mesh, "deliver", lambda frm, to, text, **kw: self.sent.append((frm, to, text)))):
            p.start()
            self.addCleanup(p.stop)

    def scan(self):
        return ad.scan(ad.watches_on())

    def test_an_agy_lane_stopped_on_its_quota_is_woken_once_the_quota_is_back(self):
        reset_state(agy_lane(), usage(gemini_left=0.4))
        transcript(SID, STOPPED)
        out = self.scan()
        self.assertEqual(len(self.typed), 1, "the watcher did not wake the agy lane: %r" % out)
        pane, text, cli, still = self.typed[0]
        self.assertEqual((pane, cli, still), ("%91", "agy", True))
        self.assertIn("usage limit that stopped you is over", text)
        self.scan()
        self.assertEqual(len(self.typed), 1, "a second wake before REPLY s")

    def test_no_wake_while_the_group_has_no_quota_left(self):
        reset_state(agy_lane(), usage(gemini_left=0.0))
        transcript(SID, STOPPED)
        self.scan()
        self.assertEqual(self.typed, [])

    def test_the_other_group_running_dry_does_not_hold_a_gemini_lane(self):
        reset_state(agy_lane(), usage(gemini_left=0.4, third_left=0.0))
        transcript(SID, STOPPED)
        self.scan()
        self.assertEqual(len(self.typed), 1)

    def test_a_quota_reset_that_has_passed_counts_as_back(self):
        reset_state(agy_lane(), usage(gemini_left=0.0, gemini_reset=time.time() - 3600))
        transcript(SID, STOPPED)
        self.scan()
        self.assertEqual(len(self.typed), 1)

    def test_only_the_quota_error_as_the_last_step_counts(self):
        reset_state(agy_lane(), usage(gemini_left=0.4))
        transcript(SID, [ASK, REPLY, OTHER])
        self.scan()
        transcript(SID, [ASK, QUOTA, dict(REPLY, step_index=3)])
        self.scan()
        self.assertEqual(self.typed, [])

    def test_decide_on_agy_gets_an_inbox_line_and_route_is_told(self):
        reset_state(agy_lane("DECIDE", sid=SID2, role="decide"), usage(gemini_left=0.4))
        transcript(SID2, STOPPED)
        self.scan()
        self.assertEqual(self.typed, [], "DECIDE's pane never gets typed keys")
        to = [s[1] for s in self.sent]
        self.assertIn("DECIDE", to)
        tell = [s[2] for s in self.sent if s[2].startswith("LIMIT-RESUME DECIDE")]
        self.assertTrue(tell and "no hook" in tell[0], self.sent)

    def test_off_means_nothing(self):
        reset_state(agy_lane(), usage(gemini_left=0.4), roles="")
        transcript(SID, STOPPED)
        self.scan()
        self.assertEqual(self.typed, [])


if __name__ == "__main__":
    unittest.main()
