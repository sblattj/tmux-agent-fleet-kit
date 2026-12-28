#!/usr/bin/env python3
"""Issue #1168: what the role texts say about tools is what the code prints and takes. A line, state or command that a text
names and no code has fails here, and so does one the table below doesn't know."""
import ast
import os
import re
import sys
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import fleet_launch_tools as L  # noqa: E402
import fleet_tools  # noqa: E402
import fleet_tools_ask as A  # noqa: E402
import fleet_tools_watch as W  # noqa: E402

DETAIL = ("skills/fleet-rules-detail/route.md", "skills/fleet-rules-detail/worker.md")
TEXTS = tuple("roles/%s.md" % r for r in ("route", "decide", "worker", "probe")) + DETAIL
# what a text may name: (the words, the file whose own text has them, and how they stand there)
KNOWN = {
    "TOOL-ASK": ("lib/fleet_tools_watch.py", "TOOL-ASK %s: "),
    "TOOL-ADD": ("lib/fleet_tools_watch.py", "TOOL-ADD %s: "),
    "TOOL-MISSING": ("lib/fleet_tools_watch.py", "TOOL-MISSING %s %s: "),
    "ROLES-BROKEN": ("lib/fleet_launch_tools.py", "ROLES-BROKEN %s"),
    "keep-tool-ask": ("bin/fleet-lifecycle", '"keep-tool-" + tools'),  # tools: what holds() of fleet_tools_watch says
    "keep-tool-add": ("bin/fleet-lifecycle", '"keep-tool-" + tools'),
    "Next:": ("lib/fleet_tools_watch.py", "Next: %s"),
    "Left out here": ("lib/fleet_launch_tools.py", "Left out %s: "),
    "Added:": ("lib/fleet_tools_ask.py", "Added: %s"),
    "was closed unanswered": ("lib/fleet_tools_ask.py", "was closed unanswered"),
    "all(unanswered)": ("lib/fleet_tools_watch.py", "all(unanswered)"),
    "all(old)": ("lib/fleet_tools_watch.py", "all(old)"),
    "(has-all)": ("lib/fleet_tools_watch.py", "(has-all)"),
    "LAUNCH:": ("lib/fleet_probe.py", "LAUNCH: "),
    "PROBE-REQUEST": ("lib/fleet_probe.py", "PROBE-REQUEST "),
}
LINE = re.compile(r"\b(?:TOOLS?-[A-Z]+(?:-[A-Z]+)*|ROLES-[A-Z]+|keep-tool-[a-z]+)\b|\ball\([a-z]+\)|\(has-[a-z]+\)")


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def said(rel):
    """The strings of a Python file, comments and docstrings not among them; of a shell script its lines without comments."""
    if rel == "bin/fleet-lifecycle":
        return "\n".join(x for x in read(rel).splitlines() if not x.lstrip().startswith("#"))
    tree = ast.parse(read(rel))
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    return "\n".join(n.value for n in ast.walk(tree)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs)


def unknown(text):
    return sorted(set(LINE.findall(text)) - set(KNOWN))


