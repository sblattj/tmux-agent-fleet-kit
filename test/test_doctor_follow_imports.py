#!/usr/bin/env python3
"""`fleet doctor install` follows nested @imports in ~/.claude/CLAUDE.md to find the fleet rules import (issue #578).

Claude Code loads an @path line in CLAUDE.md and, from there, the @path lines of every imported file, up to 5 hops,
each relative path taken from the file that holds it. A CLAUDE.md that reaches AGENTS.fleet.md through another file
loads the rules, so doctor must not call the import missing. Controls: a direct import passes, a missing import
still fails, an import cycle and a chain deeper than 5 hops end (and the over-deep one stays missing). Every case runs
the real `bin/fleet doctor install --json` in its own temp HOME; the real HOME is never read.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

SRC = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
ITEM = "CLAUDE.md fleet rules import"


class DoctorFollowsImports(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="fleet-test-doctor-imports."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.cfg = os.path.join(self.home, ".config", "fleet")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(self.cfg)
        self.rules = os.path.join(self.cfg, "AGENTS.fleet.md")
        with open(self.rules, "w") as f:
            f.write("rules\n")
        self.line = "@~/.config/fleet/AGENTS.fleet.md"
        self.write(".config/fleet/installed/claude", "")  # install/claude.sh's marker: the kit is in use for Claude

    def write(self, rel, text):
        p = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def scope(self, scope):
        self.write(".config/fleet/rules.env", "FLEET_RULES_SCOPE=%s\n" % scope)

    def doctor(self):
        env = {k: v for k, v in os.environ.items()
               if not (k.startswith("FLEET_") or k.startswith("CLAUDE_") or k.startswith("XDG_"))}
        env.update(HOME=self.home, FLEET_STATE=os.path.join(self.tmp, "state"),
                   XDG_CONFIG_HOME=os.path.join(self.home, ".config"), FLEET_PREFIX=os.path.join(self.home, ".local"),
                   FLEET_AGY_HOME=os.path.join(self.home, ".gemini"), FLEET_AGY_BIN="/nonexistent",
                   FLEET_CDP_INSTALL="0")
        p = subprocess.run([os.path.join(SRC, "bin", "fleet"), "doctor", "install", "--json"], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        items = [i for i in json.loads(p.stdout)["items"] if i["kind"] == "import" and i["name"] == ITEM]
        self.assertEqual(len(items), 1, p.stdout + p.stderr)
        return items[0]

    # ---- global scope: the import must be found
    def test_direct_import_ok(self):
        self.write(".claude/CLAUDE.md", "# mine\n%s\n" % self.line)
        self.assertEqual(self.doctor()["verdict"], "ok")

    def test_nested_import_ok(self):
        self.write(".claude/CLAUDE.md", "# mine\n@~/notes/base.md\n")
        self.write("notes/base.md", "# base\n@~/notes/fleet.md\n")
        self.write("notes/fleet.md", "%s\n" % self.line)
        it = self.doctor()
        self.assertEqual(it["verdict"], "ok", it)
        self.assertIn("fleet.md", it["detail"] or "")

    def test_nested_relative_import_ok(self):
        # a relative @path is taken from the file that holds it, not from CLAUDE.md
        self.write(".claude/CLAUDE.md", "@~/notes/sub/base.md\n")
        self.write("notes/sub/base.md", "@../fleet.md\n")
        self.write("notes/fleet.md", "%s\n" % self.line)
        self.assertEqual(self.doctor()["verdict"], "ok")

    def test_nested_import_through_symlinked_claude_md_ok(self):
        # a symlinked CLAUDE.md is "managed": base reported it missing even though an import loads the rules
        real = self.write("dots/claude.md", "@~/dots/agents.md\n")
        self.write("dots/agents.md", "%s\n" % self.line)
        os.symlink(real, os.path.join(self.home, ".claude", "CLAUDE.md"))
        self.assertEqual(self.doctor()["verdict"], "ok")

    def test_five_hops_ok(self):
        self.write(".claude/CLAUDE.md", "@~/c/1.md\n")
        for n in range(1, 5):
            self.write("c/%d.md" % n, "@~/c/%d.md\n" % (n + 1))
        self.write("c/5.md", "%s\n" % self.line)
        self.assertEqual(self.doctor()["verdict"], "ok")

    def test_nested_import_is_the_claude_footprint(self):
        # no install marker: the nested import alone shows the kit is in use for Claude, so the import is checked
        os.remove(os.path.join(self.cfg, "installed", "claude"))
        self.write(".claude/CLAUDE.md", "@~/notes/base.md\n")
        self.write("notes/base.md", "@~/notes/fleet.md\n")
        self.write("notes/fleet.md", "%s\n" % self.line)
        self.assertEqual(self.doctor()["verdict"], "ok")

    # ---- controls: still missing, and always terminates
    def test_missing_import_still_missing(self):
        self.write(".claude/CLAUDE.md", "@~/notes/base.md\n@~/notes/gone.md\n")
        self.write("notes/base.md", "# nothing about the fleet here\n")
        self.assertEqual(self.doctor()["verdict"], "missing")

    def test_cycle_terminates_missing(self):
        self.write(".claude/CLAUDE.md", "@~/c/a.md\n")
        self.write("c/a.md", "@~/c/b.md\n")
        self.write("c/b.md", "@~/c/a.md\n@~/.claude/CLAUDE.md\n")
        self.assertEqual(self.doctor()["verdict"], "missing")

    def test_over_deep_chain_terminates_missing(self):
        # six hops: past Claude Code's limit of five, so the rules are not loaded and doctor must say so
        self.write(".claude/CLAUDE.md", "@~/c/1.md\n")
        for n in range(1, 6):
            self.write("c/%d.md" % n, "@~/c/%d.md\n" % (n + 1))
        self.write("c/6.md", "%s\n" % self.line)
        self.assertEqual(self.doctor()["verdict"], "missing")

    def test_unreadable_import_skipped(self):
        self.write(".claude/CLAUDE.md", "@~/c/dir\n@~/c/ok.md\n")
        os.makedirs(os.path.join(self.home, "c", "dir"))
        self.write("c/ok.md", "%s\n" % self.line)
        self.assertEqual(self.doctor()["verdict"], "ok")

    # ---- lanes scope: a nested import is a leftover the user must remove
    def test_lanes_scope_nested_import_stale(self):
        self.scope("lanes")
        self.write(".claude/CLAUDE.md", "@~/notes/base.md\n")
        self.write("notes/base.md", "@~/notes/fleet.md\n")
        fleet = self.write("notes/fleet.md", "%s\n" % self.line)
        it = self.doctor()
        self.assertEqual(it["verdict"], "stale", it)
        self.assertEqual(it["path"], fleet)

    def test_lanes_scope_clean_ok(self):
        self.scope("lanes")
        self.write(".claude/CLAUDE.md", "@~/notes/base.md\n")
        self.write("notes/base.md", "# nothing\n")
        self.assertEqual(self.doctor()["verdict"], "ok")


if __name__ == "__main__":
    unittest.main()
