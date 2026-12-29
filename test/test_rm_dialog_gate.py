# own-tmux: no server is started here, the tmux commands are only text the guard reads
"""rm-dialog gate (lib/fleet_rm_dialog_gate.py): a PreToolUse(Bash) hook that denies, with a rewrite, the command
shapes that stop a bypass-mode Claude Code session on its "dangerous removal" approval dialog.

Every DIALOG and RAN case below was observed live against Claude Code 2.1.337 in a scratch CLAUDE_CONFIG_DIR on a
private tmux socket (bypass mode; the Bash input checked verbatim in the scratch transcript): DIALOG means the
"Do you want to proceed?" dialog came up, RAN means the command ran with none. The gate must deny every DIALOG case
and pass every RAN case. Variable names are RMGATE_* so the hook's environment lookup never finds them set."""
import json
import re
import os
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "lib", "fleet_rm_dialog_gate.py")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_rm_dialog_gate as G  # noqa: E402

M = "echo MARK >> /tmp/rmgate/marks"
DIALOG = {  # command -> rule the gate must answer with
    "mkdir -p /tmp/rmgate/w3; rm -rf $(echo /tmp/rmgate/w3); " + M: "D1",
    "mkdir -p /tmp/rmgate/wC; rm -rf `echo /tmp/rmgate/wC`; " + M: "D1",
    "mkdir -p /tmp/rmgate/wG; rm -rf \"$(echo /tmp/rmgate/wG)\"; " + M: "D1",
    "S=/tmp/rmgate/wA; mkdir -p \"$S\"; rm -rf $S/$RMGATE_K; " + M: "D2",
    "v=HOME; echo ${(P)v} MARK >> /tmp/rmgate/marks": "D3",
    "v=D; D=/tmp/rmgate/w5; mkdir -p $D; rm -rf ${(P)v}; " + M: "D3",
}
RAN = [
    "D=/tmp/rmgate/w1; mkdir -p $D/a; rm -rf $D/a; " + M,
    "D=/tmp/rmgate/w2; mkdir -p \"$D/a\"; rm -rf \"${D:?}/a\"; " + M,
    "mkdir -p /tmp/rmgate/w6; rm -rf $RMGATE_NOPE/tmp/rmgate/w6; " + M,
    "mkdir -p /tmp/rmgate/w7/a; for k in a b; do rm -rf /tmp/rmgate/w7/$k; done; " + M,
    "S=/tmp/rmgate/w8; k=a; mkdir -p \"$S/$k\"; rm -rf \"${S:?}/${k:?}\"; " + M,
    "ls /tmp/rmgate >/dev/null; " + M,
    "mkdir -p /tmp/rmgate/wB; d=$(echo /tmp/rmgate/wB); rm -rf \"${d:?}\"; " + M,
    "v=HOME; printenv \"$v\" >/dev/null; " + M,
    "x=\"a b\"; echo $=x MARK >> /tmp/rmgate/marks",
    "mkdir -p /tmp/rmgate/wD/s; ls -d /tmp/rmgate/wD/*(/) >/dev/null; " + M,
    "mkdir -p /tmp/rmgate/wE/s; rm -rf /tmp/rmgate/wE/*(N); " + M,
    "mkdir -p /tmp/rmgate/wF; echo /tmp/rmgate/wF | xargs rm -rf; " + M,
    "mkdir -p /tmp/rmgate/wH; find /tmp/rmgate/wH -maxdepth 0 -exec rm -rf {} +; " + M,
]
# Not run live: text the shell never reads as an rm command or an expansion, so the gate must leave it alone.
DATA = [
    "git commit -m 'rm -rf $(pwd) and ${(P)v} are what the gate denies'",
    "cat > /tmp/x.md <<'EOF'\nrm -rf $(echo /)\necho ${(P)v}\nrm -rf $RMGATE_A/$RMGATE_B\nEOF\necho done",
    "grep -n 'rm -rf \\$' notes.txt  # rm -rf $(x)",
    "echo \"remove it with: rm -rf \\$dir\"",
    "rm -rf /tmp/rmgate/literal/path",
    "rm -rf \"$HOME/.cache/rmgate-test\"",
]


