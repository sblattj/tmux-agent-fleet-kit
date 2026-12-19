"""Issue #850: roles.toml [cache], the per-role prompt-cache TTL (lib/fleet_roles.py), the launcher's --cache-ttl and
CLAUDE_CODE_PROMPT_CACHE_TTL wiring (bin/fleet, dry runs only, no tmux), and the wake-vs-cache warning in
`fleet roles show`, `fleet roles check` and the tick hooks (lib/fleet_tick_hooks.py).

Run: python3 -m unittest test/test_roles_cache_ttl.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, HERE)
from no_host_tick import no_host_tick  # noqa: E402

FLEET = os.path.join(ROOT, "bin", "fleet")
ROLES = os.path.join(ROOT, "lib", "fleet_roles.py")
VAR = "CLAUDE_CODE_PROMPT_CACHE_TTL"
NOW = 1800000000
CLEAN = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
         "FORCE_PROMPT_CACHING_5M", "ENABLE_PROMPT_CACHING_1H", VAR)


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="cache-ttl-")
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state = os.path.join(self.td, "state")
        self.conf = os.path.join(self.td, "config")
        os.makedirs(os.path.join(self.state, "logs"))
        os.makedirs(self.conf)
        self.rfile = os.path.join(self.td, "roles.toml")
        with open(os.path.join(self.td, "p.txt"), "w") as f:
            f.write("hi\n")

    def env(self, **extra):
        e = {"HOME": os.environ.get("HOME", self.td), "PATH": os.environ["PATH"], "FLEET_STATE": self.state,
             "FLEET_CONFIG_DIR": self.conf, "FLEET_ROLES_FILE": self.rfile, "FLEET_DIR": self.td,
             "FLEET_CLAUDE_BIN": os.path.join(HERE, "stubs", "claude"),
             "FLEET_CODEX_BIN": os.path.join(HERE, "stubs", "codex"),
             "FLEET_NO_DESKS": "1", "FLEET_TMUX_SOCKET": "cachettl850-%d" % os.getpid(), "FLEET_NOW": str(NOW)}
        e.update(extra)
        return e

    def write_roles(self, text):
        with open(self.rfile, "w") as f:
            f.write(text)

    def roles(self, *args, **extra):
        return subprocess.run([sys.executable, ROLES] + list(args), env=self.env(**extra), capture_output=True,
                              text=True, timeout=60)

    def dry(self, *args, cli="claude", **extra):
        """A dry-run launch: (exit code, stdout+stderr, the lane settings JSON's env or None)."""
        r = subprocess.run([FLEET, "launch", "--dry-run", "--cli", cli, "--dir", self.td] + list(args),
                           env=self.env(**extra), capture_output=True, text=True, timeout=120)
        out = r.stdout + r.stderr
        senv = None
        if "## settings " in out:
            body = out.split("## settings ", 1)[1].split("\n", 1)[1]
            dec, _ = json.JSONDecoder().raw_decode(body.lstrip())
            senv = dec.get("env", {})
        return r.returncode, out, senv

    def exported(self, out):
        """The value the lane script exports for VAR (the last one wins, as in the shell), or None."""
        val = None
        for line in out.splitlines():
            if line.startswith("export "):
                for w in line.split()[1:]:
                    if w.startswith(VAR + "="):
                        val = w.split("=", 1)[1]
        return val


class TestParse(Base):
    def get(self, role, *more):
        r = self.roles("get", "cache", role, "--source", *more)
        self.assertEqual(r.returncode, 0, r.stderr)
        return tuple(r.stdout.strip().split("\t"))

    def test_default_is_auto(self):
        self.assertEqual(self.get("worker"), ("auto", "kit"))
        self.assertEqual(self.get("auth"), ("auto", "kit"))
        self.assertEqual(self.get("inbox"), ("1h", "kit"))  # issue #920: the kit's explicit 1h (TestExplicit1h)

    def test_desks_worker_and_role_override(self):
        self.write_roles('[cache]\ndesks = "1h"\nworker = "5m"\ninbox = "5m"\n')
        self.assertEqual(self.get("worker"), ("5m", "file"))
        self.assertEqual(self.get("auth"), ("1h", "file"))
        self.assertEqual(self.get("route"), ("1h", "file"))
        self.assertEqual(self.get("inbox"), ("5m", "file"))

    def test_goal_beats_file(self):
        self.write_roles('[cache]\nworker = "5m"\n')
        g = os.path.join(self.td, "g.json")
        with open(g, "w") as f:
            json.dump({"goal": "x", "cacheTtl": "1h"}, f)
        self.assertEqual(self.get("worker", "--goal", g), ("1h", "goal"))

    def test_other_cli_unsupported(self):
        self.write_roles('[cache]\nworker = "1h"\n')
        self.assertEqual(self.get("worker", "--cli", "codex"), ("1h", "unsupported"))

    def test_bad_values_fail_check(self):
        for text, key in (('[cache]\nworker = "2h"\n', "cache.worker"), ('[cache]\nchef = "1h"\n', "cache.chef")):
            self.write_roles(text)
            r = self.roles("check")
            self.assertEqual(r.returncode, 1, text)
            self.assertIn(key, r.stdout + r.stderr)

    def test_show_prints_cache(self):
        self.write_roles('[cache]\nworker = "5m"\n')
        r = self.roles("show")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("CACHE", r.stdout)
        row = [l for l in r.stdout.splitlines() if l.startswith("worker ")][0]
        self.assertIn("5m (file)", row)
        j = json.loads(self.roles("show", "--json").stdout)
        w = [x for x in j["roles"] if x["role"] == "worker"][0]["cache"]
        self.assertEqual((w["value"], w["source"], w["seconds"]), ("5m", "file", 300))


class TestWarning(Base):
    def warns(self, **extra):
        out = self.roles("show", **extra).stdout
        r = self.roles("check", **extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)  # a WARN never fails the check
        return [l for l in out.splitlines() if l.startswith("WARN wake.")], \
            [l for l in r.stdout.splitlines() if l.startswith("WARN wake.")]

    def test_15m_wake_on_5m_warns(self):
        self.write_roles('[wake]\nauth = "cron:15m"\n[cache]\nauth = "5m"\n')
        show, check = self.warns()
        self.assertEqual(len(show), 1, show)
        self.assertIn("wake.auth cron:15m", show[0])
        self.assertIn("5m", show[0])
        self.assertEqual(show, check)

    def test_controls_stay_quiet(self):
        for text in ('[wake]\nauth = "cron:15m"\n[cache]\nauth = "1h"\n',   # 15m wake inside a 1h cache
                     '[wake]\nauth = "event"\n[cache]\nauth = "5m"\n',      # no cron wake
                     '[wake]\nauth = "cron:5m"\n[cache]\nauth = "5m"\n'):   # equal is fine
            self.write_roles(text)
            self.assertEqual(self.warns(), ([], []), text)

    def test_auto_follows_the_env(self):
        self.write_roles('[wake]\nauth = "cron:15m"\n')
        self.assertEqual(self.warns(), ([], []))  # subscription: 1h main-conversation cache
        show, _ = self.warns(CLAUDE_CODE_USE_VERTEX="1")
        auth = [l for l in show if l.startswith("WARN wake.auth ")]
        self.assertEqual(len(auth), 1, show)  # (the kit's INBOX cron:15m warns too there)
        self.assertIn("auto=5m", auth[0])
        # issue #850 (Q849): on Bedrock auto picks 1h for a desk, so a 15m wake fits and nothing warns
        self.assertEqual(self.warns(CLAUDE_CODE_USE_BEDROCK="1"), ([], []))
        show, _ = self.warns(ANTHROPIC_API_KEY="k")
        self.assertEqual(len([l for l in show if l.startswith("WARN wake.auth ")]), 1)

    def test_wake_longer_than_1h_warns_on_auto(self):
        self.write_roles('[wake]\nauth = "cron:2h"\n')
        show, _ = self.warns()
        self.assertEqual(len(show), 1)
        self.assertIn("auto=1h", show[0])

    def test_cache_secs(self):
        import fleet_roles
        self.assertEqual(fleet_roles.cache_secs("auto", {})[0], 3600)
        self.assertEqual(fleet_roles.cache_secs("auto", {"CLAUDE_CODE_USE_VERTEX": "1"})[0], 300)
        self.assertEqual(fleet_roles.cache_secs("auto", {"ANTHROPIC_API_KEY": ""})[0], 3600)
        self.assertEqual(fleet_roles.cache_secs("1h", {"FORCE_PROMPT_CACHING_5M": "1"})[0], 300)
        self.assertEqual(fleet_roles.cache_secs("1h", {"ANTHROPIC_API_KEY": "k"})[0], 3600)


class TestTick(Base):
    def setUp(self):
        super().setUp()
        self.sendlog = os.path.join(self.td, "send.log")
        send = os.path.join(self.td, "send.sh")
        with open(send, "w") as f:
            f.write('#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> ' + self.sendlog + "\n")
        os.chmod(send, 0o755)
        env = self.env(FLEET_TICK_HOOKS_SEND=send, FLEET_TICK_HOOKS_RENEW="/usr/bin/true")
        no_host_tick(env, self.td)
        env["FLEET_ROLES_FILE"] = self.rfile  # this test's own roles.toml (no_host_tick points it at an unwritten one)
        for k in CLEAN + tuple(env):
            old = os.environ.get(k)
            self.addCleanup(self._restore, k, old)
        for k in CLEAN:
            os.environ.pop(k, None)
        os.environ.update(env)
        os.environ.pop("FLEET_NAME", None)
        import fleet_tick_hooks
        self.hooks = fleet_tick_hooks

    def _restore(self, k, old):
        if old is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = old

    def lane(self, cli="claude"):
        return {"name": "AUTH", "role": "auth", "cli": cli, "status": "live", "paneAlive": True,
                "lastActive": NOW - 60, "session_id": "sid-AUTH"}

    def run_hooks(self, lanes, now=NOW):
        os.environ["FLEET_NOW"] = str(now)
        out = []
        self.hooks.run(lambda: lanes, out.append)
        return [l for l in out if l.startswith("WARN cache")]

    def test_tick_warns_once_a_day(self):
        self.write_roles('[wake]\nauth = "cron:15m"\n[cache]\nauth = "5m"\n')
        first = self.run_hooks([self.lane()])
        self.assertEqual(len(first), 1, first)
        self.assertIn("WARN cache AUTH: wake.auth cron:15m", first[0])
        self.assertEqual(self.run_hooks([self.lane()], NOW + 600), [])
        self.assertEqual(len(self.run_hooks([self.lane()], NOW + 86400)), 1)

    def test_tick_quiet_controls(self):
        self.write_roles('[wake]\nauth = "cron:15m"\n[cache]\nauth = "1h"\n')
        self.assertEqual(self.run_hooks([self.lane()]), [])
        self.write_roles('[wake]\nauth = "cron:15m"\n[cache]\nauth = "5m"\n')
        self.assertEqual(self.run_hooks([self.lane(cli="codex")]), [])  # no Claude cache to lose


class TestLaunch(Base):
    def test_no_file_exports_nothing(self):
        rc, out, senv = self.dry("CT1", "prompt", "hi")
        self.assertEqual(rc, 0, out)
        self.assertIsNone(self.exported(out))
        self.assertNotIn(VAR, senv)

    def test_file_worker_value(self):
        self.write_roles('[cache]\nworker = "1h"\n')
        rc, out, senv = self.dry("CT1", "prompt", "hi")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))

    def test_desks_value_reaches_a_desk_not_a_worker(self):
        self.write_roles('[cache]\ndesks = "1h"\n')
        rc, out, senv = self.dry("--role", "auth", "CTAUTH", "prompt", "hi")
        self.assertEqual(rc, 0, out)
        self.assertEqual(senv.get(VAR), "1h")
        rc, out, senv = self.dry("CT2", "prompt", "hi")
        self.assertNotIn(VAR, senv)

    def test_flag_beats_file_and_env_beats_flag(self):
        self.write_roles('[cache]\nworker = "1h"\n')
        rc, out, senv = self.dry("--cache-ttl", "5m", "CT1", "prompt", "hi")
        self.assertEqual((self.exported(out), senv.get(VAR)), ("5m", "5m"))
        rc, out, senv = self.dry("--cache-ttl", "5m", "--env", VAR + "=1h", "CT1", "prompt", "hi")
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))

    def test_flag_auto_exports_nothing(self):
        self.write_roles('[cache]\nworker = "1h"\n')
        rc, out, senv = self.dry("--cache-ttl", "auto", "CT1", "prompt", "hi")
        self.assertIsNone(self.exported(out))
        self.assertNotIn(VAR, senv)

    def test_goal_cache_ttl(self):
        self.write_roles('[cache]\nworker = "5m"\n')
        g = os.path.join(self.td, "ct.goal.json")
        subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "new", g, "--goal", "cache ttl goal test",
                        "--report-to", "ROUTE"], env=self.env(), capture_output=True, text=True, timeout=60, check=True)
        with open(g) as f:
            d = json.load(f)
        d["cacheTtl"] = "1h"
        with open(g, "w") as f:
            json.dump(d, f)
        cond = os.path.join(self.td, "cond.txt")
        with open(cond, "w") as f:
            f.write(subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "condition", g], env=self.env(),
                                   capture_output=True, text=True, timeout=60, check=True).stdout)
        rc, out, senv = self.dry("CTG", "goal", cond)
        self.assertEqual(rc, 0, out)
        self.assertEqual(senv.get(VAR), "1h")
        rc, out, senv = self.dry("--cache-ttl", "5m", "CTG", "goal", cond)
        self.assertEqual(senv.get(VAR), "5m")

    def test_codex_gets_a_note_and_nothing(self):
        self.write_roles('[cache]\nworker = "1h"\n')
        rc, out, _ = self.dry("CTX", "prompt", "hi", cli="codex")
        self.assertEqual(rc, 0, out)
        self.assertIn("no prompt-cache TTL setting, so the 1h cache TTL (file)", out)
        self.assertIsNone(self.exported(out))
        self.assertNotIn(VAR + "=", out)

    def test_bad_flag_dies(self):
        rc, out, _ = self.dry("--cache-ttl", "2h", "CT1", "prompt", "hi")
        self.assertNotEqual(rc, 0)
        self.assertIn("--cache-ttl must be 5m, 1h or auto", out)

    def test_resume_keeps_the_flag_value(self):
        self.write_roles('[cache]\nworker = "1h"\n')
        ld = os.path.join(self.state, "launch")
        os.makedirs(ld, exist_ok=True)
        with open(os.path.join(ld, "CTR.launch.json"), "w") as f:
            json.dump({"name": "CTR", "cli": "claude", "mode": "prompt", "role": "worker", "dir": self.td,
                       "env": {}, "cacheTtl": "5m"}, f)
        rc, out, senv = self.dry("CTR", "resume", "11111111-2222-3333-4444-555555555555")
        self.assertEqual(rc, 0, out)
        self.assertEqual(senv.get(VAR), "5m")


