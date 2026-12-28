#!/usr/bin/env python3
"""Lean tools, part 1: which tools a lane or a probe gets for ROUTE's answer, and what no answer can lift.

Three things: the sets (lib/fleet_tools.py), `fleet roles mcp-deny --strict`, and who may choose tools
(fleet_caller.tools_caller). The denies are read here from the role files and bin/fleet, never from fleet_tools.py, so a
block that goes missing there turns this red; test_the_check_can_fail shows that it does.
Run: python3 -m unittest test/test_tools_sets.py
"""
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LIB = os.path.join(ROOT, "lib")
sys.path[:0] = [HERE, LIB]
import fleet_desk_adopt  # noqa: E402
import fleet_tools as ft  # noqa: E402
from lane_env import without_lane  # noqa: E402
from no_host_tick import no_host_tick  # noqa: E402
from own_tmux import kill_own_tmux  # noqa: E402

CLIS = ("claude", "codex", "opencode", "kiro", "agy")
PROBE_CLIS = ("claude", "opencode", "kiro")
BOX = ("fleet", "plugin:fleet:fleet", "cdp-toolkit", "docs", "notes_db")
DENIED = ("notes-db", "gone.server")  # the box spells the first one notes_db; the second isn't on this box
PROBE_SERVERS = {"docs": ["search", "read"]}


def role_file(name):
    with open(os.path.join(ROOT, "roles", name)) as f:
        return f.read()


def role_json(name):
    return json.loads(role_file(name))


def human_tools():
    with open(os.path.join(ROOT, "bin", "fleet")) as f:
        return re.search(r"^  local deny=([A-Za-z,]+) ", f.read(), re.M).group(1).split(",")


def codex_denies(role):
    """{(table, key): value} of the role's profile: every `false` in a table, and the tools a server is cut down to."""
    text = re.sub(r'"""[\s\S]*?"""', '""', role_file(role + ".codex.toml"))
    out, table = {}, None
    for line in text.splitlines():
        if line.startswith("["):
            table = line.strip("[]")
        elif table and line.endswith("= false"):
            out[table, line.split(" = ")[0]] = False
        elif line.startswith("enabled_tools = "):
            out[table, "enabled_tools"] = json.loads(line.split(" = ", 1)[1])
    return out


def at(doc, path):
    for k in path:
        doc = doc.get(k, {}) if isinstance(doc, dict) else {}
    return doc


def answers(role, cli):
    """Every answer that has a chance: each name alone, all of them, and `all`."""
    extra = ["web", "advisor", "mcp:docs"] if role == "probe" else ["skills", "agents", "web", "browser", "mcp:docs"]
    if cli == "claude" and role == "worker":
        extra += ["desktop", "tool:Workflow", "tool:ScheduleWakeup", "tool:ReportFindings", "tool:Artifact",
                  "tool:Monitor"]
    if role == "probe" and cli != "claude":
        extra = ["web"] if cli == "opencode" else []
    return [["base"], ["all"]] + [["base", x] for x in extra] + ([["base"] + extra] if extra else [])


def resolve(role, cli, answer, **kw):
    kw.setdefault("servers", BOX)
    kw.setdefault("denied", DENIED)
    kw.setdefault("probe_servers", PROBE_SERVERS)
    return ft.resolve(role, cli, answer, **kw)


class Blocks(unittest.TestCase):
    """Gate: every deny of the role files, the ask-the-human tools and [mcp_deny] is in every result."""

    def check(self, role, cli, r):
        guard = role_json(role + ".guard.json")["deny"] if role == "worker" else []
        self.assertTrue(set(guard) <= set(r["guard"]), "guard")
        self.assertTrue(set(DENIED) <= set(r["servers_off"]), "[mcp_deny]")
        self.assertIn("notes_db", r["servers_off"], "[mcp_deny] in the box's spelling")
        self.assertFalse({"notes_db", "notes-db"} & set(r["servers"]))
        got = r["set"]
        if cli == "claude":
            want = set(role_json(role + ".claude.json")["permissions"]["deny"]) | set(human_tools())
            self.assertTrue(want <= set(got["deny"]), want - set(got["deny"]))
            self.assertFalse(want & set(got["tools"] or []), "allowed and denied")
        elif cli == "codex":
            for (table, key), value in codex_denies(role).items():
                self.assertEqual(at(got["config"], table.split(".") + [key]), value, (table, key))
        elif cli == "opencode":
            f = role_json(role + ".opencode.json")
            for key, rule in f["permission"].items():
                if got["permission"].get(key) != "deny":
                    self.assertEqual(json.dumps(got["permission"].get(key)), json.dumps(rule), key)  # order counts
                self.assertFalse(rule == "deny" and got["permission"][key] != "deny", key)
            for key, on in f["tools"].items():
                self.assertFalse(on is False and got["tools"].get(key) is not False, key)
        elif cli == "kiro":
            f = role_json(role + ".kiro.json")
            for rule in f["permissions"]["rules"]:
                self.assertIn(rule, got["rules"])
            self.assertFalse(set(got["tools"]) - set(f["tools"]))
        else:
            self.assertTrue(set(role_json(role + ".agy.json")["permissions"]["deny"]) <= set(got["deny"]))

    def every(self):
        for role, clis in (("worker", CLIS), ("probe", PROBE_CLIS)):
            for cli in clis:
                for answer in answers(role, cli):
                    yield role, cli, answer

    def test_every_deny_is_in_every_set(self):
        n = 0
        for role, cli, answer in self.every():
            with self.subTest(role=role, cli=cli, answer=answer):
                self.check(role, cli, resolve(role, cli, answer))
                n += 1
        self.assertGreater(n, 40)

    def test_the_check_can_fail(self):
        for role, clis in (("worker", CLIS), ("probe", PROBE_CLIS)):
            for cli in clis:
                def none(r, *a):
                    return r

                def not_in_the_set(r, *a, real=ft._put_blocks_last):  # guard, servers: there. The CLI's own part: not
                    before = json.loads(json.dumps(r["set"]))
                    return dict(real(r, *a), set=before)
                for stub in (none, not_in_the_set):
                    with self.subTest(role=role, cli=cli, stub=stub.__name__), \
                            mock.patch.object(ft, "_put_blocks_last", stub), self.assertRaises(AssertionError):
                        self.check(role, cli, resolve(role, cli, "all"))

    def test_a_blocked_name_is_refused(self):
        worker = human_tools() + ["askuserquestion", "ASKUSERQUESTION"]
        probe = role_json("probe.claude.json")["permissions"]["deny"] + human_tools() + ["bash", "Workflow"]
        for role, names in (("worker", worker), ("probe", probe)):
            for name in names:
                for form in ("tool:" + name, name):
                    for kw in ({"answer": ["base", form]}, {"answer": "all", "adds": [form]}):
                        with self.subTest(role=role, **kw), self.assertRaises(ft.ToolsError):
                            resolve(role, "claude", kw["answer"], adds=kw.get("adds", ()))

    def test_a_denied_server_is_refused_in_any_spelling(self):
        for name in ("notes_db", "notes-db", "gone.server"):
            for kw in ({"answer": ["mcp:" + name]}, {"answer": "all", "adds": ["mcp:" + name]}):
                with self.subTest(**kw), self.assertRaisesRegex(ft.ToolsError, "mcp_deny"):
                    resolve("worker", "claude", kw["answer"], adds=kw.get("adds", ()))
        with self.assertRaisesRegex(ft.ToolsError, "mcp_deny"):
            resolve("worker", "claude", "browser", denied=["CDP_toolkit"])
        with self.assertRaisesRegex(ft.ToolsError, "mcp_deny"):
            resolve("probe", "claude", "mcp:docs", denied=["Docs"])

    def test_a_blocked_tool_put_on_the_extras_by_mistake_stays_blocked(self):
        for tool in ("Bash", "Edit", "Agent", "SendMessage", "mcp__fleet__peer_send"):
            with mock.patch.dict(ft.PROBE_EXTRAS["web"], claude=("WebSearch", tool)):
                for answer in ("web", "all"):
                    r = resolve("probe", "claude", answer)
                    self.assertNotIn(tool, r["set"]["tools"])
                    self.assertIn(tool, r["set"]["deny"])
                    self.assertIn("WebSearch", r["set"]["tools"])
        for tool in ("bash", "edit", "task"):
            with mock.patch.dict(ft.PROBE_EXTRAS["web"], opencode=("websearch", tool)):
                r = resolve("probe", "opencode", "all")
                self.assertIs(r["set"]["tools"][tool], False)
                self.assertNotEqual(r["set"]["permission"].get(tool), "allow")
                self.assertIs(r["set"]["tools"]["websearch"], True)

    def test_an_unreadable_role_file_is_an_error(self):
        t = tempfile.mkdtemp(prefix="toolsets.")
        self.addCleanup(shutil.rmtree, t, ignore_errors=True)
        roles = os.path.join(t, "roles")
        shutil.copytree(os.path.join(ROOT, "roles"), roles)
        files = {"claude": ["worker.claude.json", "worker.guard.json"], "codex": ["worker.codex.toml"],
                 "opencode": ["worker.opencode.json"], "kiro": ["worker.kiro.json"], "agy": ["worker.agy.json"]}
        with mock.patch.object(ft, "ROLES_DIR", roles):
            for cli, names in files.items():
                resolve("worker", cli, "all")
                for name in names:
                    p = os.path.join(roles, name)
                    good = role_file(name)
                    for bad in (None, "", "{", "{}", "[]"):
                        with self.subTest(name, bad=bad):
                            os.unlink(p)
                            if bad is not None:
                                with open(p, "w") as f:
                                    f.write(bad)
                            with self.assertRaisesRegex(ft.ToolsError, re.escape(name)):
                                resolve("worker", cli, "all")
                            with open(p, "w") as f:
                                f.write(good)


