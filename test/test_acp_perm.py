"""Issue #292: the ACP permission policy (lib/fleet_acp_perm.py): role policy, option pick by kind, deny rules,
timeout reject, the perm.jsonl row and the fleet tick lines."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fleet_acp_perm as P  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402

CLAUDE_OPTS = [{"optionId": "allow_always", "name": "Always", "kind": "allow_always"},
               {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
               {"optionId": "reject", "name": "Reject", "kind": "reject_once"}]
CODEX_OPTS = [{"optionId": "approved-for-session", "kind": "allow_always"},
              {"optionId": "approved-execpolicy-amendment", "kind": "allow_always"},
              {"optionId": "approved", "kind": "allow_once"},
              {"optionId": "abort", "kind": "reject_once"}]
KIRO_OPTS = [{"optionId": "always-accept", "kind": "allow_always"}, {"optionId": "accept"},
             {"optionId": "reject"}]


def req(title="rm -rf /work/demo/sub/*", kind="execute", raw=None, opts=None):
    return {"sessionId": "s1", "toolCall": {"toolCallId": "tc1", "title": title, "kind": kind,
                                            "rawInput": raw if raw is not None else {"command": title}},
            "options": CLAUDE_OPTS if opts is None else opts}


class Base(unittest.TestCase):
    def setUp(self):
        self.st = tempfile.mkdtemp(prefix="acp-perm-")

    def rows(self, name):
        with open(os.path.join(self.st, "acp", name + ".perm.jsonl")) as f:
            return [json.loads(x) for x in f]

    def run_one(self, cfg, params, name="lane", **kw):
        return P.handle(cfg, name, params, state=self.st, **kw)


class TestPolicy(Base):
    def test_approve_roles_pick_allow_once_never_always(self):
        for role in ("worker", "pr-loop", "route", "decide", "watch", "learn", "listen", "browse", "auth"):
            r = self.run_one({"role": role, "cli": "claude"}, req(), name=role)
            self.assertEqual(r, {"outcome": {"outcome": "selected", "optionId": "allow"}}, role)

    def test_codex_never_picks_execpolicy_amendment(self):
        r = self.run_one({"role": "worker", "cli": "codex"}, req(opts=CODEX_OPTS))
        self.assertEqual(r["outcome"]["optionId"], "approved")

    def test_kiro_ids_without_kind_fall_back_on_id(self):
        r = self.run_one({"role": "worker", "cli": "kiro"}, req(opts=KIRO_OPTS))
        self.assertEqual(r["outcome"]["optionId"], "accept")
        r = self.run_one({"role": "probe", "cli": "kiro"}, req(opts=KIRO_OPTS))
        self.assertEqual(r["outcome"]["optionId"], "reject")

    def test_claude_agent_acp_live_ids(self):
        """claude-agent-acp 0.112.0 as seen live: allow-once, allow-with-updates (allow_always), reject."""
        live = [{"optionId": "allow-with-updates", "kind": "allow_always"}, {"optionId": "allow-once", "kind": "allow_once"},
                {"optionId": "reject", "kind": "reject_once"}]
        self.assertEqual(self.run_one({"role": "worker", "cli": "claude"}, req(opts=live))["outcome"]["optionId"],
                         "allow-once")
        no_kind = [{"optionId": "allow-with-updates"}, {"optionId": "allow-once"}, {"optionId": "reject"}]
        self.assertEqual(self.run_one({"role": "worker", "cli": "claude"}, req(opts=no_kind))["outcome"]["optionId"],
                         "allow-once")

    def test_only_always_offered_is_cancelled_and_flagged(self):
        r = self.run_one({"role": "worker", "cli": "claude"}, req(opts=[CLAUDE_OPTS[0]]))
        self.assertEqual(r, {"outcome": {"outcome": "cancelled"}})
        self.assertTrue(self.rows("lane")[-1]["noOption"])

    def test_probe_rejects(self):
        r = self.run_one({"role": "probe", "cli": "claude"}, req("Write /tmp/x", "edit"))
        self.assertEqual(r["outcome"]["optionId"], "reject")
        self.assertEqual(self.rows("lane")[-1]["rule"], "role:probe reject")

    def test_unknown_or_missing_role_fails_closed(self):
        self.assertEqual(self.run_one({"role": "bogus"}, req())["outcome"]["optionId"], "reject")
        self.assertEqual(self.run_one({}, req())["outcome"]["optionId"], "reject")

    def test_outbox_verbs_per_role(self):
        """#503: DECIDE previews, approves and records, OUTBOX sends, every other role does none of the four."""
        verbs = {"preview", "approve", "mark-sent", "send"}
        denied = {"decide": {"send"}, "outbox": verbs - {"send"}}
        for role in P.APPROVE_ROLES:
            for verb in sorted(verbs):
                want = "reject" if verb in denied.get(role, verbs) else "allow"
                for cmd in ("fleet outbox %s 3", "/opt/kit/bin/tafk  outbox %s 3 --version v", "cd /w && fleet outbox %s 3",
                            "bash -lc 'fleet outbox %s 3'"):
                    got = self.run_one({"role": role, "cli": "claude"}, req("run", raw={"command": cmd % verb}))
                    self.assertEqual(got["outcome"]["optionId"], want, (role, cmd % verb))
            self.assertEqual(self.run_one({"role": role, "cli": "claude"}, req("fleet outbox status"))
                             ["outcome"]["optionId"], "allow")

    def test_outbox_verbs_in_a_file_are_not_a_command(self):
        text = {"file_path": "/w/a.md", "content": "fleet outbox send 3"}
        for role, want in (("worker", "allow"), ("probe", "reject")):
            got = self.run_one({"role": role, "cli": "claude"}, req("Write a.md", "edit", raw=text))
            self.assertEqual(got["outcome"]["optionId"], want)

    def test_outbox_guard(self):
        cfg = {"role": "outbox", "cli": "claude"}
        self.assertEqual(self.run_one(cfg, req("fleet outbox add 3 --chat c"))["outcome"]["optionId"], "allow")
        self.assertEqual(self.run_one(cfg, req("grep sendmail outbox.json"))["outcome"]["optionId"], "allow")

    def test_deny_rules_beat_allow(self):
        cfg = {"role": "worker", "cli": "agy", "perm": {"deny": [r"git\s+push", "(bad"]}}
        r = self.run_one(cfg, req("git push origin main"))
        self.assertEqual(r["outcome"]["optionId"], "reject")
        self.assertEqual(self.rows("lane")[-1]["rule"], r"deny:git\s+push")
        self.assertEqual(self.run_one(cfg, req("git status"))["outcome"]["optionId"], "allow")

    def test_no_reject_option_cancels(self):
        r = self.run_one({"role": "probe"}, req(opts=[CLAUDE_OPTS[1]]))
        self.assertEqual(r, {"outcome": {"outcome": "cancelled"}})

    def test_decider_error_rejects(self):
        def boom(cfg, params):
            raise RuntimeError("x")
        r = self.run_one({"role": "worker"}, req(), decider=boom)
        self.assertEqual(r["outcome"]["optionId"], "reject")


