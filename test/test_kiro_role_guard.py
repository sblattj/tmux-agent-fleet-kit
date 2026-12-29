# own-tmux: no tmux server; tmux commands only appear as text handed to the guard
"""Kiro role agents run the shared role guard (lib/fleet_role_guard.py) as a PreToolUse hook (issue #436).

Every case runs the hook command out of a role file the installer wrote, through sh with Kiro's JSON on stdin, and
reads the answer the way Kiro does: exit 0 with a deny decision or exit 2 stops the tool, anything else lets it run.
The JSON shape was captured from kiro-cli 3.10.2 and 3.14.0 (tmux-style chat and ACP).

- roles: each role with a guard file refuses its denied command run directly, after `cd x &&` and through `sh -c`, and
  still runs everyday commands. The verdicts are the ones Claude's entry point gives.
- a guard that can't decide (bad input, no guard file, a crash, no python3, a hang) refuses.
- installer: one hook per guarded role, none for probe, a role's own hooks kept, idempotent, any kit path.
- lane home: a lane's own KIRO_HOME carries the guard as a hook of the home, which Kiro runs in every session there.
- fleet doctor names an installed role file with no block or an old one, an open lane whose home has no guard, and a
  Kiro too old to read the hooks of a home.
Run: python3 -m unittest test/test_kiro_role_guard.py
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, str(ROOT / "lib"))
import fleet_doctor  # noqa: E402
import fleet_kiro_compact  # noqa: E402
import fleet_role_guard as guard  # noqa: E402

ROLES = sorted(p.name[:-len(".kiro.json")] for p in (ROOT / "roles").glob("*.kiro.json"))
GUARDED = [r for r in ROLES if r != "probe"]
# one command each role denies on Claude today
DENIED = dict.fromkeys(GUARDED, "fleet park made-up-lane")
DENIED["route"] = "git push origin main"
EVERYDAY = ("echo hello", "git status", "ls -la /tmp", "sh -c 'echo hello'", "cd /tmp && ls", "fleet ls")


def forms(command):
    return {"direct": command, "compound": "cd /tmp && " + command, "sh -c": "sh -c '%s'" % command}


def install(agents, repo=ROOT, roles=None):
    """fc_install_kiro_roles into a scratch agents dir, with a scratch HOME."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "KIRO_"))}
    env.update(HOME=str(agents.parent), FLEET_CONFIG_DIR=str(agents.parent / "cfg"),
               FLEET_STATE=str(agents.parent / "state"))
    if roles:
        env["FLEET_ROLES_DIR"] = str(roles)
    return subprocess.run(["bash", "-c", '. "$1/install/common.sh"; fc_install_kiro_roles "$2"', "x", str(repo),
                           str(agents)], env=env, capture_output=True, text=True, timeout=120)


def payload(command, tool="execute_bash"):
    return {"session_id": "sess_x", "hook_event_name": "PreToolUse", "cwd": "/tmp", "tool_name": tool,
            "tool_input": {"command": command, "description": "x", "cwd": None, "run_in_background": False,
                           "timeout": None}}


def run_hook(hook, stdin, env=None):
    """(stopped?, words Kiro shows) by Kiro's rules for a PreToolUse command hook."""
    r = subprocess.run(["/bin/sh", "-c", hook["action"]["command"]], capture_output=True, text=True, timeout=90,
                       input=stdin if isinstance(stdin, str) else json.dumps(stdin), env=env)
    if r.returncode == 2:
        return True, r.stderr
    if r.returncode == 0 and r.stdout.strip():
        out = json.loads(r.stdout)["hookSpecificOutput"]
        return out["permissionDecision"] == "deny", out.get("permissionDecisionReason", "")
    return False, r.stderr


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="kiro-role-guard-"))
        cls.agents = cls.tmp / "kiro/agents"
        r = install(cls.agents)
        if r.returncode:
            raise AssertionError(r.stderr)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def agent(self, role, agents=None):
        return json.loads(((agents or self.agents) / ("fleet-%s.json" % role)).read_text())

    def installed(self):
        return sorted(p.name[len("fleet-"):-len(".json")] for p in self.agents.glob("fleet-*.json")
                      if p.name != "fleet-probe.json")

    def hook(self, role):
        hooks = self.agent(role).get("hooks") or []
        self.assertEqual(len(hooks), 1, "%s: one guard hook in the installed role file" % role)
        return hooks[0]