class Names(unittest.TestCase):
    def test_an_answer_is_put_in_one_form(self):
        for given, want in (("base", ["base"]), ("skills", ["base", "skills"]), (" base , web,web ", ["base", "web"]),
                            (["web", "base", "skills"], ["base", "skills", "web"]), ("agents", ["base", "agents", "web"]),
                            ("all", ["all"]), ("all,skills", ["all"]),
                            ("all,tool:Artifact", ["all", "tool:Artifact"]), ("desktop,all", ["all", "desktop"])):
            with self.subTest(given):
                self.assertEqual(resolve("worker", "claude", given)["names"], want)

    def test_the_answer_and_the_adds_are_joined(self):
        r = resolve("worker", "claude", "base", adds=["skills", "mcp:docs"])
        self.assertEqual((r["answer"], r["names"]), (["base"], ["base", "skills", "mcp:docs"]))
        self.assertEqual(r["set"]["deny"], resolve("worker", "claude", "skills,mcp:docs")["set"]["deny"])

    def test_an_unknown_name_is_refused_with_the_list(self):
        odd = ["", " ", ",", None, [], 7, [7], {"all": 1}, "everything", "Skills", "ALL", "skill", "mcp:", "tool:",
               "mcp:nope", "mcp:DOCS", "mcp:docs\n", "mcp:do cs", "tool:Bash(fleet park:*)", "tool:Nope", "tool:workflow",
               "tool:mcp__fleet__decision_answer", "mcp__docs__read", "tool:Workflow\n", "tool:Workflow;", "base;all",
               "mcp:*", "tool:*", "tool:Work\u200bflow", "mcp:../docs", ["base", "skills,agents,Bash"]]
        for a in odd:
            with self.subTest(a), self.assertRaises(ft.ToolsError) as e:
                resolve("worker", "claude", a)
            for name in ("all", "skills", "agents", "web", "browser", "mcp:docs"):
                self.assertIn(name, str(e.exception))
            self.assertIn("not sure? --tools all", str(e.exception))
            self.assertNotIn("notes", str(e.exception).split("take:")[1])  # a denied server isn't offered

    def test_the_fleets_own_server_is_not_a_choice(self):
        for n in ("mcp:fleet", "mcp:plugin:fleet:fleet", "mcp:Fleet"):
            with self.subTest(n), self.assertRaises(ft.ToolsError):
                resolve("worker", "claude", n)

    def test_a_server_this_box_lacks_is_refused(self):
        with self.assertRaisesRegex(ft.ToolsError, "cdp-toolkit"):
            resolve("worker", "claude", "browser", servers=["docs"])

    def test_a_name_the_cli_cannot_give_says_so(self):
        for cli in CLIS[1:]:
            for n in ("tool:Monitor", "desktop", "tool:Workflow"):
                with self.subTest(cli=cli, n=n), self.assertRaises(ft.NotOnThisCli) as e:
                    resolve("worker", cli, n)
                self.assertEqual(e.exception.names, [n])
            self.assertEqual(resolve("worker", cli, "all")["names"], ["all"])

    def test_desktop_only_at_launch(self):
        with self.assertRaisesRegex(ft.ToolsError, "only at launch"):
            resolve("worker", "claude", "base", adds=["desktop"])
        r = resolve("worker", "claude", "base", adds=["desktop"], saved=True)
        self.assertEqual(r["names"], ["base"])
        self.assertRegex(" ".join(r["notes"]), "dropped: desktop")

    def test_the_browsers_server_is_the_browser(self):
        for cli in CLIS:
            for kw in ({}, {"saved": True}):
                with self.subTest(cli=cli, **kw):
                    want = resolve("worker", cli, "browser", **kw)
                    self.assertEqual(want["names"], ["base", "browser"])
                    self.assertEqual(resolve("worker", cli, "mcp:cdp-toolkit", **kw), want)
                    self.assertEqual(resolve("worker", cli, "browser", adds="mcp:cdp-toolkit", **kw), want)

    def test_a_listed_tool_the_role_blocks_is_refused(self):
        with Sets.role_with("worker.claude.json", "deny", ["Workflow"]):
            with self.assertRaisesRegex(ft.ToolsError, "Workflow is blocked"):
                resolve("worker", "claude", "tool:Workflow")
            r = resolve("worker", "claude", "tool:Workflow", saved=True)
            self.assertEqual(r["names"], ["base"])
            self.assertIn("Workflow", r["set"]["deny"])

    def test_only_a_worker_or_a_probe(self):
        for role in ("route", "decide", "", None, "Worker"):
            with self.subTest(role), self.assertRaises(ft.ToolsError):
                resolve(role, "claude", "all")
        with self.assertRaises(ft.ToolsError):
            resolve("worker", "gemini", "all")

    def test_a_saved_answer_drops_what_is_gone_and_says_so(self):
        r = resolve("worker", "claude", ["base", "skills", "mcp:notes_db", "mcp:gone", "tool:Old", "tool:AskUserQuestion"],
                    adds=["mcp:docs", "mcp:Notes-DB"], saved=True)
        self.assertEqual(r["names"], ["base", "skills", "mcp:docs"])
        for n in ("mcp:notes_db", "mcp:gone", "tool:Old", "tool:AskUserQuestion", "mcp:Notes-DB"):
            self.assertIn(n, " ".join(r["notes"]))
        Blocks.check(self, "worker", "claude", r)
        for bad in ("", None, [], 7):
            with self.subTest(bad), self.assertRaises(ft.ToolsError):  # a row without an answer is the caller's case
                resolve("worker", "claude", bad, saved=True)


class Inputs(unittest.TestCase):
    """A list the caller got wrong is an error: a block under a wrong name blocks nothing."""

    def test_only_a_real_list_of_names(self):
        for denied in (iter(["docs"]), (x for x in ["docs"]), {"docs"}, {"docs": 1}, "docs", b"docs", None, [None], [7],
                       ["docs "], ["docs\n"], [""], ["*"], ["mcp:docs"], ['["docs"]'], ["docs,notes"], ["fleet"],
                       ["plugin_fleet_fleet"], ["fleet-probe"]):
            for saved in (False, True):
                with self.subTest(denied=repr(denied), saved=saved), self.assertRaises(ft.ToolsError):
                    ft.resolve("worker", "claude", "base", servers=["docs"], denied=denied, saved=saved)
        for servers in (iter(["docs"]), "docs", None, [""], [7]):
            with self.subTest(servers=repr(servers)), self.assertRaises(ft.ToolsError):
                ft.resolve("worker", "codex", "base", servers=servers, denied=["docs"])

    def test_no_adds_in_either_form(self):
        self.assertEqual(ft.resolve("worker", "claude", "base", adds=""), ft.resolve("worker", "claude", "base", adds=[]))

    def test_opencode_never_makes_a_rule_that_covers_the_fleets_own_tools(self):
        r = ft.resolve("worker", "opencode", "base", servers=["fleet_peer", "fle", "docs"])
        self.assertEqual([k for k in r["set"]["permission"] if k.startswith("fleet")], [])
        self.assertIn("docs_*", r["set"]["permission"])
        self.assertEqual(r["set"]["mcp"], {"fleet_peer": {"enabled": False}})
        self.assertIn("mcp:fleet_peer", r["out"])


