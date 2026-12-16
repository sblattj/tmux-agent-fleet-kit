#!/usr/bin/env python3
"""Issue #862: account_rollover. When the Claude account the fleet runs on reaches account_rollover_at (default 98) percent
of its limit, the fleet moves to the next vaulted account with headroom: drain, swap by name through macsub, then
every lane and desk in order (idle workers, busy workers at their next idle point, desks, ROUTE, DECIDE last).

No tmux, no network, no real macsub and no real home: macsub is a fake script (FLEET_MACSUB) that reads and writes a
usage file in its own temp dir and logs every call, lane facts are made up, and account-dialog's handle() is mocked."""
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))

NOW = 1_800_000_000
DAY = 86400

FAKE = textwrap.dedent(r'''
    #!/usr/bin/env python3
    import json, os, sys
    d = os.environ["FAKE_MACSUB_DIR"]
    with open(os.path.join(d, "calls.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\n")
    with open(os.path.join(d, "usage.json")) as f:
        u = json.load(f)
    a = sys.argv[1:]
    if a[:2] == ["usage", "--json"]:
        print(json.dumps(u)); sys.exit(0)
    if a[:2] == ["watch", "status"]:
        print("watch: " + ("on" if os.path.exists(os.path.join(d, "watch-on")) else "off")); sys.exit(0)
    if a[:1] == ["refresh"]:
        sys.exit(1 if os.path.exists(os.path.join(d, "refresh-fails")) else 0)
    if a[:1] == ["swap"]:
        if os.path.exists(os.path.join(d, "swap-fails")):
            sys.exit(1)
        for x in u["accounts"]:
            x["active"] = x["name"] == a[1]
        with open(os.path.join(d, "usage.json"), "w") as f:
            json.dump(u, f)
        sys.exit(0)
    sys.exit(2)
''').lstrip()


def account(name, weekly, active, fetched=NOW - 60, resets=NOW + 3 * DAY, session=None):
    u = {"fetchedAt": fetched * 1000, "weekly": {"pct": weekly, "resetsAt": resets * 1000}}
    if session is not None:
        u["session"] = {"pct": session, "resetsAt": (NOW + 3600) * 1000}
    return {"name": name, "email": "%s@example.com" % name, "usage": u, "active": active}


def fact(name, role="worker", turn=False, cli="claude", status="live", alive=True):
    return {"name": name, "role": role, "cli": cli, "status": status, "paneAlive": alive, "turnOpen": turn,
            "session_id": "00000000-0000-4000-8000-%012d" % abs(hash(name) % 10**12)}


class Box(unittest.TestCase):
    """A temp FLEET_STATE, roles.toml and fake macsub per test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rollover-test.")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.state)
        self.mac = os.path.join(self.tmp, "macsub")
        os.makedirs(self.mac)
        exe = os.path.join(self.tmp, "fake-macsub")
        with open(exe, "w") as f:
            f.write(FAKE)
        os.chmod(exe, os.stat(exe).st_mode | stat.S_IXUSR)
        self.roles = os.path.join(self.tmp, "roles.toml")
        self.env = mock.patch.dict(os.environ, {
            "FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_MACSUB": exe,
            "FAKE_MACSUB_DIR": self.mac, "MACSUB_HOME": self.mac, "FLEET_NOW": str(NOW),
            "FLEET_TICK_HOOKS_SEND": os.path.join(self.tmp, "send"), "FLEET_ROLLOVER_FLEET": os.path.join(self.tmp, "fleet"),
            "HOME": self.tmp, "FLEET_CONFIG_DIR": os.path.join(self.tmp, "config")})
        self.env.start()
        for name in ("send", "fleet"):  # every message and fleet call is a line in a log, never a real send
            p = os.path.join(self.tmp, name)
            with open(p, "w") as f:
                f.write('#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\n' % os.path.join(self.tmp, name + ".log"))
            os.chmod(p, 0o755)
        self.usage([account("alpha", 98, True), account("beta", 10, False)])
        self.setting('account_rollover = "on"\naccount_dialog = "copy"\n')

    def tearDown(self):
        self.env.stop()
        subprocess.run(["rm", "-rf", "--", self.tmp])

    def usage(self, accounts, best=None):
        with open(os.path.join(self.mac, "usage.json"), "w") as f:
            json.dump({"best": best or accounts[0]["name"], "accounts": accounts}, f)

    def setting(self, text):
        with open(self.roles, "w") as f:
            f.write(text)

    def calls(self):
        try:
            with open(os.path.join(self.mac, "calls.log")) as f:
                return f.read().splitlines()
        except OSError:
            return []

    def log(self, name):
        try:
            with open(os.path.join(self.tmp, name + ".log")) as f:
                return f.read()
        except OSError:
            return ""

    def hooks(self, facts):
        import fleet_tick_hooks
        out = []
        fleet_tick_hooks.run(lambda: facts, out.append, tell_route=True)
        return out


class TodayAt98(Box):
    """The red case: the active account at 98%, another at 10%, every lane idle. The tick hooks must start the
    rollover and swap to the account with headroom; before #862 nothing reads the share and nothing swaps."""

    def test_tick_hooks_swap_to_the_account_with_headroom(self):
        facts = [fact("ROUTE", "route"), fact("DECIDE", "decide"), fact("w1")]
        with mock.patch("fleet_account_dialog.handle", return_value="none"):
            self.hooks(facts)
        self.assertIn("swap beta", self.calls(), "the fleet should move to beta at 98%%; macsub calls: %s" % self.calls())


if __name__ == "__main__":
    unittest.main()
