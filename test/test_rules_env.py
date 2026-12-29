#!/usr/bin/env python3
"""rules.env is read without running it: a value is what bash gets from the file, or the file is refused with the line.

The reader (lib/fleet_rules_env.py) against a real bash, then the real rules.sh and fleet doctor on scratch homes.
BASH_BIN picks the bash (default: the one on PATH)."""
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import own_state  # noqa: E402,F401  this test and what it starts get a state folder of their own (#1140)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_rules_env as rules_env  # noqa: E402

BASH = os.environ.get("BASH_BIN") or shutil.which("bash")
KEYS = rules_env.KEYS
SOURCE = ('. "$1" >/dev/null 2>&1; printf "%s\\0%s\\0%s\\0%s\\0" "${FLEET_HUMAN:-the human}" "${FLEET_DECIDE:-DECIDE}" '
          '"${FLEET_ROUTE:-ROUTE}" "${FLEET_RULES_SCOPE:-global}"')


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fleet-test-rulesenv.")
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        self.cfg = os.path.join(self.home, ".config", "fleet")
        os.makedirs(self.cfg)
        self.env = os.path.join(self.cfg, "rules.env")
        saved = {k: os.environ.pop(k) for k in KEYS if k in os.environ}
        self.addCleanup(os.environ.update, saved)

    def put(self, data):
        with open(self.env, "wb") as f:
            f.write(data if isinstance(data, bytes) else os.fsencode(data))

    def got(self):
        with open(self.env, "rb") as f:
            return f.read()

    def read(self):
        return list(rules_env.read(self.env).values())

    def sourced(self):
        out = subprocess.run([BASH, "-c", SOURCE, "_", self.env], stdout=subprocess.PIPE,
                             env={"PATH": "/usr/bin:/bin", "HOME": self.home, "USER": "user"}).stdout
        return [os.fsdecode(v) for v in out.split(b"\0")[:4]]

    def run_kit(self, *cmd, **env):
        e = {"HOME": self.home, "PATH": os.environ["PATH"], "TMPDIR": self.home, "TMUX_TMPDIR": self.home, "LANG": "en_US.UTF-8",
             "FLEET_NO_DESKS": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        e.update(env)
        p = subprocess.run(cmd, env=e, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=120)
        return p.returncode, p.stdout.decode("utf-8", "replace")

    def rules(self, *args, **env):
        return self.run_kit(BASH, os.path.join(ROOT, "install", "rules.sh"), *args, **env)


class Reader(Case):
    def test_every_form_an_older_kit_wrote(self):
        names = ["Ann", "Ann ", " Ann", "  ", "Ann\t", "Ann Lee", "O'Neil", '"Q"', "a\\b", "end\\", "$USER", "`id`", "~", "~ann", "a:~",
                 "#1", "a#b", "a;b&c|d<e>(f)", "José", "José ", "名前", "a=b", "FLEET_DECIDE=x", "*?[a]{b,c}", "!", "^", ","]
        for locale in ("C", "en_US.UTF-8"):
            for name in names:
                with self.subTest(locale=locale, name=name):
                    out = subprocess.run([BASH, "-c", 'printf "FLEET_HUMAN=%q\\nFLEET_DECIDE=%q\\n" "$1" "$1"', "_", name],
                                         env={"PATH": "/usr/bin:/bin", "LC_ALL": locale}, stdout=subprocess.PIPE).stdout
                    self.put(out)
                    want = [name, name, "ROUTE", "global"]
                    self.assertEqual(self.read(), want)
                    self.put(rules_env.enc(rules_env.render(self.env, dict(zip(KEYS, want)))))
                    self.assertEqual((self.read(), self.sourced()), (want, want))  # an undo goes back to a kit that sources it

    def test_hand_edits_read_as_bash_reads_them(self):
        for text in ("FLEET_HUMAN=Ann FLEET_DECIDE=DX\n", "export FLEET_HUMAN=Ann FLEET_DECIDE=DX FOO=1\n",
                     "export\tFLEET_HUMAN=Ann\n", "  FLEET_HUMAN=Ann # note\n", "FLEET_HUMAN=Ann\nFLEET_HUMAN=Bo\n",
                     "FLEET_HUMAN=Ann\nMINE='one\nFLEET_HUMAN=inside\ntwo'\n", 'M="a\nFLEET_DECIDE=in"\nFLEET_DECIDE=DX\n',
                     "FLEET_HUMAN='Ann '\"Lee\"\n", "FLEET_HUMAN=An\\\nn\n", "# it's\nFLEET_HUMAN=Ann\n",
                     "FOO=$(date)\nFLEET_HUMAN=Ann\n", "set -a\nFLEET_HUMAN=Ann\nset +a\n", "FLEET_HUMAN=\n", "FLEET_HUMAN=Ann"):
            with self.subTest(text=text):
                self.put(text)
                want = self.sourced()
                self.assertEqual(self.read(), want)
                self.put(rules_env.render(self.env, dict(zip(KEYS, want))).encode())
                self.assertEqual((self.read(), self.sourced()), (want, want))

    def test_what_only_a_shell_can_read_is_refused_with_its_line(self):
        for text in ("FLEET_HUMAN=$USER", "FLEET_HUMAN=$(id)", "FLEET_HUMAN=`id`", "FLEET_HUMAN=Ann Lee", "FLEET_HUMAN+=x",
                     "FLEET_HUMAN='Ann", "FLEET_HUMAN=Ann; FLEET_HUMAN=Bo", "unset FLEET_HUMAN", ". other.env", "if true; then FLEET_HUMAN=x; fi",
                     "FOO=$(FLEET_HUMAN=x)", "cat <<E\nFLEET_HUMAN=x\nE", "FLEET_RULES_SCOPE=everywhere", "FOO=x\\\n", "FLEET_HUMAN='a\nb'"):
            with self.subTest(text=text):
                self.put("# note\nFLEET_HUMAN=First\n" + text + ("" if text.endswith("\n") else "\n"))
                with self.assertRaisesRegex(rules_env.Bad, r"rules\.env line 3 has "):
                    self.read()

    def test_advice_is_to_write_the_name(self):
        self.put("FLEET_HUMAN=$USER\n")
        with self.assertRaises(rules_env.Bad) as e:
            self.read()
        self.assertIn("Write the value itself on a line of its own, for example FLEET_HUMAN='Ann Lee'", str(e.exception))
        self.assertNotIn("single quotes", str(e.exception))
        os.environ["FLEET_HUMAN"] = "Ann"
        self.addCleanup(os.environ.pop, "FLEET_HUMAN", None)
        self.assertEqual(self.read()[0], "Ann")

    def test_keep_saved_puts_the_file_before_the_environment(self):
        """Issue #540: a saved name always wins and the environment fills a missing one, then the default; the scope
        keeps the environment first except under fleet update (FLEET_RULES_KEEP_SAVED=1)."""
        self.put("FLEET_HUMAN='Configured Name'\nFLEET_RULES_SCOPE=lanes\n")
        for k, v in (("FLEET_HUMAN", "Stale"), ("FLEET_DECIDE", "OLDDESK"), ("FLEET_RULES_SCOPE", "global")):
            os.environ[k] = v
            self.addCleanup(os.environ.pop, k, None)
        self.assertEqual(self.read(), ["Configured Name", "OLDDESK", "ROUTE", "global"])
        self.assertEqual(list(rules_env.read(self.env, keep_saved=False).values()), ["Stale", "OLDDESK", "ROUTE", "global"])
        os.environ["FLEET_RULES_KEEP_SAVED"] = "1"
        self.addCleanup(os.environ.pop, "FLEET_RULES_KEEP_SAVED", None)
        self.assertEqual(self.read(), ["Configured Name", "OLDDESK", "ROUTE", "lanes"])
        self.put("FLEET_HUMAN=$USER\n")  # a refused saved line: the environment still answers, as before
        self.assertEqual(self.read()[0], "Stale")
        del os.environ["FLEET_HUMAN"]
        with self.assertRaises(rules_env.Bad):
            self.read()

    def test_set_renames_and_the_unused_environment_is_named(self):
        """Issue #540: read --set (the installers' --human, --decide, --route) wins over the saved name; a differing
        environment name is named on stderr by key, never by value, and not when --set replaced it."""
        self.put("FLEET_HUMAN='Configured Name'\nFLEET_DECIDE=DESKP\n")
        os.environ["FLEET_HUMAN"] = "Stale Zed"
        self.addCleanup(os.environ.pop, "FLEET_HUMAN", None)
        env = dict(os.environ, FLEET_HUMAN="Stale Zed")
        cli = [sys.executable, "-B", os.path.join(ROOT, "lib", "fleet_rules_env.py"), "read", self.env]
        p = subprocess.run(cli, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.split(b"\0")[:2], [b"Configured Name", b"DESKP"])
        self.assertIn(b"FLEET_HUMAN", p.stderr)
        self.assertIn(b"--human NAME", p.stderr)
        self.assertNotIn(b"Stale", p.stderr)
        p = subprocess.run(cli + ["--set", "FLEET_HUMAN=Ann Lee", "--set", "FLEET_DECIDE=DESKN"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.stdout.split(b"\0")[:2], [b"Ann Lee", b"DESKN"])
        self.assertEqual(p.stderr, b"")
        for bad in (["--set", "FLEET_HUMAN="], ["--set", "FLEET_HUMAN=A\nB"]):
            p = subprocess.run(cli + bad, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 1, bad)
            self.assertTrue(p.stderr.startswith(b"FAIL "), p.stderr)
        p = subprocess.run(cli + ["--set", "FLEET_RULES_SCOPE=lanes"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 2)  # the scope has its own flag, --rules-scope

    def test_never_a_guess(self):
        """Random files: the reader agrees with bash or refuses, and a rewrite keeps every value."""
        rng, read = random.Random(670), 0
        atoms = ["FLEET_HUMAN=", "FLEET_DECIDE=", "FLEET_RULES_SCOPE=lanes", "export ", "Ann", "é", " ", "\t", "\n", "\n", "'", '"', "\\",
                 "#", "$USER", "$(echo x)", ":", ";", "$'", "\\303", "FOO=", "unset FLEET_HUMAN", "&", "{", "\\\n", "+="]
        for n in range(1500):
            text = ("FLEET_HUMAN=First\n" if n % 2 else "") + "".join(rng.choice(atoms) for _ in range(rng.randint(1, 8)))
            self.put(text)
            try:
                have = self.read()
            except rules_env.Bad:
                continue
            read += 1
            self.assertEqual(have, self.sourced(), repr(text))
            self.put(rules_env.enc(rules_env.render(self.env, dict(zip(KEYS, have)))))
            self.assertEqual((self.read(), self.sourced()), (have, have), repr(text))
        self.assertGreater(read, 50)  # a reader that refuses everything proves nothing


class Kit(Case):
    def layer(self):
        with open(os.path.join(self.cfg, "AGENTS.fleet.md"), "w") as f:
            f.write("old rules\n")

    def test_refresh_keeps_user_lines_and_all_names(self):
        self.layer()
        mine = "MINE='one\nFLEET_HUMAN=inside\ntwo'\n"
        self.put("export FLEET_HUMAN=Ann FLEET_DECIDE=DX FOO=1\n" + mine)
        rc, out = self.rules("refresh")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read()[:3], ["Ann", "DX", "ROUTE"])
        self.assertIn(mine.encode(), self.got())
        self.assertIn(b"export FOO=1\n", self.got())

    def test_invalid_byte_keeps_the_scope_and_doctor_runs(self):
        self.layer()
        self.put(b"# caf\xe9\nFLEET_HUMAN=Ann\nFLEET_RULES_SCOPE=lanes\n")
        rc, out = self.rules("refresh")
        self.assertEqual(rc, 0, out)
        self.assertIn(b"# caf\xe9\n", self.got())
        self.assertIn(b"FLEET_RULES_SCOPE=lanes\n", self.got())
        rc, out = self.run_kit(sys.executable, os.path.join(ROOT, "lib", "fleet_doctor.py"), "install")
        self.assertNotIn("Traceback", out)
        self.assertRegex(out, r"copied +rules +AGENTS\.fleet\.md")

    def test_doctor_shows_a_refused_line(self):
        self.layer()
        self.put("FLEET_HUMAN=$USER\n")
        rc, out = self.run_kit(sys.executable, os.path.join(ROOT, "lib", "fleet_doctor.py"), "install")
        self.assertNotIn("Traceback", out)
        self.assertRegex(out, r"invalid +rules +rules\.env")
        self.assertIn("rules.env line 1 has an unescaped $", out)
        self.assertEqual(rc, 1, out)

    def test_refused_line_stops_refresh_but_not_uninstall(self):
        self.layer()
        self.put("FLEET_HUMAN=$USER\n")
        rc, out = self.rules("refresh")
        self.assertEqual((rc, self.got()), (1, b"FLEET_HUMAN=$USER\n"), out)
        rc, out = self.rules("uninstall")
        self.assertEqual(rc, 0, out)
        self.assertEqual([n for n in os.listdir(self.cfg) if n in ("rules.env", "AGENTS.fleet.md")], [])


if __name__ == "__main__":
    unittest.main()
