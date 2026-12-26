"""fleet start-cost (issue #527): the per-desk session-start cost report, without a model.

static must count each source from the tree it is pointed at (a change to a role file moves only that desk's role
column), and live must refuse an arm whose init event shows MCP servers or fleet skills it should not have. A stub
`claude` stands in for the CLI, so nothing here spends a model call.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "lib", "fleet_start_cost.py")

STUB = r'''#!/usr/bin/env python3
import json, os, sys
LEAK = False
a = sys.argv[1:]
mcp = json.loads(a[a.index("--mcp-config") + 1])["mcpServers"]
plug = a[a.index("--plugin-dir") + 1]
skills = sorted("fleet:" + n for n in os.listdir(os.path.join(plug, "skills"))) if os.path.isdir(os.path.join(plug, "skills")) else []
if LEAK:
    mcp = dict(mcp, gworkspace={})
size = 1000
if "--append-system-prompt-file" in a:
    size += len(open(a[a.index("--append-system-prompt-file") + 1]).read()) // 3
size += 100 * len(mcp) + 10 * len(skills)
if "--verbose" not in a:  # Claude Code then prints the result alone, not the list of events
    print(json.dumps({"type": "result", "subtype": "success"}))
    sys.exit(0)
print(json.dumps([
    {"type": "system", "subtype": "init", "mcp_servers": [{"name": n, "status": "connected"} for n in mcp], "skills": skills},
    {"type": "assistant", "message": {"usage": {"input_tokens": 2, "cache_creation_input_tokens": 0, "cache_read_input_tokens": size - 2}}},
    {"type": "result", "subtype": "success"}]))
'''


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def run(*args, env=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
    e.update(env or {})
    return subprocess.run([sys.executable, TOOL] + list(args), capture_output=True, text=True, env=e, timeout=120)


KIT_DIRS = ("roles", "rules", "lib", "skills", ".claude-plugin", "hooks")


def copy_kit(root, kit):
    """The kit's own dirs into a scratch kit.

    Never __pycache__ (#903): a test running at the same time writes a .pyc there through a temp file and renames it,
    so a copy that lists the temp file and then opens it gets ENOENT. The report doesn't read .pyc files.
    """
    for sub in KIT_DIRS:
        shutil.copytree(os.path.join(root, sub), os.path.join(kit, sub), ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


class CopyKit(unittest.TestCase):
    def test_a_pyc_that_vanishes_mid_copy_does_not_break_setup(self):
        # A dangling entry in __pycache__ is the race frozen: listed by the copy, gone when it is opened (#903).
        tmp = tempfile.mkdtemp(prefix="start-cost-copy-")
        try:
            src = os.path.join(tmp, "src")
            for sub in KIT_DIRS:
                os.makedirs(os.path.join(src, sub))
            with open(os.path.join(src, "lib", "fleet_x.py"), "w") as f:
                f.write("X = 1\n")
            os.makedirs(os.path.join(src, "lib", "__pycache__"))
            os.symlink(os.path.join(tmp, "gone"), os.path.join(src, "lib", "__pycache__", "fleet_x.cpython-314.pyc.4242"))
            copy_kit(src, os.path.join(tmp, "kit"))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "kit", "lib", "fleet_x.py")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class StartCost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="start-cost-test-")
        self.kit = os.path.join(self.tmp, "kit")
        copy_kit(ROOT, self.kit)
        self.stub = os.path.join(self.tmp, "claude")
        with open(self.stub, "w") as f:
            f.write(STUB)
        os.chmod(self.stub, 0o755)
        self.leaky = os.path.join(self.tmp, "claude-leaky")  # a user MCP server got through: the arm must refuse
        with open(self.leaky, "w") as f:
            f.write(STUB.replace("LEAK = False", "LEAK = True"))
        os.chmod(self.leaky, 0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def static(self, *roles):
        p = run("static", *roles, "--kit", self.kit, "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        return {r["role"]: r for r in json.loads(p.stdout)}

    def test_static_counts_each_source_from_the_tree(self):
        before = self.static("decide", "auth")
        self.assertEqual(before["decide"]["chars"]["role"], len(read(os.path.join(self.kit, "roles", "decide.md"))))
        self.assertGreater(before["decide"]["chars"]["mcp"], 1000)
        self.assertGreater(before["decide"]["chars"]["skills"], 100)
        with open(os.path.join(self.kit, "roles", "decide.md"), "a") as f:
            f.write("x" * 2600)
        after = self.static("decide", "auth")
        self.assertEqual(after["decide"]["chars"]["role"] - before["decide"]["chars"]["role"], 2600)
        self.assertEqual(after["decide"]["est"]["role"] - before["decide"]["est"]["role"], 1000)
        self.assertEqual(after["auth"], before["auth"], "another desk's row must not move")
        self.assertEqual(after["decide"]["chars"]["rules"], before["decide"]["chars"]["rules"])

    def test_only_outbox_pays_for_the_outbox_tool(self):
        rows = self.static("route", "outbox")
        self.assertGreater(rows["outbox"]["chars"]["mcp"], rows["route"]["chars"]["mcp"])

    def test_unknown_role_and_flag_are_refused(self):
        p = run("static", "nosuchdesk", "--kit", self.kit)
        self.assertEqual(p.returncode, 2)
        self.assertIn("no role file", p.stderr)
        p = run("static", "--bogus")
        self.assertEqual(p.returncode, 2)

    def test_live_deltas_per_arm(self):
        p = run("live", "auth", "--kit", self.kit, "--claude", self.stub, "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        t = json.loads(p.stdout)[0]["tokens"]
        role = len(read(os.path.join(self.kit, "roles", "auth.md")))
        rules = len(read(os.path.join(self.kit, "rules", "AGENTS.fleet.md")))
        self.assertEqual(t["role"], role // 3)
        self.assertEqual(t["rules"], (role + 1 + rules) // 3 - role // 3)
        self.assertEqual(t["mcp"], 100)
        self.assertEqual(t["skills"], 10 * len([d for d in os.listdir(os.path.join(self.kit, "skills"))
                                                if os.path.isfile(os.path.join(self.kit, "skills", d, "SKILL.md"))]))

    def test_live_refuses_an_arm_with_a_stray_mcp_server(self):
        p = run("live", "auth", "--kit", self.kit, "--claude", self.leaky)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("MCP servers", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