class Sets(unittest.TestCase):
    def deny(self, answer, **kw):
        return set(resolve("worker", "claude", answer, **kw)["set"]["deny"]) - set(human_tools())

    def test_claude(self):
        rare = {"Workflow", "ScheduleWakeup", "ReportFindings"}
        web = {"WebSearch", "WebFetch"}
        for answer, want in (("base", {"Agent", "Task"} | web | rare), ("skills", {"Agent", "Task"} | web | rare),
                             ("agents", rare), ("web", {"Agent", "Task"} | rare),
                             ("skills,agents", rare), ("skills,agents,tool:Workflow", rare - {"Workflow"}),
                             ("all", set())):
            with self.subTest(answer):
                self.assertEqual(self.deny(answer), want)
        self.assertIsNone(resolve("worker", "claude", "base")["set"]["tools"])  # never --tools for a worker

    CAP = {"SLASH_COMMAND_TOOL_CHAR_BUDGET": "3000"}
    NAMES_ONLY = "skills: names only; add `skills` for the descriptions"

    def test_without_skills_claude_keeps_the_tool_and_caps_its_list(self):
        self.assertEqual(self.CAP.items() & role_json("decide.claude.json")["env"].items(), self.CAP.items())
        for answer in answers("worker", "claude"):
            with self.subTest(answer):
                r = resolve("worker", "claude", answer)
                full = "skills" in answer or "all" in answer
                self.assertEqual(r["set"]["env"], {} if full else self.CAP)
                self.assertEqual(self.NAMES_ONLY in r["notes"], not full)
                self.assertNotIn("Skill", r["set"]["deny"])
                self.assertNotIn("skills", r["out"])

    def test_adding_skills_later_drops_the_cap(self):
        for adds in ("skills", ["mcp:docs", "skills"]):
            r = resolve("worker", "claude", "base", adds=adds)
            self.assertEqual((r["answer"], r["set"]["env"], r["notes"]), (["base"], {}, []))
        self.assertEqual(resolve("worker", "claude", "base", adds="web")["set"]["env"], self.CAP)

    def test_a_persons_own_skills_budget_is_kept(self):
        for value in ("20000", "3000", ""):
            for answer in ("base", "skills", "all"):
                with self.subTest(value=value, answer=answer):
                    own = {"SLASH_COMMAND_TOOL_CHAR_BUDGET": value, "OTHER": "1"}
                    r = resolve("worker", "claude", answer, own_env=own)
                    self.assertEqual(r["set"]["env"], {})
                    self.assertNotIn(self.NAMES_ONLY, r["notes"])
                    self.assertEqual(len(r["notes"]), answer == "base")
        self.assertEqual(resolve("worker", "claude", "base", own_env={"OTHER": "1"})["set"]["env"], self.CAP)
        for bad in ("SLASH_COMMAND_TOOL_CHAR_BUDGET=9", ["SLASH_COMMAND_TOOL_CHAR_BUDGET"], 7):
            with self.subTest(bad), self.assertRaisesRegex(ft.ToolsError, "own_env"):
                resolve("worker", "claude", "base", own_env=bad)

    def test_a_none_in_own_env_is_not_set(self):
        r = resolve("worker", "claude", "base", own_env={"SLASH_COMMAND_TOOL_CHAR_BUDGET": None})
        self.assertEqual((r["set"]["env"], r["notes"]), (self.CAP, [self.NAMES_ONLY]))

    @staticmethod
    def role_with(file, key, value):
        """The role files, with value put into file's `key` part."""
        real = ft._role_part

        def part(name, *path):
            got = real(name, *path)
            if (name, path[-1]) != (file, key):
                return got
            return got + value if isinstance(got, list) else dict(got, **value)
        return mock.patch.object(ft, "_role_part", part)

    def test_a_role_that_blocks_the_skill_tool_wins(self):
        for rule in ("Skill", "skill", "SKILL", "Skill(*)", "skill(*)"):
            with self.role_with("worker.claude.json", "deny", [rule]):
                for answer in ("base", "skills", "all"):
                    with self.subTest(rule=rule, answer=answer):
                        r = resolve("worker", "claude", answer)
                        self.assertIn(rule, r["set"]["deny"])
                        self.assertEqual((r["set"]["env"], r["notes"]), ({}, []))  # no list to cap or to talk about
                    own = resolve("worker", "claude", "base", own_env={"SLASH_COMMAND_TOOL_CHAR_BUDGET": "9"})
                    self.assertEqual(own["notes"], [])

    def test_a_role_that_blocks_one_skill_keeps_the_cap(self):
        for rule in ("Skill(deploy)", "Skill(deploy:*)", "Skills"):
            with self.subTest(rule), self.role_with("worker.claude.json", "deny", [rule]):
                r = resolve("worker", "claude", "base")
                self.assertIn(rule, r["set"]["deny"])
                self.assertEqual((r["set"]["env"], r["notes"]), (self.CAP, [self.NAMES_ONLY]))

    def test_an_opencode_role_that_blocks_skills_keeps_its_block(self):
        for key, value, whole in (("permission", {"skill": "deny"}, True), ("permission", {"skill": {"*": "deny"}}, True),
                                  ("tools", {"skill": False}, True), ("permission", {"skill": "allow"}, False),
                                  ("permission", {"skill": {"deploy": "deny"}}, False), ("tools", {"skill": True}, False)):
            with self.subTest(key=key, value=value), self.role_with("worker.opencode.json", key, value):
                r = resolve("worker", "opencode", "base")
                self.assertNotIn("skills stay", " ".join(r["notes"]))  # the launch hides them and names them
                if whole:
                    self.assertEqual(r["set"][key]["skill"], value["skill"])

    def test_the_sets_of_other_clis_leave_skills_alone_and_codex_says_so(self):
        for cli in ("codex", "opencode"):
            for answer in ("base", "skills", "all"):
                with self.subTest(cli=cli, answer=answer):
                    r = resolve("worker", cli, answer)
                    self.assertNotIn("skill", json.dumps(r["set"]).lower().replace("skill_mcp_dependency_install", ""))
                    self.assertNotIn("env", r["set"])
                    self.assertNotIn("skills", r["out"])
                    self.assertEqual("skills stay" in " ".join(r["notes"]), cli == "codex" and answer == "base")
            self.assertEqual(resolve("worker", cli, "base")["set"], resolve("worker", cli, "skills")["set"])
        for cli in PROBE_CLIS:
            env = resolve("probe", cli, "base")["set"].get("env") or {}
            self.assertEqual(env, {ft.NO_ADVISOR: "1"} if cli == "claude" else {})

    def test_claude_never_puts_a_shell_rule_in_the_deny_list(self):
        # a Bash deny rule turns the skip-the-dangerous-rm-dialog setting off; the role guard's hook holds those
        for d in resolve("worker", "claude", "base")["set"]["deny"]:
            self.assertRegex(d, r"^\w+$")

    def test_servers(self):
        off = {"notes_db", "notes-db", "gone.server"}
        for answer, more in (("base", {"cdp-toolkit", "docs"}), ("browser", {"docs"}), ("mcp:docs", {"cdp-toolkit"}),
                             ("all", set())):
            with self.subTest(answer):
                self.assertEqual(set(resolve("worker", "claude", answer)["servers_off"]), off | more)

    def test_the_left_out_line(self):
        r = resolve("worker", "claude", "base,web")
        self.assertEqual(r["out"], ["agents", "browser", "mcp:docs", "tool:Workflow", "tool:ScheduleWakeup",
                                    "tool:ReportFindings", "tool:Artifact"])
        self.assertEqual(resolve("worker", "claude", "all")["out"], ["tool:Artifact"])
        self.assertTrue(r["lean"])

    def test_codex(self):
        r = resolve("worker", "codex", "base")
        c = r["set"]["config"]
        self.assertIs(c["agents"]["enabled"], False)
        self.assertEqual(c["web_search"], "disabled")
        self.assertIs(c["features"]["apps"], False)  # the account's connectors, which no config file lists
        for s in ("cdp-toolkit", "docs", "notes_db"):
            self.assertIs(c["mcp_servers"][s]["enabled"], False)
        self.assertNotIn("gone.server", c["mcp_servers"])  # a server Codex has no command for breaks its config
        c = resolve("worker", "codex", "agents,mcp:docs")["set"]["config"]
        self.assertNotIn("agents", c)
        self.assertNotIn("web_search", c)
        self.assertNotIn("docs", c["mcp_servers"])
        c = resolve("worker", "codex", "all")["set"]["config"]
        self.assertNotIn("apps", c.get("features", {}))
        self.assertEqual({k for k, v in c["mcp_servers"].items() if v.get("enabled") is False}, {"notes_db"})

    def test_opencode(self):
        p = resolve("worker", "opencode", "base")["set"]["permission"]
        for k in ("task", "webfetch", "websearch", "codesearch", "cdp-toolkit_*", "docs_*"):
            self.assertEqual(p[k], "deny", k)
        p = resolve("worker", "opencode", "all")["set"]["permission"]
        self.assertEqual(json.dumps(p), json.dumps(role_json("worker.opencode.json")["permission"]))
        # one server's name can begin another's: leaving out `docs` must not take `docs_two`
        r = resolve("worker", "opencode", "mcp:docs_two", servers=["docs", "docs_two"])
        self.assertFalse([k for k in r["set"]["permission"] if k.startswith("docs")])
        self.assertEqual(r["set"]["mcp"], {"docs": {"enabled": False}})  # so it goes by its entry
        self.assertIn("mcp:docs", r["out"])
        # and the other way round: `docs` may have a tool called two_x
        r = resolve("worker", "opencode", "mcp:docs", servers=["docs", "docs_two"])
        self.assertFalse([k for k in r["set"]["permission"] if k.startswith("docs")])
        self.assertEqual(r["set"]["mcp"], {"docs_two": {"enabled": False}})
        self.assertEqual(resolve("worker", "opencode", "base", servers=["docs", "docs_two"])["set"]["mcp"], {})

    def test_opencode_never_allows_what_the_role_file_does_not(self):
        def allows(d, path=()):
            return {(path, k) for k, v in d.items() if v == "allow"} | set().union(
                *(allows(v, path + (k,)) for k, v in d.items() if isinstance(v, dict)))
        for answer in answers("worker", "opencode"):
            got = resolve("worker", "opencode", answer)["set"]["permission"]
            self.assertLessEqual(allows(got), allows(role_json("worker.opencode.json")["permission"]))

    def test_kiro_and_agy_start_with_all_and_say_so(self):
        for cli in ("kiro", "agy"):
            r, every = resolve("worker", cli, "base"), resolve("worker", cli, "all")
            self.assertEqual(r["set"], every["set"])
            self.assertEqual((r["lean"], r["out"], r["names"]), (False, [], ["base"]))
            self.assertEqual(set(r["servers_off"]), {"notes_db", "notes-db", "gone.server"})
            self.assertIn("all", " ".join(r["notes"]))

    def test_every_pair_is_the_union_of_its_names(self):
        single = {n: resolve("worker", "claude", n) for n in ("skills", "agents", "web", "browser", "mcp:docs")}
        for a, b in itertools.combinations(single, 2):
            r = resolve("worker", "claude", [a, b])
            self.assertEqual(set(r["set"]["deny"]), set(single[a]["set"]["deny"]) & set(single[b]["set"]["deny"]))
            self.assertEqual(set(r["servers_off"]), set(single[a]["servers_off"]) & set(single[b]["servers_off"]))

    def test_the_result_is_plain_json_and_the_input_is_left_alone(self):
        box, denied = list(BOX), list(DENIED)
        for cli in CLIS:
            r = resolve("worker", cli, "base", servers=box, denied=denied)
            self.assertEqual(json.loads(json.dumps(r)), r)
        self.assertEqual((box, denied), (list(BOX), list(DENIED)))


