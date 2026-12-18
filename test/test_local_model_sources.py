#!/usr/bin/env python3
"""test_local_model_sources.py (#892, #893, #894, #899): the config lib/fleet_local_model.py merge writes for a local lane.

No OpenCode, no launcher and no server: each test writes a made-up user's files in its own dir and runs the merge as
bin/fleet does. test_local_model_opencode_real.py checks what a real OpenCode makes of the same output.
OPENCODE_REAL_KIT: the kit whose lib/ runs (default: this checkout), for a control on v1.0.32.
"""
import concurrent.futures
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

KIT = os.environ.get("OPENCODE_REAL_KIT") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = "fleet-local/local-a"
PIN = "cloudish/big"
OFF = {"type": "local", "command": ["true"], "enabled": False}
SECRETS = ("secret-", "MADE_UP_TOKEN", "X-Key", "made.up.example", "made-up-server")


def srv_local():
    return {"type": "local", "command": ["made-up-server", "--key", "secret-arg"],
            "environment": {"MADE_UP_TOKEN": "secret-env"}}


def srv_remote():
    return {"type": "remote", "url": "https://made.up.example/mcp?key=secret-url", "headers": {"X-Key": "secret-header"},
            "oauth": {"clientSecret": "secret-oauth"}}


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="oclsrc."))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        for d in ("home", "xdg/opencode", "work/sub", "managed", "cfg"):
            os.makedirs(os.path.join(self.dir, d))
        for p in ("goal", "compact"):
            self.write("plugins/%s/package.json" % p, {"name": p})
        self.roles()

    def roles(self, *more):
        self.write("cfg/roles.toml", "\n".join(
            ["[local_models]", "enabled = true", 'endpoint = "http://127.0.0.1:9/v1"', 'default = "local-a"', *more]) + "\n")

    def write(self, path, what):
        path = os.path.join(self.dir, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(what if isinstance(what, str) else json.dumps(what))
        return path

    def run_merge(self, occ=None, gen="v1", text=13, provider="fleet-local", **env):
        d = self.dir
        lane = dict({"HOME": d + "/home", "XDG_CONFIG_HOME": d + "/xdg", "OPENCODE_TEST_MANAGED_CONFIG_DIR": d + "/managed"},
                    **env)
        own = dict(lane, PATH=os.environ["PATH"], FLEET_CONFIG_DIR=d + "/cfg", FLEET_LOCAL_RAM_GIB="64",
                   FLEET_OC_GOAL_PLUGIN_DIR=d + "/plugins/goal", FLEET_OC_COMPACT_PLUGIN_DIR=d + "/plugins/compact")
        argv = ["merge", "local", "--dir", d + "/work/sub", "--gen", gen, "--provider", provider,
                "--text-bytes", str(text)]
        for k in sorted(lane):
            argv += ["--env", "%s=%s" % (k, lane[k])]
        return subprocess.run([sys.executable, os.path.join(KIT, "lib/fleet_local_model.py"), *argv], env=own,
                              input=json.dumps(occ or {"mcp": {"fleet": {"type": "local", "command": ["f"], "enabled": True}}}),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)

    def merged(self, *a, **k):
        p = self.run_merge(*a, **k)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(p.stderr, "")
        return json.loads(p.stdout)

    def refused(self, *words, **k):
        p = self.run_merge(**k)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(len(p.stdout.strip().splitlines()), 1, p.stdout)
        self.assertTrue(p.stdout.startswith("FAIL local model local: "), p.stdout)
        for w in words:
            self.assertIn(w, p.stdout)
        for s in SECRETS:
            self.assertNotIn(s, p.stdout + p.stderr)
        return p.stdout


class Sizes(Case):
    """#892"""

    def test_reserve_and_output_are_shares_of_the_window(self):
        for window, output, reserved in ((24000, 3000, 3600), (65536, 8192, 9830), (262144, 32000, 39321),
                                         (1000000, 32000, 150000)):
            for gen in ("v1", "v2"):
                with self.subTest(window=window, gen=gen):
                    self.roles("window = %d" % window)
                    occ = self.merged({"compaction": {"auto": True, "reserved": 50000}}, gen=gen)
                    limit = occ["providers" if gen == "v2" else "provider"]["fleet-local"]["models"]["local-a"]["limit"]
                    self.assertEqual(limit, {"context": window, "output": output})
                    self.assertEqual(occ["compaction"]["reserved"], reserved)
                    self.assertIs(occ["compaction"]["auto"], True)
                    cap = occ["plugin"][-1][1]["limit"]
                    self.assertLess(cap, window - reserved)  # the plugin compacts first
                    self.assertLess(cap, window - output)

    def test_no_window_leaves_compaction_to_the_plugin(self):
        occ = self.merged()
        self.assertEqual(occ["provider"]["fleet-local"]["models"]["local-a"]["limit"], {"context": 0, "output": 0})
        self.assertNotIn("compaction", occ)

    def test_a_window_the_first_request_does_not_fit_in_is_refused(self):
        self.roles("window = 16000")
        out = self.refused("a window of 16000 is too small", "#892")
        self.assertIn("13000", out)
        self.merged(gen="v2")  # OpenCode 2 sends a smaller one

    def test_the_window_the_message_names_is_enough(self):
        self.roles("window = 40000")
        out = self.refused("too small", text=100000)
        need = int(out.split("with a window of ")[1].split()[0])
        self.roles("window = %d" % need)
        self.merged(text=100000)

    def test_agents_md_and_the_lanes_text_count(self):
        self.roles("window = 24000")
        self.merged()
        self.refused("lane's text 10000", text=35000)
        self.write("work/AGENTS.md", "x" * 35000)
        self.refused("AGENTS.md and instructions files 10000")

    def test_files_listed_under_instructions_count(self):
        """install/opencode.sh lists the fleet rules there, so every installed box has one."""
        self.roles("window = 24000")
        self.write("home/rules.md", "x" * 17500)
        self.write("work/docs/a.md", "x" * 7000)
        for entry, tokens in (("~/rules.md", 5000), (os.path.join(self.dir, "home/rules.md"), 5000),
                              (os.path.join(self.dir, "home/*.md"), 5000), ("docs/*.md", 2000)):
            with self.subTest(entry=entry):
                self.write("xdg/opencode/opencode.jsonc", {"instructions": [entry, entry, "https://made.up.example/x"]})
                if tokens == 5000:
                    self.refused("instructions files 5000")  # listed twice, counted once
                else:
                    self.merged()
                    self.refused("instructions files 2000", text=8000)
        self.write("xdg/opencode/opencode.jsonc", {"instructions": ["~/missing.md", 7]})
        self.merged()

    def test_a_low_compact_threshold_counts(self):
        self.roles("window = 65536", "[compact.opencode]", "threshold = 12000")
        self.refused("compacts at 12000")


class Servers(Case):
    """#893"""

    def test_whole_entry_and_no_secret(self):
        self.write("xdg/opencode/opencode.json", {"mcp": {"a-local": srv_local(), "a-remote": srv_remote()}})
        self.write("xdg/opencode/opencode.jsonc", {"mcp": {"servers": {"b-local": srv_local(), "b-remote": srv_remote()}}})
        for gen in ("v1", "v2"):
            occ = self.merged(gen=gen)
            for name in ("a-local", "a-remote", "b-local", "b-remote"):
                self.assertEqual(occ["mcp"][name], OFF, name)
            self.assertIs(occ["mcp"]["fleet"]["enabled"], True)
            for s in SECRETS:
                self.assertNotIn(s, json.dumps(occ))

    def test_a_kept_server_is_left_to_the_users_file(self):
        self.roles('mcp = ["a-local"]')
        self.write("xdg/opencode/opencode.json", {"mcp": {"a-local": srv_local(), "a-remote": srv_remote()}})
        occ = self.merged()
        self.assertNotIn("a-local", occ["mcp"])
        self.assertEqual(occ["mcp"]["a-remote"], OFF)

    def test_a_server_named_servers(self):
        self.write("xdg/opencode/opencode.json", {"mcp": {"servers": srv_local(), "timeout": srv_remote()}})
        occ = self.merged()
        self.assertEqual((occ["mcp"]["servers"], occ["mcp"]["timeout"]), (OFF, OFF))


class Sources(Case):
    """#894"""

    def test_agents_and_servers_of_every_file(self):
        places = {
            "in-config-json": "xdg/opencode/config.json", "in-json": "xdg/opencode/opencode.json",
            "in-jsonc": "xdg/opencode/opencode.jsonc", "in-explicit": "explicit.jsonc", "in-parent": "work/opencode.jsonc",
            "in-project": "work/sub/opencode.json", "in-dot": "work/.opencode/opencode.jsonc",
            "in-home": "home/.opencode/opencode.json", "in-extra": "extra/opencode.jsonc"}
        for name, path in places.items():
            self.write(path, {"agent": {name: {"model": PIN}}, "mcp": {name: srv_local()}})
        md = {"md-global": "xdg/opencode/agents/md-global.md", "deep/md-dot": "work/.opencode/agent/deep/md-dot.md",
              "md-extra": "extra/agent/md-extra.md", "md-home": "home/.opencode/agents/md-home.md"}
        for path in md.values():
            self.write(path, "---\nmodel: %s\n---\nMade up.\n" % PIN)
        env = {"OPENCODE_CONFIG": self.dir + "/explicit.jsonc", "OPENCODE_CONFIG_DIR": self.dir + "/extra"}
        not_v2 = ("in-config-json", "in-json", "in-jsonc", "md-global")  # v2 reads OPENCODE_CONFIG_DIR instead
        for gen in ("v1", "v2", "v2 alone"):
            gone = {"v1": (), "v2": not_v2, "v2 alone": ("in-config-json", "in-json", "in-extra", "md-extra")}[gen]
            if "alone" in gen:
                os.remove(self.dir + "/xdg/opencode/opencode.json")  # v2 has room for two of the three
            occ = self.merged(gen=gen[:2], **({"OPENCODE_CONFIG": env["OPENCODE_CONFIG"]} if "alone" in gen else env))
            for name in list(places) + list(md):
                with self.subTest(gen=gen, name=name):
                    self.assertEqual(occ["agent"].get(name, {}).get("model"), None if name in gone else LOCAL)
                    if name in places:
                        self.assertEqual(occ["mcp"].get(name), None if name in gone else OFF)
            self.assertNotIn("cloudish", json.dumps(occ))
        occ = self.merged(OPENCODE_DISABLE_PROJECT_CONFIG="1", **env)
        self.assertNotIn("in-project", occ["agent"])
        self.assertIn("in-jsonc", occ["agent"])
        for new, read in (("0", True), ("", True), ("1", False), ("true", False)):  # v2's own switch is read first
            occ = self.merged(gen="v2", OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_CONFIG_PROJECT_DISABLE=new)
            self.assertEqual("in-project" in occ["agent"], read, repr(new))
        self.assertNotIn("in-project", self.merged(gen="v2", OPENCODE_DISABLE_PROJECT_CONFIG="1")["agent"])

    def test_a_dir_linked_twice_is_read_under_both_names(self):
        self.write("shared/rev.md", "---\nmodel: %s\n---\n" % PIN)
        os.makedirs(self.dir + "/xdg/opencode/agents")
        for n in ("a", "b"):
            os.symlink(self.dir + "/shared", self.dir + "/xdg/opencode/agents/" + n)
        os.symlink(self.dir + "/xdg/opencode/agents", self.dir + "/shared/loop")
        occ = self.merged(gen="v2")
        self.assertEqual((occ["agent"]["a/rev"]["model"], occ["agent"]["b/rev"]["model"]), (LOCAL, LOCAL))

    def test_a_variable_outside_a_string(self):
        self.write("xdg/opencode/opencode.json", '{"mcp": {"a": {"type": "local", "command": ["x"], "timeout": {env:T}}}}')
        self.assertEqual(self.merged()["mcp"]["a"], OFF)
        for key in ("mcp", "agent", "provider"):
            with self.subTest(key=key):
                self.write("xdg/opencode/opencode.json", '{"%s": {file:~/x.json}}' % key)
                self.refused("{env:...}")

    def test_a_dir_named_config_is_not_the_old_config_file(self):
        self.write("xdg/opencode/config/x.txt", "x")
        self.merged()
        shutil.rmtree(self.dir + "/xdg/opencode/config")
        self.write("xdg/opencode/config", "x")
        self.refused("old TOML config")
        self.merged(gen="v2")

    def test_jsonc_syntax(self):
        self.write("xdg/opencode/opencode.jsonc", """{
          // a comment with "quotes" and a brace {
          "username": "a // b, }", /* "agent": {"not-me": {}}, */
          "agent": {"in-jsonc": {"model": "cloudish/big", }, },
        }""")
        occ = self.merged()
        self.assertEqual(occ["agent"]["in-jsonc"]["model"], LOCAL)
        self.assertNotIn("not-me", occ["agent"])

    def test_native_keys_modes_and_names_from_front_matter(self):
        self.write("xdg/opencode/opencode.json", {"agents": {"native": {"model": PIN}}, "mode": {"old": {"model": PIN}}})
        self.write("xdg/opencode/agent/file.md", '---\nname: "renamed"\nmodel: %s\n---\n' % PIN)
        self.write("xdg/opencode/mode/old-md.md", "---\nmodel: %s\n---\n" % PIN)
        occ = self.merged()
        self.assertEqual(occ["agent"]["native"]["model"], LOCAL)
        self.assertEqual(occ["agent"]["renamed"]["model"], LOCAL)
        self.assertEqual({k: v["model"] for k, v in occ["mode"].items()}, {"old": LOCAL, "old-md": LOCAL})
        self.assertEqual(self.merged(gen="v2")["agent"]["file"]["model"], LOCAL)
        unknown = self.merged(gen="unknown")["agent"]
        self.assertEqual((unknown["file"]["model"], unknown["renamed"]["model"]), (LOCAL, LOCAL))

    def test_an_agent_turned_off_stays_off(self):
        self.write("xdg/opencode/opencode.json", {"agent": {"off": {"model": PIN, "disable": True},
                                                            "on-again": {"disable": True}}})
        self.write("xdg/opencode/opencode.jsonc", {"agent": {"on-again": {"disable": False}}})
        for n, word in (("md-a", "true"), ("md-b", "True"), ("md-c", "TRUE")):
            self.write("xdg/opencode/agents/%s.md" % n, "---\ndisable: %s\nmodel: %s\n---\n" % (word, PIN))
        occ = self.merged()
        for n in ("off", "md-a", "md-b", "md-c"):
            self.assertIs(occ["agent"][n].get("disable"), True, n)
        self.assertNotIn("disable", occ["agent"]["on-again"])

    def test_every_other_provider_is_off(self):
        self.write("xdg/opencode/opencode.json", {"model": PIN, "small_model": PIN, "share": "auto",
                                                  "command": {"c": {"template": "x", "model": PIN}}})
        occ = self.merged()
        self.assertEqual((occ["enabled_providers"], occ["disabled_providers"]), (["fleet-local"], []))
        self.assertEqual((occ["model"], occ["small_model"], occ["share"]), (LOCAL, LOCAL, "disabled"))

    def test_a_file_that_cannot_be_parsed_stops_the_launch(self):
        for path in ("xdg/opencode/opencode.json", "xdg/opencode/opencode.jsonc", "work/sub/opencode.jsonc",
                     "work/.opencode/opencode.json", "managed/opencode.json"):
            for text in ('{"agent": {"a": {"model": "secret-x"', '["secret-x"]'):
                with self.subTest(path=path, text=text):
                    full = self.write(path, text)
                    self.refused(full, "#894")
                    os.remove(full)
        self.merged()

    def test_a_file_that_cannot_be_read_stops_the_launch(self):
        os.makedirs(self.dir + "/xdg/opencode/opencode.jsonc")
        self.refused("cannot read the OpenCode config")

    def test_an_empty_file_is_fine(self):
        self.write("xdg/opencode/opencode.jsonc", "")
        self.merged()

    def test_what_the_lane_cannot_override_is_refused(self):
        cases = [
            ("xdg/opencode/opencode.json", {"provider": {"fleet-local": {}}}, "v1", "declares a provider named fleet-local"),
            ("xdg/opencode/opencode.json", {"agent": {"{env:NAME}": {}}}, "v1", "{env:...}"),
            ("work/opencode.json", {"provider": {"{env:NAME}": {}}}, "v2", "names a provider through"),
            ("work/opencode.json", {"providers": {"{file:x}": {}}}, "v2", "names a provider through"),
            ("managed/opencode.json", {"model": PIN}, "v1", "managed config that sets a model"),
            ("managed/opencode.jsonc", {"agent": {"a": {"model": PIN}}}, "v1", "the model of an agent or command"),
            ("managed/opencode.json", {"enabled_providers": ["cloudish"]}, "v2", "which providers may run"),
            ("managed/opencode.json", {"mcp": {"m": srv_remote()}}, "v1", "an MCP server that is on"),
            ("managed/agent/a.md", "---\nmodel: %s\n---\n" % PIN, "v1", "managed agent or command"),
        ]
        for path, what, gen, why in cases:
            with self.subTest(path=path, what=what):
                full = self.write(path, what)
                self.refused(full, why, gen=gen)
                os.remove(full)
        self.write("xdg/opencode/opencode.json", {"enabled_providers": ["cloudish"], "disabled_providers": ["fleet-local"],
                                                  "command": {"c": {"template": "x", "model": PIN}}})
        self.merged()  # OpenCode 1 takes the lane's lists
        self.merged(gen="v2")  # and on 2 the rules of the lane's own config dir come first (LaneEnv)

    def test_nothing_is_written_to_the_users_files(self):
        path = self.write("xdg/opencode/opencode.jsonc", '{"agent": {"a": {"model": "%s"}},}' % PIN)
        before = sorted(os.listdir(os.path.dirname(path)))
        self.merged()
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), before)
        with open(path) as f:
            self.assertEqual(f.read(), '{"agent": {"a": {"model": "%s"}},}' % PIN)


