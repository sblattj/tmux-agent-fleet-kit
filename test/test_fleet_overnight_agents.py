#!/usr/bin/env python3
"""Issue #642: the box agents part of `fleet overnight`. lib/fleet_overnight_agents.py lists the user's scheduled jobs
(macOS LaunchAgents, Linux systemd user timers) with when each fires next, read-only.

Fixture plists (calendar dict, calendar list, interval, keepalive, run at load, disabled) and fixture launchctl and
systemctl text; a fixed, timezone-aware now so nothing depends on the runner's zone or DST. The live readers are fed
a fake runner, so no test runs launchctl or systemctl. Labels are made up (com.example.*).
Run: python3 -m unittest test/test_fleet_overnight_agents.py
"""
import datetime as dt
import os
import plistlib
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import fleet_overnight_agents as oa  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=-8))  # fixed offset: no DST
NOW = dt.datetime(2026, 12, 12, 22, 30, 15, tzinfo=TZ)  # a Saturday
UNTIL = dt.datetime(2026, 12, 13, 8, 0, tzinfo=TZ)

LAUNCHCTL = """gui/501 = {
\ttype = login
\thandle = 501
\tservices = {
\t\t       0      0 \tcom.example.nightly
\t\t    4242      - \tcom.example.keeper
\t\t       0     78 \tcom.example.poll
\t\t       0      - \tcom.example.twice
\t}
\tunmanaged processes = {
\t}
\tdisabled services = {
\t\t"com.example.off" => disabled
\t\t"com.example.nightly" => enabled
\t}
}
"""

TIMERS_NEW = """NEXT                        LEFT     LAST                        PASSED      UNIT              ACTIVATES
Sun 2026-12-13 07:00:00 UTC 39min    Sat 2026-12-12 07:00:00 UTC 23h ago     backup.timer      backup.service
Mon 2026-12-14 03:00:00 UTC 1 day 5h -                           -           weekly.timer      weekly.service
-                           -        -                           -           idle.timer        idle.service

3 timers listed.
"""

TIMERS_OLD = """NEXT                         LEFT     LAST                         PASSED  UNIT          ACTIVATES
Sun 2026-12-13 06:15:00 UTC  2h left  n/a                          n/a     clean.timer   clean.service
n/a                          n/a      n/a                          n/a     idle.timer    idle.service

2 timers listed.
Pass --all to see loaded but inactive timers, too.
"""

SHOW = """Id=backup.timer
ActiveState=active
TimersCalendar={ OnCalendar=*-*-* 07:00:00 ; next_elapse=Sun 2026-12-13 07:00:00 UTC }

Id=backup.service
ActiveState=inactive
ExecMainStatus=3

Id=weekly.timer
ActiveState=active
TimersCalendar={ OnCalendar=Mon *-*-* 03:00:00 ; next_elapse=Mon 2026-12-14 03:00:00 UTC }

Id=weekly.service
ActiveState=activating
ExecMainStatus=0

Id=idle.timer
ActiveState=inactive
TimersMonotonic={ OnUnitActiveUSec=1h ; next_elapse=0 }

Id=idle.service
ActiveState=inactive
ExecMainStatus=0
"""


def plist(d, label, **keys):
    keys["Label"] = label
    keys.setdefault("ProgramArguments", ["/usr/bin/true"])
    with open(os.path.join(d, label + ".plist"), "wb") as f:
        plistlib.dump(keys, f)


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        plist(self.d, "com.example.nightly", StartCalendarInterval={"Hour": 3, "Minute": 0})
        plist(self.d, "com.example.twice", StartCalendarInterval=[{"Hour": 23, "Minute": 45}, {"Hour": 6}])
        plist(self.d, "com.example.poll", StartInterval=600)
        plist(self.d, "com.example.keeper", KeepAlive=True, RunAtLoad=True)
        plist(self.d, "com.example.boot", RunAtLoad=True)
        plist(self.d, "com.example.off", StartCalendarInterval={"Minute": 5})
        plist(self.d, "com.example.sunday", StartCalendarInterval={"Weekday": 0, "Hour": 9})
        plist(self.d, "com.example.odd", StartCalendarInterval={"Hour": "three"})
        plist(self.d, "com.example.offkeep", KeepAlive=True, Disabled=True)
        with open(os.path.join(self.d, "broken.plist"), "w") as f:
            f.write("not a plist")

    def by_label(self, rows):
        return {r["label"]: r for r in rows}


