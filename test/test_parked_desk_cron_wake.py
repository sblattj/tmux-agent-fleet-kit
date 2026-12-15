"""Issue #782: a desk with a cron wake that ROUTE parked on tick's idle_park mark is not left down: its next due cron wake reaches
it (the mesh send reopens a parked lane, as the expiry wake already does for AUTH). Tick does not mark such a desk
for park while its cron wake is due, so a wake and a park never land on the same tick, and tick's desks-down line
names a desk parked by idle_park instead of calling it missing.

Case from the report: cost mode on (idle_park inbox 15m before #789 made it 10m), INBOX on the kit's cron:15m wake, parked by `fleet park`
(which never stamped idleParked for inbox), so it got no wake for hours and tick said "INBOX missing".

Own temp FLEET_STATE, roles.toml, HOME and config dir; the mesh send is a fake script and the lifecycle's embedded
python runs with its pane reads stubbed, so nothing here starts or reads tmux or a live fleet.
Run: python3 -m unittest test/test_parked_desk_cron_wake.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)

NOW = 1800000000
ROLES_FILE = '[idle_park]\ninbox = "15m"\n[wake]\ninbox = "cron:15m"\n'


def desk(role, name, status="live", idle=3600, **kw):
    f = {"name": name, "role": role, "cli": "claude", "status": status, "paneAlive": status == "live",
         "lastActive": NOW - idle, "session_id": "sid-pdcw-" + name, "turnOpen": False}
    f.update(kw)
    return f


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="pdcw-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        self.cfg = os.path.join(self.td, "cfg")
        for d in (os.path.join(self.state, "logs"), self.cfg, os.path.join(self.td, "home"),
                  os.path.join(self.td, "claude"), os.path.join(self.td, "codex")):
            os.makedirs(d)
        self.roles = os.path.join(self.td, "roles.toml")
        self.sendlog = os.path.join(self.td, "send.log")
        send = os.path.join(self.td, "send.sh")
        with open(send, "w") as f:
            f.write('#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> ' + self.sendlog + "\n")
        os.chmod(send, 0o755)
        self.env = {"FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_CONFIG_DIR": self.cfg,
                    "FLEET_NOW": str(NOW), "FLEET_TICK_HOOKS_SEND": send, "HOME": os.path.join(self.td, "home"),
                    "FLEET_CLAUDE_HOME": os.path.join(self.td, "claude"), "CODEX_HOME": os.path.join(self.td, "codex"),
                    "FLEET_COST_MODE": "off"}
        for k, v in self.env.items():
            self.addCleanup(self._restore, k, os.environ.get(k))
            os.environ[k] = v
        for k in ("FLEET_NAME", "FLEET_COST_MODE_PARTS", "FLEET_TICK_HOOKS_RENEW"):
            self.addCleanup(self._restore, k, os.environ.get(k))
            os.environ.pop(k, None)

    def _restore(self, k, old):
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old

    def write_roles(self, text):
        with open(self.roles, "w") as f:
            f.write(text)

    def write_roster(self, doc):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(doc, f)

    def write_wake(self, doc):
        with open(os.path.join(self.state, "wake.json"), "w") as f:
            json.dump(doc, f)

    def read_wake(self):
        with open(os.path.join(self.state, "wake.json")) as f:
            return json.load(f)

    def cost_mode_inbox(self):
        """The report's box: cost mode on, no roles.toml idle_park or wake, INBOX opted in by its roster row."""
        os.environ["FLEET_COST_MODE"] = "on"
        self.write_roles("")
        self.write_roster({"INBOX": {"role": "inbox", "status": "parked", "idleParked": False, "cli": "claude"}})


