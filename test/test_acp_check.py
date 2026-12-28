"""Issue #299: the ACP env check (lib/fleet_acp_check.py): every miss from evaluate(), the policy canary the host
reports (lib/fleet_acp_perm.canary), this start's perm rows, the kiro allow-all preset."""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_acp_check as C  # noqa: E402
import fleet_acp_perm as P  # noqa: E402


def cfg(cli="claude", role="worker", **kw):
    c = {"name": "L", "cli": cli, "role": role}
    if cli == "claude":
        c["meta"] = {"claudeCode": {"options": {"disallowedTools": ["AskUserQuestion"]}}}
    c.update(kw)
    return c


def status(c, **kw):
    s = {"ok": True, "state": "ready", "sessionId": "s1", "configErrors": [], "startedAt": 100.0,
         "permCanary": P.canary(c), "observedMode": C.MODE.get(c.get("cli"))}
    s.update(kw)
    return s


class Evaluate(unittest.TestCase):
    def test_claude_policy_on_passes(self):
        c = cfg()
        self.assertEqual(C.evaluate(status(c), c, []), [])

    def test_claude_policy_off_fails(self):
        # the acceptance: the same lane with its policy not approving the rm canary fails
        for off in (cfg(role=""), cfg(role="nope"), cfg(perm={"deny": [r"rm -rf"]})):
            m = C.evaluate(status(off), off, [])
            self.assertTrue(any(x.startswith("perm-policy=reject") for x in m), (off, m))

    def test_host_without_policy_fails_closed(self):
        c = cfg()
        s = status(c)
        del s["permCanary"]  # a host from before #299 / #292
        self.assertIn("perm-policy=none", C.evaluate(s, c, []))

    def test_dead_host(self):
        self.assertEqual(C.evaluate(None, cfg(), []), ["host-dead"])
        self.assertEqual(C.evaluate({"ok": False}, cfg(), []), ["host-dead"])

    def test_no_session_and_state(self):
        c = cfg()
        m = C.evaluate(status(c, sessionId=None, state="starting"), c, [])
        self.assertIn("no-session", m)
        self.assertIn("state=starting", m)

    def test_claude_mode_fails_closed(self):
        c = cfg()
        self.assertIn("mode=none", C.evaluate(status(c, observedMode=None), c, []))
        self.assertIn("mode=default", C.evaluate(status(c, observedMode="default"), c, []))
        # the config echo never counts
        s = status(c, observedMode=None, mode="bypassPermissions")
        self.assertIn("mode=none", C.evaluate(s, c, []))

    def test_codex_mode(self):
        c = cfg("codex")
        self.assertEqual(C.evaluate(status(c), c, []), [])
        self.assertIn("mode=read-only", C.evaluate(status(c, observedMode="read-only"), c, []))

    def test_set_mode_error(self):
        c = cfg("opencode")
        self.assertEqual(C.evaluate(status(c), c, []), [])
        s = status(c, configErrors=[{"configId": "mode", "value": "fleet-worker", "error": {"code": 1}}])
        self.assertIn("set_mode-error", C.evaluate(s, c, []))
        s = status(c, configErrors=[{"mode": "x", "error": {}}])
        self.assertIn("set_mode-error", C.evaluate(s, c, []))
        s = status(c, configErrors=[{"configId": "model", "value": "m", "error": {}}])
        self.assertEqual(C.evaluate(s, c, []), [])

    def test_probe_passes_on_reject_with_its_allowlist(self):
        # issue #318: a claude probe over ACP proves the opposite canary (rejected) and carries its tools allowlist
        opts = {"disallowedTools": ["AskUserQuestion"], "tools": ["Read", "Grep", "Glob", "WebFetch"], "strictMcpConfig": True}
        c = cfg(role="probe", meta={"claudeCode": {"options": opts}})
        self.assertEqual(C.evaluate(status(c), c, []), [])

    def test_probe_fails_without_its_allowlist(self):
        base = {"disallowedTools": ["AskUserQuestion"], "tools": ["Read", "Grep", "Glob", "WebFetch"], "strictMcpConfig": True}
        for opts in ({k: v for k, v in base.items() if k != "tools"}, dict(base, tools=["Read", "Bash"]),
                     {k: v for k, v in base.items() if k != "strictMcpConfig"}):
            c = cfg(role="probe", meta={"claudeCode": {"options": opts}})
            self.assertIn("probe-tools", C.evaluate(status(c), c, []), opts)

    def test_probe_fails_when_its_policy_approves(self):
        opts = {"disallowedTools": ["AskUserQuestion"], "tools": ["Read", "Grep", "Glob", "WebFetch"], "strictMcpConfig": True}
        c = cfg(role="probe", meta={"claudeCode": {"options": opts}})
        allow = dict(P.canary(cfg()))  # a worker's canary: allow_once
        m = C.evaluate(status(c, permCanary=allow), c, [])
        self.assertTrue(any(x.startswith("probe-perm-policy=allow") for x in m), m)

    def test_ask_user_question(self):
        c = cfg(meta=None)
        self.assertIn("AskUserQuestion-allowed", C.evaluate(status(c), c, []))

    def test_unexpected_requests(self):
        c = cfg()
        ok = {"t": 101, "verdict": "allow", "downgrade": False, "timedOut": False, "noOption": False}
        self.assertEqual(C.evaluate(status(c), c, [ok]), [])
        bad = [dict(ok, timedOut=True), dict(ok, noOption=True), dict(ok, downgrade=True)]
        self.assertIn("unexpected-requests=3", C.evaluate(status(c), c, bad + [ok]))

    def test_kiro_preset(self):
        c = cfg("kiro")
        self.assertIn("preset=allow-all", C.evaluate(status(c), c, [], preset_ok=False))
        self.assertEqual(C.evaluate(status(c), c, [], preset_ok=True), [])


