#!/usr/bin/env python3
"""DECIDE's chart rule (issue #958, part of #956): the role text and the decisions-desk skill tell DECIDE to add a
fenced `fleet-chart` block when it shows numbers over time or across groups, tokens or counts only, with the plain
numbers kept for panes that cannot draw. The example block in each file's rule must come out of
`fleet decisions chat --json` as a chart card, after the plain text, so a rule that drifts from the parser fails here.

Builds its own mktemp state dir and Claude projects root; nothing reads the live fleet.
Run: python3 -m unittest test/test_decide_chart_rule.py -v
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECISIONS = os.path.join(ROOT, "lib", "fleet_decisions.py")
FILES = ("roles/decide.md", "roles/decide.codex.toml", "skills/running-the-decisions-desk/SKILL.md")
SID = "00000000-0000-4000-8000-000000000958"
EXAMPLE = re.compile(r"`(\{.*?\"bars\".*?\})`")


def rule_lines(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return [ln for ln in f.read().split("\n") if "fleet-chart" in ln]


class TestChartRule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="decide-chart-rule-")
        self.state = os.path.join(self.tmp, "state")
        self.projects = os.path.join(self.tmp, "projects")
        os.makedirs(self.state)
        os.makedirs(os.path.join(self.projects, "-proj"))
        with open(os.path.join(self.state, "roster.json"), "w") as f:
            json.dump({"DECIDE": {"name": "DECIDE", "role": "decide", "status": "live", "session_id": SID,
                                  "at": "2026-12-01T00:00:00Z"}}, f)
        open(os.path.join(self.state, "decisions.jsonl"), "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def chat(self, text):
        with open(os.path.join(self.projects, "-proj", SID + ".jsonl"), "w") as f:
            f.write(json.dumps({"type": "assistant", "uuid": "a1", "timestamp": "2026-12-01T10:00:00Z",
                                "sessionId": SID, "isSidechain": False,
                                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}) + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("FLEET_", "TMUX"))}
        env.update({"FLEET_STATE": self.state, "FLEET_UI_CLAUDE_PROJECTS": self.projects, "HOME": self.tmp,
                    "PATH": "/usr/bin:/bin"})
        p = subprocess.run([sys.executable, DECISIONS, "chat", "--json"], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)["cards"]

    def test_each_file_has_one_rule_line(self):
        for path in FILES:
            lines = rule_lines(path)
            self.assertEqual(len(lines), 1, "%s: want one line naming fleet-chart, got %d" % (path, len(lines)))
            line = lines[0]
            for words in ("over time or across groups", "token", "never money", "panes that cannot draw"):
                self.assertIn(words, line, "%s: rule line lacks %r" % (path, words))

    def test_role_copies_agree(self):
        self.assertEqual(rule_lines("roles/decide.md"), rule_lines("roles/decide.codex.toml"))

    def test_rule_example_renders_as_a_chart_card_after_the_plain_numbers(self):
        for path in FILES:
            m = EXAMPLE.search(rule_lines(path)[0] if rule_lines(path) else "")
            self.assertIsNotNone(m, "%s: rule line has no `{... \"bars\" ...}` example" % path)
            example = json.loads(m.group(1))
            plain = "Tokens per lane, last 24h: " + ", ".join(
                "%s %s" % (b["label"], b["value"]) for b in example["bars"])
            cards = self.chat(plain + "\n```fleet-chart\n" + m.group(1) + "\n```")
            self.assertEqual([c["type"] for c in cards], ["text", "chart"], "%s: %r" % (path, cards))
            self.assertEqual(cards[0]["text"], plain, path)
            chart = cards[1]
            self.assertEqual(chart["kind"], "bar", path)
            self.assertEqual(chart["bars"], example["bars"], path)
            self.assertEqual(chart["unit"], example["unit"], path)
            self.assertRegex(chart["unit"], r"token|count", path)


if __name__ == "__main__":
    unittest.main()
