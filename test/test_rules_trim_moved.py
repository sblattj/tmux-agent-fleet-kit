#!/usr/bin/env python3
"""Issue #920: the shared rules every desk and lane loads at start got shorter with no rule lost.
test/fixtures/rules_trim/moved-rules.tsv lists each rule of the old text (old_line, old_phrase) with the file and the
words that hold it now (to_file, phrase); this test greps each one there.

A rule may land in the shared rules, in the role text of the one desk it is for, or in a skill any CLI can print. The
rules that guard an approval, a send, a sign-in, a launch or a destructive command must stay in the shared rules
themselves: on some CLIs that text is the only guard, and a skill is read only on demand."""
import csv
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TABLE = os.path.join(ROOT, "test", "fixtures", "rules_trim", "moved-rules.tsv")
RULES = "rules/AGENTS.fleet.md"
DETAIL = "skills/fleet-rules-detail/"
DESK_FILES = ("route.md", "auth.md", "outbox.md", "inbox.md")
HOMES = {RULES, "roles/route.md", "roles/decide.md", "roles/auth.md", DETAIL + "SKILL.md",
         *(DETAIL + f for f in DESK_FILES)}
# old lines whose rule has to be in the text every lane loads
START = {8, 9, 10, 11, 12, 13, 16, 17, 18, 21, 22, 23, 26, 27, 28, 29, 30, 33, 34, 35, 38, 39, 40, 42, 43, 44, 45,
         48, 49, 50, 53, 54, 55}


def flat(text):
    return re.sub(r"\s+", " ", text).strip()


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def lands(phrase, rel):
    return flat(phrase) in flat(read(rel))


def rows():
    with open(TABLE, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


class RulesTrim(unittest.TestCase):
    def test_every_rule_is_where_the_table_says(self):
        self.assertGreater(len(rows()), 60)
        for r in rows():
            with self.subTest(old_line=r["old_line"], to=r["to_file"], phrase=r["phrase"][:60]):
                self.assertIn(r["to_file"], HOMES)
                self.assertGreaterEqual(len(flat(r["phrase"])), 20, "phrase too short to prove anything")
                self.assertTrue(lands(r["phrase"], r["to_file"]), "rule lost: not in %s" % r["to_file"])

    def test_each_rule_line_keeps_a_part_in_the_start_text(self):
        kept = {int(r["old_line"]) for r in rows() if r["to_file"] == RULES}
        self.assertEqual(START - kept, set())

    def test_the_rules_name_the_detail_and_the_detail_names_its_files(self):
        self.assertIn("`fleet skills show fleet-rules-detail`", read(RULES))
        core = read(DETAIL + "SKILL.md")
        for f in DESK_FILES:
            self.assertIn("`%s`" % f, core)
            self.assertTrue(read(DETAIL + f).strip())

    def test_control_a_changed_phrase_does_not_land(self):
        r = rows()[0]
        self.assertFalse(lands(r["phrase"] + " and never otherwise", r["to_file"]))


if __name__ == "__main__":
    unittest.main()
