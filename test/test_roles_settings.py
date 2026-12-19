"""Issue #143: the box's per-role settings file, roles.toml (lib/fleet_roles.py), and `fleet doctor roles`.

No file means the kit defaults (today's behavior); a file beats the kit; a bad file fails `fleet roles check` and
`fleet doctor roles` with the line and key, and everywhere else only its bad keys are ignored (issue #676). The parser runs on
python 3.9+ without tomllib, so this file also runs the core under /usr/bin/python3 when it is there.
The launch, desks, idle_park and tick wiring are in test_roles_launch.sh, test_roles_desks.sh,
test_roles_idle_park.sh and test_roles_tick_hooks.py.

Run: python3 -m unittest test/test_roles_settings.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
ROLES = os.path.join(ROOT, "lib", "fleet_roles.py")

GOOD = """# acme box
desks = ["ROUTE", "DECIDE", "AUTH", "WATCH",]   # trailing comma is fine
cost_tag = "acme-ops"

[model]
default = "sonnet"
route = "opus"   # a comment after a value

[wake]
watch = "event"
auth = "expiry"
learn = "cron:30m"

[idle_park]
auth = "15m"
watch = "off"

[register_renew]
every = "30m"
run = "acme-register --renew # not a comment"
"""

BAD = [  # (text, line, key) the check must name
    ('[model]\nauth = sonnet\n', 2, "model.auth"),
    ('[idle_park]\nroute = "15m"\n', 2, "idle_park.route"),
    ('[idle_park]\nworker = "15m"\n', 2, "idle_park.worker"),
    ('[idle_park]\nauth = "soon"\n', 2, "idle_park.auth"),
    ('[wake]\nwatch = "expiry"\n', 2, "wake.watch"),
    ('[wake]\nauth = "cron:fast"\n', 2, "wake.auth"),
    ('desks = ["ROUTE", "AUTH"]\n', 1, "desks"),
    ('desks = ["ROUTE", "DECIDE", "GARDEN"]\n', 1, "desks"),
    ('\n\n[colors]\n', 3, "[colors]"),
    ('[model]\nchef = "sonnet"\n', 2, "model.chef"),
    ('modle = "x"\n', 1, "modle"),
    ('[register_renew]\nevery = "30m"\n', 2, "register_renew"),
    ('[model]\nauth = "a"\nauth = "b"\n', 3, "model.auth"),
    ('cost_tag = "two words"\n', 1, "cost_tag"),
    ('[model.claude]\nroute = "opus"\n', 1, "[model.claude]"),  # Claude's per-role models are [model]'s own keys
    ('[effort.opencode]\nroute = "low"\n', 1, "[effort.opencode]"),
    ('[wake.agy]\nroute = "event"\n', 1, "[wake.agy]"),
    ('[model.agy]\nchef = "m"\n', 2, "model.agy.chef"),
    ('[model.agy]\nroute = 3\n', 2, "model.agy.route"),
    ('[effort.agy]\nroute = "huge"\n', 2, "effort.agy.route"),
    ('[model]\nagy = "m"\n[model.agy]\nroute = "n"\n', 2, "model.agy"),
    ('[model.agy]\nroute = "m-high"\n[effort.agy]\ndefault = "low"\n', 4, "effort.agy"),
    ('[model.agy]\nroute = "m-high"\n[effort]\nagy = "low"\n', 4, "effort.agy"),
    ('[compact_loop]\nlimit = 1\n', 2, "compact_loop.limit"),  # issue #975: one compaction is never a loop
    ('[compact_loop]\nlimit = true\n', 2, "compact_loop.limit"),
    ('[compact_loop]\ncount = 3\n', 2, "compact_loop.count"),
    ('[compact_loop]\nrepeats = 2\n', 2, "compact_loop.repeats"),  # issue #982
]

PER_CLI = """[model]
default = "sonnet"
codex = "codex-wide"

[model.agy]
default = "small-medium"
route = "big-medium"
worker = "big-medium"

[effort]
codex = "high"

[effort.agy]
default = "medium"

