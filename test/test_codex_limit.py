#!/usr/bin/env python3
"""Issue #662: the limit_resume watcher wakes a codex lane whose last turn ended on codex's usage limit, once the limit
has reset, and fleet doctor says the account dialog watcher stays Claude-only. Rollout rows have the shape codex 0.174
writes (event_msg task_started, token_count with rate_limits, task_complete); ids, times and numbers are made up. The
pane text is codex's own error cell. A mktemp home, no tmux and no codex (the pane calls and deliver are mocked).

Run: python3 -m unittest test/test_codex_limit.py
"""
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock
import sys

T = tempfile.TemporaryDirectory()
for k in [k for k in os.environ if k.startswith("FLEET_")]:
    del os.environ[k]
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
os.environ.update(FLEET_STATE=os.path.join(T.name, "state"), FLEET_ROLES_FILE=os.path.join(T.name, "roles.toml"),
                  FLEET_CLAUDE_HOME=os.path.join(T.name, "claude"), CODEX_HOME=os.path.join(T.name, "codex"),
                  FLEET_AGY_HOME=os.path.join(T.name, "gemini"), FLEET_AGY_BIN=os.path.join(T.name, "no-agy"),
                  FLEET_CODEX_BIN=os.path.join(T.name, "no-codex"), HOME=T.name,
                  FLEET_TMUX_SOCKET="codex-limit-test-none")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_account_dialog as ad  # noqa: E402
import fleet_mesh as mesh  # noqa: E402

SID = "0c0d0e0f-0000-4000-8000-00000000c001"
TURN = "0c0d0e0f-0000-4000-8000-0000000000t1"
ERROR = "■ You’ve hit your usage limit. Upgrade to Pro (https://example.invalid/pro), visit " \
        "https://example.invalid/usage to purchase more credits or try again at %s."
QUOTED = "• The lane said: You’ve hit your usage limit. Try again later."


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def screen(line):
    return "\n%s\n\n› Ask Codex to do anything\n\n  gpt-5 high · 100%% left\n" % line


def local_try_at(t):
    """codex's own form: "Dec 3rd, 2026 4:05 PM" (local time)."""
    lt = time.localtime(t)
    day = lt.tm_mday
    suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return "%s %d%s, %d %d:%s" % (time.strftime("%b", lt), day, suffix, lt.tm_year, (lt.tm_hour % 12) or 12,
                                   time.strftime("%M %p", lt))


def rollout(sid=SID, answered=False, resets=None, used=100.0, reached=None, stop_at=None):
    """A rollout whose last turn ended at stop_at; resets None: no token_count rate_limits on the stop."""
    at = stop_at or time.time() - 600
    rows = [{"timestamp": iso(at - 30), "type": "event_msg",
             "payload": {"type": "task_started", "turn_id": TURN, "started_at": int(at - 30)}}]
    if resets is not None:
        rows.append({"timestamp": iso(at - 1), "type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "limit_id": "codex", "primary": {"used_percent": used, "window_minutes": 10080, "resets_at": int(resets)},
            "secondary": None, "spend_control_reached": None, "rate_limit_reached_type": reached}}})
    rows.append({"timestamp": iso(at), "type": "event_msg", "payload": {
        "type": "task_complete", "turn_id": TURN, "last_agent_message": "done with step 2" if answered else None}})
    d = os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "12", "01")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "rollout-2026-12-01T00-00-00-%s.jsonl" % sid), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def reset_state(roster=None, roles='limit_resume = "on"\n'):
    for d in (os.environ["FLEET_STATE"], os.environ["CODEX_HOME"]):
        shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.environ["FLEET_STATE"])
    with open(os.path.join(os.environ["FLEET_STATE"], "roster.json"), "w") as f:
        json.dump(roster or {}, f)
    with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
        f.write(roles)


def codex_lane(name="cobalt", sid=SID, role="worker", pane="%92"):
    return {name: {"cli": "codex", "session_id": sid, "pane": pane, "status": "live", "role": role}}