class Roles(Base):
    def test_every_role_refuses_all_three_forms_and_runs_everyday_commands(self):
        self.assertIn("auth", GUARDED)
        self.assertEqual(sorted(p.name[:-len(".guard.json")] for p in (ROOT / "roles").glob("*.guard.json")), GUARDED)
        for role in GUARDED:
            # a retired desk's file is no longer installed (#653), but a box with an old role setup can still run it
            hook = self.hook(role) if role in self.installed() else guard.kiro_entry(role, str(ROOT))
            for form, command in forms(DENIED[role]).items():
                with self.subTest(role=role, form=form):
                    stopped, why = run_hook(hook, payload(command))
                    self.assertTrue(stopped, command)
                    self.assertIn("fleet role %s denies this" % role, why)
            for command in EVERYDAY:
                with self.subTest(role=role, everyday=command):
                    self.assertEqual(run_hook(hook, payload(command)), (False, ""))

    def test_same_verdicts_as_the_claude_hook(self):
        commands = ["tmux kill-server", "tmux -L own kill-server", "rm -rf $X/y", 'rm -rf "${X:?}/y"', "git commit -m x",
                    "bash -lc 'fleet stop x'", "fleet restore --help", "timeout 5 fleet launch x goal y"]
        for role in ("auth", "route", "worker"):
            for command in commands:
                r = subprocess.run([sys.executable, str(ROOT / "lib/fleet_role_guard.py"), "hook", role], text=True,
                                   input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}),
                                   capture_output=True, timeout=30)
                with self.subTest(role=role, command=command):
                    self.assertEqual(run_hook(self.hook(role), payload(command))[0], '"deny"' in r.stdout)

    def test_normalizes_control_characters_before_matching(self):
        hook = self.hook("auth")
        for c in ("\x03", "\x15", "\r", "\x1b", "\x7f", "\x85", "\x1b[200~", "\x1b[1;31m", "\x1bOA", "\x9b2K", "\x1b]0;title\x07"):
            for command in (c + "fleet park x", "cd /tmp && " + c + "fleet park x", "sh -c '" + c + "fleet park x'"):
                self.assertTrue(run_hook(hook, payload(command))[0], ascii(command))
        for command in ("printf '\x1b[1mok\x1b[0m'", "ls\t-l\r\nfleet ls\r\n"):
            self.assertFalse(run_hook(hook, payload(command))[0], ascii(command))

    def test_background_process_tool(self):
        hook = self.hook("auth")
        start = {"tool_name": "control_bash_process", "tool_input": {"action": "start", "command": "sh -c 'fleet park x'"}}
        self.assertTrue(run_hook(hook, start)[0])
        start["tool_input"]["command"] = "npm run dev"
        self.assertFalse(run_hook(hook, start)[0])
        for tool, given in (("control_bash_process", {"action": "stop", "terminalId": "1"}), ("list_processes", {}),
                            ("get_process_output", {"terminalId": "1", "lines": 5})):
            self.assertFalse(run_hook(hook, {"tool_name": tool, "tool_input": given})[0], tool)


