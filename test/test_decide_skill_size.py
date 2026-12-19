"""Issue #969: Claude Code re-attaches an invoked skill after a compaction only up to about 20,000 characters, its
"Base directory" header and the truncation marker included (logs show cuts at 19,901 to 19,973). The desk skill must
fit whole, with its rare-cases trigger list near the top, so a compaction never drops the lines that send the desk to
rare-cases.md.
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIR = os.path.join(ROOT, "skills", "running-the-decisions-desk")
LIMIT = 19000  # characters; the cap is 20,000 and the header plus marker take a few hundred


def read(name):
    with open(os.path.join(DIR, name), encoding="utf-8") as f:
        return f.read()


class DeskSkillSize(unittest.TestCase):
    def test_skill_fits_under_the_reattach_cap(self):
        n = len(read("SKILL.md"))
        self.assertLessEqual(n, LIMIT, "SKILL.md is %d characters; move rare detail into rare-cases.md" % n)

    def test_trigger_list_comes_before_the_loop(self):
        s = read("SKILL.md")
        self.assertLess(s.index("## Rare cases: read rare-cases.md"), s.index("## Do this"))

    def test_every_trigger_fits_in_the_first_19000_characters(self):
        s = read("SKILL.md")
        start = s.index("## Rare cases: read rare-cases.md")
        end = s.find("\n## ", start + 1)
        end = len(s) if end < 0 else end
        self.assertLess(end, LIMIT)

    def test_triggers_name_what_the_desk_sees(self):
        s = read("SKILL.md")
        self.assertRegex(s, r"come back for a real pick \(`fleet decisions pick` says `already answered`\)")
        self.assertRegex(s, r"just reopened \(`SendMessage` says `Failed to send to <lane>`\)")

    def test_rare_cases_points_at_the_new_work_rule_where_it_lives(self):
        r = read("rare-cases.md")
        self.assertNotIn("the human's own ask above", r)
        self.assertIn("The human's own new-work ask needs a call on record", read("SKILL.md"))
        self.assertIn("The human's own new-work ask needs a call on record", r)

    def test_parked_asker_line_points_at_the_failed_wake_case(self):
        self.assertTrue(re.search(r"reopens it \(a wake that then fails: rare-cases\.md\)", read("SKILL.md")))


if __name__ == "__main__":
    unittest.main()