class Probe(unittest.TestCase):
    BASE = ["Read", "Grep", "Glob", "WebFetch"]

    def test_base_is_what_bin_fleet_gives_today(self):
        with open(os.path.join(ROOT, "bin", "fleet")) as f:
            self.assertIn(" ptools=" + ",".join(self.BASE) + " ", f.read())
        r = resolve("probe", "claude", "base")
        self.assertEqual(r["set"]["tools"], self.BASE)
        self.assertEqual(r["servers"], {})

    def test_extras(self):
        r = resolve("probe", "claude", "mcp:docs")
        self.assertEqual(r["servers"], PROBE_SERVERS)
        r = resolve("probe", "claude", "all")
        self.assertEqual(r["set"]["tools"], self.BASE + ["WebSearch"])
        self.assertEqual((r["servers"], r["names"]), (PROBE_SERVERS, ["all"]))
        self.assertEqual(sorted(resolve("probe", "claude", "base")["out"]), ["advisor", "mcp:docs", "web"])

    def test_a_workers_names_are_refused(self):
        for n in ("skills", "agents", "browser", "desktop", "tool:Workflow", "tool:Monitor", "mcp:cdp-toolkit",
                  "mcp:fleet", "mcp:fleet-probe"):
            with self.subTest(n), self.assertRaises(ft.ToolsError):
                resolve("probe", "claude", n)

    def test_the_advisor_is_a_switch_on_claude_only(self):
        for answer in ("advisor", "all"):
            r = resolve("probe", "claude", answer)
            self.assertNotEqual((r["set"].get("env") or {}).get(ft.NO_ADVISOR), "1")
            self.assertNotIn("advisor", r["set"]["tools"])  # it has no name there
        for cli in ("opencode", "kiro"):
            with self.subTest(cli), self.assertRaises(ft.NotOnThisCli):
                resolve("probe", cli, "advisor")
        with self.assertRaises(ft.ToolsError):
            resolve("worker", "claude", "advisor")

    def test_a_saved_name_that_is_not_on_the_list_is_dropped(self):
        r = resolve("probe", "claude", "base,browser", adds="mcp:gone,web", saved=True)
        self.assertEqual((r["names"], r["set"]["tools"]), (["base", "web"], self.BASE + ["WebSearch"]))
        self.assertEqual(len([n for n in r["notes"] if n.startswith("dropped: ")]), len(r["notes"]))
        self.assertTrue(r["notes"])

    def test_a_probe_server_needs_a_list_of_plain_tools(self):
        for tools in (None, [], "read", ["read", 7], ["*"], ["call_tool"], ["a b"], [""]):
            for answer in ("mcp:docs", "all"):
                with self.subTest(tools=tools, answer=answer), self.assertRaises(ft.ToolsError):
                    resolve("probe", "claude", answer, probe_servers={"docs": tools})
        for name in ("", "fleet", "FLEET", "fleet-probe", "plugin:fleet:fleet"):
            with self.subTest(name), self.assertRaises(ft.ToolsError):
                resolve("probe", "claude", "all", probe_servers={name: ["decision_answer"]})

    def test_a_denied_probe_server_is_left_out_of_all(self):
        self.assertEqual(resolve("probe", "claude", "all", denied=["docs"])["servers"], {})

    def test_other_clis(self):
        for cli in ("codex", "agy"):
            with self.subTest(cli), self.assertRaisesRegex(ft.ToolsError, "probe"):
                resolve("probe", cli, "base")
        self.assertEqual(resolve("probe", "kiro", "all")["set"]["tools"], role_json("probe.kiro.json")["tools"])
        r = resolve("probe", "opencode", "web")["set"]
        self.assertIs(r["tools"]["websearch"], True)
        self.assertIs(r["tools"]["*"], False)
        for cli, n in (("kiro", "web"), ("kiro", "mcp:docs"), ("opencode", "mcp:docs")):
            with self.subTest(cli=cli, n=n), self.assertRaises(ft.NotOnThisCli):
                resolve("probe", cli, n)


