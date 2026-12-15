#!/usr/bin/env python3
"""`fleet doctor install` checks the rules copy against the names saved in rules.env, not the environment (issue #822).

Reported as an `edited` rules false positive for a two-word FLEET_HUMAN (a name with a space). The space was not the
cause: a two-word name renders and compares clean. Doctor took a non-empty FLEET_HUMAN, FLEET_DECIDE or FLEET_ROUTE
from the environment over rules.env, while `fleet update` renders the copy with the saved names (#540). So a pane
whose environment holds another name (a stale one in the fleet tmux server, or the first word only) made an untouched
copy look `edited`. Now doctor renders with the saved names (the environment fills only a key rules.env lacks) and
names the differing keys in the item's detail.

Every case installs with the real install/claude.sh (stub claude) into its own temp HOME, then runs the real
`bin/fleet doctor install --json`. The real HOME is never read. Names are made up.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

SRC = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
NAME = "Pat Example"
DROP = ("FLEET_", "CLAUDE_", "XDG_", "CODEX_", "OPENCODE_", "KIRO_")


def clean_env(home, tmp):
    env = {k: v for k, v in os.environ.items() if not k.startswith(DROP) and k not in ("BASH_ENV", "TMUX", "TMUX_PANE")}
    stubs = os.path.join(tmp, "stubs")
    env.update(HOME=home, PATH=stubs + os.pathsep + env.get("PATH", ""), FLEET_STATE=os.path.join(tmp, "state"),
               XDG_CONFIG_HOME=os.path.join(home, ".config"), FLEET_PREFIX=os.path.join(home, ".local"),
               FLEET_AGY_HOME=os.path.join(home, ".gemini"), FLEET_AGY_BIN="/nonexistent", FLEET_CDP_INSTALL="0")
    return env


class DoctorRulesEnvMismatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = os.path.realpath(tempfile.mkdtemp(prefix="fleet-test-doctor-envmis."))
        home = os.path.join(cls.base, "home")
        os.makedirs(os.path.join(home, ".claude"))
        os.makedirs(os.path.join(cls.base, "stubs"))
        os.makedirs(os.path.join(cls.base, "state"))
        shutil.copy(os.path.join(SRC, "test", "stubs", "claude-plugin"), os.path.join(cls.base, "stubs", "claude"))
        env = clean_env(home, cls.base)
        env["FLEET_HUMAN"] = NAME
        p = subprocess.run(["bash", os.path.join(SRC, "install", "claude.sh"), "--prefix", env["FLEET_PREFIX"],
                            "--no-desks"], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, universal_newlines=True, timeout=120)
        if p.returncode != 0:
            shutil.rmtree(cls.base, True)
            raise AssertionError("install/claude.sh failed:\n" + p.stdout)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, True)

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="fleet-test-doctor-envmis-case."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ("home", "stubs", "state"):
            shutil.copytree(os.path.join(self.base, d), os.path.join(self.tmp, d), symlinks=True)
        self.home = os.path.join(self.tmp, "home")
        self.cfg = os.path.join(self.home, ".config", "fleet")
        self.md = os.path.join(self.cfg, "AGENTS.fleet.md")
        self.renv = os.path.join(self.cfg, "rules.env")

    def doctor(self, **extra):
        env = clean_env(self.home, self.tmp)
        env.update(extra)
        p = subprocess.run([os.path.join(SRC, "bin", "fleet"), "doctor", "install", "--json"], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=60)
        items = [i for i in json.loads(p.stdout)["items"] if i["kind"] == "rules"]
        self.assertEqual(len(items), 1, p.stdout + p.stderr)
        return items[0]

    # ---- the setup itself: the installer saved and rendered the two-word name
    def test_install_saved_and_rendered_the_two_word_name(self):
        with open(self.renv) as f:
            self.assertIn("FLEET_HUMAN='Pat Example'\n", f.read())
        with open(self.md) as f:
            self.assertIn(NAME, f.read())

    # ---- red on the base: the environment alone made the copy edited
    def test_env_first_word_only_is_still_copied(self):
        it = self.doctor(FLEET_HUMAN="Pat")
        self.assertEqual(it["verdict"], "copied", it)

    def test_env_other_two_word_name_is_still_copied(self):
        it = self.doctor(FLEET_HUMAN="Lee Other")
        self.assertEqual(it["verdict"], "copied", it)

    def test_env_other_desk_and_route_names_are_still_copied(self):
        self.assertEqual(self.doctor(FLEET_DECIDE="DESK2")["verdict"], "copied")
        self.assertEqual(self.doctor(FLEET_ROUTE="ROUTER2")["verdict"], "copied")

    def test_differing_env_is_named_in_the_detail(self):
        it = self.doctor(FLEET_HUMAN="Pat", FLEET_ROUTE="ROUTER2")
        detail = it.get("detail") or ""
        self.assertIn("FLEET_HUMAN", detail, it)
        self.assertIn("FLEET_ROUTE", detail, it)
        self.assertNotIn("FLEET_DECIDE", detail, it)
        self.assertNotIn("Pat", detail, it)  # key names only, never the values

    # ---- controls: pass on the base and after
    def test_env_unset_is_copied(self):
        it = self.doctor()
        self.assertEqual(it["verdict"], "copied", it)
        self.assertNotIn("FLEET_", it.get("detail") or "")

    def test_env_equal_is_copied(self):
        it = self.doctor(FLEET_HUMAN=NAME)
        self.assertEqual(it["verdict"], "copied", it)
        self.assertNotIn("FLEET_", it.get("detail") or "")

    def test_hand_edited_copy_is_edited(self):
        with open(self.md, "a") as f:
            f.write("a line added by hand\n")
        self.assertEqual(self.doctor()["verdict"], "edited")
        self.assertEqual(self.doctor(FLEET_HUMAN=NAME)["verdict"], "edited")

    def test_hand_edited_copy_is_edited_with_a_differing_env(self):
        with open(self.md, "a") as f:
            f.write("a line added by hand\n")
        self.assertEqual(self.doctor(FLEET_HUMAN="Pat")["verdict"], "edited")

    def test_older_header_is_stale(self):
        with open(self.md) as f:
            text = f.read()
        first, rest = text.split("\n", 1)
        with open(self.md, "w") as f:
            f.write(first.replace("AGENTS.fleet.md v", "AGENTS.fleet.md v0.0.1-old-", 1) + "\n" + rest)
        self.assertEqual(self.doctor()["verdict"], "stale")

    def test_key_missing_from_rules_env_comes_from_the_env(self):
        # rules.env without FLEET_HUMAN: the environment still fills it, as the installers do
        with open(self.renv) as f:
            lines = [l for l in f if not l.startswith("FLEET_HUMAN=")]
        with open(self.renv, "w") as f:
            f.writelines(lines)
        self.assertEqual(self.doctor(FLEET_HUMAN=NAME)["verdict"], "copied")
        self.assertEqual(self.doctor()["verdict"], "edited")  # the default name would render differently

    def test_saved_name_in_other_shell_forms_is_copied(self):
        for form in ("FLEET_HUMAN=Pat\\ Example", 'FLEET_HUMAN="Pat Example"', "export FLEET_HUMAN='Pat Example'",
                     "FLEET_HUMAN=$'Pat Example'"):
            with open(self.renv) as f:
                lines = [l for l in f if "FLEET_HUMAN=" not in l]
            with open(self.renv, "w") as f:
                f.writelines(lines + [form + "\n"])
            self.assertEqual(self.doctor()["verdict"], "copied", form)
            self.assertEqual(self.doctor(FLEET_HUMAN="Pat")["verdict"], "copied", form)


if __name__ == "__main__":
    unittest.main(verbosity=2)
