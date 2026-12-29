#!/usr/bin/env python3
"""Issue #920: the worker role text got shorter with no rule lost.

test/fixtures/rules_trim/worker-old.md is the role text before the cut. worker-moved-rules.tsv lists its rules
(old_line, old_phrase) with the file and the words that hold each one now (to_file, phrase), and why."""
import csv
import os
import sys
import tomllib
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_rules_trim_moved import RULES, flat, lands, read  # noqa: E402

ROLE = "roles/worker.md"
DETAIL = "skills/fleet-rules-detail/"
OLD = "test/fixtures/rules_trim/worker-old.md"
TABLE = "test/fixtures/rules_trim/worker-moved-rules.tsv"
HOMES = {ROLE, RULES, DETAIL + "SKILL.md", DETAIL + "worker.md"}
# words that guard an approval, a send, a sign-in, a lane or a commit: they stay in the role itself
IN_ROLE = ("fleet launch", "post nothing until", "draft you never send", "never with add -A",
           "interactive sign-in", "signed `human`", "record a gate that is true", "lane's scope",
           "quote the refusal; never run or type a wait, or open a call, to get past it")


def rows():
    return list(csv.DictReader(read(TABLE).splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE))


class WorkerRoleTrim(unittest.TestCase):
    def test_every_old_phrase_is_from_the_old_text_and_every_old_line_has_a_row(self):
        old = read(OLD).split("\n")
        for r in rows():
            with self.subTest(old_line=r["old_line"], phrase=r["old_phrase"][:60]):
                self.assertIn(r["old_phrase"], old[int(r["old_line"]) - 1])
        rules = {n for n, ln in enumerate(old, 1) if ln and not ln.startswith("#")}
        self.assertEqual(rules - {int(r["old_line"]) for r in rows()}, set())

    def test_every_rule_is_where_the_table_says(self):
        for r in rows():
            with self.subTest(old_line=r["old_line"], to=r["to_file"], phrase=r["phrase"][:60]):
                self.assertIn(r["to_file"], HOMES)
                self.assertTrue(r["why"])
                self.assertTrue(lands(r["phrase"], r["to_file"]), "rule lost: not in %s" % r["to_file"])

    def test_guard_words_stay_in_the_role(self):
        for p in IN_ROLE:
            with self.subTest(p):
                self.assertIn(p, flat(read(ROLE)))

    def test_the_role_points_at_a_detail_file_that_is_there(self):
        self.assertIn("`fleet skills show fleet-rules-detail worker.md`", read(ROLE))
        self.assertIn("`worker.md`", read(DETAIL + "SKILL.md"))
        self.assertTrue(read(DETAIL + "worker.md").strip())

    def test_the_codex_role_carries_the_same_text(self):
        self.assertEqual(tomllib.loads(read("roles/worker.codex.toml"))["developer_instructions"].strip(),
                         read(ROLE).strip())

    def test_the_role_is_shorter(self):
        self.assertLess(len(read(ROLE)), len(read(OLD)) * 0.9)

    def test_control_a_changed_phrase_does_not_land(self):
        r = rows()[0]
        self.assertFalse(lands(r["phrase"] + " and never otherwise", r["to_file"]))


if __name__ == "__main__":
    unittest.main()
