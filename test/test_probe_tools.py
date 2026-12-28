"""Lean tools, part 8 (#1166): which tools a probe can be started with, and what no answer, flag or saved record gives it.

Dry runs of a probe launch (no CLI, no model call, no tmux server), on the harness of test_lean_probe.py.
PROBE_TOOLS_TEST_KIT runs another tree (a red run against an older commit).
Run: python3 -m unittest test/test_probe_tools.py
"""
import json
import os
import re
import shlex
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_lean_probe as T  # noqa: E402

KIT = os.environ.get("PROBE_TOOLS_TEST_KIT") or T.ROOT
FLEET = os.path.join(KIT, "bin", "fleet")
BASE = ["Read", "Grep", "Glob", "WebFetch"]
SHELL_AND_WRITE = ("Bash", "Edit", "Write", "NotebookEdit", "Task", "Agent", "SendMessage", "AskUserQuestion",
                   "mcp__fleet__peer_send", "mcp__fleet__decision_open", "mcp__fleet__decision_answer")


class Tools(T.Lean):
    def setUp(self):
        super().setUp()
        self.cfg = {"servers": {"docs": {"command": "/bin/echo", "tools": ["docs_search", "docs_read"]},
                                "notes": {"command": "/bin/echo", "tools": ["notes_find"]},
                                "deploy": {"command": "/bin/echo", "tools": ["deploy_run"]},
                                "bare": {"command": "/bin/echo"}},
                    "roles": {"probe": ["docs", "notes"], "worker": ["deploy", "bare"]}}
        self.mcp()

    def mcp(self):
        self.write("config/mcp.json", json.dumps(self.cfg))

    def go(self, *flags, name="lp-c", cli="claude", mode=None, env=None):
        mode = mode or ("prompt", self.p("prompt.txt"))
        return subprocess.run([FLEET, "launch", "--dry-run", "--cli", cli, "--role", "probe", "--dir", self.p("work"), *flags,
                               name, *mode], env=dict(self.env, **(env or {})), capture_output=True, text=True, timeout=120)

    def ok(self, *flags, **kw):
        r = self.go(*flags, **kw)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def refused(self, why, *flags, **kw):
        r = self.go(*flags, **kw)
        self.assertNotEqual(r.returncode, 0, (flags, r.stdout[-1500:]))
        self.assertRegex(r.stderr, why)
        self.assertNotIn("--strict-mcp-config", r.stdout)

    def argv(self, r):
        return shlex.split(next(x for x in r.stdout.splitlines() if "--strict-mcp-config" in x))

    def builtins(self, r):
        a = self.argv(r)
        return a[a.index("--tools") + 1].split(",")

    def servers(self, r):
        a = self.argv(r)
        v = a[a.index("--mcp-config") + 1]
        if not v.startswith("{"):  # direct servers go in a file the dry run doesn't write; it prints the names
            return sorted(re.findall(r'"(docs|notes|deploy|bare)":', r.stdout + r.stderr)) or sorted(
                x for x in self.cfg["servers"] if re.search(r"(?m)^## mcp.*\b%s\b" % x, r.stdout))
        return sorted(set(json.loads(v)["mcpServers"]) - {"fleet", "fleet-probe"})

    def record(self, r):
        m = re.search(r"(?m)^## tools (.*)$", r.stdout)
        return json.loads(m.group(1)) if m else None

    def advisor_off(self, r):
        return self.settings(r).get("env", {}).get("CLAUDE_CODE_DISABLE_ADVISOR_TOOL")

    def locked(self, r):
        """What no answer lifts."""
        self.assertEqual([t for t in SHELL_AND_WRITE if t not in self.settings(r)["permissions"]["deny"]], [])
        self.assertEqual([t for t in self.builtins(r) if t in SHELL_AND_WRITE], [])

    def saved(self, name, cli, tools, **launch):
        """NAME as a probe that ran before, with this `tools` field and this launch record."""
        sid = "11111111-2222-3333-4444-555555555555"
        row = {"name": name, "cli": cli, "role": "probe", "status": "parked", "session_id": sid, "dir": self.p("work"),
               "laneId": "L1", "at": "2026-01-01T00:00:00Z"}
        if tools is not None:
            row["tools"] = tools
        self.write("state/roster.json", json.dumps({name: row}))
        self.write("state/launch/%s.launch.json" % name, json.dumps(dict({"mcp": {"add": "", "only": ""}}, **launch)))
        return ("resume", sid)


