"""Issue #147: `fleet cost-mode on|off|status`, one preset switch layered over #143's per-role settings (roles.toml)
and #142's WATCH/LEARN auto store.

- The preset sits between roles.toml and the kit: CLI flag > roles.toml > cost-mode preset > kit (source "cost-mode").
  It is applied at one choke point (fleet_roles.resolve), so `fleet roles get`, `show --json` (fleet-desks role_val),
  idle_park_secs and the tick-hooks "anything configured?" gate all see it.
- `on` turns WATCH and LEARN auto off through fleet_auto.set_auto (by "cost-mode") after snapshotting their auto.json
  entries; `off` puts those entries back exactly (fleet_auto.restore_entry), unless a manual flip happened meanwhile.
- Status says the mode is active, its source, and every key it set per role with the winner and where it came from.
- The spend guard: `lib/fleet_cost_mode.py guard [--yes]`, `is-on`, `ls-line`.
- Mode off and no roles.toml: every `fleet roles get` is byte-identical to v0.38.0 (6866737).

Fixtures are acme/widget only. Run: python3 -m unittest test/test_cost_mode.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FLEET = os.path.join(ROOT, "bin", "fleet")
LIB = os.path.join(ROOT, "lib")
ROLES_PY = os.path.join(LIB, "fleet_roles.py")
COST_PY = os.path.join(LIB, "fleet_cost_mode.py")
V038 = "6866737"
T0 = "2026-12-01T14:02:00Z"
T1 = "2026-12-01T15:30:00Z"
DESK_ROLES = ("route", "decide", "auth", "watch", "learn", "browse")
ALL_ROLES = DESK_ROLES + ("worker", "probe")
SYS_PY = "/usr/bin/python3"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fleet-cost-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.state)
        with open(os.path.join(self.state, "roster.json"), "w") as f:  # a fleet that still runs WATCH: on a 1.x kit a desk with no roster row is retired (#505)
            json.dump({"WATCH": {"name": "WATCH", "role": "watch"}}, f)
        self.roles = os.path.join(self.dir, "cfg", "roles.toml")

    def env(self, now=T0, extra=None):
        e = {k: v for k, v in os.environ.items() if not k.startswith("FLEET_")}
        e.update({"FLEET_STATE": self.state, "FLEET_ROLES_FILE": self.roles, "FLEET_TMUX_SOCKET": "cost-test-none",
                  "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1"})
        if now:
            e["FLEET_AUTO_NOW"] = now
            e["FLEET_COST_NOW"] = now
        e.update(extra or {})
        return e

    def fleet(self, *args, now=T0, extra=None):
        return subprocess.run([FLEET, *args], capture_output=True, text=True, env=self.env(now, extra), timeout=60)

    def py(self, script, *args, now=T0, extra=None, py="python3"):
        return subprocess.run([py, script, *args], capture_output=True, text=True, env=self.env(now, extra),
                              timeout=60)

    def ok(self, p):
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def write_roles(self, text):
        os.makedirs(os.path.dirname(self.roles), exist_ok=True)
        with open(self.roles, "w") as f:
            f.write(text)

    def get(self, setting, role=None, *more, extra=None):
        args = ["roles", "get", setting] + ([role] if role else []) + list(more) + ["--source"]
        out = self.ok(self.fleet(*args, extra=extra)).stdout.rstrip("\n")
        return tuple(out.split("\t"))

    def auto_path(self):
        return os.path.join(self.state, "auto.json")

    def auto_bytes(self):
        try:
            with open(self.auto_path(), "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None

    def auto_dict(self):
        b = self.auto_bytes()
        return json.loads(b) if b else {}

    def cost_state(self):
        with open(os.path.join(self.state, "cost-mode.json")) as f:
            return json.load(f)

    def log_rows(self, kind=None):
        p = os.path.join(self.state, "decisions-log.jsonl")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        return [r for r in rows if kind is None or r.get("kind") == kind]

    def goal(self, complexity):
        p = os.path.join(self.dir, "goal-%s.json" % complexity)
        doc = {"goal": "widget refactor"}
        if complexity != "missing":
            doc["complexity"] = complexity
        with open(p, "w") as f:
            json.dump(doc, f)
        return p


class TestPreset(Base):
    """Requirement 1: the preset's values resolve with the mode on."""

    def test_preset_values_resolve_with_the_mode_on(self):
        self.ok(self.fleet("cost-mode", "on", "all"))  # #267: the model part is asked for
        for r in ALL_ROLES:
            self.assertEqual(self.get("model", r), ("sonnet", "cost-mode"), r)
        for r in ("route", "decide", "watch", "learn", "browse"):
            self.assertEqual(self.get("wake", r), ("event", "cost-mode"), r)
        self.assertEqual(self.get("wake", "auth"), ("expiry", "cost-mode"))
        self.assertEqual(self.get("wake", "worker"), ("", "kit"))
        for r in ("auth", "watch", "learn", "browse"):
            self.assertEqual(self.get("idle_park", r), ("15m", "cost-mode"), r)
        for r in ("route", "decide", "listen", "worker"):  # #230: LISTEN is never parked, cost mode included
            self.assertEqual(self.get("idle_park", r), ("off", "kit"), r)
        # untouched by the preset
        self.assertEqual(self.get("cost_tag", "route"), ("", "kit"))
        self.assertEqual(self.get("desks"), ("ROUTE DECIDE AUTH OUTBOX INBOX", "kit"))  # #587
        self.assertEqual(self.get("register_renew"), ("", "kit"))
        # the model preset is Claude only
        self.assertEqual(self.get("model", "route", "--cli", "codex"), ("", "kit"))
        # the mode never writes roles.toml
        self.assertFalse(os.path.exists(self.roles))

    def test_env_on_without_state_applies_the_preset_and_leaves_auto_alone(self):
        self.assertEqual(self.get("model", "route", extra={"FLEET_COST_MODE": "on", "FLEET_COST_MODE_PARTS": "all"}), ("sonnet", "cost-mode"))
        self.assertIsNone(self.auto_bytes())
        p = self.ok(self.fleet("cost-mode", "status", "--json", extra={"FLEET_COST_MODE": "on"}))
        j = json.loads(p.stdout)
        self.assertTrue(j["on"])
        self.assertEqual(j["source"], "env")
        p = self.ok(self.fleet("cost-mode", "status", extra={"FLEET_COST_MODE": "on"}))
        self.assertIn("cost mode: on (FLEET_COST_MODE=on)", p.stdout)

    def test_env_off_beats_the_state_file(self):
        self.ok(self.fleet("cost-mode", "on"))
        self.assertEqual(self.get("model", "route", extra={"FLEET_COST_MODE": "off"}), ("opus", "kit"))
        j = json.loads(self.ok(self.fleet("cost-mode", "status", "--json", extra={"FLEET_COST_MODE": "off"})).stdout)
        self.assertFalse(j["on"])
        self.assertEqual(j["source"], "env")

    def test_is_on_exit_codes(self):
        self.assertEqual(self.py(COST_PY, "is-on").returncode, 1)
        self.ok(self.fleet("cost-mode", "on"))
        self.assertEqual(self.py(COST_PY, "is-on").returncode, 0)
        self.assertEqual(self.py(COST_PY, "is-on", extra={"FLEET_COST_MODE": "off"}).returncode, 1)
        self.ok(self.fleet("cost-mode", "off"))
        self.assertEqual(self.py(COST_PY, "is-on").returncode, 1)
        self.assertEqual(self.py(COST_PY, "is-on", extra={"FLEET_COST_MODE": "on"}).returncode, 0)

    def test_roles_toml_beats_the_preset_key_by_key(self):
        self.write_roles('[model]\nroute = "opus"\n\n[idle_park]\nauth = "off"\n\n[wake]\nlearn = "cron:30m"\n')
        self.ok(self.fleet("cost-mode", "on", "all"))  # #267: the model part is asked for
        self.assertEqual(self.get("model", "route"), ("opus", "file"))
        self.assertEqual(self.get("model", "decide"), ("sonnet", "cost-mode"))
        self.assertEqual(self.get("idle_park", "auth"), ("off", "file"))
        self.assertEqual(self.get("idle_park", "watch"), ("15m", "cost-mode"))
        self.assertEqual(self.get("wake", "learn"), ("cron:30m", "file"))
        self.assertEqual(self.get("wake", "watch"), ("event", "cost-mode"))

    def test_worker_model_follows_goal_complexity(self):
        self.ok(self.fleet("cost-mode", "on", "all"))  # #267: the model part is asked for
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(3)), ("sonnet", "cost-mode"))
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(4)), ("opus", "cost-mode"))
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(9)), ("opus", "cost-mode"))
        self.assertEqual(self.get("model", "worker", "--goal", self.goal("missing")), ("sonnet", "cost-mode"))
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(True)), ("sonnet", "cost-mode"))
        self.assertEqual(self.get("model", "worker", "--goal", os.path.join(self.dir, "nope.json")),
                         ("sonnet", "cost-mode"))
        p = self.ok(self.fleet("roles", "get", "model", "worker", "--goal", self.goal("missing"), "--source", "--why"))
        v, src, why = p.stdout.rstrip("\n").split("\t")
        self.assertEqual((v, src), ("sonnet", "cost-mode"))
        self.assertIn("no complexity", why)
        p = self.ok(self.fleet("roles", "get", "model", "worker", "--goal", self.goal(5), "--source", "--why"))
        self.assertEqual(p.stdout.rstrip("\n").split("\t")[:2], ["opus", "cost-mode"])
        self.assertIn("complexity 5 >= 4", p.stdout)
        # --why alone: value then the reason
        p = self.ok(self.fleet("roles", "get", "model", "worker", "--goal", self.goal(3), "--why"))
        self.assertEqual(p.stdout.split("\t")[0], "sonnet")
        # the threshold is a roles.toml key
        self.write_roles("cost_worker_top_model_min_complexity = 6\n")
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(5)), ("sonnet", "cost-mode"))
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(6)), ("opus", "cost-mode"))
        # roles.toml [model] worker beats the preset; the mode off means the kit
        self.write_roles('[model]\nworker = "haiku"\n')
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(9)), ("haiku", "file"))
        self.ok(self.fleet("cost-mode", "off"))
        os.remove(self.roles)
        self.assertEqual(self.get("model", "worker", "--goal", self.goal(1)), ("opus", "kit"))

    def test_new_top_level_keys_validate_with_line_and_key(self):
        bad = [
            ("cost_worker_top_model_min_complexity = 0\n", 1, "cost_worker_top_model_min_complexity"),
            ("\ncost_worker_top_model_min_complexity = 11\n", 2, "cost_worker_top_model_min_complexity"),
            ('cost_worker_top_model_min_complexity = "4"\n', 1, "cost_worker_top_model_min_complexity"),
            ("cost_worker_top_model_min_complexity = true\n", 1, "cost_worker_top_model_min_complexity"),
            ("cost_fresh_context_tokens = 999\n", 1, "cost_fresh_context_tokens"),
            ("cost_cap = 0\n", 1, "cost_cap"),
            ("cost_cap = -2.5\n", 1, "cost_cap"),
            ('cost_cap = "80"\n', 1, "cost_cap"),
            ('cost_source = ""\n', 1, "cost_source"),
            ("cost_source = 7\n", 1, "cost_source"),
        ]
        bad += [('[wake]\nprobe = "event"\n', 2, "wake.probe"), ('[idle_park]\nprobe = "15m"\n', 2, "idle_park.probe")]
        for text, line, key in bad:
            self.write_roles(text)
            p = self.fleet("roles", "check")
            self.assertEqual(p.returncode, 1, text)
            self.assertIn(":%d: key %s:" % (line, key), p.stdout, text)
        self.write_roles('cost_worker_top_model_min_complexity = 5\ncost_fresh_context_tokens = 90000\n'
                         'cost_cap = 80.5\ncost_source = "acme-spend --today"\n')
        self.ok(self.fleet("roles", "check"))
        self.write_roles('[model]\nprobe = "haiku"\n')
        self.ok(self.fleet("roles", "check"))
        self.assertEqual(self.get("model", "probe"), ("haiku", "file"))
        self.write_roles('cost_worker_top_model_min_complexity = 5\ncost_fresh_context_tokens = 90000\n'
                         'cost_cap = 80.5\ncost_source = "acme-spend --today"\n')
        self.assertEqual(self.get("cost_cap"), ("80.5", "file"))
        self.assertEqual(self.get("cost_source"), ("acme-spend --today", "file"))
        self.assertEqual(self.get("cost_fresh_context_tokens"), ("90000", "file"))
        self.assertEqual(self.get("cost_worker_top_model_min_complexity"), ("5", "file"))
        os.remove(self.roles)
        self.assertEqual(self.get("cost_fresh_context_tokens"), ("120000", "kit"))
        self.assertEqual(self.get("cost_worker_top_model_min_complexity"), ("4", "kit"))
        self.assertEqual(self.get("cost_cap"), ("", "kit"))


