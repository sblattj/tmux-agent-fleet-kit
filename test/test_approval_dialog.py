#!/usr/bin/env python3
"""Issue #370: lanes stall on Claude's Yes/No approval dialog ("can't be sure it read this command the way the shell
will"), even in bypass mode, when a settings scope turns the skip-permissions waiver off.

  (A) approval_dialog matches both captured screens (with and without the two-minute countdown), on structure;
      a transcript that quotes the dialog above an input box, the reason text alone, and other dialogs don't match.
  (B) fleet tick (approval-tick) on a private tmux server: a WARN line per stuck lane; ROUTE hears once per episode,
      only after the dialog has been up FLEET_APPROVAL_DIALOG_MIN (no countdown) or 180 s (countdown); the episode
      ends when the dialog is gone. Tick never sends a key.
  (C) fleet approval-decline sends Escape only (never Enter, which would pick the selected Yes), and skips a pane
      with no dialog.
  (E) fleet tick --hooks-only (#787) alerts ROUTE too, sharing the episode with fleet tick: one line per episode.
  (D) the launcher warns when a scope the lane loads breaks the waiver, drops CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT,
      and denies EnterPlanMode; fleet_role_guard.py waiver lists the breakers per scope.
Own mktemp FLEET_STATE, Claude home and tmux socket; every wait is a bounded poll."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import guard_own_tmux, kill_own_tmux, reap_dead_owners  # noqa: E402

MESH = os.path.join(ROOT, "lib", "fleet_mesh.py")
GUARD = os.path.join(ROOT, "lib", "fleet_role_guard.py")
FLEET = os.path.join(ROOT, "bin", "fleet")
FIX = os.path.join(HERE, "fixtures", "claude")
spec = importlib.util.spec_from_file_location("fleet_mesh_apd", MESH)
mesh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mesh)


def _load(mod):
    sp = importlib.util.spec_from_file_location("apd_" + mod, os.path.join(HERE, mod + ".py"))
    m = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(m)
    return m


def fixture(name):
    with open(os.path.join(FIX, "approval-dialog-%s.ansi" % name)) as f:
        return f.read()


def until(fn, secs=10.0, step=0.1):
    end = time.time() + secs
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


class Matcher(unittest.TestCase):
    def test_countdown_screen(self):
        d = mesh.approval_dialog(fixture("countdown"))
        self.assertIsNotNone(d)
        self.assertTrue(d["countdown"])
        self.assertIn("can't be sure it read this command", d["reason"])

    def test_no_countdown_screen(self):
        d = mesh.approval_dialog(fixture("no-countdown"))
        self.assertIsNotNone(d)
        self.assertFalse(d["countdown"])

    def test_footer_as_2_1_358_writes_it(self):
        """Issue #1071: `tab to amend \u00b7 esc to cancel`, lower case and the other way round. Captured in fullscreen."""
        d = mesh.approval_dialog(fixture("2.1.358"))
        self.assertEqual(d, {"reason": "Rule Bash(mkdir:*) from user settings says to ask. /permissions to update rules",
                             "countdown": False})

    def test_quoted_dialog_above_an_input_box_is_not_the_dialog(self):
        rows = fixture("no-countdown").rstrip("\n").split("\n") + ["", "─" * 40, "❯ ", "─" * 40]
        self.assertIsNone(mesh.approval_dialog("\n".join(rows)))

    def test_reason_text_alone_is_not_the_dialog(self):
        screen = ("⏺ Bash(rm -rf $(x))\n  ⎿  Error: Claude Code can't be sure it read this command the way "
                  "the shell will\n\n" + "─" * 40 + "\n❯ \n" + "─" * 40)
        self.assertIsNone(mesh.approval_dialog(screen))

    def test_other_dialogs_are_not_it(self):
        trust = ("Quick safety check: Is this a project you created or one you trust?\n❯ 1. Yes, I trust this "
                 "folder\n  2. No, exit\nEnter to confirm · Esc to cancel")
        self.assertIsNone(mesh.approval_dialog(trust))
        self.assertIsNone(mesh.approval_dialog("❯ \n"))

    def test_main_dialogs_and_this_one_do_not_cross_match(self):
        # the resume-size (#784) and account (#374) dialogs have their own matchers, and one of them presses keys:
        # neither may read as the approval dialog, and the approval dialog may read as neither
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        rs = _load("test_resume_size_dialog")
        ac = _load("test_account_dialog")
        others = [rs.draw(0), rs.draw(1, box=False), ac.main_screen(), ac.confirm_screen("Continue as new@example.com?")]
        for scr in others:
            self.assertIsNone(mesh.approval_dialog(scr), scr[:80])
        for name in ("countdown", "no-countdown"):
            scr = fixture(name)
            self.assertIsNone(mesh.resume_size_dialog_parse(scr), name)
            self.assertFalse(mesh.account_dialog(scr), name)
            self.assertNotIn(mesh.RESUME_DIALOG_WHY, mesh._install_dialog(scr.split("\n")) or "")

    def test_input_state_names_it(self):
        why = mesh._install_dialog(fixture("countdown").split("\n"))
        self.assertIn(mesh.APPROVAL_DIALOG_WHY, why or "")


