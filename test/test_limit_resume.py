#!/usr/bin/env python3
"""Issue #378: when is a session stopped on Claude's usage limit, when is an account usable again, and which screen is the
limit dialog. Rows and dialog text as Claude Code 2.1.337 writes them, ids made up. No tmux, no network, no real home."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

T = tempfile.TemporaryDirectory()
for k in [k for k in os.environ if k.startswith("FLEET_")]:
    del os.environ[k]
os.environ.update(FLEET_STATE=os.path.join(T.name, "state"), FLEET_ROLES_FILE=os.path.join(T.name, "roles.toml"),
                  FLEET_CLAUDE_HOME=os.path.join(T.name, "claude"), HOME=T.name, FLEET_REWAKE_POLL="0.05")
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_limit_resume as lim  # noqa: E402
import fleet_mesh as mesh  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_stopped as stopped  # noqa: E402

CUR, RULE = "❯", "▔" * 60
STAY = "1. Stop and wait for limit to reset"
WAIT = "2. Wait here, then continue automatically at Dec 12, 9am"
UP = "3. Upgrade your plan"
FOOT = "Enter to confirm · Esc to cancel"


def screen(rows=(STAY, WAIT, UP), foot=FOOT, title="What do you want to do?", at=0):
    opts = "\n".join("  %s %s" % (CUR if i == at else " ", r) for i, r in enumerate(rows))
    return "● You've hit your limit\n%s\n  %s\n\n%s\n\n  %s\n" % (RULE, title, opts, foot)


def limit(uuid="L1", until=2000000000, kind="seven_day", **kw):
    q = {"rateLimitType": kind}
    if until is not None:
        q["resetsAt"] = until
    return dict({"type": "assistant", "uuid": uuid, "timestamp": "2026-12-06T10:00:00.000Z", "isApiErrorMessage": True,
                 "apiError": "usage_limit_reached", "error": "rate_limit", "apiErrorStatus": 429, "quotaLimits": q,
                 "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "You've hit your limit"}]}}, **kw)


def user(text, **kw):
    return dict({"type": "user", "uuid": "u-" + text[:5], "message": {"role": "user", "content": text}}, **kw)


def fake_transcript(rows):
    """Both readers of a transcript: every row (stopped.rows) and the last main row (stopped.last_main)."""
    return mock.patch.multiple(stopped, rows=lambda sid: list(rows),
                               last_main=lambda sid: next((r for r in reversed(rows) if stopped.main_row(r)), None))


REPLY = {"type": "assistant", "uuid": "r1", "message": {"model": "claude-x", "content": [{"type": "text", "text": "ok"}]}}
OTHER_ERROR = {"type": "assistant", "uuid": "e1", "isApiErrorMessage": True, "error": "server_error",
               "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "API Error: 500"}]}}
TAIL = [{"type": "last-prompt"}, {"type": "mode"}, {"type": "permission-mode"}, {"type": "cost-state"},
        {"type": "system", "subtype": "informational", "content": "Goal paused"}]


class Dialog(unittest.TestCase):
    def test_the_dialog_with_the_cursor_on_each_row(self):
        for i in range(3):
            self.assertEqual(lim.dialog(screen(at=i)), {"esc": True}, i)

    def test_more_options_do_not_matter_since_none_is_picked(self):
        self.assertEqual(lim.dialog(screen((STAY, "2. Add funds to continue", UP))), {"esc": True})

    def test_no_esc_row(self):
        self.assertEqual(lim.dialog(screen(foot="Enter to confirm")), {"esc": False})

    def test_another_dialog_with_the_same_title_is_not_it(self):
        self.assertIsNone(lim.dialog(screen(("1. Upgrade your plan", "2. Exit"))))

    def test_part_of_a_row_is_not_it(self):
        self.assertIsNone(lim.dialog(screen(title="He asked: What do you want to do?")))
        self.assertIsNone(lim.dialog(screen(("1. Stop and wait for limit to reset, then push",))))

    def test_a_quoted_copy_above_an_input_box_is_not_it(self):
        for box in ("%s \n" % CUR, "%s half a thought\n" % CUR):
            self.assertIsNone(lim.dialog(screen() + RULE + "\n" + box + RULE + "\n"), box)

    def test_nothing_is_typed_while_it_is_up(self):
        sent = []
        with mock.patch.object(mesh, "_read_screen", lambda p: (screen(), 2, 4, False)), \
                mock.patch.object(mesh, "human_active", lambda p: False), \
                mock.patch.object(mesh, "_run", lambda a, *x, **k: sent.append(a) or mock.Mock(returncode=0, stdout="")):
            self.assertIsNot(mesh.type_wake("%1", "go on", "claude", lambda: True)[0], True)
        self.assertEqual([a for a in sent if "send-keys" in a or "paste-buffer" in a], [])


class Stopped(unittest.TestCase):
    def stop(self, *rows):
        return lim.stop_row("s", list(rows))

    def test_the_limit_row_is_last_and_bookkeeping_rows_may_follow(self):
        s = self.stop(user("go"), limit(), *TAIL)
        self.assertEqual((s["row"], s["until"], s["type"]), ("L1", 2000000000.0, "seven_day"))

    def test_the_stop_does_not_depend_on_the_limit_type(self):
        for kind in ("seven_day", "seven_day_opus", "something_new", None):
            self.assertEqual(self.stop(limit(kind=kind))["row"], "L1", kind)

    def test_local_command_meta_and_sidechain_rows_do_not_count(self):
        self.assertTrue(self.stop(limit(), user("<command-name>/usage</command-name>"), user("x", isMeta=True),
                                  dict(REPLY, isSidechain=True)))

    def test_other_ends_are_not_a_limit_stop(self):
        self.assertIsNone(self.stop())
        self.assertIsNone(self.stop(limit(), user("continue")))
        self.assertIsNone(self.stop(limit(), user("continue"), REPLY))
        self.assertIsNone(self.stop(limit(), OTHER_ERROR))
        self.assertIsNone(self.stop(dict(REPLY, message={"model": "claude-x", "content": "usage_limit_reached"})))
        self.assertIsNone(self.stop(limit(isSidechain=True)))

    def outcome(self, *rows):
        with fake_transcript(rows):
            return lim.outcome("s", "L1")

    def test_outcome(self):
        self.assertEqual(self.outcome(limit(), user("go on")), "pending")
        self.assertEqual(self.outcome(limit(), user("go on"), REPLY), "ok")
        self.assertEqual(self.outcome(limit(), user("go on"), limit("L2")), "again")


class Usable(unittest.TestCase):
    def setUp(self):
        self.d = {"lanes": {}, "blocks": {}}

    def stop(self, acct="a", **kw):
        s = lim.stop_row("s", [limit(**kw)])
        s["acct"] = acct
        lim.note_block(self.d, s)
        return s

    def test_same_account_only_after_the_reset_and_a_grace(self):
        s = self.stop(until=1000)
        self.assertTrue(lim.blocked(self.d, "a", s, 999))
        self.assertTrue(lim.blocked(self.d, "a", s, 1000 + lim.ENV["GRACE"] - 1))
        self.assertFalse(lim.blocked(self.d, "a", s, 1000 + lim.ENV["GRACE"]))

    def test_another_account_is_usable_until_it_is_known_to_be_blocked(self):
        s = self.stop(until=1000)
        self.assertFalse(lim.blocked(self.d, "b", s, 10))
        self.stop(acct="b", until=5000)
        self.assertTrue(lim.blocked(self.d, "b", s, 10))

    def test_a_one_model_limit_on_another_account_counts_for_that_limit_only(self):
        s = self.stop(until=1000)
        self.stop(acct="b", until=5000, kind="seven_day_opus")
        self.assertFalse(lim.blocked(self.d, "b", s, 10))
        self.assertTrue(lim.blocked(self.d, "b", dict(s, type="seven_day_opus"), 10))

    def test_no_reset_time_waits_for_the_retry_time(self):
        s = self.stop(until=None)
        end = s["at"] + lim.ENV["RETRY"] + lim.ENV["GRACE"]
        self.assertTrue(lim.blocked(self.d, "a", s, end - 1))
        self.assertFalse(lim.blocked(self.d, "a", s, end))

    def test_an_unknown_account_waits_for_the_lanes_own_limit(self):
        s = self.stop(acct=None, until=1000)
        self.assertTrue(lim.blocked(self.d, None, s, 10))
        self.assertTrue(lim.blocked(self.d, "b", s, 10))


class Message(unittest.TestCase):
    def test_every_wake_says_check_first_and_do_not_repeat(self):
        for text in (lim.message("a-lane"), lim.message("WATCH"), lim.message("DECIDE"),
                     mesh.with_check_first("/goal work the list")):
            at = [text.find(x) for x in ("check the real state", "never repeat", "can't tell", "don't repeat it and ask")]
            self.assertTrue(-1 not in at and at == sorted(at), text)
        self.assertIn("ask DECIDE", lim.message("a-lane"))
        self.assertIn("ask the human", lim.message("DECIDE"))
        self.assertNotIn("\n", lim.message("a-lane"))

    def test_a_goal_with_no_room_for_it_is_refused(self):
        with self.assertRaises(RuntimeError):
            mesh.with_check_first("x" * 3990)


class Setting(unittest.TestCase):
    def tearDown(self):
        if os.path.exists(os.environ["FLEET_ROLES_FILE"]):
            os.remove(os.environ["FLEET_ROLES_FILE"])

    def put(self, v):
        with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
            f.write("limit_resume = %s\n" % v)

    def test_off_by_default_on_when_set(self):
        self.assertFalse(lim.on())
        self.put('"on"')
        self.assertTrue(lim.on())

    def test_another_value_is_refused(self):
        with self.assertRaises(fleet_roles.RolesError):
            fleet_roles.validate({"top": {"limit_resume": ("always", 1)}})


class Status(unittest.TestCase):
    def test_a_session_at_its_prompt_is_taken_up_also_with_a_background_command_running(self):
        """`shell` is idle with a background command or a Monitor running (issue #390)."""
        import fleet_account_dialog as ad
        stop = lim.stop_row("s", [user("go"), limit()])
        for status, want in (("idle", 1), ("waiting", 1), ("shell", 1), ("busy", 0), (None, 0)):
            with mock.patch.object(ad, "entry_of", lambda n: ({}, "s", "%1")), \
                    mock.patch.object(ad, "_pane_there", lambda p: True), \
                    mock.patch.object(lim, "stop_row", lambda sid: stop), \
                    mock.patch.object(lim.owner, "signed_in_ids", lambda: None), \
                    mock.patch.object(mesh, "lane_parking", lambda n: False), \
                    mock.patch.object(mesh, "claude_session_status", lambda sid: status), \
                    mock.patch.object(lim, "save", lambda d: None), \
                    mock.patch.object(lim, "_step", return_value="none") as went:
                lim.step("lane")
            self.assertEqual(went.call_count, want, status)


class Hook(unittest.TestCase):
    """DECIDE's StopFailure hook (fleet_stopped.py) on a usage-limit stop: waits for the signal, never for an unread line."""

    def setUp(self):
        with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
            f.write('limit_resume = "on"\n')
        self.addCleanup(os.remove, os.environ["FLEET_ROLES_FILE"])
        os.makedirs(os.path.dirname(stopped.signal_path("DECIDE")), exist_ok=True)
        if os.path.exists(stopped.signal_path("DECIDE")):
            os.remove(stopped.signal_path("DECIDE"))

    def signal(self, row):
        mesh._atomic_write(stopped.signal_path("DECIDE"), json.dumps({"row": row, "text": lim.message("DECIDE")}))

    def run_hook(self, rows):
        got = []
        with fake_transcript(rows):
            th = threading.Thread(target=lambda: got.append(stopped.hook("DECIDE", {"session_id": "s"})), daemon=True)
            th.start()
            time.sleep(0.4)
            yield got
            th.join(5)
        yield got

    def test_waits_for_the_signal_of_this_stop(self):
        self.signal("an-older-stop")
        os.makedirs(os.path.dirname(mesh._inbox_path("DECIDE")), exist_ok=True)
        with open(mesh._inbox_path("DECIDE"), "a") as f:
            f.write(json.dumps({"ts": "2026-12-06T10:00:00Z", "from": "a-lane", "to": "DECIDE", "text": "a question"}) + "\n")
        g = self.run_hook([limit()])
        self.assertEqual(next(g), [], "an old signal or an unread line must not start a turn")
        self.signal("L1")
        code, text = next(g)[0]
        self.assertEqual(code, 2)
        self.assertIn("check the real state", text)

    def test_one_signal_starts_one_turn_even_when_the_next_stop_row_is_late(self):
        rows = [limit()]
        self.signal("L1")
        g = self.run_hook(rows)
        self.assertEqual(next(g)[0][0], 2)
        next(g)
        g = self.run_hook(rows)  # the woken turn hit the limit too: its hook starts before the new limit row is written
        self.assertEqual(next(g), [], "the used signal must not start a second turn")
        rows.append(limit("L2"))
        self.signal("L2")
        self.assertEqual([c for c, _ in next(g)], [2], "the signal for the new stop must still start one")

    def test_off_ends_at_once_with_the_signal_there(self):
        with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
            f.write('limit_resume = "off"\n')
        self.signal("L1")
        g = self.run_hook([limit()])
        self.assertEqual(next(g), [(0, "")])


if __name__ == "__main__":
    unittest.main()
