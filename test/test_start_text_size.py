#!/usr/bin/env python3
"""Issue #1217: every desk and lane loads the kit's own texts at each start, so they must not grow unnoticed.
test/start_text_limits.json holds a limit in characters for the rules, each role text (and the .txt parts a start adds), each skill's description, the
desk briefs and the tool list (names, descriptions and schemas as tools/list sends them). A text over its limit fails with its name and by
how much.

To raise a limit on purpose: first look for something the text says twice or that a command prints itself. Then run
`python3 test/test_start_text_size.py --set NAME` (NAME as the failure prints it), which writes the size of today plus a
little room, and say in the commit why every start should carry the extra text. The same command lowers a limit after a
cut."""
import glob
import json
import os
import re
import sys
import tomllib
import unittest

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
LIMITS = os.path.join(ROOT, "test", "start_text_limits.json")
HOW = "cut it, or raise the limit on purpose: python3 test/test_start_text_size.py --set '%s'"


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def description(text):
    """The description and when_to_use of a skill, with the indented lines each goes on to."""
    found = re.findall(r"^(?:description|when_to_use):[ \t]*(.*(?:\n[ \t]+.*)*)", text.split("\n---", 1)[0], re.M)
    return " ".join(x.strip().strip('"') for x in found)


def sizes():
    import fleet_mesh
    import fleet_probe
    out = {"rules/AGENTS.fleet.md": len(read("rules/AGENTS.fleet.md"))}
    for p in sorted(glob.glob(os.path.join(ROOT, "roles", "*.md")) + glob.glob(os.path.join(ROOT, "roles", "*.txt"))):
        rel = os.path.relpath(p, ROOT)
        if rel != "roles/README-roles.md" and not rel.endswith(".agy.md"):  # the agy files are a header each
            out[rel] = len(read(rel))
    for p in sorted(glob.glob(os.path.join(ROOT, "skills", "*", "SKILL.md"))):
        rel = os.path.relpath(p, ROOT)
        out[rel + " description"] = len(description(read(rel)))
    for p in sorted(glob.glob(os.path.join(ROOT, "roles", "*.codex.toml"))):  # what only Codex gets on top of the .md
        rel = os.path.relpath(p, ROOT)
        with open(p, "rb") as f:
            text = tomllib.load(f)["developer_instructions"]
        extra = len(text) - len(read(rel.replace(".codex.toml", ".md")).strip())
        if extra > 40:
            out[rel + " extra"] = extra
    for name, text in re.findall(r'^(brief_\w+)="(.*)"$', read("bin/fleet-desks"), re.M):
        out["bin/fleet-desks " + name] = len(text)
    out["lib/fleet_probe.py tool list"] = len(json.dumps([t[:3] for t in fleet_probe.MCP_TOOLS], separators=(",", ":")))
    out["lib/fleet_mesh.py Kiro tool"] = len(json.dumps(fleet_mesh.KIRO_TOOL, separators=(",", ":")))
    for role in ("", "outbox"):
        name = "lib/fleet_mesh.py tool list" + (" (%s)" % role if role else "")
        out[name] = len(json.dumps(fleet_mesh.listed_tools(role), separators=(",", ":")))
    return out


def over(now, limits):
    bad = ["%s has no limit; %s" % (n, HOW % n) for n in sorted(set(now) - set(limits))]
    bad += ["%s has a limit but is gone: take its line out of test/start_text_limits.json" % n
            for n in sorted(set(limits) - set(now))]
    return bad + ["%s is %d characters, %d over its limit of %d; %s" % (n, now[n], now[n] - limits[n], limits[n], HOW % n)
                  for n in sorted(now) if n in limits and now[n] > limits[n]]


def room(n):
    """The limit for a text of n characters: about 1% room and never over 60, so a typo fix passes and a sentence of more than 60 characters does not."""
    return n + min(60, max(20, n // 100))


class StartTextSize(unittest.TestCase):
    def test_no_start_text_is_over_its_limit(self):
        with open(LIMITS, encoding="utf-8") as f:
            self.assertEqual(over(sizes(), json.load(f)), [])

    def test_every_skill_description_is_found(self):
        for n, size in sizes().items():
            self.assertGreater(size, 40, n)

    def test_the_tool_list_keeps_the_hints_a_lane_acts_on(self):
        import fleet_mesh
        tools = {t["name"]: t["inputSchema"]["properties"] for t in fleet_mesh.listed_tools()}
        opened, revised = tools["decision_open"], tools["decision_revise"]
        self.assertIn("prefills the rec", json.dumps(opened["options"]))
        self.assertIn("inferred from subject, claim refs and option wording", opened["external"]["description"])
        for k in ("findings", "severe", "processOnly"):
            with self.subTest(k):
                self.assertTrue(revised["pr"]["properties"][k].get("description"))
                self.assertEqual(revised["pr"]["properties"][k], opened["pr"]["properties"][k])
        self.assertNotIn("description", revised["pr"]["properties"]["openThreads"])  # control: the rest is on decision_open

    def test_control_a_text_that_grew_is_named_with_its_growth(self):
        now = sizes()
        limits = {n: room(s) for n, s in now.items()}
        self.assertEqual(over(now, limits), [])
        for n in now:
            grown = dict(now, **{n: limits[n] + 7})
            got = over(grown, limits)
            self.assertEqual(len(got), 1)
            self.assertTrue(got[0].startswith(n + " is "), got[0])
            self.assertIn(" 7 over its limit", got[0])

    def test_control_a_new_or_removed_text_is_named(self):
        self.assertIn("b has no limit", over({"a": 1, "b": 1}, {"a": 1})[0])
        self.assertIn("a has a limit but is gone", over({}, {"a": 1})[0])


def set_limits(names):
    now, limits = sizes(), {}
    if os.path.exists(LIMITS):
        with open(LIMITS, encoding="utf-8") as f:
            limits = json.load(f)
    for n in list(now) if names == ["all"] else names:
        if n not in now:
            print("FAIL no start text named %r; one of: %s" % (n, ", ".join(sorted(now))))
            return 2
        print("%s: %s -> %d (%d characters now)" % (n, limits.get(n, "none"), room(now[n]), now[n]))
        limits[n] = room(now[n])
    with open(LIMITS, "w", encoding="utf-8") as f:
        f.write(json.dumps({n: limits[n] for n in sorted(limits)}, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--set"]:
        sys.exit(set_limits(sys.argv[2:]))
    unittest.main()