class TestReaders(Base):
    """Every reader of the per-role settings sees the preset with NO roles.toml and the mode on."""

    def setUp(self):
        Base.setUp(self)
        self.ok(self.fleet("cost-mode", "on", "all"))
        self.assertFalse(os.path.exists(self.roles))

    def inproc(self, code):
        return self.ok(self.py("-c", "import sys; sys.path.insert(0, %r)\n%s" % (LIB, code))).stdout

    def test_reader_resolve(self):
        out = self.inproc("import fleet_roles as r; print(r.resolve('model', 'auth')); print(r.resolve('wake', 'auth'))")
        self.assertEqual(out.splitlines(), ["('sonnet', 'cost-mode')", "('expiry', 'cost-mode')"])

    def test_reader_resolve_with_explicit_settings(self):
        out = self.inproc("import fleet_roles as r; print(r.resolve('idle_park', 'watch', settings={}))")
        self.assertEqual(out.strip(), "('15m', 'cost-mode')")

    def test_reader_show_json(self):
        j = json.loads(self.ok(self.fleet("roles", "show", "--json")).stdout)
        rows = {r["role"]: r for r in j["roles"]}
        self.assertEqual(rows["route"]["model"], {"value": "sonnet", "source": "cost-mode"})
        self.assertEqual(rows["probe"]["model"], {"value": "sonnet", "source": "cost-mode"})
        self.assertEqual(rows["auth"]["idle_park"], {"value": "15m", "source": "cost-mode"})
        self.assertEqual(rows["auth"]["wake"], {"value": "expiry", "source": "cost-mode"})
        self.assertTrue(j["costMode"]["on"])
        text = self.ok(self.fleet("roles", "show")).stdout
        self.assertIn("sonnet (cost-mode)", text)
        self.assertIn("cost mode: on", text)

    def test_reader_idle_park_secs(self):
        out = self.inproc("import fleet_roles as r; print([r.idle_park_secs(x) for x in "
                          "('auth', 'watch', 'learn', 'browse', 'route', 'decide')])")
        self.assertEqual(out.strip(), "[900, 900, 900, 900, None, None]")

    def test_reader_lifecycle_desk_idle_park_secs(self):
        """bin/fleet-lifecycle's embedded python (PYLIB, run as `python3 -I -c "$PYLIB"` with FLEET_KIT_LIB) reads
        idle_park through fleet_roles: the tick's park action and `park DESK` both key on desk_idle_park_secs."""
        with open(os.path.join(ROOT, "bin", "fleet-lifecycle")) as f:
            text = f.read()
        start = text.index("\n", text.index("PYLIB <<'PY'")) + 1
        pylib = text[start:text.index("\nPY\n", start)]
        code = "g = {'__name__': 'fleet_lifecycle_pylib'}\nexec(compile(%r, 'PYLIB', 'exec'), g)\n" \
               "print([g['desk_idle_park_secs'](r) for r in ('auth', 'watch', 'route')])" % pylib
        lc_env = {"FLEET_KIT_LIB": LIB, "FLEET_CLAUDE_HOME": os.path.join(self.dir, "claude"),
                  "CODEX_HOME": os.path.join(self.dir, "codex")}
        p = self.ok(self.py("-I", "-c", code, extra=lc_env))
        self.assertEqual(p.stdout.strip(), "[900, 900, None]")
        self.ok(self.fleet("cost-mode", "off"))
        p = self.ok(self.py("-I", "-c", code, extra=lc_env))
        self.assertEqual(p.stdout.strip(), "[None, None, None]")

    def test_reader_tick_hooks_gate(self):
        code = ("import fleet_tick_hooks as h\ncalled = []\n"
                "h.run(lambda: called.append(1) or [], print)\nprint('FACTS', len(called))")
        self.assertIn("FACTS 1", self.inproc(code))
        self.ok(self.fleet("cost-mode", "off"))
        self.assertIn("FACTS 0", self.inproc(code))