class Launch(Tools):
    def test_no_answer_starts_as_before(self):
        r = self.ok()
        self.assertEqual(self.builtins(r), BASE)
        self.assertEqual(self.servers(r), ["docs", "notes"])
        self.assertEqual(self.advisor_off(r), "1")  # the lean start's own
        self.assertNotIn("probe_tool_ask", r.stdout)
        self.write("config/roles.toml", 'lean_probe = "off"\n')
        r = self.ok()
        self.assertIsNone(self.advisor_off(r))
        self.assertEqual(self.builtins(r), BASE)

    def test_each_name_gives_only_its_own(self):
        for answer, tools, servers, advisor in (
                ("base", BASE, [], False), ("base,web", BASE + ["WebSearch"], [], False),
                ("web", BASE + ["WebSearch"], [], False), ("advisor", BASE, [], True), ("mcp:docs", BASE, ["docs"], False),
                ("all", BASE + ["WebSearch"], ["docs", "notes"], True)):
            for lean in (True, False):
                self.write("config/roles.toml", "" if lean else 'lean_probe = "off"\n')
                with self.subTest(answer=answer, lean=lean):
                    r = self.ok("--tools", answer)
                    self.assertEqual(self.builtins(r), tools)
                    self.assertEqual(self.servers(r), servers)
                    self.assertEqual(self.advisor_off(r), None if advisor else "1")
                    self.locked(r)
                    self.assertEqual(("probe_tool_ask" in r.stdout), answer != "all")

    def test_the_record_says_what_it_has_and_what_is_left_out(self):
        self.assertEqual(self.record(self.ok("--tools", "base,web"))["answer"], ["base", "web"])
        self.assertEqual(self.record(self.ok("--tools", "base,web"))["out"], ["advisor", "mcp:docs", "mcp:notes"])
        self.assertEqual(self.record(self.ok("--tools", "advisor"))["answer"], ["base", "advisor"])

    def test_any_other_name_is_refused(self):
        for n in ("skills", "agents", "browser", "Bash", "tool:Bash", "tool:Write", "tool:Edit", "tool:Workflow",
                  "tool:Monitor", "tool:SendMessage", "tool:Agent", "mcp:deploy", "mcp:bare", "mcp:gone", "mcp:fleet",
                  "mcp:fleet-probe", "shell", "Web", ""):
            with self.subTest(n):
                self.refused("tool answer is (missing or )?refused|does not have the browser", "--tools", "base," + n)

    def test_a_flag_gives_nothing_the_list_does_not_have(self):
        for flags in (("--mcp", "deploy"), ("--mcp-only", "deploy"), ("--mcp", "bare"), ("--mcp-only", "docs,deploy")):
            for more in ((), ("--tools", "base"), ("--tools", "all")):
                with self.subTest(flags=flags, more=more):
                    self.refused("deploy|bare", *flags, *more)
        self.assertEqual(self.servers(self.ok("--mcp-only", "docs")), ["docs"])  # control: a listed one is fine
        self.assertEqual(self.servers(self.ok("--tools", "base", "--mcp-only", "docs")), ["docs"])
        for keep in ("Workflow", "Bash"):
            self.refused("tool answer is refused|--keep-tools", "--tools", "base", "--keep-tools", keep)

    def test_a_blocked_server_stays_out(self):
        self.write("config/roles.toml", '[mcp_deny]\nprobe = ["docs"]\n')
        self.refused("switched off", "--tools", "mcp:docs")
        self.assertEqual(self.servers(self.ok("--tools", "all")), ["notes"])

    def test_acp_carries_the_same_set(self):
        for answer, tools in ((None, BASE), ("base", BASE), ("base,web", BASE + ["WebSearch"])):
            r = self.ok("--transport", "acp", *(("--tools", answer) if answer else ()))
            m = re.search(r'"tools":\s*(\[\s*"Read".*?\])', r.stdout.replace('\\"', '"'), re.S)
            self.assertIsNotNone(m, r.stdout[-3000:])
            self.assertEqual(json.loads(m.group(1)), tools, answer)

    def test_opencode(self):
        r = self.ok(name="lp-o", cli="opencode")
        self.assertNotIn("OPENCODE_ENABLE_EXA", r.stdout)
        self.assertNotIn("tools", self.occ(r).get("agent", {}).get("fleet-probe", {}))
        r = self.ok("--tools", "base", name="lp-o", cli="opencode")
        self.assertNotIn("websearch", self.occ(r)["agent"]["fleet-probe"]["tools"])
        self.assertNotIn("OPENCODE_ENABLE_EXA", r.stdout)
        r = self.ok("--tools", "base,web", name="lp-o", cli="opencode")
        tools = self.occ(r)["agent"]["fleet-probe"]["tools"]
        self.assertIs(tools["websearch"], True)
        self.assertEqual([t for t in tools if re.search("bash|edit|write|patch|task|question", t)], [])
        self.assertIn("OPENCODE_ENABLE_EXA=1", r.stdout.replace("'", ""))
        for n in ("mcp:docs", "advisor"):
            self.refused("can't give", "--tools", n, name="lp-o", cli="opencode")

    def test_kiro_has_only_base(self):
        self.ok("--tools", "base", name="lp-k", cli="kiro")
        for n in ("web", "advisor", "mcp:docs"):
            self.refused("can't give", "--tools", n, name="lp-k", cli="kiro")