class Files(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="acp-check-")
        os.makedirs(os.path.join(self.st, "acp"))
        self.old = os.environ.get("FLEET_STATE")
        os.environ["FLEET_STATE"] = self.st

    def tearDown(self):
        if self.old is None:
            os.environ.pop("FLEET_STATE", None)
        else:
            os.environ["FLEET_STATE"] = self.old

    def test_perm_rows_this_start_only(self):
        rows = [{"t": 50, "sessionId": "s1", "timedOut": True},  # an earlier start: a reopen must not fail on it
                {"t": 150, "sessionId": "old", "timedOut": True},  # another session
                {"t": 160, "sessionId": "s1", "noOption": True}]
        with open(os.path.join(self.st, "acp", "L.perm.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
            f.write("not json\n")
        got = C.perm_rows("L", 100, "s1")
        self.assertEqual([r["t"] for r in got], [160])

    def test_kiro_preset_file(self):
        h = os.path.join(self.st, "kh")
        self.assertFalse(C.kiro_preset({"kiroHome": h}))
        os.makedirs(os.path.join(h, "settings"))
        p = os.path.join(h, "settings", "permissions.yaml")
        with open(p, "w") as f:
            f.write("rules: []\npolicies: []\n")
        self.assertFalse(C.kiro_preset({"kiroHome": h}))
        with open(p, "w") as f:
            f.write("rules: []\npolicies:\n  - allow-all\n")
        self.assertTrue(C.kiro_preset({"kiroHome": h}))
        self.assertTrue(C.kiro_preset({"env": {"KIRO_HOME": h}}))
        self.assertFalse(C.kiro_preset({}))

    def test_check_no_host(self):
        rec = C.check("nobody")
        self.assertEqual(rec["miss"], ["host-dead"])


class Canary(unittest.TestCase):
    def test_canary(self):
        self.assertEqual(P.canary({"role": "worker"})["pick"], "allow_once")
        self.assertEqual(P.canary({"role": "outbox"})["verdict"], "allow")
        self.assertEqual(P.canary({"role": "probe"})["verdict"], "reject")
        d = P.canary({"role": "worker", "perm": {"deny": ["rm"]}})
        self.assertEqual((d["verdict"], d["rule"]), ("reject", "deny:rm"))

    def test_flagged(self):
        self.assertEqual(P.flagged({"downgrade": True, "noOption": False}), ["downgrade"])
        self.assertEqual(P.flagged({}), [])


if __name__ == "__main__":
    unittest.main()