class TestOffRestores(Base):
    """Requirement 2: off restores exactly the prior settings: roles resolution AND auto.json."""

    def all_gets(self, extra=None):
        out = {}
        for s in ("model", "wake", "idle_park"):
            for r in ALL_ROLES:
                for cli in ("claude", "codex"):
                    out[(s, r, cli)] = self.get(s, r, "--cli", cli, extra=extra)
        for s in ("cost_tag", "desks", "register_renew"):
            out[(s,)] = self.get(s, extra=extra)
        return out

    def test_off_restores_roles_resolution_exactly(self):
        self.write_roles('[model]\nroute = "opus"\n\n[idle_park]\nwatch = "30m"\n')
        before = self.all_gets()
        self.ok(self.fleet("cost-mode", "on"))
        during = self.all_gets()
        self.assertNotEqual(before, during)
        self.ok(self.fleet("cost-mode", "off"))
        self.assertEqual(before, self.all_gets())

    def roundtrip(self, setup):
        for args in setup:
            self.ok(self.fleet("auto", *args))
        b_bytes, b_dict = self.auto_bytes(), self.auto_dict()
        p = self.ok(self.fleet("cost-mode", "on", now=T1))
        self.assertEqual(self.auto_dict()["watch"]["by"], "cost-mode")
        self.assertEqual(self.auto_dict()["learn"]["by"], "cost-mode")
        self.assertIn("auto", p.stdout)
        self.ok(self.fleet("cost-mode", "off", now=T1))
        return b_bytes, b_dict

    def test_auto_restored_when_there_was_no_auto_json(self):
        _, b_dict = self.roundtrip([])
        self.assertEqual(b_dict, {})
        self.assertEqual(self.auto_dict(), {})

    def test_auto_restored_byte_exact_after_off_for_2h(self):
        b_bytes, _ = self.roundtrip([("off", "watch", "--for", "2h")])
        self.assertIsNotNone(b_bytes)
        self.assertEqual(self.auto_bytes(), b_bytes)
        self.assertEqual(self.auto_dict()["watch"]["until"], "2026-12-01T16:02:00Z")
        self.assertNotIn("learn", self.auto_dict())

    def test_auto_restored_byte_exact_after_plain_off(self):
        b_bytes, _ = self.roundtrip([("off",)])
        self.assertEqual(self.auto_bytes(), b_bytes)

    def test_manual_flip_mid_mode_is_kept(self):
        self.ok(self.fleet("auto", "off", "learn", "--why", "acme freeze"))
        before_learn = self.auto_dict()["learn"]
        self.ok(self.fleet("cost-mode", "on", now=T1))
        # by hand while the mode is on: WATCH back on (the key goes away), LEARN off with a new reason
        self.ok(self.fleet("auto", "on", "watch", now=T1, extra={"FLEET_NAME": "ROUTE"}))
        self.ok(self.fleet("auto", "off", "learn", "--why", "widget audit", now=T1, extra={"FLEET_NAME": "ROUTE"}))
        manual = self.auto_dict()
        self.assertEqual(manual["listen"]["by"], "cost-mode")  # #208: LISTEN was not flipped by hand
        p = self.ok(self.fleet("cost-mode", "off", now=T1))
        # cost-mode off restores LISTEN to its entry from before (#230: the first `auto off learn` wrote it as on)
        manual["listen"] = {"on": True}
        self.assertEqual(self.auto_dict(), manual)
        self.assertNotEqual(self.auto_dict()["learn"], before_learn)
        self.assertIn("WATCH auto kept", p.stdout)
        self.assertIn("LEARN auto kept", p.stdout)

    def test_manual_flip_on_one_desk_restores_the_other(self):
        self.ok(self.fleet("cost-mode", "on", now=T1))
        self.ok(self.fleet("auto", "on", "watch", now=T1))
        p = self.ok(self.fleet("cost-mode", "off", now=T1))
        self.assertEqual(self.auto_dict(), {})
        self.assertIn("WATCH auto kept", p.stdout)
        self.assertNotIn("LEARN auto kept", p.stdout)

    def test_second_on_keeps_auto_prior_and_touches_nothing(self):
        self.ok(self.fleet("auto", "off", "watch", "--for", "2h"))
        b_bytes = self.auto_bytes()
        self.ok(self.fleet("cost-mode", "on", now=T1))
        prior = self.cost_state()["autoPrior"]
        self.assertEqual(prior["watch"]["until"], "2026-12-01T16:02:00Z")
        self.assertIsNone(prior["learn"])
        self.ok(self.fleet("auto", "on", "learn", now=T1))  # a manual flip...
        mid = self.auto_bytes()
        p = self.ok(self.fleet("cost-mode", "on", now=T1))  # ...that a second `on` must not stamp over
        self.assertIn("already on", p.stdout)
        self.assertEqual(self.cost_state()["autoPrior"], prior)
        self.assertEqual(self.auto_bytes(), mid)
        self.ok(self.fleet("cost-mode", "off", now=T1))
        self.assertEqual(json.loads(self.auto_bytes()), dict(json.loads(b_bytes), learn={"on": True}))  # the flip stays

    def test_off_when_already_off_touches_nothing(self):
        self.ok(self.fleet("auto", "off", "watch"))
        b = self.auto_bytes()
        p = self.ok(self.fleet("cost-mode", "off"))
        self.assertIn("already off", p.stdout)
        self.assertEqual(self.auto_bytes(), b)
        self.assertEqual(self.log_rows("cost-mode"), [])

    def test_every_flip_logs_a_cost_mode_row(self):
        self.ok(self.fleet("cost-mode", "on", extra={"FLEET_NAME": "ROUTE"}))
        self.ok(self.fleet("cost-mode", "off", now=T1))
        rows = self.log_rows("cost-mode")
        self.assertEqual([(r["on"], r["by"], r["at"]) for r in rows], [(True, "ROUTE", T0), (False, "human", T1)])
        for r in rows:
            self.assertTrue(r["text"])
        st = self.cost_state()
        self.assertFalse(st["on"])
        auto_rows = self.log_rows("auto")
        self.assertTrue(any(r["by"] == "cost-mode" and r["on"] is False for r in auto_rows))
        self.assertTrue(any(r["on"] is True and r["desk"] == "watch" for r in auto_rows))

    def test_on_state_file_shape(self):
        self.ok(self.fleet("cost-mode", "on", extra={"FLEET_NAME": "ROUTE"}))
        st = self.cost_state()
        self.assertEqual((st["on"], st["since"], st["by"]), (True, T0, "ROUTE"))
        self.assertEqual(st["autoPrior"], {"watch": None, "learn": None, "listen": None})