class LimitResume(unittest.TestCase):
    def setUp(self):
        self.sent, self.pane = [], screen(ERROR % local_try_at(time.time() - 3600))
        for p in (mock.patch.object(ad, "_pane_there", lambda pane: True),
                  mock.patch.object(mesh, "not_own_pane", lambda name, e: None),
                  mock.patch.object(mesh, "_pane_text", lambda pane: self.pane),
                  mock.patch.object(mesh, "lane_parking", lambda name: False),
                  mock.patch.object(mesh, "type_wake", lambda *a, **kw: self.fail("a codex wake typed into the pane")),
                  mock.patch.object(mesh, "deliver", lambda frm, to, text, **kw: self.sent.append((frm, to, text))
                                    or "delivered %s -> %s (inbox + wake via codex queue ok)" % (frm, to))):
            p.start()
            self.addCleanup(p.stop)

    def scan(self):
        return ad.scan(ad.watches_on())

    def test_a_codex_lane_stopped_on_its_usage_limit_is_woken_once_the_limit_resets(self):
        reset_state(codex_lane())
        rollout(resets=time.time() - 300)
        out = self.scan()
        self.assertEqual(len(self.sent), 1, "the watcher did not wake the codex lane: %r" % out)
        frm, to, text = self.sent[0]
        self.assertEqual((frm, to), ("limit-resume-codex", "cobalt"))
        self.assertIn("usage limit that stopped you is over", text)
        self.scan()
        self.assertEqual(len(self.sent), 1, "a second wake before REPLY s")

    def test_no_wake_before_the_reset(self):
        reset_state(codex_lane())
        rollout(resets=time.time() + 3600)
        self.pane = screen(ERROR % local_try_at(time.time() + 3600))
        self.scan()
        self.assertEqual(self.sent, [])

    def test_the_try_again_time_on_the_error_line_counts_without_rate_limits(self):
        reset_state(codex_lane())
        rollout(resets=None)
        self.scan()
        self.assertEqual(len(self.sent), 1, "the past 'try again at' time did not count")
        reset_state(codex_lane())
        rollout(resets=None)
        self.sent, self.pane = [], screen(ERROR % local_try_at(time.time() + 7200))
        self.scan()
        self.assertEqual(self.sent, [], "woke before the 'try again at' time")

    def test_no_reset_time_at_all_waits_for_retry(self):
        reset_state(codex_lane())
        rollout(resets=None)
        self.pane = screen("■ You’ve hit your usage limit. Try again later.")
        self.scan()
        self.assertEqual(self.sent, [])
        with mock.patch.dict(os.environ, FLEET_LIMIT_RETRY="60"):
            self.scan()
        self.assertEqual(len(self.sent), 1)

    def test_a_reply_quoting_the_limit_text_is_not_a_stop(self):
        reset_state(codex_lane())
        rollout(resets=time.time() - 300)
        self.pane = screen(QUOTED)
        self.scan()
        self.assertEqual(self.sent, [])

    def test_an_answered_last_turn_is_not_a_stop(self):
        reset_state(codex_lane())
        rollout(answered=True, resets=time.time() - 300)
        self.scan()
        self.assertEqual(self.sent, [])

    def test_used_up_credits_are_never_woken(self):
        reset_state(codex_lane())
        rollout(resets=time.time() - 300, reached="workspace_member_credits_depleted")
        self.scan()
        self.assertEqual(self.sent, [])

    def test_a_codex_decide_desk_is_woken_through_codex_queue_too(self):
        reset_state(codex_lane("DECIDE", role="decide"))
        rollout(resets=time.time() - 300)
        self.scan()
        self.assertEqual([to for _, to, _ in self.sent], ["DECIDE"])
        with open(os.path.join(os.environ["FLEET_STATE"], "limit-resume", "state.json")) as f:
            st = json.load(f)["codexLanes"]["DECIDE"]
        self.assertEqual(st["tries"], 1, "a codex desk was treated like a pane with no hook")

    def test_limit_resume_off_does_nothing(self):
        reset_state(codex_lane(), roles="")
        rollout(resets=time.time() - 300)
        self.scan()
        self.assertEqual(self.sent, [])


class Doctor(unittest.TestCase):
    def test_doctor_says_the_account_dialog_stays_claude_only_for_codex(self):
        import fleet_doctor as doc
        reset_state(codex_lane())
        with mock.patch.object(doc, "cli_in_use", lambda cli: (cli == "codex", "test")):
            items = [i for i in doc.doctor() if i["kind"] == "codex-limit"]
        self.assertEqual(len(items), 1, "fleet doctor has no codex limit line")
        self.assertIn("account dialog watcher stays Claude-only", items[0]["detail"])
        self.assertTrue(items[0]["path"].endswith("fleet_codex_limit.py"))
        with mock.patch.object(doc, "cli_in_use", lambda cli: (cli == "claude", "test")):
            self.assertEqual([i for i in doc.doctor() if i["kind"] == "codex-limit"], [])


if __name__ == "__main__":
    unittest.main()
