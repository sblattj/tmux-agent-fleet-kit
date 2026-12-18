#!/usr/bin/env python3
"""Issue #920: `fleet skills show <name> <file>.md` prints one more file of a kit skill (the desk skill's
rare-cases.md), for a CLI with no skill dir. The file is a plain basename ending in .md in that skill's own
directory; a path, a non-.md name or a missing file is refused on stderr with exit 1. No file argument still
prints SKILL.md."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "lib", "fleet_skill_local.py")
SKILL = "running-the-decisions-desk"
SKILL_DIR = os.path.join(ROOT, "skills", SKILL)


def show(*args):
    return subprocess.run([sys.executable, SCRIPT, "show", *args], capture_output=True, text=True, timeout=60)


def read(name):
    with open(os.path.join(SKILL_DIR, name), encoding="utf-8") as f:
        return f.read()


class TestSkillShowFile(unittest.TestCase):
    def test_prints_the_named_file(self):
        p = show(SKILL, "rare-cases.md")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, read("rare-cases.md"))

    def test_plugin_name_form_too(self):
        p = show("fleet:" + SKILL, "rare-cases.md")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, read("rare-cases.md"))

    def test_no_file_still_prints_skill_md(self):
        p = show(SKILL)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, read("SKILL.md"))

    def test_refuses_a_path_a_non_md_name_and_a_missing_file(self):
        for bad in ("../SKILL.md", "sub/rare-cases.md", "..", "desk.sh", "no-such-file.md", ".md", ""):
            p = show(SKILL, bad)
            self.assertEqual(p.returncode, 1, bad)
            self.assertEqual(p.stdout, "", bad)
            self.assertIn("fleet skills show", p.stderr, bad)

    def test_the_core_names_the_command(self):
        """The desk skill's core says where rare-cases.md is, for a CLI with no skill dir."""
        self.assertIn("`fleet skills show %s rare-cases.md`" % SKILL, read("SKILL.md"))


if __name__ == "__main__":
    unittest.main()