[effort.claude]
route = "max"
"""


class TestRolesSettings(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-roles-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.file = os.path.join(self.dir, "roles.toml")

    def write(self, text):
        with open(self.file, "w") as f:
            f.write(text)

    def run_(self, *args, py="python3", script=FLEET):
        e = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        e.update({"FLEET_ROLES_FILE": self.file, "FLEET_STATE": self.dir, "FLEET_TMUX_SOCKET": "roles-test-none"})
        cmd = [script, *args] if script == FLEET else [py, script, *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=e, timeout=60)

    def get(self, *args):
        p = self.run_("roles", "get", *args, "--source")
        self.assertEqual(p.returncode, 0, p.stderr)
        return tuple(p.stdout.rstrip("\n").split("\t"))

    def test_no_file_is_the_kit_defaults(self):
        self.assertFalse(os.path.exists(self.file))
        self.assertEqual(self.get("model", "route"), ("opus", "kit"))
        self.assertEqual(self.get("model", "worker"), ("opus", "kit"))
        self.assertEqual(self.get("model", "auth", "--cli", "codex"), ("", "kit"))  # other CLIs keep their default
        self.assertEqual(self.get("idle_park", "auth"), ("off", "kit"))
        self.assertEqual(self.get("wake", "watch"), ("", "kit"))
        self.assertEqual(self.get("cost_tag"), ("", "kit"))
        self.assertEqual(self.get("register_renew"), ("", "kit"))
        self.assertEqual(self.get("desks"), ("ROUTE DECIDE AUTH OUTBOX INBOX", "kit"))  # OUTBOX since #230, the 1.x desks since #587
        p = self.run_("roles", "check")
        self.assertEqual(p.returncode, 0)
        self.assertIn("the kit defaults apply", p.stdout)
        self.assertEqual(p.stderr, "")

    def test_compact_loop_limit(self):  # issue #975
        self.assertEqual(self.get("compact_loop", "limit"), ("3", "kit"))
        for value in ("5", "0"):  # 0 is off
            self.write("[compact_loop]\nlimit = %s\n" % value)
            self.assertEqual(self.get("compact_loop", "limit"), (value, "file"))
            self.assertEqual(self.run_("roles", "check").returncode, 0)

    def test_repeats(self):  # issue #982
        self.assertEqual(self.get("compact_loop", "repeats"), ("4", "kit"))
        for value in ("6", "0"):  # 0 is off
            self.write("[compact_loop]\nrepeats = %s\n" % value)
            self.assertEqual(self.get("compact_loop", "repeats"), (value, "file"))
            self.assertEqual(self.get("compact_loop", "limit"), ("3", "kit"))

    def test_the_file_beats_the_kit(self):
        self.write(GOOD)
        self.assertEqual(self.get("model", "route"), ("opus", "file"))
        self.assertEqual(self.get("model", "auth"), ("sonnet", "file"))  # default line
        self.assertEqual(self.get("model", "worker"), ("sonnet", "file"))
        self.assertEqual(self.get("model", "auth", "--cli", "codex"), ("", "kit"))  # [model] is Claude's
        self.assertEqual(self.get("idle_park", "auth"), ("15m", "file"))
        self.assertEqual(self.get("idle_park", "watch"), ("off", "file"))
        self.assertEqual(self.get("idle_park", "learn"), ("off", "kit"))
        self.assertEqual(self.get("wake", "auth"), ("expiry", "file"))
        self.assertEqual(self.get("wake", "learn"), ("cron:30m", "file"))
        self.assertEqual(self.get("wake", "route"), ("", "kit"))
        self.assertEqual(self.get("cost_tag"), ("acme-ops", "file"))
        self.assertEqual(self.get("desks"), ("ROUTE DECIDE AUTH WATCH", "file"))
        rr = json.loads(self.get("register_renew")[0])
        self.assertEqual(rr, {"every": "30m", "run": "acme-register --renew # not a comment"})
        p = self.run_("roles", "check")
        lines = p.stdout.strip().splitlines()
        self.assertEqual((p.returncode, lines[0]), (0, "%s: valid" % self.file))
        self.assertEqual([ln.split(" is retired")[0].rsplit(": ", 2)[1:] for ln in lines[1:]],
                         [["key desks", "WARN WATCH"]])  # #587: a retired desk is a warning, the file stays valid

    def test_per_role_values_for_one_cli(self):
        self.write(PER_CLI)
        p = self.run_("roles", "check")
        self.assertEqual(p.returncode, 0, p.stdout)
        agy = ("--cli", "agy")
        self.assertEqual(self.get("model", "route", *agy), ("big-medium", "file"))
        self.assertEqual(self.get("model", "worker", *agy), ("big-medium", "file"))
        self.assertEqual(self.get("model", "auth", *agy), ("small-medium", "file"))  # its default, not [model] default
        self.assertEqual(self.get("effort", "auth", *agy), ("medium", "file"))
        # no leak to another CLI, in either direction
        for role in ("route", "worker", "auth"):
            self.assertEqual(self.get("model", role, "--cli", "claude"), ("sonnet", "file"))
            self.assertEqual(self.get("model", role, "--cli", "codex"), ("codex-wide", "file"))
            self.assertEqual(self.get("effort", role, "--cli", "codex"), ("high", "file"))
            self.assertEqual(self.get("model", role, "--cli", "kiro"), ("", "kit"))
        self.assertEqual(self.get("effort", "route", "--cli", "claude"), ("max", "file"))
        self.assertEqual(self.get("effort", "worker", "--cli", "claude"), ("", "kit"))

    def test_an_agy_model_without_an_effort_in_its_name_takes_any_effort(self):
        self.write('[model.agy]\nroute = "big"\n[effort.agy]\nroute = "low"\n')
        p = self.run_("roles", "check")
        self.assertEqual(p.returncode, 0, p.stdout)

    def test_a_bad_file_names_the_line_and_key(self):
        for text, line, key in BAD:
            self.write(text)
            p = self.run_("roles", "check")
            self.assertEqual(p.returncode, 1, text)
            self.assertIn("%s:%d: key %s:" % (self.file, line, key), p.stdout, text)

    def test_one_bad_key_is_ignored_alone_with_one_warning(self):
        # issue #676: the good lines still apply; only the bad key goes, named in one warning line
        self.write('[model]\nworker = "sonnet"\n[idle_park]\nroute = "15m"\nauth = "15m"\n')
        p = self.run_("roles", "get", "model", "worker", "--source")
        self.assertEqual(p.stdout, "sonnet\tfile\n", p.stderr)
        self.assertEqual(p.stderr.count("\n"), 1)
        self.assertIn("line 4: key idle_park.route", p.stderr)
        self.assertIn("the rest of the file applies", p.stderr)
        self.assertEqual(self.get("idle_park", "auth"), ("15m", "file"))  # its sibling in the same table stays

    def test_every_bad_key_is_named_and_the_rest_applies(self):
        self.write('cost_tag = "acme-ops"\n[cli]\ndesks = "codex"\nbogus = "kiro"\n[model]\nauth = sonnet\n'
                   'route = "haiku"\nroute = "x"\n[colors]\nhue = "red"\n[wake]\nlearn = "cron:30m"\n'
                   '[register_renew]\nevery = "30m"\n')
        p = self.run_("roles", "check")
        self.assertEqual(p.returncode, 1, p.stdout)
        for line, key in ((4, "cli.bogus"), (6, "model.auth"), (8, "model.route"), (9, "[colors]"),
                          (14, "register_renew")):
            self.assertIn("%s:%d: key %s:" % (self.file, line, key), p.stdout)
        self.assertEqual(len(p.stdout.strip().splitlines()), 5, p.stdout)  # one line each, [colors]'s key not again
        self.assertEqual(self.get("cost_tag"), ("acme-ops", "file"))
        self.assertEqual(self.get("cli", "decide"), ("codex", "file"))
        self.assertEqual(self.get("model", "route", "--cli", "claude"), ("haiku", "file"))  # the first route line
        self.assertEqual(self.get("wake", "learn"), ("cron:30m", "file"))  # after the bad table, keys apply again
        self.assertEqual(self.get("register_renew"), ("", "kit"))  # half a table is dropped whole
        j = json.loads(self.run_("roles", "check", "--json").stdout)
        self.assertFalse(j["ok"])

    def test_a_desk_can_pin_its_own_cli(self):
        self.write('[cli]\ndesks = "codex"\nworker = "kiro"\noutbox = "claude"\n')
        p = self.run_("roles", "check")
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertEqual(self.get("cli", "outbox"), ("claude", "file"))
        self.assertEqual(self.get("cli", "decide"), ("codex", "file"))
        self.assertEqual(self.get("cli", "worker"), ("kiro", "file"))
        self.assertEqual(self.get("cli", "outbox", "--cli", "agy"), ("agy", "flag"))
        p = self.run_("roles", "get", "cli", "outbox", "--why")
        self.assertEqual(p.stdout, "claude\t[cli] outbox\n")
        self.assertEqual(self.get("model", "outbox"), ("opus", "kit"))  # a Claude desk gets Claude's model
        j = json.loads(self.run_("roles", "show", "--json").stdout)
        outbox = [r for r in j["roles"] if r["role"] == "outbox"][0]
        self.assertEqual(outbox["cli"], {"value": "claude", "source": "file"})
        self.assertEqual(j["cli"]["outbox"]["why"], "[cli] outbox")
        self.assertIn("cli outbox: claude (file) [cli] outbox", self.run_("roles", "show").stdout)

    def test_a_file_that_is_not_utf8_is_a_bad_file_not_a_crash(self):
        with open(self.file, "wb") as f:
            f.write(b'[model]\nworker = "sonnet"\ncost_tag = "acme\xff"\n')
        p = self.run_("roles", "get", "model", "worker", "--source")
        self.assertEqual((p.returncode, p.stdout), (0, "opus\tkit\n"), p.stderr)
        self.assertIn("can't read", p.stderr)
        self.assertIn("using the kit defaults", p.stderr)
        p = self.run_("roles", "check")
        self.assertEqual(p.returncode, 1)
        self.assertIn("%s: can't read" % self.file, p.stdout)
        self.assertNotIn("Traceback", p.stderr)

    def test_doctor_roles_validates_and_prints_the_resolved_table(self):
        self.write(GOOD)
        p = self.run_("doctor", "roles")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("auth    sonnet (file)", p.stdout)
        self.assertIn("route   opus (file)", p.stdout)
        self.assertIn("doctor roles: clean", p.stdout)
        j = json.loads(self.run_("doctor", "roles", "--json").stdout)
        self.assertTrue(j["ok"])
        auth = [r for r in j["roles"] if r["role"] == "auth"][0]
        self.assertEqual(auth["idle_park"], {"value": "15m", "source": "file"})
        self.write('[idle_park]\nauth = "15m"\ndecide = "1h"\n')
        p = self.run_("doctor", "roles")
        self.assertEqual(p.returncode, 1)
        self.assertIn("invalid  %s:3: key idle_park.decide:" % self.file, p.stdout)
        self.assertNotIn("fleet: %s" % self.file, p.stderr)  # said once, on stdout
        self.assertIn("the rest of the file applies", p.stdout)  # issue #676: only the bad key is ignored
        self.assertIn("15m (file)", p.stdout)  # idle_park auth still applies
        self.assertIn("doctor roles: 1 finding", p.stdout)
        j = json.loads(self.run_("doctor", "roles", "--json").stdout)
        auth = [r for r in j["roles"] if r["role"] == "auth"][0]
        self.assertEqual((j["ok"], auth["idle_park"]), (False, {"value": "15m", "source": "file"}))
        p = self.run_("doctor", "install", "--json")
        roles = [i for i in json.loads(p.stdout)["items"] if i["kind"] == "roles"][0]
        self.assertEqual((roles["verdict"], roles["finding"]), ("invalid", True))
        self.assertIn(":3: key idle_park.decide", roles["detail"])

    def test_doctor_install_lists_an_absent_file_as_ok(self):
        p = self.run_("doctor", "install", "--json")
        roles = [i for i in json.loads(p.stdout)["items"] if i["kind"] == "roles"][0]
        self.assertEqual((roles["verdict"], roles["finding"]), ("ok", False))

    @unittest.skipUnless(os.path.exists("/usr/bin/python3"), "no system python3")
    def test_the_parser_runs_without_tomllib(self):
        """The box's /usr/bin/python3 may be 3.9 (no tomllib): the same file resolves the same way there."""
        self.write(GOOD)
        for py in ("/usr/bin/python3", "python3"):
            p = self.run_("show", "--json", py=py, script=ROLES)
            self.assertEqual(p.returncode, 0, (py, p.stderr))
            j = json.loads(p.stdout)
            self.assertEqual(j["desks"]["value"], ["ROUTE", "DECIDE", "AUTH", "WATCH"], py)
            self.assertEqual(j["register_renew"]["value"]["run"], "acme-register --renew # not a comment", py)
            self.write(BAD[0][0])
            p = self.run_("check", py=py, script=ROLES)
            self.assertIn(":2: key model.auth:", p.stdout, py)
            self.write(GOOD)


if __name__ == "__main__":
    unittest.main()
