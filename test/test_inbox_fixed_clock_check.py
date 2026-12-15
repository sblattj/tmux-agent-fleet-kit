"""INBOX's timed check runs on a fixed clock. Before, its cron:D wake needed the desk idle for D too, so every message
INBOX handled pushed the next check back. Now each D slot runs a read-only `fleet inbox poll --no-mark` with no model,
and INBOX is woken only for something new, for a full poll every 30 minutes, or when there is nothing to check with. A
wake that comes due in an open turn waits for the turn's end.

Temp FLEET_STATE, roles.toml and HOME; the mesh send and the poll are fake scripts. INBOX_CLOCK_KIT runs another tree
(a red run against the unpatched kit). Run: python3 -m unittest test/test_inbox_fixed_clock_check.py
"""
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if os.environ.get("INBOX_CLOCK_KIT"):
    sys.path.insert(0, os.path.join(os.environ["INBOX_CLOCK_KIT"], "lib"))
    import fleet_tick_hooks  # noqa: E402,F401  (before the harness puts this tree's lib first)
import test_tick_hooks_schedule_unit as tkhs  # noqa: E402  (the Base harness; its tests are not collected here)

NOW, iso, desk = tkhs.NOW, tkhs.iso, tkhs.desk
ROLES = '[wake]\ninbox = "cron:5m"\nauth = "cron:5m"\n'


class Clock(tkhs.Base):
    def setUp(self):
        super().setUp()
        self.roles(ROLES)
        os.makedirs(os.environ["FLEET_CONFIG_DIR"])
        self.items = os.path.join(self.td, "items")
        self.polls = os.path.join(self.td, "polls")
        poll = os.path.join(self.td, "poll.sh")
        with open(poll, "w") as f:
            f.write('#!/bin/sh\necho "$@" >> %s\n[ -e %s.fail ] && exit 2\ncat %s 2>/dev/null\nexit 0\n'
                    % (self.polls, self.items, self.items))
        os.chmod(poll, 0o755)
        self.addCleanup(self._restore, "FLEET_TICK_HOOKS_POLL", os.environ.get("FLEET_TICK_HOOKS_POLL"))
        os.environ["FLEET_TICK_HOOKS_POLL"] = poll

    def roles(self, text):
        with open(os.environ["FLEET_ROLES_FILE"], "w") as f:
            f.write(text)

    def source(self):
        with open(os.path.join(os.environ["FLEET_CONFIG_DIR"], "inbox.toml"), "w") as f:
            f.write('[switches]\nchat = true\n[sources.chat]\ncmd = ["true"]\n')

    def new(self, *ids):
        with open(self.items, "w") as f:
            for i in ids:
                f.write(json.dumps({"source": "chat", "id": i, "body": "text of " + i}) + "\n")

    def wakes(self):
        return len(self.sent("INBOX"))

    def wake_doc(self):
        with open(os.path.join(self.state, "wake.json")) as f:
            return json.load(f)


class EverySlot(Clock):
    """The check fails each time, so every slot sends a wake: the clock itself is what shows."""

    def setUp(self):
        super().setUp()
        self.source()
        open(self.items + ".fail", "w").close()


