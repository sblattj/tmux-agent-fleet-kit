#!/usr/bin/env python3
"""Claude's background settings and compaction window by default (issue #1099, lib/fleet_claude_defaults.py).

Each lane is a real dry run whose printed start script and settings file are then run with a stub claude. The stub
takes its environment the way Claude Code does (a --settings env block beats the user's settings, those beat the
environment), then runs a shell command behind CLAUDE_ENV_FILE and prints what a `claude -p` in it would see.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)
import fleet_roles  # noqa: E402

SHELLS = [s for s in ("bash", "zsh") if shutil.which(s)]  # Claude Code uses the person's own shell
MS, TASKS = "CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS", "CLAUDE_AUTO_BACKGROUND_TASKS"
WIN = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
SID = "11111111-1111-4111-8111-111111111111"
STUB = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
if "--version" in a:
    print("2.1.358 (Claude Code)"); sys.exit(0)
def block(p):
    try:
        return json.load(open(p)).get("env") or {}
    except OSError:
        return {}
env = dict(os.environ)
env.update(block(os.environ["HOME"] + "/.claude/settings.json"))
env.update(block(a[a.index("--settings") + 1]) if "--settings" in a else {})
show = "import json, os; print(json.dumps(dict(os.environ)))"
f = env.get("CLAUDE_ENV_FILE")
out = {"lane": env}
for sh in os.environ["CB_SHELLS"].split():
    p = subprocess.run([sh, "-c", (". '%s'\n" % f if f else "") + "'%s' -c '%s'" % (sys.executable, show)], env=env,
                       capture_output=True, text=True)
    out[sh] = json.loads(p.stdout) if p.returncode == 0 else p.stderr
    out[sh + "err"] = p.stderr
json.dump(out, open(os.environ["CB_OUT"], "w"))
'''


class Lane(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cb-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ("home/.claude", "state", "config", "work", "bin", "tmux"):
            os.makedirs(os.path.join(self.tmp, d))
        self.stub = self.write("bin/claude", STUB)
        os.chmod(self.stub, 0o755)
        self.prompt = self.write("prompt.txt", "Do the thing.\n")
        self.env = {"HOME": self.tmp + "/home", "PATH": self.tmp + "/bin:" + os.environ["PATH"], "TERM": "xterm-256color",
                    "FLEET_STATE": self.tmp + "/state", "FLEET_CONFIG_DIR": self.tmp + "/config",
                    "FLEET_CLAUDE_BIN": self.stub, "TMUX_TMPDIR": self.tmp + "/tmux", "FLEET_CLAUDE_MANAGED_DIRS": "",
                    "LANG": os.environ.get("LANG", "en_US.UTF-8")}

    def write(self, rel, text):
        p = os.path.join(self.tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def user(self, **env):
        self.write("home/.claude/settings.json", json.dumps({"env": env}))

    def dry(self, *flags, mode=("prompt",), shell=None, cli="claude"):
        args = [self.prompt] if mode == ("prompt",) else []
        p = subprocess.run([FLEET, "launch", "--dry-run", "--cli", cli, "--dir", self.tmp + "/work", *flags, "cb-lane",
                            *mode, *args], env=dict(self.env, **(shell or {})), capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout

    def lane(self, *flags, server=None, **kw):
        """What the lane's Claude and the shell commands under it get; server: the tmux server's environment."""
        out = self.dry(*flags, **kw)
        path, rest = out.split("## script ", 1)[1].split("\n", 1)
        script = rest.split("\n## ", 1)[0]
        where, text = out.split("## settings ", 1)[1].split("\n", 1)
        settings = json.JSONDecoder().raw_decode(text)[0]
        for p, body in ((where, json.dumps(settings)), (path, script)):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(body)
        with open(self.tmp + "/state/launch/cb-lane.txt", "w") as f:
            f.write("Do the thing.\n")
        got = self.tmp + "/got.json"
        p = subprocess.run(["bash", path], env=dict(self.env, CB_OUT=got, CB_SHELLS=" ".join(SHELLS), **(server or {})), capture_output=True, text=True,
                           timeout=60)
        self.assertTrue(os.path.exists(got), script + p.stdout + p.stderr)
        with open(got) as f:
            return json.load(f)

    def pair(self, env):
        return env.get(MS), env.get(TASKS)

    def check(self, got, lane, child):
        self.assertEqual(self.pair(got["lane"]), lane)
        for sh in SHELLS:
            self.assertEqual(self.pair(got[sh]), child, sh)
            self.assertEqual(got[sh + "err"], "")
            self.assertEqual([k for k in got[sh] if k.startswith("FLEET_KIT_BG")], [])

    KIT = ("2000", "1")
    NONE = (None, None)


class Background(Lane):
    def test_on_by_default_and_not_for_a_child(self):
        self.check(self.lane(), self.KIT, self.NONE)

    def test_resume_and_every_role(self):
        self.check(self.lane(mode=("resume", SID)), self.KIT, self.NONE)
        for role in ("route", "decide", "auth", "outbox", "inbox"):
            self.assertEqual(self.pair(self.lane("--role", role)["lane"]), self.KIT, role)

    def test_the_persons_settings_win_and_reach_the_child(self):
        self.user(**{MS: "60000"})
        self.check(self.lane(), ("60000", "1"), ("60000", None))

    def test_the_persons_environment_wins(self):
        self.check(self.lane(server={MS: "60000", TASKS: ""}), ("60000", ""), ("60000", ""))
        self.check(self.lane(shell={MS: "45000"}), ("45000", "1"), ("45000", None))

    def test_a_lanes_shell_is_not_the_persons(self):
        self.check(self.lane(shell={MS: "45000", "FLEET_NAME": "ROUTE"}), self.KIT, self.NONE)

    def test_env_flag_beats_the_settings(self):
        self.user(**{MS: "60000", TASKS: "0"})
        self.check(self.lane("--env", MS + "=2000"), ("2000", "0"), ("2000", "0"))

    def test_roles_beat_the_settings_and_stay_out_of_the_child(self):
        self.user(**{MS: "60000"})
        self.write("config/roles.toml", 'claude_background_ms = 5000\nclaude_background_tasks = "on"\n')
        self.check(self.lane(), ("5000", "1"), self.NONE)

    def test_what_roles_beat_in_the_environment_still_reaches_the_child(self):
        self.write("config/roles.toml", "claude_background_ms = 5000\n")
        self.check(self.lane(server={MS: "60000"}), ("5000", "1"), ("60000", None))
        self.check(self.lane(shell={MS: "45000"}), ("5000", "1"), ("45000", None))
        # the kit's own value, left in the shell by another lane, is not the person's
        self.check(self.lane(shell={MS: "2000", "FLEET_KIT_BG_MS": "2000"}), ("5000", "1"), self.NONE)

    def test_off(self):
        self.write("config/roles.toml", 'claude_background_ms = "off"\n')
        self.check(self.lane(), (None, "1"), self.NONE)
        self.write("config/roles.toml", 'claude_background_ms = "off"\nclaude_background_tasks = "off"\n')
        got = self.lane()
        self.check(got, self.NONE, self.NONE)
        self.assertNotIn("CLAUDE_ENV_FILE", got["lane"])
        self.user(**{MS: "60000"})
        self.check(self.lane(), ("60000", None), ("60000", None))

    def test_a_broken_roles_file_keeps_the_default(self):
        self.write("config/roles.toml", "claude_background_ms = 5\n")
        self.check(self.lane(), self.KIT, self.NONE)

    def test_the_persons_env_file_still_runs(self):
        own = self.write("own env.sh", "export CB_OWN=yes\n")
        for got in (self.lane(server={"CLAUDE_ENV_FILE": own}), self.lane("--env", "CLAUDE_ENV_FILE=" + own)):
            self.check(got, self.KIT, self.NONE)
            self.assertEqual([got[sh].get("CB_OWN") for sh in SHELLS], ["yes"] * len(SHELLS))

    def test_an_env_file_in_the_persons_settings_still_runs(self):
        own = self.write("own env.sh", "export CB_OWN=yes\n")
        self.user(CLAUDE_ENV_FILE=own)
        flag = self.write("flag.sh", "export CB_OWN=flag\n")
        for got, want in ((self.lane(), "yes"), (self.lane("--env", "CLAUDE_ENV_FILE=" + flag), "flag")):
            self.check(got, self.KIT, self.NONE)
            self.assertEqual([got[sh].get("CB_OWN") for sh in SHELLS], [want] * len(SHELLS))

    def test_an_empty_env_file_in_the_persons_settings(self):
        self.user(CLAUDE_ENV_FILE="")
        self.check(self.lane(), self.KIT, self.NONE)

    def test_another_lanes_values_are_not_taken_over(self):
        """A tmux server started from a lane holds that lane's kit values, and its env file (maybe another checkout's)."""
        left = {MS: "2000", "FLEET_KIT_BG_MS": "2000", TASKS: "1", "FLEET_KIT_BG_TASKS": "1",
                "CLAUDE_ENV_FILE": "/elsewhere/lib/claude-env.sh"}
        self.check(self.lane(server=left), self.KIT, self.NONE)
        self.check(self.lane("--env", MS + "=2000", server=left), self.KIT, ("2000", None))
        self.write("config/roles.toml", 'claude_background_ms = "off"\nclaude_background_tasks = "off"\n')
        got = self.lane(server=left)
        self.check(got, self.NONE, self.NONE)
        self.assertNotIn("CLAUDE_ENV_FILE", got["lane"])

    def test_not_over_acp(self):
        """Claude Code stops a background command after 30 minutes in a session with no terminal."""
        out = self.dry("--transport", "acp")
        self.assertNotIn("export " + MS, out)
        self.assertIn(WIN, out)

    def test_other_clis_get_nothing(self):
        """A Codex lane starts with the environment it had before: the person's values, and none of the kit's."""
        os.chmod(self.write("bin/codex", "#!%s\nimport json, os\njson.dump(dict(os.environ), open(os.environ['CB_OUT'], 'w'))\n"
                            % sys.executable), 0o755)
        out = self.dry(cli="codex")
        self.assertNotIn("export " + MS, out)
        path, rest = out.split("## script ", 1)[1].split("\n", 1)
        self.write(os.path.relpath(path, self.tmp), rest.split("\n## ", 1)[0])
        self.write("state/launch/cb-lane.txt", "Do the thing.\n")
        leaked = {MS: "2000", "FLEET_KIT_BG_MS": "2000", TASKS: "1", "FLEET_KIT_BG_TASKS": "1", "CLAUDE_ENV_FILE": "/x/lib/claude-env.sh"}
        for given, pair, envfile in (({}, self.NONE, None), (leaked, self.NONE, None),
                                     ({MS: "9000", "CLAUDE_ENV_FILE": "/mine.sh"}, ("9000", None), "/mine.sh")):
            got = self.tmp + "/codex.json"
            subprocess.run(["bash", path], env=dict(self.env, CB_OUT=got, **given), capture_output=True, timeout=60)
            with open(got) as f:
                env = json.load(f)
            os.remove(got)
            self.assertEqual((self.pair(env), env.get("CLAUDE_ENV_FILE")), (pair, envfile))
            self.assertEqual([k for k in env if k.startswith("FLEET_KIT_BG") or k.startswith("FLEET_USER_")], [])


class Window(Lane):
    def window(self, *flags, **kw):
        return self.lane(*flags, **kw)["lane"][WIN]

    def test_the_kits(self):
        self.assertEqual(self.window(), "233000")

    def test_the_persons_own_wins_up_to_the_cap(self):
        self.user(**{WIN: "150k"})
        self.assertEqual(self.window(), "150000")
        self.write("work/.claude/settings.json", json.dumps({"env": {WIN: "140000"}}))
        self.assertEqual(self.window(), "140000")
        self.user(**{WIN: "900000"})
        os.remove(self.tmp + "/work/.claude/settings.json")
        self.assertEqual(self.window(), "233000")
        self.write("home/.claude/settings.json", json.dumps({"autoCompactWindow": 160000}))
        self.assertEqual(self.window(), "160000")

    def test_another_config_dir(self):
        self.write("other/settings.json", json.dumps({"env": {WIN: "150000"}}))
        self.assertEqual(self.window("--env", "CLAUDE_CONFIG_DIR=" + self.tmp + "/other"), "150000")

    def test_the_persons_shell_wins_a_lanes_does_not(self):
        self.assertEqual(self.window(shell={WIN: "120000"}), "120000")
        self.assertEqual(self.window(shell={WIN: "120000", "FLEET_NAME": "ROUTE"}), "233000")
        self.assertEqual(self.window(shell={WIN: "120000", "CLAUDECODE": "1"}), "233000")

    def test_roles_and_env_flag_beat_the_persons_settings(self):
        self.user(**{WIN: "150000"})
        self.write("config/roles.toml", "[compact]\nthreshold = 100000\n")
        self.assertEqual(self.window(), "133000")
        self.assertEqual(self.window("--env", WIN + "=170000"), "170000")

    def test_a_value_nobody_can_read(self):
        self.user(**{WIN: "lots"})
        self.assertEqual(self.window(), "233000")
        self.write("home/.claude/settings.json", "{nope")
        self.assertEqual(self.window(), "233000")


class Roles(unittest.TestCase):
    def test_keys(self):
        self.assertEqual((fleet_roles.KIT_TOP["claude_background_ms"], fleet_roles.KIT_TOP["claude_background_tasks"]),
                         (2000, "on"))
        for key, good, bad in (("claude_background_ms", (2000, 60000, "off"), (1999, 0, "2000", "on", True)),
                               ("claude_background_tasks", ("on", "off"), (1, "yes"))):
            line = lambda v: "%s = %s\n" % (key, json.dumps(v))
            for v in good:
                self.assertEqual(fleet_roles.validate(fleet_roles.parse(line(v)))[key], v)
            for v in bad:
                with self.assertRaises(fleet_roles.RolesError, msg=repr(v)):
                    fleet_roles.validate(fleet_roles.parse(line(v)))


if __name__ == "__main__":
    unittest.main()