class LaneEnv(Case):
    """#899: what the lane's script exports besides its config."""

    def run_env(self, gen="v2", mcp="", endpoint="http://model-box.example:9/v1", provider="fleet-local", **env):
        d = self.dir
        env = dict({"HOME": d + "/home", "XDG_CONFIG_HOME": d + "/xdg", "FLEET_STATE": d + "/state",
                    "PATH": os.environ["PATH"], "OPENCODE_TEST_MANAGED_CONFIG_DIR": d + "/managed"}, **env)
        return subprocess.run([sys.executable, os.path.join(KIT, "lib/fleet_local_model.py"), "lane-env", "--lane", "L",
                               "--gen", gen, "--dir", d + "/work/sub", "--endpoint", endpoint, "--mcp", mcp,
                               "--provider", provider],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)

    def exports(self, **k):
        p = self.run_env(**k)
        self.assertEqual((p.returncode, p.stderr), (0, ""), p.stdout)
        return dict(w.split("=", 1) for w in shlex.split(p.stdout) if w != "export")

    def lane(self, name):
        return os.path.join(self.dir, "state/opencode-config/L", name)

    def test_the_rules(self):
        got = self.exports(mcp="kept")
        self.assertEqual(got["OPENCODE_CONFIG_DIR"], os.path.dirname(self.lane("x")))
        self.assertNotIn("OPENCODE_CONFIG", got)
        self.assertNotIn("OPENCODE_AUTH_CONTENT", got)
        with open(self.lane("opencode.json")) as f:
            doc = json.load(f)
        self.assertEqual(list(doc), ["policies"])
        self.assertEqual([(p["action"], p["resource"], p["effect"]) for p in doc["policies"]], [
            ("provider.use", "*", "deny"), ("provider.use", "fleet-local", "allow"),
            ("mcp.use", "*", "deny"), ("mcp.use", "fleet", "allow"), ("mcp.use", "kept", "allow")])

    def test_the_users_files_keep_their_order_and_are_links(self):
        g = self.dir + "/xdg/opencode/"
        self.write("xdg/opencode/agents/a.md", "x")
        self.write("xdg/opencode/AGENTS.md", "x")
        self.write("xdg/opencode/config.json", {})
        self.assertNotIn("OPENCODE_CONFIG", self.exports())
        self.assertEqual(os.readlink(self.lane("agents")), g + "agents")
        self.assertEqual(os.readlink(self.lane("AGENTS.md")), g + "AGENTS.md")
        self.assertFalse(os.path.lexists(self.lane("config.json")))
        self.write("xdg/opencode/opencode.json", {"mcp": {"a": srv_local()}})
        self.assertNotIn("OPENCODE_CONFIG", self.exports())  # in the dir it loads before agents/*.md, as it does there
        self.assertEqual(os.readlink(self.lane("opencode.jsonc")), g + "opencode.json")
        self.write("xdg/opencode/opencode.jsonc", {"mcp": {"b": srv_remote()}})
        self.assertEqual(self.exports()["OPENCODE_CONFIG"], g + "opencode.jsonc")
        self.assertEqual(os.readlink(self.lane("opencode.jsonc")), g + "opencode.json")
        os.remove(g + "opencode.json")
        os.remove(g + "AGENTS.md")
        own = self.write("own.json", {})
        self.assertEqual(self.exports(OPENCODE_CONFIG=own)["OPENCODE_CONFIG"], own)
        self.assertEqual(os.readlink(self.lane("opencode.jsonc")), g + "opencode.jsonc")
        self.assertFalse(os.path.lexists(self.lane("AGENTS.md")))  # rebuilt at each start
        self.assertEqual(self.exports(OPENCODE_CONFIG=g + "opencode.jsonc")["OPENCODE_CONFIG"], g + "opencode.jsonc")
        self.assertFalse(os.path.lexists(self.lane("opencode.jsonc")))
        self.assertNotIn("OPENCODE_CONFIG", {k: v for k, v in self.exports(OPENCODE_CONFIG="/nowhere.json").items()
                                             if v == "/nowhere.json"})
        for base, _, names in os.walk(self.dir + "/state"):
            for n in names:
                if not os.path.islink(os.path.join(base, n)):
                    with open(os.path.join(base, n)) as f:
                        text = f.read()
                    for s in SECRETS:
                        self.assertNotIn(s, text)

    def test_three_config_files_are_refused_at_launch_and_at_start(self):
        own = self.write("own.json", {})
        for n in ("opencode.json", "opencode.jsonc"):
            self.write("xdg/opencode/" + n, {})
        self.refused("merge two of them", gen="v2", OPENCODE_CONFIG=own)
        self.merged(gen="v1", OPENCODE_CONFIG=own)
        p = self.run_env(OPENCODE_CONFIG=own)
        self.assertEqual(p.returncode, 3, p.stdout)
        self.assertIn("merge two of them", p.stdout)

    def test_a_path_that_a_link_would_break(self):
        g = self.dir + "/xdg/opencode/"
        for text in ('{"username": "{file:../x}"}', '{"username": "{file:./a/../../x}"}', '{"plugin": ["../x.js"]}',
                     '{"plugins": ["./a/../../x"]}', '{"plugins": ["..\\/x"]}', '{"plugins": ["\\u002e\\u002e/x"]}',
                     '{"plugins": [{"path": "a/../../x"}]}', '{"instructions": ["\\u002e./x"]} // c',
                     '{"permission": {"{file:../k}": "allow"}}',
                     '{"plugins": ["../my plugins/x.js"]}'):
            with self.subTest(text=text):
                self.write("xdg/opencode/opencode.json", text)
                self.assertEqual(self.exports()["OPENCODE_CONFIG"], g + "opencode.json")
                self.assertFalse(os.path.lexists(self.lane("opencode.jsonc")))
                self.write("xdg/opencode/opencode.jsonc", {})
                self.refused("write that path in full", gen="v2")
                self.merged(gen="v1")
                self.assertEqual(self.run_env().returncode, 3)
                os.remove(g + "opencode.jsonc")
        self.write("xdg/opencode/opencode.json", '{"username": "{file:~/../x} {file:/a/../x} {file:x}", "plugins": ["./a/../x", "./y"]}')
        self.assertNotIn("OPENCODE_CONFIG", self.exports())

    def test_the_provider_name(self):
        def name(gen="v2", *more):
            p = subprocess.run([sys.executable, os.path.join(KIT, "lib/fleet_local_model.py"), "model", "local", "--gen", gen, *more],
                               env=dict({k: v for k, v in os.environ.items() if not k.startswith("FLEET_")},  # not run_all's roles file
                                        FLEET_STATE=self.dir + "/state", FLEET_CONFIG_DIR=self.dir + "/cfg"),
                               stdout=subprocess.PIPE, text=True, timeout=60)
            return p.returncode, p.stdout.strip()
        self.assertEqual(name("v1"), (0, LOCAL))
        dry = name("v2", "--dry", "1")[1]
        self.assertFalse(os.path.exists(self.dir + "/state"))  # neither saved anything
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            got = set(pool.map(lambda _: name(), range(8)))
        self.assertEqual(len(got), 1, got)  # launches at the same moment agree
        rc, one = got.pop()
        self.assertEqual(rc, 0)
        self.assertRegex(one, "^fleet-local-[0-9a-f]{16}/local-a$")
        self.assertNotEqual(one, dry)
        self.assertEqual([name("v2", "--dry", "1")[1], name("unknown")[1]], [one, one])
        self.assertEqual(os.listdir(self.dir + "/state"), ["local-provider.json"])
        path = self.dir + "/state/local-provider.json"
        with open(path) as f:  # never the bare name: {file:...} would put it in a config
            self.assertEqual(json.loads(f.read()), {"provider": one.partition("/")[0]})
        for bad in (b"", b"cloudish", b'{"provider": "cloudish"}', b'["x"]', b"\xff\xfe\x00", b"[" * 200000):
            with self.subTest(bad=bad):
                with open(path, "wb") as f:
                    f.write(bad)
                rc, out = name()
                self.assertEqual(rc, 3)
                self.assertIn("does not hold a provider name", out)

    def test_the_lane_uses_the_name_everywhere(self):
        p = "fleet-local-0123456789abcdef"
        self.write("xdg/opencode/opencode.json", {"agent": {"a": {"model": PIN}}})
        occ = self.merged(gen="v2", provider=p)
        self.assertEqual((occ["enabled_providers"], occ["model"], occ["agent"]["a"]["model"]), ([p], p + "/local-a", p + "/local-a"))
        self.assertNotIn("provider", occ)
        own = occ["providers"][p]  # the model repeats what any file may set on it, and drops the variants of other files
        model = own["models"]["local-a"]
        self.assertEqual((model["package"], model["settings"]["baseURL"]), (own["package"], own["settings"]["baseURL"]))
        self.assertEqual((model["modelID"], model["capabilities"]), ("local-a", {"reasoning": {"supported": True, "effort": ["low", "medium", "high"]}}))
        own = self.merged(gen="v1")["provider"]["fleet-local"]
        self.assertEqual(own["models"]["local-a"]["provider"], {"npm": own["npm"], "api": own["options"]["baseURL"]})
        self.assertEqual((own["models"]["local-a"]["id"], own["whitelist"]), ("local-a", ["local-a"]))
        self.exports(provider=p)
        with open(self.lane("opencode.json")) as f:
            self.assertEqual([r["resource"] for r in json.load(f)["policies"] if r["resource"].startswith("fleet-")], [p])
        self.write("xdg/opencode/opencode.json", {"provider": {p: {}}})
        self.refused("declares a provider named", gen="v2", provider=p)

    def test_the_users_own_config_dir(self):
        self.write("extra/opencode.json", {})
        self.write("extra/agents/a.md", "x")
        got = self.exports(OPENCODE_CONFIG_DIR=self.dir + "/extra")
        self.assertEqual(os.readlink(self.lane("opencode.jsonc")), self.dir + "/extra/opencode.json")
        self.assertEqual(os.readlink(self.lane("agents")), self.dir + "/extra/agents")
        # a lane started from a local lane inherits that lane's dir: not the user's
        again = self.exports(OPENCODE_CONFIG_DIR=got["OPENCODE_CONFIG_DIR"])
        self.assertNotIn("OPENCODE_CONFIG", again)
        self.assertFalse(os.path.lexists(self.lane("agents")))
        self.assertFalse(os.path.lexists(self.lane("opencode.jsonc")))

    def test_a_file_opencode_wrote_there_stays(self):
        self.exports()
        self.write("state/opencode-config/L/package.json", "{}")
        self.write("xdg/opencode/package.json", '{"name": "theirs"}')
        self.exports()
        with open(self.lane("package.json")) as f:
            self.assertEqual(f.read(), "{}")

    def test_v1_and_the_proxy(self):
        got = self.exports(gen="v1", NO_PROXY="a.example, b.example", no_proxy="c.example")
        self.assertEqual(sorted(got), ["NO_PROXY", "no_proxy"])
        self.assertEqual(got["NO_PROXY"], "a.example,b.example,c.example,model-box.example,127.0.0.1,localhost,::1")
        self.assertEqual(got["no_proxy"], got["NO_PROXY"])
        self.assertFalse(os.path.exists(self.dir + "/state"))

    def test_v1_sign_ins(self):
        """Hidden only when one brings an organisation's config: OpenCode rewrites the file from what it can see."""
        api, org = {"a": {"type": "api", "key": "k"}, "b": {"type": "oauth"}}, {"https://o.example": {"type": "wellknown"}}
        for path, what, more, hidden in (
                (None, None, {}, False), ("home/.local/share/opencode/auth.json", api, {}, False),
                ("home/.local/share/opencode/auth.json", dict(api, **org), {}, True),
                ("data/opencode/auth.json", org, {"XDG_DATA_HOME": self.dir + "/data"}, True),
                ("data/opencode/auth.json", "not json", {"XDG_DATA_HOME": self.dir + "/data"}, True),
                (None, None, {"OPENCODE_AUTH_CONTENT": json.dumps(org)}, True),
                (None, None, {"OPENCODE_AUTH_CONTENT": json.dumps(api)}, False)):
            with self.subTest(path=path, what=what, more=more):
                full = path and self.write(path, what)
                self.assertEqual(self.exports(gen="v1", **more).get("OPENCODE_AUTH_CONTENT"), "{}" if hidden else None)
                self.assertNotIn("OPENCODE_AUTH_CONTENT", self.exports(**more))
                if full:
                    os.remove(full)

    def test_web_search_stays_as_the_user_has_it(self):
        # Q1252: a local lane keeps web search; the kit adds no rule for it
        for gen in ("v1", "v2"):
            for perm, web in (({"*": "allow"}, None), ("allow", None), ({"websearch": "deny"}, "deny")):
                occ = self.merged({"permission": perm}, gen=gen)
                self.assertEqual(occ["permission"].get("websearch"), web)
                self.assertNotIn("codesearch", occ["permission"])


if __name__ == "__main__":
    unittest.main()
