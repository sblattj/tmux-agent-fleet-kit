#!/usr/bin/env python3
"""Issue #1209: lib/fleet_secret_env.py on its own: which names a keys file exports, the settings and their mistakes, the
names kept for a file that can't be read, and that the kit's background processes drop them. Made-up names and values."""
import os
import sys
import tempfile
import unittest

for k in [k for k in os.environ if k.startswith("FLEET_")]:
    del os.environ[k]
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
sys.dont_write_bytecode = True
import fleet_cred_env as cred  # noqa: E402
import fleet_roles  # noqa: E402
import fleet_secret_env as se  # noqa: E402


class Names(unittest.TestCase):
    def test_forms(self):
        text = "\n".join(["export A_ONE=x B_TWO='y z'", "  export C_THREE", "export D_FOUR=\"$(cat <<E", "typeset -x E_FIVE=1",
                          "declare -gx F_SIX=1", "typeset -g NOT_1=1", "set -gx G_SEVEN v", "set -x H_EIGHT v", "PLAIN=1",
                          "# export NOT_2=1", "export I_NINE=1; echo NOT_3", "export J_TEN=a # NOT_4", "echo export NOT_5=1"])
        self.assertEqual(se.exported_names(text), ["A_ONE", "B_TWO", "C_THREE", "D_FOUR", "E_FIVE", "F_SIX", "G_SEVEN",
                                                   "H_EIGHT", "I_NINE", "J_TEN"])

    def test_plain_lines_count_in_an_env_file(self):
        self.assertEqual(se.exported_names("A_ONE=1\n", every=True), ["A_ONE"])
        self.assertEqual(se.exported_names("set -a\nA_ONE=1\n"), ["A_ONE"])
        self.assertEqual(se.exported_names("A_ONE=1\n"), [])

    def test_never(self):
        for n in ("PATH", "HOME", "FLEET_STATE", "TMUX_TMPDIR", "ZDOTDIR", "BASH_ENV", "LC_ALL"):
            self.assertFalse(se.usable(n), n)
        self.assertTrue(se.usable("ACME_API_KEY"))


class Setting(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="fleetsecpy.")
        self.addCleanup(d.cleanup)
        self.d = os.path.realpath(d.name)
        os.environ.update(FLEET_CONFIG_DIR=self.d, FLEET_STATE=self.d)
        self.keys = os.path.join(self.d, "keys.sh")
        self.write(self.keys, "export ACME_A=value-1\nexport ACME_B=value-2\nexport PATH=/x\n")

    def write(self, p, text):
        with open(p, "w") as f:
            f.write(text)

    def toml(self, *lines):
        self.write(os.path.join(self.d, "roles.toml"), "\n".join(lines) + "\n")

    def table(self, *more):
        self.toml("[secret_env]", 'files = ["%s"]' % self.keys, *more)

    def test_no_file_no_table_off(self):
        self.assertFalse(se.plan("worker", "/", [])["on"])
        self.toml("[secret_env_give]", 'auth = ["ACME_A"]')
        self.assertFalse(se.plan("worker", "/", [])["on"])
        self.table('mode = "off"')
        p = se.plan("worker", "/", ["ACME_A"])
        self.assertEqual((p["on"], p["drop"], len(p["warn"])), (False, [], 1))
        self.assertEqual(cred.unset_args(), ["-u", "CLAUDE_CODE_OAUTH_TOKEN"])

    def test_plan(self):
        self.table('names = ["ACME_C", "ACME_A"]', 'keep = ["ACME_B"]')
        p = se.plan("worker", "/", ["ACME_C"])
        self.assertEqual((p["drop"], p["given"], p["warn"]), (["ACME_A"], ["ACME_C"], []))

    def test_a_folder_is_that_folder(self):
        for n in ("shop", "shop/sub", "shopping"):
            os.makedirs(os.path.join(self.d, n), exist_ok=True)
        self.table("[secret_env_give]", '"%s/shop" = ["ACME_A"]' % self.d)
        given = {n: se.plan("worker", os.path.join(self.d, n), [])["given"] for n in ("shop", "shop/sub", "shopping", ".")}
        self.assertEqual(given, {"shop": ["ACME_A"], "shop/sub": ["ACME_A"], "shopping": [], ".": []})

    def test_mistakes_are_errors(self):
        for bad in ('names = "ACME_A"', 'names = ["not a name"]', 'files = ["relative.sh"]', 'mode = "no"', "x = 1",
                    '[secret_env_give]\nnobody = ["ACME_A"]', '[secret_env_give]\nauth = "ACME_A"'):
            self.toml("[secret_env]", bad)
            with self.assertRaises(se.SecretEnvError, msg=bad):
                se.plan("worker", "/", [])
        self.toml("[secret_envs]", 'names = ["ACME_A"]')
        with self.assertRaises(se.SecretEnvError):
            se.plan("worker", "/", [])

    def test_the_mcp_deny_check_knows_the_table(self):
        def found(row):
            return fleet_roles._mcp_deny_findings("[secret_env_give]\n%s\n" % row)[1]
        for row in ('worker = ["ACME_A"]', 'default = ["ACME_A", "ACME_B"]', '"~/work/my.shop" = ["ACME_A"]'):
            self.assertEqual(found(row), [], row)
        for row in ('worker = ["github"]', 'default = ["ACME_A", "my-server"]', 'a.b = ["github"]'):  # still may be its list
            self.assertTrue(found(row), row)

    def test_a_file_that_cannot_be_read(self):
        self.table()
        se.plan("worker", "/", [])
        with open(os.path.join(self.d, "secret-env-names.json")) as f:
            kept = f.read()
        self.assertIn("ACME_A", kept)
        self.assertNotIn("value-1", kept)
        self.write(self.keys, "\0GITCRYPT\0locked")
        p = se.plan("worker", "/", [])
        self.assertEqual(p["drop"], ["ACME_A", "ACME_B"])
        self.assertIn("last time", p["warn"][0])
        os.unlink(self.keys)
        self.assertEqual(se.plan("worker", "/", [])["drop"], ["ACME_A", "ACME_B"])

    def test_background_processes(self):
        self.table("[secret_env_give]", 'default = ["ACME_A"]')
        self.assertEqual(cred.clean({"ACME_A": "1", "ACME_B": "1", "OTHER": "1"}), {"OTHER": "1"})
        self.assertEqual(cred.carried({"ACME_B", "OTHER"}), ["ACME_B"])


if __name__ == "__main__":
    unittest.main()