class CronWakeReachesParkedDesk(Base):
    def setUp(self):
        super().setUp()
        import fleet_tick_hooks
        self.hooks = fleet_tick_hooks
        self.sends = []
        real = fleet_tick_hooks._send

        def spy(frm, to, text, timeout=fleet_tick_hooks.SEND_TIMEOUT):
            self.sends.append((to, timeout))
            return real(frm, to, text, timeout)
        fleet_tick_hooks._send = spy
        self.addCleanup(setattr, fleet_tick_hooks, "_send", real)

    def run_hooks(self, lanes):
        out = []
        self.hooks.run(lambda: lanes, out.append)
        return out

    def sent_to(self):
        try:
            with open(self.sendlog) as f:
                return [ln.split("|")[1] for ln in f.read().splitlines()]
        except OSError:
            return []

    def test_control_live_desk_is_woken(self):
        self.write_roles(ROLES_FILE)
        out = self.run_hooks([desk("inbox", "INBOX")])
        self.assertEqual(out, ["WAKE INBOX (cron:15m, idle 60m)"])
        self.assertEqual(self.sends, [("INBOX", self.hooks.SEND_TIMEOUT)])

    def test_idle_parked_desk_gets_its_wake_on_the_next_due_tick(self):
        self.write_roles(ROLES_FILE)
        out = self.run_hooks([desk("inbox", "INBOX", status="parked", idleParked=True)])
        self.assertEqual(out, ["WAKE INBOX (cron:15m, idle 60m, parked: the wake reopens it)"])
        self.assertEqual(self.sent_to(), ["INBOX"])
        # a send to a parked lane reopens it first, so it gets the reopen bound, as the expiry wake does for AUTH
        self.assertEqual(self.sends, [("INBOX", self.hooks.REOPEN_SEND_TIMEOUT)])
        self.assertIn("INBOX", self.read_wake())

    def test_report_case_cost_mode_inbox_parked_without_a_stamp(self):
        self.cost_mode_inbox()
        out = self.run_hooks([desk("inbox", "INBOX", status="parked", idleParked=False)])
        self.assertEqual(out, ["WAKE INBOX (cron:15m, idle 60m, parked: the wake reopens it)"])
        self.assertEqual(self.sent_to(), ["INBOX"])

    def test_parked_desk_woken_recently_waits_its_interval(self):
        self.write_roles(ROLES_FILE)
        self.write_wake({"INBOX": "2027-01-15T07:55:00Z"})  # 5 min before NOW (2027-01-15T08:00:00Z)
        self.assertEqual(self.run_hooks([desk("inbox", "INBOX", status="parked", idleParked=True)]), [])
        self.assertEqual(self.sent_to(), [])

    def test_night_parked_desk_is_left_down(self):
        self.write_roles(ROLES_FILE)
        lanes = [desk("inbox", "INBOX", status="parked", idleParked=True, nightParked=True)]
        self.assertEqual(self.run_hooks(lanes), [])
        self.assertEqual(self.sent_to(), [])

    def test_off_desk_is_left_down(self):
        self.write_roles(ROLES_FILE)
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({"INBOX": {"since": "2027-01-15T07:00:00Z", "by": "ROUTE", "why": None}}, f)
        self.assertEqual(self.run_hooks([desk("inbox", "INBOX", status="parked", idleParked=True)]), [])
        self.assertEqual(self.sent_to(), [])

    def test_parked_desk_not_parked_by_idle_park_is_left_down(self):
        """No stamp true and idle_park off for its role: something else parked it, so no wake reopens it."""
        self.write_roles('[wake]\ninbox = "cron:15m"\n')
        self.assertEqual(self.run_hooks([desk("inbox", "INBOX", status="parked", idleParked=False)]), [])
        self.assertEqual(self.sent_to(), [])

    def test_other_role_with_a_false_stamp_is_left_down(self):
        """#147: an explicit false stamp wins over the current idle_park for every role but inbox (whose false stamp
        is launch's: the park command never stamped inbox before #782). Control: the same AUTH stamped true wakes."""
        self.write_roles('[idle_park]\nauth = "15m"\n[wake]\nauth = "cron:15m"\n')
        self.assertEqual(self.run_hooks([desk("auth", "AUTH", status="parked", idleParked=False)]), [])
        self.assertEqual(self.run_hooks([desk("auth", "AUTH", status="parked", idleParked=True)]),
                         ["WAKE AUTH (cron:15m, idle 60m, parked: the wake reopens it)"])

    def test_browser_job_session_is_left_down(self):
        """BROWSER-JOBS has role browse and its idle park stamps it true (lib/fleet_browser_job.py); a job starts it,
        never a cron wake. Control: a BROWSE desk parked the same way is woken."""
        self.write_roles('[idle_park]\nbrowse = "15m"\n[wake]\nbrowse = "cron:15m"\n')
        self.assertEqual(self.run_hooks([desk("browse", "BROWSER-JOBS", status="parked", idleParked=True)]), [])
        self.assertEqual(self.run_hooks([desk("browse", "BROWSE", status="parked", idleParked=True)]),
                         ["WAKE BROWSE (cron:15m, idle 60m, parked: the wake reopens it)"])

    def test_failed_reopen_waits_one_interval_before_the_next_try(self):
        """A reopen that fails must not hold every tick for the reopen bound: the next try waits one interval."""
        self.write_roles(ROLES_FILE)
        with open(os.environ["FLEET_TICK_HOOKS_SEND"], "w") as f:
            f.write('#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> ' + self.sendlog + '\necho "reopen failed" >&2\nexit 1\n')
        parked = desk("inbox", "INBOX", status="parked", idleParked=True)
        out = self.run_hooks([parked])
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("WAKE INBOX failed (") and out[0].endswith("; the next try waits 15m)"), out)
        self.assertNotIn("INBOX", {k for k in self.read_wake() if k != "_reopen_failed"})
        os.environ["FLEET_NOW"] = str(NOW + 600)  # 10 min later: no second try
        self.assertEqual([ln for ln in self.run_hooks([parked]) if ln.startswith("WAKE ")], [])
        self.assertEqual(self.sent_to(), ["INBOX"])
        os.environ["FLEET_NOW"] = str(NOW + 960)  # 16 min later: it tries again
        self.run_hooks([parked])
        self.assertEqual(self.sent_to(), ["INBOX", "INBOX"])
        os.chmod(os.environ["FLEET_TICK_HOOKS_SEND"], 0o755)
        with open(os.environ["FLEET_TICK_HOOKS_SEND"], "w") as f:  # control: once it works the retry stamp goes away
            f.write('#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> ' + self.sendlog + "\n")
        os.environ["FLEET_NOW"] = str(NOW + 1920)
        self.assertEqual(self.run_hooks([parked]), ["WAKE INBOX (cron:15m, idle 92m, parked: the wake reopens it)"])
        self.assertNotIn("_reopen_failed", self.read_wake())

    def test_stopped_desk_is_left_down(self):
        """A live roster row whose pane is gone is stopped, not parked: left alone, as before."""
        self.write_roles(ROLES_FILE)
        self.assertEqual(self.run_hooks([desk("inbox", "INBOX", paneAlive=False)]), [])