# a stand-in pane: draws a fixture, then logs each key it reads; Escape clears to an input box (the dialog goes away)
PANE_PROG = r'''
import os, sys, termios, tty
fix, keylog = sys.argv[1], sys.argv[2]
sys.stdout.write(open(fix).read()); sys.stdout.flush()
fd = sys.stdin.fileno(); old = termios.tcgetattr(fd); tty.setraw(fd)
try:
    while True:
        k = os.read(fd, 1)
        with open(keylog, "ab") as f:
            f.write(k)
        if k == b"\x1b":
            sys.stdout.write("\x1b[2J\x1b[H" + "─" * 40 + "\r\n❯ \r\n" + "─" * 40 + "\r\n")
            sys.stdout.flush()
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
'''


class Live(unittest.TestCase):
    def setUp(self):
        reap_dead_owners(os.path.join(tempfile.gettempdir(), "apd.*"), "apd")  # #913
        self.t = tempfile.mkdtemp(prefix="apd.")
        self.addCleanup(shutil.rmtree, self.t, True)
        self.sock = "apd-%d" % os.getpid()
        guard_own_tmux(self.sock, None, [self.t])  # #913
        self.addCleanup(kill_own_tmux, self.sock)
        self.state = os.path.join(self.t, "state")
        os.makedirs(self.state)
        self.prog = os.path.join(self.t, "pane.py")
        with open(self.prog, "w") as f:
            f.write(PANE_PROG)
        self.env = {"FLEET_STATE": self.state, "FLEET_CLAUDE_HOME": os.path.join(self.t, "claude"),
                    "FLEET_TMUX_SOCKET": self.sock, "FLEET_WAKE_SPAWN": "0", "FLEET_WAKE_QUIET": "0",
                    "FLEET_APPROVAL_DIALOG_MIN": "30"}
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.addCleanup(self.restore)
        subprocess.run(["tmux", "-L", self.sock, "new-session", "-d", "-s", "apd", "-x", "200", "-y", "50",
                        "sleep 100000"], check=True)
        self.roster = {}

    def restore(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def lane(self, name, fix):
        keylog = os.path.join(self.t, "%s.keys" % name)
        pane = subprocess.run(["tmux", "-L", self.sock, "new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "apd",
                               "%s %s %s %s" % (sys.executable, self.prog, os.path.join(FIX, "approval-dialog-%s.ansi"
                                                                                       % fix), keylog)],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.roster[name] = {"status": "live", "pane": pane, "cli": "claude", "role": "worker"}
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(self.roster, f)
        self.assertTrue(until(lambda: mesh.approval_dialog((mesh._read_screen(pane) or [""])[0])),
                        "the stand-in pane never drew the dialog")
        return pane, keylog

    def route_lines(self):
        p = os.path.join(self.state, "inbox", "ROUTE.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(ln)["text"] for ln in f if "APPROVAL-DIALOG" in ln]

    def keys(self, keylog):
        try:
            with open(keylog, "rb") as f:
                return f.read()
        except OSError:
            return b""

    def test_tick_reports_once_per_episode_and_never_types(self):
        pane, keylog = self.lane("stuckA", "no-countdown")
        now = time.time()
        lines = mesh.approval_tick_lines(now)
        self.assertEqual(len(lines), 1)
        self.assertIn("WARN approval dialog stuckA (pane %s" % pane, lines[0])
        self.assertIn("NO countdown", lines[0])
        self.assertEqual(self.route_lines(), [], "ROUTE told before the dialog had been up FLEET_APPROVAL_DIALOG_MIN")
        mesh.approval_tick_lines(now + 31)
        self.assertEqual(len(self.route_lines()), 1)
        self.assertIn("fleet approval-decline stuckA", self.route_lines()[0])
        mesh.approval_tick_lines(now + 90)
        self.assertEqual(len(self.route_lines()), 1, "a second APPROVAL-DIALOG line in the same episode")
        self.assertEqual(self.keys(keylog), b"", "tick sent a key to the pane")

    def test_countdown_dialog_is_reported_only_past_its_two_minutes(self):
        self.lane("stuckB", "countdown")
        now = time.time()
        self.assertIn("auto-blocks within 2 min", mesh.approval_tick_lines(now)[0])
        mesh.approval_tick_lines(now + 31)
        self.assertEqual(self.route_lines(), [])
        mesh.approval_tick_lines(now + 181)
        self.assertEqual(len(self.route_lines()), 1)

    def inbox(self, name):
        p = os.path.join(self.state, "inbox", "%s.jsonl" % name)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(ln)["text"] for ln in f]

    def test_decline_sends_escape_first_ends_the_episode_and_nudges(self):
        pane, keylog = self.lane("stuckC", "no-countdown")
        mesh.approval_tick_lines(time.time())
        self.assertTrue(os.path.exists(mesh._approval_path("stuckC")))
        code, text = mesh.approval_decline("stuckC", settle=10)
        self.assertEqual(code, 0, text)
        self.assertEqual(self.keys(keylog)[:1], b"\x1b", "the first key was not Escape")
        self.assertNotIn(b"\r", self.keys(keylog)[:1], "Enter reached the dialog (it would pick Yes)")
        self.assertEqual(mesh.approval_tick_lines(time.time()), [])
        self.assertFalse(os.path.exists(mesh._approval_path("stuckC")))
        nudges = [t for t in self.inbox("stuckC") if t.startswith("APPROVAL-DECLINED")]
        self.assertEqual(len(nudges), 1, "the lane was not nudged to go on after the interrupt")
        self.assertIn("can't be sure it read this command", nudges[0])
        before = self.keys(keylog)
        code, text = mesh.approval_decline("stuckC", settle=1)
        self.assertEqual(code, 1)
        self.assertTrue(text.startswith("SKIP"), text)
        self.assertEqual(self.keys(keylog), before, "a decline with no dialog on screen still sent a key")
        self.assertEqual(len([t for t in self.inbox("stuckC") if t.startswith("APPROVAL-DECLINED")]), 1)

    def test_fleet_tick_and_decline_end_to_end(self):
        pane, keylog = self.lane("stuckE", "no-countdown")
        env = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "TMUX", "TMUX_PANE")}
        no_host_tick(env, self.t)
        p = subprocess.run(["bash", FLEET, "tick"], capture_output=True, text=True, env=env, timeout=120)
        self.assertIn("WARN approval dialog stuckE (pane %s" % pane, p.stdout, p.stdout[-800:] + p.stderr[-800:])
        self.assertEqual(self.keys(keylog), b"", "fleet tick sent a key to the pane")
        p = subprocess.run(["bash", FLEET, "approval-decline", "stuckE"], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("OK declined", p.stdout)
        self.assertEqual(self.keys(keylog)[:1], b"\x1b")

    def test_hooks_only_job_alerts_route_once_and_shares_the_episode_with_tick(self):
        # #787: the schedule's tick-hooks job runs with nobody ticking; the alert must not wait on a ROUTE tick, and
        # tick plus the job must not tell ROUTE twice for one episode
        pane, keylog = self.lane("stuckH", "no-countdown")
        env = {k: v for k, v in os.environ.items() if k not in ("FLEET_ROLE", "TMUX", "TMUX_PANE")}
        no_host_tick(env, self.t)
        env["FLEET_APPROVAL_DIALOG_MIN"] = "0"
        p = subprocess.run(["bash", FLEET, "tick", "--hooks-only"], capture_output=True, text=True, env=env, timeout=120)
        self.assertIn("WARN approval dialog stuckH (pane %s" % pane, p.stdout, p.stdout[-800:] + p.stderr[-800:])
        self.assertEqual(len(self.route_lines()), 1, "the hooks-only job did not tell ROUTE")
        subprocess.run(["bash", FLEET, "tick"], capture_output=True, text=True, env=env, timeout=120)
        subprocess.run(["bash", FLEET, "tick", "--hooks-only"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(len(self.route_lines()), 1, "a second APPROVAL-DIALOG line for one episode")
        self.assertEqual(self.keys(keylog), b"", "a tick sent a key to the pane")

    def test_fleet_verb_is_route_only(self):
        self.lane("stuckD", "no-countdown")
        p = subprocess.run(["bash", FLEET, "approval-decline", "stuckD"], capture_output=True, text=True,
                           env=dict(os.environ, FLEET_ROLE="worker"), timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("can't approval-decline", p.stdout + p.stderr)


class Launch(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="apl.")
        self.addCleanup(shutil.rmtree, self.t, True)
        self.repo = os.path.join(self.t, "repo")
        os.makedirs(os.path.join(self.repo, ".claude"))
        os.makedirs(os.path.join(self.repo, "sub"))
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.home = os.path.join(self.t, "claude-home")
        os.makedirs(self.home)
        with open(os.path.join(self.t, "prompt.txt"), "w") as f:
            f.write("hi\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        self.env.update({"FLEET_STATE": os.path.join(self.t, "state"), "FLEET_CLAUDE_HOME": self.home,
                         "FLEET_CLAUDE_MANAGED_SETTINGS": os.path.join(self.t, "none.json"),
                         "FLEET_TMUX_SOCKET": "apl-%d" % os.getpid(), "FLEET_NO_DESKS": "1",
                         "FLEET_CONFIG_DIR": os.path.join(self.t, "config"),
                         "FLEET_CLAUDE_BIN": os.path.join(HERE, "stubs", "claude"),
                         "CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT": "1"})

    def settings(self, path, obj):
        with open(path, "w") as f:
            json.dump(obj, f)

    def dry(self, d):
        return subprocess.run(["bash", FLEET, "launch", "--dry-run", "--cli", "claude", "--dir", d, "apl1", "prompt",
                               os.path.join(self.t, "prompt.txt")], capture_output=True, text=True, env=self.env,
                              timeout=60)

    def test_waiver_breaker_in_the_repo_warns(self):
        self.settings(os.path.join(self.repo, ".claude", "settings.json"),
                      {"permissions": {"deny": ["Read(./.env)", "AskUserQuestion"]}})
        p = self.dry(os.path.join(self.repo, "sub"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("warn: apl1 can stop on an approval dialog", p.stderr)
        self.assertIn("permissions.deny Read(./.env)", p.stderr)
        self.assertNotIn("AskUserQuestion", p.stderr.split("waiver is off")[1])

    def test_user_scope_breaker_warns_too(self):
        self.settings(os.path.join(self.home, "settings.json"), {"hooks": {"PermissionRequest": [{"hooks": []}]}})
        p = self.dry(self.repo)
        self.assertIn("hooks.PermissionRequest", p.stderr)

    def test_control_no_breaker_no_warning(self):
        self.settings(os.path.join(self.repo, ".claude", "settings.json"), {"permissions": {"deny": ["WebFetch"]}})
        p = self.dry(self.repo)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("approval dialog", p.stderr)

    def test_lane_drops_the_no_timeout_var_and_denies_plan_mode(self):
        p = self.dry(self.repo)
        unset = [ln for ln in p.stdout.splitlines() if ln.startswith("unset ")]
        self.assertTrue(unset and "CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT" in unset[0].split(), p.stdout[:400])
        self.assertIn("--disallowed-tools=AskUserQuestion,EnterPlanMode", p.stdout)

    def test_doctor_reads_the_same_user_scopes(self):
        sys.path.insert(0, os.path.join(ROOT, "lib"))
        import fleet_doctor
        import fleet_role_guard
        cfg = os.path.join(self.t, "cfg")
        with unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": cfg,
                                                   "FLEET_CLAUDE_MANAGED_SETTINGS": os.path.join(self.t, "m.json")}):
            os.environ.pop("FLEET_CLAUDE_HOME", None)  # restored by patch.dict
            self.assertEqual(fleet_doctor.claude_settings_paths(), fleet_role_guard.user_scopes(cfg))
            self.assertEqual(fleet_role_guard.scopes(self.repo)[:3], fleet_role_guard.user_scopes(cfg))

    def test_guard_waiver_verb_lists_each_scope(self):
        self.settings(os.path.join(self.repo, ".claude", "settings.local.json"), {"permissions": {"ask": ["Bash(rm:*)"]}})
        self.settings(os.path.join(self.home, "settings.json"),
                      {"permissions": {"blockReadsOutsideWorkingDirectories": True}})
        p = subprocess.run([sys.executable, GUARD, "waiver", os.path.join(self.repo, "sub")], capture_output=True,
                           text=True, env=self.env, timeout=30)
        self.assertEqual(p.returncode, 1)
        self.assertIn("settings.local.json: permissions.ask Bash(rm:*)", p.stdout)
        self.assertIn("settings.json: permissions.blockReadsOutsideWorkingDirectories", p.stdout)
        os.remove(os.path.join(self.repo, ".claude", "settings.local.json"))
        os.remove(os.path.join(self.home, "settings.json"))
        p = subprocess.run([sys.executable, GUARD, "waiver", self.repo], capture_output=True, text=True, env=self.env,
                           timeout=30)
        self.assertEqual((p.returncode, p.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