class CannotDecide(Base):
    def test_input_it_cannot_read_is_refused(self):
        hook = self.hook("auth")
        for bad in ("", "not json", "[]", json.dumps({"tool_name": "execute_bash"}),
                    json.dumps({"tool_name": "execute_bash", "tool_input": {}}),
                    json.dumps({"tool_name": "execute_bash", "tool_input": {"command": ["fleet", "park"]}}),
                    json.dumps({"tool_name": "new_shell_tool", "tool_input": {"script": "fleet park x"}})):
            with self.subTest(stdin=bad):
                stopped, why = run_hook(hook, bad)
                self.assertTrue(stopped)
                self.assertIn("refused", why)

    def test_no_python_refuses(self):
        stopped, why = run_hook(self.hook("auth"), payload("echo hello"), env={"PATH": str(self.tmp)})
        self.assertTrue(stopped)
        self.assertIn("install/kiro.sh", why)

    def test_a_missing_or_broken_kit_refuses(self):
        kit = self.tmp / "kit"
        (kit / "lib").mkdir(parents=True)
        (kit / "roles").mkdir()
        for f in ("fleet_role_guard.py", "fleet_guard_heredoc.py", "fleet_guard_control.py", "fleet_state_guard.py"):
            shutil.copy(ROOT / "lib" / f, kit / "lib" / f)
        shutil.copy(ROOT / "roles/auth.guard.json", kit / "roles/auth.guard.json")
        hook = guard.kiro_entry("auth", str(kit))
        self.assertFalse(run_hook(hook, payload("echo hello"))[0])  # control: a whole kit lets it run
        (kit / "roles/auth.guard.json").write_text("{")
        self.assertTrue(run_hook(hook, payload("echo hello"))[0], "unreadable guard file")
        (kit / "roles/auth.guard.json").unlink()
        self.assertTrue(run_hook(hook, payload("echo hello"))[0], "no guard file")
        (kit / "lib/fleet_guard_heredoc.py").write_text("raise RuntimeError('boom')\n")
        self.assertTrue(run_hook(hook, payload("echo hello"))[0], "crash")
        shutil.rmtree(kit)
        self.assertTrue(run_hook(hook, payload("echo hello"))[0], "kit gone")

    def test_a_hang_is_refused_before_kiro_gives_up(self):
        self.assertLess(guard.KIRO_GIVE_UP, self.hook("auth")["timeout"])
        code = ("import sys; sys.path.insert(0, %r); import fleet_role_guard as g; g.KIRO_GIVE_UP = 1; "
                "sys.exit(g.kiro_hook('auth'))" % str(ROOT / "lib"))
        p = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.wait(30), 2)  # stdin stays open, so the read never ends
            self.assertIn("refused", p.stderr.read())
        finally:
            p.kill()
            p.wait()
            p.stdin.close()
            p.stderr.close()


