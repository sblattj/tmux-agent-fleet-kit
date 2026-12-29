"""Issue #1183: the fleet server starts from Python's saved bytecode, and a Bash call in a Claude lane starts one check
program, not two, with the same answers. Counts of files compiled and of programs started, never seconds.
"""
# own-tmux: starts no tmux server; the command is text for the check to refuse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_bash_check as BASH_CHECK  # noqa: E402

INIT = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
# Python tells an audit hook about each source it compiles: an import as "compile", a script as "cpython.run_file"
COUNT_COMPILES = """import sys
def hook(event, args):
    if event in ("compile", "cpython.run_file") and str(args[-1]).endswith("fleet_mesh.py"):
        with open(%r, "a") as f:
            f.write(getattr(sys, "argv", ["?"])[0] + "\\n")
sys.addaudithook(hook)
"""


class SavedBytecode(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lighter-server-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.kit, self.compiled = os.path.join(self.tmp, "kit"), os.path.join(self.tmp, "compiled")
        shutil.copytree(os.path.join(ROOT, "lib"), os.path.join(self.kit, "lib"),
                        ignore=shutil.ignore_patterns("__pycache__"))
        os.makedirs(os.path.join(self.tmp, "site"))
        with open(os.path.join(self.tmp, "site", "sitecustomize.py"), "w") as f:
            f.write(COUNT_COMPILES % self.compiled)
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "PYTHONDONTWRITEBYTECODE")}
        self.env.update(PYTHONPATH=os.path.join(self.tmp, "site"), FLEET_NAME="alpha", FLEET_MESH_REEXEC="0")

    def compiles(self, *argv):
        """The program that ran, for each time fleet_mesh.py was compiled during one start of a server that answers."""
        open(self.compiled, "w").close()
        p = subprocess.run(argv, input=INIT, capture_output=True, text=True, timeout=60, env=self.env, cwd=self.tmp)
        self.assertIn('"serverInfo"', p.stdout, p.stderr)
        with open(self.compiled) as f:
            return [os.path.basename(ln.strip()) for ln in f]

    def test_the_plugins_command_compiles_nothing_after_the_first_start(self):
        with open(os.path.join(ROOT, ".claude-plugin", "plugin.json")) as f:
            s = json.load(f)["mcpServers"]["fleet"]
        argv = [s["command"]] + [a.replace("${CLAUDE_PLUGIN_ROOT}", self.kit) for a in s["args"]]
        self.assertEqual(self.compiles(*argv), ["fleet_mesh_serve.py"])
        self.assertEqual(self.compiles(*argv), [])

    def test_the_commands_a_launch_writes_for_the_other_clis_name_the_small_file(self):
        with open(os.path.join(ROOT, "bin", "fleet")) as f:
            text = f.read()
        self.assertEqual(text.count("$ROOT/lib/fleet_mesh_serve.py"), 3)  # OpenCode, Codex over ACP, agy

    def test_the_old_command_hands_over_in_the_same_process(self):
        old = os.path.join(self.kit, "lib", "fleet_mesh.py")
        self.compiles(sys.executable, old, "serve")
        self.assertNotIn("fleet_mesh_serve.py", self.compiles(sys.executable, old, "serve"))
        p = subprocess.Popen([sys.executable, old, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                             env=self.env)
        try:
            p.stdin.write(INIT)
            p.stdin.flush()
            self.assertIn('"serverInfo"', p.stdout.readline())
            args = subprocess.run(["ps", "-ww", "-o", "args=", "-p", str(p.pid)], capture_output=True, text=True).stdout
            self.assertIn("fleet_mesh_serve.py serve", args)
        finally:
            p.stdin.close()
            p.wait(30)
            p.stdout.close()

    def test_a_kit_without_the_small_file_still_serves(self):
        os.unlink(os.path.join(self.kit, "lib", "fleet_mesh_serve.py"))
        self.assertTrue(self.compiles(sys.executable, os.path.join(self.kit, "lib", "fleet_mesh.py"), "serve"))


def hook_lines(role):
    """The shell lines Claude runs before a Bash call: (the role settings', the plugin's)"""
    with open(os.path.join(ROOT, "roles", role + ".claude.json")) as f:
        role_line = next(h["command"] for m in json.load(f)["hooks"]["PreToolUse"] if "Bash" in m["matcher"]
                         for h in m["hooks"] if "fleet_role_guard" in h["command"])
    with open(os.path.join(ROOT, "hooks", "hooks.json")) as f:
        gate_line = next(m["hooks"][0]["command"] for m in json.load(f)["hooks"]["PreToolUse"] if m["matcher"] == "Bash")
    return role_line, gate_line


def reason(answer):
    return answer[1].get("hookSpecificOutput", {}).get("permissionDecisionReason")


LONG_ONE = "echo '" + "x" * 30000 + "'\nrm -rf $(pwd)"


class OneCheck(unittest.TestCase):
    """The two hook lines as Claude runs them, children of the Claude process. Here this test is that process."""

    COMMANDS = ("ls -la", "rm -rf $(pwd)", 'rm -rf "$S"/x', "tmux kill-server", "git status && git push --force",
                "fleet park alpha", "fleet launch x goal; rm -rf $(pwd)", 'rm -rf "$CLAUDE_PLUGIN_DATA"/x',
                'rm -rf "$CLAUDE_PLUGIN_ROOT"/x', "echo 'unclosed", "", "gh pr merge 5")

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="one-bash-check-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.starts = os.path.join(self.tmp, "starts")
        shim = os.path.join(self.tmp, "python3")
        with open(shim, "w") as f:
            f.write('#!/bin/sh\necho "$1" >> "%s"\nexec "%s" "$@"\n' % (self.starts, sys.executable))
        os.chmod(shim, 0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_RM", "CLAUDE")) and k != "TMUX"}
        self.env.update(PATH=self.tmp + os.pathsep + self.env["PATH"], FLEET_NAME="alpha", HOME=self.tmp,
                        FLEET_MESH=os.path.join(ROOT, "lib", "fleet_mesh.py"))
        self.env.pop("FLEET_CLAUDE_PID", None)

    def ask(self, command, role="worker", raw=None, marked=True, **env):
        """(programs started, the role hook's answer, the plugin hook's answer)"""
        open(self.starts, "w").close()
        if raw is None:
            raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        env = dict(self.env, **({"FLEET_CLAUDE_PID": str(os.getpid())} if marked else {}), **env)
        out = []
        for line, extra in zip(hook_lines(role), ({}, {"CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_PLUGIN_DATA": self.tmp})):
            p = subprocess.run(["sh", "-c", line], input=raw, capture_output=True, text=True, env=dict(env, **extra),
                               timeout=60)
            out.append((p.returncode, json.loads(p.stdout or "{}")))
        with open(self.starts) as f:
            return len(f.readlines()), out[0], out[1]

    def test_one_program_and_the_same_answers(self):
        refused = 0
        for role in ("worker", "route", "decide", "outbox"):
            for command in self.COMMANDS:
                with self.subTest(role=role, command=command):
                    before, role_answer, gate_answer = self.ask(command, role, marked=False)
                    now, one, none = self.ask(command, role)
                    self.assertEqual((before, now), (2, 1))
                    self.assertEqual(none, (0, {}))
                    want = reason(role_answer) or reason(gate_answer)
                    self.assertEqual((one[0], reason(one)), (0, want))
                    refused += bool(want)
        self.assertGreater(refused, 10)

    def test_the_cases_hold_a_refusal_from_each_check(self):
        _, role, gate = self.ask("rm -rf $(pwd)", marked=False)
        self.assertEqual((reason(role), bool(reason(gate))), (None, True))
        _, role, _ = self.ask("fleet park alpha", marked=False)
        self.assertTrue(reason(role))

    def test_a_claude_session_the_lane_starts_keeps_the_plugins_check(self):
        n, _, gate = self.ask("rm -rf $(pwd)", marked=False, FLEET_CLAUDE_PID=str(os.getppid()))
        self.assertEqual(n, 2)
        self.assertTrue(reason(gate))

    def test_a_kit_put_back_to_an_older_one_runs_both(self):
        old = os.path.join(self.tmp, "old", "lib")
        os.makedirs(old)
        with open(os.path.join(old, "fleet_role_guard.py"), "w") as f:
            f.write("")
        n, _, gate = self.ask("rm -rf $(pwd)", FLEET_MESH=os.path.join(old, "fleet_mesh.py"))
        self.assertEqual(n, 2)
        self.assertTrue(reason(gate))

    def test_the_plugins_answer_comes_without_the_role_checks(self):
        self.assertLess(BASH_CHECK.GIVE_UP + BASH_CHECK.LOOK_AGAIN, 9.5)
        for command in ("rm -rf $(pwd)", LONG_ONE):
            with self.subTest(size=len(command)):
                p = self.with_role_check("time.sleep(60)", command, "b.GIVE_UP = 0.01")
                _, _, gate = self.ask(command, marked=False)
                self.assertTrue(reason(gate))
                self.assertEqual((p.returncode, json.loads(p.stdout)), gate)

    def with_role_check(self, check, command, before="0", after="0"):
        code = ("import os, sys, time; sys.path.insert(0, %r); import fleet_bash_check as b; %s; b.hook(lambda: %s); %s"
                % (os.path.join(ROOT, "lib"), before, check, after))
        raw = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        return subprocess.run([sys.executable, "-c", code], input=raw, capture_output=True, text=True, env=self.env, timeout=50)

    def test_a_very_long_command_still_runs_both_checks(self):
        beside = "b._Beside.__init__ = (lambda f: lambda s, raw: (f(s, raw), started.append(s))[0])(b._Beside.__init__)"
        p = self.with_role_check("started[0].process.wait(40)", LONG_ONE, "started = []; " + beside)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertTrue(reason((0, json.loads(p.stdout))))
        for command in (LONG_ONE, "ls;" * 9000, "fleet park alpha #" + "x" * 30000):
            with self.subTest(command=command[:20]):
                _, role, gate = self.ask(command, marked=False)
                _, one, none = self.ask(command)
                self.assertEqual((reason(one), none), (reason(role) or reason(gate), (0, {})))

    def test_a_role_refusal_ends_the_plugins_check(self):
        beside = ("b.subprocess.Popen = (lambda f: lambda a, **k: (started.append(f([sys.executable, '-c', "
                  "'import time; time.sleep(60)'], **k)), started[0])[1])(b.subprocess.Popen)")
        check = "print('{\"hookSpecificOutput\": {}}')"
        p = self.with_role_check(check, LONG_ONE, "started = []; " + beside,
                                 after="print(started[0].wait(30), file=sys.stderr)")
        self.assertEqual((json.loads(p.stdout), p.stderr.strip()), ({"hookSpecificOutput": {}}, "-9"))

    def test_a_very_long_command_gets_the_same_answer_in_one_process(self):
        for error in ("OSError()", "SystemExit(3)"):
            with self.subTest(error=error):
                stop = "b.subprocess.Popen = lambda *a, **k: (_ for _ in ()).throw(%s)" % error
                p = self.with_role_check("None", LONG_ONE, stop)
                self.assertEqual((p.returncode, bool(reason((0, json.loads(p.stdout))))), (0, True))

    def test_the_timer_counts_from_the_start(self):
        slow = ("b._gate = (lambda f: lambda: (time.sleep(0.3), f()))(b._gate); set_timer = b.signal.setitimer; "
                "b.signal.setitimer = lambda which, seconds: (given.append(seconds), set_timer(which, seconds))")
        p = self.with_role_check("None", "ls", "given = []; " + slow, after="print(given[0])")
        self.assertLessEqual(float(p.stdout), BASH_CHECK.GIVE_UP - 0.3)

    def test_an_error_in_the_role_check_keeps_the_answer(self):
        for check in ("1 / 0", "sys.exit(3)", "print('no json')"):
            with self.subTest(check=check):
                p = self.with_role_check(check, "rm -rf $(pwd)")
                self.assertEqual((p.returncode, bool(reason((0, json.loads(p.stdout))))), (0, True))
                self.assertNotEqual(self.with_role_check(check, "ls").returncode, 0)

    def test_the_role_check_does_not_see_the_plugins_variables(self):
        p = self.with_role_check("print('{\"systemMessage\": \"%s\"}' % [k for k in os.environ if 'CLAUDE_PLUGIN' in k])", "ls")
        self.assertEqual(json.loads(p.stdout), {"systemMessage": "[]"})

    def test_the_off_switch_still_works(self):
        for value in ("off", "OFF"):
            n, one, _ = self.ask("rm -rf $(pwd)", FLEET_RM_DIALOG_GATE=value)
            self.assertEqual((n, reason(one)), (1, None))

    def test_input_that_is_no_hook_call_is_answered_the_same(self):
        for raw in ("", "not json", "[]", "{}", '{"tool_name":"Bash"}', '{"tool_name":"Bash","tool_input":{"command":5}}'):
            with self.subTest(raw=raw):
                _, role, gate = self.ask("", raw=raw, marked=False)
                _, one, _ = self.ask("", raw=raw)
                self.assertEqual((one, gate), (role, (0, {})))

    def test_the_lane_script_gives_claude_its_own_pid(self):
        env = {k: v for k, v in self.env.items() if k != "FLEET_NAME"}
        env.update(FLEET_CONFIG_DIR=self.tmp, FLEET_CLAUDE_BIN=os.path.join(self.tmp, "claude"), FLEET_NO_DESKS="1")
        with open(env["FLEET_CLAUDE_BIN"], "w") as f:
            f.write('#!/bin/sh\necho "$$ $FLEET_CLAUDE_PID"\nprintf "%s\\n" "$@"\n')
        os.chmod(env["FLEET_CLAUDE_BIN"], 0o755)
        prompt = os.path.join(self.tmp, "p.txt")
        with open(prompt, "w") as f:
            f.write("it's \"one\" $HOME `x`\n")
        managed = os.path.join(self.tmp, "managed")
        os.makedirs(managed)
        env["FLEET_CLAUDE_MANAGED_DIRS"] = managed

        def line(*mode, own=()):
            p = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "launch", "--dry-run", "--dir", self.tmp, *own,
                                "one-check-lane", *mode], capture_output=True, text=True, env=env, timeout=120)
            for ln in p.stdout.splitlines():
                if " --dangerously-skip-permissions -n one-check-lane " in ln:
                    return ln
            self.fail(p.stdout[-3000:] + p.stderr)

        for mode in (("prompt", prompt), ("resume", "00000000-0000-4000-8000-000000000000")):
            with self.subTest(mode=mode[0]):
                got = subprocess.run(["bash", "-c", line(*mode)], capture_output=True, text=True, env=env, timeout=60)
                pids, first = got.stdout.splitlines()[0].split(), got.stdout.splitlines()[1]
                self.assertEqual((len(pids), first), (2, "--dangerously-skip-permissions"), got.stderr)
                self.assertEqual(pids[0], pids[1])
        for text in ('{"strictPluginOnlyCustomization":["hooks"]}', '{"allowManagedHooksOnly":true}', "not json"):
            with self.subTest(managed=text):  # the role hook may not run there: the plugin's must
                with open(os.path.join(managed, "managed-settings.json"), "w") as f:
                    f.write(text)
                self.assertNotIn("FLEET_CLAUDE_PID", line("prompt", prompt))
        os.unlink(os.path.join(managed, "managed-settings.json"))
        account = os.path.join(self.tmp, "account")  # the lane's own config folder, with its copy of the org's settings
        os.makedirs(account)
        with open(os.path.join(account, "remote-settings.json"), "w") as f:
            f.write('{"allowManagedHooksOnly":true}')
        self.assertNotIn("FLEET_CLAUDE_PID", line("prompt", prompt, own=("--env", "CLAUDE_CONFIG_DIR=" + account)))
        self.assertIn("FLEET_CLAUDE_PID", line("prompt", prompt))


if __name__ == "__main__":
    unittest.main()