class NextFire(unittest.TestCase):
    def nf(self, cal, now=NOW):
        return oa.next_calendar_fire(cal, now)

    def test_daily(self):
        self.assertEqual(self.nf({"Hour": 3, "Minute": 0}), dt.datetime(2026, 12, 13, 3, 0, tzinfo=TZ))

    def test_later_today(self):
        self.assertEqual(self.nf({"Hour": 23, "Minute": 45}), dt.datetime(2026, 12, 12, 23, 45, tzinfo=TZ))

    def test_missing_minute_is_wildcard(self):
        self.assertEqual(self.nf({"Hour": 6}), dt.datetime(2026, 12, 13, 6, 0, tzinfo=TZ))
        self.assertEqual(self.nf({"Hour": 22}), dt.datetime(2026, 12, 12, 22, 31, tzinfo=TZ))

    def test_empty_dict_is_every_minute(self):
        self.assertEqual(self.nf({}), dt.datetime(2026, 12, 12, 22, 31, tzinfo=TZ))

    def test_strictly_after_now(self):
        at = dt.datetime(2026, 12, 13, 3, 0, tzinfo=TZ)
        self.assertEqual(self.nf({"Hour": 3, "Minute": 0}, at), dt.datetime(2026, 12, 14, 3, 0, tzinfo=TZ))

    def test_list_takes_earliest(self):
        self.assertEqual(self.nf([{"Hour": 6}, {"Hour": 23, "Minute": 45}]), dt.datetime(2026, 12, 12, 23, 45, tzinfo=TZ))

    def test_weekday_zero_and_seven_are_sunday(self):
        sun = dt.datetime(2026, 12, 13, 9, 0, tzinfo=TZ)
        self.assertEqual(self.nf({"Weekday": 0, "Hour": 9, "Minute": 0}), sun)
        self.assertEqual(self.nf({"Weekday": 7, "Hour": 9, "Minute": 0}), sun)
        self.assertEqual(self.nf({"Weekday": 1, "Hour": 9, "Minute": 0}), dt.datetime(2026, 12, 14, 9, 0, tzinfo=TZ))

    def test_day_and_month(self):
        self.assertEqual(self.nf({"Month": 2, "Day": 29, "Hour": 0, "Minute": 0}), dt.datetime(2028, 2, 29, 0, 0, tzinfo=TZ))

    def test_day_and_weekday_match_either_like_cron(self):
        # Day 20 or any Monday: Monday the 14th comes first
        self.assertEqual(self.nf({"Day": 20, "Weekday": 1, "Hour": 1, "Minute": 0}), dt.datetime(2026, 12, 14, 1, 0, tzinfo=TZ))

    def test_impossible_is_none(self):
        self.assertIsNone(self.nf({"Month": 2, "Day": 30}))

    def test_naive_now_stays_naive(self):
        naive = NOW.replace(tzinfo=None)
        self.assertEqual(self.nf({"Hour": 3, "Minute": 0}, naive), dt.datetime(2026, 12, 13, 3, 0))