class Installer(Base):
    def test_entry(self):
        for role in self.installed():
            hook = self.hook(role)
            self.assertEqual((hook["trigger"], hook["matcher"]), ("PreToolUse", "shell"), role)
            self.assertTrue(self.agent(role)["permissions"]["rules"], "native rules stay: " + role)
        self.assertNotIn("hooks", self.agent("probe"))
        for role in ("auth", "decide", "inbox", "outbox", "route", "worker"):
            self.assertIn(role, self.installed())

    def test_idempotent(self):
        before = {p.name: p.read_text() for p in self.agents.glob("fleet-*.json")}
        self.assertEqual(install(self.agents).returncode, 0)
        self.assertEqual({p.name: p.read_text() for p in self.agents.glob("fleet-*.json")}, before)

    def test_a_roles_own_hooks_are_kept_in_both_formats(self):
        old = {"preToolUse": [{"matcher": "read", "command": "true", "timeout_ms": 120000}]}
        new = [{"name": "mine", "trigger": "Stop", "action": {"type": "command", "command": "true"}}]
        for n, own in enumerate((old, new)):
            roles, agents = self.tmp / ("roles%d" % n), self.tmp / ("own%d/agents" % n)
            shutil.copytree(ROOT / "roles", roles)
            f = roles / "worker.kiro.json"
            f.write_text(json.dumps(dict(json.loads(f.read_text()), hooks=own)))
            r = install(agents, roles=roles)
            self.assertEqual(r.returncode, 0, r.stderr)
            hooks = self.agent("worker", agents)["hooks"]
            self.assertEqual([h["trigger"] for h in hooks], ["preToolUse" if n == 0 else "Stop", "PreToolUse"])
            self.assertEqual(hooks[0]["action"], {"type": "command", "command": "true"})
            self.assertEqual(hooks[0].get("timeout"), 120 if n == 0 else None)
            self.assertTrue(run_hook(hooks[1], payload("sh -c 'fleet park x'"))[0])

    def test_a_role_without_a_kit_guard_file_gets_no_hook(self):
        roles, agents = self.tmp / "roles-extra", self.tmp / "extra/agents"
        shutil.copytree(ROOT / "roles", roles)
        shutil.copy(roles / "worker.kiro.json", roles / "mine.kiro.json")
        shutil.copy(roles / "worker.md", roles / "mine.md")
        self.assertEqual(install(agents, roles=roles).returncode, 0)
        self.assertNotIn("hooks", self.agent("mine", agents))

    def test_kit_path_with_a_space_and_a_quote(self):
        kit = self.tmp / "o'my kit"
        kit.symlink_to(ROOT)
        agents = self.tmp / "quoted/agents"
        r = install(agents, repo=kit)
        self.assertEqual(r.returncode, 0, r.stderr)
        hook = self.agent("auth", agents)["hooks"][0]
        self.assertTrue(run_hook(hook, payload("sh -c 'fleet park x'"))[0])
        self.assertEqual(run_hook(hook, payload("echo hello")), (False, ""))


class LaneHome(Base):
    """A tmux lane's home is an overlay of the human's; an ACP lane's is built by install/kiro-lane-home.sh, which
    test_acp_kiro.sh covers."""

    def overlay(self, lane, source, role):
        with contextlib.redirect_stdout(io.StringIO()):
            fleet_kiro_compact.overlay(str(lane), str(source), role)
        return lane / "hooks"

    def test_every_role_gets_its_own_guard(self):
        source = self.tmp / "human"
        for role in GUARDED:
            hooks = self.overlay(self.tmp / "lane" / role, source, role)
            doc = json.loads((hooks / "fleet-role-guard.json").read_text())
            self.assertEqual(doc, {"version": "v1", "hooks": [guard.kiro_entry(role, str(ROOT))]})
            for form, command in forms(DENIED[role]).items():
                with self.subTest(role=role, form=form):
                    self.assertTrue(run_hook(doc["hooks"][0], payload(command))[0])
            self.assertEqual(run_hook(doc["hooks"][0], payload("echo hello")), (False, ""))

    def test_a_role_with_no_guard_file_gets_none_and_loses_an_old_one(self):
        lane, source = self.tmp / "lane-x", self.tmp / "human-x"
        hooks = self.overlay(lane, source, "worker")
        self.assertTrue((hooks / "fleet-role-guard.json").is_file())
        for role in ("probe", "made-up", ""):
            self.overlay(lane, source, "worker")
            self.overlay(lane, source, role)
            self.assertEqual(os.listdir(hooks), [], role)

    def test_the_humans_hooks_come_along_and_their_home_is_not_written(self):
        lane, source = self.tmp / "lane-h", self.tmp / "human-h"
        (source / "hooks").mkdir(parents=True)
        (source / "hooks/mine.json").write_text("{}")
        lane.mkdir()
        (lane / "hooks").symlink_to(source / "hooks")  # what a launch from before the guard left
        hooks = self.overlay(lane, source, "worker")
        self.assertFalse(hooks.is_symlink())
        self.assertEqual(sorted(os.listdir(hooks)), ["fleet-role-guard.json", "mine.json"])
        self.assertFalse((hooks / "mine.json").is_symlink())
        self.assertEqual(os.listdir(source / "hooks"), ["mine.json"])
        (source / "hooks/mine.json").unlink()
        self.overlay(lane, source, "worker")
        self.assertEqual(os.listdir(hooks), ["fleet-role-guard.json"])

    def test_a_read_only_hook_file_and_a_folder_of_scripts(self):
        lane, source = self.tmp / "lane-ro", self.tmp / "human-ro"
        (source / "hooks/scripts").mkdir(parents=True)
        (source / "hooks/scripts/log.sh").write_text("echo hi\n")
        mine = source / "hooks/mine.json"
        for text in ("1", "2"):  # a launch, then a reopen after the human changed the file
            mine.unlink(missing_ok=True)
            mine.write_text(text)
            mine.chmod(0o444)
            hooks = self.overlay(lane, source, "worker")
            self.assertEqual((hooks / "mine.json").read_text(), text)
            self.assertEqual((hooks / "scripts/log.sh").read_text(), "echo hi\n")
            self.assertTrue((hooks / "fleet-role-guard.json").is_file())

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_hooks_that_cannot_be_read_warn_and_the_lane_still_starts(self):
        lane, source = self.tmp / "lane-un", self.tmp / "human-un"
        (source / "hooks").mkdir(parents=True)
        (source / "hooks/mine.json").write_text("{}")
        for locked in (source / "hooks/mine.json", source / "hooks"):
            mode = locked.stat().st_mode
            locked.chmod(0)
            try:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    hooks = self.overlay(lane, source, "worker")
            finally:
                locked.chmod(mode)
            self.assertIn("without", err.getvalue())
            self.assertEqual(os.listdir(hooks), ["fleet-role-guard.json"])

    def test_a_home_whose_hooks_are_a_link_never_writes_through_it(self):
        lane, source = self.tmp / "lane-ln", self.tmp / "human-ln"
        (source / "hooks").mkdir(parents=True)
        lane.mkdir()
        (lane / "hooks").symlink_to(source / "hooks")
        guard.kiro_home("worker", str(lane))
        self.assertEqual(os.listdir(source / "hooks"), [])
        self.assertEqual(os.listdir(lane / "hooks"), ["fleet-role-guard.json"])


