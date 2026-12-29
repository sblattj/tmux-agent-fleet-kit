#!/usr/bin/env python3
"""Issue #699: follow-ups in a finished lane's report that need the human's yes become one DECIDE call each,
opened by ROUTE before it parks the lane. ROUTE's role text (both copies) carries the rule (#920 moved the fleet
rules' copy there); the worker close step never asks a lane to open them."""
import os
import tomllib
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return f.read()


def followup_lines(text):
    return [ln for ln in text.splitlines() if "follow-up" in ln.lower() and "decision_open" in ln]


class TestRouteFollowupCalls(unittest.TestCase):
    def assert_rule(self, line, rel):
        low = line.lower()
        self.assertIn("finish", low, rel)
        self.assertIn("one call on", low, rel)
        self.assertIn("per follow-up", low, rel)
        self.assertIn("before", low, rel)
        self.assertIn("park", low, rel)
        self.assertIn("recommended option", low, rel)
        self.assertRegex(low, r"launch(es)? nothing", rel)

    def test_route_md_carries_the_rule_in_the_lane_finishes_bullet(self):
        hits = followup_lines(read("roles/route.md"))
        self.assertEqual(len(hits), 1, "one follow-up rule line in roles/route.md")
        self.assert_rule(hits[0], "roles/route.md")
        self.assertIn("When a lane finishes", hits[0], "rule rides in the 'When a lane finishes' bullet")
        self.assertIn("starts only from DECIDE's `TASK` line after the yes", hits[0])
        self.assertIn("(rec)", hits[0])

    def test_route_codex_toml_mirrors_route_md(self):
        instr = tomllib.loads(read("roles/route.codex.toml"))["developer_instructions"]
        md = followup_lines(read("roles/route.md"))
        toml = followup_lines(instr)
        self.assertEqual(toml, md, "route.codex.toml carries the same rule line as route.md")

    def test_fleet_rules_line_moved_to_route_md(self):
        """#920: the fleet rules' copy (only ROUTE acts on it) moved into ROUTE's role text; every lane but ROUTE no
        longer loads it. The lane-finishes bullet says it once."""
        self.assertEqual(followup_lines(read("rules/AGENTS.fleet.md")), [], "rules/AGENTS.fleet.md")
        hits = followup_lines(read("roles/route.md"))
        self.assertEqual(len(hits), 1, "one follow-up rule line in roles/route.md")
        self.assert_rule(hits[0], "roles/route.md")
        self.assertIn("open one call on DECIDE (`decision_open`) per follow-up", hits[0])

    def test_worker_close_step_asks_for_no_followup_calls(self):
        for rel in ("roles/worker.md",):
            text = read(rel)
            close = [ln for ln in text.splitlines() if ln.startswith("- When the goal is met:") and "fleet-goal close" in ln]
            self.assertEqual(len(close), 1, rel)
            self.assertNotIn("follow-up", close[0].lower(), rel)
            self.assertEqual(followup_lines(text), [], "%s asks a worker to open follow-up calls" % rel)
        instr = tomllib.loads(read("roles/worker.codex.toml"))["developer_instructions"]
        self.assertEqual(followup_lines(instr), [], "worker.codex.toml asks a worker to open follow-up calls")
        rules = read("rules/AGENTS.fleet.md")
        close = [ln for ln in rules.splitlines() if ln.startswith("- A lane whose goal is met closes with one command")]
        self.assertEqual(len(close), 1)
        self.assertNotIn("follow-up", close[0].lower())
        self.assertNotIn("decision_open", close[0])

    def test_lesson_note_goes_passive(self):
        """#920 (Q1345): the 'For LEARN' line lands in DECIDE's inbox (LEARN is retired) and asks nothing of it, so
        ROUTE sends it passive: one inbox row, no wake. The detail file says how; both role copies name the switch and
        the heading."""
        rel = "skills/fleet-rules-detail/route.md"
        hits = [ln for ln in read(rel).splitlines() if "send LEARN one line" in ln]
        self.assertEqual(len(hits), 1, rel)
        self.assertIn("`passive: true`", hits[0], rel)
        self.assertIn("no wake", hits[0], rel)
        instr = tomllib.loads(read("roles/route.codex.toml"))["developer_instructions"]
        for rel, text in (("roles/route.md", read("roles/route.md")), ("roles/route.codex.toml", instr)):
            hits = [ln for ln in text.splitlines() if "fleet auto status learn" in ln]
            self.assertEqual(len(hits), 1, rel)
            self.assertIn("(detail: Done line for lessons)", hits[0], rel)


if __name__ == "__main__":
    unittest.main()

