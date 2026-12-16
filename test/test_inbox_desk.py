"""Issue #345: the INBOX desk's roles.toml entry and tick behavior. INBOX is opt-in (never a kit desk), idle-parkable
like WATCH (unset by the kit, 10m under the cost-mode preset so it parks between its 15m wakes, #789), not a night desk, and wakes on the kit's cron:15m (a
poll needs a timer; the cost-mode preset never turns it into event). The tick hooks wake a live INBOX on that cron, but
a box that never opted in to INBOX still reads no lane facts on a tick. Every test runs on a temp FLEET_STATE and a temp
roles.toml; the mesh send is a fake script, so nothing reaches a live fleet.
Run: python3 -m unittest test/test_inbox_desk.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "test"))
from no_host_tick import no_host_tick  # noqa: E402

NOW = 1800000000


def mk(role, last_ago, name=None, status="live", alive=True):
    n = name or role.upper()
    return {"name": n, "role": role, "cli": "claude", "status": status, "paneAlive": alive,
            "lastActive": NOW - last_ago, "session_id": "sid-" + n}


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="inbox-desk-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        os.makedirs(os.path.join(self.state, "logs"))
        self.roles = os.path.join(self.td, "roles.toml")
        self.sendlog = os.path.join(self.td, "send.log")
        # issue #837: the INBOX clock check runs the real fleet_inbox.py poll with this env; keep it off the host's
        # inbox.toml, config dir and home, and put the whole env back after each test
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        no_host_tick(os.environ, self.td)
        send = os.path.join(self.td, "send.sh")
        with open(send, "w") as f:
            f.write('#!/bin/sh\nprintf "%s|%s|%s\\n" "$1" "$2" "$3" >> ' + self.sendlog + "\n")
        os.chmod(send, 0o755)
        env = {"FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_NOW": str(NOW),
               "FLEET_TICK_HOOKS_SEND": send, "FLEET_COST_MODE": "off"}
        for k, v in env.items():
            old = os.environ.get(k)
            os.environ[k] = v
            self.addCleanup(self._restore, k, old)
        os.environ.pop("FLEET_NAME", None)
        os.environ.pop("FLEET_COST_MODE_PARTS", None)
        import fleet_roles
        import fleet_tick_hooks
        self.roles_mod = fleet_roles
        self.hooks = fleet_tick_hooks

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

    def sent(self):
        try:
            with open(self.sendlog) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def run_hooks(self, lanes):
        out = []
        self.hooks.run(lambda: lanes, out.append)
        return out

    def resolve(self, setting, role="inbox"):
        return tuple(self.roles_mod.resolve(setting, role)[:2])


class TestRolesEntry(Base):
    def test_inbox_is_a_role_and_a_desk(self):
        self.assertIn("inbox", self.roles_mod.ROLES)
        self.assertIn("INBOX", self.roles_mod.DESKS)

    def test_kit_desks_are_the_1x_desks(self):
        """Issue #587: the kit default is what 1.x `fleet desks up` starts with no desks line, INBOX included."""
        self.assertEqual(self.resolve("desks"), (["ROUTE", "DECIDE", "AUTH", "OUTBOX", "INBOX"], "kit"))
        self.assertEqual(self.resolve("night_desks"), (["OUTBOX"], "kit"))
        for desk in ("WATCH", "LEARN", "BROWSE", "LISTEN"):
            self.assertNotIn(desk, self.roles_mod.KIT_DESKS)
            self.assertNotIn(desk, self.roles_mod.KIT_NIGHT_DESKS)
        self.assertEqual(self.roles_mod.show()["desksRetired"], [])  # a kit default is never flagged

    def test_control_outbox_is_still_a_kit_desk(self):
        self.assertIn("OUTBOX", self.resolve("desks")[0])

    def test_desks_line_may_name_inbox(self):
        self.write_roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        self.assertEqual(self.resolve("desks"), (["ROUTE", "DECIDE", "INBOX"], "file"))

    def test_kit_wake_is_cron_15m(self):
        self.assertEqual(self.resolve("wake"), ("cron:15m", "kit"))

    def test_control_other_desks_have_no_kit_wake(self):
        for r in ("watch", "learn", "outbox", "listen"):
            self.assertEqual(self.resolve("wake", r), (None, "kit"), r)

    def test_cost_mode_keeps_the_poll_timer(self):
        os.environ["FLEET_COST_MODE"] = "on"
        self.assertEqual(self.resolve("wake"), ("cron:15m", "kit"))
        self.assertEqual(self.resolve("wake", "watch"), ("event", "cost-mode"))  # control: the preset is on

    def test_file_wake_wins(self):
        self.write_roles('[wake]\ninbox = "cron:5m"\n')
        self.assertEqual(self.resolve("wake"), ("cron:5m", "file"))

    def test_idle_park_like_watch(self):
        self.assertIn("inbox", self.roles_mod.PARKABLE)
        self.assertNotIn("inbox", self.roles_mod.NEVER_PARKED)
        self.assertEqual(self.resolve("idle_park"), ("off", "kit"))
        os.environ["FLEET_COST_MODE"] = "on"
        self.assertEqual(self.resolve("idle_park"), ("10m", "cost-mode"))  # under its cron:15m wake (#789)
        self.assertEqual(self.resolve("idle_park", "watch"), ("15m", "cost-mode"))

    def test_file_idle_park_for_inbox_is_valid(self):
        self.write_roles('[idle_park]\ninbox = "30m"\n')
        ok, lines = self.roles_mod.check()
        self.assertTrue(ok, lines)
        self.assertEqual(self.resolve("idle_park"), ("30m", "file"))

    def test_not_a_night_desk_by_default(self):
        self.assertNotIn("INBOX", self.roles_mod.KIT_NIGHT_DESKS)

    def test_roles_show_lists_inbox(self):
        out = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "roles", "show", "--json"], capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        rows = {r["role"]: r for r in json.loads(out.stdout)["roles"]}
        self.assertIn("inbox", rows)
        self.assertEqual(rows["inbox"]["wake"], {"value": "cron:15m", "source": "kit"})
        human = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "roles", "show"], capture_output=True, text=True,
                               timeout=60)
        self.assertRegex(human.stdout, r"(?m)^\s*inbox\b")


