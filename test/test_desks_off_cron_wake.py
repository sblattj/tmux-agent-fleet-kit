"""Issue #279 (gap 3 of #268): `fleet tick`'s cron wake (lib/fleet_tick_hooks.py _cron_wakes) skips a desk that
`fleet desks off` turned off, even when its pane is still live; so does the expiry wake for a live AUTH. Control: the
same lane with no off record is woken. Own temp FLEET_STATE and roles.toml; the mesh send and the renew check are
fake scripts, so nothing reaches a live fleet. Run: python3 -m unittest test/test_desks_off_cron_wake.py
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

NOW = 1800000000


def lane(role, name, idle=7200):
    return {"name": name, "role": role, "cli": "claude", "status": "live", "paneAlive": True,
            "lastActive": NOW - idle, "session_id": "sid-g3-" + name}


class OffDeskWakes(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="dogap3-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        os.makedirs(os.path.join(self.state, "logs"))
        self.roles = os.path.join(self.td, "roles.toml")
        self.sendlog = os.path.join(self.td, "send.log")
        self.renew_n = os.path.join(self.td, "renew.n")
        self.renew_out = os.path.join(self.td, "renew.out")
        send = self._script("send", 'printf "%s|%s\\n" "$1" "$2" >> ' + self.sendlog + "\n")
        renew = self._script("renew", "echo x >> " + self.renew_n + "\ncat " + self.renew_out + " 2>/dev/null\n")
        env = {"FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_NOW": str(NOW),
               "FLEET_TICK_HOOKS_SEND": send, "FLEET_TICK_HOOKS_RENEW": renew}
        for k, v in env.items():
            self.addCleanup(self._restore, k, os.environ.get(k))
            os.environ[k] = v
        self.addCleanup(self._restore, "FLEET_NAME", os.environ.get("FLEET_NAME"))
        os.environ.pop("FLEET_NAME", None)
        import fleet_tick_hooks
        self.hooks = fleet_tick_hooks

    def _restore(self, k, old):
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old

    def _script(self, name, body):
        p = os.path.join(self.td, name + ".sh")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)
        return p

    def _off(self, *desks):
        with open(os.path.join(self.state, "desks-off.json"), "w") as f:
            json.dump({d: {"since": "2027-01-15T07:00:00Z", "by": "ROUTE", "why": None} for d in desks}, f)

    def _sent_to(self):
        try:
            with open(self.sendlog) as f:
                return [ln.split("|")[1] for ln in f.read().splitlines()]
        except OSError:
            return []

    def _run(self, lanes):
        out = []
        self.hooks.run(lambda: lanes, out.append)
        return out

    def test_control_live_desk_without_off_record_is_woken(self):
        with open(self.roles, "w") as f:
            f.write('[wake]\nlearn = "cron:30m"\n')
        out = self._run([lane("learn", "LEARN")])
        self.assertEqual(out, ["WAKE LEARN (cron:30m, idle 2h)"])
        self.assertEqual(self._sent_to(), ["LEARN"])

    def test_off_desk_with_live_pane_gets_no_cron_wake(self):
        with open(self.roles, "w") as f:
            f.write('[wake]\nlearn = "cron:30m"\nbrowse = "cron:30m"\n')
        self._off("LEARN")
        out = self._run([lane("learn", "LEARN"), lane("browse", "BROWSE")])
        self.assertEqual(out, ["WAKE BROWSE (cron:30m, idle 2h)"])  # the on desk still wakes in the same tick
        self.assertEqual(self._sent_to(), ["BROWSE"])
        self.assertNotIn("LEARN", json.load(open(os.path.join(self.state, "wake.json"))))

    def test_off_desk_name_case_does_not_matter(self):
        with open(self.roles, "w") as f:
            f.write('[wake]\nwatch = "cron:30m"\n')
        self._off("WATCH")
        self.assertEqual(self._run([lane("watch", "watch")]), [])
        self.assertEqual(self._sent_to(), [])

    def test_off_live_auth_gets_no_expiry_check(self):
        with open(self.roles, "w") as f:
            f.write('[wake]\nauth = "expiry"\n')
        with open(self.renew_out, "w") as f:
            f.write(json.dumps({"event": "expiring", "ref": "x", "kind": "token"}) + "\n")
        self._off("AUTH")
        self._run([lane("auth", "AUTH")])
        self.assertFalse(os.path.exists(self.renew_n), "renew check ran for an off AUTH")
        self.assertEqual(self._sent_to(), [])


    def test_a_damaged_file_wakes_only_route_and_decide(self):
        """Part of #505: with desks-off.json cut short, nested too deep, not an object or a directory, any desk but ROUTE
        and DECIDE may be off, so none of them is woken; a deep file doesn't crash the tick."""
        with open(self.roles, "w") as f:
            f.write('[wake]\nlearn = "cron:30m"\nroute = "cron:30m"\nauth = "expiry"\n')
        with open(self.renew_out, "w") as f:
            f.write(json.dumps({"event": "expiring", "ref": "x", "kind": "token"}) + "\n")
        path = os.path.join(self.state, "desks-off.json")
        for name, text in (("cut", '{"LEARN": '), ("deep", "[" * 100000 + "]" * 100000), ("list", "[]"), ("dir", None)):
            with self.subTest(damage=name):
                if os.path.isfile(path):
                    os.remove(path)
                if text is None:
                    os.mkdir(path)
                else:
                    with open(path, "w") as f:
                        f.write(text)
                for p in (self.sendlog, os.path.join(self.state, "wake.json"), self.renew_n):
                    if os.path.exists(p):
                        os.remove(p)
                out = self._run([lane("learn", "LEARN"), lane("route", "ROUTE"), lane("auth", "AUTH")])
                self.assertEqual(out, ["WAKE ROUTE (cron:30m, idle 2h)"])
                self.assertEqual(self._sent_to(), ["ROUTE"])
                self.assertFalse(os.path.exists(self.renew_n), "renew check ran for an AUTH that may be off")
                if text is None:
                    os.rmdir(path)


if __name__ == "__main__":
    unittest.main()
