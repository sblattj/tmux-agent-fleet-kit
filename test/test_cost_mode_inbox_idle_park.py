"""Issue #789: cost mode parks INBOX between its cron wakes. The preset gave INBOX idle_park 15m next to the kit's
cron:15m wake; since #782 tick never marks a desk for park on the tick its cron wake is due, so with equal thresholds a
healthy INBOX (one that runs each wake) was woken every 15 minutes and never parked, and cost mode saved nothing on it.
Now the preset sets INBOX idle_park 10m and keeps the 15m wake: after a wake's turn INBOX goes idle, is marked park
10 minutes later, ROUTE parks it, and the next cron wake reopens it.

Own temp FLEET_STATE, roles.toml, HOME and config dir (the #782 test's Base); the mesh send is a fake script and the
lifecycle's embedded python runs with its pane reads stubbed, so nothing here starts or reads tmux or a live fleet.
Run: python3 -m unittest test/test_cost_mode_inbox_idle_park.py
"""
import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_parked_desk_cron_wake as pdcw  # noqa: E402  (the Base harness; its tests are not collected here)

ROOT, LIB, NOW = pdcw.ROOT, pdcw.LIB, pdcw.NOW


# The #782 runner without its inbox() stub, so the real unread read of $FLEET_STATE/inbox runs
RUNNER = pdcw.PYLIB_RUNNER.replace('g["inbox"] = lambda name, e: (0, 0)\n', "")
assert RUNNER != pdcw.PYLIB_RUNNER


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class CostModeInbox(pdcw.Base):
    def setUp(self):
        super().setUp()
        os.environ["FLEET_COST_MODE"] = "on"
        self.write_roles("")

    def roles_get(self, setting, role):
        p = subprocess.run([sys.executable, os.path.join(LIB, "fleet_roles.py"), "get", setting, role, "--source"],
                           env=dict(os.environ), capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def lifecycle(self, roster, what):
        self.write_roster(roster)
        env = dict(self.env, FLEET_KIT_LIB=LIB, PATH="/usr/bin:/bin", FLEET_COST_MODE=os.environ["FLEET_COST_MODE"],
                   FLEET_NOW=os.environ["FLEET_NOW"])
        p = subprocess.run([sys.executable, "-I", "-c", RUNNER, os.path.join(ROOT, "bin", "fleet-lifecycle"),
                            os.path.join(self.state, "roster.json"), what],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def test_preset_inbox_idle_park_is_10m(self):
        self.assertEqual(self.roles_get("idle_park", "inbox"), "10m\tcost-mode")

    def test_preset_keeps_the_kit_cron_15m_wake(self):
        self.assertEqual(self.roles_get("wake", "inbox"), "cron:15m\tkit")

    def test_other_desks_keep_15m(self):
        for role in ("auth", "watch", "learn", "browse"):
            self.assertEqual(self.roles_get("idle_park", role), "15m\tcost-mode", role)

    def test_control_cost_mode_off_never_parks_inbox(self):
        os.environ["FLEET_COST_MODE"] = "off"
        self.assertEqual(self.roles_get("idle_park", "inbox"), "off\tkit")

    def test_roles_toml_still_beats_the_preset(self):
        self.write_roles('[idle_park]\ninbox = "15m"\n')
        self.assertEqual(self.roles_get("idle_park", "inbox"), "15m\tfile")

    def test_polling_inbox_parks_between_wakes(self):
        """Two hours of 5 min ticks. Each cron wake reopens INBOX (or wakes it live) for a 2 min turn; a park mark is
        taken by ROUTE at once. On v1.0.23 (15m/15m) INBOX is never marked; now it parks after each wake's turn and the
        next wake still comes."""
        import fleet_tick_hooks
        row = {"role": "inbox", "cli": "claude", "status": "live", "pane": "%1", "session_id": "sid-cmip",
               "lastActive": NOW, "at": "2027-01-15T06:00:00Z"}
        marks, wakes, parked_ticks = 0, 0, 0
        for i in range(25):
            now = NOW + 300 * i
            os.environ["FLEET_NOW"] = str(now)
            if row["status"] == "live":
                if json.loads(self.lifecycle({"INBOX": row}, "facts"))["INBOX"] == "park":
                    marks += 1
                    row = {k: v for k, v in row.items() if k != "pane"}
                    row.update(status="parked", idleParked=True)
            else:
                parked_ticks += 1
            out = []
            parked = row["status"] == "parked"
            fleet_tick_hooks.run(lambda: [pdcw.desk("inbox", "INBOX", status=row["status"], idleParked=parked,
                                                    lastActive=row["lastActive"])], out.append)
            if any(ln.startswith("WAKE INBOX (") for ln in out):
                wakes += 1
                row = dict(row, status="live", pane="%1", idleParked=False, lastActive=now + 120)
        self.assertGreaterEqual(marks, 4, "INBOX marked park %d times in 2h" % marks)
        self.assertGreaterEqual(parked_ticks, 4)
        self.assertGreaterEqual(wakes, 5, "INBOX woken %d times in 2h" % wakes)
        print("\n#789 sim: %d marks, %d wakes, parked %d of 25 ticks" % (marks, wakes, parked_ticks), file=sys.stderr)

    def inbox_after_wake(self, read):
        """INBOX's mesh inbox after one cron wake 11 min ago: the WAKE line, read (cursor past it) or not."""
        d = os.path.join(self.state, "inbox")
        os.makedirs(d, exist_ok=True)
        at = NOW - 660
        with open(os.path.join(d, "INBOX.jsonl"), "w") as f:
            f.write(json.dumps({"id": "w1", "at": iso(at),
                                "from": "ROUTE", "to": "INBOX",
                                "text": "WAKE (kit default wake cron:15m): run your standing duties"}) + "\n")
        with open(os.path.join(d, "INBOX.cursor"), "w") as f:
            f.write("1" if read else "0")
        self.write_wake({"INBOX": iso(at)})
        return {"role": "inbox", "cli": "claude", "status": "live", "pane": "%1", "session_id": "sid-cmip",
                "lastActive": NOW - 600 - 30, "at": "2027-01-15T06:00:00Z"}

    def test_read_wake_line_parks_at_10m(self):
        """A live INBOX reads its WAKE line on the wake's turn (peer_inbox moves the cursor), so the unread guard
        does not hold it: idle 10.5 min after that turn, it is marked park."""
        row = self.inbox_after_wake(read=True)
        self.assertEqual(json.loads(self.lifecycle({"INBOX": row}, "facts")), {"INBOX": "park"})

    def test_control_unread_wake_line_blocks_the_mark(self):
        row = self.inbox_after_wake(read=False)
        self.assertEqual(json.loads(self.lifecycle({"INBOX": row}, "facts")), {"INBOX": "-"})


if __name__ == "__main__":
    unittest.main()