class Strict(unittest.TestCase):
    """Gate: each kind of broken roles.toml is an error with --strict, and plain mcp-deny answers as before."""

    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="toolstrict.")
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.p = os.path.join(self.t, "roles.toml")
        self.env = {k: v for k, v in without_lane(os.environ).items() if not k.startswith("FLEET_")}
        self.env.update(FLEET_ROLES_FILE=self.p, HOME=self.t, FLEET_STATE=os.path.join(self.t, "state"),
                        PYTHONDONTWRITEBYTECODE="1")

    def test_roles_check_names_each_role_once(self):
        self.write('mcp_deny = ["a"]\n')
        r = subprocess.run([sys.executable, os.path.join(LIB, "fleet_roles.py"), "check"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertIn("no worker or probe starts", r.stdout)
        self.assertNotIn("worker or worker", r.stdout)

    def test_a_default_list_without_its_header_beside_a_desks_own(self):
        for table in ("keep_tools", "model"):
            self.write('[mcp_deny]\nroute = ["a"]\n[%s]\ndefault = ["denied"]\n' % table)
            self.assertNotEqual(self.run_("--strict", "worker")[0], 0, table)

    def write(self, text):
        with open(self.p, "wb") as f:
            f.write(text if isinstance(text, bytes) else text.encode())

    def run_(self, *args):
        r = subprocess.run([sys.executable, os.path.join(LIB, "fleet_roles.py"), "mcp-deny"] + list(args), env=self.env,
                           capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout, r.stderr

    def good(self, role, want):
        rc, out, err = self.run_("--strict", role)
        self.assertEqual((rc, out), (0, json.dumps(want) + "\n"), err)

    def bad(self, role="worker", why=None):
        rc, out, err = self.run_("--strict", role)
        self.assertEqual((rc, out), (1, ""), err)
        self.assertIn(self.p, err)
        self.assertNotIn("Traceback", err)
        if why:
            self.assertRegex(err, why)

    def plain(self, role, want):
        rc, out, _ = self.run_(role)
        self.assertEqual((rc, json.loads(out)), (0, want))

    def test_a_good_file(self):
        self.good("worker", [])  # no file at all
        self.write('[mcp_deny]\nworker = ["a", "b", "a"]\ndefault = ["c"]\n')
        self.good("worker", ["a", "b"])
        self.good("probe", ["c"])
        self.write('[mcp_deny] # why\nprobe = ["p"]  # not "x"\ndecide = ["d"]\n[model]\n')
        self.good("probe", ["p"])
        self.good("worker", [])

    def test_a_mistake_inside_the_table(self):
        for line in ('worker = "a"', "worker = [1]", 'worker = ["a"', 'worker = ["a b"]', "worker = [a]", "worker",
                     'worker = ["mcp:a"]',
                     'wroker = ["a"]', 'decide = 7', 'worker = ["fleet"]', 'probe = ["Plugin:Fleet:Fleet"]',
                     'worker = ["plugin_fleet_fleet"]', 'worker = ["fleet-probe"]',
                     'worker = ["a"]\nworker = ["b"]', '"worker" = ["a"', "worker = [\n", 'worker = ["a\\n"]'):
            with self.subTest(line):
                self.write("[mcp_deny]\n%s\n" % line)
                for role in ("worker", "probe"):
                    self.bad(role, r"roles\.toml:[23]: key ")

    def test_a_broken_header_or_one_that_hides_the_table(self):
        for text in ("[mcp_deny", "mcp_deny]", "[mcp-deny]", "[mcp_denny]", "[MCP_DENY]", "[[mcp_deny]]", "[mcp_deny] x",
                     '["mcp_deny"]', "[mcp deny]", "[model.mcp_deny]"):
            with self.subTest(text):
                self.write('%s\nworker = ["a"]\n' % text)
                self.bad()
        self.write('[mcp_deny]\nworker = ["a"]\n[mcp_deny]\nworker = []\n')
        self.bad()
        for text in ('mcp_deny.worker = ["a"]\n', 'mcp_deny = {worker = ["a"]}\n', '[model]\nmcp_deny = ["a"]\n',
                     '\ufeff[mcp_deny]\nworker = ["a"]\n', '[ohno]\n[mcp_deny]\nworker = ["a"]\n'):
            with self.subTest(text):
                self.write(text)
                self.bad()

    def test_the_table_written_without_a_header_and_misspelled(self):
        for line in ('mcp_dney.worker = ["a"]', '"mcp_dney".worker = ["a"]', "mcp_dney = {worker = 7}",
                     'mcp_dney = ["a"]', 'worker = ["a"]', '"worker" = ["a"]', "probe = []", "default = 7"):
            with self.subTest(line):
                self.write(line + "\n[model]\n")
                self.bad(why=r"roles\.toml:1: key .*(misspelled \[mcp_deny\]|broken table header)")
        for line in ('mcp_blocked.worker = ["a"]', 'mcp_dney = {worker = ["a"]}'):
            with self.subTest(line):
                self.write("[model]\n%s\n" % line)
                self.bad(why=r"roles\.toml:2: key .*(misspelled \[mcp_deny\]|broken table header)")
        self.write('desks = ["ROUTE", "DECIDE"]\nnobody = 7\n[model]\nworker = "a.b{c}"\n[mcp_deny]\nworker = ["a"]\n')
        self.good("worker", ["a"])

    def test_a_list_that_lost_its_header_under_another_table(self):
        import fleet_roles as fr
        for table in fr.TABLES + fr.CLI_TABLES + fr.COMPACT_TABLES:
            if table == "mcp_deny":
                continue
            for key in ("worker", "probe", "default", '"worker"'):
                with self.subTest(table=table, key=key):
                    self.write('[%s]\n%s = ["oss-search"]\n' % (table, key))
                    self.bad("worker", r"roles\.toml:2: key .*without its header")
        self.write('[keep_tools]\ndefault = ["skills"]\ndefault = ["oss-search"]\n')
        self.bad(why=r"roles\.toml:3: ")
        # and what is a mistake in that table, or none, stops nothing
        for text in ('[keep_tools]\nworker = ["Workflow"]\n', '[keep_tools]\noutbox = ["Workflwo"]\n',
                     '[keep_tools]\ndefault = ["skills", "Agnet"]\n', '[model]\nworker = "x"\nnobody = ["a"]\n'):
            with self.subTest(text):
                self.write(text)
                self.good("worker", [])
        self.write('[mcp_deny]\nworker = ["a"]\n[model]\ndefault = ["b"]\n')
        self.good("worker", ["a"])
        self.bad("probe", "without its header")
        r = subprocess.run([sys.executable, os.path.join(LIB, "fleet_roles.py"), "check"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout.splitlines()[0], r"roles\.toml:4: .*; no probe starts until this is mended")

    def test_roles_check_names_what_stops_a_worker_first(self):
        self.write('[effort]\nworker = "SILLY"\n[keep_tools]\nworker = ["oss-search"]\n')
        r = subprocess.run([sys.executable, os.path.join(LIB, "fleet_roles.py"), "check"], env=self.env,
                           capture_output=True, text=True, timeout=30)
        lines = r.stdout.splitlines()
        self.assertEqual(r.returncode, 1)
        self.assertRegex(lines[0], r"roles\.toml:4: key keep_tools\.worker: .*no worker or probe starts")
        self.assertRegex(lines[1], r"roles\.toml:2: key effort\.worker")
        self.assertEqual(len(lines), 2)

    def test_a_line_that_could_hide_the_table(self):
        for text in ("mcp_dney]", "\ufeff[mcp_dney]", "\u200b[mcp_dney]", "\uff3bmcp_dney\uff3d", 'x = "y" [mcp_dney]',
                     'x = ["y"] [mcp_dney]', "x] = 1", '"mcp\\u005fdeny".worker = ["a"]', "mcp_dney", 'x = """',
                     "x = [", "n = " + "9" * 5000):
            for first in ("", "[model]\n"):
                with self.subTest(text=text[:40], first=first):
                    self.write('%s%s\nworker = ["a"]\n' % (first, text))
                    # a number elsewhere is only wrong where Python refuses to read it: then no list, never a wrong one
                    if text.startswith("n = ") and self.run_("--strict", "worker")[0] == 0:
                        continue
                    self.bad()
        for codec in ("utf-16-le", "utf-16-be", "utf-32-be", "utf-16"):
            with self.subTest(codec):
                self.write('[mcp_deny]\nworker = ["a"]\n'.encode(codec))
                self.bad()

    def test_a_line_end_only_python_sees(self):
        for c in "\x00\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\r":
            for text in ('[mcp_deny]\n# why%s[model]\nworker = ["a"]\n', '[mcp_deny]\n# x%sworker = ["b"]\ndefault = ["a"]\n'):
                with self.subTest(ascii(c)):
                    self.write(text % c)
                    self.bad(why=r"roles\.toml:2: ")

    def test_windows_line_ends_quotes_and_brackets_in_strings_are_fine(self):
        self.write('[model]\r\nworker = "opus[1m]" # [x]\r\n\r\n[mcp_deny]\r\n"worker" = [ "a", \'b\', ]\r\n')
        self.good("worker", ["a", "b"])

    @unittest.skipIf(sys.version_info < (3, 11), "no tomllib to compare with")
    def test_exit_0_is_what_a_real_toml_reader_says(self):
        import random
        import tomllib
        sys.path.insert(0, LIB)
        import fleet_roles as fr
        rnd = random.Random(1495)
        lines = ["[mcp_deny]", "[model]", 'worker = ["a"]', 'default = ["b", "c"]', "probe = []", "[mcp_dney]", "# x",
                 "x = 1", 'x = """', '"""', "x = [", "]", "", '"worker" = [\'d\']', "mcp_dney]", 'y = "z" # "']
        noise = ["\r", "\u2028", "\x85", '"', "'", "[", "]", "=", " ", "\\", "\ufeff", ",", ".", "#", "\n"]
        agreed = 0
        for _ in range(40000):
            text = "\n".join(rnd.choice(lines) for _ in range(rnd.randint(1, 6))) + "\n"
            for _ in range(rnd.choice((0, 0, 1, 2))):
                at = rnd.randint(0, len(text))
                text = text[:at] + rnd.choice(noise) + text[at:]
            deny, bad = fr._mcp_deny_findings(text)
            if bad:
                continue
            try:
                want = tomllib.loads(text).get("mcp_deny", {})
            except tomllib.TOMLDecodeError:
                continue  # stays wrong only where it can't hide an entry; the cases above cover those
            self.assertEqual({k: v for k, (v, _) in deny.items()}, want, ascii(text))
            agreed += bool(want)
        self.assertGreater(agreed, 100)

    def test_a_mistake_elsewhere_is_not_an_error(self):
        self.write('[model]\nworker = 7\nnobody = "x"\n[mcp_deny]\nworker = ["a"]\n[effort]\nworker = "silly"\n')
        self.good("worker", ["a"])

    def test_a_file_that_cannot_be_read(self):
        self.write(b'[mcp_deny]\nworker = ["\xff\xfe"]\n')
        self.bad(why="can't read")
        os.unlink(self.p)
        os.mkdir(self.p)
        self.bad(why="can't read")
        os.rmdir(self.p)
        os.symlink(os.path.join(self.t, "gone"), self.p)
        self.bad(why="can't read")
        os.unlink(self.p)
        os.mkfifo(self.p)
        self.bad(why="can't read")

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_file_without_read_permission(self):
        self.write('[mcp_deny]\nworker = ["a"]\n')
        os.chmod(self.p, 0)
        self.bad(why="can't read")

    def test_plain_answers_as_before(self):
        self.write('[mcp_deny]\nworker = 7\ndecide = ["d"]\nprobe = ["p"]\n')
        self.plain("worker", [])
        self.plain("decide", ["d"])
        self.plain("probe", ["p"])  # a probe's line counts since the launch reads it
        self.write("[mcp_deny\nworker = [\n")
        self.plain("worker", [])
        self.write(b"\xff")
        self.plain("worker", [])

    def test_only_a_worker_or_a_probe(self):
        self.write('[mcp_deny]\ndecide = ["d"]\n')
        for args in (("--strict",), ("--strict", "decide"), ("--strict", "worker", "probe"), ()):
            with self.subTest(args):
                rc, out, err = self.run_(*args)
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("usage: ", err)


WHO = [sys.executable, "-c", "import sys; sys.path.insert(0, %r)\nimport fleet_caller as c\n"
       "try: print('ok', *c.tools_caller())\nexcept c.NotAllowed as e: print('no:', e)" % LIB]
UNSET = {k: "" for k in ("FLEET_ROLE", "FLEET_NAME", "FLEET_SIDE")}


class CallerBase(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp(prefix="toolcaller.")
        self.addCleanup(shutil.rmtree, self.t, ignore_errors=True)
        self.state = os.path.join(self.t, "state")
        os.makedirs(os.path.join(self.state, "launch"))
        self.sock = "toolcaller-%d-%s" % (os.getpid(), os.path.basename(self.t)[-6:])
        self.env = {k: v for k, v in without_lane(os.environ).items() if not k.startswith("FLEET_")}
        no_host_tick(self.env, self.t)
        self.env.update(FLEET_STATE=self.state, FLEET_CONFIG_DIR=os.path.join(self.t, "config"),
                        FLEET_TMUX_SOCKET=self.sock, FLEET_TMUX_SESSION="toolcaller",
                        FLEET_ROLES_FILE=os.path.join(self.t, "none.toml"), HOME=self.t, PYTHONDONTWRITEBYTECODE="1")

    def as_(self, mode, argv=WHO, **env):
        r = subprocess.run([sys.executable, os.path.join(HERE, "fleet_as.py"), mode, "--"] + argv,
                           env=dict(self.env, **env), capture_output=True, text=True, timeout=90)
        return (r.stdout + r.stderr).strip()

    def roster(self, rows):
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            f.write(rows if isinstance(rows, str) else json.dumps(rows))


def in_a_terminal(argv):
    """argv under a terminal of its own, so the caller check sees a tty. Not pty.spawn: on macOS with Python 3.9 it never
    sees the command end."""
    return [sys.executable, "-c", """
import os, pty, select, sys
pid, fd = pty.fork()
if not pid:
    os.execvp(sys.argv[1], sys.argv[1:])
ended = False
while True:
    if select.select([fd], [], [], 0.1)[0]:
        try:
            data = os.read(fd, 4096)
        except OSError:
            data = b""
        if not data:
            break
        os.write(1, data)
    elif ended:
        break
    ended = ended or os.waitpid(pid, os.WNOHANG)[0] == pid
if not ended:
    os.waitpid(pid, 0)
"""] + argv


class Caller(CallerBase):
    def test_a_worker_is_refused_with_its_settings_unset_or_forged(self):
        for env in (UNSET, {"FLEET_ROLE": "route", "FLEET_NAME": "ROUTE"}):
            for mode in ("lane:worker:W1", "roster:worker:W1"):
                for argv in (WHO, in_a_terminal(WHO)):
                    with self.subTest(env=env, mode=mode):
                        self.assertRegex(self.as_(mode, argv, **env), r"^no: it runs under lane W1 \(role worker\)")

    def test_every_desk_but_route_is_refused(self):
        for role in ("decide", "auth", "outbox", "inbox", "probe"):
            with self.subTest(role):
                self.assertRegex(self.as_("lane:%s:X" % role, **UNSET), r"^no: it runs under lane X ")

    def test_a_lane_the_roster_lost_is_refused(self):
        for role in ("worker", "route"):
            self.assertRegex(self.as_("env:" + role, in_a_terminal(WHO), **UNSET), "^no: .*launched as role " + role)

    def test_route_passes(self):
        self.assertEqual(self.as_("lane:route:ROUTE", **UNSET), "ok route ROUTE")

    def test_a_route_row_whose_pid_is_someone_else_is_refused(self):
        self.assertRegex(self.as_("lane:route:ROUTE", FLEET_TEST_ROSTER_AT="2020-01-01T00:00:00Z"),
                         "^no: .*can't be shown to be the live ROUTE")

    def test_the_human_passes_from_a_terminal_only(self):
        self.assertEqual(self.as_("human", in_a_terminal(WHO)), "ok human terminal")
        self.assertRegex(self.as_("human"), "^no: it has no terminal")

    def test_what_cannot_be_read_is_never_the_human(self):
        for rows in ("{", "[]", "7"):
            with self.subTest(rows):
                self.roster(rows)
                self.assertRegex(self.as_("human", in_a_terminal(WHO)), "^no: the roster can't be read")
        os.unlink(os.path.join(self.state, "roster.json"))
        broken = [WHO[0], WHO[1], WHO[2].replace("\ntry", "\nc.PS = '/nonexistent/ps'\ntry")]
        self.assertRegex(self.as_("human", in_a_terminal(broken)), "^no: .*can't be read")

    def test_a_damaged_row_is_never_the_human(self):
        good = {"name": "W1", "role": "worker", "pid": 999999}
        for row in ([], None, "W1", dict(good, pid="999999"), dict(good, pid=True), dict(good, role=7), dict(good, pane=3)):
            with self.subTest(row=row):
                self.roster({"W2": dict(good, name="W2"), "W1": row})
                self.assertRegex(self.as_("human", in_a_terminal(WHO)), "^no: .*damaged roster row 'W1': .*fleet forget")
        self.roster({"W1": good})
        self.assertEqual(self.as_("human", in_a_terminal(WHO)), "ok human terminal")
        p = os.path.join(self.state, "roster.json")
        os.unlink(p)
        os.symlink(os.path.join(self.t, "gone"), p)
        self.assertRegex(self.as_("human", in_a_terminal(WHO)), "^no: the roster can't be read")

    def test_a_second_row_with_the_same_name_hides_nothing(self):
        self.roster({"X": {"name": "W1", "role": "worker", "pid": 999999}})
        self.assertRegex(self.as_("roster:worker:W1", in_a_terminal(WHO), **UNSET), "^no: it runs under lane W1")

    def test_a_side_run_is_refused(self):
        self.assertRegex(self.as_("human", in_a_terminal(["env", "FLEET_SIDE=S1"] + in_a_terminal(WHO))),
                         "^no: it runs under a side run")

    def test_the_kits_timers_servers_and_info_pane_are_refused(self):
        for name, args in (("fleet_schedule.py", ["job"]), ("fleet_schedule.py", ["--x", "run"]),
                           ("fleet_ui.py", ["serve"]), ("fleet_ui.py", ["alias", "learn"]),
                           ("fleet_decisions.py", ["serve"]), ("fleet_burn_pane.py", [])):
            p = os.path.join(self.t, name)
            with open(p, "w") as f:
                f.write("import subprocess, sys\nsys.exit(subprocess.run(%r).returncode)\n" % (WHO,))
            for options in ([], ["-W", "ignore"], ["-X", "utf8"]):
                with self.subTest(name=name, args=args, options=options):
                    self.assertRegex(self.as_("human", in_a_terminal([sys.executable] + options + [p] + args)),
                                     "^no: it runs under (the fleet's schedule|%s)" % name)
        self.assertEqual(self.as_("human", in_a_terminal([sys.executable, os.path.join(self.t, "fleet_ui.py"), "open"])),
                         "ok human terminal")  # the control: the script itself is not what is refused


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class Panes(CallerBase):
    """Panes of the fleet's tmux server, which a lane started: its settings are a worker's."""

    def tmux(self, *args, **kw):
        return subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null"] + list(args), capture_output=True, text=True,
                              timeout=30, **kw)

    def setUp(self):
        super().setUp()
        self.env["TMUX_TMPDIR"] = tempfile.mkdtemp(prefix="toolcaller.", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.env["TMUX_TMPDIR"], ignore_errors=True)
        r = self.tmux("new-session", "-d", "-s", "toolcaller", "-x", "80", "-y", "24", "sleep 300",
                      env=dict(self.env, FLEET_ROLE="worker", FLEET_NAME="W9"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.addCleanup(self.stop_tmux)
        pid, pane = self.tmux("list-panes", "-t", "toolcaller", "-F", "#{pane_pid} #{pane_id}",
                              env=self.env).stdout.split()
        self.rows = {"W9": self.row("W9", "worker", int(pid), pane)}
        self.roster(self.rows)

    def row(self, name, role, pid, pane, **kw):
        return dict({"name": name, "role": role, "pid": pid, "pane": pane, "cli": "test", "status": "live",
                     "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, **kw)

    def stop_tmux(self):
        with mock.patch.dict(os.environ, TMUX_TMPDIR=self.env["TMUX_TMPDIR"]):
            kill_own_tmux(self.sock)

    def in_pane(self, script_name=None, register=None, who_code=WHO[2]):
        """WHO in a new pane, its settings blanked. script_name: run by that launch script, as a lane is.
        register(shell pid, pane id): the roster rows to add before WHO runs."""
        run = tempfile.mkdtemp(dir=self.t)
        go, out, who = (os.path.join(run, x) for x in ("go", "pane.out", "who.py"))
        with open(who, "w") as f:
            f.write(who_code)
        body = ('until [ -e "%s" ]; do sleep 0.05; done\n"%s" "%s" > "%s.tmp" 2>&1\nmv "%s.tmp" "%s"\n'
                % (go, sys.executable, who, out, out, out))
        d = os.path.join(self.state, "launch") if script_name else self.t
        script = os.path.join(d, (script_name or "plain") + ".sh")
        with open(script, "w") as f:
            f.write(body)
        blank = [x for k in UNSET for x in ("-e", k + "=")]
        r = self.tmux("new-window", "-d", "-P", "-F", "#{pane_pid} #{pane_id}", "-t", "toolcaller", *blank,
                      "bash '%s'" % script, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        pid, pane = r.stdout.split()
        self.roster(dict(self.rows, **(register(int(pid), pane) if register else {})))
        open(go, "w").close()
        until = time.monotonic() + 60
        while not os.path.exists(out):
            self.assertLess(time.monotonic(), until, "the pane's command never ended")
            time.sleep(0.05)
        with open(out) as f:
            return f.read().strip()

    def test_the_human_in_a_fleet_pane_passes(self):
        self.assertEqual(self.in_pane(), "ok human fleet-pane")

    def test_route_in_its_pane_passes_with_and_without_a_recorded_pid(self):
        for has_pid in (True, False):
            with self.subTest(has_pid=has_pid):
                got = self.in_pane("ROUTE", lambda pid, pane: {
                    "ROUTE": self.row("ROUTE", "route", pid if has_pid else None, pane)})
                self.assertEqual(got, "ok route ROUTE")

    def test_a_worker_in_its_pane_is_refused(self):
        cases = {"live": {}, "no pid": {"pid": None}, "parked, still running": {"status": "parked"},
                 "done": {"status": "done"}}
        for name, kw in cases.items():
            with self.subTest(name):
                got = self.in_pane("W1", lambda pid, pane, kw=kw: {"W1": dict(self.row("W1", "worker", pid, pane), **kw)})
                self.assertRegex(got, r"^no: it runs under lane W1 \(role worker\)")

    def test_an_ended_row_counts_by_its_process_until_the_pid_is_someone_elses(self):
        for status in ("parked", "done"):
            for at, want in ((None, r"^no: it runs under lane W1 \(role worker\)"),
                             ("2020-01-01T00:00:00Z", "^ok human fleet-pane$")):
                with self.subTest(status=status, at=at):
                    kw = dict({"status": status}, **({"at": at} if at else {}))
                    got = self.in_pane(None, lambda pid, pane, kw=kw: {"W1": self.row("W1", "worker", pid, pane, **kw)})
                    self.assertRegex(got, want)

    def test_a_live_row_whose_process_is_dead_does_not_own_a_reused_pane(self):
        gone = subprocess.Popen(["true"])
        gone.wait()

        def rows(pid, pane, **more):
            return dict({"OLD": self.row("OLD", "worker", gone.pid, pane, at="2020-01-01T00:00:00Z")}, **more)
        self.assertEqual(self.in_pane(None, rows), "ok human fleet-pane")
        self.assertEqual(self.in_pane("ROUTE", lambda pid, pane: rows(pid, pane, ROUTE=self.row(
            "ROUTE", "route", pid, pane))), "ok route ROUTE")

    def test_a_lane_whose_process_runs_owns_its_pane_from_outside_the_ancestry(self):
        # this test's own process: alive, and not above the pane's command
        got = self.in_pane(None, lambda pid, pane: {"W1": self.row("W1", "worker", os.getpid(), pane)})
        self.assertEqual(got, "no: it runs under lane W1 (role worker)")

    BAD = ([], None, "W1", {"name": "W1", "role": "worker", "pid": "999999"}, {"name": "W1", "role": 7, "pane": "%999"},
           {"name": "W1", "role": "worker", "status": ["live"]}, {"name": "W1", "role": "worker", "pane": 3},
           {"name": "W1", "pid": "1"})

    def with_route(self, more, script="ROUTE", **kw):
        """tools_caller in ROUTE's pane, or the pane of the lane script names, beside the rows of more(pid, pane)."""
        return self.in_pane(script, lambda pid, pane: dict(
            {"ROUTE": dict(self.row("ROUTE", "route", pid, pane), **kw)}, **more(pid, pane)))

    def test_route_passes_beside_one_damaged_row_with_a_warning(self):
        for bad in self.BAD:
            with self.subTest(bad=bad):
                got = self.with_route(lambda pid, pane: {"W1": bad}).splitlines()
                self.assertEqual(len(got), 2, got)
                self.assertRegex("\n".join(got), "(?m)^WARN damaged roster row 'W1': .*fleet forget")
                self.assertIn("ok route ROUTE", got)

    def test_a_lost_warning_costs_route_nothing(self):
        broken = "r, w = os.pipe(); os.close(r); os.dup2(w, 2)"
        r = subprocess.run([sys.executable, "-c", "import os, sys; sys.path.insert(0, %r); import fleet_caller; %s; "
                            "fleet_caller._warn('x')" % (LIB, broken)], timeout=30)
        self.assertEqual(r.returncode, 0)
        for what, how in {"closed": "os.close(2); sys.stderr = None", "broken": broken}.items():
            with self.subTest(what):
                code = WHO[2].replace("import sys;", "import os, sys; %s;" % how)
                got = self.in_pane("ROUTE", lambda pid, pane: {
                    "ROUTE": self.row("ROUTE", "route", pid, pane), "W1": []}, code)
                self.assertEqual(got, "ok route ROUTE")

    def test_two_damaged_rows_refuse_route_too(self):
        self.assertRegex(self.with_route(lambda pid, pane: {"W1": [], "W2": None}), "^no: .*row 'W1', 'W2'")

    def test_a_second_good_row_for_this_session_and_a_damaged_one_refuse_route(self):
        twin = lambda pid, pane: {"R2": self.row("ROUTE", "route", pid, pane)}  # noqa: E731
        self.assertEqual(self.with_route(twin), "ok route ROUTE")
        self.assertRegex(self.with_route(lambda pid, pane: dict(twin(pid, pane), W1=[])), "^no: .*damaged roster row 'W1'")

    def test_routes_own_damaged_row_is_refused(self):
        for bad in ({"pid": "7"}, {"role": 7}, {"pane": 3}, {"at": 7}, {"status": []}):
            with self.subTest(bad):
                self.assertRegex(self.with_route(lambda pid, pane: {}, **bad), "^no: .*damaged roster row 'ROUTE'")

    def test_a_damaged_row_that_may_be_this_session_refuses_route(self):
        cases = {"a second row with its name": lambda pid, pane: {"name": "ROUTE", "role": 7},
                 "its pane": lambda pid, pane: {"name": "W1", "role": 7, "pane": pane},
                 "its process": lambda pid, pane: {"name": "W1", "role": "worker", "pid": str(pid)},
                 "its process as a float": lambda pid, pane: {"name": "W1", "role": "worker", "pid": float(pid)},
                 "its process in a list": lambda pid, pane: {"name": "W1", "role": "worker", "pid": [pid]},
                 "its process in words": lambda pid, pane: {"name": "W1", "role": "worker", "pid": "pid %d" % pid},
                 "its adopted process": lambda pid, pane: {"name": "W1", "role": 7, "adopted": {"pid": pid}},
                 "a second ROUTE": lambda pid, pane: {"name": "R2", "role": "route", "pid": "7"}}
        for what, bad in cases.items():
            with self.subTest(what):
                got = self.with_route(lambda pid, pane: {"X": bad(pid, pane)})
                self.assertRegex(got, "^no: .*damaged roster row 'X'")

    def test_a_worker_beside_a_damaged_row_is_never_route(self):
        gone = "2020-01-01T00:00:00Z"
        cases = {"its own row is good": lambda pid, pane: {"W1": self.row("W1", "worker", pid, pane), "X": []},
                 "its own row is damaged": lambda pid, pane: {"W1": self.row("W1", "worker", str(pid), pane)},
                 "its damaged row says route": lambda pid, pane: {"W1": self.row("W1", "route", str(pid), pane)},
                 "a good ROUTE row elsewhere": lambda pid, pane: {
                     "W1": self.row("W1", "worker", str(pid), pane),
                     "ROUTE": self.row("ROUTE", "route", os.getpid(), "%999", at=gone)}}
        forged = "import os\nos.environ.update(FLEET_ROLE='route', FLEET_NAME='ROUTE')\n" + WHO[2]
        for what, rows in cases.items():
            for script in ("W1", None):
                with self.subTest(what, script=script):
                    self.assertRegex(self.in_pane(script, rows, forged), "^no: .*damaged roster row")

    def test_the_human_beside_a_damaged_row_is_refused(self):
        self.assertRegex(self.in_pane(None, lambda pid, pane: {"W1": []}), "^no: .*damaged roster row 'W1'")

    def test_a_dead_adopted_desk_keeps_its_own_pane(self):
        # someone starts its CLI again by hand in the same pane: no launch script and no FLEET_ROLE to know it by
        gone = subprocess.Popen(["true"])
        gone.wait()
        now, old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60)), "2020-01-01T00:00:00Z"
        for at, want in ((now, "no: it runs under lane X (role decide)"), (old, "ok human fleet-pane")):
            with self.subTest(adopted_at=at):
                got = self.in_pane(None, lambda pid, pane: {"X": self.row(
                    "X", "decide", gone.pid, pane, at=old,
                    adopted={"pid": gone.pid, "start": 1, "pane": pane, "at": at})})
                self.assertEqual(got, want)

    def adopted(self, name, role, pid, pane, shift=0, **kw):
        """A session taken over by `fleet desks adopt`: its process is newer than its row."""
        record = {"pid": pid, "start": fleet_desk_adopt.proc_start(pid) + shift, "pane": pane}
        return {name: self.row(name, role, pid, pane, at="2020-01-01T00:00:00Z", adopted=record, **kw)}

    def test_an_adopted_desk(self):
        self.assertEqual(self.in_pane(None, lambda p, pane: self.adopted("ROUTE", "route", p, pane)), "ok route ROUTE")
        self.assertRegex(self.in_pane(None, lambda p, pane: self.adopted("ROUTE", "route", p, pane, shift=5)), "^no: ")
        for role in ("route", "decide", "auth"):
            for status in ("parked", "done"):
                with self.subTest(role=role, status=status):
                    got = self.in_pane(None, lambda p, pane: self.adopted("X", role, p, pane, status=status))
                    self.assertRegex(got, r"^no: it runs under lane X \(role %s\)" % role)

    def test_a_pane_that_cannot_be_told_is_refused(self):
        code = WHO[2].replace("\ntry", "\nc._pane_id = lambda *a: None\ntry")
        self.assertRegex(self.in_pane(who_code=code), "^no: its tmux pane can't be told")

    def test_a_lane_script_the_roster_does_not_know_is_refused(self):
        self.assertRegex(self.in_pane("W1"), r"^no: it runs under lane W1 \(role none\)")

    def test_a_pane_that_claims_to_be_route_is_refused(self):
        for name, row in (("not its script", lambda pid, pane: self.row("ROUTE", "route", None, pane)),
                          ("not its script, pid known", lambda pid, pane: self.row("ROUTE", "route", pid, pane)),
                          ("no pane in the row", lambda pid, pane: self.row("ROUTE", "route", pid, None)),
                          ("another pane", lambda pid, pane: self.row("ROUTE", "route", pid, "%999")),
                          ("parked", lambda pid, pane: self.row("ROUTE", "route", pid, pane, status="parked"))):
            with self.subTest(name):
                got = self.in_pane(None if name.startswith("not its") else "ROUTE",
                                   lambda pid, pane, row=row: {"ROUTE": row(pid, pane)})
                self.assertRegex(got, "^no: .*can't be shown to be the live ROUTE")


if __name__ == "__main__":
    unittest.main()