class Launchd(Base):
    def test_parse_launchctl_services_only(self):
        svc = oa.parse_launchctl_print(LAUNCHCTL)
        self.assertEqual(svc["com.example.nightly"], {"pid": 0, "last_exit": 0})
        self.assertEqual(svc["com.example.keeper"], {"pid": 4242, "last_exit": None})
        self.assertEqual(svc["com.example.poll"]["last_exit"], 78)
        self.assertNotIn("com.example.off", svc)  # in the disabled section only
        self.assertEqual(oa.parse_launchctl_disabled(LAUNCHCTL), {"com.example.off": True, "com.example.nightly": False})

    def test_read_plists(self):
        rows = self.by_label(oa.launchd_agents(self.d, LAUNCHCTL, NOW, UNTIL))
        self.assertNotIn("broken", rows)
        self.assertNotIn("com.example.odd", rows)  # a non-integer calendar value skips that job only
        for r in rows.values():
            self.assertEqual(set(r), {"label", "source", "schedule", "next_fire", "last_exit", "state"})
            self.assertEqual(r["source"], "launchd")
        n = rows["com.example.nightly"]
        self.assertEqual((n["schedule"], n["next_fire"], n["last_exit"], n["state"]),
                         ("daily 03:00", "2026-12-13T03:00:00-08:00", 0, "loaded"))
        t = rows["com.example.twice"]
        self.assertEqual((t["schedule"], t["next_fire"]), ("daily 23:45; Hour=6", "2026-12-12T23:45:00-08:00"))
        p = rows["com.example.poll"]
        self.assertEqual((p["schedule"], p["next_fire"], p["last_exit"]), ("every 600s", "2026-12-12T22:40:15-08:00", 78))
        k = rows["com.example.keeper"]
        self.assertEqual((k["schedule"], k["next_fire"], k["state"]), ("always", None, "running"))
        self.assertNotIn("com.example.off", rows)  # disabled: left out of the window
        sun = self.by_label(oa.launchd_agents(self.d, LAUNCHCTL, NOW, None))["com.example.sunday"]
        self.assertEqual((sun["next_fire"], sun["state"]), ("2026-12-13T09:00:00-08:00", "not loaded"))

    def test_until_window(self):
        rows = self.by_label(oa.launchd_agents(self.d, LAUNCHCTL, NOW, UNTIL))
        self.assertNotIn("com.example.sunday", rows)  # 09:00 is after until 08:00
        self.assertNotIn("com.example.boot", rows)  # at load only: never fires overnight
        self.assertIn("com.example.keeper", rows)  # always running: it runs through the window
        allr = self.by_label(oa.launchd_agents(self.d, LAUNCHCTL, NOW, None))
        self.assertEqual(allr["com.example.boot"]["schedule"], "at load")
        self.assertIsNone(allr["com.example.boot"]["next_fire"])
        self.assertIn("com.example.sunday", allr)
        self.assertEqual(allr["com.example.off"]["state"], "disabled")  # until=None keeps disabled jobs
        self.assertEqual(allr["com.example.offkeep"]["state"], "disabled")
        self.assertNotIn("com.example.offkeep", rows)  # a disabled KeepAlive job does not run through the window
        self.assertNotIn("com.example.odd", allr)

    def test_sorted_by_next_fire(self):
        rows = oa.launchd_agents(self.d, LAUNCHCTL, NOW, UNTIL)
        fires = [r["next_fire"] for r in rows if r["next_fire"]]
        self.assertEqual(fires, sorted(fires))
        self.assertIsNone(rows[-1]["next_fire"])

    def test_missing_dir_is_empty(self):
        self.assertEqual(oa.launchd_agents(os.path.join(self.d, "nope"), "", NOW, UNTIL), [])