class Names(unittest.TestCase):
    def test_every_name_in_a_text_is_one_the_code_prints(self):
        for rel in TEXTS:
            self.assertEqual(unknown(read(rel)), [], rel)
        for name, (rel, words) in KNOWN.items():
            with self.subTest(name):
                self.assertIn(words, said(rel))
                self.assertTrue(any(name in read(t) for t in TEXTS), "no text names it")

    def test_control_a_made_up_name_is_found(self):
        self.assertEqual(unknown("on `TOOL-GONE T7`, `keep-tool-wish` or tools=all(maybe) do this; TOOL-ASK is fine"),
                         ["TOOL-GONE", "all(maybe)", "keep-tool-wish"])
        self.assertNotIn("TOOL-GONE", said("lib/fleet_tools_watch.py"))

    def test_the_lines_themselves(self):
        ask = {"id": "T7", "name": "web", "at": "2026-01-01T00:00:00Z"}
        self.assertTrue(W.ask_line("LANE", ask, 1767226800).startswith("TOOL-ASK T7: LANE "))
        self.assertTrue(W.decide_line("LANE", ask, 1767226800).startswith("TOOL-ASK T7: ROUTE has not answered LANE's ask "))
        self.assertIn("%s: %s asks for %s. Its words: ", said("lib/fleet_tools_ask.py"))
        self.assertIn("`T7: LANE asks for NAME` (`TOOL-ASK T7: ...` when", read("roles/route.md"))
        self.assertIn("`TOOL-ASK T7: ROUTE has not answered LANE's ask ...`", read("roles/decide.md"))
        broken = L.broken_text("FILE", ["worker"], ["x"], [])
        self.assertTrue(broken.startswith("ROLES-BROKEN FILE: "))
        self.assertIn("fleet roles check", broken)
        self.assertTrue(L.line(["web"]).startswith("Left out here and in your subagents: web."))
        self.assertIn(" Added: ", said("lib/fleet_tools_ask.py"))

    def test_the_two_tick_actions(self):
        row = {"name": "x", "role": "worker", "tools": {"answer": ["base"], "out": ["web"], "adds": [], "asks": [
            {"id": "T7", "name": "web", "state": "open", "at": "2026-01-01T00:00:00Z"}]}}
        self.assertEqual(W.holds(row, 1767226800, "x"), "ask")
        row["tools"]["asks"][0]["state"] = "coming"
        self.assertEqual(W.holds(row, 1767226800, "x"), "add")

    def test_the_commands(self):
        for rel, verb in (("roles/route.md", "`fleet tools add LANE NAME`"), ("roles/route.md", "`fleet tools deny T7 --why TEXT`"),
                          ("roles/worker.md", "`fleet tools ask NAME --why TEXT`")):
            self.assertIn(verb, read(rel))
        code = said("bin/fleet-tools") + said("lib/fleet_tools_ask.py")
        for verb in ("ask", "add", "deny"):
            self.assertIn("fleet tools " + verb, code)
        self.assertIn("--now", code)

    def test_the_times(self):
        self.assertEqual((A.LATE, W.ASK_EVERY, W.ADD_EVERY, W.ROLES_EVERY), (1800, 600, 1800, 1800))
        self.assertIn("within 30 minutes", read("roles/route.md"))
        self.assertIn("30 minutes at most", read("roles/probe.md"))
        self.assertIn("again every 10 minutes, `TOOL-ADD` and `ROLES-BROKEN` every 30", read(DETAIL[0]))


class Answers(unittest.TestCase):
    def test_every_answer_routes_text_suggests_is_taken(self):
        found = set(re.findall(r"`(base(?:,[a-z]+)*|all|web|skills|browser|agents)`", read("roles/route.md")))
        self.assertLessEqual({"base,agents", "base,skills", "base,web", "base", "all"}, found)
        for answer in found:
            fleet_tools.resolve("worker", "claude", answer, servers=["cdp-toolkit"])
        for answer in ("base", "base,web", "all"):
            fleet_tools.resolve("probe", "claude", answer)
        with self.assertRaises(fleet_tools.ToolsError):
            fleet_tools.resolve("probe", "claude", "base,agents")

    def test_readme_has_the_table_of_the_refusal(self):
        part = read("README.md").split("#### Which tools a lane gets\n")[1].split("\n#### ")[0]
        for name, _ in L.WORKER_NAMES + L.PROBE_NAMES:
            self.assertIn("`%s`" % name, part)
        self.assertIn("--tools base,agents", part)

    def test_no_text_shows_a_launch_of_a_new_lane_without_an_answer(self):
        shown = re.compile(r"`(fleet (?:launch|pr-loop (?:start|sweep)) [^`]*(?:<[^`]*>| goal | prompt )[^`]*)`")
        for rel in ("roles/route.md", DETAIL[0]) + ("skills/launching-a-goal-lane/SKILL.md", "skills/retiring-the-fleet-into-handoffs/SKILL.md"):
            for cmd in shown.findall(read(rel)):
                if " resume <" not in cmd and "--decision" not in cmd and "--dry-run" not in cmd:
                    self.assertIn("--tools", cmd, rel)


class Copies(unittest.TestCase):
    def test_claude_and_codex_read_the_same(self):
        for role in ("route", "decide", "worker", "probe"):
            body = tomllib.loads(read("roles/%s.codex.toml" % role))["developer_instructions"]
            self.assertEqual(body.strip(), read("roles/%s.md" % role).strip(), role)


if __name__ == "__main__":
    unittest.main()
