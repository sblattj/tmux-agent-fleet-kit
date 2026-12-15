"""Issue #787: the pieces of the schedule's tick-hooks job that need no process tree (the end-to-end run is
test/test_tick_hooks_schedule.sh): the job's command, interval and limit; the overdue WARN told to ROUTE once per
streak; the idle_park holdback right after a wake another run sent; one hold recheck at a time. Temp FLEET_STATE and
roles.toml; the mesh send is the FLEET_TICK_HOOKS_SEND seam. Run: python3 -m unittest test/test_tick_hooks_schedule_unit.py
"""
import fcntl
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

NOW = 1800000000
ROLES = '[idle_park]\ninbox = "15m"\n[wake]\ninbox = "cron:15m"\n'


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def desk(status="live", idle=3600, **kw):
    f = {"name": "INBOX", "role": "inbox", "cli": "claude", "status": status, "paneAlive": status == "live",
         "lastActive": NOW - idle, "session_id": "sid-787", "turnOpen": False}
    f.update(kw)
    return f


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="tkhs-unit-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        os.makedirs(os.path.join(self.state, "logs"))
        roles = os.path.join(self.td, "roles.toml")
        with open(roles, "w") as f:
            f.write(ROLES)
        self.sendlog = os.path.join(self.td, "send.log")
        self.failto = os.path.join(self.td, "fail")
        open(self.failto, "w").close()
        send = os.path.join(self.td, "send.sh")
        with open(send, "w") as f:
            f.write('#!/bin/sh\ngrep -qx "$2" %s && exit 1\nprintf "%%s|%%s|%%s\\n" "$1" "$2" "$3" >> %s\n'
                    % (self.failto, self.sendlog))
        os.chmod(send, 0o755)
        env = {"FLEET_STATE": self.state, "FLEET_ROLES_FILE": roles, "FLEET_NOW": str(NOW),
               "FLEET_TICK_HOOKS_SEND": send, "FLEET_COST_MODE": "off", "HOME": os.path.join(self.td, "home"),
               "FLEET_CONFIG_DIR": os.path.join(self.td, "cfg")}
        for k, v in env.items():
            self.addCleanup(self._restore, k, os.environ.get(k))
            os.environ[k] = v
        for k in ("FLEET_NAME", "FLEET_ROUTE", "FLEET_SCHEDULE_SCALE", "FLEET_TICK_HOOKS_RENEW", "FLEET_COST_MODE_PARTS",
                  "FLEET_INBOX_CONFIG", "FLEET_TICK_HOOKS_POLL"):
            self.addCleanup(self._restore, k, os.environ.get(k))
            os.environ.pop(k, None)
        import fleet_tick_hooks
        self.hooks = fleet_tick_hooks

    def _restore(self, k, old):
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old

    def wake_json(self, doc):
        with open(os.path.join(self.state, "wake.json"), "w") as f:
            json.dump(doc, f)

    def sent(self, to):
        try:
            with open(self.sendlog) as f:
                return [ln for ln in f.read().splitlines() if ln.split("|")[1] == to]
        except OSError:
            return []

    def run_hooks(self, lanes, now, tell):
        os.environ["FLEET_NOW"] = str(now)
        out = []
        self.hooks.run(lambda: lanes, out.append, tell_route=tell)
        return out


class Job(Base):
    def test_the_job_runs_tick_hooks_only_every_120_s(self):
        import fleet_schedule as fs
        self.assertEqual(" ".join(fs.command("tick-hooks")[1:]), "tick --hooks-only")  # the job runs no table
        self.assertEqual(fs.interval("tick-hooks"), 120)
        self.assertGreaterEqual(fs.limit("tick-hooks"), 4 * self.hooks.REOPEN_SEND_TIMEOUT)

    def test_its_interval_ignores_the_pr_poller_setting(self):
        import fleet_schedule as fs
        os.makedirs(os.path.join(self.state, "pr-poller"))
        with open(os.path.join(self.state, "pr-poller", "schedule.json"), "w") as f:
            json.dump({"intervalSec": 3600}, f)
        self.assertEqual(fs.interval("tick-hooks"), 120)
        self.assertEqual(fs.interval("pr-lanes"), 3600)  # control: the setting is read