class Systemd(unittest.TestCase):
    def test_parse_new_format(self):
        rows = oa.parse_list_timers(TIMERS_NEW)
        self.assertEqual([r["unit"] for r in rows], ["backup.timer", "weekly.timer", "idle.timer"])
        self.assertEqual(rows[0]["next"], dt.datetime(2026, 12, 13, 7, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(rows[0]["activates"], "backup.service")
        self.assertIsNone(rows[2]["next"])

    def test_parse_old_format(self):
        rows = oa.parse_list_timers(TIMERS_OLD)
        self.assertEqual([(r["unit"], r["next"]) for r in rows],
                         [("clean.timer", dt.datetime(2026, 12, 13, 6, 15, tzinfo=dt.timezone.utc)), ("idle.timer", None)])

    def test_parse_show(self):
        show = oa.parse_systemctl_show(SHOW)
        self.assertEqual(show["backup.timer"]["TimersCalendar"], "{ OnCalendar=*-*-* 07:00:00 ; next_elapse=Sun 2026-12-13 07:00:00 UTC }")
        self.assertEqual(show["backup.service"]["ExecMainStatus"], "3")

    def test_agents(self):
        rows = {r["label"]: r for r in oa.systemd_agents(TIMERS_NEW, SHOW, NOW, None)}
        b = rows["backup.timer"]
        self.assertEqual(b, {"label": "backup.timer", "source": "systemd", "schedule": "*-*-* 07:00:00",
                             "next_fire": "2026-12-12T23:00:00-08:00", "last_exit": 3, "state": "waiting"})
        self.assertEqual(rows["weekly.timer"]["state"], "running")
        self.assertEqual(rows["idle.timer"]["schedule"], "OnUnitActiveUSec=1h")
        self.assertEqual(rows["idle.timer"]["state"], "inactive")

    def test_until_window(self):
        rows = [r["label"] for r in oa.systemd_agents(TIMERS_NEW, SHOW, NOW, UNTIL)]
        self.assertEqual(rows, ["backup.timer"])  # weekly fires after until; idle never

    def test_without_show_output(self):
        rows = oa.systemd_agents(TIMERS_OLD, "", NOW, None)
        self.assertEqual(rows[0]["schedule"], "")
        self.assertIsNone(rows[0]["last_exit"])


class ListAgents(Base):
    def runner(self, table):
        calls = []

        def run(argv):
            calls.append(list(argv))
            for k, v in table.items():
                if list(argv[:len(k)]) == list(k):
                    return v
            return None
        return run, calls

    def test_darwin(self):
        run, calls = self.runner({("launchctl", "print"): LAUNCHCTL})
        rows = oa.list_agents(NOW, UNTIL, system="Darwin", agents_dir=self.d, run=run, uid=501)
        self.assertEqual(calls, [["launchctl", "print", "gui/501"]])
        self.assertIn("com.example.nightly", [r["label"] for r in rows])

    def test_darwin_without_launchctl_still_reads_plists(self):
        run, _ = self.runner({})
        rows = self.by_label(oa.list_agents(NOW, UNTIL, system="Darwin", agents_dir=self.d, run=run, uid=501))
        self.assertEqual(rows["com.example.nightly"]["state"], "not loaded")
        self.assertIsNone(rows["com.example.nightly"]["last_exit"])

    def test_linux(self):
        run, calls = self.runner({("systemctl", "--user", "list-timers"): TIMERS_NEW, ("systemctl", "--user", "show"): SHOW})
        rows = oa.list_agents(NOW, UNTIL, system="Linux", run=run)
        self.assertEqual([r["label"] for r in rows], ["backup.timer"])
        self.assertEqual(calls[0], ["systemctl", "--user", "list-timers", "--all", "--no-pager"])
        self.assertEqual(calls[1][:3], ["systemctl", "--user", "show"])
        for c in calls:  # read-only verbs only
            self.assertIn(c[2], ("list-timers", "show"))

    def test_neither_exists(self):
        run, _ = self.runner({})
        self.assertEqual(oa.list_agents(NOW, UNTIL, system="Linux", run=run), [])
        self.assertEqual(oa.list_agents(NOW, UNTIL, system="Darwin", agents_dir=os.path.join(self.d, "nope"), run=run, uid=501), [])
        self.assertEqual(oa.list_agents(NOW, UNTIL, system="Windows", run=run), [])

    def test_mixed_awareness_is_a_clear_error(self):
        run, _ = self.runner({})
        with self.assertRaises(ValueError):
            oa.list_agents(NOW, UNTIL.replace(tzinfo=None), system="Darwin", agents_dir=self.d, run=run, uid=501)

    def test_default_runner_missing_binary_is_none(self):
        self.assertIsNone(oa.run_readonly(["fleet-overnight-no-such-binary-xyz"]))

    def test_positional_signature(self):
        import inspect
        params = list(inspect.signature(oa.list_agents).parameters.values())
        self.assertEqual([p.name for p in params[:2]], ["now", "until"])
        self.assertTrue(all(p.kind is p.KEYWORD_ONLY for p in params[2:]))


if __name__ == "__main__":
    unittest.main()