class TestBedrockAuto(Base):
    """Issue #850 (Q849): with CLAUDE_CODE_USE_BEDROCK set, auto picks 1h for a standing desk (it wakes every 5-60 min,
    so 1h pays back its higher write cost) and stays 5m for a worker, and says which value it picked and why."""
    BR = {"CLAUDE_CODE_USE_BEDROCK": "1"}

    def get(self, role, *more, **extra):
        """(value, source): the first two columns; get3 keeps the reason column."""
        return self.get3(role, *more, **extra)[:2]

    def get3(self, role, *more, **extra):
        r = self.roles("get", "cache", role, "--source", *more, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return tuple(r.stdout.rstrip("\n").split("\t"))

    def test_get_names_the_pick(self):
        for desk in ("auth", "outbox"):
            self.assertEqual(self.get(desk, **self.BR), ("1h", "auto"), desk)
        for desk in ("route", "decide", "inbox"):  # issue #920: the kit's own 1h comes first, not auto's pick
            self.assertEqual(self.get(desk, **self.BR), ("1h", "kit"), desk)
        self.assertEqual(self.get("worker", **self.BR), ("5m", "auto"))
        v, src, why = self.get3("auth", **self.BR)  # --source alone says why for an auto pick
        self.assertIn("CLAUDE_CODE_USE_BEDROCK", why)
        self.assertIn("desk", why)
        v, src, why = self.get3("worker", "--why", **self.BR)
        self.assertIn("CLAUDE_CODE_USE_BEDROCK", why)
        self.assertIn("worker", why)
        self.assertEqual(self.get3("auth"), ("auto", "kit"))  # no pick: two columns, as before

    def test_controls(self):
        self.assertEqual(self.get("auth"), ("auto", "kit"))  # no Bedrock: unchanged, nothing exported
        self.assertEqual(self.get("auth", CLAUDE_CODE_USE_VERTEX="1"), ("auto", "kit"))
        self.assertEqual(self.get("auth", CLAUDE_CODE_USE_BEDROCK="0"), ("auto", "kit"))
        self.write_roles('[cache]\nauth = "5m"\n')
        self.assertEqual(self.get("auth", **self.BR), ("5m", "file"))  # an explicit value is never auto's pick
        v, src = self.get("outbox", FORCE_PROMPT_CACHING_5M="1", **self.BR)
        self.assertEqual((v, src), ("5m", "auto"))  # Claude's FORCE_PROMPT_CACHING_5M beats every TTL

    def test_show_says_the_pick_and_why(self):
        j = json.loads(self.roles("show", "--json", **self.BR).stdout)
        rows = {x["role"]: x["cache"] for x in j["roles"]}
        self.assertEqual((rows["auth"]["value"], rows["auth"]["source"], rows["auth"]["seconds"]), ("1h", "auto", 3600))
        self.assertEqual((rows["worker"]["value"], rows["worker"]["source"], rows["worker"]["seconds"]),
                         ("5m", "auto", 300))
        self.assertIn("CLAUDE_CODE_USE_BEDROCK", rows["auth"]["why"])
        out = self.roles("show", **self.BR).stdout
        auth = [l for l in out.splitlines() if l.startswith("auth ")][0]
        self.assertIn("1h (auto)", auth)
        self.assertTrue([l for l in out.splitlines() if l.startswith("cache auto:") and "1h" in l
                         and "CLAUDE_CODE_USE_BEDROCK" in l], out)

    def test_desk_launch_exports_1h_worker_nothing(self):
        rc, out, senv = self.dry("--role", "auth", "CTBAUTH", "prompt", "hi", **self.BR)
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))
        rc, out, senv = self.dry("--role", "decide", "CTBDEC", "desk", "hi", **self.BR)  # the fleet desks up path
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))
        rc, out, senv = self.dry("CTBW", "prompt", "hi", **self.BR)  # 5m is Claude's own Bedrock default
        self.assertEqual(rc, 0, out)
        self.assertIsNone(self.exported(out))
        self.assertNotIn(VAR, senv)

    def test_reopen_recorded_auto_picks_again(self):
        ld = os.path.join(self.state, "launch")
        os.makedirs(ld, exist_ok=True)
        with open(os.path.join(ld, "CTBR.launch.json"), "w") as f:
            json.dump({"name": "CTBR", "cli": "claude", "mode": "prompt", "role": "auth", "dir": self.td,
                       "env": {}, "cacheTtl": "auto"}, f)
        rc, out, senv = self.dry("--role", "auth", "CTBR", "resume", "11111111-2222-3333-4444-555555555555", **self.BR)
        self.assertEqual(rc, 0, out)
        self.assertEqual(senv.get(VAR), "1h")
        rc, out, senv = self.dry("--role", "auth", "CTBR", "resume", "11111111-2222-3333-4444-555555555555")
        self.assertEqual(rc, 0, out)
        self.assertNotIn(VAR, senv)  # Bedrock gone: the record kept auto, not the old pick

    def test_bedrock_from_the_env_flag_and_auto_flag(self):
        rc, out, senv = self.dry("--role", "auth", "--env", "CLAUDE_CODE_USE_BEDROCK=1", "CTBAUTH", "prompt", "hi")
        self.assertEqual(rc, 0, out)
        self.assertEqual(senv.get(VAR), "1h")
        rc, out, senv = self.dry("--role", "auth", "--cache-ttl", "auto", "CTBAUTH", "prompt", "hi", **self.BR)
        self.assertEqual(rc, 0, out)
        self.assertEqual(senv.get(VAR), "1h")

    def test_launch_controls(self):
        rc, out, senv = self.dry("--role", "auth", "CTBAUTH", "prompt", "hi")  # no Bedrock: nothing exported
        self.assertEqual(rc, 0, out)
        self.assertNotIn(VAR, senv)
        self.write_roles('[cache]\nauth = "5m"\n')
        rc, out, senv = self.dry("--role", "auth", "CTBAUTH", "prompt", "hi", **self.BR)
        self.assertEqual(senv.get(VAR), "5m")
        os.remove(self.rfile)  # back to auto: the file's own 5m would rightly print the codex note
        rc, out, _ = self.dry("--role", "auth", "CTBX", "prompt", "hi", cli="codex", **self.BR)
        self.assertEqual(rc, 0, out)
        self.assertNotIn(VAR + "=", out)  # auto's pick is Claude-only: no note, nothing exported
        self.assertNotIn("no prompt-cache TTL setting", out)

    def test_cache_secs_by_role(self):
        import fleet_roles
        self.assertEqual(fleet_roles.cache_secs("auto", self.BR, role="auth")[0], 3600)
        self.assertEqual(fleet_roles.cache_secs("auto", self.BR, role="worker")[0], 300)
        self.assertEqual(fleet_roles.cache_secs("auto", dict(self.BR, ANTHROPIC_API_KEY="k"), role="auth")[0], 3600)


