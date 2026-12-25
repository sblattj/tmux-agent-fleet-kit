#!/usr/bin/env python3
"""Issue #920: a Claude desk with the short skills list sees names, not descriptions, so its own text must say when to
use each kit skill it needs. AUTH once lost its claim check that way: the rule lived only in the skill's description."""
import json
import os
import re
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECK, REGROUND = "refuting-claims-before-opening-a-call", "regrounding-on-every-source-before-recommending"
# desk -> {kit skill: words of the moment to use it, on the same line as its name}
MOMENT = {
    "route": {CHECK: "`decision_open` that states facts", REGROUND: "recommended option",
              "retiring-the-fleet-into-handoffs": "switching the Claude account by hand"},
    "decide": {CHECK: "asserts facts", REGROUND: "Before your own rec"},
    "auth": {CHECK: "`decision_open` that states facts", REGROUND: "mark a rec"},
    "outbox": {CHECK: "`decision_open` that states facts", REGROUND: "mark a rec"},
    "inbox": {CHECK: "`decision_open` that states facts", REGROUND: "mark a rec"},
}
SHARED = {"checking-a-peer-before-relaying": "Before relaying a go-ahead", "launching-a-goal-lane": "starts with `fleet launch"}


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def settings(desk):
    return json.loads(read("roles/%s.claude.json" % desk))


def told(text, skill, moment):
    return any(re.search(r"\b%s\b" % re.escape(skill), ln) and moment in ln for ln in text.split("\n"))


class DeskSkillTriggers(unittest.TestCase):
    def test_every_desk_with_the_short_list_is_covered(self):
        short = {f[:-len(".claude.json")] for f in os.listdir(os.path.join(ROOT, "roles")) if f.endswith(".claude.json")
                 and "SLASH_COMMAND_TOOL_CHAR_BUDGET" in settings(f[:-len(".claude.json")]).get("env", {})}
        self.assertEqual(short, set(MOMENT))

    def test_the_text_names_each_skill_with_its_moment(self):
        for desk, skills in MOMENT.items():
            for kind, text in (("claude", read("roles/%s.md" % desk)),
                               ("codex", tomllib.loads(read("roles/%s.codex.toml" % desk))["developer_instructions"])):
                for skill, moment in skills.items():
                    with self.subTest(desk=desk, text=kind, skill=skill):
                        self.assertTrue(told(text, skill, moment))
                        self.assertTrue(os.path.exists(os.path.join(ROOT, "skills", skill, "SKILL.md")))
        for skill, moment in SHARED.items():
            with self.subTest(shared=skill):
                self.assertTrue(told(read("rules/AGENTS.fleet.md"), skill, moment))

    def test_a_desk_without_helpers_is_told_to_check_by_itself(self):
        for desk in MOMENT:
            with self.subTest(desk=desk):
                line = next(ln for ln in read("roles/%s.md" % desk).split("\n") if CHECK in ln)
                no_agent = "Agent" in settings(desk).get("permissions", {}).get("deny", [])
                self.assertEqual("no helper agents" in line, no_agent)

    def test_control_a_name_without_its_moment_is_not_enough(self):
        self.assertFalse(told("- skills: `%s`" % CHECK, CHECK, "states facts"))


if __name__ == "__main__":
    unittest.main()