class Doctor(Base):
    def items(self, kiro_home, **env):
        # nothing of this box: no roster, no Kiro in use unless a case says so
        env = {"KIRO_HOME": str(kiro_home), "FLEET_STATE": str(self.tmp / "none"), "FLEET_CLIS": "claude", **env}
        with mock.patch.dict(os.environ, env):
            return fleet_doctor.check_kiro_roles()

    def test_a_current_install_is_ok(self):
        got = self.items(self.agents.parent)
        self.assertEqual([(i["kind"], i["verdict"]) for i in got], [("kiro-role", "ok")])
        self.assertFalse(got[0]["finding"])

    def test_no_kiro_roles_no_item(self):
        self.assertEqual(self.items(self.tmp / "nothing"), [])

    def test_a_file_without_the_block_or_with_a_broken_one_is_named(self):
        home = self.tmp / "stale"
        shutil.copytree(self.agents, home / "agents")

        def edit(role, change):
            f = home / "agents" / ("fleet-%s.json" % role)
            d = json.loads(f.read_text())
            change(d)
            f.write_text(json.dumps(d))
        edit("auth", lambda d: d.pop("hooks"))
        edit("decide", lambda d: d["hooks"][0].update(enabled=False))
        edit("route", lambda d: d["hooks"].__setitem__(0, guard.kiro_entry("route", "/nowhere/kit")))
        edit("inbox", lambda d: d["hooks"].__setitem__(0, guard.kiro_entry("worker", str(ROOT))))
        (home / "agents/fleet-outbox.json").write_text("{")
        got = {Path(i["path"]).name: i for i in self.items(home)}
        self.assertEqual(sorted(got), ["fleet-%s.json" % r for r in ("auth", "decide", "inbox", "outbox", "route")])
        for i in got.values():
            self.assertTrue(i["finding"])
            self.assertEqual((i["kind"], i["verdict"], i["fix"]), ("kiro-role", "invalid", "fleet install kiro --no-desks"))
        self.assertIn("no role block", got["fleet-auth.json"]["detail"])
        edit("auth", lambda d: d.update(hooks=[{"name": "fleet role guard", "action": {"command": 5}}]))
        self.assertIn("fleet-auth.json", [Path(i["path"]).name for i in self.items(home)])
        self.assertIn("/nowhere/kit", got["fleet-route.json"]["detail"])

    def test_open_lanes_without_the_guard_in_their_home_are_named(self):
        state, homes = self.tmp / "doc-state", self.tmp / "doc-homes"
        state.mkdir()

        def home(name, role=None):
            (homes / name / "hooks").mkdir(parents=True)
            if role:
                guard.kiro_home(role, str(homes / name))
            return str(homes / name)
        row = {"cli": "kiro", "status": "live", "role": "worker"}
        roster = {"new": dict(row, kiroHome=home("new", "worker")), "old": dict(row, kiroHome=home("old")),
                  "other-role": dict(row, kiroHome=home("other-role", "auth")),
                  "old-parked": dict(row, status="parked", kiroHome=home("old-parked")),
                  "old-probe": dict(row, role="probe", kiroHome=home("old-probe")),
                  "claude": dict(row, cli="claude", kiroHome=home("claude"))}
        (state / "roster.json").write_text(json.dumps(roster))
        got = self.items(self.agents.parent, FLEET_STATE=str(state))
        self.assertEqual([(i["name"], i["verdict"], i["finding"]) for i in got],
                         [("role guard in old", "stale", True), ("role guard in other-role", "stale", True)])
        self.assertIn("reopen", got[0]["fix"])

    def kiro(self, version):
        f = self.tmp / ("kiro-%s" % version)
        f.write_text("#!/bin/sh\necho 'kiro-cli %s'\n" % version)
        f.chmod(0o755)
        return str(f)

    def test_a_kiro_off_path_and_a_version_that_is_not_utf8(self):
        home = self.tmp / "off-path"
        (home / ".local/bin").mkdir(parents=True)
        shutil.copy(self.kiro("2.0.0"), home / ".local/bin/kiro-cli")
        env = {k: v for k, v in os.environ.items() if k != "FLEET_KIRO_BIN"}
        with mock.patch.dict(os.environ, dict(env, HOME=str(home), PATH="/usr/bin:/bin"), clear=True):
            got = self.items(self.agents.parent, FLEET_CLIS="kiro")
        self.assertEqual([(i["name"], i["verdict"]) for i in got], [("Kiro version", "stale")])
        f = self.tmp / "kiro-odd"
        f.write_text("#!/bin/sh\nprintf 'kiro-cli 3.14.0 \\377\\n'\n")
        f.chmod(0o755)
        self.assertIsNone(guard.kiro_weaker(str(f)))

    def test_a_kiro_too_old_for_home_hooks_is_not_a_plain_ok(self):
        for version, words in (("2.12.9", "older than 2.13.0"), ("nonsense", "can't read the version"), ("2.13.0", None),
                               ("3.14.0", None)):
            with self.subTest(version=version):
                why = guard.kiro_weaker(self.kiro(version))
                self.assertEqual(why is None, words is None)
                self.assertIn(words or "", why or "")
                got = self.items(self.agents.parent, FLEET_CLIS="kiro", FLEET_KIRO_BIN=self.kiro(version))
                self.assertEqual([(i["name"], i["verdict"]) for i in got],
                                 [("Kiro version", "stale")] if words else [("role blocks", "ok")])
                r = subprocess.run([sys.executable, str(ROOT / "lib/fleet_role_guard.py"), "kiro-version",
                                    self.kiro(version)], capture_output=True, text=True, timeout=30)
                self.assertEqual((r.returncode, "weaker role guard" in r.stdout), (1, True) if words else (0, False))


if __name__ == "__main__":
    unittest.main()