class FixedClock(EverySlot):
    def test_messages_between_checks_do_not_delay_them(self):
        at = []
        for t in range(0, 3601, 120):  # the job's runs; a message 10 s before each one
            n = self.wakes()
            self.run_hooks([desk(lastActive=NOW + t - 10)], NOW + t, True)
            if self.wakes() > n:
                at.append(t)
        self.assertEqual(len(at), 13, at)  # one per 5 min slot, the first run included: no drift to 6 min
        self.assertTrue(all(t % 300 < 120 for t in at), at)

    def test_no_source_keeps_the_idle_rule(self):
        os.remove(os.path.join(os.environ["FLEET_CONFIG_DIR"], "inbox.toml"))
        self.run_hooks([desk(lastActive=NOW - 10)], NOW, True)
        self.assertEqual(self.wakes(), 0)
        self.run_hooks([desk()], NOW, True)
        self.assertEqual(self.wakes(), 1)
        self.assertFalse(os.path.exists(self.polls))

    def test_other_desks_still_wait_for_idle(self):
        auth = desk(name="AUTH", role="auth", lastActive=NOW - 10)
        self.run_hooks([auth], NOW, True)
        self.assertEqual(self.sent("AUTH"), [])
        self.run_hooks([dict(auth, lastActive=NOW - 300)], NOW, True)
        self.assertEqual(len(self.sent("AUTH")), 1)

    def test_tick_and_job_send_one_wake(self):
        for tell in (True, False, True, False):
            self.run_hooks([desk()], NOW, tell)
        self.assertEqual(self.wakes(), 1)

    def test_tick_and_job_at_the_same_moment_send_one_wake(self):
        os.environ["FLEET_NOW"] = str(NOW)
        go = threading.Barrier(2)

        def one(tell):
            go.wait()
            self.hooks.run(lambda: [desk()], lambda ln: None, tell_route=tell)
        ts = [threading.Thread(target=one, args=(x,)) for x in (True, False)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(self.wakes(), 1)


class TickAndJob(EverySlot):
    """ROUTE's own `fleet tick` leaves the check to the schedule's tick-hooks job while that runs, so a slow source
    never holds ROUTE's turn. With no job running, a tick checks."""

    def job_started(self, at):
        os.makedirs(os.path.join(self.state, "schedule"), exist_ok=True)
        with open(os.path.join(self.state, "schedule", "tick-hooks.json"), "w") as f:
            json.dump({"startedAt": at}, f)

    def test_a_tick_leaves_the_check_to_a_running_job(self):
        self.job_started(NOW - 60)
        self.run_hooks([desk()], NOW, False)
        self.assertEqual(self.wakes(), 0)
        self.assertFalse(os.path.exists(self.polls))
        self.run_hooks([desk()], NOW, True)
        self.assertEqual(self.wakes(), 1)

    def test_with_no_job_running_a_tick_checks(self):
        self.job_started(NOW - 600)
        self.run_hooks([desk()], NOW, False)
        self.assertEqual(self.wakes(), 1)

    def test_a_tick_still_sends_a_wake_that_waits(self):
        self.job_started(NOW - 60)
        self.run_hooks([desk(turnOpen=True)], NOW, True)
        self.assertEqual(self.wakes(), 0)
        self.run_hooks([desk()], NOW + 30, False)
        self.assertEqual(self.wakes(), 1)
        with open(self.polls) as f:
            self.assertEqual(len(f.read().splitlines()), 1)  # the job's check only


class OpenTurn(EverySlot):
    def test_an_open_turn_is_never_interrupted_and_the_wake_comes_right_after(self):
        self.run_hooks([desk()], NOW, True)
        for t in range(120, 1200, 120):
            self.run_hooks([desk(turnOpen=True, lastActive=NOW + t)], NOW + t, True)
        self.assertEqual(self.wakes(), 1)  # only the first
        self.run_hooks([desk(lastActive=NOW + 1199)], NOW + 1200, True)
        self.assertEqual(self.wakes(), 2)  # once, not one per missed slot

    def test_the_job_waits_for_the_end_of_the_turn(self):
        self.run_hooks([desk()], NOW, True)
        self.run_hooks([desk(turnOpen=True)], NOW + 300, True)
        looks = []

        def facts(names):
            looks.append(names)
            return [desk(turnOpen=len(looks) < 4)]
        self.hooks.after_turn(facts, lambda ln: None, bound=5, every=0.01)
        self.assertEqual((len(looks), self.wakes()), (4, 2))
        self.hooks.after_turn(facts, lambda ln: None, bound=5, every=0.01)
        self.assertEqual((len(looks), self.wakes()), (4, 2))  # nothing waits any more

    def test_that_wait_is_bounded(self):
        self.run_hooks([desk()], NOW, True)
        self.run_hooks([desk(turnOpen=True)], NOW + 300, True)
        t = time.monotonic()
        self.hooks.after_turn(lambda names: [desk(turnOpen=True)], lambda ln: None, bound=0.2, every=0.01)
        self.assertLess(time.monotonic() - t, 3)
        self.assertEqual(self.wakes(), 1)


class Script(Clock):
    def setUp(self):
        super().setUp()
        self.source()
        self.run_hooks([desk()], NOW, True)  # the first run is a full wake
        self.assertEqual(self.wakes(), 1)

    def test_nothing_new_wakes_nobody_and_still_polls_on_time(self):
        for t in range(120, 1800, 120):
            self.run_hooks([desk()], NOW + t, True)
        self.assertEqual(self.wakes(), 1)
        with open(self.polls) as f:
            runs = f.read().splitlines()
        self.assertEqual(len(runs), 6)
        self.assertEqual(set(runs), {"poll --json --no-mark"})  # consumes nothing: INBOX's own poll still shows it

    def test_the_poll_finds_tools_in_the_user_bin(self):
        """The schedule's PATH can lack ~/.local/bin, where a source's command may look for its own tool."""
        with open(os.environ["FLEET_TICK_HOOKS_POLL"], "w") as f:
            f.write('#!/bin/sh\ncase ":$PATH:" in *":$HOME/.local/bin:"*) exit 0 ;; esac\nexit 2\n')
        self.addCleanup(self._restore, "PATH", os.environ["PATH"])
        os.environ["PATH"] = "/usr/bin:/bin"
        self.run_hooks([desk()], NOW + 300, True)
        self.assertEqual(self.wakes(), 1)  # it ran clean, so no fallback wake

    def test_a_new_item_wakes_once_while_other_desks_write(self):
        self.new("m1")
        for t in (300, 420, 600, 900):
            self.run_hooks([desk(lastActive=NOW + t - 5)], NOW + t, True)
        self.assertEqual(self.wakes(), 2)
        self.assertIn("1 new", self.sent("INBOX")[1])
        self.new("m1", "m2")
        self.run_hooks([desk()], NOW + 1200, True)
        self.assertEqual(self.wakes(), 3)

    def test_no_message_text_or_id_is_stored_or_sent(self):
        self.new("secret-id")
        self.run_hooks([desk()], NOW + 300, True)
        kept = json.dumps(self.wake_doc()) + "".join(self.sent("INBOX"))
        self.assertNotIn("secret-id", kept)

    def test_a_full_wake_every_30_minutes(self):
        for t in range(120, 7201, 120):
            self.run_hooks([desk()], NOW + t, True)
        self.assertEqual(self.wakes(), 5)

    def test_a_failing_script_falls_back_to_a_wake_every_slot(self):
        open(self.items + ".fail", "w").close()
        for t in (300, 420, 600):
            self.run_hooks([desk()], NOW + t, True)
        self.assertEqual(self.wakes(), 3)

    def test_an_item_found_in_a_turn_and_read_in_it_needs_no_wake(self):
        self.new("m1")
        self.run_hooks([desk(turnOpen=True)], NOW + 300, True)
        self.new()
        self.run_hooks([desk(turnOpen=True)], NOW + 600, True)
        self.run_hooks([desk()], NOW + 720, True)
        self.assertEqual(self.wakes(), 1)

    def test_quiet_checks_are_not_overdue(self):
        out = []
        for t in range(120, 1800, 120):
            out += self.run_hooks([desk()], NOW + t, True)
        self.assertFalse([ln for ln in out if "overdue" in ln], out)

    def test_a_turn_open_for_four_intervals_is_overdue(self):
        self.new("m1")
        out = []
        for t in range(120, 1800, 120):
            out += self.run_hooks([desk(turnOpen=True)], NOW + t, True)
        self.assertTrue([ln for ln in out if "overdue" in ln], out)
        self.assertEqual(len(self.sent("ROUTE")), 1)

    def test_a_due_check_holds_the_park_mark(self):
        os.environ["FLEET_NOW"] = str(NOW + 120)
        self.assertFalse(self.hooks.cron_wake_due(desk(lastActive=NOW + 60)))
        os.environ["FLEET_NOW"] = str(NOW + 300)
        self.assertTrue(self.hooks.cron_wake_due(desk(lastActive=NOW + 60)))


class CostMode(Clock):
    """#789: cost mode parks INBOX after 10 idle minutes; the clock still reaches it."""

    def test_a_parked_inbox_stays_down_until_something_is_new(self):
        os.environ["FLEET_COST_MODE"] = "on"
        self.roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')  # the kit's cron:15m, the preset's 10m
        self.source()
        self.run_hooks([desk()], NOW, True)
        down = desk(status="parked", idleParked=True)
        self.new("m1")
        self.run_hooks([down], NOW + 840, True)
        self.assertEqual(self.wakes(), 1)  # not a slot yet
        out = self.run_hooks([down], NOW + 900, True)
        self.assertEqual(self.wakes(), 2)
        self.assertIn("1 new", self.sent("INBOX")[1])
        self.assertTrue(any("parked: the wake reopens it" in ln for ln in out), out)

    def test_a_parked_inbox_is_reopened_for_the_full_poll(self):
        os.environ["FLEET_COST_MODE"] = "on"
        self.roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        self.source()
        self.run_hooks([desk()], NOW, True)
        down = desk(status="parked", idleParked=True)
        self.run_hooks([down], NOW + 900, True)
        self.assertEqual(self.wakes(), 1)  # nothing new: no reopen, no tokens
        self.run_hooks([down], NOW + 1800, True)
        self.assertEqual(self.wakes(), 2)


if __name__ == "__main__":
    unittest.main()