class TestStatus(Base):
    """Requirement 3: status shows that the preset is active and what it changed."""

    def roster(self, rows):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump(rows, f)

    def test_status_shows_active_and_what_changed(self):
        self.write_roles('[model]\nroute = "opus"\n\n[wake]\nwatch = "cron:10m"\nlearn = "cron:15m"\n')
        self.roster({"acme-w1": {"name": "acme-w1", "role": "worker", "cli": "claude", "model": "opus",
                                 "status": "live"},
                     "WATCH": {"name": "WATCH", "role": "watch", "cli": "claude", "model": "sonnet"},
                     "AUTH": {"name": "AUTH", "role": "auth", "cli": "claude", "model": "opus", "status": "parked"},
                     "acme-legacy-custom": {"name": "acme-legacy-custom", "role": "worker", "cli": "claude",
                                            "model": "haiku"},
                     "acme-file": {"name": "acme-file", "role": "worker", "cli": "claude", "model": "haiku",
                                   "modelSource": "file", "effortSource": "kit"},
                     "acme-flag": {"name": "acme-flag", "role": "worker", "cli": "claude", "model": "haiku",
                                   "modelSource": "flag", "effortSource": "kit"},
                     "acme-x": {"name": "acme-x", "role": "worker", "cli": "codex", "model": None,
                                "status": "live"}})
        self.ok(self.fleet("cost-mode", "on", "all", extra={"FLEET_NAME": "ROUTE"}))
        p = self.ok(self.fleet("cost-mode", "status"))
        out = p.stdout
        self.assertIn("cost mode: on (since 14:02 by ROUTE)", out)
        self.assertIn("auth idle_park 15m (cost-mode)", out)
        self.assertIn("auth wake expiry (cost-mode)", out)
        self.assertIn("decide model sonnet (cost-mode)", out)
        self.assertIn("route model opus (roles.toml beats cost-mode)", out)
        self.assertIn("watch wake cron:10m (roles.toml beats cost-mode)", out)
        self.assertIn("worker model sonnet (cost-mode; goal complexity >= 4 gets opus)", out)
        self.assertIn("WATCH before: auto: on; now: auto: off (since 14:02)", out)
        self.assertIn("lane acme-w1 (worker) runs opus; cost mode picks sonnet", out)
        self.assertNotIn("lane WATCH", out)
        self.assertNotIn("lane AUTH", out)
        self.assertNotIn("lane acme-x", out)
        self.assertIn("WARN dead zone: watch wake cron:10m", out)
        self.assertNotIn("dead zone: learn", out)
        self.assertIn("spend: no cost_cap", out)
        j = json.loads(self.ok(self.fleet("cost-mode", "status", "--json")).stdout)
        self.assertTrue(j["on"])
        self.assertEqual((j["source"], j["since"], j["by"]), ("state", T0, "ROUTE"))
        keys = {(k["role"], k["setting"]): k for k in j["keys"]}
        self.assertEqual(keys[("auth", "idle_park")]["value"], "15m")
        self.assertEqual(keys[("auth", "idle_park")]["source"], "cost-mode")
        self.assertEqual(keys[("route", "model")]["source"], "file")
        self.assertEqual(keys[("route", "model")]["preset"], "sonnet")
        self.assertEqual(j["auto"]["watch"]["prior"], None)
        self.assertFalse(j["auto"]["watch"]["now"]["on"])
        self.assertEqual([x["name"] for x in j["lanes"]], ["acme-w1"])
        self.assertEqual([x["role"] for x in j["deadZone"]], ["watch"])

    def test_status_when_off(self):
        p = self.ok(self.fleet("cost-mode", "status"))
        self.assertIn("cost mode: off", p.stdout)
        self.assertNotIn("(cost-mode)", p.stdout)
        j = json.loads(self.ok(self.fleet("cost-mode", "status", "--json")).stdout)
        self.assertFalse(j["on"])
        self.assertEqual(j["keys"], [])
        self.assertEqual(j["source"], "default")