class TestLogAndFlags(Base):
    def test_row_fields(self):
        self.run_one({"role": "worker", "cli": "claude"}, req())
        r = self.rows("lane")[0]
        for k in ("t", "sessionId", "tool", "title", "options", "pick", "rule"):
            self.assertIn(k, r)
        self.assertEqual((r["sessionId"], r["tool"], r["pick"], r["downgrade"], r["timedOut"]),
                         ("s1", "execute", "allow", False, False))
        self.assertEqual(r["options"][0], ["allow_always", "allow_always"])

    def test_downgrade_default_by_cli_and_override(self):
        self.run_one({"role": "worker", "cli": "kiro"}, req(opts=KIRO_OPTS), name="k")
        self.assertTrue(self.rows("k")[0]["downgrade"])
        self.run_one({"role": "worker", "cli": "kiro", "perm": {"expected": True}}, req(), name="k2")
        self.assertFalse(self.rows("k2")[0]["downgrade"])
        self.run_one({"role": "worker", "cli": "claude", "perm": {"expected": False}}, req(), name="c")
        self.assertTrue(self.rows("c")[0]["downgrade"])

    def test_timeout_rejects_and_flags(self):
        def slow(cfg, params):
            time.sleep(2)
            return {"verdict": "allow", "rule": "late"}
        t0 = time.time()
        r = self.run_one({"role": "worker", "cli": "claude", "perm": {"timeout": 0.3}}, req(), decider=slow)
        self.assertLess(time.time() - t0, 1.5)
        self.assertEqual(r["outcome"]["optionId"], "reject")
        row = self.rows("lane")[0]
        self.assertTrue(row["timedOut"])
        self.assertIn("timeout", row["rule"])

    def test_tick_lines(self):
        self.run_one({"role": "worker", "cli": "claude"}, req(), name="quiet")
        self.run_one({"role": "worker", "cli": "codex"}, req(opts=CODEX_OPTS), name="cx")
        lines = P.tick_lines(self.st)
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("WARN acp perm cx: 1 request(s) its CLI config should have made "
                                            "unnecessary (downgrade)"), lines[0])
        self.assertEqual(P.tick_lines(self.st, window=-1), [])  # old rows age out
        out = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_acp_perm.py"), "tick", self.st],
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), lines[0])

    def test_fleet_tick_prints_the_warn_line(self):
        """Through the real entry point: bin/fleet tick on a scratch state and a private tmux dir (never the fleet's)."""
        self.run_one({"role": "worker", "cli": "codex"}, req(opts=CODEX_OPTS), name="cx")
        tmx = tempfile.mkdtemp(prefix="acp-perm-tmux-")
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "FLEET_NAME")}
        no_host_tick(env, tmx)  # #383
        env.update({"FLEET_STATE": self.st, "TMUX_TMPDIR": tmx, "FLEET_TICK_NO_MESH_SCAN": "1"})
        out = subprocess.run([os.path.join(ROOT, "bin", "fleet"), "tick", "--no-hooks"], capture_output=True,
                             text=True, env=env, timeout=120).stdout
        self.assertIn("WARN acp perm cx: 1 request(s) its CLI config should have made unnecessary (downgrade)", out)


if __name__ == "__main__":
    unittest.main()