def run_hook(payload, env_extra=None, raw=None):
    env = {k: v for k, v in os.environ.items() if k not in ("FLEET_RM_DIALOG_GATE", "FLEET_NAME", "FLEET_ROLE")}
    env.update(env_extra or {})
    data = raw if raw is not None else json.dumps(payload)
    return subprocess.run([sys.executable, GATE, "hook"], input=data, capture_output=True, text=True, env=env,
                          timeout=20)


def bash(cmd):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": cmd}}


class Shapes(unittest.TestCase):
    def test_dialog_shapes_denied_with_rewrite(self):
        for cmd, rule in DIALOG.items():
            with self.subTest(cmd=cmd):
                v = G.verdict(cmd, env={})
                self.assertIsNotNone(v, "gate let a live DIALOG shape through")
                self.assertEqual(v[0], rule)
                self.assertIn("Rewrite", v[1])

    def test_rewrites_and_ordinary_commands_pass(self):
        for cmd in RAN + DATA:
            with self.subTest(cmd=cmd):
                self.assertIsNone(G.verdict(cmd, env={"HOME": "/home/x"}))

    def test_rewrite_text_names_the_guard(self):
        self.assertIn('"${RMGATE_K:?}"', G.verdict("rm -rf /tmp/a/$RMGATE_K", env={})[1])
        self.assertIn('d=$(...); rm -rf "${d:?}"', G.verdict("rm -rf $(pwd)/x", env={})[1])
        self.assertIn('printenv "$v"', G.verdict("echo ${(P)v}", env={})[1])

    def test_env_set_variable_passes(self):
        self.assertIsNone(G.verdict("rm -rf $RMGATE_SET/", env={"RMGATE_SET": "/tmp/q"}))
        self.assertEqual(G.verdict("rm -rf $RMGATE_SET/", env={})[0], "D2")

    def test_wrappers_still_seen(self):
        for cmd in ("sudo rm -rf $(pwd)", "env -u X rm -rf `pwd`", "FOO=1 /bin/rm -rf $(pwd)",
                    "cd /tmp && rmdir $RMGATE_E", "(rm -rf \"$RMGATE_E\")"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(G.verdict(cmd, env={}))


class Hook(unittest.TestCase):
    def test_deny_json(self):
        r = run_hook(bash("rm -rf $(echo /tmp/rmgate/x)"))
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("D1", out["permissionDecisionReason"])
        self.assertIn('"${d:?}"', out["permissionDecisionReason"])

    def test_never_ask(self):
        # a hook "ask" turns Claude Code's dangerous-rm waiver off (#88): the gate may only deny or stay silent
        with open(GATE) as f:
            src = f.read()
        self.assertEqual(re.findall(r'"permissionDecision":\s*"(\w+)"', src), ["deny"])

    def test_silent_on_pass_and_other_tools(self):
        for p in (bash("ls -la"), bash("rm -rf \"${S:?}/${k:?}\""),
                  {"tool_name": "Edit", "tool_input": {"command": "rm -rf $(pwd)"}}):
            with self.subTest(p=p):
                r = run_hook(p)
                self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_kill_switch(self):
        r = run_hook(bash("rm -rf $(pwd)"), {"FLEET_RM_DIALOG_GATE": "off"})
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_fails_open(self):
        for raw in ("not json", "[1,2]", '{"tool_name":"Bash","tool_input":"str"}', ""):
            with self.subTest(raw=raw):
                r = run_hook(None, raw=raw)
                self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_fast(self):
        # CPU time of this process, best of several batches (the timeit.repeat convention): time other processes
        # take under a parallel run (77 ms at -j 4 in wall time) does not count, while a slow regex is slow in
        # every batch (#802)
        long_cmd = "; ".join(RAN * 40)
        per = best_cpu_per_call(lambda: G.verdict(long_cmd, env={}))
        self.assertLess(per, 0.05, "verdict on a %d-char command took %.1f ms" % (len(long_cmd), per * 1000))
        t = time.perf_counter()
        run_hook(bash("rm -rf $(pwd)"))
        self.assertLess(time.perf_counter() - t, 2.0)

    def test_fast_check_catches_a_slow_verdict(self):
        # control for test_fast: a call that burns 60 ms of CPU must fail the 50 ms bound in every batch
        def slow():
            end = time.process_time() + 0.06
            while time.process_time() < end:
                pass
        self.assertGreaterEqual(best_cpu_per_call(slow, batches=2, calls=1), 0.05)


class InALane(unittest.TestCase):
    """A Claude session that a lane or its helper starts gets the plugin's hooks but not the lane's --settings, so this
    hook answers the two every-lane checks there: a delete on a bare variable and a bare tmux kill."""
    LANE = {"FLEET_NAME": "w1", "FLEET_ROLE": "worker"}

    def denied(self, cmd, env):
        r = run_hook(bash(cmd), env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return bool(r.stdout) and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_lane_guard_cases(self):
        with open(os.path.join(ROOT, "test", "fixtures", "lane_guard_cases.json")) as f:
            cases = json.load(f)
        self.assertTrue(cases["deny"] and cases["allow"])
        for want in ("deny", "allow"):
            for cmd in cases[want]:
                with self.subTest(want=want, cmd=cmd):
                    self.assertEqual(self.denied(cmd, self.LANE), want == "deny")

    def test_refusal_names_the_variables(self):
        # and never a path: `$S/{a,b}` or a substitution read back as a path could name the parent folder
        for cmd, want in (('S=/tmp/rmgate; rm -rf "$S/$RMGATE_K/build"', 'write ${S:?} and ${RMGATE_K:?} there'),
                          ("find $RMGATE_K/build -delete", 'write ${RMGATE_K:?} there'),
                          ('cd "$RMGATE_K" && rm -rf ./*', 'write ${RMGATE_K:?} in the cd'),
                          ('for d in a b; do rm -rf "$RMGATE_S/$d"; done', 'write ${RMGATE_S:?} there'),
                          ("S=/tmp/rmgate; rm -rf $S/{a,b}", "write ${S:?} there")):
            with self.subTest(cmd=cmd):
                out = json.loads(run_hook(bash(cmd), self.LANE).stdout)["hookSpecificOutput"]
                self.assertIn(want, out["permissionDecisionReason"])

    def test_normalizes_control_characters_before_matching(self):
        for c in ("\x03", "\r", "\x1b", "\x85", "\x1b[200~", "\x1b]0;title\x07"):
            with self.subTest(control=ascii(c)):
                self.assertTrue(self.denied(c + "tmux kill-server", self.LANE))
                self.assertFalse(self.denied(c + "tmux -L own kill-server", self.LANE))

    def test_safe_path_keeps_the_checks(self):
        self.assertTrue(self.denied("tmux kill-server", dict(self.LANE, PYTHONSAFEPATH="1")))

    def test_no_lane_no_extra_checks(self):
        # a person's own Claude session with the plugin keeps the dialog shapes only
        for cmd in ("tmux kill-server", "S=/tmp/rmgate/q; rm -rf $S/$RMGATE_K/build"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.denied(cmd, self.LANE))
                self.assertFalse(self.denied(cmd, {}))

    def test_kill_switch(self):
        self.assertFalse(self.denied("tmux kill-server", dict(self.LANE, FLEET_RM_DIALOG_GATE="off")))


def best_cpu_per_call(fn, batches=5, calls=40):
    """Lowest CPU seconds per call over several batches of calls."""
    best = None
    for _ in range(batches):
        t = time.process_time()
        for _ in range(calls):
            fn()
        per = (time.process_time() - t) / calls
        best = per if best is None else min(best, per)
    return best


if __name__ == "__main__":
    unittest.main()
