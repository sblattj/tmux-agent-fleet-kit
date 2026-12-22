#!/usr/bin/env python3
"""Issue #1053: fleet login-start on|off|status. A scratch folder stands in for ~/Library/LaunchAgents and nothing here
talks to launchd. Run: python3 test/test_login_start.py"""
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FLEET = os.path.join(ROOT, "bin", "fleet")
NAME = "com.tmux-agent-fleet-kit.login-start.plist"


class LoginStart(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="loginstart.")
        self.addCleanup(shutil.rmtree, self.t)
        self.agents = os.path.join(self.t, "LaunchAgents")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_") and k not in ("TMUX", "TMUX_PANE")}
        self.env.update(HOME=self.t, FLEET_STATE=os.path.join(self.t, "state"), FLEET_LAUNCH_AGENTS_DIR=self.agents,
                        FLEET_LOGIN_START_SYSTEM="Darwin", FLEET_CONFIG_DIR=os.path.join(self.t, "config"))
        # a launchctl that must never run
        self.bin = os.path.join(self.t, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "launchctl"), "w") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s/launchctl.calls"\n' % self.t)
        os.chmod(os.path.join(self.bin, "launchctl"), 0o755)
        self.env["PATH"] = self.bin + os.pathsep + self.env["PATH"]

    def fleet(self, *args, **env):
        p = subprocess.run([FLEET, "login-start"] + list(args), env=dict(self.env, **env), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=120)
        return p.returncode, p.stdout

    def plist(self):
        with open(os.path.join(self.agents, NAME), "rb") as f:
            return plistlib.load(f)

    def test_off_is_the_default_and_status_writes_nothing(self):
        rc, out = self.fleet("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("login-start: off", out)
        self.assertFalse(os.path.exists(self.agents))

    def test_on_writes_one_entry_and_starts_nothing(self):
        rc, out = self.fleet("on", FLEET_TMUX_SOCKET="mine", FLEET_NAME="", PATH=self.env["PATH"] + ":/var/folders/x/fnm_multishells/1/bin:relative")
        self.assertEqual(rc, 0, out)
        d = self.plist()
        self.assertEqual(os.listdir(self.agents), [NAME])
        self.assertEqual(d["ProgramArguments"][-3:], ["start", "--at-sign-in", "--once"])
        self.assertTrue(os.path.isfile(d["ProgramArguments"][1]))
        self.assertIs(d["RunAtLoad"], True)
        self.assertIs(d["AbandonProcessGroup"], True)
        self.assertNotIn("KeepAlive", d)
        env = d["EnvironmentVariables"]
        self.assertEqual(env["FLEET_STATE"], self.env["FLEET_STATE"])
        self.assertEqual(env["FLEET_TMUX_SOCKET"], "mine")
        self.assertFalse({"FLEET_NAME", "FLEET_ROLE", "TMUX"} & set(env))
        self.assertNotIn("fnm_multishells", env["PATH"])
        self.assertNotIn("relative", env["PATH"].split(":"))
        self.assertIn("/usr/bin", env["PATH"].split(":"))
        self.assertFalse(os.path.exists(os.path.join(self.t, "launchctl.calls")), "it talked to launchd")
        self.assertIn("login-start: on", self.fleet("status")[1])

    def test_on_and_off_twice(self):
        self.assertEqual(self.fleet("on")[0], 0)
        first = self.plist()
        self.assertEqual(self.fleet("on")[0], 0)
        self.assertEqual(self.plist(), first)
        self.assertEqual(self.fleet("off")[0], 0)
        self.assertEqual(os.listdir(self.agents), [])
        rc, out = self.fleet("off")
        self.assertEqual((rc, "off already" in out), (0, True), out)

    def test_status_names_an_entry_that_cannot_work(self):
        self.fleet("on")
        d = self.plist()
        d["ProgramArguments"][1] = os.path.join(self.t, "gone", "fleet")
        with open(os.path.join(self.agents, NAME), "wb") as f:
            plistlib.dump(d, f)
        self.assertIn("can't work", self.fleet("status")[1])
        with open(os.path.join(self.agents, NAME), "w") as f:
            f.write("<plist")
        rc, out = self.fleet("status")
        self.assertEqual((rc, "can't be read" in out), (0, True), out)
        self.assertEqual(self.fleet("on")[0], 0)
        self.assertNotIn("can't", self.fleet("status")[1])

    def test_only_route_and_the_human_switch_it(self):
        for role in ("worker", "decide", "auth", "outbox", "inbox"):
            for what in ("on", "off"):
                rc, out = self.fleet(what, FLEET_ROLE=role)
                self.assertEqual(rc, 1, (role, what, out))
            self.assertEqual(self.fleet("status", FLEET_ROLE=role)[0], 0)
        self.assertFalse(os.path.exists(self.agents))
        self.assertEqual(self.fleet("on", FLEET_ROLE="route")[0], 0)

    def test_other_systems_say_what_to_use(self):
        rc, out = self.fleet("on", FLEET_LOGIN_START_SYSTEM="Linux")
        self.assertEqual(rc, 1)
        self.assertIn("Windows", out)
        self.assertIn("fleet start --at-sign-in", out)
        self.assertEqual(self.fleet("status", FLEET_LOGIN_START_SYSTEM="Linux")[0], 0)
        self.assertFalse(os.path.exists(self.agents))


if __name__ == "__main__":
    unittest.main(verbosity=2)