class TestSpendGuard(Base):
    def source(self, body):
        p = os.path.join(self.dir, "spend.sh")
        with open(p, "w") as f:
            f.write("#!/bin/sh\necho run >> %s\n%s\n" % (os.path.join(self.dir, "spend.runs"), body))
        os.chmod(p, 0o755)
        return p

    def runs(self):
        try:
            with open(os.path.join(self.dir, "spend.runs")) as f:
                return len(f.read().splitlines())
        except FileNotFoundError:
            return 0

    def setup(self, body, cap=100, on=True):
        self.write_roles('cost_cap = %s\ncost_source = "%s"\n' % (cap, self.source(body)))
        if on:
            self.ok(self.fleet("cost-mode", "on"))

    def guard(self, *args, **kw):
        return self.py(COST_PY, "guard", *args, **kw)

    def test_mode_off_never_runs_the_source(self):
        self.setup("echo 500", on=False)
        p = self.guard()
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        self.assertEqual(self.runs(), 0)

    def test_no_cap_passes(self):
        self.ok(self.fleet("cost-mode", "on"))
        p = self.guard()
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.runs(), 0)

    def test_under_80_is_silent(self):
        self.setup("echo 79")
        p = self.guard()
        self.assertEqual((p.returncode, p.stderr), (0, ""))

    def test_80_warns(self):
        self.setup("echo 80")
        p = self.guard()
        self.assertEqual(p.returncode, 0)
        self.assertIn("WARN spend 80 of cap 100 today (80%, cost mode)", p.stderr)

    def test_100_fails_without_yes_and_passes_with_it(self):
        self.setup("echo 100; echo acme-w1 60; echo WATCH 25; echo AUTH 10; echo ROUTE 5")
        p = self.guard()
        self.assertEqual(p.returncode, 1)
        self.assertIn("FAIL spend 100 of cap 100 today (cost mode): pass --yes to launch anyway", p.stderr)
        p = self.guard("--yes")
        self.assertEqual(p.returncode, 0)
        self.assertIn("WARN spend 100 of cap 100 today (cost mode): over the cap, launching anyway (--yes)", p.stderr)
        out = self.ok(self.fleet("cost-mode", "status")).stdout
        self.assertIn("spend: 100 of cap 100 today (100%); top lanes: acme-w1 60, WATCH 25, AUTH 10", out)
        self.assertNotIn("ROUTE 5", out)

    def test_failing_source_is_spend_unknown(self):
        self.setup("echo not-a-number")
        p = self.guard()
        self.assertEqual(p.returncode, 0)
        self.assertIn("spend unknown", p.stderr)
        self.setup("exit 3")  # a new cost_source is a new cache key
        p = self.guard()
        self.assertEqual(p.returncode, 0)
        self.assertIn("spend unknown", p.stderr)

    def test_slow_source_times_out_as_unknown(self):
        self.setup("sleep 30; echo 500")
        p = self.guard(extra={"FLEET_COST_SOURCE_TIMEOUT": "1"})
        self.assertEqual(p.returncode, 0)
        self.assertIn("spend unknown", p.stderr)
        self.assertIn("timed out", p.stderr)

    def test_source_result_is_cached_60s(self):
        self.setup("echo 10")
        self.guard()
        self.guard(now="2026-12-01T14:02:59Z")
        self.assertEqual(self.runs(), 1)
        self.guard(now="2026-12-01T14:03:01Z")
        self.assertEqual(self.runs(), 2)

    def test_ls_line(self):
        p = self.py(COST_PY, "ls-line")
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        self.setup("echo 82")
        self.ok(self.fleet("cost-mode", "off"))
        self.ok(self.fleet("cost-mode", "on", extra={"FLEET_NAME": "ROUTE"}))
        p = self.ok(self.py(COST_PY, "ls-line"))
        self.assertEqual(p.stdout, "cost mode: on (since 14:02 by ROUTE), parts wake idle_park auto, spend 82% of cap\n")
        p = self.ok(self.py(COST_PY, "ls-line", extra={"FLEET_COST_MODE": "on"}))
        self.assertTrue(p.stdout.startswith("cost mode: on (FLEET_COST_MODE=on)"), p.stdout)


