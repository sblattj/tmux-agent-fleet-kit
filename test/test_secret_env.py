#!/usr/bin/env python3
"""Issue #1209: lib/fleet_secret_env.py on its own: which names a keys file exports, the settings and their mistakes, the
names kept for a file that can't be read, and that the kit's background processes drop them. Made-up names and values."""
import os
import signal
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

    def test_more_than_one_command(self):
        for text, want in (("export A_K=1; export B_K=2", "A_K B_K"), ("export A_K=1 && export B_K=2", "A_K B_K"),
                           ("A_K=1; export A_K", "A_K"), ("[ -n x ] && export A_K=1", "A_K"),
                           ("if true; then export A_K=1; fi", "A_K"), ("export A_K=1 \\\nB_K=2", "A_K B_K"),
                           ("f() { export A_K=1; }", "A_K"), ("export A_K='x\ny' B_K=\"$(echo ')' \"a b\")\" C_K=1", "A_K B_K C_K"),
                           ("cat <<E\nit's\nE\nexport A_K=1", "A_K"), ("export A_K=`echo NOT_1 NOT_2`", "A_K"),
                           ("echo 'x; y' export NOT_1=1", ""), ("NOT_1=1 make", ""), ("set -a; A_K=1; set +a", "A_K")):
            self.assertEqual(" ".join(se.exported_names(text)), want, text)

    def test_no_part_of_a_value_is_a_name(self):
        for text, every, want in (
                ("export A_K=$'it\\'s hunter2 tail'\nexport B_K=1", False, "A_K B_K"),
                ("set -a\nA_K='-----BEGIN\nMIIabc=\nQQ/x+y==\nexport NOT_1=2\n'\nB_K=1", False, "A_K B_K"),
                ('A_K="one\nMIIabc=\nNOT_1=x\n"\nB_K=it\'s\nC_K=1\n', True, "A_K B_K C_K"),
                ('A_K="{\\"k\\":\nNOT_1=2\n}"\nB_K=1', True, "A_K B_K"),
                ("export A_K='x\nexport NOT_1=2\n'\nexport B_K=1", False, "A_K B_K")):
            self.assertEqual(" ".join(se.exported_names(text, every, every)), want, text)

        for text, want in (("QQab==\nA_K=1", "A_K"), ("A_K=abc;c2VjcmV0=\nB_K=1", "A_K B_K"), ("export A_K=a tail\nB_K=1", "A_K B_K"),
                           ("B_K=it's\nA_K='-----BEGIN\nMII/x\nQQab==\n'\nC_K=1", "B_K A_K C_K"),
                           ("export A_K=1 B_K=2\nC_K=1; D_K=2\nif x; then export E_K=1; fi", "A_K B_K C_K D_K E_K")):
            self.assertEqual(sorted(se.exported_names(text, True, True)), sorted(want.split()), text)

    def test_any_value_in_an_env_file(self):
        for v in ("abcd efgh ijkl mnop", "Bearer abc", '{"a": "b"}', "-----BEGIN KEY-----MII/x==-----END KEY-----", " abc", "(x", "&x", ";x", "|x",
                  ")x", "<<x", "it's", "a#b", "$x", "`x", "$(x", "a=b=c", "aB3&NOT_1=q2", "aB3;NOT_1=q2", "\\", '"a b" c', "'a' b"):
            self.assertEqual(" ".join(se.exported_names("A_K=%s\nB_K=1\nexport C_K=%s\nD_K=1" % (v, v), True, True)), "A_K B_K C_K D_K", v)
        self.assertEqual(se.exported_names("export 'A_K=a b'\nexport \"B_K=1\" 'C_K=2'", True, True), ["A_K", "B_K", "C_K"])
        self.assertEqual(sorted(se.exported_names("export A_K B_K=2\nset -gx C_K abc==\n", True, True)), ["A_K", "B_K", "C_K"])

    def test_an_unquoted_value_in_an_env_file_gives_no_name(self):
        for v in ('{"dsn": "host=x"}', '{"dsn": "HOST=x"}', "my word=x", "my 'word=x'", "Server=h; Database=d; Password=p"):
            self.assertEqual(se.exported_names("A_K=%s\nB_K=1" % v, True, True), ["A_K", "B_K"], v)
        for text in ("A_K=1 B_K=2", "A_K=1; B_K=2", "export 'A_K=1' 'B_K=2'", "export A_K=1 b_k=2",
                     "A_K=1; export b_k=2", "a_k=$(op read x); export \"B_K=$a_k\"", "A_K=1; declare -x b_k=2"):  # a second key still counts
            self.assertEqual(sorted(n.upper() for n in se.exported_names(text, True, True)), ["A_K", "B_K"], text)

    def test_a_word_that_is_no_name_in_an_env_file(self):
        for w in ("*", "[", "'('", "'*'", "+", "'+'", "'a['"):
            for text in ("A=1\nset -x %s y\nSECRET_B=2", "A=1; set -x %s y\nSECRET_B=2"):
                self.assertEqual(se.exported_names(text % w, True, True), ["A", "SECRET_B"], w)

    def test_a_substitution_hides_no_later_key(self):
        for sub in ('op read "op://Sam\'s vault/x"', "# it's\n echo x", "cat <<E\nit's ) \"\nE\n", "echo $'it\\'s'", 'echo "$(echo ")\'")"',
                    "echo `echo \\'`", "cat <<<x"):
            for form in ("export A_K=$(%s)", 'export A_K="$(%s)"'):
                a = form % sub
                text = a + "\nexport B_K=1\n" + a.replace("A_K", "C_K") + "\nexport D_K=1"
                self.assertEqual(" ".join(se.exported_names(text)), "A_K B_K C_K D_K", text)
        self.assertEqual(se.exported_names("export A_K=$(case x in x) echo ;; esac)\nexport B_K=1"), ["A_K", "B_K"])
        self.assertEqual(se.exported_names("export A_K=$(echo\nexport B_K=1"), ["A_K", "B_K"])  # one that never ends

    def test_other_spellings(self):
        self.assertEqual(se.exported_names("function f { export A_K=1; }\nfunction g() {\nexport B_K=1\n}"), ["A_K", "B_K"])
        self.assertEqual(se.exported_names("export A_K=it's\nexport B_K=1"), ["A_K", "B_K"])  # a quote that never ends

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

    def test_a_file_it_loads(self):
        self.table()
        self.write(os.path.join(self.d, "more.sh"), "export ACME_M=1\n. '%s'\n" % self.keys)  # and back: no endless loop
        self.write(os.path.join(self.d, "x.env"), "ACME_X=1\n")
        self.write(self.keys, "export ACME_A=1\n. %s/more.sh\nset -a; source ./x.env; set +a\n" % self.d)
        p = se.plan("worker", "/", [])
        self.assertEqual((sorted(p["drop"]), p["warn"]), (["ACME_A", "ACME_M", "ACME_X"], []))
        for line in ('eval "$(acme-tool value-9)"', ". $SOMEWHERE/value-9.sh", "source /no/such/value-9", "export $(cat x)"):
            self.write(self.keys, "export ACME_A=1\n%s\n" % line)
            p = se.plan("worker", "/", [])
            self.assertEqual((p["drop"], len(p["warn"])), (["ACME_A"], 1), line)
            self.assertNotIn("value-9", p["warn"][0])

    def test_the_next_shell_is_asked_for_what_the_first_does_not_set(self):
        one, two = os.path.join(self.d, "one"), os.path.join(self.d, "two")
        for p, k in ((one, "ACME_A"), (two, "ACME_B")):
            self.write(p, '#!/bin/sh\n%s=from-%s; while [ "$1" != -c ]; do shift; done; eval "$2"\n' % (k, os.path.basename(p)))
            os.chmod(p, 0o755)
        old = os.environ.get("SHELL")
        self.addCleanup(lambda: os.environ.update(SHELL=old) if old else os.environ.pop("SHELL", None))
        self.addCleanup(os.environ.pop, "FLEET_ACCOUNT_SHELL", None)
        os.environ.update(SHELL=one, FLEET_ACCOUNT_SHELL=two)
        self.assertEqual(se.missing(["ACME_A", "ACME_B", "ACME_C"]), ["ACME_C"])
        self.assertEqual(se.fetch(["ACME_A", "ACME_B", "ACME_C"]), {"ACME_A": b"from-one", "ACME_B": b"from-two"})
        self.write(one, "#!/bin/sh\nsleep 60\n")  # one that hangs leaves the other its share
        os.environ["FLEET_SECRET_ENV_TIMEOUT"] = "6"
        self.addCleanup(os.environ.pop, "FLEET_SECRET_ENV_TIMEOUT", None)
        self.assertEqual(se.missing(["ACME_B"]), [])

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

    def test_a_loaded_file_that_is_locked_keeps_its_names(self):
        more = os.path.join(self.d, "more.sh")
        self.write(more, "export ACME_M=1\n")
        self.write(self.keys, "export ACME_A=1\n. %s\n" % more)
        self.table()
        se.plan("worker", "/", [])
        self.write(more, "\0GITCRYPT\0locked")
        for _ in range(2):  # the second start must not have forgotten them either
            p = se.plan("worker", "/", [])
            self.assertEqual((sorted(p["drop"]), len(p["warn"])), (["ACME_A", "ACME_M"], 1))
            self.assertIn("more.sh, which can't be read now: holding back", p["warn"][0])
        os.unlink(os.path.join(self.d, "secret-env-names.json"))
        self.assertIn("are not held back", se.plan("worker", "/", [])["warn"][0])
        with self.assertRaises(se.SecretEnvError):
            se.every_secret(strict=True)
        self.assertEqual(se.every_secret(), ["ACME_A"])

    def test_a_pipe_as_keys_file_does_not_hang(self):
        self.table()
        se.plan("worker", "/", [])
        os.unlink(self.keys)
        os.mkfifo(self.keys)
        signal.alarm(20)
        self.addCleanup(signal.alarm, 0)
        p = se.plan("worker", "/", [])
        self.assertEqual(p["drop"], ["ACME_A", "ACME_B"])
        self.assertIn("not a plain file", p["warn"][0])

    def test_background_processes(self):
        self.table("[secret_env_give]", 'default = ["ACME_A"]')
        self.assertEqual(cred.clean({"ACME_A": "1", "ACME_B": "1", "OTHER": "1"}), {"OTHER": "1"})
        self.assertEqual(cred.carried({"ACME_B", "OTHER"}), ["ACME_B"])


if __name__ == "__main__":
    unittest.main()