class OverdueToldOnce(Base):
    def setUp(self):
        super().setUp()
        with open(self.failto, "w") as f:
            f.write("INBOX\n")  # INBOX's wake fails, so it stays overdue

    def test_told_once_per_streak_and_again_after_a_wake(self):
        self.wake_json({"INBOX": iso(NOW - 5 * 900)})
        out = self.run_hooks([desk()], NOW, True)
        self.assertTrue(any(ln.startswith("WARN wake INBOX: cron:15m is overdue") for ln in out), out)
        self.assertEqual(len(self.sent("ROUTE")), 1)
        self.run_hooks([desk()], NOW + 120, True)
        self.assertEqual(len(self.sent("ROUTE")), 1)  # same streak: not again
        open(self.failto, "w").close()
        self.run_hooks([desk()], NOW + 240, True)
        self.assertEqual(len(self.sent("INBOX")), 1)
        with open(os.path.join(self.state, "wake.json")) as f:
            self.assertNotIn("_overdue_told", json.load(f))  # the wake ended the streak
        with open(self.failto, "w") as f:
            f.write("INBOX\n")
        self.run_hooks([desk()], NOW + 240 + 5 * 900, True)
        self.assertEqual(len(self.sent("ROUTE")), 2)

    def test_only_the_jobs_wake_is_marked_for_the_park_holdback(self):
        open(self.failto, "w").close()
        self.wake_json({"INBOX": iso(NOW - 1800)})
        self.run_hooks([desk()], NOW, False)
        with open(os.path.join(self.state, "wake.json")) as f:
            self.assertNotIn("_job_woke", json.load(f))  # a tick's wake: the #782 same-tick holdback only
        self.run_hooks([desk()], NOW + 1800, True)
        with open(os.path.join(self.state, "wake.json")) as f:
            self.assertEqual(json.load(f)["_job_woke"], {"INBOX": iso(NOW + 1800)})
        self.run_hooks([desk()], NOW + 3600, False)
        with open(os.path.join(self.state, "wake.json")) as f:
            self.assertNotIn("_job_woke", json.load(f))  # the tick's later wake drops it
        self.assertEqual(len(self.sent("INBOX")), 3)

    def test_a_plain_tick_prints_the_warn_and_sends_no_copy(self):
        self.wake_json({"INBOX": iso(NOW - 5 * 900)})
        out = self.run_hooks([desk()], NOW, False)
        self.assertTrue(any(ln.startswith("WARN wake INBOX") for ln in out), out)
        self.assertEqual(self.sent("ROUTE"), [])

    def test_a_failed_tell_is_tried_again_next_run(self):
        with open(self.failto, "a") as f:
            f.write("ROUTE\n")
        self.wake_json({"INBOX": iso(NOW - 5 * 900)})
        out = self.run_hooks([desk()], NOW, True)
        self.assertTrue(any("could not tell ROUTE" in ln for ln in out), out)
        with open(self.failto, "w") as f:
            f.write("INBOX\n")
        self.run_hooks([desk()], NOW + 120, True)
        self.assertEqual(len(self.sent("ROUTE")), 1)


class ParkHoldbackAfterAFreshWake(Base):
    def test_a_wake_the_job_just_sent_holds_the_mark_until_the_desk_answers(self):
        self.wake_json({"INBOX": iso(NOW - 30), "_job_woke": {"INBOX": iso(NOW - 30)}})
        self.assertTrue(self.hooks.cron_wake_due(desk(idle=3600)))
        self.assertFalse(self.hooks.cron_wake_due(desk(idle=10)))  # active since the wake: its turn ran
        self.wake_json({"INBOX": iso(NOW - 30)})
        self.assertFalse(self.hooks.cron_wake_due(desk(idle=3600)))  # a tick's own wake holds nothing past its tick
        t = iso(NOW - self.hooks.WAKE_GRACE - 1)
        self.wake_json({"INBOX": t, "_job_woke": {"INBOX": t}})
        self.assertFalse(self.hooks.cron_wake_due(desk(idle=3600)))  # an old wake holds nothing
        self.wake_json({"INBOX": iso(NOW - 1800)})
        self.assertTrue(self.hooks.cron_wake_due(desk(idle=3600)))  # control: a due wake still holds it (#782)


class HoldRecheckOneAtATime(Base):
    def setUp(self):
        super().setUp()
        goal = os.path.join(self.td, "w.goal.json")
        with open(goal, "w") as f:
            json.dump({"goal": "x", "done": [], "openCalls": [
                {"id": "R1", "on": "ROUTE", "status": "open", "question": "PUBLISH GO", "at": iso(time.time() - 3 * 3600)}]}, f)
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"W787": {"name": "W787", "role": "worker", "status": "parked", "goalFile": goal}}, f)
        import fleet_hold_recheck
        self.rc = fleet_hold_recheck

    def test_a_held_lock_sends_nothing_then_the_free_lock_sends_once(self):
        with open(os.path.join(self.state, "hold-recheck.lock"), "a") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            self.assertEqual(self.rc.send(), [])
        sent = self.rc.send()
        self.assertTrue(any(t.startswith("RECHECK R1 W787") for t in sent), sent)
        self.assertEqual(self.rc.send(), [])  # once per 2h


if __name__ == "__main__":
    unittest.main()