class TestTick(Base):
    def test_live_inbox_gets_the_kit_cron_wake(self):
        self.write_roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        out = self.run_hooks([mk("inbox", 16 * 60), mk("watch", 99999)])
        self.assertEqual(out, ["WAKE INBOX (cron:15m, idle 16m)"])
        self.assertEqual(self.sent(), ["fleet-tick|INBOX|WAKE (kit default wake cron:15m): run your standing duties "
                                       "now, then go back to waiting for messages."])

    def test_not_due_inside_15m(self):
        self.write_roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n')
        self.assertEqual(self.run_hooks([mk("inbox", 14 * 60)]), [])

    def test_inbox_in_the_roster_without_a_desks_line_still_wakes(self):
        # --only INBOX brings it up with no desks line: the roster row is enough
        self.write_roster({"INBOX": {"name": "INBOX", "role": "inbox", "mode": "desk"}})
        self.assertEqual(self.run_hooks([mk("inbox", 20 * 60)]), ["WAKE INBOX (cron:15m, idle 20m)"])

    def test_no_inbox_no_facts_read(self):
        # a box that never opted in: the kit's INBOX wake must not make every tick read lane facts
        def boom():
            raise AssertionError("facts read on a box without INBOX")
        self.write_roster({"WATCH": {"name": "WATCH", "role": "watch", "mode": "desk"}})
        out = []
        self.hooks.run(boom, out.append)
        self.assertEqual(out, [])

    def test_no_file_no_roster_no_state(self):
        out = []
        self.hooks.run(lambda: (_ for _ in ()).throw(AssertionError("facts read")), out.append)
        self.assertEqual(out, [])
        self.assertEqual(os.listdir(self.state), ["logs"])

    def test_file_event_stops_the_poll_wake(self):
        self.write_roles('desks = ["ROUTE", "DECIDE", "INBOX"]\n[wake]\ninbox = "event"\n')
        self.assertEqual(self.run_hooks([mk("inbox", 99999)]), [])


if __name__ == "__main__":
    unittest.main()