class TestCompat(Base):
    def test_mode_off_no_roles_toml_matches_v038_except_for_new_defaults(self):
        old = os.path.join(self.dir, "old", "fleet_roles.py")
        os.makedirs(os.path.dirname(old))
        try:
            src = subprocess.run(["git", "-C", ROOT, "show", "%s:lib/fleet_roles.py" % V038], capture_output=True,
                                 timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            self.skipTest("git not available")
        if src.returncode != 0:
            self.skipTest("v0.38.0 (%s) not in this checkout" % V038)
        with open(old, "wb") as f:
            f.write(src.stdout)
        cases = []
        for s in ("model", "wake", "idle_park"):
            for r in ALL_ROLES:
                for cli in ("claude", "codex", "opencode"):
                    cases.append(["get", s, r, "--cli", cli])
        for s in ("cost_tag", "desks", "register_renew"):
            cases.append(["get", s])
            cases.append(["get", s, "route"])
        cases.append(["get", "model"])
        cases.append(["get", "bogus", "route"])
        for c in cases:
            for extra in ([], ["--source"]):
                a = self.py(old, *(c + extra))
                b = self.py(ROLES_PY, *(c + extra))
                want = a.stdout
                if c[:2] == ["get", "desks"]:  # #587: the default is the 1.x desks, no longer v0.38's (plus #208, #230)
                    self.assertIn("ROUTE DECIDE AUTH WATCH LEARN BROWSE\t" if extra else "ROUTE DECIDE AUTH WATCH LEARN BROWSE\n",
                                  want, c + extra)
                    want = want.replace("ROUTE DECIDE AUTH WATCH LEARN BROWSE", "ROUTE DECIDE AUTH OUTBOX INBOX", 1)
                if c == ["get", "model", "worker", "--cli", "codex"]:
                    self.assertEqual(want, "\tkit\n" if extra else "\n", c + extra)
                    want = "gpt-6.2-sol" + want
                werr = a.stderr
                if c[:2] == ["get", "bogus"]:  # The setting list includes cli and effort.
                    self.assertIn("register_renew)", werr, c + extra)
                    werr = werr.replace("register_renew)", "register_renew, cli, effort)", 1)
                self.assertEqual((a.returncode, want, werr), (b.returncode, b.stdout, b.stderr), c + extra)

    @unittest.skipUnless(os.path.exists(SYS_PY), "no /usr/bin/python3")
    def test_runs_on_system_python(self):
        p = self.ok(self.py(COST_PY, "on", "all", py=SYS_PY))
        p = self.ok(self.py(ROLES_PY, "get", "model", "worker", "--goal", self.goal(7), "--source", py=SYS_PY))
        self.assertEqual(p.stdout, "opus\tcost-mode\n")
        p = self.ok(self.py(COST_PY, "status", "--json", py=SYS_PY))
        self.assertTrue(json.loads(p.stdout)["on"])
        self.ok(self.py(COST_PY, "off", py=SYS_PY))
        self.assertEqual(self.auto_dict(), {})

    def test_the_documented_roles_example_is_valid(self):
        """The fleet_roles.py docstring example (cost keys included) passes `fleet roles check`."""
        with open(ROLES_PY) as f:
            doc = f.read().split('"""')[1]
        body = doc.split("Example:\n\n", 1)[1].split("\n\nPrecedence", 1)[0]
        self.write_roles("\n".join(ln[2:] for ln in body.splitlines()) + "\n")
        p = self.ok(self.fleet("roles", "check"))
        self.assertIn("valid", p.stdout)
        self.assertEqual(self.get("cost_cap"), ("80", "file"))

    def test_off_log_row_says_what_happened_per_desk(self):
        self.ok(self.fleet("cost-mode", "on"))
        self.ok(self.fleet("auto", "on", "watch", extra={"FLEET_NAME": "ROUTE"}))
        self.ok(self.fleet("cost-mode", "off"))
        text = self.log_rows("cost-mode")[-1]["text"]
        self.assertIn("WATCH auto kept", text)
        self.assertIn("LEARN auto restored", text)

    def test_usage_line(self):
        p = self.fleet("cost-mode")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("fleet cost-mode status [--json]", p.stdout + p.stderr)
        self.assertIn("lib/fleet_cost_mode.py guard [--yes]", p.stdout + p.stderr)
        with open(FLEET) as f:
            self.assertIn("fleet cost-mode on|off|status", f.read())


if __name__ == "__main__":
    unittest.main()
