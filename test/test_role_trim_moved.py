#!/usr/bin/env python3
"""Issue #920: a desk's role text got shorter with no rule lost. Each test/fixtures/rules_trim/role-<desk>.tsv lists the
rules of the lines that changed (old_line, old_phrase) with the file and the words that hold each one now (to_file,
phrase); this test greps each one there, and checks that every changed line still says something in the start text."""
import csv
import glob
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RULES = "rules/AGENTS.fleet.md"
TABLES = sorted(glob.glob(os.path.join(ROOT, "test", "fixtures", "rules_trim", "role-*.tsv")))


def flat(text):
    return re.sub(r"\s+", " ", text).strip()


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def desk(table):
    return os.path.basename(table)[len("role-"):-len(".tsv")]


def rows(table):
    with open(table, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))


def lost(row, text):
    return flat(row["phrase"]) not in flat(text)


class RoleTrim(unittest.TestCase):
    def test_every_rule_is_where_the_table_says(self):
        for t in TABLES:
            role, detail = "roles/%s.md" % desk(t), "skills/fleet-rules-detail/%s.md" % desk(t)
            text = {rel: read(rel) for rel in (role, detail, RULES)}
            self.assertGreater(len(rows(t)), 20, t)
            for r in rows(t):
                with self.subTest(table=desk(t), old_line=r["old_line"], phrase=r["phrase"][:60]):
                    self.assertIn(r["to_file"], text)
                    self.assertGreaterEqual(len(flat(r["phrase"])), 20, "phrase too short to prove anything")
                    self.assertFalse(lost(r, text[r["to_file"]]), "rule lost: not in %s" % r["to_file"])

    def test_each_changed_line_keeps_a_part_in_the_role_text(self):
        for t in TABLES:
            role = "roles/%s.md" % desk(t)
            kept = {r["old_line"] for r in rows(t) if r["to_file"] == role}
            self.assertEqual({r["old_line"] for r in rows(t)} - kept, set(), t)

    def test_a_role_names_only_detail_files_that_exist(self):
        for t in TABLES:
            for f in re.findall(r"fleet skills show fleet-rules-detail (\S+?\.md)", read("roles/%s.md" % desk(t))):
                self.assertTrue(os.path.exists(os.path.join(ROOT, "skills", "fleet-rules-detail", f)), f)

    def test_control_a_changed_phrase_is_lost(self):
        self.assertTrue(lost({"phrase": "never do that and never otherwise"}, "never do that"))
        self.assertFalse(lost({"phrase": "never do that"}, "so never  do\nthat"))


if __name__ == "__main__":
    unittest.main()