class Again(Tools):
    REC = {"answer": ["base", "web"], "out": [], "by": "lane:ROUTE", "at": "2026-01-01T00:00:00Z", "adds": [], "asks": []}

    def test_a_reopen_keeps_the_answer_and_the_adds(self):
        r = self.ok(mode=self.saved("lp-c", "claude", self.REC))
        self.assertEqual((self.builtins(r), self.servers(r)), (BASE + ["WebSearch"], []))
        r = self.ok(mode=self.saved("lp-c", "claude", dict(self.REC, adds=["mcp:notes", "advisor"])))
        self.assertEqual((self.builtins(r), self.servers(r)), (BASE + ["WebSearch"], ["notes"]))
        self.assertIsNone(self.advisor_off(r))
        self.locked(r)

    def test_an_add_to_an_unanswered_probe_keeps_what_it_had(self):
        rec = dict(self.REC, answer="unanswered", adds=["web"])
        r = self.ok(mode=self.saved("lp-c", "claude", rec))
        self.assertEqual((self.builtins(r), self.servers(r)), (BASE + ["WebSearch"], ["docs", "notes"]))
        self.assertEqual(self.advisor_off(r), "1")
        r = self.ok(mode=self.saved("lp-c", "claude", dict(rec, adds=["advisor"])))
        self.assertEqual((self.builtins(r), self.advisor_off(r)), (BASE, None))
        r = self.ok(mode=self.saved("lp-c", "claude", dict(rec, adds=[])))
        self.assertEqual((self.builtins(r), self.advisor_off(r)), (BASE, "1"))

    def test_a_saved_name_off_the_list_gives_nothing(self):
        rec = dict(self.REC, answer=["base", "mcp:deploy", "tool:Bash", "agents"], adds=["mcp:bare", "tool:Write"])
        r = self.ok(mode=self.saved("lp-c", "claude", rec))
        self.assertEqual((self.builtins(r), self.servers(r)), (BASE, []))
        self.locked(r)
        self.assertIn("dropped", r.stderr)
        for only in ("deploy", "docs,deploy"):  # a launch record can name one too
            r = self.ok(mode=self.saved("lp-c", "claude", None, mcp={"add": "bare", "only": only}))
            self.assertEqual(self.servers(r), ["docs"] if "docs" in only else [])
            self.assertIn("not listed for probes", r.stderr)


if __name__ == "__main__":
    unittest.main()