PYLIB_RUNNER = r"""
import json, sys
text = open(sys.argv[1]).read()
start = text.index("\n", text.index("PYLIB <<'PY'")) + 1
g = {"__name__": "fleet_lifecycle_pylib"}
exec(compile(text[start:text.index("\nPY\n", start)], "PYLIB", "exec"), g)
g["pane_activity"] = lambda: {}
g["pane_is_live"] = lambda name, e, act, no_dead=False: e.get("status", "live") == "live"
g["own_activity"] = lambda name, e, launched: (0, False)
g["inbox"] = lambda name, e: (0, 0)
roster = json.load(open(sys.argv[2]))
what = sys.argv[3]
if what == "facts":
    print(json.dumps({n: g["facts"](n, e, {})["action"] for n, e in roster.items()}))
else:
    print(g["desks_line"](roster))
"""


class LifecycleSide(Base):
    def lifecycle(self, roster, what):
        self.write_roster(roster)
        env = dict(self.env, FLEET_KIT_LIB=LIB, PATH="/usr/bin:/bin", FLEET_COST_MODE=os.environ["FLEET_COST_MODE"],
                   FLEET_NOW=os.environ["FLEET_NOW"])
        p = subprocess.run([sys.executable, "-I", "-c", PYLIB_RUNNER, os.path.join(ROOT, "bin", "fleet-lifecycle"),
                            os.path.join(self.state, "roster.json"), what],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    @staticmethod
    def live_desk(role, idle=3600):
        return {"role": role, "cli": "claude", "status": "live", "pane": "%1", "session_id": "sid-pdcw",
                "lastActive": NOW - idle, "at": "2027-01-15T06:00:00Z"}

    def test_control_park_mark_while_the_wake_is_not_due(self):
        self.write_roles(ROLES_FILE)
        self.write_wake({"INBOX": "2027-01-15T07:55:00Z"})  # woken 5 min ago: next wake not due for 10 min
        self.assertEqual(json.loads(self.lifecycle({"INBOX": self.live_desk("inbox")}, "facts")), {"INBOX": "park"})

    def test_no_park_mark_on_the_tick_its_cron_wake_is_due(self):
        """Same tick, same idle threshold: the hooks wake it after the table; a park mark then would cut that turn."""
        self.write_roles(ROLES_FILE)
        self.assertEqual(json.loads(self.lifecycle({"INBOX": self.live_desk("inbox")}, "facts")), {"INBOX": "-"})

    def test_control_desk_without_a_cron_wake_still_parks(self):
        self.write_roles('[idle_park]\nauth = "15m"\n')
        self.assertEqual(json.loads(self.lifecycle({"AUTH": self.live_desk("auth")}, "facts")), {"AUTH": "park"})

    def test_equal_thresholds_a_polling_desk_is_never_marked(self):
        """What the mark guard costs: with idle_park equal to the cron interval (cost mode's INBOX before #789: 15m and 15m; the preset is 10m now, test_cost_mode_inbox_idle_park.py) a
        desk that runs each wake is woken every interval and never marked, since its last wake is always at least as
        old as its idle time. Two hours of 5 min ticks, each wake taking a 2 min turn."""
        import fleet_tick_hooks
        self.write_roles(ROLES_FILE)
        row = self.live_desk("inbox", idle=0)
        actions, wakes = [], 0
        for i in range(25):
            now = NOW + 300 * i
            os.environ["FLEET_NOW"] = str(now)
            act = json.loads(self.lifecycle({"INBOX": row}, "facts"))["INBOX"]
            actions.append(act)
            out = []
            fleet_tick_hooks.run(lambda: [desk("inbox", "INBOX", lastActive=row["lastActive"])], out.append)
            if any(ln.startswith("WAKE INBOX (") for ln in out):
                wakes += 1
                row = dict(row, lastActive=now + 120)
        self.assertNotIn("park", actions)
        self.assertGreaterEqual(wakes, 6)

    def test_desks_line_names_a_desk_parked_by_cost_mode_idle_park(self):
        self.cost_mode_inbox()
        line = self.lifecycle({"INBOX": {"role": "inbox", "status": "parked", "idleParked": False, "cli": "claude"}},
                              "desks")
        self.assertNotIn("INBOX missing", line)
        self.assertIn("INBOX parked by cost mode idle_park", line)

    def test_desks_line_keeps_missing_for_another_role_stamped_false(self):
        """#147 pinned: a parked AUTH stamped false still reads missing with cost mode on."""
        self.cost_mode_inbox()
        line = self.lifecycle({"AUTH": {"role": "auth", "status": "parked", "idleParked": False, "cli": "claude"}},
                              "desks")
        self.assertIn("AUTH missing", line)

    def test_control_desks_line_still_says_missing_without_idle_park(self):
        self.write_roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        line = self.lifecycle({"INBOX": {"role": "inbox", "status": "parked", "idleParked": False, "cli": "claude"}},
                              "desks")
        self.assertIn("INBOX missing", line)


class ParkStampsInbox(unittest.TestCase):
    def test_fleet_park_stamps_idle_parked_for_every_idle_parkable_role(self):
        """cmd_park's idleParked stamp covers the same roles its own guard lets through (inbox was left out)."""
        with open(os.path.join(ROOT, "bin", "fleet-lifecycle")) as f:
            text = f.read()
        i = text.index("local idp=false")
        line = text[i:text.index("\n", text.index("\n", i) + 1)]
        for role in ("watch", "learn", "auth", "browse", "outbox", "inbox"):
            self.assertIn(role, line.split("in ", 1)[1].split(")")[0].split("|"), line)


if __name__ == "__main__":
    unittest.main()
