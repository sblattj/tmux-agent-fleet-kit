# own-tmux: no tmux server; kill-server only appears as text handed to the guard's decide()
"""Codex role profiles run the role guard as a PreToolUse hook, and the guard covers what a codex lane sends it
(issue #672).

- profiles: every role's roles/<role>.codex.toml but probe's has one PreToolUse hook, matcher "Bash|apply_patch",
  onFailure "block", running '@FLEET_ROOT@/lib/fleet_role_guard.py' hook <role>; probe has no shell at all.
- guard: the hook entry point, fed the JSON codex sends (tool_name "Bash" with tool_input.command, or "apply_patch"),
  denies apply_patch for a role that denies Edit, the lifecycle verbs inside `bash -lc '...'`, `sh -c`, `eval` and
  `timeout`/`nice`/`xargs`/`sudo`, and the every-lane guards (a bare tmux kill, rm -r on a bare $VAR path, a sign-in
  outside AUTH), with a control that must pass beside each.
- install: install/codex.sh fills @FLEET_ROOT@ with the kit path and refuses a path it can't quote; the ACP
  fallback fills it from the kit's roles dir; the tmux launch passes --dangerously-bypass-hook-trust.
- live (skipped with no codex on PATH): a real codex exec against a stub Responses server (no model turn, no
  tokens) with a decoy CODEX_HOME, HOME, ZDOTDIR and TMUX_TMPDIR. Commands are `touch` in the test's own dir only.
  The filled worker hook lets a touch through; the decide hook refuses an apply_patch (no file); the unfilled
  hook fails closed; no hook lets the apply_patch through.
Run: python3 -m unittest test/test_codex_role_hooks.py
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "lib/fleet_role_guard.py"
STUB = ROOT / "test/codex_stub_responses.py"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, str(ROOT / "lib"))
import fleet_role_guard as guard  # noqa: E402

ROLES = sorted(p.name[:-len(".codex.toml")] for p in (ROOT / "roles").glob("*.codex.toml"))
HOOKED = [r for r in ROLES if r != "probe"]
HOOK_MARK = "# The role guard as a codex PreToolUse hook"


def hook_verdict(role, payload):
    """Run the guard's hook entry point as codex does: JSON on stdin, a deny decision on stdout."""
    r = subprocess.run([sys.executable, str(GUARD), "hook", role], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return "error %d %s" % (r.returncode, r.stderr.strip())
    if not r.stdout.strip():
        return "allow"
    out = json.loads(r.stdout)["hookSpecificOutput"]
    return "deny" if out.get("permissionDecision") == "deny" else "allow"


def children_cpu():
    """The processor time of the programs this test started and that ended."""
    t = os.times()
    return t.children_user + t.children_system


def one_unit():
    """The processor time this machine needs for a fixed piece of the work the guard does: a slow text search."""
    text, runs = "x" * 20000, []
    for _ in range(3):
        began = time.process_time()
        re.search("x+y", text)
        runs.append(time.process_time() - began)
    return min(runs)


def bash(role, command):
    return hook_verdict(role, {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


class Profiles(unittest.TestCase):
    def test_roles_found(self):
        for r in ("decide", "outbox", "route", "worker", "probe"):
            self.assertIn(r, ROLES)

    def test_every_role_but_probe_runs_its_guard(self):
        for r in HOOKED:
            d = tomllib.loads((ROOT / "roles" / ("%s.codex.toml" % r)).read_text())
            pre = (d.get("hooks") or {}).get("PreToolUse") or []
            self.assertEqual(len(pre), 1, r)
            self.assertEqual(pre[0].get("matcher"), "Bash|apply_patch", r)
            hooks = pre[0].get("hooks") or []
            self.assertEqual(len(hooks), 1, r)
            self.assertEqual(hooks[0].get("type"), "command", r)
            self.assertEqual(hooks[0].get("onFailure"), "block", r)
            self.assertEqual(hooks[0].get("command"), "python3 '@FLEET_ROOT@/lib/fleet_role_guard.py' hook %s" % r, r)

    def test_probe_has_no_shell_and_no_hook(self):
        d = tomllib.loads((ROOT / "roles/probe.codex.toml").read_text())
        self.assertIs(d["features"]["shell_tool"], False)
        self.assertNotIn("hooks", d)

    def test_hook_block_is_last_so_the_live_case_reads_the_real_text(self):
        for r in HOOKED:
            text = (ROOT / "roles" / ("%s.codex.toml" % r)).read_text()
            self.assertEqual(text.count(HOOK_MARK), 1, r)
            self.assertEqual(tomllib.loads(text[text.index(HOOK_MARK):])["hooks"],
                             tomllib.loads(text)["hooks"], r)


class GuardHook(unittest.TestCase):
    """Each deny sits next to a form that must pass, so a guard that denies everything fails too."""

    def check(self, role, command, want):
        self.assertEqual(bash(role, command), want, "%s: %s" % (role, command))

    def test_apply_patch_is_an_edit(self):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                   "tool_input": {"command": "*** Begin Patch\n*** Add File: x\n+y\n*** End Patch\n"}}
        for r in ("decide", "route", "outbox", "auth", "inbox"):
            self.assertEqual(hook_verdict(r, payload), "deny", r)
        self.assertEqual(hook_verdict("worker", payload), "allow")

    def test_nested_shells_and_runners(self):
        for c in ("bash -lc 'fleet park x'", 'sh -c "cd /x && fleet launch y goal c"', "zsh -o pipefail -c 'tafk stop q'",
                  "eval fleet park x", "bash -c \"bash -c 'fleet stop y'\"", "timeout 5 fleet park x",
                  "nice -n 5 fleet park x", "xargs fleet park", "sudo -u x fleet park x", "/abs/bin/fleet reopen x"):
            self.check("worker", c, "deny")
        for c in ("bash -lc 'echo fine'", "timeout 5 fleet ls", "sh -c 'fleet tick'"):
            self.check("worker", c, "allow")
        self.check("route", "bash -lc 'fleet park x'", "allow")

    def test_bare_tmux_kill(self):
        for c in ("tmux kill-server", "tmux kill-ses -t a", "/opt/bin/tmux kill-session -t x",
                  "TMUX_TMPDIR=/tmp/own tmux kill-server", "env -u TMUX tmux kill-server",
                  "bash -lc 'tmux kill-server'"):
            for r in ("worker", "route", "auth"):
                self.check(r, c, "deny")
        for c in ("tmux -L own kill-server", "tmux -S /tmp/s kill-session -t a", "tmux ls", "tmux kill-pane -t x",
                  "env -u TMUX TMUX_TMPDIR=/tmp/own tmux kill-server"):
            self.check("worker", c, "allow")

    def test_rm_on_a_bare_variable(self):
        for c in ("rm -rf $S/$k", 'rm -rf "$S/$k"', "rm -fr /tmp/$x", "rm -r -f ${D}", "rm --recursive $D"):
            self.check("worker", c, "deny")
        for c in ('rm -rf "${S:?}/${k:?}"', "rm -f $f", "rm -rf /tmp/literal", "echo rm -rf $S"):
            self.check("worker", c, "allow")

    def test_lane_guard_cases(self):
        # one list with test_rm_dialog_gate.py and test_lane_checks_other_clis.py; `hook lane` is for a session with no role
        cases = json.loads((ROOT / "test/fixtures/lane_guard_cases.json").read_text())
        for r in ("worker", "route", "lane"):
            for want in ("deny", "allow"):
                for c in cases[want]:
                    with self.subTest(role=r, want=want, command=c):
                        self.check(r, c, want)

    def test_a_long_word_and_an_odd_loop_name_get_the_same_answer_in_time(self):
        # Measured against this machine's own speed, so a slow or busy one passes too: about 40 units are normal.
        unit = one_unit()
        limit = 160 * unit
        for r in ("worker", "lane"):
            for word in ("0a" * 40000, "x-" * 40000):
                began = children_cpu()
                self.check(r, "cat > f <<'EOF'\n%s\nEOF\ntmux kill-server" % word, "deny")
                self.check(r, "cat > f <<'EOF'\n%s\nEOF\nls" % word, "allow")
                self.assertLess(children_cpu() - began, limit, "one unit here is %.2f s" % unit)
            for name in ("i[", "a+", "(", "1"):
                with self.subTest(role=r, name=name):
                    self.check(r, "tmux kill-server; for %s in a b; do ls; done" % name, "deny")

    def test_lane_verbs_after_a_shell_word(self):
        for c in ("for n in a b; do fleet park $n; done", "if true; then fleet launch y goal c; fi", "! fleet stop x"):
            with self.subTest(command=c):
                self.check("worker", c, "deny")
        self.check("worker", "for n in a b; do fleet send $n hi; done", "allow")

    def test_normalizes_control_characters_before_matching(self):
        for c in ("\x03", "\x15", "\r", "\x1b", "\x7f", "\x85", "\x1b[200~", "\x1b[1;31m", "\x1bOA", "\x9b2K", "\x1b]0;title\x07"):
            for command in (c + "fleet park x", "cd /tmp && " + c + "fleet park x", "sh -c '" + c + "fleet park x'"):
                with self.subTest(command=ascii(command)):
                    self.check("worker", command, "deny")
            for r in ("worker", "route", "lane"):
                with self.subTest(role=r, control=ascii(c)):
                    self.check(r, c + "tmux kill-server", "deny")
                    self.check(r, c + "tmux -L own kill-server", "allow")
        for command in ("printf '\x1b[1mok\x1b[0m'", "ls\t-l\r\nfleet ls\r\n"):
            for r in ("worker", "lane"):
                self.check(r, command, "allow")

    def test_sign_ins_outside_auth(self):
        for c in ("gh auth login --web", "gh auth refresh -s repo", "az login", "aws sso login --profile p",
                  "gcloud auth login", "codex login --device-auth", "bash -lc 'gh auth login'"):
            self.check("worker", c, "deny")
            self.check("decide", c, "deny")
            self.check("auth", c, "allow")
        for c in ("gh auth status", "gh auth token", "codex login status", "gh auth login --with-token"):
            self.check("worker", c, "allow")

    def test_match_cli_agrees_with_the_hook(self):
        r = subprocess.run([sys.executable, str(GUARD), "match", "worker", "Bash", "bash -lc 'tmux kill-server'"],
                           capture_output=True, text=True, timeout=30)
        self.assertTrue(r.stdout.startswith("deny built-in: a bare tmux"), r.stdout)
        self.assertIsNone(guard.decide("worker", "Bash", "tmux -L own kill-server"))
        r = subprocess.run([sys.executable, str(GUARD), "match", "worker", "Bash", "\x03fleet park x"],
                           capture_output=True, text=True, timeout=30)
        self.assertTrue(r.stdout.startswith("deny Bash(fleet park"), r.stdout)


class Install(unittest.TestCase):
    def fill(self, repo):
        with tempfile.TemporaryDirectory(prefix="cxhooks-fill-") as d:
            f = Path(d) / "p.toml"
            f.write_text((ROOT / "roles/worker.codex.toml").read_text())
            r = subprocess.run(["bash", "-c", '. "$1/install/common.sh"; FC_REPO=$2; fc_codex_fill_root "$3"',
                                "_", str(ROOT), repo, str(f)], capture_output=True, text=True, timeout=60)
            return r.returncode, f.read_text()

    def test_installer_fills_the_kit_path(self):
        rc, text = self.fill("/opt/kit")
        self.assertEqual(rc, 0)
        self.assertNotIn("@FLEET_ROOT@", text)
        cmd = tomllib.loads(text)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertEqual(cmd, "python3 '/opt/kit/lib/fleet_role_guard.py' hook worker")

    def test_installer_refuses_a_path_it_cannot_quote(self):
        for bad in ("/opt/it's", '/opt/a"b', "/opt/a\\b"):
            rc, text = self.fill(bad)
            self.assertNotEqual(rc, 0, bad)
            self.assertIn("@FLEET_ROOT@", text, bad)

    def test_install_roles_calls_the_fill(self):
        text = (ROOT / "install/common.sh").read_text()
        body = text[text.index("fc_install_codex_roles() {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn('fc_codex_fill_root "$t"', body)

    def test_acp_fallback_fills_the_kit_path(self):
        import fleet_acp_codex as acp
        d, src, _note = acp.profile("decide", "/nonexistent-codex-home", str(ROOT / "roles"), None)
        self.assertEqual(src, str(ROOT / "roles/decide.codex.toml"))
        self.assertEqual(d["hooks"]["PreToolUse"][0]["hooks"][0]["command"],
                         "python3 '%s/lib/fleet_role_guard.py' hook decide" % ROOT)

    def test_tmux_launch_trusts_the_profile_hooks(self):
        import fleet_codex_goal as goal
        self.assertIn("--dangerously-bypass-hook-trust", goal.launch_args("/nonexistent", "/nonexistent"))


CODEX = shutil.which("codex")


@unittest.skipUnless(CODEX, "no codex on PATH")
class LiveCodex(unittest.TestCase):
    """One codex exec per case against the stub server: no model, no tokens, decoy homes, harmless commands."""

    def run_case(self, profile_text, tool, cmd):
        d = Path(tempfile.mkdtemp(prefix="cxhooks-live-"))
        self.addCleanup(shutil.rmtree, d, True)
        for sub in ("codex", "home", "zdot", "tmux", "work"):
            (d / sub).mkdir()
        log = d / "requests.jsonl"
        env = {k: os.environ[k] for k in ("PATH", "USER", "LOGNAME", "LANG", "TMPDIR") if k in os.environ}
        env.update(HOME=str(d / "home"), ZDOTDIR=str(d / "zdot"), TMUX_TMPDIR=str(d / "tmux"),
                   CODEX_HOME=str(d / "codex"), STUB_CMD=cmd, STUB_TOOL=tool, STUB_LOG=str(log))
        stub = subprocess.Popen([sys.executable, str(STUB)], stdout=subprocess.PIPE, text=True, env=env)
        self.addCleanup(stub.stdout.close)
        self.addCleanup(stub.wait, 30)
        self.addCleanup(stub.kill)
        port = stub.stdout.readline().strip()
        self.assertTrue(port.isdigit(), port)
        (d / "codex/config.toml").write_text(
            'model = "gpt-6-sol"\nmodel_provider = "stub"\n[model_providers.stub]\nname = "stub"\n'
            'base_url = "http://127.0.0.1:%s/v1"\nwire_api = "responses"\nrequires_openai_auth = false\n'
            '[projects."%s"]\ntrust_level = "trusted"\n' % (port, d / "work"))
        (d / "codex/fleet-case.config.toml").write_text(profile_text)
        r = subprocess.run([CODEX, "exec", "--skip-git-repo-check", "-p", "fleet-case",
                            "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
                            "-C", str(d / "work"), "run it"], stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, env=env, cwd=str(d / "work"), timeout=120)
        reqs = [json.loads(line) for line in log.read_text().splitlines() if line.strip()] if log.exists() else []
        told = json.dumps([it for q in reqs[1:2] for it in q.get("input", [])
                           if it.get("type") in ("function_call_output", "custom_tool_call_output")])
        self.assertTrue(told != "[]", "codex sent no tool output back: rc %s %s" % (r.returncode, r.stderr[-2000:]))
        if tool == "apply_patch" and "unsupported custom tool call" in told:
            self.skipTest("this codex offers no apply_patch tool to the stub model")
        return d / "work", told, r

    def role_hook(self, role, root=str(ROOT)):
        text = (ROOT / "roles" / ("%s.codex.toml" % role)).read_text()
        return text[text.index(HOOK_MARK):].replace("@FLEET_ROOT@", root)

    PATCH = "*** Begin Patch\n*** Add File: made.txt\n+made\n*** End Patch\n"

    def test_worker_hook_lets_a_harmless_command_run(self):
        work, told, r = self.run_case(self.role_hook("worker"), "exec_command", "touch canary")
        self.assertTrue((work / "canary").exists(), (told, r.stderr[-2000:]))

    def test_unfilled_hook_fails_closed(self):
        work, told, r = self.run_case(self.role_hook("worker", "@FLEET_ROOT@"), "exec_command", "touch canary")
        self.assertFalse((work / "canary").exists(), told)

    def test_decide_hook_refuses_apply_patch(self):
        work, told, r = self.run_case(self.role_hook("decide"), "apply_patch", self.PATCH)
        self.assertFalse((work / "made.txt").exists(), told)
        self.assertIn("fleet role decide denies this", told)

    def test_control_no_hook_apply_patch_writes(self):
        work, told, r = self.run_case("", "apply_patch", self.PATCH)
        self.assertTrue((work / "made.txt").exists(), (told, r.stderr[-2000:]))


if __name__ == "__main__":
    unittest.main()