class TestExplicit1h(Base):
    """Issue #920 (Q1349): ROUTE, DECIDE and INBOX, and a worker whose goal waits (an open call or hold, or a PR loop),
    get an explicit 1h prompt cache from the kit default, on the subscription and on Bedrock alike. auto silently drops
    to 5m past the plan's usage limit and on a cloud provider, and these lanes sit idle between wakes for longer."""
    BR = {"CLAUDE_CODE_USE_BEDROCK": "1"}

    def get(self, role, *more, **extra):
        r = self.roles("get", "cache", role, "--source", *more, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return tuple(r.stdout.rstrip("\n").split("\t"))[:2]

    def goal(self, name, **fields):
        g = os.path.join(self.td, name + ".goal.json")
        subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "new", g, "--goal", "explicit cache goal " + name,
                        "--report-to", "ROUTE"], env=self.env(), capture_output=True, text=True, timeout=60, check=True)
        with open(g) as f:
            d = json.load(f)
        d.update(fields)
        with open(g, "w") as f:
            json.dump(d, f)
        cond = os.path.join(self.td, name + ".cond.txt")
        with open(cond, "w") as f:
            f.write(subprocess.run([os.path.join(ROOT, "bin", "fleet-goal"), "condition", g], env=self.env(),
                                   capture_output=True, text=True, timeout=60, check=True).stdout)
        return g, cond

    OPEN = [{"id": "Q7", "question": "which one?", "status": "open", "blocks": ["P1"]}]

    def test_kit_default_per_role(self):
        for role in ("route", "decide", "inbox"):
            self.assertEqual(self.get(role), ("1h", "kit"), role)
            self.assertEqual(self.get(role, **self.BR), ("1h", "kit"), role)
        for role in ("auth", "outbox", "worker"):
            self.assertEqual(self.get(role), ("auto", "kit"), role)  # controls: auto as before

    def test_file_beats_the_kit_default(self):
        self.write_roles('[cache]\ndesks = "5m"\n')
        self.assertEqual(self.get("route"), ("5m", "file"))
        self.write_roles('[cache]\ndecide = "auto"\n')
        self.assertEqual(self.get("decide"), ("auto", "file"))
        self.assertEqual(self.get("route"), ("1h", "kit"))

    def test_desk_launch_exports_1h_on_the_subscription(self):
        for role, name in (("route", "CTXROUTE"), ("decide", "CTXDECIDE"), ("inbox", "CTXINBOX")):
            rc, out, senv = self.dry("--role", role, name, "desk", "hi")
            self.assertEqual(rc, 0, out)
            self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"), role)
        rc, out, senv = self.dry("--role", "outbox", "CTXOUTBOX", "desk", "hi")  # control: still auto
        self.assertEqual(rc, 0, out)
        self.assertNotIn(VAR, senv)

    def test_desk_launch_exports_1h_on_bedrock(self):
        rc, out, senv = self.dry("--role", "decide", "CTXDECIDE", "desk", "hi", **self.BR)
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))

    def test_waiting_worker_gets_1h(self):
        g, cond = self.goal("ctxwait", openCalls=self.OPEN)
        self.assertEqual(self.get("worker", "--goal", g), ("1h", "kit"))
        rc, out, senv = self.dry("CTXWAIT", "goal", cond)
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))
        rc, out, senv = self.dry("CTXWAIT", "goal", cond, **self.BR)
        self.assertEqual((self.exported(out), senv.get(VAR)), ("1h", "1h"))
        g, cond = self.goal("ctxloop", prLoop={"key": "o/r#1", "as": "author", "lane": "CTXLOOP"})
        self.assertEqual(self.get("worker", "--goal", g), ("1h", "kit"))

    def test_worker_that_does_not_wait_keeps_auto(self):
        g, cond = self.goal("ctxdone", openCalls=[dict(self.OPEN[0], status="answered")])
        self.assertEqual(self.get("worker", "--goal", g), ("auto", "kit"))
        rc, out, senv = self.dry("CTXDONE", "goal", cond)
        self.assertEqual(rc, 0, out)
        self.assertNotIn(VAR, senv)
        rc, out, senv = self.dry("CTXDONE", "goal", cond, **self.BR)  # Bedrock: Claude's own 5m, nothing exported
        self.assertNotIn(VAR, senv)
        self.write_roles('[cache]\nworker = "5m"\n')  # the file beats the kit's waiting-lane default
        g, cond = self.goal("ctxwait5", openCalls=self.OPEN)
        self.assertEqual(self.get("worker", "--goal", g), ("5m", "file"))

    def test_other_cli_desk_gets_no_note(self):
        rc, out, _ = self.dry("--role", "decide", "CTXCDX", "desk", "hi", cli="codex")
        self.assertEqual(rc, 0, out)
        self.assertNotIn(VAR + "=", out)
        self.assertNotIn("no prompt-cache TTL setting", out)


if __name__ == "__main__":
    unittest.main()
