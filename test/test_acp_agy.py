"""Issue #320: an agy lane over ACP keeps its role deny rules through the host permission policy (lib/fleet_acp_perm.py).
agy drops `permissions.deny` under ACP (#301), so the host config carries roles/<role>.agy.json's rules as perm.agyDeny
and the policy matches them on agy's own request shape (captured live from `agy acp` 1.5.22: run_command with the
command in title and rawInput.CommandLine; write_file with rawInput.Path/Content)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_acp_perm as P  # noqa: E402

AGY_OPTS = [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}]


def agy_cmd(cmd):
    raw = {"CommandLine": cmd, "WaitMsBeforeAsync": 5000, "toolSummary": "Run a command"}
    return {"sessionId": "s1", "options": AGY_OPTS,
            "toolCall": {"sessionUpdate": "tool_call", "toolCallId": "call_1", "name": "run_command", "args": raw,
                         "status": "pending", "kind": "execute", "title": cmd, "rawInput": raw}}


def agy_write(path, body):
    raw = {"Content": body, "Overwrite": True, "Path": path}
    return {"sessionId": "s1", "options": AGY_OPTS,
            "toolCall": {"sessionUpdate": "tool_call", "toolCallId": "call_2", "name": "write_file", "args": raw,
                         "status": "pending", "kind": "edit", "title": "File %s" % path,
                         "locations": [{"path": path}], "rawInput": raw}}


def role_rules(role):
    with open(os.path.join(ROOT, "roles", role + ".agy.json")) as f:
        return json.load(f)["permissions"]["deny"]


def cfg(role):
    return {"cli": "agy", "role": role, "perm": {"agyDeny": role_rules(role)}}


def agy_mcp(server, tool):
    raw = {"Arguments": {}, "ServerName": server, "ToolName": tool}
    return {"sessionId": "s1", "options": AGY_OPTS,
            "toolCall": {"sessionUpdate": "tool_call", "toolCallId": "call_3", "name": "call_mcp_tool", "args": raw,
                         "status": "pending", "kind": "execute", "title": "MCP Tool %s" % tool, "rawInput": raw}}


class AgyDeny(unittest.TestCase):
    def test_mcp_tool_call_is_not_a_command(self):
        # live agy 1.5.22 sends the fleet mesh's peer_list as kind execute: command rules must not read its title
        self.assertIsNone(P.command_of(agy_mcp("fleet", "peer_list")))
        c = {"cli": "agy", "role": "worker", "perm": {"agyDeny": ["command(*)"]}}
        self.assertEqual(P.decide(c, agy_mcp("fleet", "peer_list"))["verdict"], "allow")
        self.assertEqual(P.decide(cfg("worker"), agy_mcp("fleet", "peer_send"))["verdict"], "allow")

    def test_issue_failure_case_worker_launch_is_rejected(self):
        d = P.decide(cfg("worker"), agy_cmd("fleet launch demo goal x.txt"))
        self.assertEqual(d, {"verdict": "reject", "rule": "agy-deny:command(fleet launch)"})

    def test_worker_verbs_rejected_in_any_command_position(self):
        for cmd, rule in [("cd /w && fleet launch demo goal x.txt", "command(fleet launch)"),
                          ("/opt/kit/bin/fleet  launch demo goal x.txt", "command(fleet launch)"),
                          ("FLEET_STATE=/s tafk park demo", "command(tafk park)"),
                          ("fleet\tstop demo", "command(fleet stop)"),
                          ("echo x; fleet outbox send 3", "command(fleet outbox send)"),
                          ("bash -c 'fleet reopen demo'", "command(fleet reopen)")]:
            self.assertEqual(P.decide(cfg("worker"), agy_cmd(cmd)), {"verdict": "reject", "rule": "agy-deny:" + rule}, cmd)

    def test_worker_ordinary_commands_approved(self):
        for cmd in ["echo ok > shell.txt", "fleet ls", "fleet tick", "myfleet launch x", "fleet launcher-test",
                    "git commit -m x", "fleet outbox add 3"]:
            self.assertEqual(P.decide(cfg("worker"), agy_cmd(cmd))["verdict"], "allow", cmd)

    def test_command_rules_never_match_file_content(self):
        # a worker editing a README that names the verbs is not refused: command(...) matches execute requests only
        d = P.decide(cfg("worker"), agy_write("/w/README.md", "run fleet launch NAME goal cond.txt"))
        self.assertEqual(d["verdict"], "allow")

    def test_desk_write_file_and_git_rules(self):
        self.assertEqual(P.decide(cfg("decide"), agy_write("/w/x.md", "hi")),
                         {"verdict": "reject", "rule": "agy-deny:write_file(*)"})
        self.assertEqual(P.decide(cfg("route"), agy_cmd("git push origin main"))["rule"], "agy-deny:command(git push)")
        self.assertEqual(P.decide(cfg("route"), agy_cmd("fleet launch x goal c.txt"))["verdict"], "allow")

    def test_command_star_rejects_every_command(self):
        c = {"cli": "agy", "role": "worker", "perm": {"agyDeny": ["command(*)"]}}
        self.assertEqual(P.decide(c, agy_cmd("ls"))["rule"], "agy-deny:command(*)")
        self.assertEqual(P.decide(c, agy_write("/w/a", "b"))["verdict"], "allow")

    def test_unknown_rule_form_fails_closed(self):
        c = {"cli": "agy", "role": "worker", "perm": {"agyDeny": ["mcp(fleet_*)"]}}
        d = P.decide(c, agy_cmd("echo ok"))
        self.assertEqual(d["verdict"], "reject")
        self.assertIn("unknown agy deny rule", d["rule"])

    def test_every_role_file_parses(self):
        for f in sorted(os.listdir(os.path.join(ROOT, "roles"))):
            if f.endswith(".agy.json"):
                for r in role_rules(f[:-len(".agy.json")]):
                    P.parse_agy_rule(r)  # raises on a form the policy does not know

    def test_rules_cli_prints_the_list_and_refuses_unknown_forms(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_acp_perm.py"), "agy-rules",
                              os.path.join(ROOT, "roles", "worker.agy.json")], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), role_rules("worker"))
        d = tempfile.mkdtemp(prefix="agy-rules-")
        bad = os.path.join(d, "bad.agy.json")
        with open(bad, "w") as f:
            json.dump({"permissions": {"deny": ["command(fleet launch)", "read_file(*)"], "allow": ["command(*)"]}}, f)
        out = subprocess.run([sys.executable, os.path.join(ROOT, "lib", "fleet_acp_perm.py"), "agy-rules", bad],
                             capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("read_file(*)", out.stderr)

    def test_agy_requests_are_expected_not_a_downgrade(self):
        self.assertTrue(P.expected({"cli": "agy"}))

    def test_handle_picks_agy_ids(self):
        st = tempfile.mkdtemp(prefix="acp-agy-")
        res = P.handle(cfg("worker"), "ag", agy_cmd("fleet launch demo goal x.txt"), state=st)
        self.assertEqual(res, {"outcome": {"outcome": "selected", "optionId": "deny"}})
        res = P.handle(cfg("worker"), "ag", agy_cmd("echo ok"), state=st)
        self.assertEqual(res, {"outcome": {"outcome": "selected", "optionId": "allow"}})
        with open(os.path.join(st, "acp", "ag.perm.jsonl")) as f:
            rows = [json.loads(x) for x in f]
        self.assertEqual([(r["verdict"], r["downgrade"]) for r in rows], [("reject", False), ("allow", False)])


if __name__ == "__main__":
    unittest.main()
