#!/usr/bin/env python3
"""test_local_model_sources.py (#892, #893, #894): the config lib/fleet_local_model.py merge writes for a local lane.

No OpenCode, no launcher and no server: each test writes a made-up user's files in its own dir and runs the merge as
bin/fleet does. test_local_model_opencode_real.py checks what a real OpenCode makes of the same output.
OPENCODE_REAL_KIT: the kit whose lib/ runs (default: this checkout), for a control on v1.0.32.
"""
import json
import os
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

    def run_merge(self, occ=None, gen="v1", text=13, **env):
        d = self.dir
        lane = dict({"HOME": d + "/home", "XDG_CONFIG_HOME": d + "/xdg", "OPENCODE_TEST_MANAGED_CONFIG_DIR": d + "/managed"},
                    **env)
        own = dict(lane, PATH=os.environ["PATH"], FLEET_CONFIG_DIR=d + "/cfg", FLEET_LOCAL_RAM_GIB="64",
                   FLEET_OC_GOAL_PLUGIN_DIR=d + "/plugins/goal", FLEET_OC_COMPACT_PLUGIN_DIR=d + "/plugins/compact")
        argv = ["merge", "local", "--dir", d + "/work/sub", "--gen", gen, "--text-bytes", str(text)]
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
                    limit = occ["provider"]["fleet-local"]["models"]["local-a"]["limit"]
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
        for gen in ("v1", "v2"):
            occ = self.merged(gen=gen, **env)
            for name in places:
                self.assertEqual(occ["agent"].get(name, {}).get("model"), LOCAL, name)
                self.assertEqual(occ["mcp"].get(name), OFF, name)
            for name in md:
                self.assertEqual(occ["agent"].get(name, {}).get("model"), LOCAL, name)
            self.assertNotIn("cloudish", json.dumps(occ))
        occ = self.merged(OPENCODE_DISABLE_PROJECT_CONFIG="1", **env)
        self.assertNotIn("in-project", occ["agent"])
        self.assertIn("in-jsonc", occ["agent"])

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
        occ = self.merged()
        self.assertIs(occ["agent"]["off"]["disable"], True)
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
            ("xdg/opencode/opencode.json", {"enabled_providers": ["cloudish"]}, "v2", "enabled_providers"),
            ("xdg/opencode/opencode.json", {"disabled_providers": ["fleet-local"]}, "v2", "disabled_providers"),
            ("xdg/opencode/opencode.json", {"enabled_providers": ["fleet-local", "cloudish"],
                                            "command": {"c": {"template": "x", "model": PIN}}}, "v2", "pins a command"),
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
        self.write("xdg/opencode/opencode.json", {"enabled_providers": ["cloudish"]})
        self.merged()  # OpenCode 1 takes the lane's list

    def test_nothing_is_written_to_the_users_files(self):
        path = self.write("xdg/opencode/opencode.jsonc", '{"agent": {"a": {"model": "%s"}},}' % PIN)
        before = sorted(os.listdir(os.path.dirname(path)))
        self.merged()
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), before)
        with open(path) as f:
            self.assertEqual(f.read(), '{"agent": {"a": {"model": "%s"}},}' % PIN)


if __name__ == "__main__":
    unittest.main()
